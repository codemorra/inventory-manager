"""Verify the server schema family and its migration on SQLite and PostgreSQL."""

import http.client
import json
import shutil
import unittest
import warnings
import uuid
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, Integer, inspect, text
from sqlalchemy.exc import IntegrityError

from inventory_local.database import IncompatibleDatabase as LocalIncompatibleDatabase
from inventory_local.database import load_migrations, prepare_database as prepare_local_database
from inventory_server.database import (
    IncompatibleDatabase, create_database_engine, prepare_database, schema_status, write_connection,
)
from inventory_server.schema import OBJECT_KINDS, SCHEMA_FAMILY, SQLITE_SINGLE_ACCOUNT_INDEX, metadata

from inventory_server.root import ServerPaths, create_directories
from server_dialects import PostgresDatabase, SqliteDatabase, requires_postgresql, serving

BACKEND = Path(__file__).resolve().parents[2]
FIXTURE = BACKEND / "test" / "fixtures" / "compatibility-1.1.0" / "inventory.db"
STAMP = "2026-12-15T00:00:00.000Z"
TABLES = {"alembic_version", "server_identity", "accounts", "account_data", "objects", "feed_entries"}


def new_id() -> str:
    return str(uuid.uuid4())


def run(engine: Engine, statement: str, **parameters) -> None:
    """Execute one write statement in its own committed transaction."""
    with write_connection(engine) as connection, connection.begin():
        connection.execute(text(statement), parameters)


def add_account(engine: Engine, account: str | None = None) -> str:
    """Create an account with its data row (generation 1, empty feed)."""
    account = account or new_id()
    with write_connection(engine) as connection, connection.begin():
        connection.execute(text("INSERT INTO accounts (id, created_at) VALUES (:id, :now)"), {"id": account, "now": STAMP})
        connection.execute(
            text(
                "INSERT INTO account_data (account_id, data_id, generation, feed_head, retained_after) "
                "VALUES (:id, :data, 1, 0, 0)"
            ),
            {"id": account, "data": new_id()},
        )
    return account


def add_object(engine: Engine, account: str, kind: str = "item", object_id: str | None = None) -> str:
    object_id = object_id or new_id()
    run(engine, "INSERT INTO objects (account_id, kind, id, revision) VALUES (:a, :k, :i, 1)", a=account, k=kind, i=object_id)
    return object_id


@contextmanager
def reflection() -> Iterator[None]:
    """Reflect the SQLite-only expression index without its warning; the tests check that index by behaviour."""
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Skipped unsupported reflection of expression-based index")
        yield


def structure(engine: Engine) -> dict:
    """Dialect-neutral description of tables, columns, keys and indexes."""
    with reflection(), engine.connect() as connection:
        inspector = inspect(connection)
        result = {}
        for table in sorted(inspector.get_table_names()):
            result[table] = {
                "columns": sorted(
                    (column["name"], column["nullable"], isinstance(column["type"], Integer))
                    for column in inspector.get_columns(table)
                ),
                "primary_key": inspector.get_pk_constraint(table)["constrained_columns"],
                "foreign_keys": sorted(
                    (key["name"], tuple(key["constrained_columns"]), key["referred_table"], tuple(key["referred_columns"]))
                    for key in inspector.get_foreign_keys(table)
                ),
                "unique": sorted(
                    (item["name"], tuple(item["column_names"])) for item in inspector.get_unique_constraints(table)
                ),
            }
        return result


def snapshot(engine: Engine) -> dict:
    """Table names, structure and every row of every table, to prove that a refused start changed nothing."""
    with engine.connect() as connection:
        tables = sorted(inspect(connection).get_table_names())
        rows = {table: sorted(map(tuple, connection.execute(text(f'SELECT * FROM "{table}"')))) for table in tables}
    return {"structure": structure(engine), "rows": rows}


