"""The Local sync client against the real Sync server app, in-process, with fault injection."""

import asyncio
import hashlib
import http.server
import json
import os
import shutil
import ssl
import subprocess
import sys
import threading
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from sqlalchemy import text

from asgi import WRITE_HEADERS, local_app, request
from inventory_domain.sync.canonical import canonical_text
from inventory_local.attachments import ManagedOriginals
from inventory_local.database import connect
from inventory_local.device_credentials import CredentialError, CredentialStore, DeviceCredential, pair_device
from inventory_local.paths import LocalPaths
from inventory_local.sqlite import SqliteStore
from inventory_local.sync import state
from inventory_local.sync.engine import FirstBindingRefused, SyncEngine, bind_first
from inventory_local.sync.projection import TABLES, project
from inventory_local.sync.transport import HttpsTransport, Response, TransportError
from inventory_server import accounts, devices, sync_compaction, sync_service
from inventory_server.api import Access
from inventory_server.app import create_app
from inventory_server.database import prepare_database
from inventory_server.files import FileStore
from inventory_server.transfers import TransferSlots
from server_dialects import PYTHON, PostgresDatabase, SqliteDatabase, requires_postgresql
from test_device_credentials import make_certificate

ORIGIN = "https://sync.test"


class Crash(Exception):
    """A simulated process abort at an engine step."""


class ServerTransport:
    """The real server app in-process; faults: ``before`` (no request sent) and ``lose`` (answer lost
    after the server handled it) per path fragment, each once."""

    def __init__(self, app, credential: str):
        self.app = app
        self.credential = credential
        self.before: list[str] = []
        self.lose: list[str] = []
        self.log: list[tuple[str, str, int]] = []

    def request(self, method, path, *, headers=None, body=None, limit):
        for fault in self.before:
            if fault in path:
                self.before.remove(fault)
                raise TransportError("request not sent")
        status, answer_headers, content = request(
            self.app, method, path, headers={**(headers or {}), "authorization": f"Bearer {self.credential}"}, body=body,
        )
        self.log.append((method, path.split("?")[0], len(body or b"")))
        for fault in self.lose:
            if fault in path:
                self.lose.remove(fault)
                raise TransportError("answer lost")
        return Response(status, answer_headers, content[:limit + 1])


class Device:
    """One Local installation paired with the server."""

    def __init__(self, test: "SyncClientTests", name: str):
        self.test = test
        self.root = Path(test.enterContext(TemporaryDirectory()))
        self.app = local_app(self.root)
        self.paths = LocalPaths.for_root(self.root)
        self.store = SqliteStore(self.paths.database)
        self.originals = ManagedOriginals(self.paths.attachments, self.store)
        self.paired = devices.redeem(test.db, devices.create_pairing_code(test.db, test.home.id).code, name)
        self.transport = ServerTransport(test.app, self.paired.credential)

    @property
    def device_id(self) -> str:
        return self.paired.device.id

    def engine(self, fault=None) -> SyncEngine:
        return SyncEngine(self.store, self.originals, self.transport, self.device_id, fault=fault)

    def bind(self):
        return bind_first(self.engine(), ORIGIN)

    def run(self, fault=None):
        return self.engine(fault).run()

    def call(self, method: str, path: str, body: object = None, status: int = 200, *, headers=None, raw=None):
        sent = {**WRITE_HEADERS, **(headers or {})}
        if body is not None:
            sent["content-type"] = "application/json"
            raw = json.dumps(body).encode()
        actual, _, content = request(self.app, method, "/api" + path, headers=sent, body=raw)
        self.test.assertEqual(actual, status, content)
        return json.loads(content) if content and actual != 204 else None

    def upload(self, inventory: str, field: str, content: bytes) -> str:
        return self.call("POST", f"/inventories/{inventory}/fields/{field}/attachments", status=201, raw=content,
                         headers={"content-type": "application/octet-stream", "x-file-name": "f.bin"})["id"]

    def sql(self, query: str, parameters: tuple = ()) -> list[tuple]:
        with closing(connect(self.paths.database)) as db:
            return [tuple(row) for row in db.execute(query, parameters).fetchall()]

    def binding(self) -> state.Binding | None:
        with self.store.transaction() as tx:
            return state.binding(tx.connection)

    def documents(self) -> dict[str, str]:
        """Every object this device knows, as its current local document (tombstones included)."""
        found: dict[str, str] = {}
        with self.store.transaction() as tx:
            connection = tx.connection
            known = {(kind, object_id) for kind, object_id in connection.exec_driver_sql("SELECT kind, object_id FROM sync_base")}
            for kind, table in TABLES.items():
                condition = " WHERE item_id IS NOT NULL" if kind == "attachment" else ""
                known |= {(kind, row[0]) for row in connection.exec_driver_sql(f"SELECT id FROM {table}{condition}")}
            for kind, object_id in sorted(known):
                document = project(connection, kind, object_id, state.base_document(connection, kind, object_id), ())
                if document is not None:
                    found[object_id] = canonical_text(document)
        return found

    def cases(self) -> list[dict]:
        return [json.loads(document) for (document,) in self.sql("SELECT document FROM sync_cases ORDER BY id")]


