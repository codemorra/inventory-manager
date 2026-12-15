"""Check the Express-compatible HTTP conventions and the SQLite transaction seam."""

import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from asgi import MIGRATIONS, WRITE_HEADERS, local_app, request
from inventory_domain.errors import DomainError
from inventory_domain.items import parse_batch, save_table
from inventory_local.database import connect
from inventory_local.restores import restore_fresh
from inventory_local.sqlite import SqliteStore
from test_startup import FIXTURE


JSON_WRITE = {**WRITE_HEADERS, "content-type": "application/json"}


class ContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        restore_fresh(FIXTURE.parent / "backup.zip", self.root / "data", MIGRATIONS)
        self.app = local_app(self.root)
        status, _, body = request(self.app, "GET", "/api/inventories")
        self.assertEqual(status, 200)
        self.inventory = json.loads(body)[0]
        self.items_path = f"/api/inventories/{self.inventory['id']}/items"

    def patch(self, body: bytes, headers: dict[str, str] = JSON_WRITE) -> tuple[int, object]:
        status, response_headers, content = request(self.app, "PATCH", self.items_path, headers=headers, body=body)
        self.assertEqual(response_headers["content-type"], "application/json; charset=utf-8")
        return status, json.loads(content)

    def test_routing_failures_use_the_generic_not_found(self) -> None:
        for method, path in (("GET", "/api/unknown"), ("DELETE", "/api/inventories"), ("PUT", self.items_path)):
            with self.subTest(method=method, path=path):
                status, _, body = request(self.app, method, path, headers=WRITE_HEADERS)
                self.assertEqual((status, json.loads(body)), (404, {"detail": "Not Found"}))
        status, _, body = request(self.app, "GET", "/api/inventories/unknown")
        self.assertEqual(json.loads(body), {"detail": {"code": "inventory_not_found", "message": "Inventory not found."}})
        self.assertEqual(status, 404)
        self.assertEqual(request(self.app, "GET", "/api/inventories/")[0], 200)
        self.assertEqual(request(self.app, "HEAD", self.items_path)[0], 200)

    def test_bodies_follow_express_json(self) -> None:
        invalid = [{"type": "json_invalid", "loc": ["body"], "msg": "Invalid JSON."}]
        for body in (b"{", b'"text"', b"  ", b"NaN", b"[Infinity]"):
            with self.subTest(body=body):
                self.assertEqual(self.patch(body), (422, {"detail": invalid}))
        self.assertEqual(self.patch(b" " * (1024 * 1024 + 1)), (413, {"detail": "Request body too large."}))
        status, detail = self.patch(b"")
        self.assertEqual((status, detail["detail"][0]["loc"]), (422, ["body", "expected_configuration_revision"]))
        status, detail = self.patch(b"{}", {**WRITE_HEADERS, "content-type": "text/plain"})
        self.assertEqual((status, detail["detail"][0]["loc"]), (422, ["body"]))

    def test_numbers_are_stored_like_javascript_and_failures_roll_back(self) -> None:
        with closing(connect(self.root / "data" / "inventory.db")) as db:
            fields = dict(db.execute("SELECT name, id FROM inventory_fields WHERE deleted_at IS NULL"))
        rows = json.loads(request(self.app, "GET", self.items_path)[2])
        revision = float(self.inventory["configuration_revision"])
        status, saved = self.patch(
            f'{{"expected_configuration_revision": {revision}, "items": [], '
            f'"new_items": [{{"values": [{{"field_id": "{fields["Count"]}", "value": 2.0}}]}}]}}'.encode()
        )
        self.assertEqual(status, 200)
        self.assertEqual(saved[0]["values"][0]["value"], 2)
        with closing(connect(self.root / "data" / "inventory.db")) as db:
            self.assertEqual(
                db.execute("SELECT value FROM inventory_item_values WHERE field_id = ?", (fields["Count"],))
                .fetchall()[-1],
                ("2",),
            )

        before = (self.root / "data" / "inventory.db").read_bytes()
        store = SqliteStore(self.root / "data" / "inventory.db")
        batch = parse_batch({
            "expected_configuration_revision": self.inventory["configuration_revision"],
            "items": [{
                "item_id": rows[0]["id"], "expected_revision": rows[0]["revision"],
                "values": [{"field_id": fields["Label"], "value": "Changed"}],
            }],
            "new_items": [{"values": [{"field_id": fields["Label"], "value": False}]}],
        })
        with self.assertRaises(DomainError) as failed, store.transaction(write=True) as tx:
            save_table(tx, self.inventory["id"], batch)
        self.assertEqual(failed.exception.code, "invalid_inventory_item_value")
        self.assertEqual((self.root / "data" / "inventory.db").read_bytes(), before)
