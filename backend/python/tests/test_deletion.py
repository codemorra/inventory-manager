"""Exercise deletions, their cascades and file claims against the stored state."""

import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from asgi import WRITE_HEADERS, local_app, request
from inventory_local.database import connect


class DeletionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.app = local_app(self.root)
        self.database = self.root / "data" / "inventory.db"
        group = self.ok("POST", "/inventory-groups", {"name": "Tools"}, 201)
        self.inventory = self.ok("POST", "/inventories", {"name": "Shelf", "group_id": group["id"]}, 201)
        self.base = f"/inventories/{self.inventory['id']}"
        self.items = f"{self.base}/items"
        self.name = self.ok("POST", f"{self.base}/fields", {"name": "Name"}, 201)
        self.state = self.ok("POST", f"{self.base}/fields", {
            "name": "State", "field_type": "select", "options": [{"name": "New"}, {"name": "Used"}],
        }, 201)
        self.files = self.ok("POST", f"{self.base}/fields", {"name": "Files", "field_type": "attachment"}, 201)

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

    def upload(self, name: str = "a.txt") -> dict:
        headers = {**WRITE_HEADERS, "content-type": "application/octet-stream", "x-file-name": name}
        status, _, content = request(
            self.app, "POST", f"/api{self.base}/fields/{self.files['id']}/attachments", headers=headers, body=b"x"
        )
        self.assertEqual(status, 201, content)
        return json.loads(content)

    def rows(self, sql: str, *parameters: object) -> list[tuple]:
        with closing(connect(self.database)) as db:
            return db.execute(sql, parameters).fetchall()

    def row(self, values: list[tuple[dict, object]]) -> dict:
        return self.ok("POST", self.items, {
            "values": [{"field_id": field["id"], "value": value} for field, value in values],
        }, 201)

    def revision(self) -> int:
        return self.ok("GET", f"{self.base}/configuration")["inventory"]["configuration_revision"]

    def test_field_deletion_clears_its_cells_options_and_files_and_invalidates_affected_rows(self) -> None:
        option = self.state["options"][0]["id"]
        staged, claimed = self.upload(), self.upload()
        affected = self.row([(self.state, option), (self.files, [claimed["id"]])])
        untouched = self.row([(self.name, "Keep")])
        before = self.revision()

        self.ok("DELETE", f"{self.base}/fields/{self.state['id']}", None, 204)
        # The schema triggers count each deleted option and the field itself.
        self.assertEqual(self.revision(), before + 3)
        self.assertEqual(self.rows(
            "SELECT name, deleted_at IS NOT NULL FROM inventory_field_options WHERE field_id = ?", self.state["id"]
        ), [("", 1), ("", 1)])
        self.assertEqual(self.ok("GET", f"{self.items}/{affected['id']}")["revision"], 2)
        self.assertEqual(self.ok("GET", f"{self.items}/{untouched['id']}")["revision"], 1)

        self.ok("DELETE", f"{self.base}/fields/{self.files['id']}", None, 204)
        self.assertEqual(set(self.rows(
            "SELECT id, filename, byte_size, sha256, deleted_at IS NOT NULL, storage_purged FROM inventory_attachments"
        )), {(staged["id"], "", 0, None, 1, 1), (claimed["id"], "", 0, None, 1, 1)})
        # The cleanup scheduled after the committed deletion removed both originals.
        self.assertEqual(list((self.root / "data" / "attachments").iterdir()), [])
        item = self.ok("GET", f"{self.items}/{affected['id']}")
        self.assertEqual((item["revision"], item["values"], "attachments" in item), (3, [], False))
        self.assertEqual(self.rows(
            "SELECT COUNT(*) FROM inventory_item_values WHERE field_id IN (?, ?) AND (deleted_at IS NULL OR value IS NOT NULL)",
            self.state["id"], self.files["id"],
        ), [(0,)])
        self.assertEqual(self.call("DELETE", f"{self.base}/fields/{self.state['id']}")[1]["detail"]["code"],
                         "inventory_field_not_found")

    def test_option_deletion_keeps_cells_that_selected_it(self) -> None:
        option = self.state["options"][0]["id"]
        item = self.row([(self.state, option)])
        options = f"{self.base}/fields/{self.state['id']}/options"
        self.ok("DELETE", f"{options}/{option}", None, 204)
        self.assertEqual([entry["name"] for entry in self.ok("GET", options)], ["Used"])
        self.assertEqual(self.ok("GET", f"{self.items}/{item['id']}"), item)
        self.assertEqual(self.call("DELETE", f"{options}/{option}")[1]["detail"]["code"],
                         "inventory_field_option_not_found")
        self.assertEqual(self.call("DELETE", f"{self.base}/fields/{self.name['id']}/options/x")[1]["detail"]["code"],
                         "inventory_field_options_not_supported")

    def test_row_deletion_requires_the_current_revision_and_clears_cells_and_files(self) -> None:
        file = self.upload()
        item = self.row([(self.name, "Gone"), (self.files, [file["id"]])])
        path = f"{self.items}/{item['id']}"
        status, result = self.call("DELETE", path)
        self.assertEqual((status, result["detail"][0]["msg"]), (422, "Invalid input: expected object, received undefined"))
        status, result = self.call("DELETE", path, {"expected_revision": 2})
        self.assertEqual((status, result["detail"]["message"]),
                         (409, "The inventory item has changed. Reload it before deleting."))
        self.assertEqual(self.ok("GET", path), item)

        self.ok("DELETE", path, {"expected_revision": 1}, 204)
        self.assertEqual(self.rows("SELECT revision, deleted_at IS NOT NULL FROM inventory_items"), [(2, 1)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM inventory_item_values WHERE deleted_at IS NULL"), [(0,)])
        self.assertEqual(self.rows("SELECT filename, deleted_at IS NOT NULL FROM inventory_attachments"), [("", 1)])
        self.assertEqual(self.call("DELETE", path, {"expected_revision": 2})[1]["detail"]["code"],
                         "inventory_item_not_found")

    def test_inventory_deletion_includes_content_below_previously_deleted_parents(self) -> None:
        file = self.upload()
        kept = self.row([(self.name, "A"), (self.files, [file["id"]])])
        gone = self.row([(self.name, "B")])
        self.ok("DELETE", f"{self.items}/{gone['id']}", {"expected_revision": 1}, 204)
        self.ok("PUT", f"{self.base}/view-preferences", {"expected_revision": 0, "preferences": {
            "version": 1, "sort": None, "hiddenFieldIds": [], "wrapText": True, "attachmentPreviews": False,
            "columnWidths": {},
        }})
        # Simulate content left active below a deleted field and a deleted row by older versions.
        with closing(connect(self.database)) as db, db:
            db.execute("UPDATE inventory_fields SET deleted_at = 'x' WHERE id = ?", (self.state["id"],))
            db.execute("UPDATE inventory_item_values SET deleted_at = NULL, value = '\"B\"' WHERE item_id = ?",
                       (gone["id"],))

        self.ok("DELETE", self.base, None, 204)
        self.assertEqual(self.call("GET", self.base)[0], 404)
        self.assertEqual(self.rows("SELECT name, description, group_id, deleted_at IS NOT NULL FROM inventories"),
                         [("", None, None, 1)])
        self.assertEqual(len(self.ok("GET", "/inventory-groups")), 1)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM inventory_views"), [(0,)])
        self.assertEqual(self.rows("SELECT name FROM inventory_fields WHERE id != ?", self.state["id"]), [("",), ("",)])
        self.assertEqual(self.rows(
            "SELECT COUNT(*) FROM inventory_field_options WHERE deleted_at IS NULL OR name != ''"
        ), [(0,)])
        self.assertEqual(self.rows(
            "SELECT COUNT(*) FROM inventory_item_values WHERE deleted_at IS NULL OR value IS NOT NULL"
        ), [(0,)])
        # Active rows advance once on deletion; the earlier deleted row keeps its revision.
        self.assertEqual(sorted(self.rows("SELECT id, revision FROM inventory_items")),
                         sorted([(kept["id"], 2), (gone["id"], 2)]))
        self.assertEqual(self.rows("SELECT filename, deleted_at IS NOT NULL FROM inventory_attachments"), [("", 1)])
        self.assertEqual(self.call("DELETE", self.base)[1]["detail"]["code"], "inventory_not_found")

    def test_file_claims_touch_new_files_and_roll_back_with_an_invalid_last_reference(self) -> None:
        first, second = self.upload("a.txt"), self.upload("b.txt")
        with closing(connect(self.database)) as db, db:
            db.execute("UPDATE inventory_attachments SET updated_at = '2000-01-01T00:00:00.000Z'")
        item = self.row([(self.files, [first["id"]])])
        self.assertEqual(item["attachments"][0]["updated_at"], item["values"][0]["created_at"])
        other = self.row([])
        before = self.rows("SELECT * FROM inventory_attachments ORDER BY id")
        status, result = self.call("PATCH", f"{self.items}/{other['id']}", {
            "expected_revision": 1, "values": [{"field_id": self.files["id"], "value": [second["id"], first["id"]]}],
        })
        self.assertEqual((status, result["detail"]["message"]),
                         (422, "Attachment is unavailable or does not belong to this cell."))
        self.assertEqual(self.rows("SELECT * FROM inventory_attachments ORDER BY id"), before)
        self.assertEqual(self.ok("GET", f"{self.items}/{other['id']}")["revision"], 1)

    def test_editor_deletions_cascade_and_roll_back_with_the_draft(self) -> None:
        option = self.state["options"][1]["id"]
        item = self.row([(self.name, "A"), (self.state, option)])
        draft = {"expected_revision": self.revision(), "fields": [{"action": "delete", "field_id": self.name["id"]}],
                 "options": [{"action": "delete", "field_id": self.state["id"], "option_id": option}]}
        failed = {**draft, "fields": [*draft["fields"], {"action": "update", "field_id": "missing", "data": {}}]}
        self.assertEqual(self.call("PATCH", f"{self.base}/configuration", failed)[0], 404)
        self.assertEqual(self.ok("GET", f"{self.items}/{item['id']}"), item)

        saved = self.ok("PATCH", f"{self.base}/configuration", draft)
        self.assertEqual([(field["name"], [entry["name"] for entry in field["options"]]) for field in saved["fields"]],
                         [("State", ["New"]), ("Files", [])])
        row = self.ok("GET", f"{self.items}/{item['id']}")
        self.assertEqual((row["revision"], [value["value"] for value in row["values"]]), (2, [option]))
