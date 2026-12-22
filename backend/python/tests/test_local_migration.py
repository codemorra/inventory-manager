"""Local schema states, the migration through a verified working copy, and restores of old and new backups."""

import hashlib
import io
import json
import shutil
import sqlite3
import time
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from asgi import WRITE_HEADERS, request
from inventory_local.attachments import ManagedOriginals
from inventory_local.database import (
    IncompatibleDatabase, SchemaState, build_schema, connect, content_fingerprint, head_state, inspect_schema,
    local_revisions, open_schema, table_columns,
)
from inventory_local.migration import prepare_database, working_copy
from inventory_local.sqlite import SqliteStore
from inventory_local.upgrade_backup import BACKUP_DIRECTORY, UpgradeBackupFailed
from inventory_server.database import create_sqlite_engine, prepare_database as prepare_server_database
from test_backups import BackupFixture
from test_startup import FIXTURE, MIGRATIONS

HEAD = head_state(MIGRATIONS)
DRIZZLE_HEAD = SchemaState(len(MIGRATIONS), None)
CORPUS_ATTACHMENT = "96ed90f9-7741-4fec-9686-2feb01d46091"
STAMP = "2026-12-21T00:00:00.000Z"


class Crash(BaseException):
    """A process that ends at once, without cleanup."""


def state_of(path: Path) -> SchemaState:
    with closing(sqlite3.connect(path, autocommit=True)) as db:
        return inspect_schema(db, MIGRATIONS)


def content(path: Path, like: Path | None = None) -> str:
    """The content fingerprint of ``path`` over the tables and columns of ``like`` (default: its own)."""
    with closing(sqlite3.connect(like or path, autocommit=True)) as reference:
        tables = table_columns(reference)
    with closing(sqlite3.connect(path, autocommit=True)) as db:
        return content_fingerprint(db, tables)


def dump(path: Path) -> list[str]:
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        return list(db.iterdump())


def schema_backups(root: Path) -> list[Path]:
    directory = root / BACKUP_DIRECTORY
    return sorted(path for path in directory.iterdir() if path.name.startswith("schema-")) if directory.is_dir() else []


class SchemaStateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "inventory.db"
        (self.root / "attachments").mkdir()

    def open(self, **options) -> str:
        return prepare_database(self.path, MIGRATIONS, root=self.root, attachments=self.root / "attachments", **options)

    def test_every_supported_state_is_recognized_and_migrated_to_head(self) -> None:
        states = [SchemaState(count, None) for count in range(1, len(MIGRATIONS) + 1)]
        states += [SchemaState(len(MIGRATIONS), revision) for revision in local_revisions()]
        for state in states:
            with self.subTest(state.name):
                self.path.unlink(missing_ok=True)
                with open_schema(self.path) as (connection, driver):
                    driver.execute("BEGIN")
                    build_schema(connection, MIGRATIONS, state)
                    driver.execute("COMMIT")
                self.assertEqual(state_of(self.path), state)
                self.assertEqual(self.open(), "existing" if state == HEAD else "upgraded")
                self.assertEqual(state_of(self.path), HEAD)
        self.path.unlink()
        self.assertEqual(self.open(), "initialized")
        self.assertEqual(state_of(self.path), HEAD)

    def test_sync_state_at_revision_0005_is_kept_and_has_no_prior_documents(self) -> None:
        with open_schema(self.path) as (connection, driver):
            driver.execute("BEGIN")
            build_schema(connection, MIGRATIONS, SchemaState(len(MIGRATIONS), "0005"))
            driver.execute("COMMIT")
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.execute(
                "INSERT INTO sync_base VALUES ('group', 'a0000000-0000-4000-8000-000000000001', '{}', ?, 0)", ("0" * 64,),
            )
        self.assertEqual(self.open(), "upgraded")
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            rows = db.execute("SELECT kind, object_id, document, deleted, prior_document FROM sync_base").fetchall()
        self.assertEqual(rows, [("group", "a0000000-0000-4000-8000-000000000001", "{}", 0, None)])

    def refused(self, prepare, message: str) -> None:
        """``prepare(path)`` makes a database that must be refused without any change."""
        self.path.unlink(missing_ok=True)
        prepare(self.path)
        before = self.path.read_bytes()
        with self.assertRaisesRegex(IncompatibleDatabase, message):
            self.open()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(schema_backups(self.root), [])
        self.assertFalse(working_copy(self.path).exists())

    def test_unknown_newer_foreign_or_changed_databases_are_refused_unchanged(self) -> None:
        def migrated(change: str):
            def prepare(path: Path) -> None:
                shutil.copyfile(FIXTURE, path)
                prepare_database(path, MIGRATIONS, root=self.root, attachments=self.root / "attachments")
                for backup in schema_backups(self.root):
                    shutil.rmtree(backup)
                with closing(connect(path)) as db:
                    db.execute(change)
            return prepare

        def corpus(change: str):
            def prepare(path: Path) -> None:
                shutil.copyfile(FIXTURE, path)
                with closing(connect(path)) as db:
                    db.execute(change)
            return prepare

        def server(path: Path) -> None:
            engine = create_sqlite_engine(path)
            prepare_server_database(engine)
            engine.dispose()

        for name, prepare, message in (
            ("newer revision", migrated("UPDATE alembic_version SET version_num = '9999'"), "newer or unknown"),
            ("changed schema", migrated("CREATE INDEX extra ON sync_base (document)"), "schema or Drizzle"),
            ("revision without its tables", corpus("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL, "
                                                   "CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"),
             "newer or unknown"),
            ("changed ledger", corpus("UPDATE __drizzle_migrations SET hash = 'x' WHERE rowid = 1"), "schema or Drizzle"),
            ("server database", server, "not a Local database"),
        ):
            with self.subTest(name):
                self.refused(prepare, message)


