"""Resumable uploads and ranged downloads of account originals on SQLite and PostgreSQL."""

import asyncio
import errno
import hashlib
import http.client
import json
import os
import socket
import stat
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from unittest import mock

from sqlalchemy import select, text

from inventory_server import accounts, devices, files
from inventory_server.api import Access
from inventory_server.app import create_app
from inventory_server.cli import main as server_main
from inventory_server.database import prepare_database, write_connection
from inventory_server.files import FileStore, add_reference, remove_references
from inventory_server.schema import file_instances, file_references, file_uploads
from inventory_server.transfers import TransferSlots

from asgi import PORT, request
from server_dialects import PostgresDatabase, SqliteDatabase, requires_postgresql, serving

CONTENT = bytes(range(256)) * 40 + b"tail"
OCTETS = "application/offset+octet-stream"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def streamed(app, path: str, headers: dict[str, str], parts: list[bytes]) -> list[dict]:
    """Send ``parts`` as one request body, then a disconnect instead of the rest; return the sent messages."""
    sent: list[dict] = []

    async def run() -> None:
        messages = [{"type": "http.request", "body": part, "more_body": True} for part in parts]
        messages.append({"type": "http.disconnect"})

        async def receive() -> dict:
            if messages:
                return messages.pop(0)
            await asyncio.Event().wait()

        async def send(message: dict) -> None:
            sent.append(message)

        raw = [(b"host", f"127.0.0.1:{PORT}".encode())] + [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "PATCH", "scheme": "http",
            "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": raw,
            "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", PORT),
        }
        await app(scope, receive, send)

    asyncio.run(run())
    return sent