class SchemaTests:
    """The tests of both dialects; mixed with a database class that supplies ``engine()``."""

    def setUp(self) -> None:
        self.setUpDatabase()

    def prepared(self) -> Engine:
        engine = self.engine()
        self.assertEqual(prepare_database(engine), "initialized")
        return engine

    def test_empty_database_is_initialized_and_a_restart_keeps_identity(self) -> None:
        engine = self.engine()
        self.assertEqual(schema_status(engine), "missing")
        self.assertEqual(prepare_database(engine), "initialized")
        self.assertEqual(schema_status(engine), "ok")
        with engine.connect() as connection:
            self.assertEqual(set(inspect(connection).get_table_names()), TABLES)
            identity = connection.execute(text("SELECT * FROM server_identity")).all()
        self.assertEqual(len(identity), 1)
        self.assertEqual((identity[0].singleton, identity[0].schema_family), (1, SCHEMA_FAMILY))
        before = snapshot(engine)
        restarted = self.engine()
        self.assertEqual(prepare_database(restarted), "existing")
        self.assertEqual(snapshot(restarted), before)

    def test_the_migration_creates_what_the_metadata_describes(self) -> None:
        engine = self.prepared()
        with reflection(), engine.connect() as connection:
            context = MigrationContext.configure(
                connection, opts={"include_object": lambda obj, name, kind, *_: name != SQLITE_SINGLE_ACCOUNT_INDEX}
            )
            self.assertEqual(compare_metadata(context, metadata), [])

    def refused_after(self, statement: str) -> None:
        engine = self.prepared()
        run(engine, statement)
        before = snapshot(engine)
        with self.assertRaises(IncompatibleDatabase):
            prepare_database(self.engine())
        self.assertEqual(schema_status(engine), "unsupported")
        self.assertEqual(snapshot(engine), before)

    def test_an_unknown_revision_is_refused_without_change(self) -> None:
        self.refused_after("UPDATE alembic_version SET version_num = '9999'")

    def test_a_foreign_schema_family_is_refused_without_change(self) -> None:
        self.refused_after(f"UPDATE server_identity SET schema_family = {SCHEMA_FAMILY + 1}")

    def test_a_database_with_other_content_is_refused_without_change(self) -> None:
        engine = self.engine()
        run(engine, "CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        run(engine, "INSERT INTO notes (id, body) VALUES (1, 'mine')")
        before = snapshot(engine)
        with self.assertRaisesRegex(IncompatibleDatabase, "other content"):
            prepare_database(engine)
        self.assertEqual(snapshot(engine), before)
        self.assertEqual(schema_status(engine), "missing")

    def test_a_local_database_is_refused_without_change(self) -> None:
        engine = self.engine()
        run(engine, "CREATE TABLE __drizzle_migrations (id INTEGER PRIMARY KEY, hash TEXT NOT NULL)")
        before = snapshot(engine)
        with self.assertRaisesRegex(IncompatibleDatabase, "Local database"):
            prepare_database(engine)
        self.assertEqual(snapshot(engine), before)

    def test_concurrent_first_starts_create_one_schema(self) -> None:
        engines = [self.engine() for _ in range(4)]
        barrier = Barrier(len(engines))

        def start(engine: Engine) -> str:
            barrier.wait()
            return prepare_database(engine)

        with ThreadPoolExecutor(len(engines)) as threads:
            states = sorted(threads.map(start, engines))
        self.assertEqual(states, ["existing", "existing", "existing", "initialized"])
        with engines[0].connect() as connection:
            self.assertEqual(connection.execute(text("SELECT count(*) FROM server_identity")).scalar_one(), 1)

    def test_sync_and_full_use_the_same_database_and_keep_the_server_identity(self) -> None:
        identities = []
        for profile, expected in (("sync", "initialized"), ("full", "existing"), ("sync", "existing")):
            with serving(profile, self.root, self.environment()) as readiness:
                self.assertEqual((readiness["profile"], readiness["database"]), (profile, expected))
                with closing(http.client.HTTPConnection("127.0.0.1", readiness["port"], timeout=5)) as client:
                    client.request("GET", "/health/ready")
                    response = client.getresponse()
                    self.assertEqual((response.status, json.load(response)["profile"]), (200, profile))
            with self.engine().connect() as connection:
                identities.append(connection.execute(text("SELECT id FROM server_identity")).scalars().all())
        self.assertEqual(len(identities[0]), 1)
        self.assertEqual(identities[0], identities[1])
        self.assertEqual(identities[0], identities[2])

    def test_constraints_reject_invalid_rows_on_direct_writes(self) -> None:
        engine = self.prepared()
        account = add_account(engine)
        item = add_object(engine, account, "item")
        insert_object = "INSERT INTO objects (account_id, kind, id, revision, deleted) VALUES (:a, :k, :i, :r, :d)"
        valid = {"a": account, "k": "item", "i": new_id(), "r": 1, "d": 0}
        for name, statement, parameters in (
            ("upper-case id", "INSERT INTO accounts (id, created_at) VALUES (:i, :n)", {"i": new_id().upper(), "n": STAMP}),
            ("short id", "INSERT INTO accounts (id, created_at) VALUES ('abc', :n)", {"n": STAMP}),
            ("second identity", "INSERT INTO server_identity VALUES (2, :i, 1, :n)", {"i": new_id(), "n": STAMP}),
            ("generation 0", "UPDATE account_data SET generation = 0", {}),
            ("negative head", "UPDATE account_data SET feed_head = -1", {}),
            ("retained beyond head", "UPDATE account_data SET retained_after = 1", {}),
            ("duplicate data id", "INSERT INTO account_data SELECT :a, data_id, 1, 0, 0 FROM account_data", {"a": new_id()}),
            ("unknown kind", insert_object, {**valid, "k": "folder"}),
            ("revision 0", insert_object, {**valid, "r": 0}),
            ("deleted 2", insert_object, {**valid, "d": 2}),
            ("object without account", insert_object, {**valid, "a": new_id()}),
            ("object twice", insert_object, {**valid, "i": item}),
            ("feed entry without object", "INSERT INTO feed_entries VALUES (:a, 1, 1, 'item', :i, 1)", {"a": account, "i": new_id()}),
            ("feed position 0", "INSERT INTO feed_entries VALUES (:a, 1, 0, 'item', :i, 1)", {"a": account, "i": item}),
            ("feed generation 0", "INSERT INTO feed_entries VALUES (:a, 0, 1, 'item', :i, 1)", {"a": account, "i": item}),
            ("feed of an unknown account", "INSERT INTO feed_entries VALUES (:a, 1, 1, 'item', :i, 1)", {"a": new_id(), "i": item}),
        ):
            with self.subTest(name), self.assertRaises(IntegrityError):
                run(engine, statement, **parameters)
        # The same rows are accepted once valid, so the rejections above are caused by the constraints.
        for kind in OBJECT_KINDS:
            add_object(engine, account, kind)
        run(engine, "INSERT INTO feed_entries VALUES (:a, 1, 1, 'item', :i, 1)", a=account, i=item)
        with self.assertRaises(IntegrityError):
            run(engine, "INSERT INTO feed_entries VALUES (:a, 1, 1, 'item', :i, 2)", a=account, i=item)


class SqliteSchemaTests(SchemaTests, SqliteDatabase, unittest.TestCase):
    def test_every_connection_enforces_foreign_keys_and_waits_for_locks(self) -> None:
        engine = self.prepared()
        with engine.connect() as connection:
            self.assertEqual(connection.execute(text("PRAGMA foreign_keys")).scalar_one(), 1)
            self.assertEqual(connection.execute(text("PRAGMA journal_mode")).scalar_one(), "wal")
            self.assertEqual(connection.execute(text("PRAGMA busy_timeout")).scalar_one(), 10000)

    def test_a_second_account_is_prevented_even_under_parallel_creation(self) -> None:
        engines = [self.engine() for _ in range(6)]
        self.assertEqual(prepare_database(engines[0]), "initialized")
        barrier = Barrier(len(engines))

        def create(engine: Engine) -> bool:
            barrier.wait()
            try:
                add_account(engine)
            except IntegrityError:
                return False
            return True

        with ThreadPoolExecutor(len(engines)) as threads:
            outcomes = list(threads.map(create, engines))
        self.assertEqual(outcomes.count(True), 1)
        with engines[0].connect() as connection:
            self.assertEqual(connection.execute(text("SELECT count(*) FROM accounts")).scalar_one(), 1)
            self.assertEqual(connection.execute(text("SELECT count(*) FROM account_data")).scalar_one(), 1)

    def test_a_local_database_file_is_refused_unchanged_and_local_refuses_a_server_database(self) -> None:
        shutil.copyfile(FIXTURE, self.paths.database)
        before = self.paths.database.read_bytes()
        with self.assertRaisesRegex(IncompatibleDatabase, "Local database"):
            prepare_database(self.engine())
        self.assertEqual(self.paths.database.read_bytes(), before)
        self.paths.database.unlink()
        for suffix in ("-wal", "-shm"):
            Path(f"{self.paths.database}{suffix}").unlink(missing_ok=True)
        engine = self.engine()
        prepare_database(engine)
        before = snapshot(engine)
        with self.assertRaises(LocalIncompatibleDatabase):
            prepare_local_database(self.paths.database, load_migrations(BACKEND / "drizzle"))
        self.assertEqual(snapshot(engine), before)


@requires_postgresql
class PostgresSchemaTests(SchemaTests, PostgresDatabase, unittest.TestCase):
    def test_the_structure_equals_the_sqlite_structure(self) -> None:
        postgres = self.prepared()
        folder = Path(self.enterContext(TemporaryDirectory()))
        paths = ServerPaths(folder)
        create_directories(paths)
        sqlite = create_database_engine(paths, None)
        self.addCleanup(sqlite.dispose)
        prepare_database(sqlite)
        self.assertEqual(structure(postgres), structure(sqlite))

    def test_equal_external_ids_in_two_accounts_create_no_cross_references(self) -> None:
        engine = self.prepared()
        first, second = add_account(engine), add_account(engine)
        shared, only_first = new_id(), new_id()
        for account in (first, second):
            add_object(engine, account, "item", shared)
        add_object(engine, first, "item", only_first)
        run(engine, "INSERT INTO feed_entries VALUES (:a, 1, 1, 'item', :i, 1)", a=first, i=shared)
        run(engine, "INSERT INTO feed_entries VALUES (:a, 1, 1, 'item', :i, 1)", a=second, i=shared)
        with self.assertRaises(IntegrityError):
            run(engine, "INSERT INTO feed_entries VALUES (:a, 1, 2, 'item', :i, 1)", a=second, i=only_first)
        with engine.connect() as connection:
            rows = connection.execute(text("SELECT account_id, object_id FROM feed_entries ORDER BY account_id")).all()
        self.assertEqual(sorted((row.account_id, row.object_id) for row in rows), sorted([(first, shared), (second, shared)]))

    def test_account_data_of_another_account_cannot_be_hijacked(self) -> None:
        engine = self.prepared()
        first, second = add_account(engine), add_account(engine)
        with self.assertRaises(IntegrityError):
            run(engine, "UPDATE account_data SET data_id = (SELECT data_id FROM account_data WHERE account_id = :a) WHERE account_id = :b", a=first, b=second)


if __name__ == "__main__":
    unittest.main()
