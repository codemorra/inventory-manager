"""Local change capture, order keys and the local projection on the Local tables."""

import json
import random
import shutil
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from asgi import WRITE_HEADERS, local_app, request
from inventory_domain.sync.canonical import canonical_text
from inventory_domain.sync.order import key_between, keys_between, rekey
from inventory_domain.sync.projection import valid_order_key
from inventory_local.database import connect
from inventory_local.migration import prepare_database
from inventory_local.paths import LocalPaths
from inventory_local.sqlite import SqliteStore
from inventory_local.sync.projection import project, project_reported
from test_startup import FIXTURE, MIGRATIONS

ARCHIVE = (FIXTURE.parent / "inventory.zip").read_bytes()
SUPPORTED = ("files.resume",)


class OrderKeyTest(unittest.TestCase):
    def test_keys_between_any_two_keys_are_valid_and_strictly_inside(self) -> None:
        generator = random.Random(12)
        keys = keys_between(None, None, 50)
        self.assertEqual(keys, sorted(set(keys)))
        for _ in range(2000):
            bounds = [None, *keys, None]
            first = generator.randrange(len(bounds) - 1)
            low, high = bounds[first], bounds[generator.randrange(first + 1, len(bounds))]
            middle = key_between(low, high)
            self.assertTrue(valid_order_key(middle))
            self.assertTrue((low is None or low < middle) and (high is None or middle < high), (low, middle, high))
            keys = sorted({*keys, middle})

    def test_rekey_changes_only_rows_outside_a_longest_increasing_run(self) -> None:
        generator = random.Random(7)
        for _ in range(500):
            count = generator.randint(0, 25)
            keys = keys_between(None, None, count)
            wanted = keys[:]
            # Move one row to another place: exactly that row gets a new key.
            if count > 1:
                moved = wanted.pop(generator.randrange(count))
                wanted.insert(generator.randrange(count), moved)
            new = rekey(wanted)
            self.assertEqual(new, sorted(set(new)))
            self.assertTrue(all(valid_order_key(key) for key in new))
            self.assertLessEqual(sum(1 for old, key in zip(wanted, new) if old != key), 1)
        self.assertEqual(rekey([None, None]), keys_between(None, None, 2))

    def test_an_overlong_key_rekeys_the_container(self) -> None:
        low, high = "1", "1" + "0" * 126 + "1"
        self.assertEqual(len(key_between(low, "1" + "0" * 125 + "1")), 128)
        self.assertEqual(len(key_between(low, high)), 129)
        keys = rekey([low, None, None, high])
        self.assertEqual(keys, keys_between(None, None, 4))


class CaptureFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.app = local_app(self.root)
        self.paths = LocalPaths.for_root(self.root)

    def call(self, method: str, path: str, body: object = None, status: int = 200, *, headers=None, raw=None):
        sent = {**WRITE_HEADERS, **(headers or {})}
        if body is not None:
            sent["content-type"] = "application/json"
            raw = json.dumps(body).encode()
        actual, _, content = request(self.app, method, "/api" + path, headers=sent, body=raw)
        self.assertEqual(actual, status, content)
        return json.loads(content) if content else None

    def sql(self, query: str, parameters: tuple = ()) -> list[tuple]:
        with closing(connect(self.paths.database)) as db:
            return db.execute(query, parameters).fetchall()

    def marks(self) -> set[tuple[str, str]]:
        """The marked objects since the last call."""
        with closing(connect(self.paths.database)) as db:
            marked = set(db.execute("SELECT kind, object_id FROM sync_marks").fetchall())
            db.execute("DELETE FROM sync_marks")
        return marked

    def keys(self, table: str, container: str, container_id: str) -> dict[str, str]:
        return dict(self.sql(f"SELECT id, order_key FROM {table} WHERE {container} = ? AND deleted_at IS NULL",
                             (container_id,)))

    def upload(self, inventory: str, field: str, content: bytes) -> dict:
        return self.call("POST", f"/inventories/{inventory}/fields/{field}/attachments", status=201, raw=content,
                         headers={"content-type": "application/octet-stream", "x-file-name": "f.txt"})