class FileTests:
    """Transfer rules of both dialects; mixed with a database class."""

    def setUp(self) -> None:
        self.setUpDatabase()
        self.db = self.engine()
        prepare_database(self.db)
        self.home = accounts.bootstrap(self.db, "home")
        self.files = FileStore(self.db, self.paths, 0)
        self.slots = TransferSlots(16)
        self.app = create_app("sync", (), Access(self.db, self.files, self.slots))
        self.laptop = self.pair("Laptop")
        self.phone = self.pair("Phone")

    def pair(self, name: str, account_id: str | None = None) -> devices.Paired:
        code = devices.create_pairing_code(self.db, account_id or self.home.id)
        return devices.redeem(self.db, code.code, name)

    def call(self, method: str, path: str, device: devices.Paired | None = None, body: bytes | None = None,
             headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
        given = dict(headers or {})
        if device is not None:
            given["authorization"] = f"Bearer {device.credential}"
        return request(self.app, method, path, headers=given, body=body)

    def create(self, device: devices.Paired, data: bytes = CONTENT, sha256: str | None = None,
               byte_size: int | None = None) -> tuple[int, dict]:
        body = {"sha256": sha256 or digest(data), "byte_size": len(data) if byte_size is None else byte_size}
        status, _, content = self.call("POST", "/api/v1/uploads", device, json.dumps(body).encode(), {"content-type": "application/json"})
        return status, json.loads(content)

    def patch(self, device: devices.Paired, upload_id: str, offset: int, data: bytes) -> tuple[int, dict[str, str], bytes]:
        return self.call(
            "PATCH", f"/api/v1/uploads/{upload_id}", device, data, {"content-type": OCTETS, "upload-offset": str(offset)},
        )

    def complete(self, device: devices.Paired, upload_id: str) -> tuple[int, dict]:
        status, _, content = self.call("POST", f"/api/v1/uploads/{upload_id}/complete", device)
        return status, json.loads(content)

    def upload(self, device: devices.Paired, data: bytes = CONTENT) -> dict:
        status, created = self.create(device, data)
        self.assertEqual((status, created["status"]), (201, "created"))
        upload_id = created["upload"]["id"]
        self.assertEqual(self.patch(device, upload_id, 0, data)[0], 204)
        status, completed = self.complete(device, upload_id)
        self.assertEqual(status, 200, completed)
        return {"id": upload_id, **completed["file"]}

    def rows(self, table) -> list:
        with self.db.connect() as connection:
            return connection.execute(select(table)).all()

    def published_files(self) -> list[str]:
        directory = self.paths.originals / self.home.id / "files"
        return sorted(os.listdir(directory)) if directory.exists() else []

    def code(self, response: tuple[int, dict[str, str], bytes]) -> tuple[int, str]:
        return response[0], json.loads(response[2])["detail"]["code"]

    def test_an_upload_in_parts_is_verified_and_published_read_only_and_held_for_its_device(self) -> None:
        status, created = self.create(self.laptop)
        self.assertEqual(status, 201)
        upload = created["upload"]
        self.assertEqual((upload["offset"], upload["byte_size"]), (0, len(CONTENT)))
        staging = self.paths.originals / self.home.id / "staging" / upload["id"]
        self.assertEqual(stat.S_IMODE(staging.stat().st_mode), 0o600)
        status, headers, _ = self.patch(self.laptop, upload["id"], 0, CONTENT[:1000])
        self.assertEqual((status, headers["upload-offset"], headers["cache-control"]), (204, "1000", "no-store"))
        status, headers, _ = self.call("HEAD", f"/api/v1/uploads/{upload['id']}", self.laptop)
        self.assertEqual((status, headers["upload-offset"], headers["upload-length"]), (200, "1000", str(len(CONTENT))))
        self.assertEqual(self.patch(self.laptop, upload["id"], 1000, CONTENT[1000:])[1]["upload-offset"], str(len(CONTENT)))
        status, completed = self.complete(self.laptop, upload["id"])
        self.assertEqual((status, completed), (200, {"file": {"sha256": digest(CONTENT), "byte_size": len(CONTENT)}}))
        published = self.paths.originals / self.home.id / "files" / upload["id"]
        self.assertEqual((published.read_bytes(), stat.S_IMODE(published.stat().st_mode)), (CONTENT, 0o400))
        self.assertFalse(staging.exists())
        self.assertEqual([(row.id, row.state) for row in self.rows(file_instances)], [(upload["id"], "published")])
        self.assertEqual(self.rows(file_uploads), [])
        self.assertEqual(
            [(row.instance_id, row.holder_kind, row.holder_id) for row in self.rows(file_references)],
            [(upload["id"], "upload", self.laptop.device.id)],
        )
        status, headers, body = self.call("GET", f"/api/v1/files/{digest(CONTENT)}", self.phone)
        self.assertEqual((status, body), (200, CONTENT))
        self.assertEqual(
            (headers["etag"], headers["content-type"], headers["accept-ranges"], headers["content-length"]),
            (f'"{digest(CONTENT)}"', "application/octet-stream", "bytes", str(len(CONTENT))),
        )
        status, headers, body = self.call("HEAD", f"/api/v1/files/{digest(CONTENT)}", self.phone)
        self.assertEqual((status, headers["content-length"], body), (200, str(len(CONTENT)), b""))

    def test_downloads_serve_one_byte_range(self) -> None:
        self.upload(self.laptop)
        empty = self.upload(self.laptop, b"")
        path = f"/api/v1/files/{digest(CONTENT)}"
        size = len(CONTENT)
        for header, start, end in (("bytes=10-19", 10, 19), ("bytes=10000-", 10000, size - 1), ("bytes=-4", size - 4, size - 1),
                                   ("bytes=5-999999", 5, size - 1)):
            with self.subTest(header=header):
                status, headers, body = self.call("GET", path, self.laptop, headers={"range": header})
                self.assertEqual((status, body), (206, CONTENT[start:end + 1]))
                self.assertEqual(headers["content-range"], f"bytes {start}-{end}/{size}")
        for header in ("bytes=1-2,4-5", "items=1-2", "bytes=9-3"):
            with self.subTest(header=header):
                self.assertEqual(self.call("GET", path, self.laptop, headers={"range": header})[0::2], (200, CONTENT))
        for target, header in ((path, f"bytes={size}-"), (path, "bytes=-0"), (f"/api/v1/files/{empty['sha256']}", "bytes=0-")):
            with self.subTest(header=header):
                status, headers, body = self.call("GET", target, self.laptop, headers={"range": header})
                self.assertEqual((status, json.loads(body)["detail"]["code"]), (416, "range_not_satisfiable"))
        self.assertEqual(self.call("GET", f"/api/v1/files/{empty['sha256']}", self.laptop)[0::2], (200, b""))
        self.assertEqual(self.slots._devices.total(), 0)

    def test_a_wrong_offset_or_excess_bytes_leave_the_confirmed_offset(self) -> None:
        upload_id = self.create(self.laptop)[1]["upload"]["id"]
        self.patch(self.laptop, upload_id, 0, CONTENT[:100])
        response = self.patch(self.laptop, upload_id, 50, CONTENT[50:200])
        self.assertEqual((self.code(response), response[1]["upload-offset"]), ((409, "offset_mismatch"), "100"))
        response = self.patch(self.laptop, upload_id, 100, CONTENT[100:] + b"x")
        self.assertEqual((self.code(response), response[1]["upload-offset"]), ((413, "upload_too_large"), "100"))
        writer = self.files.append(self.laptop.device, upload_id, 100)
        writer.write(CONTENT[100:200])
        with self.assertRaises(files.FileError) as refused:
            writer.write(CONTENT[200:] + b"x")
        self.assertEqual(refused.exception.code, "upload_too_large")
        self.assertEqual(writer.finish(), 100)
        staging = self.paths.originals / self.home.id / "staging" / upload_id
        self.assertEqual(staging.read_bytes(), CONTENT[:100])
        response = self.patch(self.laptop, upload_id, 100, b"")
        self.assertEqual((response[0], response[1]["upload-offset"]), (204, "100"))
        response = self.call(
            "PATCH", f"/api/v1/uploads/{upload_id}", self.laptop, b"x", {"content-type": "application/json", "upload-offset": "100"},
        )
        self.assertEqual(self.code(response), (415, "unsupported_media_type"))
        for offset in ("", "-1", "1e3"):
            response = self.call(
                "PATCH", f"/api/v1/uploads/{upload_id}", self.laptop, b"x", {"content-type": OCTETS, "upload-offset": offset},
            )
            self.assertEqual(self.code(response), (422, "invalid_request"))
        status, body = self.complete(self.laptop, upload_id)
        self.assertEqual((status, body["detail"]["code"]), (409, "upload_incomplete"))

    def test_upload_bodies_are_streamed_beyond_the_api_body_limit(self) -> None:
        data = os.urandom(300 * 1024)
        self.assertEqual(self.upload(self.laptop, data)["sha256"], digest(data))

    def test_bytes_received_before_a_dropped_connection_are_confirmed_and_leftovers_dropped(self) -> None:
        upload_id = self.create(self.laptop)[1]["upload"]["id"]
        headers = {"authorization": f"Bearer {self.laptop.credential}", "content-type": OCTETS, "upload-offset": "0"}
        streamed(self.app, f"/api/v1/uploads/{upload_id}", headers, [CONTENT[:700], CONTENT[700:1500]])
        self.assertEqual(self.files.upload(self.laptop.device, upload_id).received, 1500)
        # Bytes past the confirmed offset (a crash before confirming) are dropped on the next request.
        staging = self.paths.originals / self.home.id / "staging" / upload_id
        with staging.open("ab") as file:
            file.write(b"garbage")
        self.assertEqual(self.patch(self.laptop, upload_id, 1500, CONTENT[1500:])[0], 204)
        self.assertEqual(self.complete(self.laptop, upload_id)[0], 200)

    def test_wrong_bytes_are_refused_and_the_upload_removed(self) -> None:
        upload_id = self.create(self.laptop)[1]["upload"]["id"]
        self.patch(self.laptop, upload_id, 0, b"y" * len(CONTENT))
        with self.assertLogs("inventory_server.files", "WARNING"):
            status, body = self.complete(self.laptop, upload_id)
        self.assertEqual((status, body["detail"]["code"]), (422, "hash_mismatch"))
        self.assertEqual((self.rows(file_uploads), self.rows(file_instances), self.published_files()), ([], [], []))
        self.assertEqual(os.listdir(self.paths.originals / self.home.id / "staging"), [])
        self.assertEqual(self.code(self.call("HEAD", f"/api/v1/uploads/{upload_id}", self.laptop))[0], 404)
        for sha256, size in (("A" * 64, 1), ("a" * 63, 1), (digest(b""), -1)):
            status, body = self.create(self.laptop, sha256=sha256, byte_size=size)
            self.assertEqual((status, body["detail"]["code"]), (422, "invalid_file"))
        status, _, content = self.call(
            "POST", "/api/v1/uploads", self.laptop, json.dumps({"sha256": digest(b""), "byte_size": True}).encode(),
            {"content-type": "application/json"},
        )
        self.assertEqual((status, json.loads(content)["detail"]["code"]), (422, "invalid_request"))

    def test_content_the_account_holds_is_not_uploaded_again_but_held(self) -> None:
        first = self.upload(self.laptop)
        status, body = self.create(self.phone)
        self.assertEqual((status, body), (200, {"status": "present", "file": {"sha256": digest(CONTENT), "byte_size": len(CONTENT)}}))
        self.assertEqual(
            sorted((row.instance_id, row.holder_id) for row in self.rows(file_references)),
            sorted([(first["id"], self.laptop.device.id), (first["id"], self.phone.device.id)]),
        )
        status, body = self.create(self.phone, sha256=digest(CONTENT), byte_size=len(CONTENT) + 1)
        self.assertEqual((status, body["detail"]["code"]), (422, "hash_mismatch"))

    def test_simultaneous_uploads_of_the_same_content_publish_one_instance(self) -> None:
        ids = [self.create(device)[1]["upload"]["id"] for device in (self.laptop, self.phone)]
        for device, upload_id in zip((self.laptop, self.phone), ids):
            self.patch(device, upload_id, 0, CONTENT)
        barrier = threading.Barrier(2)
        stage = FileStore._stage_publication

        def staged(store, *args) -> None:
            stage(store, *args)
            barrier.wait(timeout=10)

        with mock.patch.object(FileStore, "_stage_publication", staged), ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda pair: self.complete(*pair), zip((self.laptop, self.phone), ids)))
        self.assertEqual([status for status, _ in results], [200, 200])
        instances = self.rows(file_instances)
        self.assertEqual([row.state for row in instances], ["published"])
        self.assertEqual(self.published_files(), [instances[0].id])
        self.assertEqual(
            sorted(row.holder_id for row in self.rows(file_references) if row.instance_id == instances[0].id),
            sorted([self.laptop.device.id, self.phone.device.id]),
        )
        self.assertEqual(self.rows(file_uploads), [])

    def test_a_revoked_device_cannot_continue_or_publish(self) -> None:
        upload_id = self.create(self.laptop)[1]["upload"]["id"]
        self.patch(self.laptop, upload_id, 0, CONTENT)
        stage = FileStore._stage_publication

        def revoked_meanwhile(store, *args) -> None:
            stage(store, *args)
            devices.revoke(self.db, self.home.id, self.laptop.device.id)

        with mock.patch.object(FileStore, "_stage_publication", revoked_meanwhile):
            self.assertEqual(self.code(self.call("POST", f"/api/v1/uploads/{upload_id}/complete", self.laptop)), (401, "not_authenticated"))
        self.assertEqual((self.rows(file_instances), self.rows(file_uploads), self.published_files()), ([], [], []))
        upload_id = self.create(self.phone)[1]["upload"]["id"]
        accounts.lock_account(self.db, self.home.id)
        self.assertEqual(self.code(self.patch(self.phone, upload_id, 0, CONTENT))[0], 401)
        accounts.unlock_account(self.db, self.home.id)
        self.assertEqual(self.patch(self.phone, upload_id, 0, CONTENT)[0], 204)

    def test_too_little_space_or_a_full_disk_keep_the_confirmed_offset(self) -> None:
        with mock.patch.object(files, "_free_bytes", return_value=len(CONTENT) - 1):
            self.assertEqual(self.code(self.call(
                "POST", "/api/v1/uploads", self.laptop, json.dumps({"sha256": digest(CONTENT), "byte_size": len(CONTENT)}).encode(),
                {"content-type": "application/json"},
            )), (507, "insufficient_storage"))
        upload_id = self.create(self.laptop)[1]["upload"]["id"]
        self.patch(self.laptop, upload_id, 0, CONTENT[:100])
        write = files._write

        def full(fd: int, data: bytes) -> None:
            write(fd, data[:10])
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(files, "_write", full):
            response = self.patch(self.laptop, upload_id, 100, CONTENT[100:])
        self.assertEqual((self.code(response), response[1]["upload-offset"]), ((507, "insufficient_storage"), "100"))
        staging = self.paths.originals / self.home.id / "staging" / upload_id
        self.assertEqual(staging.read_bytes(), CONTENT[:100])
        self.files.free_space_reserve = 10**18
        self.assertEqual(self.code(self.patch(self.laptop, upload_id, 100, CONTENT[100:])), (507, "insufficient_storage"))
        self.files.free_space_reserve = 0
        self.assertEqual(self.patch(self.laptop, upload_id, 100, CONTENT[100:])[0], 204)
        self.assertEqual(self.complete(self.laptop, upload_id)[0], 200)
        self.assertEqual([row.state for row in self.rows(file_instances)], ["published"])

    def test_a_publication_interrupted_after_the_move_is_completed_at_start(self) -> None:
        upload_id = self.create(self.laptop)[1]["upload"]["id"]
        self.patch(self.laptop, upload_id, 0, CONTENT)
        with mock.patch.object(FileStore, "_finish", side_effect=RuntimeError("crash")):
            self.assertEqual(self.call("POST", f"/api/v1/uploads/{upload_id}/complete", self.laptop)[0], 500)
        self.assertEqual([row.state for row in self.rows(file_instances)], ["pending"])
        self.assertEqual(self.call("GET", f"/api/v1/files/{digest(CONTENT)}", self.laptop)[0], 404)
        FileStore(self.engine(), self.paths, 0).recover()
        self.assertEqual([(row.id, row.state) for row in self.rows(file_instances)], [(upload_id, "published")])
        self.assertEqual([row.holder_id for row in self.rows(file_references)], [self.laptop.device.id])
        self.assertEqual(self.rows(file_uploads), [])
        self.assertEqual(self.call("GET", f"/api/v1/files/{digest(CONTENT)}", self.laptop)[0::2], (200, CONTENT))

    def test_a_publication_interrupted_before_the_move_can_be_completed_again(self) -> None:
        upload_id = self.create(self.laptop)[1]["upload"]["id"]
        self.patch(self.laptop, upload_id, 0, CONTENT)
        with mock.patch.object(files.os, "rename", side_effect=OSError("crash")):
            self.assertEqual(self.call("POST", f"/api/v1/uploads/{upload_id}/complete", self.laptop)[0], 500)
        # A retry without restart finds the pending instance and publishes from the staging file.
        self.assertEqual(self.complete(self.laptop, upload_id)[0], 200)
        with mock.patch.object(files.os, "rename", side_effect=OSError("crash")):
            other = self.create(self.laptop, b"other")[1]["upload"]["id"]
            self.patch(self.laptop, other, 0, b"other")
            self.assertEqual(self.call("POST", f"/api/v1/uploads/{other}/complete", self.laptop)[0], 500)
        FileStore(self.engine(), self.paths, 0).recover()
        self.assertEqual(self.files.upload(self.laptop.device, other).received, 5)
        self.assertEqual(self.complete(self.laptop, other)[0], 200)
        self.assertEqual(sorted(row.state for row in self.rows(file_instances)), ["published", "published"])

    def test_uploads_belong_to_their_device_and_transfers_are_limited(self) -> None:
        upload_id = self.create(self.laptop)[1]["upload"]["id"]
        for method, path in (("HEAD", f"/api/v1/uploads/{upload_id}"), ("POST", f"/api/v1/uploads/{upload_id}/complete"),
                             ("DELETE", f"/api/v1/uploads/{upload_id}"), ("HEAD", f"/api/v1/uploads/{uuid.uuid4()}"),
                             ("HEAD", "/api/v1/uploads/not-an-id")):
            self.assertEqual(self.call(method, path, self.phone)[0], 404, (method, path))
        self.assertEqual(self.call("GET", f"/api/v1/files/{digest(CONTENT)}", self.laptop)[0], 404)
        self.assertEqual(self.call("GET", f"/api/v1/files/{digest(CONTENT)}")[0], 401)
        self.assertEqual(self.call("DELETE", f"/api/v1/uploads/{upload_id}", self.laptop)[0], 204)
        self.assertEqual(self.rows(file_uploads), [])
        self.upload(self.laptop)
        for _ in range(4):
            self.slots.acquire(self.laptop.device.id)
        response = self.call("GET", f"/api/v1/files/{digest(CONTENT)}", self.laptop)
        self.assertEqual((self.code(response), response[1]["retry-after"]), ((503, "busy"), "5"))
        self.assertEqual(self.call("GET", f"/api/v1/files/{digest(CONTENT)}", self.phone)[0], 200)
        with mock.patch.object(files, "UPLOADS_PER_DEVICE", 2):
            self.create(self.phone, b"a")
            self.create(self.phone, b"b")
            self.assertEqual(self.create(self.phone, b"c")[1]["detail"]["code"], "too_many_uploads")

    def reference(self, kind: str, holder: str, sha256: str = digest(CONTENT), remove: bool = False) -> None:
        with write_connection(self.db) as connection, connection.begin():
            if remove:
                remove_references(connection, self.home.id, kind, [holder])
            else:
                add_reference(connection, self.home.id, sha256, kind, holder)

    def later(self, hours: int = 25):
        """Run cleanup as if ``hours`` had passed."""
        return mock.patch.object(files, "_now", return_value=files._now() + timedelta(hours=hours))

    def test_an_original_stays_while_any_reference_holds_it(self) -> None:
        stored = self.upload(self.laptop)
        self.assertEqual(self.create(self.phone)[1]["status"], "present")
        holders = [("attachment", str(uuid.uuid4())), ("case", str(uuid.uuid4())), ("backup", str(uuid.uuid4()))]
        for kind, holder in holders:
            self.reference(kind, holder)
        self.reference(*holders[0])
        with self.later():
            self.files.cleanup()
        self.assertEqual(sorted(row.holder_kind for row in self.rows(file_references)), ["attachment", "backup", "case"])
        for kind, holder in holders:
            self.files.cleanup()
            self.assertEqual(self.published_files(), [stored["id"]], kind)
            self.reference(kind, holder, remove=True)
        self.files.cleanup()
        self.assertEqual((self.rows(file_instances), self.published_files()), ([], []))
        self.assertEqual(self.call("GET", f"/api/v1/files/{digest(CONTENT)}", self.laptop)[0], 404)
        with self.assertRaises(files.FileError) as refused:
            self.reference("attachment", str(uuid.uuid4()))
        self.assertEqual(refused.exception.code, "file_not_found")
        with self.assertRaises(ValueError):
            self.reference("view", str(uuid.uuid4()))

    def test_a_new_upload_during_a_release_keeps_the_new_instance(self) -> None:
        old = self.upload(self.laptop)["id"]
        unlink = FileStore._unlink_file
        uploaded = []

        def upload_meanwhile(store, account_id: str, instance_id: str) -> None:
            if not uploaded:
                self.assertEqual(self.create(self.phone)[1]["status"], "created")
                uploaded.append(self.upload(self.phone)["id"])
            unlink(store, account_id, instance_id)

        with self.later(), mock.patch.object(FileStore, "_unlink_file", upload_meanwhile):
            self.files.cleanup()
        self.assertNotEqual(uploaded[0], old)
        self.assertEqual([(row.id, row.state) for row in self.rows(file_instances)], [(uploaded[0], "published")])
        self.assertEqual(self.published_files(), [uploaded[0]])
        self.assertEqual(self.call("GET", f"/api/v1/files/{digest(CONTENT)}", self.laptop)[0::2], (200, CONTENT))

    def test_every_release_stage_is_finished_by_the_next_cleanup(self) -> None:
        old = self.upload(self.laptop)["id"]
        with self.later(), mock.patch.object(FileStore, "_unlink_file", side_effect=OSError("crash")), self.assertRaises(OSError):
            self.files.cleanup()
        self.assertEqual([row.state for row in self.rows(file_instances)], ["releasing"])
        self.assertEqual(self.published_files(), [old])
        with self.assertRaises(files.FileError):
            self.reference("attachment", str(uuid.uuid4()))
        self.assertEqual(self.call("GET", f"/api/v1/files/{digest(CONTENT)}", self.laptop)[0], 404)
        self.files.cleanup()
        self.assertEqual((self.rows(file_instances), self.published_files()), ([], []))
        # Crash after the file was removed but before its row was.
        other = self.upload(self.laptop, b"other")["id"]
        with write_connection(self.db) as connection, connection.begin():
            connection.execute(text("UPDATE file_references SET expires_at = '2000-01-01T00:00:00.000Z'"))
            connection.execute(text("UPDATE file_instances SET state = 'releasing'"))
        (self.paths.originals / self.home.id / "files" / other).unlink()
        self.files.cleanup()
        self.assertEqual((self.rows(file_instances), self.rows(file_references)), ([], []))

    def test_expired_uploads_and_files_without_rows_are_removed(self) -> None:
        expired = self.create(self.laptop)[1]["upload"]["id"]
        self.patch(self.laptop, expired, 0, CONTENT[:10])
        running = self.create(self.laptop, b"running")[1]["upload"]["id"]
        self.files._claim(self.home.id, running)
        staging = self.paths.originals / self.home.id / "staging"
        stored = self.paths.originals / self.home.id / "files"
        stored.mkdir(exist_ok=True)
        (staging / "orphan-old").write_bytes(b"x")
        os.utime(staging / "orphan-old", (time.time() - 7200, time.time() - 7200))
        (staging / "orphan-new").write_bytes(b"x")
        (stored / str(uuid.uuid4())).write_bytes(b"x")
        self.files.cleanup()
        self.assertEqual(sorted(os.listdir(staging)), sorted([expired, running, "orphan-new"]))
        self.assertEqual(os.listdir(stored), [])
        with self.later():
            self.files.cleanup()
        self.assertEqual(sorted(os.listdir(staging)), sorted([running]))
        self.assertEqual([row.id for row in self.rows(file_uploads)], [running])
        self.files._release(self.home.id, running)
        self.assertEqual(self.code(self.call("HEAD", f"/api/v1/uploads/{expired}", self.laptop))[0], 404)

    def test_an_interrupted_transfer_resumes_against_a_running_server_without_holding_locks(self) -> None:
        data = os.urandom(4 * 1024 * 1024)
        with serving("sync", self.root, self.environment()) as ready:
            port = ready["port"]
            auth = {"Authorization": f"Bearer {self.laptop.credential}"}

            def call(method: str, path: str, body: bytes | None = None, headers: dict | None = None):
                with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=20)) as connection:
                    connection.request(method, path, body=body, headers={**auth, **(headers or {})})
                    response = connection.getresponse()
                    return response.status, dict(response.getheaders()), response.read()

            status, _, body = call("POST", "/api/v1/uploads", json.dumps({"sha256": digest(data), "byte_size": len(data)}).encode(),
                                   {"Content-Type": "application/json"})
            self.assertEqual(status, 201)
            upload_id = json.loads(body)["upload"]["id"]
            half = len(data) // 2
            with closing(socket.create_connection(("127.0.0.1", port), timeout=20)) as raw:
                raw.sendall((
                    f"PATCH /api/v1/uploads/{upload_id} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    f"Authorization: Bearer {self.laptop.credential}\r\nContent-Type: {OCTETS}\r\n"
                    f"Upload-Offset: 0\r\nContent-Length: {len(data)}\r\n\r\n"
                ).encode() + data[:half])
                time.sleep(0.5)
                # While the body pauses, other writes of the account proceed at once.
                started = time.monotonic()
                devices.create_pairing_code(self.engine(), self.home.id)
                self.assertLess(time.monotonic() - started, 2)
            deadline = time.monotonic() + 10
            while (offset := int(call("HEAD", f"/api/v1/uploads/{upload_id}")[1]["upload-offset"])) == 0:
                self.assertLess(time.monotonic(), deadline, "the received bytes were never confirmed")
                time.sleep(0.1)
            self.assertLessEqual(offset, half)
            status, headers, _ = call("PATCH", f"/api/v1/uploads/{upload_id}", data[offset:], {"Content-Type": OCTETS, "Upload-Offset": str(offset)})
            self.assertEqual((status, headers["upload-offset"]), (204, str(len(data))))
            self.assertEqual(call("POST", f"/api/v1/uploads/{upload_id}/complete")[0], 200)
            status, _, body = call("GET", f"/api/v1/files/{digest(data)}", headers={"Range": f"bytes={half}-"})
            self.assertEqual((status, body), (206, data[half:]))
            self.assertEqual(call("GET", f"/api/v1/files/{digest(data)}")[2], data)


