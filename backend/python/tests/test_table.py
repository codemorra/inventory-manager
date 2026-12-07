"""Exercise atomic table saves and automatic IDs on a real SQLite database."""

import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from asgi import WRITE_HEADERS, local_app, request
from inventory_domain.errors import DomainError, InputError
from inventory_domain.items import parse_batch, save_table
from inventory_domain.json_values import MAX_SAFE_INTEGER
from inventory_local.database import connect
from inventory_local.sqlite import SqliteStore

TABLES = ("inventories", "inventory_fields", "inventory_items", "inventory_item_values")


class TableSaveTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.app = local_app(self.root)
        self.database = self.root / "data" / "inventory.db"
        self.inventory = self.ok("POST", "/inventories", {"name": "Shelf"}, 201)
        self.items = f"/inventories/{self.inventory['id']}/items"
        self.fields = f"/inventories/{self.inventory['id']}/fields"
        self.name = self.ok("POST", self.fields, {"name": "Name"}, 201)
        self.number = self.ok("POST", self.fields, {"name": "No.", "field_type": "id"}, 201)
        self.rows = [self.ok("POST", self.items, {}, 201) for _ in range(2)]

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

    def revision(self) -> int:
        return self.ok("GET", f"/inventories/{self.inventory['id']}/configuration")["inventory"]["configuration_revision"]

    def snapshot(self) -> list[list[tuple]]:
        with closing(connect(self.database)) as db:
            return [db.execute(f"SELECT * FROM {table} ORDER BY id").fetchall() for table in TABLES]

    def numbers(self) -> list[int]:
        return sorted(value["value"] for row in self.ok("GET", self.items) for value in row["values"]
                      if value["field_id"] == self.number["id"])

    def test_inconsistent_drafts_report_the_schema_messages(self) -> None:
        row = self.rows[0]
        status, result = self.call("PATCH", self.items, {
            "expected_configuration_revision": self.revision(),
            "items": [{"item_id": row["id"], "expected_revision": 1, "values": []}] * 2,
            "new_items": [{"values": []}],
            "order": [{"item_id": row["id"], "expected_revision": 1}] * 2 + [{"new_item_index": 3}],
        })
        self.assertEqual(status, 422)
        self.assertEqual([(issue["loc"], issue["msg"]) for issue in result["detail"]], [
            (["body", "order"], "Row order must contain unique item IDs."),
            (["body", "order"], "Include every new row exactly once using its new_items index."),
            (["body", "items", 1, "item_id"], "An item can only be replaced once per save."),
        ])
        with self.assertRaises(InputError) as raised:
            parse_batch({"expected_configuration_revision": 1, "items": []})
        self.assertEqual([issue.msg for issue in raised.exception.issues],
                         ["Provide changed items, new rows, or a complete row order."])

    def test_an_invalid_order_rolls_back_values_numbers_revisions_and_new_rows(self) -> None:
        before = self.snapshot()
        first, second = self.rows
        status, result = self.call("PATCH", self.items, {
            "expected_configuration_revision": self.revision(),
            "items": [{"item_id": first["id"], "expected_revision": 1,
                       "values": [{"field_id": self.name["id"], "value": "Changed"}]}],
            "new_items": [{"values": []}],
            # The second row is listed with a stale revision.
            "order": [{"new_item_index": 0}, {"item_id": second["id"], "expected_revision": 9},
                      {"item_id": first["id"], "expected_revision": 1}],
        })
        self.assertEqual((status, result["detail"]["code"]), (409, "inventory_item_conflict"))
        self.assertEqual(self.snapshot(), before)

        saved = self.ok("PATCH", self.items, {
            "expected_configuration_revision": self.revision(), "items": [], "new_items": [{"values": []}],
            "order": [{"item_id": second["id"], "expected_revision": 1}, {"new_item_index": 0},
                      {"item_id": first["id"], "expected_revision": 1}],
        })
        self.assertEqual([row["revision"] for row in saved], [2, 2, 1])
        self.assertEqual([row["id"] for row in self.ok("GET", self.items)], [second["id"], saved[2]["id"], first["id"]])
        self.assertEqual(self.numbers(), [1, 2, 3])

    def test_deleted_numbers_are_reused_only_when_enabled_and_exhaustion_consumes_nothing(self) -> None:
        self.ok("POST", self.items, {}, 201)
        # Row deletion arrives with K3c; tombstone the first row directly until then.
        with closing(connect(self.database)) as db, db:
            db.execute("UPDATE inventory_items SET deleted_at = 'x' WHERE id = ?", (self.rows[0]["id"],))
            db.execute("DELETE FROM inventory_item_values WHERE item_id = ?", (self.rows[0]["id"],))
        self.assertEqual(self.numbers(), [2, 3])
        self.ok("POST", self.items, {}, 201)
        self.assertEqual(self.numbers(), [2, 3, 4])
        self.ok("PATCH", f"{self.fields}/{self.number['id']}", {"reuse_deleted_ids": True})
        self.ok("POST", self.items, {}, 201)
        self.assertEqual(self.numbers(), [1, 2, 3, 4])

        self.ok("PATCH", f"{self.fields}/{self.number['id']}", {"reuse_deleted_ids": False})
        with closing(connect(self.database)) as db, db:
            db.execute("UPDATE inventory_fields SET last_assigned_id = ? WHERE id = ?",
                       (MAX_SAFE_INTEGER, self.number["id"]))
        before = self.snapshot()
        status, result = self.call("POST", self.items, {})
        self.assertEqual((status, result["detail"]["code"]), (422, "automatic_id_exhausted"))
        self.assertEqual(self.snapshot(), before)

    def test_concurrent_saves_of_one_row_revision_admit_only_the_first(self) -> None:
        stores = SqliteStore(self.database), SqliteStore(self.database)
        drafts = [parse_batch({
            "expected_configuration_revision": self.revision(),
            "items": [{"item_id": self.rows[0]["id"], "expected_revision": 1,
                       "values": [{"field_id": self.name["id"], "value": name}]}],
        }) for name in ("First", "Second")]
        failures: list[BaseException] = []

        def second() -> None:
            try:
                with stores[1].transaction(write=True) as tx:
                    save_table(tx, self.inventory["id"], drafts[1])
            except BaseException as error:
                failures.append(error)

        with stores[0].transaction(write=True) as tx:
            save_table(tx, self.inventory["id"], drafts[0])
            thread = Thread(target=second)
            thread.start()
            thread.join(0.2)
            self.assertTrue(thread.is_alive())
        thread.join()
        self.assertIsInstance(failures[0], DomainError)
        self.assertEqual((failures[0].code, failures[0].item_id), ("inventory_item_conflict", self.rows[0]["id"]))
        row = self.ok("GET", f"{self.items}/{self.rows[0]['id']}")
        self.assertEqual((row["revision"], [value["value"] for value in row["values"]
                                            if value["field_id"] == self.name["id"]]), (2, ["First"]))
