"""The full backup a server start writes before it migrates an older database, on SQLite and PostgreSQL."""

import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from unittest import mock

from sqlalchemy import Engine, inspect, text

from inventory_server import backups, restores
from inventory_server.cli import prepare
from inventory_server.configuration import ServerConfiguration
from inventory_server.database import (
    IncompatibleDatabase, head_revision, known_revisions, prepare_database, schema_status, upgrade_to, write_connection,
)
from inventory_server.logs import LOG_FILE
from inventory_server.root import MaintenanceBusy, hold_maintenance_lock

from server_dialects import (
    PYTHON, STAMP, PostgresDatabase, SqliteDatabase, add_account, add_object, feed_insert, new_id, requires_postgresql,
    run, serving, snapshot,
)
from test_server_backups import publish

PHOTO = b"photo"
# Tables whose rows a full restore takes over unchanged, apart from columns later revisions add.
KEPT = ("server_identity", "accounts", "account_profiles", "devices", "objects", "file_instances", "file_references")


class MigrationBackupTests:
    """Rules of both dialects; mixed with a database class."""

    def setUp(self) -> None:
        self.setUpDatabase()

    @property
    def target(self) -> Path:
        return self.root / "backups"

    def older(self, revision: str) -> Engine:
        """A database of ``revision`` with one account and every kind of captured row it can hold."""
        engine = self.engine()
        with write_connection(engine) as connection, connection.begin():
            upgrade_to(connection, revision)
        self.account = account = add_account(engine)
        if revision >= "0003":
            run(engine, "INSERT INTO account_profiles VALUES (:a, 'Home', 'home', 'active', :n)", a=account, n=STAMP)
        if revision >= "0004":
            run(engine, "INSERT INTO devices (id, account_id, name, secret_hash, created_at) VALUES (:d, :a, 'Phone', :h, :n)",
                d=new_id(), a=account, h="a" * 64, n=STAMP)
        if revision >= "0005":
            self.original = self.paths.originals / account / "files" / publish(engine, self.paths, account, PHOTO, new_id())
        if revision >= "0006":
            run(engine, feed_insert(1, 1, 1), a=account, i=add_object(engine, account))
        return engine

    def configuration(self) -> ServerConfiguration:
        url = self.url() if self.dialect == "postgresql" else None
        return ServerConfiguration(self.root, url, "127.0.0.1", 0, "INFO", free_space_reserve=0)

    def prepare(self, engine: Engine) -> dict[str, str]:
        output = io.StringIO()
        try:
            with redirect_stdout(output):
                return prepare(engine, self.paths, self.configuration())
        finally:
            self.events = [json.loads(line) for line in output.getvalue().splitlines()]

    def kept_rows(self, engine: Engine) -> dict[str, list[dict]]:
        """The rows of the ``KEPT`` tables the database has; devices without the suspension a restore sets."""
        with engine.connect() as connection:
            present = set(inspect(connection).get_table_names())
            rows = {
                table: [dict(row) for row in connection.execute(text(f"SELECT * FROM {table}")).mappings()]
                for table in KEPT if table in present
            }
        for device in rows.get("devices", []):
            device.pop("suspended_at", None)
        return rows

    def lose_the_server(self, engine: Engine) -> None:
        """Remove the database and all originals, so that a restore has only the archive."""
        engine.dispose()
        if self.dialect == "sqlite":
            for suffix in ("", "-wal", "-shm"):
                Path(f"{self.paths.database}{suffix}").unlink(missing_ok=True)
        else:
            run(engine, f'DROP SCHEMA "{self.schema}" CASCADE')
            run(engine, f'CREATE SCHEMA "{self.schema}"')
        shutil.rmtree(self.paths.originals)
        self.paths.originals.mkdir()

    def test_the_archive_of_every_older_revision_restores_into_this_version(self) -> None:
        for revision in known_revisions()[:-1]:
            with self.subTest(revision):
                self.setUpDatabase()
                engine = self.older(revision)
                expected = self.kept_rows(engine)
                result = self.prepare(engine)
                self.assertEqual((result["database"], schema_status(engine)), ("upgraded", "ok"))
                self.assertEqual(self.events, [{"event": "migration-backup", "from": revision, "to": head_revision()}])
                archive = self.target / result["backup"]
                self.assertEqual(list(self.target.iterdir()), [archive])
                manifest = backups.verify_backup(archive)
                self.assertEqual(
                    (manifest["kind"], manifest["origin"], manifest["schema_revision"], manifest["accounts"]),
                    ("full", "pre-migration", revision, [self.account]),
                )
                self.lose_the_server(engine)
                restored = restores.restore(self.configuration(), "full", archive, "full", io.StringIO())
                self.assertEqual(restored.accounts, {self.account: 2})
                self.assertEqual(schema_status(engine), "ok")
                actual = self.kept_rows(engine)
                for table, rows in expected.items():
                    self.assertEqual(
                        [{name: row[name] for name in old} for old, row in zip(rows, actual[table], strict=True)], rows, table,
                    )
                if revision >= "0005":
                    self.assertEqual(self.original.read_bytes(), PHOTO)

    def test_without_a_complete_backup_nothing_is_migrated(self) -> None:
        def damage() -> None:
            self.original.chmod(0o600)
            self.original.write_bytes(b"phot0")

        def lose() -> None:
            self.original.unlink()

        for message, change, condition in (
            ("too little free space", None, lambda: mock.patch.object(backups, "_free_bytes", return_value=0)),
            ("is damaged", damage, nullcontext),
            ("is missing", lose, nullcontext),
            ("Another backup or a restore is running", None, lambda: hold_maintenance_lock(self.paths, "backup")),
            ("Another backup or a restore is running", None, lambda: hold_maintenance_lock(self.paths, "restore")),
        ):
            with self.subTest(message):
                self.setUpDatabase()
                engine = self.older("0009")
                if change is not None:
                    change()
                state = snapshot(engine)
                with condition(), self.assertRaisesRegex((backups.BackupError, MaintenanceBusy), message):
                    self.prepare(engine)
                self.assertEqual(snapshot(engine), state)
                self.assertEqual(list(self.target.iterdir()) if self.target.exists() else [], [])

    def test_a_failed_migration_leaves_the_database_unchanged_and_no_archive(self) -> None:
        engine = self.older("0005")
        # Revision 0006 stops on objects, which no version wrote before it.
        run(engine, "INSERT INTO objects (account_id, kind, id, revision) VALUES (:a, 'item', :i, 1)",
            a=self.account, i=new_id())
        state = snapshot(engine)
        for _ in range(2):
            with self.assertRaisesRegex(IncompatibleDatabase, "objects is not empty"):
                self.prepare(engine)
            self.assertEqual(snapshot(engine), state)
            self.assertEqual(list(self.target.iterdir()), [])

    def test_a_failure_after_the_migration_was_committed_keeps_the_archive(self) -> None:
        engine = self.older("0009")

        def committed_then_failed(prepared: Engine) -> str:
            prepare_database(prepared)
            raise OSError("connection lost")

        with mock.patch("inventory_server.cli.prepare_database", committed_then_failed):
            with self.assertRaisesRegex(OSError, "connection lost"):
                self.prepare(engine)
        self.assertEqual(schema_status(engine), "ok")
        self.assertEqual([item.manifest["schema_revision"] for item in backups.list_backups(self.target)], ["0009"])

    def test_a_new_current_newer_or_foreign_database_gets_no_backup(self) -> None:
        engine = self.engine()
        self.assertEqual(self.prepare(engine), {"database": "initialized"})
        self.assertEqual(self.prepare(engine), {"database": "existing"})
        run(engine, "UPDATE alembic_version SET version_num = '9999'")
        with self.assertRaises(IncompatibleDatabase):
            self.prepare(engine)
        self.assertFalse(self.target.exists())
        self.setUpDatabase()
        engine = self.older("0009")
        run(engine, "UPDATE server_identity SET schema_family = 2")
        state = snapshot(engine)
        with self.assertRaisesRegex(IncompatibleDatabase, "another schema family"):
            self.prepare(engine)
        self.assertEqual(snapshot(engine), state)
        self.assertEqual(self.events, [])
        self.assertFalse(self.target.exists())

    def test_a_server_process_names_the_archive_when_it_is_ready(self) -> None:
        self.older("0009").dispose()
        environment = {**self.environment(), "INVENTORY_FREE_SPACE_RESERVE": "0"}
        earlier: list[dict] = []
        with serving("sync", self.root, environment, earlier) as ready:
            archive = self.target / ready["backup"]
            self.assertEqual(backups.verify_backup(archive)["origin"], "pre-migration")
        self.assertEqual(ready["database"], "upgraded")
        self.assertEqual(earlier, [{"event": "migration-backup", "from": "0009", "to": head_revision()}])
        log = (self.paths.logs / LOG_FILE).read_text()
        entries = {entry["message"]: entry for entry in map(json.loads, log.splitlines())}
        started = entries["Backup before the migration started"]
        self.assertEqual((started["from"], started["to"]), ("0009", head_revision()))
        self.assertEqual(entries["Database prepared"]["backup"], archive.name)
        for value in self.environment().values():
            self.assertNotIn(value, log + json.dumps([ready, *earlier]))
        with serving("sync", self.root, environment) as ready:
            self.assertEqual((ready["database"], "backup" in ready), ("existing", False))
        self.assertEqual(list(self.target.iterdir()), [archive])

    def test_a_server_process_without_a_complete_backup_stops_with_the_reason(self) -> None:
        engine = self.older("0009")
        self.original.unlink()
        state = snapshot(engine)
        stopped = subprocess.run(
            [sys.executable, "-m", "inventory_server.sync", "--data-root", str(self.root), "--port", "0"],
            cwd=PYTHON, capture_output=True, text=True, timeout=60, env={**os.environ, **self.environment()},
        )
        self.assertEqual(stopped.returncode, 1)
        self.assertRegex(stopped.stderr, r"\AServer startup failed: The backup before the database upgrade failed, "
                                         r"so nothing was upgraded: The stored original \S+ of account \S+ is missing\.\n\Z")
        self.assertEqual(snapshot(engine), state)


class SqliteMigrationBackupTests(MigrationBackupTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresMigrationBackupTests(MigrationBackupTests, PostgresDatabase, unittest.TestCase):
    pass


if __name__ == "__main__":
    unittest.main()