class SyncClientTests:
    """Sync runs of two Local devices against one server account; mixed with a database class."""

    def setUp(self) -> None:
        self.setUpDatabase()
        self.db = self.engine()
        prepare_database(self.db)
        self.home = accounts.bootstrap(self.db, "home")
        self.files = FileStore(self.db, self.paths, 0)
        self.app = create_app("sync", (), Access(self.db, self.files, TransferSlots(16)))
        self.a = Device(self, "Laptop")
        self.b = Device(self, "Phone")

    def server_documents(self) -> dict[str, str]:
        with self.db.connect() as connection:
            rows = connection.execute(text(
                "SELECT id, document FROM objects WHERE account_id = :a AND kind != 'case'"
            ), {"a": self.home.id}).all()
        return {row[0]: canonical_text(json.loads(row[1])) for row in rows}

    def assert_converged(self) -> None:
        server = self.server_documents()
        for device in (self.a, self.b):
            local = device.documents()
            self.assertEqual({key: local.get(key) for key in server}, server, device.paired.device.name)

    def inventory(self, device: Device, name: str = "Tools") -> tuple[str, str, str]:
        """An inventory with a text field and an attachment field; returns their IDs."""
        inventory = device.call("POST", "/inventories", {"name": name}, 201)["id"]
        text_field = device.call("POST", f"/inventories/{inventory}/fields", {"name": "Name", "field_type": "text"}, 201)["id"]
        files = device.call("POST", f"/inventories/{inventory}/fields", {"name": "Files", "field_type": "attachment"}, 201)["id"]
        return inventory, text_field, files

    def bind_both(self) -> tuple[str, str, str]:
        inventory, text_field, files = self.inventory(self.a)
        self.assertEqual(self.a.bind().outcome, "synchronized")
        self.assertEqual(self.b.bind().outcome, "synchronized")
        return inventory, text_field, files

    # Binding

    def test_first_binding_publishes_local_data_and_a_second_device_receives_it_with_originals(self) -> None:
        inventory, text_field, files = self.inventory(self.a)
        group = self.a.call("POST", "/inventory-groups", {"name": "Home"}, 201)["id"]
        self.a.call("PATCH", f"/inventories/{inventory}", {"group_id": group, "expected_revision": 3})
        staged = self.a.upload(inventory, files, b"original bytes")
        item = self.a.call("POST", f"/inventories/{inventory}/items", {"values": [
            {"field_id": text_field, "value": "Drill"}, {"field_id": files, "value": [staged]},
        ]}, 201)["id"]
        self.a.call("PUT", f"/inventories/{inventory}/view-preferences", {"expected_revision": 0, "preferences": {
            "version": 1, "sort": None, "hiddenFieldIds": [], "wrapText": True, "attachmentPreviews": False,
            "columnWidths": {},
        }})
        result = self.a.bind()
        self.assertEqual((result.outcome, result.uploaded), ("synchronized", 1))
        self.assertEqual(self.a.sql("SELECT count(*) FROM sync_marks"), [(0,)])
        sent = [json.loads(payload) for (payload,) in self.a.sql("SELECT payload FROM sync_operations")]
        self.assertEqual(sent, [], "answered operations are dropped after the confirmation")

        result = self.b.bind()
        self.assertEqual((result.outcome, result.downloaded), ("synchronized", 1))
        self.assert_converged()
        self.assertEqual(
            self.b.call("GET", f"/inventories/{inventory}/items")[0]["id"], item,
        )
        self.assertEqual((self.b.paths.attachments / f"{staged}.blob").read_bytes(), b"original bytes")
        self.assertEqual(self.b.sql("SELECT count(*) FROM inventory_views"), [(0,)])
        self.assertEqual(self.b.sql("SELECT count(*) FROM sync_marks"), [(0,)])
        # Both devices are bound with their own sequence state.
        self.assertEqual((self.a.binding().last_sequence, self.b.binding().last_sequence), (1, 0))

    def test_data_on_both_sides_is_refused_without_a_change(self) -> None:
        self.inventory(self.a)
        self.a.bind()
        self.inventory(self.b, "Other")
        with self.assertRaises(FirstBindingRefused) as refused:
            self.b.bind()
        self.assertEqual(refused.exception.code, "data-on-both-sides")
        self.assertIsNone(self.b.binding())
        self.assertEqual(self.b.run().outcome, "unbound")

    # Changes

    def test_concurrent_edits_merge_and_a_conflicting_member_becomes_a_stored_case(self) -> None:
        inventory, text_field, files = self.bind_both()
        item = self.a.call("POST", f"/inventories/{inventory}/items", {"values": [{"field_id": text_field, "value": "x"}]}, 201)["id"]
        self.a.run()
        self.b.run()
        other = self.b.call("POST", f"/inventories/{inventory}/fields", {"name": "Note", "field_type": "text"}, 201)["id"]
        self.b.run()
        self.a.run()
        # Different members of the same inventory merge; the same cell is a content case.
        self.a.call("PATCH", f"/inventories/{inventory}", {"description": "from a", "expected_revision": 5})
        b_revision = self.b.call("GET", f"/inventories/{inventory}")["configuration_revision"]
        self.b.call("PATCH", f"/inventories/{inventory}", {"name": "Renamed", "expected_revision": b_revision})
        self.a.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "a"},
        ]})
        self.b.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "b"}, {"field_id": other, "value": "note"},
        ]})
        self.assertEqual(self.a.run().outcome, "synchronized")
        result = self.b.run()
        self.assertEqual((result.outcome, result.cases), ("synchronized", 1))
        self.a.run()
        self.assert_converged()
        shown = self.a.call("GET", f"/inventories/{inventory}")
        self.assertEqual((shown["name"], shown["description"]), ("Renamed", "from a"))
        values = {value["field_id"]: value["value"] for value in self.b.call("GET", f"/inventories/{inventory}/items/{item}")["values"]}
        self.assertEqual(values, {text_field: "a", other: "note"})
        cases = self.b.cases()
        self.assertEqual([(case["kind"], case["status"]) for case in cases], [("content", "open")])
        self.assertEqual(cases[0]["members"][0]["proposed"], "b")
        self.assertEqual(self.a.cases(), cases)

    def test_moves_of_different_rows_merge_and_only_moved_keys_change(self) -> None:
        inventory, text_field, _files = self.bind_both()
        rows = [self.a.call("POST", f"/inventories/{inventory}/items", {"values": [{"field_id": text_field, "value": str(n)}]}, 201)["id"]
                for n in range(4)]
        self.a.run()
        self.b.run()
        order = [row["id"] for row in self.a.call("GET", f"/inventories/{inventory}/items")]
        configuration = self.a.call("GET", f"/inventories/{inventory}/configuration")["inventory"]["configuration_revision"]
        moved_a = [order[1], order[0], *order[2:]]
        self.a.call("PATCH", f"/inventories/{inventory}/items", {
            "expected_configuration_revision": configuration, "items": [],
            "order": [{"item_id": row, "expected_revision": 1} for row in moved_a],
        })
        moved_b = [*order[:2], order[3], order[2]]
        configuration = self.b.call("GET", f"/inventories/{inventory}/configuration")["inventory"]["configuration_revision"]
        self.b.call("PATCH", f"/inventories/{inventory}/items", {
            "expected_configuration_revision": configuration, "items": [],
            "order": [{"item_id": row, "expected_revision": 1} for row in moved_b],
        })
        self.a.run()
        self.b.run()
        self.a.run()
        self.assert_converged()
        expected = [order[1], order[0], order[3], order[2]]
        for device in (self.a, self.b):
            self.assertEqual([row["id"] for row in device.call("GET", f"/inventories/{inventory}/items")], expected)
        self.assertEqual(self.a.cases(), [])
        self.assertEqual(len(rows), 4)

    def test_remote_changes_of_several_rows_of_one_container_apply_in_one_transaction(self) -> None:
        inventory, text_field, _files = self.bind_both()
        items = [
            self.a.call("POST", f"/inventories/{inventory}/items", {"values": [{"field_id": text_field, "value": str(n)}]}, 201)["id"]
            for n in range(3)
        ]
        self.a.run()
        self.b.run()
        # Rows not at position 0 are rewritten by the apply; the upsert must not trip the order trigger.
        for item in items:
            self.b.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
                {"field_id": text_field, "value": f"changed {item}"},
            ]})
        self.b.run()
        self.assertEqual(self.a.run().outcome, "synchronized")
        self.assert_converged()
        positions = self.a.sql("SELECT id, position FROM inventory_items WHERE deleted_at IS NULL ORDER BY position")
        self.assertEqual([row[0] for row in positions], list(reversed(items)))

    def test_parent_deletion_with_an_offline_child_edit_is_a_deletion_case(self) -> None:
        inventory, text_field, _files = self.bind_both()
        item = self.a.call("POST", f"/inventories/{inventory}/items", {"values": [{"field_id": text_field, "value": "x"}]}, 201)["id"]
        self.a.run()
        self.b.run()
        self.a.call("DELETE", f"/inventories/{inventory}", status=204)
        self.b.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "offline"},
        ]})
        self.a.run()
        result = self.b.run()
        self.assertEqual((result.outcome, result.cases), ("synchronized", 1))
        self.a.run()
        self.assert_converged()
        self.assertEqual([case["kind"] for case in self.b.cases()], ["deletion"])
        self.assertEqual(self.b.call("GET", "/inventories"), [])

    def test_number_collision_is_a_number_case(self) -> None:
        inventory, _text, _files = self.bind_both()
        self.a.call("POST", f"/inventories/{inventory}/fields", {"name": "No", "field_type": "id"}, 201)
        self.a.run()
        self.b.run()
        first = self.a.call("POST", f"/inventories/{inventory}/items", {}, 201)["id"]
        second = self.b.call("POST", f"/inventories/{inventory}/items", {}, 201)["id"]
        self.a.run()
        result = self.b.run()
        self.assertEqual((result.outcome, result.cases), ("synchronized", 1))
        self.a.run()
        self.assert_converged()
        case = self.b.cases()[0]
        self.assertEqual(case["kind"], "number")
        self.assertEqual(case["object"]["id"], second)
        self.assertNotEqual(first, second)

    def test_file_conflict_keeps_the_alternative_original_locally_and_in_backups(self) -> None:
        inventory, text_field, files = self.bind_both()
        item = self.a.call("POST", f"/inventories/{inventory}/items", {"values": [{"field_id": text_field, "value": "x"}]}, 201)["id"]
        self.a.run()
        self.b.run()
        mine = self.a.upload(inventory, files, b"from a")
        self.a.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "x"}, {"field_id": files, "value": [mine]},
        ]})
        theirs = self.b.upload(inventory, files, b"from b")
        self.b.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "x"}, {"field_id": files, "value": [theirs]},
        ]})
        self.a.run()
        result = self.b.run()
        self.assertEqual(result.cases, 1)
        self.a.run()
        self.assert_converged()
        case = self.a.cases()[0]
        self.assertEqual(case["files"], [hashlib.sha256(b"from b").hexdigest()])
        # Device A never had B's file: it downloaded it, protects it and backs it up.
        self.assertEqual(self.a.sql("SELECT attachment_id, holder_kind FROM sync_protected_originals"), [(theirs, "case")])
        self.assertEqual((self.a.paths.attachments / f"{theirs}.blob").read_bytes(), b"from b")
        self.a.originals.cleanup(now=datetime.now(UTC).timestamp() + 7 * 86400)
        self.assertTrue((self.a.paths.attachments / f"{theirs}.blob").exists())
        backup = self.a.call("POST", "/backups", {}, 201)
        archive = self.a.paths.backups / backup["filename"]
        with zipfile.ZipFile(archive) as zipped:
            self.assertIn(f"attachments/{theirs}.blob", zipped.namelist())

    def test_idle_runs_move_no_data_and_a_change_sends_only_its_object(self) -> None:
        inventory, text_field, _files = self.bind_both()
        rows = [self.a.call("POST", f"/inventories/{inventory}/items", {"values": [{"field_id": text_field, "value": str(n)}]}, 201)["id"]
                for n in range(5)]
        self.a.run()
        self.b.run()
        self.a.transport.log.clear()
        self.a.run()
        self.assertEqual([entry[1] for entry in self.a.transport.log], ["/api/v1/sync/hello", "/api/v1/sync/feed", "/api/v1/sync/confirm"])
        self.a.call("PATCH", f"/inventories/{inventory}/items/{rows[2]}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "changed"},
        ]})
        settings = self.a.call("GET", "/application-settings")
        self.a.call("PATCH", "/application-settings", {"expected_revision": settings["revision"], "preferences": {"theme": "dark"}})
        with mock.patch.object(self.a.transport, "request", wraps=self.a.transport.request) as sent:
            self.a.run()
        batches = [json.loads(call.kwargs["body"])["payload"] for call in sent.call_args_list if "operations" in call.args[1]]
        self.assertEqual([[doc["id"] for doc in batch["changes"]] for batch in batches], [[rows[2]]])

    # Unchanged marks

    def row_with_file(self) -> tuple[str, str, str, str, str]:
        """A synchronized row with the text ``base`` and one original; returns inventory, text field,
        attachment field, item and attachment IDs."""
        inventory, text_field, files = self.bind_both()
        staged = self.a.upload(inventory, files, b"original bytes")
        item = self.a.call("POST", f"/inventories/{inventory}/items", {"values": [
            {"field_id": text_field, "value": "base"}, {"field_id": files, "value": [staged]},
        ]}, 201)["id"]
        self.a.run()
        self.b.run()
        self.assert_converged()
        return inventory, text_field, files, item, staged

    def row(self, device: Device, inventory: str, item: str) -> tuple[int, dict[str, object]]:
        """The row's revision and values by field ID, as the device's API shows them."""
        shown = device.call("GET", f"/inventories/{inventory}/items/{item}")
        return shown["revision"], {value["field_id"]: value["value"] for value in shown["values"]}

    def item(self, device: Device, inventory: str, field: str, value: str) -> str:
        return device.call("POST", f"/inventories/{inventory}/items", {"values": [{"field_id": field, "value": value}]}, 201)["id"]

    def save(self, device: Device, inventory: str, item: str, values: dict[str, object]) -> None:
        """Save the row as an editor does: every value the device shows, with ``values`` replacing some
        (``None`` removes one)."""
        revision, shown = self.row(device, inventory, item)
        device.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": revision, "values": [
            {"field_id": field_id, "value": value} for field_id, value in {**shown, **values}.items()
            if value is not None
        ]})

    def remove(self, device: Device, inventory: str, item: str) -> None:
        revision, _ = self.row(device, inventory, item)
        device.call("DELETE", f"/inventories/{inventory}/items/{item}", {"expected_revision": revision}, 204)

    def assert_settled(self) -> None:
        """Both devices show the server's state and have nothing left to send."""
        self.assert_converged()
        for device in (self.a, self.b):
            self.assertEqual(device.sql("SELECT kind, object_id FROM sync_marks"), [], device.paired.device.name)
            self.assertEqual(device.sql("SELECT object_id FROM sync_base WHERE prior_document IS NOT NULL"), [])

    def test_a_save_without_changes_does_not_hide_a_remote_edit(self) -> None:
        inventory, text_field, files, item, staged = self.row_with_file()
        note = self.a.call("POST", f"/inventories/{inventory}/fields", {"name": "Note", "field_type": "text"}, 201)["id"]
        self.a.run()
        self.b.run()
        self.save(self.b, inventory, item, {})
        self.assertIn(("item", item), self.b.sql("SELECT kind, object_id FROM sync_marks"))
        revision, _ = self.row(self.b, inventory, item)
        self.save(self.a, inventory, item, {text_field: "from a"})
        self.a.run()
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assert_settled()
        advanced, shown = self.row(self.b, inventory, item)
        self.assertEqual((shown[text_field], shown[files]), ("from a", [staged]))
        self.assertGreater(advanced, revision, "an open editor gets the revision conflict")
        # The next edit is based on what B shows, so it cannot take the remote value back.
        self.save(self.b, inventory, item, {note: "from b"})
        self.b.run()
        self.a.run()
        self.assert_settled()
        for device in (self.a, self.b):
            _, shown = self.row(device, inventory, item)
            self.assertEqual((shown[text_field], shown[note]), ("from a", "from b"))
            self.assertEqual(device.cases(), [])

    def test_a_reverted_local_edit_does_not_hide_a_remote_deletion(self) -> None:
        inventory, text_field, _files, item, staged = self.row_with_file()
        self.save(self.b, inventory, item, {text_field: "changed"})
        self.save(self.b, inventory, item, {text_field: "base"})
        self.remove(self.a, inventory, item)
        self.a.run()
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assert_settled()
        self.assertEqual(self.b.call("GET", f"/inventories/{inventory}/items"), [])
        self.assertEqual(self.b.sql("SELECT id FROM inventory_attachments WHERE deleted_at IS NULL"), [])
        self.assertEqual(self.b.cases(), [])

    def test_an_edited_row_deleted_remotely_leaves_no_live_attachment(self) -> None:
        inventory, text_field, _files, item, staged = self.row_with_file()
        self.save(self.b, inventory, item, {text_field: "from b"})
        self.assertIn(("attachment", staged), self.b.sql("SELECT kind, object_id FROM sync_marks"))
        self.remove(self.a, inventory, item)
        self.a.run()
        result = self.b.run()
        self.assertEqual((result.outcome, result.cases), ("synchronized", 1))
        self.a.run()
        self.assert_settled()
        self.assertEqual([case["kind"] for case in self.b.cases()], ["deletion"])
        self.assertEqual(self.b.sql("SELECT id FROM inventory_attachments WHERE deleted_at IS NULL"), [])

    def test_an_attachment_removed_remotely_is_removed_from_a_row_edited_here(self) -> None:
        inventory, text_field, files, item, _staged = self.row_with_file()
        self.save(self.b, inventory, item, {text_field: "from b"})
        self.save(self.a, inventory, item, {files: None})
        self.a.run()
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.a.run()
        self.assert_settled()
        self.assertEqual(self.b.sql("SELECT id FROM inventory_attachments WHERE deleted_at IS NULL"), [])
        for device in (self.a, self.b):
            _, shown = self.row(device, inventory, item)
            self.assertEqual((shown[text_field], shown.get(files)), ("from b", None))
            self.assertEqual(device.cases(), [])

    def rename(self, device: Device, inventory: str, name: str) -> None:
        revision = device.call("GET", f"/inventories/{inventory}")["configuration_revision"]
        device.call("PATCH", f"/inventories/{inventory}", {"name": name, "expected_revision": revision})

    def test_an_inventory_renamed_back_here_follows_the_remote_name(self) -> None:
        inventory, _text, _files = self.bind_both()
        self.rename(self.b, inventory, "Other")
        self.rename(self.b, inventory, "Tools")
        revision = self.b.call("GET", f"/inventories/{inventory}")["configuration_revision"]
        self.rename(self.a, inventory, "Workshop")
        self.a.run()
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assert_settled()
        shown = self.b.call("GET", f"/inventories/{inventory}")
        self.assertEqual(shown["name"], "Workshop")
        self.assertGreater(shown["configuration_revision"], revision)

    def test_an_abort_with_an_unchanged_mark_converges_in_the_next_run(self) -> None:
        inventory, text_field, _files, item, _staged = self.row_with_file()
        for step in ("persisted", "apply"):
            with self.subTest(step=step):
                self.save(self.b, inventory, item, {})
                # A real change beside it, so that a batch is persisted.
                self.rename(self.b, inventory, f"Name {step}")
                before = self.row(self.b, inventory, item)
                self.save(self.a, inventory, item, {text_field: f"value {step}"})
                self.a.run()

                def crash(at: str, step=step) -> None:
                    if at == step:
                        raise Crash(at)

                with self.assertRaises(Crash):
                    self.b.run(crash)
                # The mark and the row change together or not at all.
                self.assertEqual(self.row(self.b, inventory, item), before)
                self.assertIn(("item", item), self.b.sql("SELECT kind, object_id FROM sync_marks"))
                self.assertEqual(self.b.run().outcome, "synchronized")
                self.a.run()
                self.assert_settled()
                self.assertEqual(self.row(self.b, inventory, item)[1][text_field], f"value {step}")

    # Withheld deletions

    def withheld_deletion(self) -> tuple[str, str, str, str]:
        """B deletes a row and loses its original, A's edit of the row reaches the server first;
        returns inventory, text field, item and attachment IDs."""
        inventory, text_field, _files, item, staged = self.row_with_file()
        self.save(self.a, inventory, item, {text_field: "from a"})
        self.a.run()
        self.remove(self.b, inventory, item)
        self.b.originals.cleanup()
        self.assertFalse((self.b.paths.attachments / f"{staged}.blob").exists())
        return inventory, text_field, item, staged

    def assert_restored(self, inventory: str, text_field: str, item: str, staged: str) -> None:
        self.a.run()
        self.assert_settled()
        self.assertEqual([case["kind"] for case in self.b.cases()], ["deletion"])
        self.assertEqual(self.row(self.b, inventory, item)[1][text_field], "from a")
        self.assertEqual(self.b.sql("SELECT id FROM inventory_attachments WHERE deleted_at IS NULL"), [(staged,)])
        self.assertEqual((self.b.paths.attachments / f"{staged}.blob").read_bytes(), b"original bytes")
        self.b.originals.cleanup(now=datetime.now(UTC).timestamp() + 7 * 86400)
        self.assertTrue((self.b.paths.attachments / f"{staged}.blob").exists())

    def test_a_withheld_row_deletion_brings_the_original_back(self) -> None:
        inventory, text_field, item, staged = self.withheld_deletion()
        result = self.b.run()
        self.assertEqual((result.outcome, result.cases, result.downloaded), ("synchronized", 1, 1))
        self.assert_restored(inventory, text_field, item, staged)

    def test_a_failed_download_of_a_withheld_deletion_writes_nothing_until_the_next_run(self) -> None:
        inventory, text_field, item, staged = self.withheld_deletion()
        self.b.transport.before.append("/files/")
        result = self.b.run()
        self.assertEqual((result.outcome, result.code), ("interrupted", "transport"))
        self.assertEqual(self.b.sql("SELECT id FROM inventory_items WHERE deleted_at IS NULL"), [])
        self.assertEqual(self.b.sql("SELECT id FROM inventory_attachments WHERE deleted_at IS NULL"), [])
        result = self.b.run()
        self.assertEqual((result.outcome, result.downloaded), ("synchronized", 1))
        self.assert_restored(inventory, text_field, item, staged)

    # Batch limits

    def limit_batches(self, device: Device, objects: int) -> list[list[str]]:
        """The handshake announces ``objects`` objects per batch from now on; returns the object IDs of every
        batch the device sends."""
        sent: list[list[str]] = []
        original = device.transport.request

        def limited(method, path, *, headers=None, body=None, limit):
            if path == "/api/v1/sync/operations" and (payload := json.loads(body)["payload"])["type"] == "batch":
                sent.append([change["id"] for change in payload["changes"]])
            response = original(method, path, headers=headers, body=body, limit=limit)
            if path != "/api/v1/sync/hello":
                return response
            answer = json.loads(response.body)
            answer["limits"]["max_batch_objects"] = objects
            return Response(response.status, response.headers, json.dumps(answer).encode())

        device.transport.request = limited
        return sent

    def rows_with_files(self, rows: int, originals: int) -> tuple[str, dict[str, set[str]]]:
        """A synchronized inventory; returns its ID and the attachment IDs of each row."""
        inventory, text_field, files = self.bind_both()
        found: dict[str, set[str]] = {}
        for row in range(rows):
            staged = [self.a.upload(inventory, files, f"{row} {number}".encode()) for number in range(originals)]
            item = self.a.call("POST", f"/inventories/{inventory}/items", {"values": [
                {"field_id": text_field, "value": str(row)}, {"field_id": files, "value": staged},
            ]}, 201)["id"]
            found[item] = set(staged)
        self.a.run()
        self.b.run()
        self.assert_settled()
        return inventory, found

    def test_deleted_rows_are_split_between_batches_only_with_their_attachments(self) -> None:
        inventory, rows = self.rows_with_files(3, 2)
        sent = self.limit_batches(self.b, 4)
        for item in rows:
            self.remove(self.b, inventory, item)
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assertEqual(sorted(map(sorted, sent)), sorted(sorted({item, *staged}) for item, staged in rows.items()))
        self.a.run()
        self.assert_settled()
        self.assertEqual(self.a.call("GET", f"/inventories/{inventory}/items"), [])
        self.assertEqual((self.a.cases(), self.b.cases()), ([], []))

    def test_a_deleted_inventory_is_split_between_batches_with_its_rows_first(self) -> None:
        inventory, rows = self.rows_with_files(3, 2)
        sent = self.limit_batches(self.b, 4)
        self.b.call("DELETE", f"/inventories/{inventory}", status=204)
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assertGreater(len(sent), 3)
        self.assertLessEqual(max(map(len, sent)), 4)
        self.assertIn(inventory, sent[-1])
        for item, staged in rows.items():
            self.assertTrue(any({item, *staged} <= set(batch) for batch in sent))
        self.a.run()
        self.assert_settled()
        self.assertEqual(self.a.call("GET", "/inventories"), [])
        self.assertEqual((self.a.cases(), self.b.cases()), ([], []))

    def test_a_deletion_larger_than_a_batch_is_reported_and_its_parents_wait(self) -> None:
        inventory, rows = self.rows_with_files(1, 3)
        ((item, staged),) = rows.items()
        self.b.call("DELETE", f"/inventories/{inventory}", status=204)
        original = self.b.transport.request
        sent = self.limit_batches(self.b, 3)
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assertEqual(sent, [])
        self.assertEqual(self.b.binding().state, "active")
        reports = self.b.sql("SELECT object_id, problem FROM sync_integrity_reports")
        self.assertEqual(sorted(reports), sorted((object_id, "batch-limit") for object_id in {item, *staged}))
        self.assertIn((inventory,), self.b.sql("SELECT object_id FROM sync_marks"))
        # Nothing is lost: with room for the row the whole deletion goes out, and nothing is reported any more.
        self.b.transport.request = original
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assertEqual(self.b.sql("SELECT object_id, problem FROM sync_integrity_reports"), [])
        self.a.run()
        self.assert_settled()
        self.assertEqual(self.a.call("GET", "/inventories"), [])

    # Deletions of objects the server still needs

    def assert_deletion_case(self, root: str) -> dict:
        """One open case for the deletion of ``root``; both devices are settled and still show the object."""
        self.assertEqual(self.b.binding().state, "active")
        self.a.run()
        self.assert_settled()
        (case,) = self.b.cases()
        self.assertEqual((case["kind"], case["deleted_by"], case["root"]["id"]), ("deletion", "proposed", root))
        self.assertEqual(self.a.cases(), [case])
        self.assertNotIn('"deleted":true', self.server_documents()[root])
        return case

    def decide(self, device: Device, case: dict, choice: str) -> None:
        device.call("POST", f"/sync/cases/{case['id']}/resolution", {
            "case_version": case["version"], "choice": choice, "numbers": {},
        }, 202)
        self.assertEqual(device.run().outcome, "synchronized")
        self.a.run()
        self.b.run()
        self.assert_settled()

    def test_an_inventory_deleted_here_that_got_a_new_row_is_a_deletion_case(self) -> None:
        inventory, text_field, files, _item, staged = self.row_with_file()
        self.b.call("DELETE", f"/inventories/{inventory}", status=204)
        self.b.originals.cleanup()
        new = self.a.upload(inventory, files, b"new bytes")
        added = self.a.call("POST", f"/inventories/{inventory}/items", {"values": [
            {"field_id": text_field, "value": "new"}, {"field_id": files, "value": [new]},
        ]}, 201)["id"]
        self.a.run()
        self.assertEqual(self.b.run().outcome, "synchronized")
        case = self.assert_deletion_case(inventory)
        self.assertIn(added, {unit["object"]["id"] for unit in case["confirmed"]})
        self.assertEqual(len(self.b.call("GET", f"/inventories/{inventory}/items")), 2)
        for attachment, content in ((staged, b"original bytes"), (new, b"new bytes")):
            self.assertEqual((self.b.paths.attachments / f"{attachment}.blob").read_bytes(), content)
        self.decide(self.b, case, "proposed")
        self.assertEqual((self.a.call("GET", "/inventories"), self.b.call("GET", "/inventories")), ([], []))

    def delete_field(self, device: Device, inventory: str, field: str) -> None:
        revision = device.call("GET", f"/inventories/{inventory}")["configuration_revision"]
        device.call("DELETE", f"/inventories/{inventory}/fields/{field}", {"expected_revision": revision}, 204)

    def test_a_field_deleted_here_that_got_a_new_value_is_a_deletion_case(self) -> None:
        inventory, _text, _files, item, _staged = self.row_with_file()
        note = self.a.call("POST", f"/inventories/{inventory}/fields", {"name": "Note", "field_type": "text"}, 201)["id"]
        self.a.run()
        self.b.run()
        self.delete_field(self.b, inventory, note)
        self.save(self.a, inventory, item, {note: "from a"})
        self.a.run()
        self.assertEqual(self.b.run().outcome, "synchronized")
        case = self.assert_deletion_case(note)
        self.assertEqual(self.row(self.b, inventory, item)[1][note], "from a")
        self.decide(self.b, case, "proposed")
        self.assertNotIn(note, self.row(self.a, inventory, item)[1])

    def test_a_group_deleted_here_that_got_an_inventory_is_a_deletion_case(self) -> None:
        inventory, _text, _files = self.bind_both()
        group = self.a.call("POST", "/inventory-groups", {"name": "Home"}, 201)["id"]
        self.a.run()
        self.b.run()
        self.b.call("DELETE", f"/inventory-groups/{group}", status=204)
        revision = self.a.call("GET", f"/inventories/{inventory}")["configuration_revision"]
        self.a.call("PATCH", f"/inventories/{inventory}", {"group_id": group, "expected_revision": revision})
        self.a.run()
        self.assertEqual(self.b.run().outcome, "synchronized")
        case = self.assert_deletion_case(group)
        self.assertEqual(self.b.call("GET", f"/inventories/{inventory}")["group_id"], group)
        self.decide(self.b, case, "proposed")
        self.assertIsNone(self.a.call("GET", f"/inventories/{inventory}")["group_id"])

    def test_a_field_deleted_with_a_row_that_was_edited_elsewhere_returns_with_the_row(self) -> None:
        inventory, text_field, _files, item, _staged = self.row_with_file()
        note = self.a.call("POST", f"/inventories/{inventory}/fields", {"name": "Note", "field_type": "text"}, 201)["id"]
        self.save(self.a, inventory, item, {note: "kept"})
        self.a.run()
        self.b.run()
        self.remove(self.b, inventory, item)
        self.delete_field(self.b, inventory, note)
        self.save(self.a, inventory, item, {text_field: "from a"})
        self.a.run()
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assert_deletion_case(item)
        _, shown = self.row(self.b, inventory, item)
        self.assertEqual((shown[text_field], shown[note]), ("from a", "kept"))

    def test_a_group_deleted_with_an_inventory_that_was_edited_elsewhere_returns_with_it(self) -> None:
        inventory, _text, _files = self.bind_both()
        group = self.a.call("POST", "/inventory-groups", {"name": "Home"}, 201)["id"]
        revision = self.a.call("GET", f"/inventories/{inventory}")["configuration_revision"]
        self.a.call("PATCH", f"/inventories/{inventory}", {"group_id": group, "expected_revision": revision})
        self.a.run()
        self.b.run()
        self.b.call("DELETE", f"/inventories/{inventory}", status=204)
        self.b.call("DELETE", f"/inventory-groups/{group}", status=204)
        self.rename(self.a, inventory, "Workshop")
        self.a.run()
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assert_deletion_case(inventory)
        shown = self.b.call("GET", f"/inventories/{inventory}")
        self.assertEqual((shown["name"], shown["group_id"]), ("Workshop", group))

    def test_a_large_inventory_deletion_returns_with_a_row_edited_elsewhere(self) -> None:
        inventory, rows = self.rows_with_files(3, 2)
        ((text_field,),) = self.a.sql("SELECT id FROM inventory_fields WHERE name = 'Name'")
        for item in rows:
            with self.subTest(item=list(rows).index(item)):
                self.save(self.a, inventory, item, {text_field: "from a"})
                self.a.run()
                sent = self.limit_batches(self.b, 4)
                self.b.call("DELETE", f"/inventories/{inventory}", status=204)
                self.b.originals.cleanup()
                self.assertEqual(self.b.run().outcome, "synchronized")
                self.assertEqual([set(batch) for batch in sent], [{item, *rows[item]}], "the edited row goes first")
                self.a.run()
                self.assert_settled()
                case = next(case for case in self.b.cases() if case["status"] == "open")
                self.assertEqual((case["kind"], case["root"]["id"]), ("deletion", item))
                self.assertEqual(len(self.b.call("GET", f"/inventories/{inventory}/items")), 3)
                for staged in set().union(*rows.values()):
                    self.assertTrue((self.b.paths.attachments / f"{staged}.blob").exists())
                self.decide(self.b, case, "confirmed")

    def test_a_missing_file_is_not_reported_after_the_row_gave_it_up(self) -> None:
        inventory, _text_field, files, item, staged = self.row_with_file()
        new = self.b.upload(inventory, files, b"new")
        (self.b.paths.attachments / f"{new}.blob").unlink()
        self.save(self.b, inventory, item, {files: [staged, new]})
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assertEqual(self.b.sql("SELECT object_id, problem FROM sync_integrity_reports"), [(new, "original-missing")])
        self.save(self.b, inventory, item, {files: [staged]})
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assertEqual(self.b.sql("SELECT object_id, problem FROM sync_integrity_reports"), [])
        self.a.run()
        self.assert_settled()

    def test_a_field_deletion_waits_for_a_row_that_is_held_back(self) -> None:
        inventory, text_field, files, item, staged = self.row_with_file()
        new = self.b.upload(inventory, files, b"new")
        original = self.b.paths.attachments / f"{new}.blob"
        content = original.read_bytes()
        original.unlink()
        self.save(self.b, inventory, item, {files: [staged, new]})
        self.delete_field(self.b, inventory, text_field)
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assertEqual(self.b.sql("SELECT object_id, problem FROM sync_integrity_reports"), [(new, "original-missing")])
        self.assertEqual(self.b.sql("SELECT object_id FROM sync_marks WHERE kind = 'field'"), [(text_field,)])
        self.assertNotIn('"deleted":true', self.server_documents()[text_field])
        original.write_bytes(content)
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assertEqual(self.b.sql("SELECT object_id, problem FROM sync_integrity_reports"), [])
        self.a.run()
        self.assert_settled()
        self.assertIn('"deleted":true', self.server_documents()[text_field])
        self.assertEqual(self.b.cases(), [])

    def test_an_attachment_the_server_withheld_can_be_deleted_afterwards(self) -> None:
        inventory, _text, files, item, _staged = self.row_with_file()
        self.save(self.a, inventory, item, {files: [self.a.upload(inventory, files, b"from a")]})
        self.save(self.b, inventory, item, {files: [self.b.upload(inventory, files, b"from b")]})
        self.a.run()
        original = self.b.transport.request

        def removed_meanwhile(method, path, **arguments):
            response = original(method, path, **arguments)
            if path == "/api/v1/sync/operations" and json.loads(response.body).get("status") == "ok":
                self.b.transport.request = original
                # Before the answer is stored, the user removes the attachment the server just withheld.
                self.save(self.b, inventory, item, {files: None})
            return response

        self.b.transport.request = removed_meanwhile
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.a.run()
        self.assert_settled()

    def interrupt_after_answer(self, device: Device) -> None:
        """The device's next run ends right after a batch was answered, before it reads the feed again."""
        original = device.transport.request
        answered: list[str] = []

        def interrupted(method, path, **arguments):
            if path.startswith("/api/v1/sync/feed") and answered:
                device.transport.request = original
                raise TransportError("request not sent")
            response = original(method, path, **arguments)
            if path == "/api/v1/sync/operations" and json.loads(response.body).get("status") == "ok":
                answered.append(path)
            return response

        device.transport.request = interrupted
        self.assertEqual(device.run().outcome, "interrupted")

    def test_an_edit_after_an_interrupted_run_does_not_conflict_with_the_own_value(self) -> None:
        inventory, text_field, _files, item, _staged = self.row_with_file()
        self.save(self.b, inventory, item, {text_field: "first"})
        self.interrupt_after_answer(self.b)
        self.save(self.b, inventory, item, {text_field: "second"})
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.a.run()
        self.assert_settled()
        self.assertEqual(self.b.cases(), [])
        self.assertEqual(self.row(self.a, inventory, item)[1][text_field], "second")

    def test_an_edit_of_a_withheld_row_after_an_interrupted_run_is_a_case_again(self) -> None:
        inventory, text_field, _files = self.bind_both()
        self.a.call("DELETE", f"/inventories/{inventory}", status=204)
        self.a.run()
        # Both are edited here too, so they stay visible until the server's answer is worked in.
        self.rename(self.b, inventory, "Renamed")
        revision = self.b.call("GET", f"/inventories/{inventory}")["configuration_revision"]
        self.b.call("PATCH", f"/inventories/{inventory}/fields/{text_field}", {"name": "Title", "expected_revision": revision})
        item = self.b.call("POST", f"/inventories/{inventory}/items", {"values": [
            {"field_id": text_field, "value": "first"},
        ]}, 201)["id"]
        self.interrupt_after_answer(self.b)
        self.save(self.b, inventory, item, {text_field: "second"})
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.a.run()
        self.assert_settled()
        self.assertEqual({case["kind"] for case in self.b.cases()}, {"deletion"})
        self.assertTrue(any('"second"' in json.dumps(case) for case in self.b.cases()))

    # New objects that need something deleted elsewhere

    def assert_kept_as_alternative(self, root: str) -> dict:
        """Every device runs on, is settled and holds one open case for ``root``, deleted elsewhere."""
        for device in (self.b, self.a, self.b):
            self.assertEqual(device.run().outcome, "synchronized", device.paired.device.name)
        self.assert_settled()
        (case,) = self.b.cases()
        self.assertEqual((case["kind"], case["deleted_by"], case["root"]["id"]), ("deletion", "confirmed", root))
        self.assertEqual(self.a.cases(), [case])
        return case

    def test_a_new_row_loses_only_its_value_in_a_field_deleted_elsewhere(self) -> None:
        inventory, text_field, _files = self.bind_both()
        note = self.a.call("POST", f"/inventories/{inventory}/fields", {"name": "Note", "field_type": "text"}, 201)["id"]
        self.a.run()
        self.b.run()
        self.delete_field(self.a, inventory, text_field)
        self.a.run()
        item = self.b.call("POST", f"/inventories/{inventory}/items", {"values": [
            {"field_id": text_field, "value": "alternative"}, {"field_id": note, "value": "kept"},
        ]}, 201)["id"]
        case = self.assert_kept_as_alternative(text_field)
        self.assertEqual(self.row(self.a, inventory, item)[1], {note: "kept"})
        self.assertEqual(case["withheld"], [
            {"object": {"kind": "item", "id": item}, "path": ["cells", text_field], "proposed": "alternative"},
        ])
        self.decide(self.b, case, "proposed")
        self.assertEqual(self.row(self.a, inventory, item)[1], {text_field: "alternative", note: "kept"})

    def test_a_new_inventory_loses_only_its_group_deleted_elsewhere(self) -> None:
        self.bind_both()
        group = self.a.call("POST", "/inventory-groups", {"name": "Home"}, 201)["id"]
        self.a.run()
        self.b.run()
        self.a.call("DELETE", f"/inventory-groups/{group}", status=204)
        self.a.run()
        inventory = self.b.call("POST", "/inventories", {"name": "Lamps", "group_id": group}, 201)["id"]
        self.assert_kept_as_alternative(group)
        self.assertIsNone(self.a.call("GET", f"/inventories/{inventory}")["group_id"])

    def test_a_new_select_field_is_withheld_with_its_options(self) -> None:
        inventory, _text, _files = self.bind_both()
        self.a.call("DELETE", f"/inventories/{inventory}", status=204)
        self.a.run()
        # Without room for everything the options still travel with their field.
        sent = self.limit_batches(self.b, 6)
        revision = self.b.call("GET", f"/inventories/{inventory}")["configuration_revision"]
        for name in ("State", "Colour"):
            field = self.b.call("POST", f"/inventories/{inventory}/fields", {
                "name": name, "field_type": "select", "options": [{"name": "x"}, {"name": "y"}], "expected_revision": revision,
            }, 201)
            revision = self.b.call("GET", f"/inventories/{inventory}")["configuration_revision"]
            self.assertEqual(len(field["options"]), 2)
        for device in (self.b, self.a, self.b):
            self.assertEqual(device.run().outcome, "synchronized", device.paired.device.name)
        self.assert_settled()
        self.assertEqual([len(batch) for batch in sent], [3, 3])
        self.assertEqual([sorted(unit["object"]["kind"] for unit in case["withheld"]) for case in self.a.cases()], [["field", "option", "option"]] * 2)

    def test_a_new_object_in_an_inventory_deleted_before_its_answer_arrived_is_kept_as_alternative(self) -> None:
        self.bind_both()
        for renamed in (False, True):
            with self.subTest(renamed=renamed):
                known = len(self.a.cases())
                inventory, text_field, _files = self.inventory(self.a, f"New {renamed}")
                self.a.transport.lose.append("/sync/operations")
                self.assertEqual(self.a.run().outcome, "interrupted")
                self.b.run()
                self.b.call("DELETE", f"/inventories/{inventory}", status=204)
                self.b.run()
                # A never saw the inventory confirmed: with the answer it reads that it is deleted.
                if renamed:
                    self.rename(self.a, inventory, "Renamed")
                note = self.a.call("POST", f"/inventories/{inventory}/fields", {"name": "Note", "field_type": "text"}, 201)["id"]
                item = self.item(self.a, inventory, text_field, "kept")
                original = self.a.transport.request
                # Room for one change with the prior documents it depends on.
                sent = self.limit_batches(self.a, 3)
                for device in (self.a, self.b, self.a):
                    self.assertEqual(device.run().outcome, "synchronized", device.paired.device.name)
                self.a.transport.request = original
                self.assertLessEqual({(note,), (item,)}, set(map(tuple, sent)))
                self.assert_settled()
                self.assertEqual(self.a.cases(), self.b.cases())
                cases = [case for case in self.a.cases() if inventory in json.dumps(case)]
                self.assertEqual(len(cases), len(self.a.cases()) - known)
                self.assertEqual({(case["kind"], case["deleted_by"]) for case in cases}, {("deletion", "confirmed")})
                self.assertLessEqual({note, item}, {unit["object"]["id"] for case in cases for unit in case["withheld"]})

    def test_an_inventory_moved_out_of_a_group_deleted_with_it_keeps_the_group_when_the_new_one_is_gone(self) -> None:
        inventory, _text, _files = self.bind_both()
        old, new = (self.a.call("POST", "/inventory-groups", {"name": name}, 201)["id"] for name in ("Old", "New"))

        def move(device: Device, group: str) -> None:
            revision = device.call("GET", f"/inventories/{inventory}")["configuration_revision"]
            device.call("PATCH", f"/inventories/{inventory}", {"group_id": group, "expected_revision": revision})

        move(self.a, old)
        self.a.run()
        self.b.run()
        self.a.call("DELETE", f"/inventory-groups/{new}", status=204)
        self.a.run()
        move(self.b, new)
        self.b.call("DELETE", f"/inventory-groups/{old}", status=204)
        for device in (self.b, self.a, self.b):
            self.assertEqual(device.run().outcome, "synchronized", device.paired.device.name)
        self.assert_settled()
        self.assertEqual({(case["deleted_by"], case["root"]["id"]) for case in self.a.cases()}, {("proposed", old), ("confirmed", new)})
        self.assertEqual(self.a.call("GET", f"/inventories/{inventory}")["group_id"], old)

    # Ambiguous commits and aborts

    def test_a_lost_answer_is_resolved_by_replay_even_after_another_device_reverted_the_value(self) -> None:
        inventory, _text, _files = self.bind_both()
        self.a.call("PATCH", f"/inventories/{inventory}", {"description": "first", "expected_revision": 3})
        self.a.transport.lose.append("/sync/operations")
        self.assertEqual(self.a.run().outcome, "interrupted")
        self.b.run()
        b_revision = self.b.call("GET", f"/inventories/{inventory}")["configuration_revision"]
        self.b.call("PATCH", f"/inventories/{inventory}", {"description": None, "expected_revision": b_revision})
        self.b.run()
        self.assertEqual(self.a.run().outcome, "synchronized")
        self.b.run()
        self.assert_converged()
        self.assertIsNone(self.a.call("GET", f"/inventories/{inventory}")["description"])
        with self.db.connect() as connection:
            applied = connection.execute(text("SELECT last_sequence FROM sync_devices WHERE device_id = :d"), {"d": self.a.device_id}).scalar_one()
        self.assertEqual(applied, 2)

    def test_an_abort_at_each_engine_step_loses_nothing_and_applies_nothing_twice(self) -> None:
        # Small chunks, so an abort during a transfer leaves a partial file to resume.
        self.enterContext(mock.patch("inventory_local.sync.originals.CHUNK", 1024))
        inventory, text_field, files = self.bind_both()
        for step in ("persisted", "answered", "apply", "download", "upload"):
            with self.subTest(step=step):
                staged = self.a.upload(inventory, files, f"bytes {step}".encode() * 1000)
                item = self.a.call("POST", f"/inventories/{inventory}/items", {"values": [
                    {"field_id": text_field, "value": step}, {"field_id": files, "value": [staged]},
                ]}, 201)["id"]

                def crash(at: str, step=step) -> None:
                    if at == step:
                        raise Crash(at)

                device = self.b if step in ("apply", "download") else self.a
                if device is self.b:
                    self.a.run()
                with self.assertRaises(Crash):
                    device.run(crash)
                self.assertEqual(device.run().outcome, "synchronized")
                self.a.run()
                self.b.run()
                self.assert_converged()
                with self.db.connect() as connection:
                    copies = connection.execute(text(
                        "SELECT count(*) FROM objects WHERE account_id = :a AND id = :i"
                    ), {"a": self.home.id, "i": item}).scalar_one()
                self.assertEqual(copies, 1)
                self.assertEqual(self.a.sql("SELECT count(*) FROM sync_operations WHERE state = 'pending'"), [(0,)])

    # Cursor expiry

    def test_an_expired_cursor_reads_a_snapshot_and_merges_against_the_real_base(self) -> None:
        inventory, text_field, _files = self.bind_both()
        item = self.a.call("POST", f"/inventories/{inventory}/items", {"values": [{"field_id": text_field, "value": "base"}]}, 201)["id"]
        self.a.run()
        self.b.run()
        # B edits offline while A changes another member; the feed is compacted past B's position.
        other = self.a.call("POST", f"/inventories/{inventory}/fields", {"name": "Note", "field_type": "text"}, 201)["id"]
        self.a.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "base"}, {"field_id": other, "value": "from a"},
        ]})
        self.a.run()
        self.b.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "from b"},
        ]})
        sync_compaction.compact_account(self.db, self.home.id, 0, datetime.now(UTC) + timedelta(days=1))
        result = self.b.run()
        self.assertEqual((result.outcome, result.cases), ("synchronized", 0))
        self.a.run()
        self.assert_converged()
        values = {value["field_id"]: value["value"] for value in self.a.call("GET", f"/inventories/{inventory}/items/{item}")["values"]}
        self.assertEqual(values, {text_field: "from b", other: "from a"})

    # Restore, locks and refusals

    def restore(self, device: Device, filename: str) -> None:
        archive = (device.paths.backups / filename).read_bytes()
        prepared = device.call("POST", "/backup-restores", status=201, raw=archive, headers={"content-type": "application/zip"})
        device.call("POST", f"/backup-restores/{prepared['id']}/confirm", {})

    def test_restore_unbinds_keeps_cases_and_a_new_binding_continues_the_sequence(self) -> None:
        empty = self.b.call("POST", "/backups", {}, 201)["filename"]
        inventory, text_field, files = self.bind_both()
        item = self.a.call("POST", f"/inventories/{inventory}/items", {"values": [{"field_id": text_field, "value": "x"}]}, 201)["id"]
        self.a.run()
        self.b.run()
        theirs = self.a.upload(inventory, files, b"alternative")
        self.a.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "a"}, {"field_id": files, "value": [theirs]},
        ]})
        mine = self.b.upload(inventory, files, b"first")
        self.b.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "b"}, {"field_id": files, "value": [mine]},
        ]})
        self.b.run()
        self.a.run()
        self.b.run()
        self.assertEqual([case["kind"] for case in self.a.cases()], ["content"])
        with_case = self.a.call("POST", "/backups", {}, 201)["filename"]
        sequence = self.a.binding().last_sequence
        # Same installation: unbound, local data and stored cases with their originals kept.
        before = {key: value for key, value in self.a.documents().items()}
        self.restore(self.a, with_case)
        self.assertIsNone(self.a.binding())
        self.assertEqual([case["kind"] for case in self.a.cases()], ["content"])
        self.assertEqual(self.a.sql("SELECT holder_kind FROM sync_protected_originals"), [("case",)])
        self.assertEqual(self.a.sql("SELECT count(*) FROM sync_base"), [(0,)])
        self.assertEqual({key: before[key] for key in self.a.documents()}, self.a.documents())
        self.assertEqual(self.a.run().outcome, "unbound")
        with self.assertRaises(FirstBindingRefused):
            self.a.bind()
        # An empty restored installation binds again and continues after the server's sequence.
        self.restore(self.b, empty)
        self.assertIsNone(self.b.binding())
        self.assertEqual(self.b.bind().outcome, "synchronized")
        with self.db.connect() as connection:
            server_sequence = connection.execute(
                text("SELECT last_sequence FROM sync_devices WHERE device_id = :d"), {"d": self.b.device_id},
            ).scalar_one()
        self.assertEqual(self.b.binding().last_sequence, server_sequence)
        self.assertGreater(server_sequence, 0)
        revision = self.b.call("GET", f"/inventories/{inventory}")["configuration_revision"]
        self.b.call("PATCH", f"/inventories/{inventory}", {"description": "again", "expected_revision": revision})
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assertEqual(self.b.binding().last_sequence, server_sequence + 1)
        self.assertGreater(sequence, 0)

    def test_an_update_lock_keeps_local_work_and_capture_going(self) -> None:
        inventory, _text, _files = self.bind_both()
        with mock.patch.object(sync_service, "REQUIRES", ("future.thing",)):
            result = self.a.run()
        self.assertEqual((result.outcome, result.code), ("locked", "client-update-required"))
        self.assertEqual(self.a.binding().missing, ["future.thing"])
        self.a.call("PATCH", f"/inventories/{inventory}", {"description": "local", "expected_revision": 3})
        self.assertEqual(self.a.sql("SELECT kind FROM sync_marks"), [("inventory",)])
        self.assertEqual(self.a.run().outcome, "locked")

    def test_a_document_with_unsupported_requires_locks_without_moving_the_cursor(self) -> None:
        inventory, _text, _files = self.bind_both()
        position = self.b.binding().position
        group = "a0000000-0000-4000-8000-0000000000aa"
        from inventory_server.store import ObjectChange, account_transaction
        with account_transaction(self.db, self.home.id, 1) as transaction:
            transaction.publish([ObjectChange("group", {"kind": "group", "id": group, "name": "g", "requires": ["x-new"]})])
        result = self.b.run()
        self.assertEqual((result.outcome, result.code), ("locked", "unsupported-requires"))
        self.assertEqual(self.b.binding().position, position)
        self.assertEqual(self.b.sql("SELECT count(*) FROM inventory_groups"), [(0,)])
        self.b.call("PATCH", f"/inventories/{inventory}", {"description": "local", "expected_revision": 3})

    def test_a_revoked_device_pauses_with_its_pending_work(self) -> None:
        inventory, _text, _files = self.bind_both()
        self.a.call("PATCH", f"/inventories/{inventory}", {"description": "pending", "expected_revision": 3})
        devices.revoke(self.db, self.home.id, self.a.device_id)
        result = self.a.run()
        self.assertEqual((result.outcome, result.code), ("paused", "unauthorized"))
        self.assertEqual(self.a.sql("SELECT kind FROM sync_marks"), [("inventory",)])

    def test_a_sequence_the_server_does_not_know_pauses_before_anything_is_sent(self) -> None:
        inventory, _text, _files = self.bind_both()
        self.a.call("PATCH", f"/inventories/{inventory}", {"description": "pending", "expected_revision": 3})
        with closing(connect(self.a.paths.database)) as db:
            db.execute("UPDATE sync_binding SET last_sequence = last_sequence + 2")
        self.a.transport.log.clear()
        result = self.a.run()
        self.assertEqual((result.outcome, result.code), ("paused", "sequence-mismatch"))
        self.assertEqual([entry[1] for entry in self.a.transport.log], ["/api/v1/sync/hello"])
        self.assertEqual(self.a.binding().state, "paused")
        self.assertEqual(self.a.run().outcome, "paused")

    def test_runs_do_not_overlap_each_other_or_storage_operations(self) -> None:
        runner = self.a.app.state.sync
        runner.transport = lambda _origin: self.a.transport
        runner.credentials.hold(DeviceCredential(ORIGIN, self.a.device_id, self.home.id, self.a.paired.credential))
        self.inventory(self.a)

        async def scenario():
            bound = await runner.bind()
            runner.runtime._paused = asyncio.get_running_loop().create_future()
            during_restore = await runner.run()
            runner.runtime._paused = None
            runner._lock.acquire()
            during_run = await runner.run()
            runner._lock.release()
            return bound, during_restore, during_run, await runner.run()

        bound, during_restore, during_run, after = asyncio.run(scenario())
        self.assertEqual(bound.outcome, "synchronized")
        self.assertEqual((during_restore.outcome, during_restore.code), ("unavailable", "storage-busy"))
        self.assertEqual((during_run.outcome, during_run.code), ("unavailable", "running"))
        self.assertEqual(after.outcome, "synchronized")


