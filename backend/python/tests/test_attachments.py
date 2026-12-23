"""Exercise managed originals: previews, upload failures and retryable cleanup."""

import asyncio
import errno
import gc
import json
import os
import time
import unittest
import uuid
import warnings
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from asgi import BACKEND, PORT, WRITE_HEADERS, local_app, request, run_app
from inventory_domain.errors import DomainError
from inventory_domain.previews import MAX_PREVIEW_BYTES
from inventory_local.attachments import STAGED_LIFETIME, ManagedOriginals
from inventory_local.database import connect
from inventory_local.sqlite import SqliteStore

IMAGES = BACKEND / "test" / "fixtures" / "preview"


class AttachmentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.app = local_app(self.root)
        self.database = self.root / "data" / "inventory.db"
        self.directory = self.root / "data" / "attachments"
        self.originals = ManagedOriginals(self.directory, SqliteStore(self.database))
        self.inventory = self.ok("POST", "/inventories", {"name": "Photos"}, 201)
        self.items = f"/inventories/{self.inventory['id']}/items"
        self.field = self.ok("POST", f"/inventories/{self.inventory['id']}/fields",
                             {"name": "Files", "field_type": "attachment"}, 201)
        self.base = f"/api/inventories/{self.inventory['id']}/fields/{self.field['id']}/attachments"

    def call(self, method: str, path: str, body: object = None) -> tuple[int, object]:
        headers = dict(WRITE_HEADERS)
        payload = None
        if body is not None:
            headers["content-type"] = "application/json"
            payload = json.dumps(body).encode()
        status, _, content = request(self.app, method, "/api" + path, headers=headers, body=payload)
        return status, json.loads(content) if content else None

    def ok(self, method: str, path: str, body: object = None, status: int = 200) -> object:
        actual, result = self.call(method, path, body)
        self.assertEqual(actual, status, result)
        return result

    def upload(self, content: bytes, name: str = "photo.png") -> dict:
        headers = {**WRITE_HEADERS, "content-type": "application/octet-stream", "x-file-name": name}
        status, _, body = request(self.app, "POST", self.base, headers=headers, body=content)
        self.assertEqual(status, 201, body)
        return json.loads(body)

    def rows(self, sql: str, *parameters: object) -> list[tuple]:
        with closing(connect(self.database)) as db:
            return db.execute(sql, parameters).fetchall()

    def files(self) -> list[str]:
        return sorted(os.listdir(self.directory)) if self.directory.exists() else []

    def stream(self, chunks: list[bytes], between=None, *, complete: bool = True) -> int:
        """Upload chunk by chunk, calling ``between`` after the first; an incomplete body ends in a disconnect."""
        messages = [{"type": "http.request", "body": chunk, "more_body": True} for chunk in chunks]
        messages[-1]["more_body"] = not complete
        sent: list[dict] = []
        headers = [(b"host", f"127.0.0.1:{PORT}".encode()), (b"content-type", b"application/octet-stream"),
                   (b"x-file-name", b"partial")]
        headers += [(name.encode(), value.encode()) for name, value in WRITE_HEADERS.items()]
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
            "scheme": "http", "path": self.base, "raw_path": self.base.encode(), "query_string": b"",
            "root_path": "", "headers": headers, "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", PORT),
        }
        delivered = 0

        async def receive() -> dict:
            nonlocal delivered
            if delivered == 1 and between is not None:
                between()
            delivered += 1
            return messages.pop(0) if messages else {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            sent.append(message)

        run_app(self.app(scope, receive, send), sent)
        return next(message["status"] for message in sent if message["type"] == "http.response.start")

    def test_previews_stream_signature_typed_originals_with_safe_headers(self) -> None:
        for kind in ("png", "jpeg", "gif", "webp"):
            original = (IMAGES / f"image.{kind}").read_bytes()
            file = self.upload(original, "misleading.html")
            self.ok("POST", self.items, {"values": [{"field_id": self.field["id"], "value": [file["id"]]}]}, 201)
            before = self.rows("SELECT * FROM inventory_attachments ORDER BY id")
            status, headers, body = request(self.app, "GET", f"{self.base}/{file['id']}/preview")
            self.assertEqual((status, body), (200, original))
            self.assertEqual({name: headers[name] for name in (
                "content-type", "content-length", "content-disposition", "cache-control",
                "x-content-type-options", "content-security-policy",
            )}, {
                "content-type": f"image/{kind}", "content-length": str(len(original)),
                "content-disposition": 'inline; filename="preview"', "cache-control": "no-store",
                "x-content-type-options": "nosniff", "content-security-policy": "default-src 'none'; sandbox",
            })
            status, headers, body = request(self.app, "HEAD", f"{self.base}/{file['id']}/preview")
            self.assertEqual((status, headers["content-type"], body), (200, f"image/{kind}", b""))
            self.assertEqual(self.rows("SELECT * FROM inventory_attachments ORDER BY id"), before)
            status, headers, body = request(self.app, "GET", f"{self.base}/{file['id']}/download")
            self.assertEqual((status, headers["content-type"], body), (200, "application/octet-stream", original))

    def test_documents_corrupt_and_oversized_images_have_no_preview_but_stay_downloadable(self) -> None:
        png = (IMAGES / "image.png").read_bytes()
        wide = bytearray(png)
        wide[16:20] = (100_000).to_bytes(4, "big")
        for content in (
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            b"%PDF-1.7 document", b"<html>document</html>", bytes([137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 0]),
            bytes(wide), bytes(MAX_PREVIEW_BYTES + 1),
        ):
            file = self.upload(content, "forged.png")
            status, _, body = request(self.app, "GET", f"{self.base}/{file['id']}/preview")
            self.assertEqual((status, json.loads(body)["detail"]["code"]), (415, "attachment_preview_unavailable"))
            status, _, body = request(self.app, "GET", f"{self.base}/{file['id']}/download")
            self.assertEqual((status, body), (200, content))
        changed = self.upload(png)
        (self.directory / f"{changed['id']}.blob").write_bytes(b"changed")
        self.assertEqual(request(self.app, "GET", f"{self.base}/{changed['id']}/preview")[0], 415)

    def test_missing_foreign_and_substituted_content_is_never_served(self) -> None:
        png = (IMAGES / "image.png").read_bytes()
        file = self.upload(png)
        other = self.ok("POST", "/inventories", {"name": "Other"}, 201)
        field = self.ok("POST", f"/inventories/{other['id']}/fields", {"name": "Files", "field_type": "attachment"}, 201)
        foreign = f"/api/inventories/{other['id']}/fields/{field['id']}/attachments/{file['id']}"
        for path in (f"{foreign}/preview", f"{foreign}/download", f"{self.base}/missing/preview"):
            self.assertEqual(request(self.app, "GET", path)[0], 404)
        blob = self.directory / f"{file['id']}.blob"
        blob.unlink()
        for kind in ("preview", "download"):
            status, _, body = request(self.app, "GET", f"{self.base}/{file['id']}/{kind}")
            self.assertEqual((status, json.loads(body)["detail"]["message"]), (404, "Attachment content not found."))
        outside = self.root / "unmanaged.png"
        outside.write_bytes(png)
        blob.symlink_to(outside)
        for kind in ("preview", "download"):
            with self.assertLogs("inventory_local.contract", "ERROR"):
                status, _, body = request(self.app, "GET", f"{self.base}/{file['id']}/{kind}")
            self.assertEqual((status, json.loads(body)), (500, {"detail": "Internal Server Error"}))
        blob.unlink()
        blob.write_bytes(b"wrong size")
        with self.assertLogs("inventory_local.contract", "ERROR"):
            self.assertEqual(request(self.app, "GET", f"{self.base}/{file['id']}/download")[0], 500)
        discarded = self.upload(png)
        self.ok("DELETE", f"{self.base.removeprefix('/api')}/{discarded['id']}", None, 204)
        self.assertEqual(request(self.app, "GET", f"{self.base}/{discarded['id']}/preview")[0], 404)

    def test_a_client_leaving_during_a_download_closes_the_original(self) -> None:
        file = self.upload(bytes(1024 * 1024))
        path = f"{self.base}/{file['id']}/download"
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
            "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
            "root_path": "", "headers": [(b"host", f"127.0.0.1:{PORT}".encode())],
            "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", PORT),
        }
        sent: list[dict] = []

        async def receive() -> dict:
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            sent.append(message)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            run_app(self.app(scope, receive, send), sent)
            gc.collect()
        self.assertEqual([warning for warning in caught if issubclass(warning.category, ResourceWarning)], [])
        self.assertLess(sum(len(message.get("body", b"")) for message in sent), 1024 * 1024)

    def test_saved_files_cannot_be_discarded_directly(self) -> None:
        file = self.upload(b"data")
        self.ok("POST", self.items, {"values": [{"field_id": self.field["id"], "value": [file["id"]]}]}, 201)
        status, body = self.call("DELETE", f"{self.base.removeprefix('/api')}/{file['id']}")
        self.assertEqual((status, body["detail"]), (409, {
            "code": "attachment_already_attached",
            "message": "Saved attachments must be removed by editing their item.",
        }))

    def test_failed_uploads_leave_no_file_or_metadata(self) -> None:
        with self.assertLogs("inventory_local.contract", "ERROR"):
            self.assertEqual(self.stream([b"partial"], complete=False), 500)
        with closing(connect(self.database)) as db:
            db.execute("CREATE TRIGGER fail BEFORE INSERT ON inventory_attachments "
                       "BEGIN SELECT RAISE(ABORT, 'metadata failure'); END")
        with self.assertLogs("inventory_local.contract", "ERROR"):
            self.assertEqual(self.stream([b"data"]), 500)
        with closing(connect(self.database)) as db:
            db.execute("DROP TRIGGER fail")
        full = OSError(errno.ENOSPC, "No space left on device")
        with mock.patch("inventory_local.attachments.os.fsync", side_effect=full), \
                self.assertLogs("inventory_local.contract", "ERROR"):
            self.assertEqual(self.stream([b"data"]), 500)

        def delete_field() -> None:
            with closing(connect(self.database)) as db:
                db.execute("UPDATE inventory_fields SET deleted_at = '2026-01-01T00:00:00.000Z' WHERE id = ?",
                           (self.field["id"],))

        self.assertEqual(self.stream([b"first", b"last"], delete_field), 404)
        self.assertEqual((self.files(), self.rows("SELECT COUNT(*) FROM inventory_attachments")), ([], [(0,)]))

    def test_deletions_purge_originals_after_commit_and_keep_other_files(self) -> None:
        bound, staged = self.upload(b"bound"), self.upload(b"staged")
        item = self.ok("POST", self.items, {"values": [{"field_id": self.field["id"], "value": [bound["id"]]}]}, 201)
        other = self.ok("POST", "/inventories", {"name": "Other"}, 201)
        field = self.ok("POST", f"/inventories/{other['id']}/fields", {"name": "Files", "field_type": "attachment"}, 201)
        headers = {**WRITE_HEADERS, "content-type": "application/octet-stream", "x-file-name": "keep.txt"}
        status, _, body = request(self.app, "POST",
                                  f"/api/inventories/{other['id']}/fields/{field['id']}/attachments",
                                  headers=headers, body=b"keep")
        unrelated = json.loads(body)
        self.ok("DELETE", f"{self.items}/{item['id']}", {"expected_revision": item["revision"]}, 204)
        self.assertEqual(self.files(), sorted([f"{staged['id']}.blob", f"{unrelated['id']}.blob"]))
        self.ok("DELETE", f"/inventories/{self.inventory['id']}", None, 204)
        self.assertEqual(self.files(), [f"{unrelated['id']}.blob"])
        self.assertEqual(self.rows("SELECT id, filename, storage_purged FROM inventory_attachments WHERE id != ? "
                                   "ORDER BY id", unrelated["id"]),
                         sorted([(bound["id"], "", 1), (staged["id"], "", 1)]))

    def test_failed_removal_is_retried_without_changing_the_deletion_record(self) -> None:
        file = self.upload(b"data")
        blob = self.directory / f"{file['id']}.blob"
        blob.unlink()
        blob.mkdir()
        # The cleanup after the discard fails on the directory and logs it.
        with self.assertLogs("inventory_local.http", "ERROR"):
            self.ok("DELETE", f"{self.base.removeprefix('/api')}/{file['id']}", None, 204)
        record = "SELECT updated_at, deleted_at, storage_purged FROM inventory_attachments"
        [(updated, deleted, purged)] = self.rows(record)
        self.assertEqual(purged, 0)
        with self.assertRaises(ExceptionGroup):
            self.originals.cleanup()
        blob.rmdir()
        blob.write_bytes(b"leftover")
        self.originals.cleanup()
        self.assertEqual((self.rows(record), self.files()), ([(updated, deleted, 1)], []))
        self.originals.cleanup()
        self.assertEqual(self.rows(record), [(updated, deleted, 1)])

    def test_startup_completes_removals_left_by_an_interrupted_run(self) -> None:
        file = self.upload(b"data")
        # A crash after the deletion committed but before the original was removed.
        with closing(connect(self.database)) as db:
            db.execute("UPDATE inventory_attachments SET deleted_at = created_at, filename = '' WHERE id = ?",
                       (file["id"],))
        restarted = local_app(self.root)

        async def start_and_stop() -> None:
            async with restarted.router.lifespan_context(restarted):
                pass

        asyncio.run(start_and_stop())
        self.assertEqual((self.files(), self.rows("SELECT storage_purged FROM inventory_attachments")), ([], [(1,)]))

    def test_cleanup_keeps_originals_that_are_needed_again(self) -> None:
        retained, restored = self.upload(b"retained"), self.upload(b"restored")
        with closing(connect(self.database)) as db:
            db.execute("UPDATE inventory_attachments SET deleted_at = created_at")
        store = self.originals.store
        transaction, restore = store.transaction, [restored["id"]]

        @contextmanager
        def restored_meanwhile(*, write: bool = False):
            with transaction(write=write) as tx:
                yield tx
            if not write and restore:
                # Sync brings the record back after the pass listed it and before it removes the file.
                with closing(connect(self.database)) as db:
                    db.execute("UPDATE inventory_attachments SET deleted_at = NULL WHERE id = ?", (restore.pop(),))

        with mock.patch.object(store, "transaction", restored_meanwhile), self.originals.retain([retained["id"]]):
            self.originals.cleanup()
        purged = "SELECT id FROM inventory_attachments WHERE storage_purged = 1"
        self.assertEqual(self.files(), sorted(f"{file['id']}.blob" for file in (retained, restored)))
        self.assertEqual(self.rows(purged), [])
        # Once nothing needs it, the next pass removes the deleted original.
        self.originals.cleanup()
        self.assertEqual((self.files(), self.rows(purged)), ([f"{restored['id']}.blob"], [(retained["id"],)]))

    def test_expiry_and_sweep_spare_saved_recent_foreign_and_streaming_files(self) -> None:
        saved, abandoned = self.upload(b"saved"), self.upload(b"abandoned")
        self.ok("POST", self.items, {"values": [{"field_id": self.field["id"], "value": [saved["id"]]}]}, 201)
        with closing(connect(self.database)) as db:
            db.execute("UPDATE inventory_attachments SET created_at = '2000-01-01T00:00:00.000Z'")
        orphan, recent = f"{uuid.uuid4()}.upload", f"{uuid.uuid4()}.blob"
        for name in (orphan, recent, "user-file.txt"):
            (self.directory / name).write_bytes(b"x")
        os.utime(self.directory / orphan, (0, 0))
        self.originals.cleanup()
        self.assertEqual(self.files(), sorted([f"{saved['id']}.blob", recent, "user-file.txt"]))
        self.assertEqual(self.call("GET", f"{self.base.removeprefix('/api')}/{abandoned['id']}")[0], 404)

        def sweep_in_the_future() -> None:
            self.originals.cleanup(now=time.time() + STAGED_LIFETIME + 1)

        headers = {**WRITE_HEADERS, "content-type": "application/octet-stream", "x-file-name": "active"}
        chunks = iter([b"first", b"last"])

        async def body():
            yield next(chunks)
            await asyncio.to_thread(sweep_in_the_future)
            yield next(chunks)

        async def stage() -> object:
            return await self.originals.upload(self.inventory["id"], self.field["id"], "active", "text/plain", body())

        active = asyncio.run(stage())
        self.assertEqual((self.directory / f"{active.id}.blob").read_bytes(), b"firstlast")

    def test_preview_rules_are_domain_errors(self) -> None:
        from inventory_domain.previews import inspect_preview
        self.assertEqual(inspect_preview((IMAGES / "image.jpeg").read_bytes()), "image/jpeg")
        for header in (b"", b"\xff\xd8\xff", b"\xff\xd8\xff\xd9" + bytes(40), b"GIF89a" + bytes(7)):
            with self.assertRaises(DomainError):
                inspect_preview(header)


if __name__ == "__main__":
    unittest.main()
