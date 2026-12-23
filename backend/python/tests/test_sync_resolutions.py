"""Resolutions of open cases from the Local client: choices, queued operations and every answer,
against the real Sync server app."""

import asyncio
import json
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from unittest import mock

from sqlalchemy import text

from inventory_domain.identity import new_id
from inventory_domain.sync.canonical import canonical_text
from inventory_local.database import connect
from inventory_local.sync.transport import Response
from inventory_server import sync_compaction
from server_dialects import PostgresDatabase, SqliteDatabase, requires_postgresql
from test_sync_client import Device
from test_sync_comparison import ComparisonFixture


class ResolutionTests(ComparisonFixture):
    """Two bound devices that disagree; mixed with a database class."""

    def bound(self) -> tuple[str, str, str]:
        inventory, text_field, files = self.inventory(self.a)
        self.assertEqual(self.a.bind().outcome, "synchronized")
        self.assertEqual(self.b.bind().outcome, "synchronized")
        return inventory, text_field, files

    def cases(self, device: Device) -> list[dict]:
        return device.call("GET", "/sync/cases")

    def case(self, device: Device) -> dict:
        (found,) = [case for case in self.cases(device) if case["status"] == "open"]
        return found

    def choices(self, device: Device, case_id: str) -> dict:
        return device.call("GET", f"/sync/cases/{case_id}/choices")

    def decide(self, device: Device, case_id: str, choice: str, status: int = 202, offered: dict | None = None,
               **changes) -> dict:
        """Decide as the UI does: the choice with the numbers and copy IDs the device offered."""
        offered = offered or self.choices(device, case_id)
        entry = next(entry for entry in offered["choices"] if entry["choice"] == choice)
        body = {"case_version": offered["case_version"], "choice": choice, "numbers": entry["numbers"]}
        if choice == "both":
            body |= {"new_ids": entry["new_ids"], "order_key": entry["order_key"]}
        return device.call("POST", f"/sync/cases/{case_id}/resolution", body | changes, status)

    def values(self, device: Device, inventory: str, item: str) -> dict:
        return {value["field_id"]: value["value"] for value in device.call("GET", f"/inventories/{inventory}/items/{item}")["values"]}

    def operations(self, device: Device) -> list[tuple]:
        return [
            (sequence, json.loads(payload)["type"], state, None if answer is None else json.loads(answer))
            for sequence, payload, state, answer in device.sql("SELECT sequence, payload, state, answer FROM sync_operations ORDER BY sequence")
        ]

    def server_sequence(self, device: Device) -> int:
        with self.db.connect() as connection:
            return connection.execute(
                text("SELECT last_sequence FROM sync_devices WHERE device_id = :d"), {"d": device.device_id},
            ).scalar_one()

    def content_case(self) -> tuple[str, str, str, str]:
        """A row whose text cell A set to "a" and B to "b": B's change waits in an open content case on
        both devices. Returns the inventory, text field, row and case IDs."""
        inventory, text_field, _files = self.bound()
        item = self.item(self.a, inventory, text_field, "x")
        self.a.run()
        self.b.run()
        for device, value in ((self.a, "a"), (self.b, "b")):
            device.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
                {"field_id": text_field, "value": value},
            ]})
        self.a.run()
        self.assertEqual(self.b.run().cases, 1)
        self.a.run()
        case = self.case(self.b)
        self.assertEqual((case["document"]["kind"], case["document"]["object"]["id"]), ("content", item))
        self.assertEqual(self.case(self.a)["id"], case["id"])
        return inventory, text_field, item, case["id"]

    def assert_converged(self) -> None:
        server = self.server_documents()
        for device in (self.a, self.b):
            local = device.documents()
            self.assertEqual({key: local.get(key) for key in server}, server, device.paired.device.name)

    def assert_resolved(self, case_id: str) -> None:
        self.assert_converged()
        for device in (self.a, self.b):
            (case,) = [case for case in self.cases(device) if case["id"] == case_id]
            self.assertEqual(case["status"], "resolved")

    # Choices per kind

    def test_a_content_case_of_a_row_offers_three_choices_and_proposed_takes_the_alternative(self) -> None:
        inventory, text_field, item, case_id = self.content_case()
        offered = self.choices(self.b, case_id)
        self.assertEqual(offered["case_version"], 1)
        self.assertEqual([entry["choice"] for entry in offered["choices"]], ["confirmed", "proposed", "both"])
        self.assertEqual([entry["numbers"] for entry in offered["choices"]], [{}, {}, {}])
        both = offered["choices"][2]
        self.assertEqual(list(both["new_ids"]), [item])
        self.assertNotEqual(both["new_ids"][item], item)
        last = self.b.sql("SELECT last_sequence FROM sync_binding")[0][0]

        shown = self.decide(self.b, case_id, "proposed")
        self.assertEqual(shown["resolution"]["state"], "pending")
        self.assertEqual(self.b.call("GET", "/sync/status")["pending_operations"], 1)
        (operation,) = self.b.sql("SELECT sequence, payload FROM sync_operations WHERE state = 'pending'")
        self.assertEqual(operation[0], last + 1)
        self.assertEqual(json.loads(operation[1]), {"type": "resolution", "case_id": case_id, "case_version": 1, "choice": "proposed"})
        # A second decision waits for the answer to the first.
        refused = self.decide(self.b, case_id, "confirmed", 409)
        self.assertEqual(refused["detail"]["code"], "sync_resolution_pending")

        self.assertEqual(self.b.run().outcome, "synchronized")
        self.a.run()
        self.assert_resolved(case_id)
        for device in (self.a, self.b):
            self.assertEqual(self.values(device, inventory, item), {text_field: "b"})
        # The answered operation is confirmed and dropped.
        self.assertEqual(self.operations(self.b), [])
        self.assertEqual(self.server_sequence(self.b), last + 1)

    def test_a_case_names_the_confirmed_objects_it_shows_with_their_parents_and_fields(self) -> None:
        inventory, text_field, item, case_id = self.content_case()
        (entry,) = [entry for entry in self.cases(self.b) if entry["id"] == case_id]
        objects = entry["objects"]
        self.assertEqual(set(objects), {item, inventory, text_field})
        self.assertEqual(objects[item]["cells"], {text_field: "a"})
        self.assertEqual((objects[inventory]["name"], objects[text_field]["field_type"]), ("Tools", "text"))

    def test_integrity_reports_are_listed_with_the_names_of_the_objects(self) -> None:
        inventory, text_field, files = self.bound()
        self.assertEqual(self.a.call("GET", "/sync/integrity-reports"), [])
        item = self.with_file(self.a, inventory, text_field, files, "photo", b"jpg")
        (attachment,) = self.a.sql("SELECT id FROM inventory_attachments")
        with closing(connect(self.a.paths.database)) as db:
            for kind, object_id, problem in (
                ("item", item, "batch-limit"), ("attachment", attachment[0], "original-missing"),
                ("attachment", "f" * 64, "original-missing"),
            ):
                db.execute(
                    "INSERT INTO sync_integrity_reports (kind, object_id, problem, detail, reported_at) VALUES (?, ?, ?, 'why', ?)",
                    (kind, object_id, problem, "2030-01-01T10:00:00.000Z"),
                )
            db.commit()
        reports = self.a.call("GET", "/sync/integrity-reports")
        self.assertEqual(
            sorted((report["kind"], report["id"], report["problem"], report["name"], report["inventory"]) for report in reports),
            sorted([
                ("item", item, "batch-limit", None, "Tools"),
                ("attachment", attachment[0], "original-missing", "f.bin", "Tools"),
                # Reported by the hash of an original: no object to name.
                ("attachment", "f" * 64, "original-missing", None, None),
            ]),
        )
        self.assertEqual(self.a.call("GET", "/sync/status")["integrity_reports"], 3)

    def test_a_content_case_of_another_object_offers_no_copy_and_confirmed_keeps_the_server_value(self) -> None:
        inventory, _text, _files = self.bound()
        for device, name in ((self.a, "From A"), (self.b, "From B")):
            revision = device.call("GET", f"/inventories/{inventory}")["configuration_revision"]
            device.call("PATCH", f"/inventories/{inventory}", {"name": name, "expected_revision": revision})
        self.a.run()
        self.b.run()
        case_id = self.case(self.b)["id"]
        self.assertEqual([entry["choice"] for entry in self.choices(self.b, case_id)["choices"]], ["confirmed", "proposed"])
        refused = self.b.call("POST", f"/sync/cases/{case_id}/resolution", {
            "case_version": 1, "choice": "both", "new_ids": {inventory: new_id()}, "order_key": "V",
        }, 400)
        self.assertEqual(refused["detail"]["code"], "sync_resolution_invalid")
        self.decide(self.b, case_id, "confirmed")
        self.b.run()
        self.a.run()
        self.assert_resolved(case_id)
        self.assertEqual(self.b.call("GET", f"/inventories/{inventory}")["name"], "From A")

    def test_keep_both_copies_the_row_after_the_original_with_new_attachments_and_numbers(self) -> None:
        inventory, text_field, files = self.bound()
        number = self.a.call("POST", f"/inventories/{inventory}/fields", {"name": "No", "field_type": "id"}, 201)["id"]
        item = self.item(self.a, inventory, text_field, "x")
        self.a.run()
        self.b.run()
        mine = self.a.upload(inventory, files, b"from a")
        theirs = self.b.upload(inventory, files, b"from b")
        for device, attachment in ((self.a, mine), (self.b, theirs)):
            device.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
                {"field_id": text_field, "value": "x"}, {"field_id": files, "value": [attachment]},
            ]})
        self.a.run()
        self.b.run()
        self.a.run()
        case_id = self.case(self.b)["id"]
        offered = self.choices(self.b, case_id)
        both = next(entry for entry in offered["choices"] if entry["choice"] == "both")
        self.assertEqual(sorted(both["new_ids"]), sorted([item, theirs]))
        copy, copied = both["new_ids"][item], both["new_ids"][theirs]
        self.assertEqual(both["numbers"], {copy: {number: 2}})

        self.decide(self.b, case_id, "both", offered=offered)
        self.b.run()
        self.a.run()
        self.assert_resolved(case_id)
        for device in (self.a, self.b):
            self.assertEqual([row["id"] for row in device.call("GET", f"/inventories/{inventory}/items")], [item, copy])
            self.assertEqual(self.values(device, inventory, item), {text_field: "x", files: [mine], number: 1})
            self.assertEqual(self.values(device, inventory, copy), {text_field: "x", files: [copied], number: 2})
            self.assertEqual((device.paths.attachments / f"{copied}.blob").read_bytes(), b"from b")

    def deletion_case(self, deleting: Device, editing: Device) -> tuple[str, str, str, str]:
        """``deleting`` deletes a row that ``editing`` changes; the second to send gets the case."""
        inventory, text_field, _files = self.bound()
        item = self.item(self.a, inventory, text_field, "x")
        kept = self.item(self.a, inventory, text_field, "kept")
        self.a.run()
        self.b.run()
        deleting.call("DELETE", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1}, 204)
        editing.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "edited"},
        ]})
        self.a.run()
        self.b.run()
        self.a.run()
        case = self.case(self.b)
        self.assertEqual(case["document"]["kind"], "deletion")
        self.assertEqual([entry["choice"] for entry in self.choices(self.b, case["id"])["choices"]], ["confirmed", "proposed"])
        self.assertIn(kept, [row["id"] for row in self.b.call("GET", f"/inventories/{inventory}/items")])
        return inventory, text_field, item, case["id"]

    def test_a_deletion_by_the_server_side_is_undone_with_the_offline_edit(self) -> None:
        inventory, text_field, item, case_id = self.deletion_case(deleting=self.a, editing=self.b)
        self.assertEqual(self.case(self.b)["document"]["deleted_by"], "confirmed")
        # The deleted row is named by the case's own base values; its inventory and fields by the base.
        objects = self.case(self.b)["objects"]
        self.assertEqual(objects[item], {"kind": "item", "id": item, "deleted": True})
        self.assertEqual((objects[inventory]["name"], objects[text_field]["name"]), ("Tools", "Name"))
        self.decide(self.b, case_id, "proposed")
        self.b.run()
        self.a.run()
        self.assert_resolved(case_id)
        for device in (self.a, self.b):
            self.assertEqual(self.values(device, inventory, item), {text_field: "edited"})

    def test_a_deletion_by_this_device_is_carried_out_against_the_other_edit(self) -> None:
        inventory, _text, item, case_id = self.deletion_case(deleting=self.b, editing=self.a)
        self.assertEqual(self.case(self.b)["document"]["deleted_by"], "proposed")
        self.decide(self.b, case_id, "proposed")
        self.b.run()
        self.a.run()
        self.assert_resolved(case_id)
        for device in (self.a, self.b):
            self.assertNotIn(item, [row["id"] for row in device.call("GET", f"/inventories/{inventory}/items")])

    def assert_consistent(self) -> None:
        """No live server document references a deleted or unknown object (spec 9.6)."""
        documents = {key: json.loads(value) for key, value in self.server_documents().items()}
        live = {key for key, doc in documents.items() if doc.get("deleted") is not True}
        for doc in documents.values():
            if doc.get("deleted") is True:
                continue
            references = {doc[key] for key in ("inventory_id", "field_id", "item_id") if isinstance(doc.get(key), str)}
            references |= set(doc.get("cells", {}))
            for value in doc.get("cells", {}).values():
                references |= {entry for entry in (value if isinstance(value, list) else []) if entry in documents}
            self.assertLessEqual(references, live, doc)

    def test_a_row_edited_offline_in_an_inventory_deleted_elsewhere_restores_the_inventory(self) -> None:
        for expired in (False, True):
            with self.subTest(expired=expired):
                inventory, text_field, files = self.inventory(self.a, f"Deleted {expired}")
                if expired:
                    self.a.run()
                else:
                    self.bound()
                item = self.with_file(self.a, inventory, text_field, files, "x", b"original")
                untouched = self.item(self.a, inventory, text_field, "untouched")
                self.a.run()
                self.b.run()
                (attachment,) = self.values(self.b, inventory, item)[files]
                self.a.call("DELETE", f"/inventories/{inventory}", status=204)
                self.b.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
                    {"field_id": text_field, "value": "offline"}, {"field_id": files, "value": [attachment]},
                ]})
                self.a.run()
                if expired:
                    # B reads a snapshot instead of the feed: the kept base still comes from its apply.
                    sync_compaction.compact_account(self.db, self.home.id, 0, datetime.now(UTC) + timedelta(days=1))
                self.b.transport.log.clear()
                self.assertEqual(self.b.run().outcome, "synchronized")
                self.assertEqual("/api/v1/sync/snapshot" in [entry[1] for entry in self.b.transport.log], expired)
                case = self.case(self.b)["document"]
                self.assertEqual((case["kind"], case["deleted_by"], case["root"]["id"]), ("deletion", "confirmed", inventory))
                self.assertLessEqual({inventory, text_field, files, item, attachment}, {unit["object"]["id"] for unit in case["deleted"]})
                self.assertEqual(self.b.sql("SELECT count(*) FROM sync_base WHERE prior_document IS NOT NULL"), [(0,)])
                self.decide(self.b, case["id"], "proposed")
                self.b.run()
                self.a.run()
                self.assert_resolved(case["id"])
                self.assert_consistent()
                for device in (self.a, self.b):
                    self.assertIn(inventory, [entry["id"] for entry in device.call("GET", "/inventories")])
                    self.assertEqual([row["id"] for row in device.call("GET", f"/inventories/{inventory}/items")], [item])
                    self.assertEqual(self.values(device, inventory, item), {text_field: "offline", files: [attachment]})
                    self.assertEqual((device.paths.attachments / f"{attachment}.blob").read_bytes(), b"original")
                # Rows nobody edited stay deleted with the inventory's deletion.
                self.assertNotIn(untouched, self.live_items(self.a))

    def released_original(self) -> tuple[str, str, str, str]:
        """B edited a row with a file offline until the server had released the original: A deleted the row
        and the deletion left the feed. Returns the inventory, text field, row and attachment IDs."""
        inventory, text_field, files = self.bound()
        item = self.with_file(self.a, inventory, text_field, files, "x", b"original")
        self.a.run()
        self.b.run()
        (attachment,) = self.values(self.b, inventory, item)[files]
        self.save(self.b, inventory, item, {text_field: "offline", files: [attachment]})
        self.a.call("DELETE", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1}, 204)
        self.a.run()
        later = datetime.now(UTC) + timedelta(days=100)
        sync_compaction.compact_account(self.db, self.home.id, 0, later)
        with mock.patch("inventory_server.files._now", return_value=later):
            self.files.cleanup()
        with self.db.connect() as connection:
            self.assertEqual(connection.execute(text("SELECT count(*) FROM file_instances")).scalar_one(), 0)
        return inventory, text_field, item, attachment

    def assert_original_restored(self, item: str, attachment: str) -> None:
        case = self.case(self.b)
        self.assertEqual((case["document"]["kind"], case["document"]["root"]["id"]), ("deletion", item))
        self.decide(self.b, case["id"], "proposed")
        self.b.run()
        self.a.run()
        self.assert_resolved(case["id"])
        for device in (self.a, self.b):
            self.assertEqual((device.paths.attachments / f"{attachment}.blob").read_bytes(), b"original")
        self.assert_account_goes_on()

    def test_an_original_the_server_released_is_sent_again_for_the_case_that_needs_it(self) -> None:
        _inventory, _text_field, item, attachment = self.released_original()
        # The run ends between reading the deletion and sending the change; cleanup runs meanwhile.
        self.b.transport.before.append("/sync/operations")
        self.assertEqual(self.b.run().outcome, "interrupted")
        self.b.originals.cleanup()
        self.assertEqual((self.b.run().outcome, self.b.binding().state), ("synchronized", "active"))
        self.assert_original_restored(item, attachment)

    def test_an_original_kept_for_a_pending_change_is_removed_once_nothing_needs_it(self) -> None:
        _inventory, _text_field, _item, attachment = self.released_original()
        self.b.run()
        self.decide(self.b, self.case(self.b)["id"], "confirmed")
        self.b.run()
        self.a.run()
        self.assert_converged()
        self.b.originals.cleanup()
        self.assertFalse((self.b.paths.attachments / f"{attachment}.blob").exists())

    def test_an_original_nobody_holds_any_more_does_not_stop_sync(self) -> None:
        inventory, text_field, item, attachment = self.released_original()
        (self.b.paths.attachments / f"{attachment}.blob").unlink()
        self.assertEqual((self.b.run().outcome, self.b.binding().state), ("synchronized", "active"))
        case = self.case(self.b)
        self.assertEqual((case["document"]["kind"], case["document"]["root"]["id"], case["document"]["files"]), ("deletion", item, []))
        self.decide(self.b, case["id"], "proposed")
        self.b.run()
        self.a.run()
        self.assert_resolved(case["id"])
        # The row comes back with everything but the file.
        for device in (self.a, self.b):
            self.assertEqual(self.values(device, inventory, item), {text_field: "offline"})
        self.assert_account_goes_on()

    def test_a_cell_edited_offline_whose_field_was_deleted_elsewhere_restores_the_field(self) -> None:
        inventory, text_field, _files = self.bound()
        note = self.a.call("POST", f"/inventories/{inventory}/fields", {"name": "Note", "field_type": "text"}, 201)["id"]
        item = self.item(self.a, inventory, text_field, "x")
        self.a.run()
        self.b.run()
        self.a.call("DELETE", f"/inventories/{inventory}/fields/{note}", status=204)
        self.b.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "x"}, {"field_id": note, "value": "offline"},
        ]})
        self.a.run()
        self.b.run()
        case = self.case(self.b)["document"]
        self.assertEqual((case["kind"], case["root"]["id"]), ("deletion", note))
        self.decide(self.b, case["id"], "proposed")
        self.b.run()
        self.a.run()
        self.assert_resolved(case["id"])
        self.assert_consistent()
        self.assertEqual(self.values(self.a, inventory, item), {text_field: "x", note: "offline"})

    def limit_batches(self, device: Device, objects: int) -> None:
        """The handshake announces ``objects`` objects per batch from now on."""
        original = device.transport.request

        def limited(method, path, *, headers=None, body=None, limit):
            response = original(method, path, headers=headers, body=body, limit=limit)
            if path != "/api/v1/sync/hello":
                return response
            answer = json.loads(response.body)
            answer["limits"]["max_batch_objects"] = objects
            return Response(response.status, response.headers, json.dumps(answer).encode())

        device.transport.request = limited

    # Decisions after something the case needs is gone

    def save(self, device: Device, inventory: str, item: str, values: dict) -> None:
        revision = device.call("GET", f"/inventories/{inventory}/items/{item}")["revision"]
        device.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": revision, "values": [
            {"field_id": field, "value": value} for field, value in values.items()
        ]})

    def assert_account_goes_on(self) -> None:
        """Every device still synchronizes an unrelated change: the server state has no broken reference."""
        for device in (self.a, self.b):
            device.call("POST", "/inventories", {"name": f"After {device.paired.device.name}"}, 201)
            self.assertEqual(device.run().outcome, "synchronized", device.paired.device.name)
        self.a.run()
        self.assert_consistent()
        self.assert_converged()

    def test_after_the_field_was_deleted_only_the_current_state_can_be_kept(self) -> None:
        inventory, text_field, item, case_id = self.content_case()
        self.a.call("DELETE", f"/inventories/{inventory}/fields/{text_field}", status=204)
        self.a.run()
        self.b.run()
        offered = self.choices(self.b, case_id)
        self.assertEqual([(entry["choice"], entry.get("error")) for entry in offered["choices"]], [
            ("confirmed", None), ("proposed", "invalid-resolution"), ("both", "invalid-resolution"),
        ])
        # The own value stays visible in the case.
        self.assertEqual([member["proposed"] for member in self.case(self.b)["document"]["members"]], ["b"])
        self.decide(self.b, case_id, "confirmed")
        self.b.run()
        self.a.run()
        self.assert_resolved(case_id)
        self.assertEqual(self.values(self.a, inventory, item), {})
        self.assert_account_goes_on()

    def test_taking_a_file_list_leaves_out_a_file_the_other_side_removed(self) -> None:
        inventory, text_field, files = self.bound()
        for choice in ("proposed", "both"):
            with self.subTest(choice=choice):
                removed, kept = (self.a.upload(inventory, files, f"{choice} {name}".encode()) for name in ("removed", "kept"))
                item = self.a.call("POST", f"/inventories/{inventory}/items", {"values": [
                    {"field_id": text_field, "value": choice}, {"field_id": files, "value": [removed, kept]},
                ]}, 201)["id"]
                self.a.run()
                self.b.run()
                self.save(self.a, inventory, item, {text_field: choice, files: [kept]})
                self.a.run()
                added = self.b.upload(inventory, files, f"{choice} added".encode())
                self.save(self.b, inventory, item, {text_field: choice, files: [removed, kept, added]})
                self.b.run()
                case = self.case(self.b)
                self.assertEqual(case["document"]["kind"], "content")
                self.decide(self.b, case["id"], choice)
                self.b.run()
                self.a.run()
                self.assert_resolved(case["id"])
                contents = [f"{choice} kept".encode(), f"{choice} added".encode()]
                for device in (self.a, self.b):
                    shown = [
                        [(device.paths.attachments / f"{file}.blob").read_bytes() for file in values[files]]
                        for row in device.call("GET", f"/inventories/{inventory}/items")
                        if (values := {value["field_id"]: value["value"] for value in row["values"]})[text_field] == choice
                    ]
                    self.assertEqual(shown, [contents] if choice == "proposed" else [contents[:1], contents])
                self.assert_account_goes_on()

    def test_a_second_restore_of_an_inventory_keeps_what_changed_since_the_first(self) -> None:
        inventory, text_field, _files = self.bound()
        first, second = (self.item(self.a, inventory, text_field, value) for value in ("one", "two"))
        self.a.run()
        self.b.run()
        third = Device(self, "Tablet")
        self.assertEqual(third.bind().outcome, "synchronized")
        self.a.call("DELETE", f"/inventories/{inventory}", status=204)
        self.a.run()
        for device, item, value in ((self.b, first, "one b"), (third, second, "two c")):
            self.save(device, inventory, item, {text_field: value})
            self.assertEqual(device.run().outcome, "synchronized")
        self.b.run()
        earlier, later = sorted(self.cases(self.b), key=lambda case: first not in json.dumps(case["document"]["withheld"]))
        self.decide(self.b, earlier["id"], "proposed")
        self.b.run()
        revision = self.b.call("GET", f"/inventories/{inventory}")["configuration_revision"]
        self.b.call("PATCH", f"/inventories/{inventory}", {"name": "Renamed since", "expected_revision": revision})
        self.b.run()
        self.decide(self.b, later["id"], "proposed")
        self.b.run()
        self.a.run()
        self.assert_resolved(later["id"])
        for device in (self.a, self.b):
            self.assertEqual(device.call("GET", f"/inventories/{inventory}")["name"], "Renamed since")
            self.assertEqual([self.values(device, inventory, item)[text_field] for item in (first, second)], ["one b", "two c"])
        self.assert_account_goes_on()

    def test_integrity_and_creation_cases_offer_their_choices_only(self) -> None:
        self.bound()
        group = new_id()
        binding = self.b.binding()
        stored = {
            "integrity": {"object": {"kind": "group", "id": group}, "reason": "kind-mismatch",
                          "confirmed": {"kind": "group", "id": group, "name": "Home"},
                          "withheld": [{"object": {"kind": "group", "id": group}, "path": [], "proposed": {"kind": "group", "id": group, "name": "Away"}}]},
            "creation": {"object": {"kind": "group", "id": group}, "confirmed": {"kind": "group", "id": group, "name": "Home"},
                         "withheld": [{"object": {"kind": "group", "id": group}, "path": [], "proposed": {"kind": "group", "id": group, "name": "Away"}}]},
        }
        with closing(connect(self.b.paths.database)) as db:
            for kind, members in stored.items():
                document = {"id": f"{kind}-case", "version": 1, "status": "open", "kind": kind, **members, "files": []}
                db.execute(
                    "INSERT INTO sync_cases (id, account_data_id, generation, version, status, document, stored_at) VALUES (?, ?, ?, 1, 'open', ?, '')",
                    (document["id"], binding.account_data_id, binding.generation, canonical_text(document)),
                )
            db.commit()
        self.assertEqual([entry["choice"] for entry in self.choices(self.b, "integrity-case")["choices"]], ["confirmed"])
        refused = self.b.call("POST", "/sync/cases/integrity-case/resolution", {"case_version": 1, "choice": "proposed"}, 400)
        self.assertEqual(refused["detail"]["code"], "sync_resolution_invalid")
        self.assertEqual(
            self.choices(self.b, "creation-case")["choices"],
            [{"choice": "confirmed", "numbers": {}}, {"choice": "proposed", "numbers": {}}],
        )

    # Numbers

    def number_case(self) -> tuple[str, str, str, str, str]:
        """A's and B's new rows both got number 1; B's waits in a number case. Returns the inventory,
        number field, A's row, B's row and the case ID."""
        inventory, _text, _files = self.bound()
        number = self.a.call("POST", f"/inventories/{inventory}/fields", {"name": "No", "field_type": "id"}, 201)["id"]
        self.a.run()
        self.b.run()
        first = self.a.call("POST", f"/inventories/{inventory}/items", {}, 201)["id"]
        second = self.b.call("POST", f"/inventories/{inventory}/items", {}, 201)["id"]
        self.a.run()
        self.b.run()
        self.a.run()
        case = self.case(self.b)
        self.assertEqual((case["document"]["kind"], case["document"]["object"]["id"]), ("number", second))
        return inventory, number, first, second, case["id"]

    def test_numbers_are_offered_and_a_changed_number_is_shown_and_confirmed_again(self) -> None:
        inventory, number, first, second, case_id = self.number_case()
        offered = self.choices(self.b, case_id)["choices"]
        self.assertEqual(offered, [
            {"choice": "confirmed", "numbers": {second: {number: 2}}},
            {"choice": "proposed", "numbers": {first: {number: 2}}},
        ])
        self.decide(self.b, case_id, "confirmed")
        # Meanwhile A takes number 2.
        third = self.a.call("POST", f"/inventories/{inventory}/items", {}, 201)["id"]
        self.a.run()
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assertEqual(self.b.binding().state, "active")
        shown = self.case(self.b)
        self.assertEqual(shown["resolution"]["state"], "answered")
        answer = shown["resolution"]["answer"]
        self.assertEqual((answer["error"], answer["numbers"]), ("number-changed", {second: {number: 3}}))
        # The answer stays after the confirmation, until the user decides again.
        self.assertEqual([entry[1:3] for entry in self.operations(self.b)], [("resolution", "answered")])
        self.assertEqual(self.choices(self.b, case_id)["choices"][0], {"choice": "confirmed", "numbers": {second: {number: 3}}})
        self.decide(self.b, case_id, "confirmed")
        self.b.run()
        self.a.run()
        self.assert_resolved(case_id)
        for device in (self.a, self.b):
            rows = {row["id"]: row for row in device.call("GET", f"/inventories/{inventory}/items")}
            numbers = {row_id: self.values(device, inventory, row_id)[number] for row_id in rows}
            self.assertEqual(numbers, {first: 1, third: 2, second: 3})
        self.assertEqual(self.operations(self.b), [])

    def test_a_restored_row_whose_number_was_assigned_again_gets_the_next_one(self) -> None:
        inventory, text_field, _files = self.bound()
        number = self.a.call("POST", f"/inventories/{inventory}/fields", {
            "name": "No", "field_type": "id", "reuse_deleted_ids": True,
        }, 201)["id"]
        item = self.item(self.a, inventory, text_field, "x")
        self.a.run()
        self.b.run()
        self.a.call("DELETE", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1}, 204)
        other = self.item(self.a, inventory, text_field, "new")
        self.a.run()
        self.save(self.b, inventory, item, {text_field: "edited"})
        self.b.run()
        case_id = self.case(self.b)["id"]
        offered = {entry["choice"]: entry["numbers"] for entry in self.choices(self.b, case_id)["choices"]}
        self.assertEqual(offered, {"confirmed": {}, "proposed": {item: {number: 2}}})
        self.decide(self.b, case_id, "proposed")
        self.b.run()
        self.a.run()
        self.assert_resolved(case_id)
        for device in (self.a, self.b):
            self.assertEqual(self.values(device, inventory, item), {text_field: "edited", number: 2})
            self.assertEqual(self.values(device, inventory, other), {text_field: "new", number: 1})
        following = self.item(self.a, inventory, text_field, "following")
        self.assertEqual(self.values(self.a, inventory, following)[number], 3)

    def test_exhausted_numbers_are_reported_per_choice(self) -> None:
        _inventory, number, _first, _second, case_id = self.number_case()
        with closing(connect(self.b.paths.database)) as db:
            (document,) = db.execute("SELECT document FROM sync_base WHERE object_id = ?", (number,)).fetchone()
            field = json.loads(document) | {"last_assigned_id": 2**53 - 1}
            db.execute("UPDATE sync_base SET document = ? WHERE object_id = ?", (canonical_text(field), number))
            db.commit()
        self.assertEqual(self.choices(self.b, case_id)["choices"], [
            {"choice": "confirmed", "error": "number-exhausted"}, {"choice": "proposed", "error": "number-exhausted"},
        ])

    # Late, stale and lost decisions

    def test_a_late_different_decision_is_superseded_and_its_alternative_proposed_again(self) -> None:
        inventory, text_field, item, case_id = self.content_case()
        self.decide(self.b, case_id, "proposed")
        self.decide(self.a, case_id, "confirmed")
        self.a.run()
        result = self.b.run()
        self.assertEqual((result.outcome, self.b.binding().state), ("synchronized", "active"))
        self.a.run()
        self.assert_resolved(case_id)
        (case,) = [case for case in self.cases(self.b) if case["id"] == case_id]
        self.assertEqual(case["document"]["resolution"]["choice"], "confirmed")
        # B's alternative was written as a local change and published by its next batch.
        for device in (self.a, self.b):
            self.assertEqual(self.values(device, inventory, item), {text_field: "b"})
        self.assertEqual(self.b.sql("SELECT count(*) FROM sync_marks"), [(0,)])

    def test_a_superseded_restore_is_a_deletion_case_again(self) -> None:
        for batch_objects in (500, 5):
            with self.subTest(batch_objects=batch_objects):
                inventory, text_field, _files = self.inventory(self.a, f"Limit {batch_objects}")
                note = self.a.call("POST", f"/inventories/{inventory}/fields", {"name": "Note", "field_type": "text"}, 201)["id"]
                if self.a.binding() is None:
                    self.a.bind()
                    self.b.bind()
                rows = [self.item(self.a, inventory, text_field, str(number)) for number in range(4)]
                self.a.run()
                self.b.run()
                self.a.call("DELETE", f"/inventories/{inventory}/fields/{note}", status=204)
                self.a.run()
                for row in rows:
                    self.save(self.b, inventory, row, {text_field: "kept", note: "alternative"})
                self.b.run()
                self.a.run()
                case_id = self.case(self.b)["id"]
                self.decide(self.b, case_id, "proposed")
                self.decide(self.a, case_id, "confirmed")
                self.a.run()
                self.limit_batches(self.b, batch_objects)
                self.assertEqual((self.b.run().outcome, self.b.binding().state), ("synchronized", "active"))
                self.a.run()
                self.assert_resolved(case_id)
                again = [case for case in self.cases(self.a) if case["status"] == "open"]
                self.assertEqual({(case["document"]["kind"], case["document"]["root"]["id"]) for case in again}, {("deletion", note)})
                self.assertEqual(sorted(
                    unit["object"]["id"] for case in again for unit in case["document"]["withheld"] if unit["path"] == ["cells", note]
                ), sorted(rows))
                for case in again:
                    self.decide(self.a, case["id"], "proposed")
                    self.a.run()
                self.b.run()
                self.a.run()
                for device in (self.a, self.b):
                    self.assertEqual([self.values(device, inventory, row) for row in rows], [{text_field: "kept", note: "alternative"}] * 4)
                self.assert_account_goes_on()

    def test_a_superseded_restore_removes_no_file_another_decision_restored(self) -> None:
        inventory, text_field, files = self.bound()
        row = self.with_file(self.a, inventory, text_field, files, "x", b"first")
        (first,) = self.values(self.a, inventory, row)[files]
        self.a.run()
        self.b.run()
        # B deletes the row while A replaces its files twice: two cases, the later one based on a file
        # only the earlier one holds.
        revision = self.b.call("GET", f"/inventories/{inventory}/items/{row}")["revision"]
        self.b.call("DELETE", f"/inventories/{inventory}/items/{row}", {"expected_revision": revision}, 204)
        self.b.run()
        second = self.a.upload(inventory, files, b"second")
        self.save(self.a, inventory, row, {text_field: "one", files: [first, second]})
        original, changed = self.a.transport.request, []

        def change_meanwhile(method, path, *, headers=None, body=None, limit):
            response = original(method, path, headers=headers, body=body, limit=limit)
            if path == "/api/v1/sync/operations" and response.status == 200 and not changed:
                changed.append(self.a.upload(inventory, files, b"third"))
                self.save(self.a, inventory, row, {text_field: "two", files: [second, changed[0]]})
            return response

        self.a.transport.request = change_meanwhile
        self.a.run()
        self.a.transport.request = original
        self.a.run()
        self.b.run()
        (third,) = changed
        opened = {case["id"]: case["document"] for case in self.cases(self.b) if case["status"] == "open"}
        self.assertEqual({document["kind"] for document in opened.values()}, {"deletion"})
        later = next(case_id for case_id, document in opened.items() if third in json.dumps(document["withheld"]))
        (earlier,) = opened.keys() - {later}
        # B restores both, A was faster and kept the deletion of the later one.
        self.decide(self.b, later, "proposed")
        self.decide(self.a, later, "confirmed")
        self.a.run()
        self.decide(self.b, earlier, "proposed")
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.a.run()
        self.assert_converged()
        server = {key: json.loads(document) for key, document in self.server_documents().items()}
        self.assertEqual(
            sorted(key for key, document in server.items() if document["kind"] == "attachment" and not document.get("deleted")),
            sorted(server[row]["cells"][files]),
        )
        self.assertLessEqual({first, second}, set(server[row]["cells"][files]))
        # What B wanted on top is a case of its own.
        case = self.case(self.b)
        self.assertEqual((case["document"]["kind"], case["document"]["object"]["id"]), ("content", row))
        self.decide(self.b, case["id"], "proposed")
        self.b.run()
        self.a.run()
        self.assert_resolved(case["id"])
        for device in (self.a, self.b):
            self.assertEqual(self.values(device, inventory, row), {text_field: "two", files: [third]})
        self.assert_account_goes_on()

    # Superseded decisions on a device that went on

    def superseded(self, case_id: str, choice: str, other: str = "confirmed") -> None:
        """A decides ``other`` first; B, which decided ``choice`` before its last changes, runs and goes on."""
        self.decide(self.a, case_id, other)
        self.a.run()
        self.assertEqual((self.b.run().outcome, self.b.binding().state), ("synchronized", "active"), choice)
        self.a.run()
        self.b.run()
        self.assert_resolved(case_id)
        self.assert_account_goes_on()

    def test_a_superseded_field_deletion_gives_way_to_a_newer_value_in_the_field(self) -> None:
        inventory, text_field, _files = self.bound()
        note = self.a.call("POST", f"/inventories/{inventory}/fields", {"name": "Note", "field_type": "text"}, 201)["id"]
        item = self.item(self.a, inventory, text_field, "x")
        self.a.run()
        self.b.run()
        self.save(self.a, inventory, item, {text_field: "x", note: "edited"})
        self.a.run()
        self.b.call("DELETE", f"/inventories/{inventory}/fields/{note}", status=204)
        self.b.run()
        self.a.run()
        case_id = self.case(self.b)["id"]
        self.decide(self.b, case_id, "proposed")
        added = self.item(self.b, inventory, note, "newer")
        self.superseded(case_id, "proposed")
        for device in (self.a, self.b):
            self.assertEqual(self.values(device, inventory, item), {text_field: "x", note: "edited"})
            self.assertEqual(self.values(device, inventory, added), {note: "newer"})

    def test_a_superseded_copy_leaves_out_a_field_deleted_here_meanwhile(self) -> None:
        inventory, text_field, _files = self.bound()
        note = self.a.call("POST", f"/inventories/{inventory}/fields", {"name": "Note", "field_type": "text"}, 201)["id"]
        item = self.a.call("POST", f"/inventories/{inventory}/items", {"values": [
            {"field_id": text_field, "value": "x"}, {"field_id": note, "value": "note"},
        ]}, 201)["id"]
        self.a.run()
        self.b.run()
        for device, value in ((self.a, "a"), (self.b, "b")):
            self.save(device, inventory, item, {text_field: value, note: "note"})
            device.run()
        self.a.run()
        case_id = self.case(self.b)["id"]
        self.decide(self.b, case_id, "both")
        self.b.call("DELETE", f"/inventories/{inventory}/fields/{note}", status=204)
        self.superseded(case_id, "both")
        for device in (self.a, self.b):
            rows = device.call("GET", f"/inventories/{inventory}/items")
            self.assertEqual(sorted(value["value"] for row in rows for value in row["values"]), ["a", "b"])

    def test_a_superseded_file_change_gives_way_to_a_newer_version_of_the_row(self) -> None:
        inventory, text_field, files = self.bound()
        item = self.with_file(self.a, inventory, text_field, files, "x", b"first")
        self.a.run()
        self.b.run()
        (first,) = self.values(self.b, inventory, item)[files]
        for device, content in ((self.a, b"a"), (self.b, b"b")):
            self.save(device, inventory, item, {text_field: "x", files: [first, device.upload(inventory, files, content)]})
            device.run()
        self.a.run()
        shown = self.values(self.b, inventory, item)[files]
        case_id = self.case(self.b)["id"]
        self.decide(self.b, case_id, "proposed")
        self.save(self.b, inventory, item, {text_field: "newer", files: shown})
        self.superseded(case_id, "proposed")
        for device in (self.a, self.b):
            self.assertEqual(self.values(device, inventory, item), {text_field: "newer", files: shown})
            for attachment in shown:
                self.assertTrue((device.paths.attachments / f"{attachment}.blob").exists())
        self.assertEqual(self.server_live() & {key for key, doc in self.server_documents().items() if '"kind":"attachment"' in doc}, set(shown))

    def test_delete_now_is_asked_again_when_another_device_added_a_row(self) -> None:
        inventory, text_field, _item, case_id = self.inventory_deletion_kept()
        added = self.item(self.a, inventory, text_field, "added meanwhile")
        self.a.run()
        # B decides without having seen the new row.
        self.decide(self.b, case_id, "proposed")
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assertEqual(self.case(self.b)["resolution"]["answer"]["error"], "stale-case")
        self.a.run()
        for device in (self.a, self.b):
            self.assertIn(added, [row["id"] for row in device.call("GET", f"/inventories/{inventory}/items")])
        self.decide(self.b, case_id, "proposed")
        self.b.run()
        self.a.run()
        self.assert_resolved(case_id)
        for device in (self.a, self.b):
            self.assertNotIn(inventory, [entry["id"] for entry in device.call("GET", "/inventories")])

    def inventory_deletion_kept(self) -> tuple[str, str, str, str]:
        """B deleted an inventory in which A changed a row: B's deletion waits in an open case. Returns the
        inventory, text field, row and case IDs."""
        inventory, text_field, _files = self.bound()
        item = self.item(self.a, inventory, text_field, "x")
        self.a.run()
        self.b.run()
        self.save(self.a, inventory, item, {text_field: "edited"})
        self.a.run()
        self.b.call("DELETE", f"/inventories/{inventory}", status=204)
        self.b.run()
        self.a.run()
        case = self.case(self.b)
        self.assertEqual((case["document"]["deleted_by"], case["document"]["root"]["id"]), ("proposed", inventory))
        return inventory, text_field, item, case["id"]

    def test_a_decision_on_an_older_case_version_is_stale_and_decided_again(self) -> None:
        inventory, text_field, item, case_id = self.content_case()
        note = self.a.call("POST", f"/inventories/{inventory}/fields", {"name": "Note", "field_type": "text"}, 201)["id"]
        self.a.run()
        self.b.run()
        self.decide(self.b, case_id, "proposed")
        # A confirmed change of the row gives the case its next version.
        self.a.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 2, "values": [
            {"field_id": text_field, "value": "a"}, {"field_id": note, "value": "n"},
        ]})
        self.a.run()
        self.assertEqual(self.b.run().outcome, "synchronized")
        shown = self.case(self.b)
        self.assertEqual(shown["version"], 2)
        self.assertEqual(
            (shown["resolution"]["answer"]["error"], shown["resolution"]["answer"]["case_version"]), ("stale-case", 2),
        )
        self.assertEqual(self.b.binding().state, "active")
        self.assertEqual(self.choices(self.b, case_id)["case_version"], 2)
        self.decide(self.b, case_id, "proposed")
        self.b.run()
        self.a.run()
        self.assert_resolved(case_id)
        self.assertEqual(self.values(self.a, inventory, item), {text_field: "b", note: "n"})

    def test_a_lost_answer_is_replayed_and_the_same_late_decision_is_confirmed(self) -> None:
        inventory, text_field, item, case_id = self.content_case()
        self.decide(self.b, case_id, "proposed")
        self.decide(self.a, case_id, "proposed")
        answers: dict[str, list] = {"Laptop": [], "Phone": []}
        for device in (self.a, self.b):
            original = device.transport.request

            def recording(method, path, *, headers=None, body=None, limit, device=device, original=original):
                answer = original(method, path, headers=headers, body=body, limit=limit)
                if path.startswith("/api/v1/sync/operations"):
                    answers[device.paired.device.name].append(json.loads(answer.body)["status"])
                return answer

            device.transport.request = recording
        self.b.transport.lose.append("/sync/operations")
        self.assertEqual(self.b.run().outcome, "interrupted")
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assertEqual(self.a.run().outcome, "synchronized")
        # The lost answer is replayed from the receipt; A's equal late decision is confirmed.
        self.assertEqual(answers, {"Phone": ["applied"], "Laptop": ["confirmed"]})
        for device in (self.a, self.b):
            (case,) = [case for case in self.cases(device) if case["id"] == case_id]
            self.assertIsNone(case["resolution"])
        self.b.run()
        self.assert_resolved(case_id)
        self.assertEqual(self.values(self.a, inventory, item), {text_field: "b"})
        for device in (self.a, self.b):
            self.assertEqual(self.server_sequence(device), device.sql("SELECT last_sequence FROM sync_binding")[0][0])

    # Queueing and sequence

    def test_offline_decisions_queue_behind_a_pending_batch_and_survive_its_refusal(self) -> None:
        inventory, text_field, item, case_id = self.content_case()
        other = self.item(self.a, inventory, text_field, "other")
        self.a.run()
        self.b.run()
        last = self.b.sql("SELECT last_sequence FROM sync_binding")[0][0]
        # B's batch is persisted but not sent; then B decides offline.
        self.b.call("PATCH", f"/inventories/{inventory}/items/{other}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "edited by b"},
        ]})
        self.b.transport.before.append("/sync/operations")
        self.assertEqual(self.b.run().outcome, "interrupted")
        self.decide(self.b, case_id, "proposed")
        self.assertEqual([entry[:3] for entry in self.operations(self.b)], [
            (last + 1, "batch", "pending"), (last + 2, "resolution", "pending"),
        ])
        # The batch's base is compacted away: it is refused and rebuilt after the resolution.
        self.a.call("PATCH", f"/inventories/{inventory}", {"description": "moves the feed", "expected_revision": 3})
        self.a.run()
        sync_compaction.compact_account(self.db, self.home.id, 0, datetime.now(UTC) + timedelta(days=1))
        sent = self.sent_operations(self.b)
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assertEqual([payload["type"] for payload in sent], ["batch", "resolution", "batch"])
        self.assertEqual(self.server_sequence(self.b), last + 2)
        self.assertEqual(self.b.sql("SELECT last_sequence FROM sync_binding"), [(last + 2,)])
        self.a.run()
        self.assert_resolved(case_id)
        self.assertEqual(self.values(self.a, inventory, item), {text_field: "b"})
        self.assertEqual(self.values(self.a, inventory, other), {text_field: "edited by b"})

    def test_resolutions_and_batches_share_one_sequence_in_order(self) -> None:
        inventory, text_field, item, case_id = self.content_case()
        last = self.b.sql("SELECT last_sequence FROM sync_binding")[0][0]
        self.decide(self.b, case_id, "confirmed")
        self.b.call("PATCH", f"/inventories/{inventory}", {
            "description": "after the decision", "expected_revision": self.b.call("GET", f"/inventories/{inventory}")["configuration_revision"],
        })
        sent = self.sent_operations(self.b)
        self.b.run()
        self.assertEqual([payload["type"] for payload in sent], ["resolution", "batch"])
        self.assertEqual(self.server_sequence(self.b), last + 2)
        self.a.run()
        self.assert_resolved(case_id)
        self.assertEqual(self.values(self.a, inventory, item), {text_field: "a"})

    # Refusals

    def test_decisions_are_refused_unless_they_fit_an_open_case_of_the_binding(self) -> None:
        _inventory, _text, _item, case_id = self.content_case()
        route = f"/sync/cases/{case_id}/resolution"
        self.assertEqual(self.b.call("GET", "/sync/cases/unknown/choices", status=404)["detail"]["code"], "sync_case_not_found")
        for body in (
            [], {"choice": "proposed"}, {"case_version": True, "choice": "proposed"},
            {"case_version": 1, "choice": "other"}, {"case_version": 1, "choice": "proposed", "numbers": {"x": 1}},
            {"case_version": 1, "choice": "proposed", "numbers": {"x": {"y": 0}}},
            {"case_version": 1, "choice": "proposed", "order_key": "V"},
            {"case_version": 1, "choice": "both", "new_ids": {"x": "not-a-uuid"}, "order_key": "V"},
        ):
            with self.subTest(body=body):
                self.assertEqual(self.b.call("POST", route, body, 400)["detail"]["code"], "sync_resolution_invalid")
        self.assertEqual(self.decide(self.b, case_id, "proposed", 409, case_version=2)["detail"]["code"], "sync_case_changed")
        self.assertEqual(
            self.decide(self.b, case_id, "both", 409, new_ids={new_id(): new_id()})["detail"]["code"], "sync_choices_outdated",
        )
        self.pause(self.b, "generation-changed")
        self.assertEqual(self.b.call("GET", f"/sync/cases/{case_id}/choices", status=409)["detail"]["code"], "sync_rejoin_needed")
        self.assertEqual(self.operations(self.b), [])

    def test_earlier_conflicts_cannot_be_resolved(self) -> None:
        _inventory, _text, _item, case_id = self.content_case()
        asyncio.run(self.control(self.b).disconnect())
        (case,) = self.cases(self.b)
        self.assertEqual((case["earlier"], case["resolution"]), (True, None))
        self.assertEqual(self.b.call("GET", f"/sync/cases/{case_id}/choices", status=409)["detail"]["code"], "sync_case_earlier")
        refused = self.b.call("POST", f"/sync/cases/{case_id}/resolution", {"case_version": 1, "choice": "proposed"}, 409)
        self.assertEqual(refused["detail"]["code"], "sync_case_earlier")

    def test_a_resolved_case_is_not_decided_again(self) -> None:
        _inventory, _text, _item, case_id = self.content_case()
        self.decide(self.a, case_id, "confirmed")
        self.a.run()
        self.b.run()
        self.assertEqual(self.b.call("GET", f"/sync/cases/{case_id}/choices", status=409)["detail"]["code"], "sync_case_resolved")


class SqliteResolutionTests(ResolutionTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresResolutionTests(ResolutionTests, PostgresDatabase, unittest.TestCase):
    pass


if __name__ == "__main__":
    unittest.main()
