"""Verify the transactional write interface on SQLite and PostgreSQL."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from sqlalchemy import Engine, text

from inventory_server.database import prepare_database
from inventory_server.store import (
    GenerationChanged, ObjectChange, PreconditionFailed, UnknownAccount, account_transaction,
)

from server_dialects import PostgresDatabase, SqliteDatabase, add_account, new_id, requires_postgresql, run, snapshot


def feed(engine: Engine, account: str) -> list[tuple]:
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(
            text(
                "SELECT generation, position, kind, object_id, revision FROM feed_entries "
                "WHERE account_id = :a ORDER BY generation, position"
            ), {"a": account},
        )]


def head(engine: Engine, account: str) -> int:
    with engine.connect() as connection:
        return connection.execute(text("SELECT feed_head FROM account_data WHERE account_id = :a"), {"a": account}).scalar_one()


def revision(engine: Engine, account: str, object_id: str) -> int | None:
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT revision FROM objects WHERE account_id = :a AND id = :i"), {"a": account, "i": object_id}
        ).scalar_one_or_none()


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

    def test_changes_get_revisions_and_contiguous_feed_positions(self) -> None:
        first, second = new_id(), new_id()
        confirmed = self.write(ObjectChange("item", first, None), ObjectChange("field", second, None))
        self.assertEqual([(c.id, c.revision, c.position) for c in confirmed], [(first, 1, 1), (second, 1, 2)])
        confirmed = self.write(ObjectChange("item", first, 1), ObjectChange("field", second, 1, deleted=True))
        self.assertEqual([(c.revision, c.position) for c in confirmed], [(2, 3), (2, 4)])
        self.assertEqual(head(self.engine_, self.account), 4)
        self.assertEqual(
            feed(self.engine_, self.account),
            [(1, 1, "item", first, 1), (1, 2, "field", second, 1), (1, 3, "item", first, 2), (1, 4, "field", second, 2)],
        )
        with self.engine_.connect() as connection:
            deleted = connection.execute(text("SELECT id, deleted FROM objects ORDER BY kind")).all()
        self.assertEqual([(row.id, row.deleted) for row in deleted], [(second, 1), (first, 0)])
        # A tombstone keeps its identity and revision: a restore must name the revision it saw.
        self.assertEqual(self.write(ObjectChange("field", second, 2))[0].revision, 3)

    def test_a_stale_precondition_rejects_the_whole_batch_and_names_every_difference(self) -> None:
        existing, other, missing = new_id(), new_id(), new_id()
        self.write(ObjectChange("item", existing, None), ObjectChange("item", other, None))
        before = snapshot(self.engine_)
        with self.assertRaises(PreconditionFailed) as caught:
            self.write(
                ObjectChange("item", other, 1), ObjectChange("item", existing, None), ObjectChange("item", missing, 4),
                ObjectChange("group", new_id(), None),
            )
        self.assertEqual(caught.exception.code, "precondition-failed")
        self.assertEqual(caught.exception.conflicts, [("item", existing, 1), ("item", missing, None)])
        self.assertEqual(snapshot(self.engine_), before)

    def test_a_wrong_generation_or_account_writes_nothing(self) -> None:
        before = snapshot(self.engine_)
        with self.assertRaises(GenerationChanged) as caught:
            self.write(ObjectChange("item", new_id(), None), generation=2)
        self.assertEqual((caught.exception.code, caught.exception.expected, caught.exception.current), ("generation-changed", 2, 1))
        with self.assertRaises(UnknownAccount):
            self.write(ObjectChange("item", new_id(), None), account=new_id())
        self.assertEqual(snapshot(self.engine_), before)

    def test_a_new_generation_starts_its_own_feed_and_keeps_object_revisions(self) -> None:
        object_id = new_id()
        self.write(ObjectChange("item", object_id, None))
        run(self.engine_, "UPDATE account_data SET generation = 2, feed_head = 0, retained_after = 0")
        with self.assertRaises(GenerationChanged):
            self.write(ObjectChange("item", object_id, 1), generation=1)
        confirmed = self.write(ObjectChange("item", object_id, 1), generation=2)
        self.assertEqual((confirmed[0].revision, confirmed[0].position), (2, 1))
        self.assertEqual([(entry[0], entry[1]) for entry in feed(self.engine_, self.account)], [(1, 1), (2, 1)])

    def test_malformed_changes_are_rejected_before_any_write(self) -> None:
        before = snapshot(self.engine_)
        duplicate = new_id()
        for changes in (
            [ObjectChange("folder", new_id(), None)], [ObjectChange("item", new_id().upper(), None)],
            [ObjectChange("item", "x", None)], [ObjectChange("item", duplicate, None), ObjectChange("item", duplicate, None)],
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.write(*changes)
        self.assertEqual(snapshot(self.engine_), before)

    def test_an_error_after_publishing_rolls_back_revisions_positions_and_domain_rows(self) -> None:
        kept = new_id()
        self.write(ObjectChange("item", kept, None))
        before = snapshot(self.engine_)
        with self.assertRaisesRegex(RuntimeError, "abort"), account_transaction(self.engine_, self.account, 1) as transaction:
            transaction.publish([ObjectChange("item", kept, 1), ObjectChange("item", new_id(), None)])
            transaction.publish([ObjectChange("field", new_id(), None)])
            self.assertEqual(transaction.connection.execute(text("SELECT feed_head FROM account_data")).scalar_one(), 4)
            raise RuntimeError("abort")
        self.assertEqual(snapshot(self.engine_), before)
        confirmed = self.write(ObjectChange("item", kept, 1))
        self.assertEqual((confirmed[0].revision, confirmed[0].position), (2, 2))

    def test_concurrent_writers_of_one_object_confirm_exactly_one(self) -> None:
        object_id = new_id()
        engines = [self.engine() for _ in range(6)]
        barrier = Barrier(len(engines))

        def create(engine: Engine) -> bool:
            barrier.wait()
            try:
                with account_transaction(engine, self.account, 1) as transaction:
                    transaction.publish([ObjectChange("item", object_id, None)])
            except PreconditionFailed:
                return False
            return True

        with ThreadPoolExecutor(len(engines)) as threads:
            outcomes = list(threads.map(create, engines))
        self.assertEqual(outcomes.count(True), 1)
        self.assertEqual(revision(self.engine_, self.account, object_id), 1)
        self.assertEqual(feed(self.engine_, self.account), [(1, 1, "item", object_id, 1)])

    def test_concurrent_writers_get_contiguous_positions_and_no_lost_revision(self) -> None:
        shared, writers, rounds = new_id(), 6, 5
        self.write(ObjectChange("item", shared, None))
        engines = [self.engine() for _ in range(writers)]
        barrier = Barrier(writers)

        def work(index: int) -> int:
            barrier.wait()
            confirmed = 0
            for _ in range(rounds):
                # Every writer works on its own object and also updates the shared one with a retry loop.
                with account_transaction(engines[index], self.account, 1) as transaction:
                    transaction.publish([ObjectChange("field", new_id(), None)])
                while True:
                    current = revision(engines[index], self.account, shared)
                    try:
                        with account_transaction(engines[index], self.account, 1) as transaction:
                            transaction.publish([ObjectChange("item", shared, current)])
                        confirmed += 1
                        break
                    except PreconditionFailed:
                        continue
            return confirmed

        with ThreadPoolExecutor(writers) as threads:
            counts = list(threads.map(work, range(writers)))
        entries = feed(self.engine_, self.account)
        total = 1 + writers * rounds * 2
        self.assertEqual([entry[1] for entry in entries], list(range(1, total + 1)))
        self.assertEqual(head(self.engine_, self.account), total)
        self.assertEqual(sum(counts), writers * rounds)
        self.assertEqual(revision(self.engine_, self.account, shared), 1 + writers * rounds)
        shared_revisions = [entry[4] for entry in entries if entry[3] == shared]
        self.assertEqual(shared_revisions, sorted(shared_revisions))
        self.assertEqual(shared_revisions, list(range(1, 2 + writers * rounds)))


class SqliteStoreTests(StoreTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresStoreTests(StoreTests, PostgresDatabase, unittest.TestCase):
    def test_two_accounts_with_equal_external_ids_do_not_affect_each_other(self) -> None:
        other = add_account(self.engine_)
        shared = new_id()
        self.write(ObjectChange("item", shared, None))
        self.write(ObjectChange("item", shared, None), account=other)
        self.write(ObjectChange("item", shared, 1))
        self.assertEqual(
            (revision(self.engine_, self.account, shared), revision(self.engine_, other, shared)), (2, 1)
        )
        self.assertEqual((head(self.engine_, self.account), head(self.engine_, other)), (2, 1))
        self.assertEqual(feed(self.engine_, other), [(1, 1, "item", shared, 1)])
        # Preconditions are checked against the writer's own account only.
        self.write(ObjectChange("item", shared, 1), account=other)
        with self.assertRaises(PreconditionFailed) as caught:
            self.write(ObjectChange("item", shared, 1), account=other)
        self.assertEqual(caught.exception.conflicts, [("item", shared, 2)])
        self.assertEqual(revision(self.engine_, self.account, shared), 2)

    def test_writers_of_different_accounts_do_not_wait_for_each_other(self) -> None:
        other = add_account(self.engine_)
        with account_transaction(self.engine_, self.account, 1) as held:
            held.publish([ObjectChange("item", new_id(), None)])
            # The account lock is a row lock: another account's writer commits while this one is open.
            with account_transaction(self.engine(), other, 1) as transaction:
                transaction.publish([ObjectChange("item", new_id(), None)])
            self.assertEqual(head(self.engine_, other), 1)
        self.assertEqual(head(self.engine_, self.account), 1)


if __name__ == "__main__":
    unittest.main()
