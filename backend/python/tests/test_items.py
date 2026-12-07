"""Exercise cell values of every field type and single-row writes."""

import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from asgi import WRITE_HEADERS, local_app, request
from inventory_domain.cells import CellInput, validate_values
from inventory_domain.errors import DomainError
from inventory_domain.records import Field, Option
from inventory_domain.urls import is_web_address
from inventory_local.database import connect

OPTIONS = (Option("o1", "f", "A", 0, "t", "t"), Option("o2", "f", "B", 1, "t", "t"))
VALID = {
    "text": ["", "ä" * 3, "😀" * 3],
    "number": [0, -1.5, 1e308],
    "boolean": [True, False],
    "checkbox": [False],
    "date": ["2024-02-29", "20240229", "2020-W53-7", "2024W011"],
    "time": ["24:00", "T12:30:15,5+05:30", "1230Z", "00:00:00.1234567-23:59"],
    "datetime": ["2024-01-01", "2024-01-01T24:00Z", "2024-W01-1 12:00", "20240101T1200"],
    "duration": [0, 9007199254740991],
    "url": [{"url": "https://example.com/a?b#c"}, {"url": "HTTP://[::1]:80", "label": "Local"}],
    "select": ["o1"],
    "multiselect": [["o1", "o2"], ["o2", "o2"]],
    "attachment": [["a", "b"]],
}
INVALID = {
    "text": [None, 5, "x" * 4],
    "number": [True, "1", None, float("inf")],
    "boolean": [0, "true", None],
    "checkbox": [1],
    "date": ["2023-02-29", "0000-01-01", "2021-W53", "2024-1-1", "２０２４-01-01", 20240101],
    "time": ["24:01", "12:60", "12:00+24:00", "12:00Z+", "1:00", "12:00 "],
    "datetime": ["9999-12-31T24:00", "2024-01-01T25:00", "2024-13-01T00:00", ""],
    "duration": [-1, 1.5, 9007199254740992, "1", True],
    "url": [
        "https://example.com", {"url": "ftp://example.com"}, {"url": "https://exa mple.com"},
        {"url": "https://example.com", "label": None}, {"url": "https://example.com", "extra": 1},
        {"url": "http://256.0.0.1"}, {"url": "http://a:65536"},
    ],
    "select": ["o3", ["o1"], None],
    "multiselect": [[], ["o3"], "o1", [1]],
    "attachment": [[], ["a", "a"], [""], "a"],
    "id": [1],
}


def field(field_type: str, *, required: bool = False, max_length: int | None = None) -> Field:
    return Field(
        id="f", inventory_id="i", name="F", field_type=field_type, max_length=max_length, is_required=required,
        is_sortable=True, reuse_deleted_ids=False, last_assigned_id=0, position=0, created_at="t", updated_at="t",
        options=OPTIONS if field_type in ("select", "multiselect") else (),
    )


class CellRulesTest(unittest.TestCase):
    def test_every_field_type_accepts_and_rejects_its_values(self) -> None:
        for field_type, values in VALID.items():
            for value in values:
                with self.subTest(field_type=field_type, value=value):
                    definition = field(field_type, max_length=3 if field_type == "text" else None)
                    validate_values([CellInput("f", value)], [definition])
        for field_type, values in INVALID.items():
            for value in values:
                with self.subTest(field_type=field_type, value=value), self.assertRaises(DomainError):
                    definition = field(field_type, max_length=3 if field_type == "text" else None)
                    validate_values([CellInput("f", value)], [definition])

    def test_right_to_left_hosts_follow_the_bidi_rule(self) -> None:
        # Node builds disagree here, so the TypeScript comparison omits these hosts (RFC 5893).
        for host in ("אב.ג", "مثال.إختبار", "a.א", "א1.ב"):
            with self.subTest(host=host):
                self.assertTrue(is_web_address(f"http://{host}/"))
        # Labels of a right-to-left domain must not start with a digit or mix directions.
        for host in ("1א.ב", "א.2", "ـ．۱", "²．־", "۱Ⅳ.א", "אa", "a־"):
            with self.subTest(host=host):
                self.assertFalse(is_web_address(f"http://{host}/"))

    def test_required_values_must_not_be_blank_except_automatic_ids(self) -> None:
        for value in (None, " 　﻿", []):
            with self.subTest(value=value), self.assertRaises(DomainError):
                validate_values([] if value is None else [CellInput("f", value)], [field("text", required=True)])
        validate_values([], [field("id", required=True)])
        with self.assertRaises(DomainError):
            validate_values([CellInput("f", "a"), CellInput("f", "b")], [field("text")])


class ItemRoutesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.app = local_app(self.root)
        self.database = self.root / "data" / "inventory.db"
        inventory = self.call("POST", "/inventories", {"name": "Shelf"})[1]
        self.items = f"/inventories/{inventory['id']}/items"
        fields = f"/inventories/{inventory['id']}/fields"
        self.state = self.call("POST", fields, {"name": "State", "field_type": "select", "options": [{"name": "A"}]})[1]
        self.when = self.call("POST", fields, {"name": "When", "field_type": "date"})[1]
        self.number = self.call("POST", fields, {"name": "No.", "field_type": "id"})[1]

    def call(self, method: str, path: str, body: object = None) -> tuple[int, dict]:
        headers = dict(WRITE_HEADERS)
        payload = None
        if body is not None:
            headers["content-type"] = "application/json"
            payload = json.dumps(body).encode()
        status, _, content = request(self.app, method, "/api" + path, headers=headers, body=payload)
        return status, json.loads(content) if content else None

    def values(self, item: dict) -> dict:
        return {value["field_id"]: value["value"] for value in item["values"]}

    def test_rows_are_created_first_replaced_by_revision_and_keep_their_ids(self) -> None:
        option = self.state["options"][0]["id"]
        status, first = self.call("POST", self.items, {"values": [{"field_id": self.when["id"], "value": "2024-W01"}]})
        self.assertEqual((status, self.values(first)[self.number["id"]]), (201, 1))
        second = self.call("POST", self.items, {})[1]
        self.assertEqual([item["id"] for item in self.call("GET", self.items)[1]], [second["id"], first["id"]])

        path = f"{self.items}/{first['id']}"
        replacement = {"expected_revision": 1, "values": [{"field_id": self.state["id"], "value": option}]}
        status, saved = self.call("PATCH", path, replacement)
        self.assertEqual((status, saved["revision"]), (200, 2))
        self.assertEqual(self.values(saved), {self.number["id"]: 1, self.state["id"]: option})
        self.assertEqual(self.call("GET", path)[1], saved)
        status, result = self.call("PATCH", path, replacement)
        self.assertEqual((status, result["detail"]["code"]), (409, "inventory_item_conflict"))
        status, result = self.call("PATCH", path, {"expected_revision": "2", "values": [{"field_id": 5}]})
        self.assertEqual(
            [(issue["loc"], issue["msg"]) for issue in result["detail"]],
            [(["body", "values", 0, "field_id"], "Invalid input: expected string, received number"),
             (["body", "values", 0, "value"], "Field value is required."),
             (["body", "expected_revision"], "Invalid input: expected number, received string")],
        )
        self.assertEqual(self.call("GET", f"{self.items}/missing")[0], 404)

    def test_historical_values_and_removed_options_stay_readable_and_unchanged(self) -> None:
        option = self.state["options"][0]["id"]
        item = self.call("POST", self.items, {"values": [
            {"field_id": self.state["id"], "value": option}, {"field_id": self.when["id"], "value": "2024-01-01"},
        ]})[1]
        with closing(connect(self.database)) as db, db:
            db.execute("UPDATE inventory_field_options SET deleted_at = 'x'")
            db.execute("UPDATE inventory_item_values SET value = '\"01/02/2024\"' WHERE field_id = ?", (self.when["id"],))
        stored = self.call("GET", f"{self.items}/{item['id']}")[1]
        self.assertEqual(self.values(stored)[self.when["id"]], "01/02/2024")
        unchanged = [{"field_id": field_id, "value": value} for field_id, value in self.values(stored).items()
                     if field_id != self.number["id"]]
        status, result = self.call("PATCH", f"{self.items}/{item['id']}", {"expected_revision": 1, "values": unchanged})
        self.assertEqual((status, result["detail"]["code"]), (422, "invalid_inventory_item_value"))
        self.assertEqual(self.call("GET", f"{self.items}/{item['id']}")[1], stored)