class SqliteFileTests(FileTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresFileTests(FileTests, PostgresDatabase, unittest.TestCase):
    def test_no_account_learns_of_another_accounts_files_or_uploads(self) -> None:
        mine = self.upload(self.laptop)
        open_upload = self.create(self.laptop, b"open")[1]["upload"]["id"]
        other = accounts.create_account(self.db, "other")
        stranger = self.pair("Stranger", other.id)
        status, body = self.create(stranger)
        self.assertEqual((status, body["status"]), (201, "created"))
        unknown = self.call("GET", f"/api/v1/files/{'0' * 64}", stranger)
        self.assertEqual(self.call("GET", f"/api/v1/files/{mine['sha256']}", stranger)[0::2], unknown[0::2])
        self.assertEqual(unknown[0], 404)
        for path in (f"/api/v1/uploads/{open_upload}", f"/api/v1/uploads/{uuid.uuid4()}"):
            self.assertEqual(self.code(self.patch(stranger, path.rsplit("/", 1)[1], 0, b"open")), (404, "upload_not_found"))
        with self.db.connect() as connection:
            accounts_with_files = connection.execute(text("SELECT DISTINCT account_id FROM file_instances")).scalars().all()
        self.assertEqual(accounts_with_files, [self.home.id])

    def test_deleting_an_account_removes_its_originals_also_after_an_interruption(self) -> None:
        for name in ("other", "third"):
            account = accounts.create_account(self.db, name)
            device = self.pair("Device", account.id)
            self.upload(device)
            self.create(device, b"open")
        with mock.patch.dict(os.environ, self.environment()), mock.patch("sys.stdout"):
            other = accounts.find_account(self.db, "other")
            code = server_main("sync", ["--data-root", str(self.root), "account", "delete", "other", "--confirm", "other"])
        self.assertEqual(code, 0)
        self.assertFalse((self.paths.originals / other.id).exists())
        third = accounts.find_account(self.db, "third")
        accounts.delete_account(self.db, third.id, "third")
        self.assertTrue((self.paths.originals / third.id).exists())
        self.files.cleanup()
        self.assertFalse((self.paths.originals / third.id).exists())
        with self.db.connect() as connection:
            for table in ("file_instances", "file_uploads", "file_references"):
                owners = set(connection.execute(text(f"SELECT account_id FROM {table}")).scalars())
                self.assertEqual(owners & {other.id, third.id}, set(), table)


if __name__ == "__main__":
    unittest.main()
