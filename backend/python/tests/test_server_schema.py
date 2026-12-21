"""Verify the server schema family and its migration on SQLite and PostgreSQL."""

import http.client
import json
import shutil
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import mock

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError

from inventory_local.database import IncompatibleDatabase as LocalIncompatibleDatabase
from inventory_local.database import load_migrations, prepare_database as prepare_local_database
from inventory_server import database
from inventory_server.database import (
    SCRIPTS, IncompatibleDatabase, create_database_engine, prepare_database, schema_status, write_connection,
)
from inventory_server.root import ServerPaths, create_directories
from inventory_server.schema import OBJECT_KINDS, SCHEMA_FAMILY, SQLITE_SINGLE_ACCOUNT_INDEX, metadata

from server_dialects import (
    OBJECT_INSERT, PostgresDatabase, SqliteDatabase, add_account, add_object, feed_insert, new_id, reflection,
    requires_postgresql, run, serving, snapshot, structure, STAMP,
)

BACKEND = Path(__file__).resolve().parents[2]
FIXTURE = BACKEND / "test" / "fixtures" / "compatibility-1.1.0" / "inventory.db"
TABLES = {"alembic_version", "server_identity", "accounts", "account_data", "objects", "feed_entries"}
DOMAIN_TABLES = {
    "inventory_groups", "inventories", "inventory_fields", "inventory_field_options", "inventory_items",
    "inventory_item_values", "inventory_templates", "inventory_attachments", "inventory_views",
}
ACCESS_TABLES = {"account_profiles", "devices", "pairing_codes"}
FILE_TABLES = {"file_instances", "file_uploads", "file_references"}
SYNC_TABLES = {"sync_devices", "sync_receipts"}
SCHEDULE_TABLES = {"backup_schedule"}


