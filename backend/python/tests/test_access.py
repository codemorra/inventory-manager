import hashlib
import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from asgi import BACKEND, ORIGIN, PORT, WRITE_HEADERS, local_app, request

ARCHIVE = (BACKEND / "test" / "fixtures" / "compatibility-1.1.0" / "inventory.zip").read_bytes()
JSON = {"content-type": "application/json"}
DENIED = (
    {"origin": "http://example.test", "x-inventory-local": "1"},
    {"origin": "null", "x-inventory-local": "1"},
    {"origin": f"http://127.0.0.1:{PORT + 1}", "x-inventory-local": "1"},
    {"origin": f"http://localhost:{PORT}", "x-inventory-local": "1"},
    {"origin": ORIGIN},
    {"origin": ORIGIN, "x-inventory-local": "true"},
    {"x-inventory-local": "1"},
    {"authorization": "Bearer unauthorized-token-unauthorized-token"},
    {},
)


def state(root: Path) -> tuple[list[str], dict[str, str]]:
    """Every table row and every file below the root, except the log."""
    with closing(sqlite3.connect(f"file:{root / 'data' / 'inventory.db'}?mode=ro", uri=True)) as db:
        rows = list(db.iterdump())
    files = {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
        for path in sorted(root.rglob("*")) if "logs" not in path.parts
    }
    return rows, files


class AccessProtectionTest(unittest.TestCase):
    """The write routes ported in this branch reject foreign, originless and unproven writes unchanged."""

    def call(self, method: str, path: str, headers: dict[str, str] | None = None, body: object = None):
        raw = body if isinstance(body, bytes) else None if body is None else json.dumps(body).encode()
        extra = JSON if body is not None and not isinstance(body, bytes) else {}
        status, _, content = request(self.app, method, path, headers={**WRITE_HEADERS, **extra, **(headers or {})},
                                     body=raw)
        self.assertLess(status, 300, content)
        return json.loads(content) if content else None

    def test_new_write_routes_reject_unauthorized_requests_without_changes(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.app = local_app(root, api_token="a" * 40)
            inventory = self.call("POST", "/api/inventories", body={"name": "Protected"})["id"]
            base = f"/api/inventories/{inventory}"
            field = self.call("POST", f"{base}/fields", body={"name": "Files", "field_type": "attachment"})["id"]
            uploads = f"{base}/fields/{field}/attachments"
            upload = {"content-type": "application/octet-stream", "x-file-name": "kept.txt"}
            attachment = self.call("POST", uploads, upload, b"kept")["id"]
            export = self.call("POST", f"{base}/exports")["id"]
            zipped = {"content-type": "application/zip"}
            preview = self.call("POST", "/api/inventory-imports", zipped, ARCHIVE)["id"]
            csv = {"content-type": "text/csv"}
            table = self.call("POST", "/api/inventory-table-imports?format=csv", csv, b"Name\nA\n")["id"]
            backup = self.call("POST", "/api/backups")["filename"]
            restore = self.call("POST", "/api/backup-restores", body={"filename": backup})["id"]
            revision = json.loads(request(self.app, "GET", "/api/application-settings")[2])["revision"]
            writes = (
                ("POST", uploads, upload, b"intruder"),
                ("DELETE", f"{uploads}/{attachment}", {}, None),
                ("POST", f"{base}/exports", {}, None),
                ("DELETE", f"{base}/exports/{export}", {}, None),
                ("POST", "/api/inventory-imports", zipped, ARCHIVE),
                ("POST", f"/api/inventory-imports/{preview}/confirm", JSON, b'{"name":"Intruder"}'),
                ("DELETE", f"/api/inventory-imports/{preview}", {}, None),
                ("POST", "/api/inventory-table-imports?format=csv", csv, b"Name\nB\n"),
                ("POST", f"/api/inventory-table-imports/{table}/validate", JSON, b"{}"),
                ("POST", f"/api/inventory-table-imports/{table}/confirm", JSON, b"{}"),
                ("DELETE", f"/api/inventory-table-imports/{table}", {}, None),
                ("PUT", "/api/backups/schedule", JSON, json.dumps({
                    "expected_revision": revision, "policy": {"frequency": "daily", "retention": 3},
                }).encode()),
                ("POST", "/api/backups", {}, None),
                ("DELETE", f"/api/backups/{backup}", {}, None),
                ("POST", "/api/backup-restores", JSON, json.dumps({"filename": backup}).encode()),
                ("DELETE", f"/api/backup-restores/{restore}", {}, None),
                ("POST", f"/api/backup-restores/{restore}/confirm", {}, None),
                ("PUT", "/api/storage-locations", JSON, json.dumps({
                    "expected_revision": revision, "backupsDirectory": str(root / "moved"),
                }).encode()),
                ("DELETE", "/api/storage-locations", JSON, json.dumps({"expected_revision": revision}).encode()),
                ("PATCH", "/api/application-settings", JSON, json.dumps({
                    "expected_revision": revision, "preferences": {"theme": "dark"},
                }).encode()),
            )
            before = state(root)
            for method, path, headers, body in writes:
                for denied in DENIED:
                    with self.subTest(method=method, path=path, headers=denied):
                        status, _, content = request(self.app, method, path, headers={**headers, **denied}, body=body)
                        self.assertEqual(status, 403)
                        self.assertEqual(json.loads(content), {"detail": "Local write authorization required."})
                with self.subTest(method=method, path=path, host="foreign"):
                    status, _, _ = request(self.app, method, path, headers={
                        **headers, **WRITE_HEADERS, "host": "attacker.test",
                    }, body=body)
                    self.assertEqual(status, 400)
            self.assertEqual(state(root), before)
            # The same request with a valid token is accepted, so the rejections were not incidental.
            status, _, _ = request(self.app, "PATCH", "/api/application-settings", headers={
                **JSON, "authorization": f"Bearer {'a' * 40}",
            }, body=json.dumps({"expected_revision": revision, "preferences": {"theme": "dark"}}).encode())
            self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
