"""Exercise group, inventory, field and option writes on a real SQLite database."""

import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from asgi import WRITE_HEADERS, local_app, request
from inventory_domain.fields import create_field, parse_field_create
from inventory_local.database import connect
from inventory_local.sqlite import SqliteStore


class ConfigurationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.app = local_app(self.root)
        self.database = self.root / "data" / "inventory.db"

    def call(self, method: str, path: str, body: object = None) -> tuple[int, object]:
        headers = dict(WRITE_HEADERS)
        payload = None
        if body is not None:
            headers["content-type"] = "application/json"
            payload = json.dumps(body).encode()
        status, _, content = request(self.app, method, "/api" + path, headers=headers, body=payload)
        return status, json.loads(content) if content else None

    def ok(self, method: str, path: str, body: object = None, status: int = 200) -> dict:
        actual, result = self.call(method, path, body)
        self.assertEqual(actual, status, result)
        return result

    def code(self, method: str, path: str, body: object = None) -> tuple[int, str]:
        status, result = self.call(method, path, body)
        return status, result["detail"]["code"]

    def test_group_deletion_keeps_inventories_and_changes_their_configuration(self) -> None:
        group = self.ok("POST", "/inventory-groups", {"name": "  Tools "}, 201)
        self.assertEqual(group["name"], "Tools")
        inventory = self.ok("POST", "/inventories", {"name": "Shelf", "group_id": group["id"]}, 201)
        self.assertEqual((inventory["description"], inventory["configuration_revision"]), (None, 1))
        renamed = self.ok("PATCH", f"/inventory-groups/{group['id']}", {"name": "Hardware"})
        self.assertEqual(renamed["name"], "Hardware")
        self.assertEqual(self.ok("PATCH", f"/inventory-groups/{group['id']}", {"name": "Hardware"}), renamed)
        self.ok("DELETE", f"/inventory-groups/{group['id']}", status=204)
        self.assertEqual(self.ok("GET", "/inventory-groups"), [])
        current = self.ok("GET", f"/inventories/{inventory['id']}")
        self.assertEqual((current["group_id"], current["configuration_revision"]), (None, 2))
        self.assertEqual(self.code("DELETE", f"/inventory-groups/{group['id']}"), (404, "inventory_group_not_found"))

    def test_inventory_updates_validate_groups_and_advance_the_revision_once(self) -> None:
        self.assertEqual(
            self.code("POST", "/inventories", {"name": "Shelf", "group_id": "missing"}),
            (404, "inventory_group_not_found"),
        )
        self.assertEqual(self.ok("GET", "/inventories"), [])
        inventory = self.ok("POST", "/inventories", {"name": "Shelf"}, 201)
        path = f"/inventories/{inventory['id']}"
        self.assertEqual(self.ok("PATCH", path, {"name": None, "description": None}), inventory)
        changed = self.ok("PATCH", path, {"name": "Cabinet", "description": "Back room"})
        self.assertEqual((changed["name"], changed["configuration_revision"]), ("Cabinet", 2))
        status, issues = self.call("PATCH", path, {"name": 5, "group_id": ""})
        self.assertEqual(status, 422)
        self.assertEqual([issue["loc"] for issue in issues["detail"]], [["body", "name"], ["body", "group_id"]])

    def test_fields_and_options_append_after_the_largest_active_position(self) -> None:
        inventory = self.ok("POST", "/inventories", {"name": "Shelf"}, 201)
        fields = f"/inventories/{inventory['id']}/fields"
        text = self.ok("POST", fields, {"name": "Label"}, 201)
        self.assertEqual((text["field_type"], text["max_length"], text["position"]), ("text", 255, 0))
        self.ok("PATCH", f"{fields}/{text['id']}", {"position": 5})
        choice = self.ok(
            "POST", fields, {"name": "State", "field_type": "select", "options": [{"name": "New"}, {"name": "Used"}]}, 201
        )
        self.assertEqual(choice["position"], 6)
        self.assertEqual([option["position"] for option in choice["options"]], [0, 1])
        options = f"{fields}/{choice['id']}/options"
        added = self.ok("POST", options, {"name": "Broken"}, 201)
        self.assertEqual(added["position"], 2)
        self.assertEqual(self.ok("PATCH", f"{options}/{added['id']}", {"name": "Defect"})["name"], "Defect")
        self.assertEqual([option["name"] for option in self.ok("GET", options)], ["New", "Used", "Defect"])
        self.assertEqual(self.code("POST", f"{fields}/{text['id']}/options", {"name": "X"}), (422, "inventory_field_options_not_supported"))
        self.assertEqual(self.code("PATCH", f"{options}/missing", {"name": "X"}), (404, "inventory_field_option_not_found"))
        self.assertEqual(
            self.code("PATCH", f"{fields}/{text['id']}", {"reuse_deleted_ids": True}),
            (422, "invalid_inventory_field_configuration"),
        )
        # Two field and one option creations, one move and one rename changed the configuration.
        self.assertEqual(self.ok("GET", f"/inventories/{inventory['id']}")["configuration_revision"], 8)

    def test_field_rules_report_zod_issues(self) -> None:
        inventory = self.ok("POST", "/inventories", {"name": "Shelf"}, 201)
        fields = f"/inventories/{inventory['id']}/fields"
        status, result = self.call(
            "POST", fields, {"name": "a", "field_type": "select", "options": [{"name": "x"}, {"name": "X"}]}
        )
        self.assertEqual(
            (status, result["detail"]),
            (422, [{"type": "value_error", "loc": ["body"], "msg": "Field options must have unique names."}]),
        )
        status, result = self.call("POST", fields, {"name": "a", "options": [{"name": ""}, 5]})
        self.assertEqual([issue["loc"] for issue in result["detail"]], [["body", "options", 0, "name"], ["body", "options", 1]])

    def test_id_fields_number_existing_rows_and_failed_creations_roll_back(self) -> None:
        inventory = self.ok("POST", "/inventories", {"name": "Shelf"}, 201)
        items = f"/inventories/{inventory['id']}/items"
        first = self.ok("POST", items, {}, 201)
        second = self.ok("POST", items, {}, 201)
        number = self.ok("POST", f"/inventories/{inventory['id']}/fields", {"name": "No.", "field_type": "id"}, 201)
        rows = {row["id"]: row for row in self.ok("GET", items)}
        # Rows are numbered by creation time, then ID, and their open snapshots become stale.
        created = sorted((first, second), key=lambda row: (row["created_at"], row["id"]))
        self.assertEqual(
            [(rows[row["id"]]["values"][0]["value"], rows[row["id"]]["revision"]) for row in created],
            [(1, 2), (2, 2)],
        )
        third = self.ok("POST", items, {}, 201)
        self.assertEqual(third["values"], [{**third["values"][0], "field_id": number["id"], "value": 3}])

        store = SqliteStore(self.database)
        data = parse_field_create({"name": "State", "field_type": "select", "options": [{"name": "A"}]})
        with self.assertRaises(RuntimeError), store.transaction(write=True) as tx:
            def fail(option: object) -> None:
                raise RuntimeError("Option storage failed.")

            tx.options.create = fail
            create_field(tx, inventory["id"], data)
        with closing(connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM inventory_fields").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT configuration_revision FROM inventories").fetchone(), (2,))