def revision_of(engine: Engine) -> str:
    with engine.connect() as connection:
        return connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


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
            self.assertEqual(set(inspect(connection).get_table_names()), TABLES | DOMAIN_TABLES | ACCESS_TABLES | FILE_TABLES | SYNC_TABLES | SCHEDULE_TABLES)
            identity = connection.execute(text("SELECT * FROM server_identity")).all()
        self.assertEqual(len(identity), 1)
        self.assertEqual((identity[0].singleton, identity[0].schema_family), (1, SCHEMA_FAMILY))
        before = snapshot(engine)
        restarted = self.engine()
        self.assertEqual(prepare_database(restarted), "existing")
        self.assertEqual(snapshot(restarted), before)

    def migrated_to(self, revision: str) -> Engine:
        engine = self.engine()
        config = Config()
        config.set_main_option("script_location", str(SCRIPTS))
        with write_connection(engine) as connection, connection.begin():
            config.attributes["connection"] = connection
            command.upgrade(config, revision)
        return engine

    def test_a_database_at_the_first_revision_is_upgraded_and_keeps_its_data(self) -> None:
        engine = self.migrated_to("0001")
        add_account(engine)
        self.assertEqual(schema_status(engine), "unsupported")
        before = snapshot(engine)
        self.assertEqual(prepare_database(self.engine()), "upgraded")
        self.assertEqual(schema_status(engine), "ok")
        after = snapshot(engine)
        for table, rows in before["rows"].items():
            if table != "alembic_version":
                self.assertEqual(after["rows"][table], rows, table)
        self.assertEqual(
            set(after["rows"]) - set(before["rows"]), DOMAIN_TABLES | ACCESS_TABLES | FILE_TABLES | SYNC_TABLES | SCHEDULE_TABLES,
        )
        self.assertEqual(revision_of(engine), ScriptDirectory(str(SCRIPTS)).get_current_head())
        self.assertEqual(prepare_database(self.engine()), "existing")

    def add_0005_rows(self, engine: Engine) -> str:
        """An account with profile, device, pairing code and a published original, written at revision 0005."""
        account = add_account(engine)
        run(engine, "INSERT INTO account_profiles VALUES (:a, 'Home', 'home', 'active', :n)", a=account, n=STAMP)
        run(engine, "INSERT INTO devices (id, account_id, name, secret_hash, created_at) VALUES (:d, :a, 'Phone', :h, :n)",
            d=new_id(), a=account, h="a" * 64, n=STAMP)
        run(engine, "INSERT INTO pairing_codes VALUES (:h, :a, :n, :n)", h="b" * 64, a=account, n=STAMP)
        run(engine, "INSERT INTO file_instances VALUES (:a, :i, :s, 3, 'published', :n)", a=account, i=new_id(), s="c" * 64, n=STAMP)
        return account

    def test_a_database_at_revision_0005_is_upgraded_and_keeps_its_data(self) -> None:
        engine = self.migrated_to("0005")
        self.add_0005_rows(engine)
        before = snapshot(engine)
        self.assertEqual(prepare_database(self.engine()), "upgraded")
        after = snapshot(engine)
        for table, rows in before["rows"].items():
            if table != "alembic_version":
                kept = after["rows"][table]
                if table == "devices":
                    # Revision 0007 appends ``suspended_at``, empty for every existing device.
                    self.assertEqual({row[-1] for row in kept}, {None})
                    kept = [row[:-1] for row in kept]
                self.assertEqual(kept, rows, table)
        self.assertEqual(set(after["rows"]) - set(before["rows"]), SYNC_TABLES | SCHEDULE_TABLES)
        self.assertMatchesMetadata(engine)

    def test_an_upgrade_stops_unchanged_when_objects_or_feed_entries_exist(self) -> None:
        for table in ("objects", "feed_entries"):
            with self.subTest(table):
                self.setUpDatabase()
                engine = self.migrated_to("0005")
                account = self.add_0005_rows(engine)
                item = new_id()
                # Revision 0005 objects and feed entries have no documents yet.
                run(engine, "INSERT INTO objects (account_id, kind, id, revision) VALUES (:a, 'item', :i, 1)", a=account, i=item)
                if table == "feed_entries":
                    run(engine, "INSERT INTO feed_entries VALUES (:a, 1, 1, 'item', :i, 1)", a=account, i=item)
                before = snapshot(engine)
                with self.assertRaisesRegex(IncompatibleDatabase, f"{table} is not empty"):
                    prepare_database(self.engine())
                self.assertEqual(revision_of(engine), "0005")
                self.assertEqual(snapshot(engine), before)

    def test_the_migration_creates_what_the_metadata_describes(self) -> None:
        self.assertMatchesMetadata(self.prepared())

    def assertMatchesMetadata(self, engine: Engine) -> None:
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

    def test_restarts_use_the_same_database_and_keep_the_server_identity(self) -> None:
        identities = []
        for profile, expected in (("sync", "initialized"), ("sync", "existing"), ("sync", "existing")):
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
        insert_object = OBJECT_INSERT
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
            ("feed entry without object", feed_insert(1, 1, 1), {"a": account, "i": new_id()}),
            ("feed position 0", feed_insert(1, 0, 1), {"a": account, "i": item}),
            ("feed generation 0", feed_insert(0, 1, 1), {"a": account, "i": item}),
            ("feed of an unknown account", feed_insert(1, 1, 1), {"a": new_id(), "i": item}),
        ):
            with self.subTest(name), self.assertRaises(IntegrityError):
                run(engine, statement, **parameters)
        # The same rows are accepted once valid, so the rejections above are caused by the constraints.
        for kind in OBJECT_KINDS:
            add_object(engine, account, kind)
        run(engine, feed_insert(1, 1, 1), a=account, i=item)
        with self.assertRaises(IntegrityError):
            run(engine, feed_insert(1, 1, 2), a=account, i=item)

    def test_account_constraints_reject_invalid_rows_on_direct_writes(self) -> None:
        engine = self.prepared()
        account = add_account(engine)
        statement = (
            "INSERT INTO account_profiles (account_id, name, name_key, status, updated_at) VALUES (:a, 'n', :k, :s, :n)"
        )
        valid = {"a": account, "k": "n", "s": "active", "n": STAMP}
        for name, values in (("unknown status", {"s": "deleted"}), ("unknown account", {"a": new_id()})):
            with self.subTest(name), self.assertRaises(IntegrityError):
                run(engine, statement, **{**valid, **values})
        run(engine, statement, **valid)
        with self.assertRaises(IntegrityError):
            run(engine, statement, **valid)


