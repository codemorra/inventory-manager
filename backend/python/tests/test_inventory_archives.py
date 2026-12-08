"""Exercise inventory exports and archive imports over the Local API."""

import asyncio
import io
import json
import os
import time
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from asgi import WRITE_HEADERS, local_app, request
from inventory_local import exports as export_module
from inventory_local.attachments import ManagedOriginals
from inventory_local.database import connect
from inventory_local.exports import EXPORT_LIFETIME, STALE_WORKSPACE, Exports
from inventory_local.imports import IMPORT_LIFETIME, Imports
from inventory_local.sqlite import SqliteStore


def zip_bytes(entries: dict[str, bytes], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return output.getvalue()


class InventoryArchiveTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.app = local_app(self.root)
        self.database = self.root / "data" / "inventory.db"
        self.attachments = self.root / "data" / "attachments"
        self.temp = self.root / "temp"
        self.inventory = self.ok("POST", "/inventories", {"name": "Lab: gear?", "description": "Shared"}, 201)
        base = f"/inventories/{self.inventory['id']}"
        self.base = base
        self.name = self.ok("POST", f"{base}/fields", {"name": "Name", "field_type": "text"}, 201)
        self.kind = self.ok("POST", f"{base}/fields", {
            "name": "Kind", "field_type": "select", "options": [{"name": "A"}, {"name": "B"}],
        }, 201)
        self.number = self.ok("POST", f"{base}/fields", {"name": "No", "field_type": "id"}, 201)
        self.files = self.ok("POST", f"{base}/fields", {"name": "Files", "field_type": "attachment"}, 201)
        status, _, body = request(
            self.app, "POST", f"/api{base}/fields/{self.files['id']}/attachments",
            headers={**WRITE_HEADERS, "content-type": "application/octet-stream", "x-file-name": "note.txt"},
            body=b"original bytes",
        )
        self.assertEqual(status, 201, body)
        file_id = json.loads(body)["id"]
        option_a, option_b = (option["id"] for option in self.kind["options"])
        self.ok("POST", f"{base}/items", {"values": [
            {"field_id": self.name["id"], "value": 'Pipe | "quoted"\nline'},
            {"field_id": self.kind["id"], "value": option_b},
            {"field_id": self.files["id"], "value": [file_id]},
        ]}, 201)
        self.ok("POST", f"{base}/items", {"values": [{"field_id": self.kind["id"], "value": option_a}]}, 201)
        # A deleted option stays in the archive while a saved item refers to it.
        self.ok("DELETE", f"{base}/fields/{self.kind['id']}/options/{option_b}", status=204)

    def call(self, method: str, path: str, body: object = None, **headers: str) -> tuple[int, dict, bytes]:
        headers = {**WRITE_HEADERS, **headers}
        payload = None
        if body is not None:
            headers.setdefault("content-type", "application/json")
            payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        return request(self.app, method, "/api" + path, headers=headers, body=payload)

    def ok(self, method: str, path: str, body: object = None, status: int = 200, **headers: str) -> object:
        actual, _, content = self.call(method, path, body, **headers)
        self.assertEqual(actual, status, content)
        return json.loads(content) if content else None

    def export(self, body: object = None) -> tuple[dict, dict, bytes]:
        prepared = self.ok("POST", f"{self.base}/exports", body, 201)
        status, headers, content = self.call("GET", f"{self.base}/exports/{prepared['id']}/download")
        self.assertEqual(status, 200, content)
        return prepared, headers, content

    def stored(self, sql: str, *parameters: object) -> list[tuple]:
        with closing(connect(self.database)) as db:
            return db.execute(sql, parameters).fetchall()

    def test_archive_round_trip_publishes_an_identical_inventory_once(self) -> None:
        prepared = self.ok("POST", f"{self.base}/exports", status=201)
        self.assertEqual(prepared["filename"], "Lab_ gear_.zip")
        self.assertEqual(prepared["omitted_attachment_fields"], 0)
        download = f"{self.base}/exports/{prepared['id']}/download"
        self.assertEqual(self.call("HEAD", download)[0], 405)
        status, headers, archive = self.call("GET", download)
        self.assertEqual(status, 200)
        self.assertEqual({name: headers[name] for name in (
            "content-type", "content-length", "content-disposition", "cache-control", "x-content-type-options",
        )}, {
            "content-type": "application/zip", "content-length": str(len(archive)),
            "content-disposition": 'attachment; filename="Lab_ gear_.zip"', "cache-control": "no-store",
            "x-content-type-options": "nosniff",
        })
        self.assertEqual(self.ok("GET", download, status=404)["detail"]["code"], "inventory_export_not_found")
        with zipfile.ZipFile(io.BytesIO(archive)) as opened:
            manifest = json.loads(opened.read("inventory.json"))
            self.assertEqual(opened.read("attachments/a1"), b"original bytes")
            self.assertEqual(opened.getinfo("inventory.json").external_attr >> 16, 0o100600)
        kind = manifest["fields"][1]
        self.assertEqual(kind["options"], [
            {"key": "o1", "available": True, "name": "A"}, {"key": "o2", "available": False, "name": None},
        ])
        self.assertEqual([item["key"] for item in manifest["items"]], ["i1", "i2"])

        summary = self.ok("POST", "/inventory-imports", archive, 201, **{"content-type": "application/zip"})
        self.assertEqual({key: summary[key] for key in (
            "inventory", "field_count", "item_count", "attachment_count", "attachment_bytes", "status",
        )}, {
            "inventory": {"name": "Lab: gear?", "description": "Shared"}, "field_count": 4, "item_count": 2,
            "attachment_count": 1, "attachment_bytes": 14, "status": "ready",
        })
        confirm = f"/inventory-imports/{summary['id']}/confirm"
        created = self.ok("POST", confirm, {"name": "Copy"})
        self.assertEqual(self.ok("POST", confirm, {"name": "Copy"})["id"], created["id"])
        self.assertEqual(self.ok("POST", confirm, {"name": "Other"}, 409)["detail"]["code"], "inventory_import_conflict")
        receipt = self.ok("GET", f"/inventory-imports/{summary['id']}")
        self.assertEqual((receipt["status"], receipt["inventory_id"]), ("completed", created["id"]))
        self.assertEqual((created["name"], created["description"]), ("Copy", "Shared"))

        copied = self.export_manifest(created["id"])
        manifest["inventory"]["name"] = "Copy"
        self.assertEqual(copied, manifest)
        rows = self.ok("GET", f"/inventories/{created['id']}/items")
        self.assertEqual(len({row["created_at"] for row in rows}), 2)
        self.assertEqual(self.stored(
            "SELECT count(*) FROM inventory_field_options o JOIN inventory_fields f ON f.id = o.field_id "
            "WHERE f.inventory_id = ? AND o.deleted_at IS NOT NULL AND o.name = ''", created["id"],
        ), [(1,)])
        self.assertEqual(len(os.listdir(self.attachments)), 2)
        self.assertEqual(os.listdir(self.temp), [])

    def export_manifest(self, inventory_id: str) -> dict:
        prepared = self.ok("POST", f"/inventories/{inventory_id}/exports", status=201)
        _, _, content = self.call("GET", f"/inventories/{inventory_id}/exports/{prepared['id']}/download")
        with zipfile.ZipFile(io.BytesIO(content)) as opened:
            return json.loads(opened.read("inventory.json"))

    def test_table_exports_omit_attachments_and_escape_cells(self) -> None:
        prepared, headers, csv = self.export({"format": "csv"})
        self.assertEqual((prepared["filename"], prepared["omitted_attachment_fields"]), ("Lab_ gear_.csv", 1))
        self.assertEqual(headers["content-type"], "text/csv; charset=utf-8")
        self.assertEqual(csv.decode(), (
            '"Name","Kind","No"\r\n"","A","2"\r\n"Pipe | ""quoted""\nline","[unavailable]","1"\r\n'
        ))
        _, headers, markdown = self.export({"format": "markdown"})
        self.assertEqual(headers["content-type"], "text/markdown; charset=utf-8")
        self.assertEqual(markdown.decode(), (
            "| Name                     | Kind            | No  |\n"
            "| ------------------------ | --------------- | --- |\n"
            "|                          | A               | 2   |\n"
            '| Pipe \\| "quoted"<br>line | \\[unavailable\\] | 1   |\n'
        ))
        self.assertEqual(self.ok("POST", f"{self.base}/exports", {"format": "pdf"}, 422)["detail"][0]["type"],
                         "invalid_value")

    def test_invalid_archives_are_rejected_without_residue(self) -> None:
        manifest = self.export_manifest(self.inventory["id"])
        original = b"original bytes"
        valid = {"inventory.json": json.dumps(manifest).encode(), "attachments/a1": original}
        stored = bytearray(zip_bytes(valid, zipfile.ZIP_STORED))
        stored[stored.index(original)] ^= 1
        digest = dict(manifest, attachments=[dict(manifest["attachments"][0], sha256="0" * 64)])
        unreferenced = dict(manifest, attachments=[*manifest["attachments"], dict(manifest["attachments"][0], key="a2")])
        cases = {
            b"not a zip": "The ZIP archive is damaged or uses an unsupported layout or compression method.",
            zip_bytes({"other.json": b"{}"}): "The archive contains an unexpected or unsafe entry path.",
            zip_bytes({"attachments/../x": b""}): (
                "The ZIP archive is damaged or uses an unsupported layout or compression method."
            ),
            zip_bytes({"attachments/": b""}): (
                "The archive needs one inventory.json within the 64 MiB metadata processing bound."
            ),
            zip_bytes({"inventory.json": b"\xff"}): "inventory.json is not valid UTF-8 JSON.",
            zip_bytes({**valid, "attachments/a9": b""}): "The archive files do not match the inventory manifest.",
            bytes(stored): "An archive entry failed its size, CRC or SHA-256 verification.",
            zip_bytes({**valid, "inventory.json": json.dumps(digest).encode()}): (
                "An archive entry failed its size, CRC or SHA-256 verification."
            ),
            zip_bytes({**valid, "inventory.json": json.dumps(unreferenced).encode()}): (
                "The inventory manifest contains invalid fields, values or references."
            ),
        }
        for archive, message in cases.items():
            with self.subTest(message=message):
                detail = self.ok("POST", "/inventory-imports", archive, 422,
                                 **{"content-type": "application/octet-stream"})["detail"]
                self.assertEqual(detail, {"code": "invalid_inventory_archive", "message": message})
        future = zip_bytes({"inventory.json": json.dumps(dict(manifest, version=2)).encode()})
        self.assertEqual(self.ok("POST", "/inventory-imports", future, 422, **{"content-type": "application/zip"})
                         ["detail"]["code"], "unsupported_inventory_archive_version")
        self.assertEqual(self.ok("POST", "/inventory-imports", b"x", 415, **{"content-type": "text/plain"}), {
            "detail": "An application/zip or application/octet-stream archive body is required.",
        })
        self.assertEqual(os.listdir(self.temp), [])

    def test_failed_confirmation_keeps_the_preview_and_no_copied_originals(self) -> None:
        _, _, archive = self.export()
        summary = self.ok("POST", "/inventory-imports", archive, 201, **{"content-type": "application/zip"})
        confirm = f"/inventory-imports/{summary['id']}/confirm"
        before = sorted(os.listdir(self.attachments))
        self.assertEqual(self.ok("POST", confirm, {"group_id": "missing"}, 404)["detail"]["code"],
                         "inventory_group_not_found")
        self.assertEqual(sorted(os.listdir(self.attachments)), before)
        self.assertEqual(self.ok("GET", f"/inventory-imports/{summary['id']}")["status"], "ready")
        self.assertEqual(self.ok("POST", confirm, {"name": None}, 422)["detail"][0]["loc"], ["body", "name"])
        self.ok("DELETE", f"/inventory-imports/{summary['id']}", status=204)
        self.assertEqual(self.ok("POST", confirm, {}, 404)["detail"]["code"], "inventory_import_not_found")
        self.assertEqual(os.listdir(self.temp), [])

    def test_export_detects_concurrent_changes(self) -> None:
        write = export_module.write_archive

        def change_meanwhile(*arguments: object) -> None:
            write(*arguments)
            self.ok("PATCH", self.base, {"name": "Renamed"})

        with mock.patch.object(export_module, "write_archive", change_meanwhile):
            self.assertEqual(self.ok("POST", f"{self.base}/exports", status=409)["detail"]["code"],
                             "inventory_export_conflict")
        self.assertEqual(os.listdir(self.temp), [])

    def test_cleanup_expires_prepared_files_and_stale_workspaces(self) -> None:
        store = SqliteStore(self.database)
        originals = ManagedOriginals(self.attachments, store)
        exports, imports = Exports(store, originals, self.temp), Imports(store, originals, self.temp)
        prepared = exports.prepare(self.inventory["id"])
        _, _, archive = self.export()

        async def chunks():
            yield archive

        summary = asyncio.run(imports.prepare(chunks()))
        stale, fresh, foreign = self.temp / "import-abc123", self.temp / "export-def456", self.temp / "export-x"
        for directory in (stale, fresh, foreign):
            directory.mkdir()
        old = time.time() - STALE_WORKSPACE - 1
        os.utime(stale, (old, old))
        os.utime(foreign, (old, old))
        later = time.time() + max(EXPORT_LIFETIME, IMPORT_LIFETIME)
        exports.cleanup(later)
        imports.cleanup(later)
        with self.assertRaises(Exception) as missing_export:
            exports.take(self.inventory["id"], prepared["id"])
        self.assertEqual(missing_export.exception.code, "inventory_export_not_found")
        with self.assertRaises(Exception) as missing_import:
            imports.read(summary["id"])
        self.assertEqual(missing_import.exception.code, "inventory_import_not_found")
        self.assertEqual(sorted(os.listdir(self.temp)), ["export-def456", "export-x"])


if __name__ == "__main__":
    unittest.main()