class CaptureTest(CaptureFixture):
    def test_every_write_path_marks_its_objects_and_local_only_data_none(self) -> None:
        group = self.call("POST", "/inventory-groups", {"name": "G"}, 201)["id"]
        self.assertEqual(self.marks(), {("group", group)})
        inventory = self.call("POST", "/inventories", {"name": "I", "group_id": group}, 201)["id"]
        self.assertEqual(self.marks(), {("inventory", inventory)})
        base = f"/inventories/{inventory}"
        text = self.call("POST", f"{base}/fields", {"name": "T", "field_type": "text"}, 201)["id"]
        state = self.call("POST", f"{base}/fields", {"name": "S", "field_type": "select", "options": [{"name": "Z"}]}, 201)["id"]
        number = self.call("POST", f"{base}/fields", {"name": "N", "field_type": "id"}, 201)["id"]
        files = self.call("POST", f"{base}/fields", {"name": "F", "field_type": "attachment"}, 201)["id"]
        state_options = {("option", row[0]) for row in self.sql("SELECT id FROM inventory_field_options")}
        self.assertEqual(self.marks(), {("field", text), ("field", state), ("field", number), ("field", files)} | state_options)
        option = self.call("POST", f"{base}/fields/{state}/options", {"name": "A"}, 201)["id"]
        self.assertEqual(self.marks(), {("option", option)})

        # Staged uploads are local; binding marks the attachment and its row; numbers mark the id field.
        staged = self.upload(inventory, files, b"original")["id"]
        self.assertEqual(self.marks(), set())
        item = self.call("POST", f"{base}/items", {"values": [
            {"field_id": text, "value": "x"}, {"field_id": files, "value": [staged]},
        ]}, 201)["id"]
        self.assertEqual(self.marks(), {("item", item), ("attachment", staged), ("field", number)})
        # A row update replaces all cells: the dropped file is deleted, which marks it as well.
        self.call("PATCH", f"{base}/items/{item}", {"expected_revision": 1, "values": [{"field_id": text, "value": "y"}]})
        self.assertEqual(self.marks(), {("item", item), ("attachment", staged)})
        self.assertEqual(self.sql("SELECT deleted_at IS NOT NULL FROM inventory_attachments WHERE id = ?", (staged,)), [(1,)])

        # Table batch: changed row, new row and order.
        configuration = self.call("GET", f"{base}/configuration")["inventory"]["configuration_revision"]
        batch = self.call("PATCH", f"{base}/items", {
            "expected_configuration_revision": configuration,
            "items": [{"item_id": item, "expected_revision": 2, "values": [{"field_id": text, "value": "z"}]}],
            "new_items": [{"values": [{"field_id": text, "value": "new"}]}],
            "order": [{"new_item_index": 0}, {"item_id": item, "expected_revision": 2}],
        })
        new = next(row["id"] for row in batch if row["id"] != item)
        self.assertEqual(self.marks(), {("item", item), ("item", new), ("field", number)})

        # Local-only data: views and settings.
        self.call("PUT", f"{base}/view-preferences", {"expected_revision": 0, "preferences": {
            "version": 1, "sort": None, "hiddenFieldIds": [], "wrapText": True, "attachmentPreviews": False,
            "columnWidths": {},
        }})
        settings = self.call("GET", "/application-settings")
        self.call("PATCH", "/application-settings", {"expected_revision": settings["revision"], "preferences": {"theme": "dark"}})
        self.assertEqual(self.marks(), set())

        # Cascades: option delete, group detach, field delete, inventory delete.
        self.call("DELETE", f"{base}/fields/{state}/options/{option}", status=204)
        self.assertLessEqual({("option", option)}, self.marks())
        self.call("DELETE", f"/inventory-groups/{group}", status=204)
        self.assertEqual(self.marks(), {("group", group), ("inventory", inventory)})
        self.call("DELETE", f"{base}/fields/{text}", status=204)
        self.assertEqual(self.marks(), {("field", text), ("item", item), ("item", new)})
        self.call("DELETE", f"/inventories/{inventory}", status=204)
        self.assertEqual(
            self.marks(),
            {("inventory", inventory), ("field", state), ("field", number), ("field", files), ("item", item), ("item", new)}
            | state_options,
        )

    def test_templates_imports_and_example_data_mark_what_they_create(self) -> None:
        template = self.call("POST", "/inventory-templates", {
            "name": "Kit", "fields": [{"name": "State", "field_type": "select", "options": [{"name": "A"}]}],
        }, 201)
        self.assertEqual(self.marks(), {("template", template["id"])})
        path = f"/inventory-templates/{template['id']}"
        self.call("PATCH", path, {"expected_revision": 1, "name": "Kit 2"})
        self.assertEqual(self.marks(), {("template", template["id"])})
        created = self.call("POST", f"{path}/inventories", {"name": "Copy", "expected_revision": 2}, 201)
        field = created["fields"][0]
        self.assertEqual(self.marks(), {
            ("inventory", created["inventory"]["id"]), ("field", field["id"]), ("option", field["options"][0]["id"]),
        })

        preview = self.call("POST", "/inventory-imports", status=201, raw=ARCHIVE, headers={"content-type": "application/zip"})
        imported = self.call("POST", f"/inventory-imports/{preview['id']}/confirm", {"name": "Imported"})["id"]
        kinds = {}
        for kind, object_id in self.marks():
            kinds.setdefault(kind, set()).add(object_id)
        self.assertEqual(kinds["inventory"], {imported})
        self.assertEqual(
            {kind: len(ids) for kind, ids in kinds.items()},
            {"inventory": 1, "field": self.sql("SELECT count(*) FROM inventory_fields WHERE inventory_id = ?", (imported,))[0][0],
             "item": 2, "attachment": 1, **({"option": len(kinds["option"])} if "option" in kinds else {})},
        )

    def test_remote_apply_guard_and_raw_sql_writes(self) -> None:
        inventory = self.call("POST", "/inventories", {"name": "I"}, 201)["id"]
        self.marks()
        with closing(connect(self.paths.database)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO sync_apply_guard VALUES (1)")
            db.execute("UPDATE inventories SET name = 'remote' WHERE id = ?", (inventory,))
            db.execute("DELETE FROM sync_apply_guard")
            db.execute("COMMIT")
            self.assertEqual(db.execute("SELECT count(*) FROM sync_marks").fetchone(), (0,))
            # Raw SQL outside the adapter is captured too, and only content columns count.
            db.execute("UPDATE inventories SET configuration_revision = configuration_revision + 1 WHERE id = ?", (inventory,))
            self.assertEqual(db.execute("SELECT count(*) FROM sync_marks").fetchone(), (0,))
            db.execute("UPDATE inventories SET description = 'raw' WHERE id = ?", (inventory,))
            counters = db.execute("SELECT counter FROM sync_marks").fetchall()
            db.execute("UPDATE inventories SET description = 'again' WHERE id = ?", (inventory,))
            self.assertGreater(db.execute("SELECT counter FROM sync_marks").fetchall()[0][0], counters[0][0])


class OrderTest(CaptureFixture):
    def setUp(self) -> None:
        super().setUp()
        self.inventory = self.call("POST", "/inventories", {"name": "I"}, 201)["id"]
        self.base = f"/inventories/{self.inventory}"

    def items_in_api_order(self) -> list[str]:
        return [row["id"] for row in self.call("GET", f"{self.base}/items")]

    def assert_key_order_is_api_order(self, table: str, container: str, container_id: str, api: list[str]) -> None:
        keys = self.keys(table, container, container_id)
        self.assertEqual(sorted(keys, key=lambda object_id: (keys[object_id], object_id)), api)
        self.assertTrue(all(valid_order_key(key) for key in keys.values()))

    def test_item_creation_moves_and_full_reorders_change_only_their_keys(self) -> None:
        for _ in range(5):
            self.call("POST", f"{self.base}/items", {}, 201)
        order = self.items_in_api_order()
        self.assert_key_order_is_api_order("inventory_items", "inventory_id", self.inventory, order)
        before = self.keys("inventory_items", "inventory_id", self.inventory)
        self.marks()
        # A full reorder that moves one row: only that row's key changes.
        moved = order[:1] + order[2:4] + order[1:2] + order[4:]
        configuration = self.call("GET", f"{self.base}/configuration")["inventory"]["configuration_revision"]
        self.call("PATCH", f"{self.base}/items", {
            "expected_configuration_revision": configuration,
            "items": [], "order": [{"item_id": item, "expected_revision": 1} for item in moved],
        })
        self.assertEqual(self.items_in_api_order(), moved)
        self.assert_key_order_is_api_order("inventory_items", "inventory_id", self.inventory, moved)
        after = self.keys("inventory_items", "inventory_id", self.inventory)
        self.assertEqual({item for item in order if before[item] != after[item]}, {order[1]})
        self.assertEqual(self.marks(), {("item", order[1])})
        # A new first row gets a key before all others; nothing else changes.
        first = self.call("POST", f"{self.base}/items", {}, 201)["id"]
        self.assertEqual(self.items_in_api_order(), [first, *moved])
        self.assertEqual(self.keys("inventory_items", "inventory_id", self.inventory), {**after, first: self.keys(
            "inventory_items", "inventory_id", self.inventory)[first]})
        self.assertEqual(self.marks(), {("item", first)})

    def test_field_and_option_positions_map_to_keys(self) -> None:
        fields = [self.call("POST", f"{self.base}/fields", {"name": f"F{index}", "field_type": "select", "options": [{"name": "Z"}]}, 201)["id"]
                  for index in range(4)]
        first = [option["id"] for option in self.call("GET", f"{self.base}/fields/{fields[0]}/options")]
        options = [self.call("POST", f"{self.base}/fields/{fields[0]}/options", {"name": f"O{index}"}, 201)["id"]
                   for index in range(3)]
        before = self.keys("inventory_fields", "inventory_id", self.inventory)
        self.marks()
        self.call("PATCH", f"{self.base}/fields/{fields[0]}", {"position": 9})
        api = [field["id"] for field in self.call("GET", f"{self.base}/fields")]
        self.assertEqual(api, [*fields[1:], fields[0]])
        self.assert_key_order_is_api_order("inventory_fields", "inventory_id", self.inventory, api)
        after = self.keys("inventory_fields", "inventory_id", self.inventory)
        self.assertEqual({field for field in fields if before[field] != after[field]}, {fields[0]})
        self.assertEqual(self.marks(), {("field", fields[0])})
        # The API offers no option reorder; a position change in any write transaction gets a new key.
        with SqliteStore(self.paths.database).transaction(write=True) as tx:
            tx.connection.exec_driver_sql(
                "UPDATE inventory_field_options SET position = -1 WHERE id = ?", (options[2],))
        listed = [option["id"] for option in self.call("GET", f"{self.base}/fields/{fields[0]}/options")]
        self.assertEqual(listed, [options[2], *first, *options[:2]])
        self.assert_key_order_is_api_order("inventory_field_options", "field_id", fields[0], listed)
        self.assertEqual(self.marks(), {("option", options[2])})


class ProjectionTest(CaptureFixture):
    def setUp(self) -> None:
        super().setUp()
        self.inventory = self.call("POST", "/inventories", {"name": "I"}, 201)["id"]
        base = f"/inventories/{self.inventory}"
        self.text = self.call("POST", f"{base}/fields", {"name": "T", "field_type": "text"}, 201)["id"]
        self.files = self.call("POST", f"{base}/fields", {"name": "F", "field_type": "attachment"}, 201)["id"]
        self.staged = self.upload(self.inventory, self.files, b"bytes")["id"]
        self.item = self.call("POST", f"{base}/items", {"values": [
            {"field_id": self.text, "value": "x"}, {"field_id": self.files, "value": [self.staged]},
        ]}, 201)["id"]
        self.store = SqliteStore(self.paths.database)

    def project(self, kind: str, object_id: str, base: dict | None = None, reported: bool = False):
        with self.store.transaction(write=True) as tx:
            return (project_reported if reported else project)(tx.connection, kind, object_id, base, SUPPORTED)

    def reports(self) -> list[tuple]:
        return self.sql("SELECT kind, object_id, problem FROM sync_integrity_reports")

    def test_documents_carry_unknown_base_members_unchanged(self) -> None:
        document = self.project("item", self.item)
        self.assertEqual(document["cells"], {self.text: "x", self.files: [self.staged]})
        self.assertTrue(valid_order_key(document["order_key"]))
        base = {**document, "x-future": {"b": [1, 2.5, None], "a": "ü"}, "requires": ["files.resume"],
                "cells": {self.text: "old"}}
        carried = self.project("item", self.item, base)
        self.assertEqual(canonical_text(carried), canonical_text({**document, "x-future": base["x-future"],
                                                                  "requires": ["files.resume"]}))
        attachment = self.project("attachment", self.staged)
        self.assertEqual((attachment["item_id"], attachment["byte_size"]), (self.item, 5))

    def test_deleted_missing_and_staged_objects(self) -> None:
        self.call("DELETE", f"/inventories/{self.inventory}/items/{self.item}", {"expected_revision": 1}, status=204)
        self.assertEqual(self.project("item", self.item), {"kind": "item", "id": self.item, "deleted": True})
        unknown = "a0000000-0000-4000-8000-000000000001"
        self.assertIsNone(self.project("group", unknown))
        self.assertEqual(self.project("group", unknown, {"kind": "group", "id": unknown, "name": "g"}),
                         {"kind": "group", "id": unknown, "deleted": True})
        staged = self.upload(self.inventory, self.files, b"later")["id"]
        self.assertIsNone(self.project("attachment", staged))

    def test_unpublishable_objects_are_reported_until_they_project(self) -> None:
        with closing(connect(self.paths.database)) as db:
            db.execute("UPDATE inventory_attachments SET sha256 = NULL WHERE id = ?", (self.staged,))
            db.execute(
                "INSERT INTO inventory_item_values (id, created_at, updated_at, item_id, field_id, value) "
                "VALUES ('dup', 'now', 'now', ?, ?, '\"y\"')", (self.item, self.text),
            )
        self.assertIsNone(self.project("attachment", self.staged, reported=True))
        self.assertIsNone(self.project("item", self.item, reported=True))
        group = self.call("POST", "/inventory-groups", {"name": "G"}, 201)["id"]
        future = {"kind": "group", "id": group, "name": "G", "requires": ["mystery"]}
        self.assertIsNone(self.project("group", group, future, reported=True))
        self.assertEqual(sorted(self.reports()), sorted([
            ("attachment", self.staged, "missing-hash"), ("item", self.item, "duplicate-cell"),
            ("group", group, "unsupported-requires"),
        ]))
        with closing(connect(self.paths.database)) as db:
            db.execute("UPDATE inventory_attachments SET sha256 = ? WHERE id = ?", ("0" * 64, self.staged))
            db.execute("DELETE FROM inventory_item_values WHERE id = 'dup'")
        self.assertIsNotNone(self.project("attachment", self.staged, reported=True))
        self.assertIsNotNone(self.project("item", self.item, reported=True))
        self.assertEqual(self.reports(), [("group", group, "unsupported-requires")])


class OrderMigrationTest(unittest.TestCase):
    def test_the_migration_keys_every_container_in_its_previous_order_including_deleted_rows(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "inventory.db"
            shutil.copyfile(FIXTURE, path)
            with closing(sqlite3.connect(path, autocommit=True)) as db:
                previous = {
                    table: db.execute(f"SELECT id FROM {table} ORDER BY {container}, {order}").fetchall()
                    for table, container, order in (
                        ("inventory_items", "inventory_id", "position, created_at DESC, id"),
                        ("inventory_fields", "inventory_id", "position, id"),
                        ("inventory_field_options", "field_id", "position, id"),
                    )
                }
            self.assertEqual(prepare_database(path, MIGRATIONS, root=root, attachments=root), "upgraded")
            with closing(sqlite3.connect(path, autocommit=True)) as db:
                for table, container in (("inventory_items", "inventory_id"), ("inventory_fields", "inventory_id"),
                                         ("inventory_field_options", "field_id")):
                    rows = db.execute(f"SELECT id, order_key FROM {table} ORDER BY {container}, order_key").fetchall()
                    self.assertTrue(all(valid_order_key(key) for _id, key in rows), table)
                    self.assertEqual([(row_id,) for row_id, _key in rows], previous[table], table)
                self.assertEqual(db.execute("SELECT count(*) FROM sync_marks").fetchone(), (0,))


if __name__ == "__main__":
    unittest.main()