def insert_domain(engine: Engine, table: str, account: str, **values) -> None:
    columns = {"id": new_id(), "created_at": STAMP, "updated_at": STAMP, **values}
    names = ", ".join(["account_id", *columns])
    marks = ", ".join(f":{name}" for name in ["account_id", *columns])
    run(engine, f"INSERT INTO {table} ({names}) VALUES ({marks})", account_id=account, **columns)


class DomainSchemaTests:
    """Constraints of the domain tables, hit with direct writes that bypass the adapter."""

    def test_domain_rows_need_their_parents_in_the_same_account_and_valid_flags(self) -> None:
        engine = self.prepared()
        account = add_account(engine)
        group, inventory, field, item = new_id(), new_id(), new_id(), new_id()
        insert_domain(engine, "inventory_groups", account, id=group, name="g")
        insert_domain(engine, "inventories", account, id=inventory, name="i", group_id=group)
        insert_domain(engine, "inventory_fields", account, id=field, inventory_id=inventory, name="f", field_type="text", position=0)
        insert_domain(engine, "inventory_items", account, id=item, inventory_id=inventory)
        for name, table, values in (
            ("unknown account", "inventory_groups", {"name": "x", "_account": new_id()}),
            ("missing group", "inventories", {"name": "x", "group_id": new_id()}),
            ("missing inventory", "inventory_fields", {"inventory_id": new_id(), "name": "x", "field_type": "text", "position": 0}),
            ("bad flag", "inventory_fields", {"inventory_id": inventory, "name": "x", "field_type": "text", "position": 0, "is_required": 2}),
            ("missing item", "inventory_item_values", {"item_id": new_id(), "field_id": field, "ordinal": 1}),
            ("missing field", "inventory_item_values", {"item_id": item, "field_id": new_id(), "ordinal": 1}),
            ("revision 0", "inventory_items", {"inventory_id": inventory, "revision": 0}),
            ("template revision 0", "inventory_templates", {"name": "x", "fields": "[]", "revision": 0}),
            ("bad purged flag", "inventory_attachments", {"inventory_id": inventory, "field_id": field, "filename": "f", "media_type": "m", "byte_size": 1, "ordinal": 1, "storage_purged": 3}),
        ):
            with self.subTest(name), self.assertRaises(IntegrityError):
                values = dict(values)
                insert_domain(engine, table, values.pop("_account", account), **values)
        insert_domain(engine, "inventory_item_values", account, item_id=item, field_id=field, ordinal=1)
        with self.assertRaises(IntegrityError):
            insert_domain(engine, "inventory_item_values", account, item_id=item, field_id=field, ordinal=1)
        insert_domain(engine, "inventory_attachments", account, inventory_id=inventory, field_id=field, filename="f", media_type="m", byte_size=2**40, ordinal=1)
        with self.assertRaises(IntegrityError):
            insert_domain(engine, "inventory_attachments", account, inventory_id=inventory, field_id=field, filename="g", media_type="m", byte_size=1, ordinal=1)

    def test_deleting_an_inventory_removes_its_saved_view(self) -> None:
        engine = self.prepared()
        account = add_account(engine)
        inventory = new_id()
        insert_domain(engine, "inventories", account, id=inventory, name="i")
        run(engine, "INSERT INTO inventory_views (account_id, inventory_id, preferences) VALUES (:a, :i, '{}')", a=account, i=inventory)
        run(engine, "DELETE FROM inventories WHERE id = :i", i=inventory)
        with engine.connect() as connection:
            self.assertEqual(connection.execute(text("SELECT count(*) FROM inventory_views")).scalar_one(), 0)