class MigrationFlowTest(unittest.TestCase):
    """The 1.1.0 corpus database in a data root, migrated at start."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.attachments = self.root / "data" / "attachments"
        self.attachments.mkdir(parents=True)
        self.path = self.root / "data" / "inventory.db"
        shutil.copyfile(FIXTURE, self.path)
        shutil.copyfile(FIXTURE.parent / "attachment.txt", self.attachments / f"{CORPUS_ATTACHMENT}.blob")
        self.original = self.path.read_bytes()
        self.content = content(self.path)

    def open(self, **options) -> str:
        return prepare_database(self.path, MIGRATIONS, root=self.root, attachments=self.attachments, **options)

    def test_the_corpus_is_migrated_with_a_verified_upgrade_backup_that_is_the_way_back(self) -> None:
        legacy = dump(self.path)
        with self.assertLogs("inventory_local", "INFO") as logs:
            self.assertEqual(self.open(), "upgraded")
        self.assertEqual(state_of(self.path), HEAD)
        self.assertEqual(content(self.path, like=FIXTURE), self.content)
        [backup] = schema_backups(self.root)
        self.assertRegex(backup.name, r"\Aschema-drizzle-0009-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\Z")
        manifest = json.loads((backup / "manifest.json").read_text())
        database = backup / "inventory.db"
        self.assertEqual(
            (manifest["kind"], manifest["from"], manifest["to"], manifest["content_sha256"]),
            ("schema", "drizzle-0009", HEAD.name, self.content),
        )
        self.assertEqual(manifest["files"], [{
            "path": "inventory.db", "byte_size": database.stat().st_size,
            "sha256": hashlib.sha256(database.read_bytes()).hexdigest(),
        }])
        # The way back: the backup is the Drizzle-head database 1.1.0 and the earlier Python Local accept.
        self.assertEqual(dump(database), legacy)
        self.assertEqual(state_of(database), DRIZZLE_HEAD)
        self.assertIn(f"Database schema migrated from drizzle-0009 to {HEAD.name}; content {self.content} before, "
                      f"{self.content} after", logs.output[0])
        self.assertFalse(working_copy(self.path).exists())
        self.assertEqual(self.open(), "existing")
        self.assertEqual(len(schema_backups(self.root)), 1)

    def test_a_crash_at_any_step_keeps_the_old_database_or_the_complete_new_one(self) -> None:
        for step in ("copied", "migrated", "backed-up", "replaced"):
            with self.subTest(step):
                for backup in schema_backups(self.root):
                    shutil.rmtree(backup)
                shutil.copyfile(FIXTURE, self.path)

                def crash(current: str) -> None:
                    if current == step:
                        raise Crash()

                with self.assertRaises(Crash):
                    self.open(fault=crash)
                if step == "replaced":
                    self.assertEqual(state_of(self.path), HEAD)
                    self.assertEqual(self.open(), "existing")
                else:
                    self.assertEqual(self.path.read_bytes(), self.original)
                    self.assertEqual(self.open(), "upgraded")
                self.assertEqual(state_of(self.path), HEAD)
                self.assertEqual(content(self.path, like=FIXTURE), self.content)
                self.assertFalse(working_copy(self.path).exists())
                # A backup published before the crash stays; the repeated run writes its own.
                self.assertEqual(len(schema_backups(self.root)), 2 if step == "backed-up" else 1)

    def test_missing_space_or_a_failed_step_changes_nothing(self) -> None:
        with self.assertRaisesRegex(UpgradeBackupFailed, "not enough free space"):
            self.open(free_space=lambda _path: 0)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(schema_backups(self.root), [])

        def failing(current: str) -> None:
            if current == "migrated":
                raise OSError("Synthetic failure")

        with self.assertRaisesRegex(OSError, "Synthetic failure"):
            self.open(fault=failing)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(schema_backups(self.root), [])
        self.assertFalse(working_copy(self.path).exists())

    def test_bound_attachments_without_hash_get_the_hash_of_their_original_or_are_reported(self) -> None:
        digest = hashlib.sha256((FIXTURE.parent / "attachment.txt").read_bytes()).hexdigest()
        for name, present in (("original present", True), ("original missing", False)):
            with self.subTest(name):
                for backup in schema_backups(self.root):
                    shutil.rmtree(backup)
                shutil.copyfile(FIXTURE, self.path)
                with closing(connect(self.path)) as db:
                    db.execute("UPDATE inventory_attachments SET sha256 = NULL")
                original = self.attachments / f"{CORPUS_ATTACHMENT}.blob"
                if not present:
                    original.unlink()
                before = content(self.path)
                self.assertEqual(self.open(), "upgraded")
                with closing(connect(self.path)) as db:
                    stored = db.execute("SELECT sha256 FROM inventory_attachments").fetchone()[0]
                    reports = db.execute("SELECT kind, object_id, problem FROM sync_integrity_reports").fetchall()
                manifest = json.loads((schema_backups(self.root)[0] / "manifest.json").read_text())
                self.assertEqual(manifest["content_sha256"], before)
                if present:
                    self.assertEqual((stored, reports), (digest, []))
                    self.assertNotEqual(content(self.path, like=FIXTURE), before)
                else:
                    self.assertEqual((stored, reports), (None, [("attachment", CORPUS_ATTACHMENT, "original-missing")]))
                    self.assertEqual(content(self.path, like=FIXTURE), before)
                shutil.copyfile(FIXTURE.parent / "attachment.txt", original)


def rewrite_backup(archive: bytes, change: str) -> bytes:
    """The archive with ``change`` applied to its database and the manifest updated."""
    with TemporaryDirectory() as directory:
        database = Path(directory) / "inventory.db"
        source = zipfile.ZipFile(io.BytesIO(archive))
        database.write_bytes(source.read("inventory.db"))
        with closing(sqlite3.connect(database, autocommit=True)) as db:
            db.execute(change)
        data = database.read_bytes()
        manifest = json.loads(source.read("backup.json"))
        for file in manifest["files"]:
            if file["path"] == "inventory.db":
                file.update(byte_size=len(data), sha256=hashlib.sha256(data).hexdigest())
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
            target.writestr("backup.json", json.dumps(manifest))
            for name in source.namelist():
                if name != "backup.json":
                    target.writestr(name, data if name == "inventory.db" else source.read(name))
        return output.getvalue()


class RestoreMigrationTest(BackupFixture):
    def restore_archive(self, archive: bytes) -> dict:
        headers = {**WRITE_HEADERS, "content-type": "application/zip"}
        status, _, body = request(self.app, "POST", "/api/backup-restores", headers=headers, body=archive)
        self.assertEqual(status, 201, body)
        preview = json.loads(body)
        return self.ok("POST", f"/backup-restores/{preview['id']}/confirm")

    def rows(self, query: str) -> list[tuple]:
        with closing(connect(self.paths.database)) as db:
            return db.execute(query).fetchall()

    def test_a_1_1_0_backup_is_migrated_while_it_is_restored(self) -> None:
        self.restore_archive((FIXTURE.parent / "backup.zip").read_bytes())
        self.assertEqual(state_of(self.paths.database), HEAD)
        self.assertIn("Synthetic equipment", [entry["name"] for entry in self.ok("GET", "/inventories")])
        self.assertEqual(self.rows("SELECT count(*) FROM sync_binding"), [(0,)])

    def test_a_restore_retires_the_binding_and_keeps_cases_with_their_originals(self) -> None:
        case_original, operation_original = b"conflict alternative", b"pending upload"
        case_file, operation_file = "c0000000-0000-4000-8000-000000000001", "c0000000-0000-4000-8000-000000000002"
        for file_id, data in ((case_file, case_original), (operation_file, operation_original)):
            self.blob(file_id).write_bytes(data)
        with closing(connect(self.paths.database)) as db:
            db.executescript(f"""
                INSERT INTO sync_binding (singleton, origin, account_data_id, generation, device_id, bound_at, state,
                    cursor, position, last_sequence)
                VALUES (1, 'https://sync.example', 'd0000000-0000-4000-8000-000000000001', 1,
                    'e0000000-0000-4000-8000-000000000001', '{STAMP}', 'active', 'c1.x', 4, 2);
                INSERT INTO sync_base (kind, object_id, document, content_hash, deleted)
                VALUES ('inventory', '{self.inventory["id"]}', '{{}}', '{"0" * 64}', 0);
                INSERT OR REPLACE INTO sync_marks VALUES ('inventory', '{self.inventory["id"]}', 1, NULL);
                INSERT INTO sync_operations VALUES (3, '{{}}', '{"1" * 64}', 'pending', NULL, '{STAMP}', NULL);
                INSERT INTO sync_operation_objects VALUES (3, 'inventory', '{self.inventory["id"]}', 1);
                INSERT INTO sync_cases VALUES ('f0000000-0000-4000-8000-000000000001',
                    'd0000000-0000-4000-8000-000000000001', 1, 1, 'open', '{{}}', '{STAMP}');
                INSERT INTO sync_protected_originals VALUES
                    ('{case_file}', '{hashlib.sha256(case_original).hexdigest()}', {len(case_original)}, 'case',
                     'f0000000-0000-4000-8000-000000000001'),
                    ('{operation_file}', '{hashlib.sha256(operation_original).hexdigest()}',
                     {len(operation_original)}, 'operation', '3');
            """)
        # Cleanup keeps protected originals that no attachment record references.
        ManagedOriginals(self.paths.attachments, SqliteStore(self.paths.database)).cleanup(now=time.time() + 365 * 24 * 60 * 60)
        self.assertEqual(self.blob(case_file).read_bytes(), case_original)
        backup = self.ok("POST", "/backups", status=201)
        with zipfile.ZipFile(self.paths.backups / backup["filename"]) as archive:
            self.assertLessEqual(
                {f"attachments/{case_file}.blob", f"attachments/{operation_file}.blob"}, set(archive.namelist()),
            )
        # Later local work that the restore replaces.
        self.ok("POST", "/inventories", {"name": "Later"}, 201)
        status, _, body = request(self.app, "POST", "/api/backup-restores", headers={
            **WRITE_HEADERS, "content-type": "application/json",
        }, body=json.dumps({"filename": backup["filename"]}).encode())
        self.assertEqual(status, 201, body)
        self.ok("POST", f"/backup-restores/{json.loads(body)['id']}/confirm")
        for table in ("sync_binding", "sync_base", "sync_marks", "sync_operations", "sync_operation_objects"):
            self.assertEqual(self.rows(f"SELECT count(*) FROM {table}"), [(0,)], table)
        self.assertEqual(len(self.rows("SELECT * FROM sync_cases")), 1)
        self.assertEqual(self.rows("SELECT attachment_id, holder_kind FROM sync_protected_originals"), [(case_file, "case")])
        self.assertEqual(self.blob(case_file).read_bytes(), case_original)
        self.assertEqual([entry["id"] for entry in self.ok("GET", "/inventories")], [self.inventory["id"]])

    def test_a_backup_of_a_newer_schema_is_refused_and_the_data_stays(self) -> None:
        backup = self.ok("POST", "/backups", status=201)
        archive = rewrite_backup(
            (self.paths.backups / backup["filename"]).read_bytes(), "UPDATE alembic_version SET version_num = '9999'",
        )
        before = self.paths.database.read_bytes()
        headers = {**WRITE_HEADERS, "content-type": "application/zip"}
        status, _, body = request(self.app, "POST", "/api/backup-restores", headers=headers, body=archive)
        self.assertEqual((status, json.loads(body)["detail"]["code"]), (422, "invalid_backup_archive"))
        self.assertEqual(self.paths.database.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
