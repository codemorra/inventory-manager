"""Backup restore: previews, journaled activation, generations and restart recovery."""

import json
import os
import shutil
import subprocess
import sys
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from unittest import mock

from asgi import MIGRATIONS, WRITE_HEADERS, local_app, request
from inventory_domain.errors import DomainError
from inventory_domain.identity import new_id, timestamp
from inventory_local import restores as restore_storage
from inventory_local.backups import BackupCatalog, cleanup_backup_workspaces, create_backup, verify_backup
from inventory_local.database import connect, prepare_database
from inventory_local.paths import LocalPaths
from inventory_local.restores import (
    JOURNAL, Restores, commit_restore, publish_restore, read_restore_receipt, recover_restore,
    restore_containers, stage_restore,
)
from inventory_local.sqlite.restore import inspect_restore_database
from test_backups import BackupFixture
from test_startup import BACKEND


class RestoreTest(BackupFixture):
    def setUp(self) -> None:
        super().setUp()
        self.backup = self.ok("POST", "/backups", status=201)

    def generation(self) -> str:
        return request(self.app, "GET", "/api/health")[1]["x-inventory-generation"]

    def prepare_stored(self) -> dict:
        return self.ok("POST", "/backup-restores", {"filename": self.backup["filename"]}, 201)

    def test_restore_keeps_a_safety_backup_and_invalidates_stale_writes_and_sessions(self) -> None:
        old = self.generation()
        first_export = self.ok("POST", f"/inventories/{self.inventory['id']}/exports", status=201)
        status, _, exported = request(
            self.app, "GET", f"/api/inventories/{self.inventory['id']}/exports/{first_export['id']}/download"
        )
        self.assertEqual(status, 200)
        stale_export = self.ok("POST", f"/inventories/{self.inventory['id']}/exports", status=201)
        status, _, body = request(self.app, "POST", "/api/inventory-imports", headers={
            **WRITE_HEADERS, "content-type": "application/zip",
        }, body=exported)
        stale_import = json.loads(body)
        added = self.ok("POST", "/inventories", {"name": "Later"}, 201)
        settings = self.root / "config" / "settings.json"
        settings.write_text('{"version":1,"revision":1,"preferences":{"theme":"dark"}}\n')
        preview = self.prepare_stored()
        self.assertEqual(preview["status"], "ready")
        self.assertEqual(preview["counts"], {"inventories": 1, "items": 1, "attachments": 1})
        self.assertEqual(preview["backup"], {
            "id": self.backup["id"], "created_at": self.backup["created_at"], "kind": "manual",
        })
        self.assertEqual(preview["attachment_bytes"], len(b"saved original"))
        self.assertEqual(len(self.ok("GET", "/inventories")), 2)
        # The preview owns its archive copy after the original backup is deleted.
        self.ok("DELETE", f"/backups/{self.backup['filename']}", status=204)

        status, headers, receipt = self.call(
            "POST", f"/backup-restores/{preview['id']}/confirm", headers={"x-inventory-generation": old},
        )
        self.assertEqual((status, headers["x-inventory-generation"]), (200, old), receipt)
        self.assertEqual((receipt["id"], receipt["backup_id"]), (preview["id"], self.backup["id"]))
        status, headers, current = self.call("GET", "/inventories")
        self.assertEqual([entry["id"] for entry in current], [self.inventory["id"]])
        generation = headers["x-inventory-generation"]
        self.assertNotEqual(generation, old)
        status, _, stale = self.call("POST", "/inventories", {"name": "Stale"}, headers={"x-inventory-generation": old})
        self.assertEqual((status, stale["detail"]["code"]), (409, "application_data_changed"))
        self.ok("POST", "/inventories", {"name": "Fresh"}, 201, headers={"x-inventory-generation": generation})
        status, _, _ = request(
            self.app, "GET", f"/api/inventories/{self.inventory['id']}/exports/{stale_export['id']}/download"
        )
        self.assertEqual(status, 404)
        self.assertEqual(self.call("GET", f"/inventory-imports/{stale_import['id']}")[0], 404)
        self.assertEqual(settings.read_text(), '{"version":1,"revision":1,"preferences":{"theme":"dark"}}\n')
        self.assertEqual(self.blob().read_bytes(), b"saved original")
        backups = self.ok("GET", "/backups")
        self.assertEqual([(entry["filename"], entry["metadata"]["kind"]) for entry in backups],
                         [(receipt["safety_backup"], "pre-restore")])
        with TemporaryDirectory(dir=self.root) as workspace:
            verify_backup(self.paths.backups / receipt["safety_backup"], Path(workspace))
            with closing(connect(Path(workspace) / "verified.db")) as db:
                self.assertIsNotNone(db.execute("SELECT 1 FROM inventories WHERE id = ?", (added["id"],)).fetchone())

        retry = self.ok("POST", f"/backup-restores/{preview['id']}/confirm", headers={"x-inventory-generation": generation})
        self.assertEqual(retry, receipt)
        self.assertEqual(len(self.ok("GET", "/inventories")), 2)
        self.assertEqual(self.ok("GET", f"/backup-restores/{preview['id']}")["receipt"], receipt)
        self.assertEqual(len(self.ok("GET", "/backups")), 1)
        self.assertEqual([name for name in os.listdir(self.paths.temp) if name.startswith("restore-")], [])
        self.assertEqual(sorted(os.listdir(self.paths.config_directory)),
                         [".restore-receipt.json", "settings.json"])

        self.app = local_app(self.root)
        self.assertEqual(self.ok("GET", f"/backup-restores/{preview['id']}"),
                         {"id": preview["id"], "status": "completed", "receipt": receipt})
        self.assertEqual(self.ok("POST", f"/backup-restores/{preview['id']}/confirm"), receipt)
        self.assertEqual(len(self.ok("GET", "/inventories")), 2)

    def test_restore_routes_validate_selections_and_uploads(self) -> None:
        archive = (self.paths.backups / self.backup["filename"]).read_bytes()
        upload = {**WRITE_HEADERS, "content-type": "application/zip"}
        status, _, body = request(self.app, "POST", "/api/backup-restores", headers=upload, body=b"invalid ZIP")
        self.assertEqual((status, json.loads(body)["detail"]["code"]), (422, "invalid_backup_archive"))
        status, headers, body = request(
            self.app, "POST", "/api/backup-restores", headers={**WRITE_HEADERS, "content-type": "text/plain"}, body=b"x",
        )
        self.assertEqual((status, headers["cache-control"], json.loads(body)), (415, "no-store", {
            "detail": "Select a stored backup or upload an application/zip archive.",
        }))
        self.assertEqual(self.call("POST", "/backup-restores", {})[2], {"detail": [{
            "type": "invalid_type", "loc": ["body", "filename"], "msg": "Invalid input: expected string, received undefined",
        }]})
        self.assertEqual(self.call("POST", "/backup-restores", {"filename": "x"})[2]["detail"]["code"], "backup_not_found")
        self.assertEqual(self.call("GET", "/backup-restores/not-a-uuid")[2], {"detail": [{
            "type": "invalid_format", "loc": ["body"], "msg": "Invalid UUID",
        }]})
        self.assertEqual(self.call("GET", f"/backup-restores/{new_id()}")[0], 404)
        self.ok("DELETE", f"/backup-restores/{new_id()}", status=204)

        status, _, body = request(self.app, "POST", "/api/backup-restores", headers=upload, body=archive)
        preview = json.loads(body)
        self.assertEqual(status, 201)
        self.ok("DELETE", f"/backup-restores/{preview['id']}", status=204)
        self.assertEqual(self.call("POST", f"/backup-restores/{preview['id']}/confirm")[0], 404)

        changed = self.prepare_stored()
        workspace = next(name for name in os.listdir(self.paths.temp) if name.startswith("restore-preview-"))
        (self.paths.temp / workspace / "backup.zip").write_text("changed")
        status, _, body = self.call("POST", f"/backup-restores/{changed['id']}/confirm")
        self.assertEqual((status, body["detail"]["code"]), (422, "invalid_backup_archive"))
        self.assertEqual(len(self.ok("GET", "/backups")), 1)
        self.assertEqual(self.ok("GET", "/inventories")[0]["id"], self.inventory["id"])
        for headers in ({"origin": "http://example.test", "x-inventory-local": "1"}, {"x-inventory-local": "1"}):
            status, _, _ = request(self.app, "POST", "/api/backup-restores", headers=headers | {
                "content-type": "application/zip"}, body=archive)
            self.assertEqual(status, 403)
        self.assertEqual([name for name in os.listdir(self.paths.temp) if name != workspace], [])

    def test_failed_safety_backup_keeps_the_data_and_allows_a_retry(self) -> None:
        preview = self.prepare_stored()
        self.blob().write_bytes(b"corrupt")
        status, _, body = self.call("POST", f"/backup-restores/{preview['id']}/confirm")
        self.assertEqual((status, body["detail"]["code"]), (422, "invalid_backup_archive"))
        self.assertEqual(len(self.ok("GET", "/backups")), 1)
        self.assertEqual(self.ok("GET", f"/backup-restores/{preview['id']}")["status"], "ready")
        self.blob().write_bytes(b"saved original")
        self.ok("POST", f"/backup-restores/{preview['id']}/confirm")
        self.assertEqual(len(self.ok("GET", "/backups")), 2)

    def test_interrupted_activation_rolls_back_and_failed_recovery_stops_requests(self) -> None:
        preview = self.prepare_stored()
        self.ok("POST", "/inventories", {"name": "Current"}, 201)

        def interrupted(journal: dict) -> None:
            database, _ = restore_containers(journal)
            os.rename(journal["database"], database / "previous")
            os.rename(database / "incoming", journal["database"])
            raise OSError("Simulated failure while publishing the attachments.")

        with (
            mock.patch("inventory_local.runtime.publish_restore", interrupted),
            self.assertLogs("inventory_local", "ERROR"),
        ):
            status, _, body = self.call("POST", f"/backup-restores/{preview['id']}/confirm")
        self.assertEqual((status, body), (500, {"detail": "Internal Server Error"}))
        self.assertEqual(len(self.ok("GET", "/inventories")), 2)
        self.assertFalse((self.paths.config_directory / JOURNAL).exists())
        self.assertEqual(sorted(os.listdir(self.paths.attachments)), [f"{self.file['id']}.blob"])

        with (
            mock.patch("inventory_local.runtime.publish_restore", interrupted),
            mock.patch("inventory_local.runtime.recover_restore", side_effect=OSError("Disk removed.")),
            self.assertLogs("inventory_local", "ERROR") as logged,
        ):
            status, _, _ = self.call("POST", f"/backup-restores/{preview['id']}/confirm")
        self.assertEqual(status, 500)
        self.assertTrue(any("Restore recovery requires attention" in line for line in logged.output))
        status, headers, content = request(self.app, "GET", "/api/inventories")
        self.assertEqual((status, headers["content-type"], json.loads(content)), (503, "application/json", {
            "detail": {"code": "application_settings_unavailable", "message": "Application storage is unavailable."},
        }))
        # The next start completes the rollback before SQLite is opened.
        self.assertFalse(recover_restore(self.paths))
        self.app = local_app(self.root)
        self.assertEqual(len(self.ok("GET", "/inventories")), 2)

    def test_previews_expire_and_incompatible_databases_are_rejected(self) -> None:
        restores = Restores(self.paths, BackupCatalog(self.paths), MIGRATIONS)
        preview = restores.prepare_stored(self.backup["filename"])
        restores.cleanup(time.time() + 31 * 60)
        with self.assertRaises(DomainError) as raised:
            restores.read(preview["id"])
        self.assertEqual(raised.exception.code, "backup_restore_not_found")
        self.assertEqual(os.listdir(self.paths.temp), [])
        stale = self.paths.temp / "restore-check-ABC123"
        stale.mkdir()
        os.utime(stale, (time.time() - 25 * 60 * 60,) * 2)
        restores.cleanup()
        self.assertEqual(os.listdir(self.paths.temp), [])

        copy = self.root / "incompatible.db"
        shutil.copyfile(self.paths.database, copy)
        for change, message in (
            ("CREATE TABLE unsupported_schema (id TEXT)", "schema is incompatible"),
            ("UPDATE inventory_items SET revision = 0", "inconsistent lifecycle or revision"),
            ("INSERT INTO inventory_views (inventory_id, revision, preferences) VALUES "
             f"('{self.inventory['id']}', 1, '{{}}')", "invalid saved values"),
        ):
            with self.subTest(change):
                with closing(connect(copy)) as db:
                    db.execute("DROP TABLE IF EXISTS unsupported_schema")
                    db.execute("UPDATE inventory_items SET revision = 1")
                    db.execute(change)
                with self.assertRaises(DomainError) as raised:
                    inspect_restore_database(copy, MIGRATIONS)
                self.assertEqual(raised.exception.code, "invalid_backup_archive")
                self.assertIn(message, raised.exception.message)


