"""Exercise configuration drafts and templates on a real SQLite database."""

import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from asgi import WRITE_HEADERS, local_app, request
from inventory_domain.editor import parse_draft, save_draft
from inventory_domain.errors import DomainError
from inventory_local.database import connect
from inventory_local.sqlite import SqliteStore


class EditorAndTemplateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.app = local_app(self.root)
        self.database = self.root / "data" / "inventory.db"
        self.inventory = self.ok("POST", "/inventories", {"name": "Shelf"}, 201)
        self.configuration = f"/inventories/{self.inventory['id']}/configuration"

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

    def snapshot(self) -> dict:
        return self.ok("GET", self.configuration)

    def test_concurrent_saves_of_one_revision_admit_only_the_first(self) -> None:
        stores = SqliteStore(self.database), SqliteStore(self.database)
        drafts = [parse_draft({"expected_revision": 1, "inventory": {"name": name}}) for name in ("First", "Second")]
        failures: list[BaseException] = []

        def second() -> None:
            try:
                with stores[1].transaction(write=True) as tx:
                    save_draft(tx, self.inventory["id"], drafts[1])
            except BaseException as error:
                failures.append(error)

        with stores[0].transaction(write=True) as tx:
            save_draft(tx, self.inventory["id"], drafts[0])
            thread = Thread(target=second)
            thread.start()
            # The second connection waits for the writer slot held by the first.
            thread.join(0.2)
            self.assertTrue(thread.is_alive())
        thread.join()
        self.assertIsInstance(failures[0], DomainError)
        self.assertEqual(failures[0].code, "inventory_configuration_conflict")
        inventory = self.snapshot()["inventory"]
        # The claim and the rename each advanced the revision once.
        self.assertEqual((inventory["name"], inventory["configuration_revision"]), ("First", 3))

    def test_failed_drafts_roll_back_every_change_including_the_claim(self) -> None:
        label = self.ok("POST", f"/inventories/{self.inventory['id']}/fields", {"name": "Label"}, 201)
        before = self.snapshot()
        create = {"action": "create", "client_id": "new", "data": {"name": "Size", "field_type": "number"}}
        failures = [
            ({"fields": [create, {"action": "update", "field_id": "missing", "data": {}}]},
             (404, "inventory_field_not_found")),
            ({"fields": [create], "field_order": [{"client_id": "new"}]}, (422, None)),
            # A later failure also restores a deleted field.
            ({"inventory": {"name": "Gone"}, "fields": [{"action": "delete", "field_id": label["id"]}],
              "field_order": [{"field_id": label["id"]}]}, (422, None)),
        ]
        for changes, expected in failures:
            status, result = self.call("PATCH", self.configuration, {"expected_revision": 2, **changes})
            detail = result["detail"]
            self.assertEqual((status, detail["code"] if isinstance(detail, dict) else None), expected)
            self.assertEqual(self.snapshot(), before)
        self.assertEqual(
            self.code("PATCH", self.configuration, {"expected_revision": 1}), (409, "inventory_configuration_conflict")
        )

    def test_new_id_fields_in_a_failed_draft_leave_rows_unnumbered(self) -> None:
        item = self.ok("POST", f"/inventories/{self.inventory['id']}/items", {}, 201)
        draft = {"expected_revision": 1, "fields": [
            {"action": "create", "data": {"name": "No.", "field_type": "id"}},
            {"action": "update", "field_id": "missing", "data": {}},
        ]}
        self.assertEqual(self.code("PATCH", self.configuration, draft), (404, "inventory_field_not_found"))
        self.assertEqual(self.ok("GET", f"/inventories/{self.inventory['id']}/items/{item['id']}"), item)
        del draft["fields"][1]
        fields = self.ok("PATCH", self.configuration, draft)["fields"]
        row = self.ok("GET", f"/inventories/{self.inventory['id']}/items/{item['id']}")
        self.assertEqual((row["revision"], row["values"][0]["field_id"], row["values"][0]["value"]),
                         (2, fields[0]["id"], 1))

    def test_templates_claim_revisions_and_deletion_clears_the_content(self) -> None:
        template = self.ok("POST", "/inventory-templates", {
            "name": "Kit", "fields": [{"name": "State", "field_type": "select", "options": [{"name": "A"}]}],
        }, 201)
        path = f"/inventory-templates/{template['id']}"
        self.assertEqual(self.ok("PATCH", path, {"expected_revision": 1})["revision"], 2)
        created = self.ok("POST", f"{path}/inventories", {"name": "Copy", "expected_revision": 2}, 201)
        self.assertEqual([option["name"] for option in created["fields"][0]["options"]], ["A"])
        self.assertEqual(self.code("DELETE", path, {"expected_revision": 1}), (409, "inventory_template_conflict"))
        self.ok("DELETE", path, {"expected_revision": 2}, 204)
        with closing(connect(self.database)) as db:
            row = db.execute("SELECT name, description, fields, revision, deleted_at IS NOT NULL FROM inventory_templates")
            self.assertEqual(row.fetchone(), ("", None, "[]", 3, 1))
        self.assertEqual(self.ok("GET", "/inventory-templates"), [])
