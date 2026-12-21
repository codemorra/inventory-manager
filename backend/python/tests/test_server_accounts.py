"""Account services of the server on SQLite and PostgreSQL."""

import unittest
from unittest import mock

from sqlalchemy import Engine, func, select, text

from inventory_server import accounts
from inventory_server.accounts import AccountError
from inventory_server.database import prepare_database
from inventory_server.schema import account_data, metadata

from server_dialects import (
    PostgresDatabase, SqliteDatabase, add_object, feed_insert, new_id, requires_postgresql, run, STAMP,
)


def counts(engine: Engine, account_id: str) -> dict[str, int]:
    """Rows per table that belong to the account."""
    with engine.connect() as connection:
        result = {
            table.name: connection.execute(
                select(func.count()).select_from(table).where(table.c.account_id == account_id)
            ).scalar_one()
            for table in metadata.sorted_tables if "account_id" in table.c
        }
        result["accounts"] = connection.execute(
            text("SELECT count(*) FROM accounts WHERE id = :a"), {"a": account_id}
        ).scalar_one()
    return result


def add_domain_rows(engine: Engine, account_id: str) -> None:
    """An inventory with an item, an object/feed entry and a device with sync state and receipt, written directly."""
    inventory, item = new_id(), new_id()
    run(engine, "INSERT INTO inventories (account_id, id, created_at, updated_at, name) VALUES (:a, :i, :n, :n, 'x')",
        a=account_id, i=inventory, n=STAMP)
    run(engine, "INSERT INTO inventory_items (account_id, id, created_at, updated_at, inventory_id) VALUES (:a, :i, :n, :n, :v)",
        a=account_id, i=item, n=STAMP, v=inventory)
    add_object(engine, account_id, "item", item)
    run(engine, feed_insert(1, 1, 1), a=account_id, i=item)
    run(engine, "UPDATE account_data SET feed_head = 1 WHERE account_id = :a", a=account_id)
    device = new_id()
    run(engine, "INSERT INTO devices (id, account_id, name, secret_hash, created_at) VALUES (:d, :a, 'Phone', :h, :n)",
        d=device, a=account_id, h="a" * 64, n=STAMP)
    run(engine, "INSERT INTO sync_devices VALUES (:a, :d, 1, 1, 0, 1, :n)", a=account_id, d=device, n=STAMP)
    run(engine, "INSERT INTO sync_receipts VALUES (:a, :d, 1, 1, :h, '{}')", a=account_id, d=device, h="b" * 64)


class AccountTests:
    """Rules of both dialects; mixed with a database class that supplies ``engine()``."""

    def setUp(self) -> None:
        self.setUpDatabase()
        self.db = self.engine()
        prepare_database(self.db)

    def assertRefused(self, code: str):
        test = self

        class Check:
            def __enter__(self):
                return self

            def __exit__(self, kind, error, _traceback):
                test.assertIsNotNone(kind, f"{code} was not raised")
                test.assertIsInstance(error, AccountError)
                test.assertEqual(error.code, code)
                return True

        return Check()

    def test_names_are_nfc_unique_by_case_folding_and_free_of_invisible_characters(self) -> None:
        self.assertEqual(accounts.normalize_name("Jose\u0301"), ("Jos\u00e9", "jos\u00e9"))
        self.assertEqual(accounts.normalize_name("STRASSE")[1], accounts.normalize_name("straße")[1])
        self.assertEqual(accounts.normalize_name("a" * 64)[0], "a" * 64)
        for invalid in ("ab", "a" * 65, " alice", "alice ", "al\x00ice", "al\u200bice", "al\nice", "ali\u2028ce"):
            with self.subTest(invalid), self.assertRefused("invalid_name"):
                accounts.normalize_name(invalid)

    def test_bootstrap_creates_the_first_account_with_its_account_data_once(self) -> None:
        with self.assertRefused("bootstrap_required"):
            accounts.create_account(self.db, "alice")
        first = accounts.bootstrap(self.db, "Home")
        self.assertEqual((first.name, first.status), ("Home", "active"))
        with self.db.connect() as connection:
            data = connection.execute(select(account_data).where(account_data.c.account_id == first.id)).one()
        self.assertEqual((data.generation, data.feed_head, data.retained_after), (1, 0, 0))
        with self.assertRefused("already_bootstrapped"):
            accounts.bootstrap(self.db, "second")
        self.assertEqual(accounts.find_account(self.db, "HOME"), first)
        self.assertEqual(accounts.find_account(self.db, first.id), first)
        with self.assertRefused("account_not_found"):
            accounts.find_account(self.db, "nobody")

    def test_rename_keeps_the_key_unique_and_the_account(self) -> None:
        first = accounts.bootstrap(self.db, "home")
        renamed = accounts.rename_account(self.db, first.id, "Main Home")
        self.assertEqual((renamed.id, renamed.name), (first.id, "Main Home"))
        self.assertEqual(accounts.find_account(self.db, "main home"), renamed)
        self.assertEqual(accounts.rename_account(self.db, first.id, "MAIN HOME").name, "MAIN HOME")
        with self.assertRefused("account_not_found"):
            accounts.rename_account(self.db, new_id(), "someone")

    def test_lock_keeps_data_unlock_restores_and_deletion_needs_the_exact_name(self) -> None:
        first = accounts.bootstrap(self.db, "home")
        add_domain_rows(self.db, first.id)
        before = counts(self.db, first.id)
        self.assertEqual(accounts.lock_account(self.db, first.id).status, "locked")
        self.assertEqual(counts(self.db, first.id), before)
        self.assertEqual(accounts.unlock_account(self.db, first.id).status, "active")
        with self.assertRefused("confirmation_mismatch"):
            accounts.delete_account(self.db, first.id, "HOME")
        with self.assertRefused("account_not_found"):
            accounts.lock_account(self.db, new_id())