POINTS = (
    "owner-pending", "marker-incomplete", "staging", "database-retained", "database-published",
    "both-published", "committed",
)


class RecoveryTest(unittest.TestCase):
    """Interrupt the activation at each journal step, with the database outside the data directory."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def storage(self, name: str, database: Path | None = None) -> LocalPaths:
        default = LocalPaths.for_root(self.root / name)
        paths = LocalPaths(default.config_directory, database or default.database, default.attachments,
                           default.backups, default.temp)
        paths.config_directory.mkdir(parents=True)
        paths.attachments.mkdir(parents=True)
        cleanup_backup_workspaces(paths)
        prepare_database(paths.database, MIGRATIONS)
        return paths

    def name(self, paths: LocalPaths) -> str:
        with closing(connect(paths.database)) as db:
            return db.execute("SELECT name FROM inventories").fetchone()[0]

    def interrupt(self, point: str, database: Path) -> None:
        source = self.storage("source")
        target = self.storage("target", database)
        for paths, name in ((source, "Restored"), (target, "Current")):
            with closing(connect(paths.database)) as db:
                db.execute("INSERT INTO inventories (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                           (new_id(), name, timestamp(), timestamp()))
        backup = create_backup(source)
        safety = create_backup(target, "pre-restore")
        workspace = Path(mkdtemp(dir=self.root))
        manifest = verify_backup(source.backups / backup["filename"], workspace, True)
        journal = stage_restore(target, workspace, manifest, {
            "id": str(uuid.uuid4()), "backup_id": manifest["id"], "safety_backup": safety["filename"],
            "completed_at": timestamp(),
        })
        database_container, attachments = restore_containers(journal)
        if point in {"owner-pending", "marker-incomplete"}:
            shutil.rmtree(attachments)
            attachments.mkdir()
            name = f".restore-write-{uuid.uuid4()}.tmp" if point == "owner-pending" else ".restore-owner"
            (attachments / name).write_text("{")
        if point in {"database-retained", "database-published"}:
            os.rename(target.database, database_container / "previous")
            if point == "database-published":
                os.rename(database_container / "incoming", target.database)
        elif point in {"both-published", "committed"}:
            publish_restore(journal)
            prepare_database(target.database, MIGRATIONS)
        if point == "committed":
            commit_restore(target, journal)
        committed = recover_restore(target)
        self.assertEqual(committed, point == "committed")
        self.assertEqual(self.name(target), "Restored" if committed else "Current")
        self.assertNotIn(JOURNAL, os.listdir(target.config_directory))
        receipt = read_restore_receipt(target)
        self.assertEqual(receipt["id"] if receipt else None, journal["receipt"]["id"] if committed else None)
        self.assertFalse(any(name.startswith(".inventory-restore-") for name in os.listdir(target.database.parent)))
        self.assertFalse(any(name.startswith(".inventory-restore-") for name in os.listdir(target.attachments.parent)))
        self.assertEqual(os.listdir(target.attachments), [])
        self.assertFalse(recover_restore(target))

    def test_each_interruption_point_with_an_independent_database(self) -> None:
        for point in POINTS:
            with self.subTest(point):
                self.root = Path(self.enterContext(TemporaryDirectory()))
                self.interrupt(point, self.root / "independent" / "records.db")

    @unittest.skipUnless(
        Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK), "No second writable file system"
    )
    def test_database_on_another_file_system(self) -> None:
        for point in ("database-published", "committed"):
            with self.subTest(point):
                self.root = Path(self.enterContext(TemporaryDirectory()))
                other = Path(self.enterContext(TemporaryDirectory(dir="/dev/shm")))
                if os.stat(other).st_dev == os.stat(self.root).st_dev:
                    self.skipTest("/dev/shm shares the file system of the temporary directory")
                self.interrupt(point, other / "records.db")

    def test_journal_documents_keep_the_typescript_format(self) -> None:
        target = LocalPaths.for_root(self.root)
        target.config_directory.mkdir()
        receipt = {"id": str(uuid.uuid4()), "backup_id": str(uuid.uuid4()), "safety_backup": "safety.zip",
                   "completed_at": "2026-12-15T10:00:00.000Z"}
        journal = {
            "version": 1, "phase": "committed", "database": str(target.database.resolve()),
            "attachments": str(target.attachments.resolve()), "database_hash": "0" * 64, "receipt": receipt,
        }
        restore_storage.write_document(target.config_directory / JOURNAL, journal)
        self.assertEqual(
            (target.config_directory / JOURNAL).read_text(),
            json.dumps(journal, separators=(",", ":"), ensure_ascii=False) + "\n",
        )
        self.assertEqual(read_restore_receipt(target), receipt)


class StartupRecoveryTest(unittest.TestCase):
    def test_process_start_rolls_back_a_pending_restore(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            paths = LocalPaths.for_root(root)
            paths.config_directory.mkdir()
            paths.attachments.mkdir(parents=True)
            cleanup_backup_workspaces(paths)
            prepare_database(paths.database, MIGRATIONS)
            inventory_id = new_id()
            with closing(connect(paths.database)) as db:
                db.execute("INSERT INTO inventories (id, name, created_at, updated_at) VALUES (?, 'Saved', ?, ?)",
                           (inventory_id, timestamp(), timestamp()))
            backup = create_backup(paths)
            workspace = root / "extract"
            workspace.mkdir()
            manifest = verify_backup(paths.backups / backup["filename"], workspace, True)
            journal = stage_restore(paths, workspace, manifest, {
                "id": str(uuid.uuid4()), "backup_id": manifest["id"], "safety_backup": backup["filename"],
                "completed_at": timestamp(),
            })
            os.rename(paths.database, restore_containers(journal)[0] / "previous")
            original = (restore_containers(journal)[0] / "previous").read_bytes()
            result = subprocess.run(
                [sys.executable, "-m", "inventory_local", "--data-root", directory,
                 "--export-archive", inventory_id, str(root / "export.zip")],
                cwd=BACKEND / "python", capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((root / "export.zip").is_file())
            self.assertEqual(paths.database.read_bytes(), original)
            self.assertFalse((paths.config_directory / JOURNAL).exists())


if __name__ == "__main__":
    unittest.main()
