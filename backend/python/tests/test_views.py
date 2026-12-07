"""Exercise saved table views on a real SQLite database."""

import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from asgi import WRITE_HEADERS, local_app, request
from inventory_domain.json_values import MAX_SAFE_INTEGER
from inventory_local.database import connect

DEFAULTS = {
    "version": 1, "sort": None, "hiddenFieldIds": [], "wrapText": True, "attachmentPreviews": False,
    "columnWidths": {},
}


class ViewRoutesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.app = local_app(self.root)
        inventory = self.call("POST", "/inventories", {"name": "Shelf"})[1]
        self.path = f"/inventories/{inventory['id']}/view-preferences"
        fields = f"/inventories/{inventory['id']}/fields"
        self.name = self.call("POST", fields, {"name": "Name"})[1]
        self.size = self.call("POST", fields, {"name": "Size", "field_type": "number"})[1]
        self.fields = fields

    def call(self, method: str, path: str, body: object = None) -> tuple[int, dict, dict[str, str]]:
        headers = dict(WRITE_HEADERS)
        payload = None
        if body is not None:
            headers["content-type"] = "application/json"
            payload = json.dumps(body).encode()
        status, response_headers, content = request(self.app, method, "/api" + path, headers=headers, body=payload)
        return status, json.loads(content) if content else None, response_headers

    def put(self, revision: int, **preferences: object) -> tuple[int, dict]:
        status, body, _ = self.call("PUT", self.path, {
            "expected_revision": revision, "preferences": {**DEFAULTS, **preferences},
        })
        return status, body

    def test_views_start_at_revision_zero_and_are_normalized_on_every_read(self) -> None:
        status, view, headers = self.call("GET", self.path)
        self.assertEqual((status, headers.get("cache-control")), (200, "no-store"))
        self.assertEqual(view["revision"], 0)
        self.assertEqual(self.call("GET", "/inventory-view-preferences")[1], [])

        status, saved = self.put(
            0, sort={"fieldId": self.size["id"], "direction": "descending"},
            hiddenFieldIds=[self.name["id"], "missing", self.name["id"]],
            columnWidths={self.size["id"]: 48, "missing": 100},
        )
        self.assertEqual((status, saved["revision"]), (200, 1))
        self.assertEqual(saved["preferences"], {
            "version": 1, "sort": {"fieldId": self.size["id"], "direction": "descending"},
            "hiddenFieldIds": [self.name["id"]], "wrapText": True, "attachmentPreviews": False,
            "columnWidths": {self.size["id"]: 48},
        })
        # Hiding the last visible field keeps the first column; a hidden sort field drops the sort.
        self.call("PATCH", f"{self.fields}/{self.size['id']}", {"is_sortable": False})
        listed = self.call("GET", "/inventory-view-preferences")[1]
        self.assertEqual(listed[0]["preferences"]["sort"], None)
        self.assertEqual(self.put(1, hiddenFieldIds=[self.name["id"], self.size["id"]])[1]["preferences"]
                         ["hiddenFieldIds"], [self.size["id"]])

    def test_stale_exhausted_and_invalid_writes_leave_the_view_unchanged(self) -> None:
        self.put(0, wrapText=False)
        status, conflict, headers = self.call("PUT", self.path, {"expected_revision": 0, "preferences": DEFAULTS})
        self.assertEqual((status, conflict["detail"]["code"], headers.get("cache-control")),
                         (409, "inventory_view_conflict", "no-store"))
        status, invalid = self.put(1, version=2, columnWidths={self.name["id"]: 47.5}, extra=True)
        self.assertEqual(status, 422)
        self.assertEqual([(issue["loc"], issue["msg"]) for issue in invalid["detail"]], [
            (["body", "preferences", "version"], "Invalid input: expected 1"),
            (["body", "preferences", "columnWidths", self.name["id"]], "Invalid input: expected int, received number"),
            (["body", "preferences"], 'Unrecognized key: "extra"'),
        ])
        status, missing, headers = self.call("GET", "/inventories/missing/view-preferences")
        self.assertEqual((status, headers.get("cache-control")), (404, "no-store"))
        self.assertEqual(self.call("GET", self.path)[1]["preferences"]["wrapText"], False)
        with closing(connect(self.root / "data" / "inventory.db")) as db, db:
            db.execute("UPDATE inventory_views SET revision = ?", (MAX_SAFE_INTEGER,))
        self.assertEqual(self.put(MAX_SAFE_INTEGER)[0], 409)