@unittest.skipUnless(shutil.which("openssl"), "openssl is not installed")
class HttpsTransportTest(unittest.TestCase):
    """The HTTPS transport against a real Sync server process with TLS and its own test CA."""

    def setUp(self) -> None:
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.certificate, self.key = make_certificate(folder)
        self.server_root = folder / "server"
        self.environment = {name: value for name, value in os.environ.items() if name != "INVENTORY_DATABASE_URL"}
        process = subprocess.Popen(
            [sys.executable, "-m", "inventory_server.sync", "--data-root", str(self.server_root), "--port", "0",
             "--tls-cert-file", str(self.certificate), "--tls-key-file", str(self.key)],
            cwd=PYTHON, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.environment,
        )

        def stop() -> None:
            process.terminate()
            process.wait(timeout=15)
            process.stdout.close()
            process.stderr.close()

        self.addCleanup(stop)
        with ThreadPoolExecutor(max_workers=1) as threads:
            line = threads.submit(process.stdout.readline).result(timeout=30)
        self.origin = f"https://127.0.0.1:{json.loads(line)['port']}"
        self.assertEqual(self.command("bootstrap", "home").returncode, 0)

    def command(self, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "inventory_server.sync", "--data-root", str(self.server_root), *arguments],
            cwd=PYTHON, capture_output=True, text=True, timeout=60, env=self.environment,
        )

    def device(self, name: str) -> tuple[Path, SyncEngine, CredentialStore]:
        code = self.command("pairing-code", "create", "home").stdout.split(": ", 1)[1].split(" ")[0]
        credentials = CredentialStore()
        credentials.hold(pair_device(self.origin, code, name, self.certificate))
        root = Path(self.enterContext(TemporaryDirectory()))
        local_app(root)
        paths = LocalPaths.for_root(root)
        store = SqliteStore(paths.database)
        transport = HttpsTransport(self.origin, credentials, self.certificate)
        return root, SyncEngine(store, ManagedOriginals(paths.attachments, store), transport, credentials.current().device_id), credentials

    def test_two_devices_synchronize_an_attachment_over_https(self) -> None:
        root_a, engine_a, _ = self.device("Laptop")
        app = local_app(root_a)
        inventory = request(app, "POST", "/api/inventories", headers={**WRITE_HEADERS, "content-type": "application/json"},
                            body=b'{"name": "Tools"}')
        inventory_id = json.loads(inventory[2])["id"]
        field = json.loads(request(app, "POST", f"/api/inventories/{inventory_id}/fields", body=b'{"name": "F", "field_type": "attachment"}',
                                   headers={**WRITE_HEADERS, "content-type": "application/json"})[2])["id"]
        staged = json.loads(request(app, "POST", f"/api/inventories/{inventory_id}/fields/{field}/attachments", body=b"over tls",
                                    headers={**WRITE_HEADERS, "content-type": "application/octet-stream", "x-file-name": "a"})[2])["id"]
        request(app, "POST", f"/api/inventories/{inventory_id}/items", headers={**WRITE_HEADERS, "content-type": "application/json"},
                body=json.dumps({"values": [{"field_id": field, "value": [staged]}]}).encode())
        self.assertEqual(bind_first(engine_a, self.origin).outcome, "synchronized")
        root_b, engine_b, _ = self.device("Phone")
        result = bind_first(engine_b, self.origin)
        self.assertEqual((result.outcome, result.downloaded), ("synchronized", 1))
        self.assertEqual((LocalPaths.for_root(root_b).attachments / f"{staged}.blob").read_bytes(), b"over tls")

    def test_the_credential_goes_only_to_its_origin_and_redirects_are_refused(self) -> None:
        _root, engine, credentials = self.device("Laptop")
        other = HttpsTransport(self.origin.replace("127.0.0.1", "localhost"), credentials, self.certificate)
        with self.assertRaises(CredentialError):
            other.request("GET", "/api/v1/device", limit=1024)
        untrusted = HttpsTransport(self.origin, credentials)
        with self.assertRaises(TransportError):
            untrusted.request("GET", "/api/v1/device", limit=1024)

        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.send_response(307)
                self.send_header("Location", "https://evil.example/")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(self.certificate, self.key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        redirected = f"https://127.0.0.1:{server.server_address[1]}"
        stored = credentials.current()
        credentials.hold(DeviceCredential(redirected, stored.device_id, stored.account_id, stored.credential))
        with self.assertRaises(TransportError):
            HttpsTransport(redirected, credentials, self.certificate).request("POST", "/api/v1/sync/hello", body=b"{}", limit=1024)


class SqliteSyncClientTests(SyncClientTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresSyncClientTests(SyncClientTests, PostgresDatabase, unittest.TestCase):
    pass


if __name__ == "__main__":
    unittest.main()
