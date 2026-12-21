"""Verify the transactional write interface on SQLite and PostgreSQL."""

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from sqlalchemy import Engine, text

from inventory_domain.sync.canonical import canonical_text, content_hash
from inventory_server.database import prepare_database
from inventory_server.store import GenerationChanged, ObjectChange, UnknownAccount, account_transaction
from inventory_server.sync_service import read_connection

from server_dialects import PostgresDatabase, SqliteDatabase, add_account, new_id, requires_postgresql, run, snapshot


def group(object_id: str, name: str = "g", **extra) -> ObjectChange:
    return ObjectChange("group", {"kind": "group", "id": object_id, "name": name, **extra})


def tombstone(kind: str, object_id: str) -> ObjectChange:
    return ObjectChange(kind, {"kind": kind, "id": object_id, "deleted": True})


def feed(engine: Engine, account: str) -> list[tuple]:
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(
            text(
                "SELECT generation, position, kind, object_id, revision, commit_start, before_document, after_document "
                "FROM feed_entries WHERE account_id = :a ORDER BY generation, position"
            ), {"a": account},
        )]


def head(engine: Engine, account: str) -> int:
    with engine.connect() as connection:
        return connection.execute(text("SELECT feed_head FROM account_data WHERE account_id = :a"), {"a": account}).scalar_one()


def stored(engine: Engine, account: str, object_id: str) -> tuple | None:
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT revision, deleted, document, content_hash FROM objects WHERE account_id = :a AND id = :i"),
            {"a": account, "i": object_id},
        ).one_or_none()
    return tuple(row) if row else None