class SqliteAccountTests(AccountTests, SqliteDatabase, unittest.TestCase):
    def test_the_single_account_cannot_be_deleted_or_joined(self) -> None:
        first = accounts.bootstrap(self.db, "home")
        with self.assertRefused("single_account"):
            accounts.create_account(self.db, "second")
        with self.assertRefused("single_account"):
            accounts.delete_account(self.db, first.id, "home")
        self.assertEqual(accounts.lock_account(self.db, first.id).status, "locked")
        self.assertEqual(accounts.list_accounts(self.db), [accounts.find_account(self.db, first.id)])


@requires_postgresql
class PostgresAccountTests(AccountTests, PostgresDatabase, unittest.TestCase):
    def test_accounts_are_created_with_unique_names(self) -> None:
        accounts.bootstrap(self.db, "home")
        bob = accounts.create_account(self.db, "Bob")
        accounts.create_account(self.db, "carol")
        for name in ("bob", "BOB", "Home"):
            with self.subTest(name), self.assertRefused("name_taken"):
                accounts.create_account(self.db, name)
        with self.assertRefused("name_taken"):
            accounts.rename_account(self.db, bob.id, "CAROL")
        self.assertEqual([account.name for account in accounts.list_accounts(self.db)], ["Bob", "carol", "home"])
        with self.db.connect() as connection:
            data_ids = connection.execute(select(account_data.c.data_id)).scalars().all()
        self.assertEqual(len(set(data_ids)), 3)

    def test_deletion_removes_every_row_of_the_account_and_nothing_else(self) -> None:
        first = accounts.bootstrap(self.db, "home")
        user = accounts.create_account(self.db, "user")
        add_domain_rows(self.db, first.id)
        add_domain_rows(self.db, user.id)
        before = counts(self.db, first.id)
        accounts.delete_account(self.db, user.id, "user")
        self.assertEqual(set(counts(self.db, user.id).values()), {0})
        self.assertEqual(counts(self.db, first.id), before)
        with self.assertRefused("account_not_found"):
            accounts.find_account(self.db, "user")
        recreated = accounts.create_account(self.db, "user")
        self.assertNotEqual(recreated.id, user.id)

    def test_a_failing_deletion_changes_nothing(self) -> None:
        accounts.bootstrap(self.db, "home")
        user = accounts.create_account(self.db, "user")
        add_domain_rows(self.db, user.id)
        before = counts(self.db, user.id)
        original = accounts.delete

        def failing(table):
            if table.name == "account_profiles":
                raise RuntimeError("injected")
            return original(table)

        with mock.patch.object(accounts, "delete", failing), self.assertRaisesRegex(RuntimeError, "injected"):
            accounts.delete_account(self.db, user.id, "user")
        self.assertEqual(counts(self.db, user.id), before)


if __name__ == "__main__":
    unittest.main()