class SqliteSchemaTests(DomainSchemaTests, SchemaTests, SqliteDatabase, unittest.TestCase):
    def test_the_wal_switch_waits_for_a_write_transaction_of_another_connection(self) -> None:
        with closing(sqlite3.connect(self.paths.database, autocommit=True, check_same_thread=False)) as holder:
            holder.execute("CREATE TABLE t (x)")
            # Hold the write lock with a read, the state in which SQLite refuses a journal switch at once.
            holder.execute("BEGIN IMMEDIATE")
            holder.execute("SELECT * FROM t").fetchall()
            engine = self.engine()
            with mock.patch.object(database, "WAL_SWITCH_SECONDS", 0), self.assertRaises(sqlite3.OperationalError):
                database._switch_to_wal(engine)
            threading.Timer(0.3, holder.execute, ("COMMIT",)).start()
            database._switch_to_wal(engine)
        with closing(sqlite3.connect(self.paths.database)) as fresh:
            self.assertEqual(fresh.execute("PRAGMA journal_mode").fetchone()[0], "wal")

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
class PostgresSchemaTests(DomainSchemaTests, SchemaTests, PostgresDatabase, unittest.TestCase):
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
        run(engine, feed_insert(1, 1, 1), a=first, i=shared)
        run(engine, feed_insert(1, 1, 1), a=second, i=shared)
        with self.assertRaises(IntegrityError):
            run(engine, feed_insert(1, 2, 1), a=second, i=only_first)
        with engine.connect() as connection:
            rows = connection.execute(text("SELECT account_id, object_id FROM feed_entries ORDER BY account_id")).all()
        self.assertEqual(sorted((row.account_id, row.object_id) for row in rows), sorted([(first, shared), (second, shared)]))

    def test_a_domain_row_cannot_reference_a_parent_of_another_account(self) -> None:
        engine = self.prepared()
        first, second = add_account(engine), add_account(engine)
        group, inventory = new_id(), new_id()
        insert_domain(engine, "inventory_groups", first, id=group, name="g")
        insert_domain(engine, "inventories", first, id=inventory, name="i", group_id=group)
        # The same IDs are fine in another account, but only with their own parents.
        insert_domain(engine, "inventory_groups", second, id=group, name="g")
        insert_domain(engine, "inventories", second, id=inventory, name="i", group_id=group)
        other_group = new_id()
        insert_domain(engine, "inventory_groups", first, id=other_group, name="h")
        with self.assertRaises(IntegrityError):
            insert_domain(engine, "inventories", second, name="x", group_id=other_group)
        insert_domain(engine, "inventory_items", second, inventory_id=inventory)
        with self.assertRaises(IntegrityError):
            run(engine, "UPDATE inventories SET group_id = :g WHERE account_id = :a AND id = :i", g=other_group, a=second, i=inventory)

    def test_account_data_of_another_account_cannot_be_hijacked(self) -> None:
        engine = self.prepared()
        first, second = add_account(engine), add_account(engine)
        with self.assertRaises(IntegrityError):
            run(engine, "UPDATE account_data SET data_id = (SELECT data_id FROM account_data WHERE account_id = :a) WHERE account_id = :b", a=first, b=second)

    def test_a_name_key_is_unique_across_accounts(self) -> None:
        engine = self.prepared()
        statement = (
            "INSERT INTO account_profiles (account_id, name, name_key, status, updated_at) "
            "VALUES (:a, 'Name', 'name', 'active', :n)"
        )
        run(engine, statement, a=add_account(engine), n=STAMP)
        with self.assertRaises(IntegrityError):
            run(engine, statement, a=add_account(engine), n=STAMP)


if __name__ == "__main__":
    unittest.main()
