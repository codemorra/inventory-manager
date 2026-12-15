"""Full backups: snapshots, archive checks, the catalog and its HTTP routes."""

import asyncio
import hashlib
import json
import os
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from asgi import ORIGIN, PORT, WRITE_HEADERS, local_app, request
from inventory_domain.backups import parse_backup_manifest
from inventory_domain.errors import DomainError
from inventory_local.backups import (
    BackupCatalog, cleanup_backup_workspaces, create_backup, verify_backup,
)
from inventory_local.database import connect
from inventory_local.paths import LocalPaths

BROKEN = "backup-9999-01-01T00-00-00-000Z-00000000-0000-4000-8000-000000000000.zip"
LINKED = "backup-9998-01-01T00-00-00-000Z-00000000-0000-4000-8000-000000000000.zip"
DIRECTORY = "backup-9997-01-01T00-00-00-000Z-00000000-0000-4000-8000-000000000000.zip"


def contents(path: Path) -> dict[str, bytes]:
    with ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def repack(path: Path, entries: dict[str, bytes]) -> None:
    """Write entries with valid CRCs, so only semantic and checksum rules can reject them."""
    with ZipFile(path, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)


class BackupFixture(unittest.TestCase):
    """A served data root with one row that claims a saved original."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.app = local_app(self.root)
        self.paths = LocalPaths.for_root(self.root)
        self.inventory = self.ok("POST", "/inventories", {"name": "Saved inventory"}, 201)
        base = f"/inventories/{self.inventory['id']}"
        self.field = self.ok("POST", f"{base}/fields", {"name": "Files", "field_type": "attachment"}, 201)
        self.file = self.upload(b"saved original")
        self.ok("POST", f"{base}/items", {"values": [{"field_id": self.field["id"], "value": [self.file["id"]]}]}, 201)

    def call(
        self, method: str, path: str, body: object = None, headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], object]:
        sent = {**WRITE_HEADERS, **(headers or {})}
        payload = None
        if body is not None:
            sent["content-type"] = "application/json"
            payload = json.dumps(body).encode()
        status, response_headers, content = request(self.app, method, "/api" + path, headers=sent, body=payload)
        return status, response_headers, json.loads(content) if content else None

    def ok(self, method: str, path: str, body: object = None, status: int = 200, **options: object) -> object:
        actual, _, result = self.call(method, path, body, **options)
        self.assertEqual(actual, status, result)
        return result

    def upload(self, content: bytes) -> dict:
        path = f"/api/inventories/{self.inventory['id']}/fields/{self.field['id']}/attachments"
        headers = {**WRITE_HEADERS, "content-type": "application/octet-stream", "x-file-name": "sample.txt"}
        status, _, body = request(self.app, "POST", path, headers=headers, body=content)
        self.assertEqual(status, 201, body)
        return json.loads(body)

    def blob(self, file_id: str | None = None) -> Path:
        return self.paths.attachments / f"{file_id or self.file['id']}.blob"


class BackupTest(BackupFixture):
    def test_backup_contains_the_wal_snapshot_views_templates_and_originals(self) -> None:
        with closing(connect(self.paths.database)) as db:
            db.execute("PRAGMA journal_mode = WAL")
            # A connection that stays open keeps the committed rows in the WAL file.
            keeper = connect(self.paths.database)
            self.addCleanup(keeper.close)
            keeper.execute("SELECT 1 FROM inventories").fetchall()
        self.ok("POST", "/inventory-templates", {"name": "Saved template", "fields": []}, 201)
        view = self.ok("PUT", f"/inventories/{self.inventory['id']}/view-preferences", {
            "expected_revision": 0,
            "preferences": {
                "version": 1, "sort": None, "hiddenFieldIds": [], "wrapText": False,
                "attachmentPreviews": True, "columnWidths": {},
            },
        })
        self.assertTrue(Path(f"{self.paths.database}-wal").stat().st_size > 0)
        (self.paths.temp / "unrelated.txt").write_text("scratch")
        (self.paths.backups / "keep.zip").write_text("previous backup")

        status, headers, result = self.call("POST", "/backups")
        self.assertEqual((status, headers["cache-control"], result["kind"]), (201, "no-store", "manual"))
        entries = contents(self.paths.backups / result["filename"])
        self.assertEqual(entries.keys(), {"backup.json", "inventory.db", f"attachments/{self.file['id']}.blob"})
        self.assertEqual(entries[f"attachments/{self.file['id']}.blob"], b"saved original")
        manifest = parse_backup_manifest(json.loads(entries["backup.json"]))
        self.assertEqual((manifest["id"], manifest["created_at"]), (result["id"], result["created_at"]))
        self.assertEqual(result["byte_size"], (self.paths.backups / result["filename"]).stat().st_size)
        copy = self.root / "independent.db"
        copy.write_bytes(entries["inventory.db"])
        with closing(sqlite3.connect(copy)) as db:
            self.assertEqual(db.execute("SELECT id FROM inventories").fetchall(), [(self.inventory["id"],)])
            self.assertEqual(db.execute("SELECT count(*) FROM inventory_templates").fetchone(), (1,))
            self.assertEqual(
                db.execute("SELECT revision, preferences FROM inventory_views").fetchone(),
                (view["revision"], json.dumps(view["preferences"], separators=(",", ":"))),
            )
        self.assertEqual(os.listdir(self.paths.temp), ["unrelated.txt"])
        self.assertEqual(sorted(os.listdir(self.paths.backups)), sorted([result["filename"], "keep.zip"]))

    def test_deleted_history_without_active_files_has_only_the_database(self) -> None:
        self.ok("DELETE", f"/inventories/{self.inventory['id']}", status=204)
        result = create_backup(self.paths)
        manifest = parse_backup_manifest(json.loads(contents(self.paths.backups / result["filename"])["backup.json"]))
        self.assertEqual([file["path"] for file in manifest["files"]], ["inventory.db"])

    def test_missing_corrupt_and_linked_originals_publish_nothing(self) -> None:
        self.blob().write_bytes(b"wrong original")
        status, _, body = self.call("POST", "/backups")
        self.assertEqual((status, body["detail"]["code"]), (422, "invalid_backup_archive"))
        self.blob().unlink()
        with self.assertRaises(FileNotFoundError):
            create_backup(self.paths)
        outside = self.root / "outside.txt"
        outside.write_bytes(b"saved original")
        self.blob().symlink_to(outside)
        with self.assertRaises(DomainError):
            create_backup(self.paths)
        self.assertEqual(os.listdir(self.paths.backups), [])
        self.assertEqual(os.listdir(self.paths.temp), [])
        # Waiting requests continue after a failed backup.
        self.ok("GET", f"/inventories/{self.inventory['id']}")

    def test_verification_rejects_changed_contents_and_references(self) -> None:
        backup = create_backup(self.paths)
        entries = contents(self.paths.backups / backup["filename"])
        attachment = f"attachments/{self.file['id']}.blob"

        def manifest_of(files: dict[str, bytes]) -> dict:
            return json.loads(files["backup.json"])

        def replace(files: dict[str, bytes], path: str, content: bytes) -> None:
            files[path] = content
            manifest = manifest_of(files)
            for file in manifest["files"]:
                if file["path"] == path:
                    file.update(byte_size=len(content), sha256=hashlib.sha256(content).hexdigest())
            files["backup.json"] = json.dumps(manifest).encode()

        def without_database(files: dict[str, bytes]) -> None:
            del files["inventory.db"]
            manifest = manifest_of(files)
            manifest["files"] = [file for file in manifest["files"] if file["path"] != "inventory.db"]
            files["backup.json"] = json.dumps(manifest).encode()

        def version(files: dict[str, bytes]) -> None:
            files["backup.json"] = json.dumps({**manifest_of(files), "version": 2}).encode()

        def duplicate(files: dict[str, bytes]) -> None:
            manifest = manifest_of(files)
            manifest["files"].append(manifest["files"][0])
            files["backup.json"] = json.dumps(manifest).encode()

        def other_identity(files: dict[str, bytes]) -> None:
            renamed = "attachments/00000000-0000-4000-8000-000000000000.blob"
            manifest = manifest_of(files)
            next(file for file in manifest["files"] if file["path"] == attachment)["path"] = renamed
            files[renamed] = files.pop(attachment)
            files["backup.json"] = json.dumps(manifest).encode()

        variants = {
            "changed bytes": lambda files: files.update({attachment: b"other original"}),
            "missing attachment": lambda files: files.pop(attachment),
            "unexpected file": lambda files: files.update({"extra.txt": b"unexpected"}),
            "missing database": without_database,
            "invalid database with valid checksum": lambda files: replace(files, "inventory.db", b"not SQLite"),
            "unsupported version": version,
            "duplicate manifest path": duplicate,
            "foreign attachment identity": other_identity,
        }
        for name, change in variants.items():
            with self.subTest(name):
                changed = dict(entries)
                change(changed)
                archive = self.root / "invalid.zip"
                repack(archive, changed)
                with TemporaryDirectory(dir=self.root) as workspace, self.assertRaises(DomainError) as raised:
                    verify_backup(archive, Path(workspace))
                self.assertEqual(raised.exception.code, "invalid_backup_archive")
        repack(self.root / "valid.zip", entries)
        with TemporaryDirectory(dir=self.root) as workspace:
            self.assertEqual(verify_backup(self.root / "valid.zip", Path(workspace))["id"], backup["id"])

    def test_startup_removes_only_abandoned_backup_workspaces(self) -> None:
        for path in (self.paths.temp / "backup-ABC123", self.paths.backups / ".backup-ABC123",
                     self.paths.temp / "backup-not-owned"):
            path.mkdir()
        (self.paths.backups / "keep.zip").write_text("keep")
        cleanup_backup_workspaces(self.paths)
        self.assertEqual(os.listdir(self.paths.temp), ["backup-not-owned"])
        self.assertEqual(os.listdir(self.paths.backups), ["keep.zip"])


class CatalogTest(BackupFixture):
    def test_list_keeps_unreadable_archives_and_hides_other_entries(self) -> None:
        backup = create_backup(self.paths)
        catalog = BackupCatalog(self.paths)
        (self.paths.backups / BROKEN).write_text("damaged archive")
        (self.paths.backups / LINKED).symlink_to(self.paths.backups / backup["filename"])
        (self.paths.backups / DIRECTORY).mkdir()
        (self.paths.backups / "unrelated.zip").write_text("unrelated")
        self.assertEqual(catalog.list(), [
            {"filename": BROKEN, "byte_size": 15, "metadata": None},
            {
                "filename": backup["filename"], "byte_size": backup["byte_size"],
                "metadata": {"id": backup["id"], "created_at": backup["created_at"], "kind": "manual"},
            },
        ])
        for filename in ("../inventory.db", "..\\inventory.db", "unrelated.zip", LINKED, DIRECTORY):
            with self.subTest(filename):
                for operation in (catalog.download, catalog.remove):
                    with self.assertRaises(DomainError) as raised:
                        operation(filename)
                    self.assertEqual(raised.exception.code, "backup_not_found")
        for _ in range(2):
            with catalog.opened(backup["filename"]) as download:
                self.assertEqual(download.file.read(), (self.paths.backups / backup["filename"]).read_bytes())

    def test_open_downloads_protect_their_archive_from_deletion(self) -> None:
        backup = create_backup(self.paths)
        keep = create_backup(self.paths)
        catalog = BackupCatalog(self.paths)
        first, second = catalog.download(backup["filename"]), catalog.download(backup["filename"])
        for download in (first, second):
            with self.assertRaises(DomainError) as raised:
                catalog.remove(backup["filename"])
            self.assertEqual(raised.exception.code, "backup_conflict")
            download.file.close()
            download.release()
            download.release()
        catalog.remove(backup["filename"])
        with self.assertRaises(DomainError) as raised:
            catalog.remove(backup["filename"])
        self.assertEqual(raised.exception.code, "backup_not_found")
        (self.paths.backups / BROKEN).write_text("damaged")
        catalog.remove(BROKEN)
        self.assertEqual(os.listdir(self.paths.backups), [keep["filename"]])

    def test_http_routes_list_download_and_delete(self) -> None:
        self.assertEqual(self.ok("GET", "/backups"), [])
        backup = self.ok("POST", "/backups", status=201)
        status, headers, listed = self.call("GET", "/backups")
        self.assertEqual((status, headers["cache-control"]), (200, "no-store"))
        self.assertEqual(listed[0]["metadata"]["id"], backup["id"])
        url = f"/api/backups/{backup['filename']}/download"
        archive = (self.paths.backups / backup["filename"]).read_bytes()
        for method in ("HEAD", "GET"):
            status, headers, body = request(self.app, method, url)
            self.assertEqual(status, 200)
            self.assertEqual(headers["content-length"], str(len(archive)))
            self.assertEqual(headers["content-type"], "application/zip")
            self.assertEqual(headers["content-disposition"], f"attachment; filename={backup['filename']}")
            self.assertEqual((headers["cache-control"], headers["x-content-type-options"]), ("no-store", "nosniff"))
            self.assertEqual(body, b"" if method == "HEAD" else archive)
        status, _, body = request(self.app, "GET", "/api/backups/not-a-backup/download")
        self.assertEqual((status, json.loads(body)["detail"]["code"]), (404, "backup_not_found"))
        status, headers, _ = self.call("DELETE", f"/backups/{backup['filename']}")
        self.assertEqual((status, headers["cache-control"]), (204, "no-store"))
        self.assertEqual(self.call("DELETE", f"/backups/{backup['filename']}")[0], 404)
        self.assertEqual(os.listdir(self.paths.backups), [])
        # Body parser failures are reported before the route, without its cache header.
        status, headers, _ = request(
            self.app, "POST", "/api/backups", headers={**WRITE_HEADERS, "content-type": "application/json"}, body=b"{",
        )
        self.assertEqual((status, "cache-control" in headers), (422, False))
        for headers in ({"origin": "http://example.test", "x-inventory-local": "1"}, {"origin": ORIGIN}):
            status, _, _ = request(self.app, "POST", "/api/backups", headers=headers)
            self.assertEqual(status, 403)
        self.assertEqual(os.listdir(self.paths.backups), [])


class DrainTest(BackupFixture):
    def test_backup_waits_for_a_running_upload_and_holds_later_requests(self) -> None:
        path = f"/api/inventories/{self.inventory['id']}/fields/{self.field['id']}/attachments"

        async def scenario() -> None:
            more, waiting = asyncio.Event(), asyncio.Event()
            runtime = next(entry.kwargs["runtime"] for entry in self.app.user_middleware if "runtime" in entry.kwargs)
            responses: dict[str, list[dict]] = {"upload": [], "backup": [], "read": []}

            def scope(method: str, target: str, headers: dict[str, str]) -> dict:
                return {
                    "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
                    "scheme": "http", "path": target, "raw_path": target.encode(), "query_string": b"",
                    "root_path": "", "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", PORT),
                    "headers": [(b"host", f"127.0.0.1:{PORT}".encode()),
                                *((name.encode(), value.encode()) for name, value in headers.items())],
                }

            def sender(name: str):
                async def send(message: dict) -> None:
                    responses[name].append(message)
                return send

            upload_messages = [
                {"type": "http.request", "body": b"before ", "more_body": True},
                {"type": "http.request", "body": b"after", "more_body": False},
            ]

            async def receive_upload() -> dict:
                if len(upload_messages) == 1:
                    waiting.set()
                    await more.wait()
                if upload_messages:
                    return upload_messages.pop(0)
                await asyncio.Event().wait()

            async def receive_empty() -> dict:
                return {"type": "http.request", "body": b"", "more_body": False}

            upload = asyncio.create_task(self.app(scope("POST", path, {
                **WRITE_HEADERS, "content-type": "application/octet-stream", "x-file-name": "stream.txt",
                "transfer-encoding": "chunked",
            }), receive_upload, sender("upload")))
            await waiting.wait()
            backup = asyncio.create_task(self.app(scope("POST", "/api/backups", WRITE_HEADERS), receive_empty,
                                                  sender("backup")))
            while not runtime.paused:
                await asyncio.sleep(0)
            read = asyncio.create_task(self.app(scope("GET", "/api/inventories", {}), receive_empty, sender("read")))
            for _ in range(100):
                await asyncio.sleep(0)
            self.assertEqual(os.listdir(self.paths.backups), [])
            self.assertEqual((responses["backup"], responses["read"]), ([], []))
            more.set()
            await asyncio.gather(upload, backup, read)
            statuses = {name: messages[0]["status"] for name, messages in responses.items()}
            self.assertEqual(statuses, {"upload": 201, "backup": 201, "read": 200})
            created = json.loads(b"".join(message.get("body", b"") for message in responses["backup"][1:]))
            stored = contents(self.paths.backups / created["filename"])
            uploaded = json.loads(b"".join(message.get("body", b"") for message in responses["upload"][1:]))
            self.assertEqual(stored[f"attachments/{uploaded['id']}.blob"], b"before after")

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