class StoreTests:
    """The tests of both dialects; mixed with a database class that supplies ``engine()``."""

    def setUp(self) -> None:
        self.setUpDatabase()
        self.engine_ = self.engine()
        prepare_database(self.engine_)
        self.account = add_account(self.engine_)

    def write(self, *changes: ObjectChange, account: str | None = None, generation: int = 1) -> list:
        with account_transaction(self.engine_, account or self.account, generation) as transaction:
            return transaction.publish(changes)

    def test_changes_get_revisions_documents_and_contiguous_feed_positions(self) -> None:
        first, second = new_id(), new_id()
        named = group(first, "a")
        confirmed = self.write(named, group(second, "b"))
        self.assertEqual([(c.id, c.revision, c.position) for c in confirmed], [(first, 1, 1), (second, 1, 2)])
        renamed = group(first, "c")
        confirmed = self.write(renamed, tombstone("group", second))
        self.assertEqual([(c.revision, c.position) for c in confirmed], [(2, 3), (2, 4)])
        self.assertEqual(head(self.engine_, self.account), 4)
        a, b = canonical_text(named.document), canonical_text(group(second, "b").document)
        c, gone = canonical_text(renamed.document), canonical_text(tombstone("group", second).document)
        # Each commit's entries share the first position of their commit; before is null for a new object.
        self.assertEqual(feed(self.engine_, self.account), [
            (1, 1, "group", first, 1, 1, None, a), (1, 2, "group", second, 1, 1, None, b),
            (1, 3, "group", first, 2, 3, a, c), (1, 4, "group", second, 2, 3, b, gone),
        ])
        self.assertEqual(stored(self.engine_, self.account, first), (2, 0, c, content_hash(renamed.document)))
        self.assertEqual(stored(self.engine_, self.account, second)[:3], (2, 1, gone))
        # A tombstone keeps its identity and revision; only a later document (a resolution) replaces it.
        self.assertEqual(self.write(group(second, "b"))[0].revision, 3)

    def test_documents_are_stored_as_canonical_text_with_members_unknown_to_the_server(self) -> None:
        object_id = new_id()
        document = {"name": "\u00e9\ud800", "id": object_id, "kind": "group", "zz": {"b": 1.0, "a": [1e21, 0.000001]}}
        self.write(ObjectChange("group", document))
        revision, _, text_, hash_ = stored(self.engine_, self.account, object_id)
        self.assertEqual(text_, canonical_text(document))
        self.assertIn('"zz":{"a":[1e+21,0.000001],"b":1}', text_)
        self.assertEqual(hash_, content_hash(document))

    def test_a_case_is_an_object_whose_document_names_the_case_kind(self) -> None:
        case_id = new_id()
        case = {"id": case_id, "version": 1, "status": "open", "kind": "content", "files": []}
        confirmed = self.write(ObjectChange("case", case))
        self.assertEqual((confirmed[0].kind, confirmed[0].revision), ("case", 1))
        self.assertEqual(stored(self.engine_, self.account, case_id)[:3], (1, 0, canonical_text(case)))

    def test_a_wrong_generation_or_account_writes_nothing(self) -> None:
        before = snapshot(self.engine_)
        with self.assertRaises(GenerationChanged) as caught:
            self.write(group(new_id()), generation=2)
        self.assertEqual((caught.exception.code, caught.exception.expected, caught.exception.current), ("generation-changed", 2, 1))
        with self.assertRaises(UnknownAccount):
            self.write(group(new_id()), account=new_id())
        self.assertEqual(snapshot(self.engine_), before)

    def test_a_new_generation_starts_its_own_feed_and_keeps_object_revisions(self) -> None:
        object_id = new_id()
        self.write(group(object_id))
        run(self.engine_, "UPDATE account_data SET generation = 2, feed_head = 0, retained_after = 0")
        with self.assertRaises(GenerationChanged):
            self.write(group(object_id, "x"), generation=1)
        confirmed = self.write(group(object_id, "x"), generation=2)
        self.assertEqual((confirmed[0].revision, confirmed[0].position), (2, 1))
        self.assertEqual([(entry[0], entry[1]) for entry in feed(self.engine_, self.account)], [(1, 1), (2, 1)])

    def test_malformed_changes_are_rejected_before_any_write(self) -> None:
        before = snapshot(self.engine_)
        duplicate = new_id()
        for changes in (
            [ObjectChange("folder", {"kind": "folder", "id": new_id()})], [group(new_id().upper())], [group("x")],
            [ObjectChange("group", {"kind": "group"})], [ObjectChange("item", group(new_id()).document)],
            [group(duplicate), group(duplicate)], [group(new_id(), value=float("nan"))],
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.write(*changes)
        self.assertEqual(snapshot(self.engine_), before)

    def test_an_error_after_publishing_rolls_back_documents_revisions_and_positions(self) -> None:
        kept = new_id()
        self.write(group(kept))
        before = snapshot(self.engine_)
        with self.assertRaisesRegex(RuntimeError, "abort"), account_transaction(self.engine_, self.account, 1) as transaction:
            transaction.publish([group(kept, "changed"), group(new_id())])
            transaction.publish([group(new_id())])
            self.assertEqual(transaction.head, 4)
            raise RuntimeError("abort")
        self.assertEqual(snapshot(self.engine_), before)
        confirmed = self.write(group(kept, "changed"))
        self.assertEqual((confirmed[0].revision, confirmed[0].position), (2, 2))

    def test_two_publishes_in_one_transaction_form_one_commit(self) -> None:
        self.write(group(new_id()))
        with account_transaction(self.engine_, self.account, 1) as transaction:
            transaction.publish([group(new_id())])
            transaction.publish([group(new_id())])
        self.assertEqual([entry[5] for entry in feed(self.engine_, self.account)], [1, 2, 2])

    def test_concurrent_writers_commit_contiguous_positions_that_readers_see_in_order(self) -> None:
        shared, writers, rounds = new_id(), 6, 5
        self.write(group(shared, "0"))
        engines = [self.engine() for _ in range(writers)]
        barrier = Barrier(writers + 1)
        done = threading.Event()
        observed: list[str] = []

        def work(index: int) -> None:
            barrier.wait()
            for _ in range(rounds):
                with account_transaction(engines[index], self.account, 1) as transaction:
                    transaction.publish([group(new_id())])
                # A read-modify-write of the shared object inside the lock: no update is lost.
                with account_transaction(engines[index], self.account, 1) as transaction:
                    current = transaction.connection.execute(
                        text("SELECT document FROM objects WHERE account_id = :a AND id = :i"), {"a": self.account, "i": shared},
                    ).scalar_one()
                    count = int(current.split('"name":"')[1].split('"')[0])
                    transaction.publish([group(shared, str(count + 1))])

        def read() -> None:
            reader = self.engine()
            barrier.wait()
            while not done.is_set():
                with read_connection(reader) as connection:
                    positions = connection.execute(
                        text("SELECT position FROM feed_entries WHERE account_id = :a ORDER BY position"), {"a": self.account},
                    ).scalars().all()
                    current_head = connection.execute(
                        text("SELECT feed_head FROM account_data WHERE account_id = :a"), {"a": self.account},
                    ).scalar_one()
                if positions != list(range(1, current_head + 1)):
                    observed.append(f"head {current_head}, positions {positions}")

        with ThreadPoolExecutor(writers + 1) as threads:
            reading = threads.submit(read)
            for outcome in [threads.submit(work, index) for index in range(writers)]:
                outcome.result()
            done.set()
            reading.result()
        self.assertEqual(observed, [])
        entries = feed(self.engine_, self.account)
        total = 1 + writers * rounds * 2
        self.assertEqual([entry[1] for entry in entries], list(range(1, total + 1)))
        self.assertEqual(head(self.engine_, self.account), total)
        shared_entries = [entry for entry in entries if entry[3] == shared]
        self.assertEqual([entry[4] for entry in shared_entries], list(range(1, 2 + writers * rounds)))
        # Each entry's document before is the previous entry's document after: commit order is feed order.
        for previous, entry in zip(shared_entries, shared_entries[1:]):
            self.assertEqual(entry[6], previous[7])
        self.assertIn(f'"name":"{writers * rounds}"', stored(self.engine_, self.account, shared)[2])


class SqliteStoreTests(StoreTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresStoreTests(StoreTests, PostgresDatabase, unittest.TestCase):
    def test_two_accounts_with_equal_external_ids_do_not_affect_each_other(self) -> None:
        other = add_account(self.engine_)
        shared = new_id()
        self.write(group(shared))
        self.write(group(shared, "other"), account=other)
        self.write(group(shared, "again"))
        self.assertEqual(
            (stored(self.engine_, self.account, shared)[0], stored(self.engine_, other, shared)[0]), (2, 1)
        )
        self.assertEqual((head(self.engine_, self.account), head(self.engine_, other)), (2, 1))
        self.assertEqual([entry[3:5] for entry in feed(self.engine_, other)], [(shared, 1)])
        self.assertIn('"name":"other"', stored(self.engine_, other, shared)[2])

    def test_writers_of_different_accounts_do_not_wait_for_each_other(self) -> None:
        other = add_account(self.engine_)
        with account_transaction(self.engine_, self.account, 1) as held:
            held.publish([group(new_id())])
            # The account lock is a row lock: another account's writer commits while this one is open.
            with account_transaction(self.engine(), other, 1) as transaction:
                transaction.publish([group(new_id())])
            self.assertEqual(head(self.engine_, other), 1)
        self.assertEqual(head(self.engine_, self.account), 1)


if __name__ == "__main__":
    unittest.main()
