"""Operator commands of the Sync server, run as processes on SQLite and PostgreSQL."""

import os
import subprocess
import sys
import unittest

from sqlalchemy import text

from inventory_server import accounts, devices
from inventory_server.database import prepare_database
from inventory_server.store import ObjectChange, account_transaction
from inventory_server.sync_service import register_device

from server_dialects import PYTHON, PostgresDatabase, SqliteDatabase, requires_postgresql, run, serving


class CommandTests:
    """Command runs of both dialects; mixed with a database class."""

    def setUp(self) -> None:
        self.setUpDatabase()
        self.db = self.engine()
        prepare_database(self.db)

    def command(self, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "inventory_server.sync", "--data-root", str(self.root), *arguments],
            cwd=PYTHON, capture_output=True, text=True, timeout=60, env={**os.environ, **self.environment()},
        )

    def assertExit(self, result: subprocess.CompletedProcess, code: int, text: str = "") -> None:
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertIn(text, result.stdout if code == 0 else result.stderr)

    def test_bootstrap_and_account_management_on_the_running_server(self) -> None:
        with serving("sync", self.root, self.environment()):
            self.assertExit(self.command("bootstrap", "Home"), 0, "name: Home")
            self.assertExit(self.command("bootstrap", "other"), 1, "already_bootstrapped")
            listed = self.command("account", "list")
            self.assertExit(listed, 0)
            first = accounts.find_account(self.db, "home")
            self.assertEqual(listed.stdout.splitlines()[1].split("\t"), [first.id, "Home", "active"])
            self.assertExit(self.command("account", "show", first.id), 0, "name: Home")
            self.assertExit(self.command("account", "rename", "home", "main"), 0, "name: main")
            self.assertExit(self.command("account", "lock", "main"), 0, "status: locked")
            self.assertExit(self.command("account", "unlock", "main"), 0, "status: active")

    def test_sync_status_shows_the_feed_bounds_and_each_devices_sync_state(self) -> None:
        home = accounts.bootstrap(self.db, "Home")
        paired = devices.redeem(self.db, devices.create_pairing_code(self.db, home.id).code, "Phone")
        with account_transaction(self.db, home.id, 1) as transaction:
            register_device(transaction.connection, home.id, paired.device.id, 1)
            transaction.publish([ObjectChange("group", {"kind": "group", "id": paired.device.id, "name": "g"})])
        run(self.db, "UPDATE sync_devices SET last_sequence = 4, lower_bound = 2, confirmed_position = 1, confirmed_at = :n",
            n="2026-12-21T10:00:00.000Z")
        devices.revoke(self.db, home.id, paired.device.id)
        result = self.command("sync", "status", "home")
        self.assertExit(result, 0)
        self.assertEqual(result.stdout.splitlines(), [
            "generation: 1", "head: 1", "retained after: 0", "open cases: 0",
            "device\tname\tconfirmed position\tlast sequence\tlower bound\tlast confirmation",
            f"{paired.device.id}\tPhone (revoked)\t1\t4\t2\t2026-12-21T10:00:00.000Z",
        ])
        self.assertExit(self.command("sync", "status", "nobody"), 1, "account_not_found")

    def test_usage_errors_exit_with_2_and_change_nothing(self) -> None:
        self.assertExit(self.command("account", "delete", "x"), 2, "--confirm")
        self.assertExit(self.command("bootstrap", "home", "--password", "value"), 2, "unrecognized arguments")
        self.assertExit(self.command("account", "frobnicate", "x"), 2, "invalid choice")
        self.assertEqual(accounts.list_accounts(self.db), [])

    def test_refusals_exit_with_1_and_name_the_reason(self) -> None:
        self.assertExit(self.command("account", "show", "nobody"), 1, "account_not_found")
        self.assertExit(self.command("bootstrap", "ab"), 1, "invalid_name")
        self.assertExit(self.command("bootstrap", "home"), 0)
        self.assertExit(self.command("account", "delete", "home", "--confirm", "Home"), 1, "confirmation_mismatch")
        self.assertEqual(len(accounts.list_accounts(self.db)), 1)

    def test_a_schema_not_at_head_is_refused_without_change(self) -> None:
        run(self.db, "UPDATE alembic_version SET version_num = '0002'")
        self.assertExit(self.command("bootstrap", "home"), 1, "does not match this version")
        with self.db.connect() as connection:
            self.assertEqual(connection.execute(text("SELECT count(*) FROM accounts")).scalar_one(), 0)


class SqliteCommandTests(CommandTests, SqliteDatabase, unittest.TestCase):
    def test_the_single_account_cannot_be_joined_or_deleted(self) -> None:
        self.assertExit(self.command("bootstrap", "home"), 0)
        self.assertExit(self.command("account", "create", "bob"), 1, "single_account")
        self.assertExit(self.command("account", "delete", "home", "--confirm", "home"), 1, "single_account")

    def test_a_missing_database_or_a_local_root_is_refused_without_creating_anything(self) -> None:
        for path in self.root.rglob("*"):
            if path.is_file():
                path.unlink()
        before = sorted(self.root.rglob("*"))
        self.assertExit(self.command("account", "list"), 1, "start the server once")
        self.assertEqual(sorted(self.root.rglob("*")), before)
        (self.root / "config" / ".python-local-runtime").write_bytes(b"")
        self.assertExit(self.command("account", "list"), 1, "Local profile")


@requires_postgresql
class PostgresCommandTests(CommandTests, PostgresDatabase, unittest.TestCase):
    def test_accounts_are_created_and_deleted_with_confirmation(self) -> None:
        self.assertExit(self.command("bootstrap", "home"), 0)
        self.assertExit(self.command("account", "create", "bob"), 0, "name: bob")
        self.assertExit(self.command("account", "delete", "home", "--confirm", "home"), 0, "Deleted account")
        self.assertEqual([account.name for account in accounts.list_accounts(self.db)], ["bob"])


if __name__ == "__main__":
    unittest.main()
