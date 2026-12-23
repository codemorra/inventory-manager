"""Comparison before a binding: preview, connect, merge and take server, against the real Sync server app."""

import asyncio
import hashlib
import json
import unittest
from contextlib import closing
from unittest import mock

from asgi import WRITE_HEADERS, exchange, local_app, request, response
from inventory_local.database import connect
from inventory_local.device_credentials import DeviceCredential
from inventory_local.sync.control import PREVIEW_LIFETIME, Job, SyncControl
from inventory_server import accounts
from inventory_server.api import Access
from inventory_server.app import create_app
from inventory_server.database import prepare_database
from inventory_server.files import FileStore
from inventory_server.replacements import Replacements
from inventory_server.transfers import TransferSlots
from server_dialects import PostgresDatabase, SqliteDatabase, requires_postgresql
from test_sync_client import ORIGIN, Device

TOKEN = "t" * 40


class ComparisonFixture:
    """Local devices and one server account with the replacement service; mixed with a database class."""

    def setUp(self) -> None:
        self.setUpDatabase()
        self.db = self.engine()
        prepare_database(self.db)
        self.home = accounts.bootstrap(self.db, "home")
        self.files = FileStore(self.db, self.paths, 0)
        self.service = Replacements(self.db, self.paths, self.root / "backups")
        self.addCleanup(self.service.join)
        self.app = create_app("sync", (), Access(self.db, self.files, TransferSlots(16), self.service))
        self.a = Device(self, "Laptop")
        self.b = Device(self, "Phone")
        self.now = 1000.0

    def control(self, device: Device, app=None) -> SyncControl:
        control: SyncControl = (app or device.app).state.sync_control
        control.runner.transport = lambda _origin: device.transport
        control.credentials.hold(DeviceCredential(ORIGIN, device.device_id, self.home.id, device.paired.credential))
        control.clock = lambda: self.now

        async def sleep(_seconds: float) -> None:
            await asyncio.to_thread(self.service.join)

        control.sleep = sleep
        return control

    def compare(self, device: Device) -> dict:
        return asyncio.run(self.control(device).compare())

    def confirm(self, device: Device, choice: str, preview: dict | None = None) -> Job:
        control = self.control(device)

        async def scenario() -> Job:
            shown = preview if preview is not None else await control.compare()
            job = control.confirm(shown["id"], choice)
            await control.close()
            return job

        return asyncio.run(scenario())

    def inventory(self, device: Device, name: str = "Tools") -> tuple[str, str, str]:
        inventory = device.call("POST", "/inventories", {"name": name}, 201)["id"]
        text_field = device.call("POST", f"/inventories/{inventory}/fields", {"name": "Name", "field_type": "text"}, 201)["id"]
        files = device.call("POST", f"/inventories/{inventory}/fields", {"name": "Files", "field_type": "attachment"}, 201)["id"]
        return inventory, text_field, files

    def item(self, device: Device, inventory: str, field: str, value: str) -> str:
        return device.call("POST", f"/inventories/{inventory}/items", {"values": [{"field_id": field, "value": value}]}, 201)["id"]

    def with_file(self, device: Device, inventory: str, text_field: str, files: str, value: str, content: bytes) -> str:
        attachment = device.upload(inventory, files, content)
        return device.call("POST", f"/inventories/{inventory}/items", {"values": [
            {"field_id": text_field, "value": value}, {"field_id": files, "value": [attachment]},
        ]}, 201)["id"]

    def live_items(self, device: Device) -> set[str]:
        return {row[0] for row in device.sql("SELECT id FROM inventory_items WHERE deleted_at IS NULL")}

    def server_live(self) -> set[str]:
        return {key for key, document in self.server_documents().items() if '"deleted":true' not in document}

    def server_documents(self) -> dict[str, str]:
        from sqlalchemy import text

        from inventory_domain.sync.canonical import canonical_text
        with self.db.connect() as connection:
            rows = connection.execute(text(
                "SELECT id, document FROM objects WHERE account_id = :a AND kind != 'case'"
            ), {"a": self.home.id}).all()
        return {row[0]: canonical_text(json.loads(row[1])) for row in rows}

    def pause(self, device: Device, reason: str) -> None:
        with closing(connect(device.paths.database)) as db:
            db.execute("UPDATE sync_binding SET state = 'paused', reason = ?", (reason,))
            db.commit()

    def sent_operations(self, device: Device) -> list[dict]:
        """Records the payload of every operation the device sends from now on."""
        sent: list[dict] = []
        original = device.transport.request

        def recording(method, path, *, headers=None, body=None, limit):
            if path.startswith("/api/v1/sync/operations"):
                sent.append(json.loads(body)["payload"])
            return original(method, path, headers=headers, body=body, limit=limit)

        device.transport.request = recording
        return sent

    def diverged(self) -> dict[str, str]:
        """Both devices bound, then A paused for a rejoin while both sides change.

        Returns the IDs of: ``equal`` (field), ``different`` (inventory), ``local_only``,
        ``server_only``, ``deleted_here``, ``deleted_on_server`` (items).
        """
        inventory, text_field, files = self.inventory(self.a)
        kept = self.item(self.a, inventory, text_field, "deleted on server")
        dropped = self.item(self.a, inventory, text_field, "deleted here")
        self.assertEqual(self.a.bind().outcome, "synchronized")
        self.assertEqual(self.b.bind().outcome, "synchronized")
        self.pause(self.a, "generation-changed")
        self.a.call("PATCH", f"/inventories/{inventory}", {"description": "local", "expected_revision": 3})
        local_only = self.with_file(self.a, inventory, text_field, files, "local", b"local original")
        self.a.call("DELETE", f"/inventories/{inventory}/items/{dropped}", {"expected_revision": 1}, 204)
        server_only = self.with_file(self.b, inventory, text_field, files, "server", b"server original")
        self.b.call("DELETE", f"/inventories/{inventory}/items/{kept}", {"expected_revision": 1}, 204)
        self.assertEqual(self.b.run().outcome, "synchronized")
        return {
            "inventory": inventory, "equal": text_field, "different": inventory, "local_only": local_only,
            "server_only": server_only, "deleted_here": dropped, "deleted_on_server": kept,
        }



class ComparisonTests(ComparisonFixture):
    """Preview, connect, merge and take server."""

    # Preview

    def test_the_preview_counts_every_category_and_the_originals_to_transfer(self) -> None:
        self.diverged()
        preview = self.compare(self.a)
        self.assertEqual((preview["mode"], preview["choices"]), ("choose", ["take-local", "take-server", "merge"]))
        counts = preview["counts"]
        self.assertEqual(counts["inventory"]["different"], 1)
        self.assertEqual(counts["field"]["equal"], 2)
        self.assertEqual({name: count for name, count in counts["item"].items() if count}, {
            "local_only": 1, "server_only": 1, "deleted_here": 1, "deleted_on_server": 1,
        })
        self.assertEqual({name: count for name, count in counts["attachment"].items() if count}, {
            "local_only": 1, "server_only": 1,
        })
        self.assertEqual(preview["transfers"], {
            "upload": {"files": 1, "bytes": len(b"local original")},
            "download": {"files": 1, "bytes": len(b"server original")},
        })
        self.assertGreater(preview["local"]["pending_changes"], 0)
        self.assertEqual((preview["server"]["empty"], preview["server"]["open_cases"]), (False, 0))
        status = asyncio.run(self.control(self.a).status())
        self.assertTrue(status["binding"]["rejoin"])
        self.assertEqual(status["preview"]["id"], preview["id"])
        self.assertNotIn(self.a.paired.credential.split(".")[1], json.dumps(status))

    def test_a_bound_device_cannot_compare_and_a_preview_expires_or_is_used_once(self) -> None:
        self.inventory(self.a)
        self.assertEqual(self.a.bind().outcome, "synchronized")
        status, _, content = request(self.a.app, "POST", "/api/sync/comparison", headers=WRITE_HEADERS)
        self.assertEqual(status, 409)
        self.control(self.a)
        status, _, content = request(self.a.app, "POST", "/api/sync/comparison", headers=WRITE_HEADERS)
        self.assertEqual((status, json.loads(content)["detail"]["code"]), (409, "sync_already_bound"))
        self.inventory(self.b)
        preview = self.compare(self.b)
        self.now += PREVIEW_LIFETIME
        status, _, content = request(self.b.app, "POST", f"/api/sync/comparison/{preview['id']}/confirm",
                                     headers={**WRITE_HEADERS, "content-type": "application/json"},
                                     body=json.dumps({"choice": "merge"}).encode())
        self.assertEqual((status, json.loads(content)["detail"]["code"]), (404, "sync_preview_not_found"))
        preview = self.compare(self.b)
        with self.assertRaises(Exception) as refused:
            self.control(self.b).confirm(preview["id"], "replace-everything")
        self.assertEqual(refused.exception.code, "invalid_sync_choice")
        self.assertEqual(self.confirm(self.b, "merge", preview).state, "succeeded")
        with self.assertRaises(Exception) as used:
            self.control(self.b).confirm(preview["id"], "merge")
        self.assertEqual(used.exception.code, "sync_preview_not_found")

    # Connect and merge

    def test_one_empty_side_connects_without_a_choice(self) -> None:
        inventory, text_field, files = self.inventory(self.a)
        self.with_file(self.a, inventory, text_field, files, "x", b"original")
        preview = self.compare(self.a)
        self.assertEqual((preview["mode"], preview["choices"]), ("connect", ["connect"]))
        self.assertEqual(preview["transfers"]["upload"], {"files": 1, "bytes": len(b"original")})
        job = self.confirm(self.a, "connect", preview)
        self.assertEqual((job.state, job.phase, job.run["outcome"]), ("succeeded", "synchronizing", "synchronized"))
        preview = self.compare(self.b)
        self.assertEqual((preview["mode"], preview["local"]["empty"]), ("connect", True))
        self.assertEqual(preview["transfers"]["download"], {"files": 1, "bytes": len(b"original")})
        self.assertEqual(self.confirm(self.b, "connect", preview).run["outcome"], "synchronized")
        self.assertEqual(self.a.documents(), self.b.documents())

    def test_two_devices_with_data_connect_to_an_empty_server_as_a_union(self) -> None:
        self.inventory(self.a, "A")
        self.inventory(self.b, "B")
        first, second = self.compare(self.a), self.compare(self.b)
        self.assertEqual((first["mode"], second["mode"]), ("connect", "connect"))
        self.assertEqual(self.confirm(self.a, "connect", first).run["outcome"], "synchronized")
        self.assertEqual(self.confirm(self.b, "connect", second).run["outcome"], "synchronized")
        self.assertEqual(self.a.run().outcome, "synchronized")
        names = {row[0] for row in self.a.sql("SELECT name FROM inventories WHERE deleted_at IS NULL")}
        self.assertEqual(names, {"A", "B"})
        self.assertEqual(self.a.documents(), self.b.documents())
        self.assertEqual(self.a.cases(), [])

    def test_merge_keeps_both_sides_and_turns_differences_into_cases(self) -> None:
        ids = self.diverged()
        sent = self.sent_operations(self.a)
        job = self.confirm(self.a, "merge")
        self.assertEqual((job.state, job.run["outcome"]), ("succeeded", "synchronized"), job)
        binding = self.a.binding()
        self.assertEqual((binding.state, binding.generation), ("active", 1))
        live = self.live_items(self.a)
        # Union: the local and the server's new item, the item deleted here is back.
        self.assertTrue({ids["local_only"], ids["server_only"], ids["deleted_here"]} <= live)
        self.assertIn(ids["local_only"], self.server_live())
        server_file = self.a.sql("SELECT id FROM inventory_attachments WHERE sha256 = ?",
                                 (hashlib.sha256(b"server original").hexdigest(),))
        self.assertEqual((self.a.paths.attachments / f"{server_file[0][0]}.blob").read_bytes(), b"server original")
        # Equal objects are not sent; the differing ones are proposed without a base.
        proposed = {change["id"] for payload in sent for change in payload.get("changes", [])}
        self.assertNotIn(ids["equal"], proposed)
        self.assertNotIn(ids["deleted_here"], proposed)
        self.assertTrue({ids["different"], ids["local_only"], ids["deleted_on_server"]} <= proposed)
        withheld = {unit["object"]["id"]: case["kind"] for case in self.a.cases() for unit in case["withheld"]}
        self.assertEqual(withheld.get(ids["different"]), "creation")
        # The server's deletion stays; the local version is kept as the case's alternative.
        self.assertEqual(withheld.get(ids["deleted_on_server"]), "deletion")
        self.assertNotIn(ids["deleted_on_server"], self.live_items(self.a))
        self.assertEqual(self.b.run().outcome, "synchronized")
        self.assertEqual(self.a.sql("SELECT count(*) FROM sync_marks"), [(0,)])

    def test_a_row_the_server_deleted_can_be_decided_after_a_merge(self) -> None:
        ids = self.diverged()
        self.assertEqual(self.confirm(self.a, "merge").run["outcome"], "synchronized")
        case = next(case for case in self.a.call("GET", "/sync/cases") if case["document"]["kind"] == "deletion")
        self.assertEqual((case["document"]["root"]["id"], case["document"]["deleted"]), (ids["deleted_on_server"], []))
        offered = self.a.call("GET", f"/sync/cases/{case['id']}/choices")
        self.assertEqual([(entry["choice"], entry.get("error")) for entry in offered["choices"]], [("confirmed", None), ("proposed", None)])
        self.a.call("POST", f"/sync/cases/{case['id']}/resolution", {
            "case_version": offered["case_version"], "choice": "proposed", "numbers": {},
        }, 202)
        self.a.run()
        self.b.run()
        for device in (self.a, self.b):
            rows = device.call("GET", f"/inventories/{ids['inventory']}/items")
            self.assertIn(ids["deleted_on_server"], [row["id"] for row in rows])

    def test_a_deletion_right_after_a_merge_is_a_deletion_case(self) -> None:
        for content in (None, b"original bytes"):
            with self.subTest(attachment=content is not None):
                inventory, text_field, files = self.inventory(self.a, f"Merged {content is not None}")
                if content is None:
                    item = self.item(self.a, inventory, text_field, "x")
                    self.a.bind()
                    self.b.bind()
                else:
                    item = self.with_file(self.a, inventory, text_field, files, "x", content)
                    self.a.run()
                    self.b.run()
                attached = self.a.sql("SELECT id FROM inventory_attachments WHERE item_id = ?", (item,))
                for device, value in ((self.a, "local"), (self.b, "server")):
                    if device is self.a:
                        self.pause(self.a, "generation-changed")
                    shown = device.call("GET", f"/inventories/{inventory}/items/{item}")
                    values = {entry["field_id"]: entry["value"] for entry in shown["values"]} | {text_field: value}
                    device.call("PATCH", f"/inventories/{inventory}/items/{item}", {
                        "expected_revision": shown["revision"],
                        "values": [{"field_id": key, "value": entry} for key, entry in values.items()],
                    })
                self.assertEqual(self.b.run().outcome, "synchronized")
                # The merge binds, but its run ends before anything is sent; then the row is deleted.
                self.a.transport.before.append("/sync/feed")
                job = self.confirm(self.a, "merge")
                self.assertEqual((job.state, job.run["outcome"]), ("succeeded", "interrupted"), job)
                self.assertIn((item,), self.a.sql("SELECT object_id FROM sync_marks WHERE edit_base LIKE '%absent%'"))
                revision = self.a.call("GET", f"/inventories/{inventory}/items/{item}")["revision"]
                self.a.call("DELETE", f"/inventories/{inventory}/items/{item}", {"expected_revision": revision}, 204)
                self.a.originals.cleanup()

                result = self.a.run()
                self.assertEqual((result.outcome, result.cases), ("synchronized", 1))
                self.b.run()
                (case,) = [case for case in self.a.call("GET", "/sync/cases") if case["status"] == "open"]
                self.assertEqual((case["document"]["kind"], case["document"]["deleted_by"]), ("deletion", "proposed"))
                for device in (self.a, self.b):
                    values = device.call("GET", f"/inventories/{inventory}/items/{item}")["values"]
                    self.assertIn("server", [entry["value"] for entry in values])
                    for (attachment,) in attached:
                        self.assertEqual((device.paths.attachments / f"{attachment}.blob").read_bytes(), content)
                self.assertEqual(self.a.sql("SELECT kind, object_id FROM sync_marks"), [])

                self.a.call("POST", f"/sync/cases/{case['id']}/resolution", {
                    "case_version": case["document"]["version"], "choice": "proposed", "numbers": {},
                }, 202)
                self.a.run()
                self.b.run()
                gone = {item, *(attachment for (attachment,) in attached)}
                self.assertFalse(gone & self.server_live())
                for device in (self.a, self.b):
                    self.assertNotIn(item, self.live_items(device))
                    self.assertEqual(device.sql("SELECT id FROM inventory_attachments WHERE deleted_at IS NULL"), [])

    # Take server

    def test_take_server_backs_up_replaces_the_local_data_and_catches_up(self) -> None:
        ids = self.diverged()
        generation = self.a.app.state.sync.runtime.generation
        backups = {entry["filename"] for entry in self.a.call("GET", "/backups")}
        job = self.confirm(self.a, "take-server")
        self.assertEqual((job.state, job.run["outcome"]), ("succeeded", "synchronized"), job)
        created = [entry for entry in self.a.call("GET", "/backups") if entry["filename"] not in backups]
        self.assertEqual([entry["metadata"]["kind"] for entry in created], ["pre-restore"])
        self.assertNotEqual(self.a.app.state.sync.runtime.generation, generation)
        local = self.a.documents()
        self.assertEqual({key: local.get(key) for key in self.server_documents()}, self.server_documents())
        self.assertEqual(self.live_items(self.a), {ids["server_only"], ids["deleted_here"]})
        self.assertNotIn(ids["local_only"], self.server_live())
        self.assertEqual(self.a.sql("SELECT count(*) FROM sync_marks"), [(0,)])
        self.assertEqual(self.a.binding().state, "active")
        # Later server changes arrive by the feed.
        self.b.call("PATCH", f"/inventories/{ids['inventory']}", {"description": "later", "expected_revision": 4})
        self.b.run()
        self.assertEqual(self.a.run().outcome, "synchronized")
        self.assertEqual(self.a.call("GET", f"/inventories/{ids['inventory']}")["description"], "later")

    def test_a_failed_backup_before_take_server_changes_nothing(self) -> None:
        self.diverged()
        before = self.a.documents()
        generation = self.a.app.state.sync.runtime.generation
        with mock.patch("inventory_local.runtime.create_backup", side_effect=OSError("disk full")):
            job = self.confirm(self.a, "take-server")
        self.assertEqual((job.state, job.error["code"]), ("failed", "sync_backup_failed"))
        self.assertEqual(self.a.documents(), before)
        self.assertEqual((self.a.binding().state, self.a.binding().reason), ("paused", "generation-changed"))
        self.assertEqual(self.a.app.state.sync.runtime.generation, generation)

    def describe(self, device: Device, inventory: str, description: str) -> None:
        revision = device.call("GET", f"/inventories/{inventory}")["configuration_revision"]
        device.call("PATCH", f"/inventories/{inventory}", {"description": description, "expected_revision": revision})

    def test_both_replacing_choices_refuse_an_outdated_preview(self) -> None:
        ids = self.diverged()
        for choice in ("take-server", "take-local"):
            with self.subTest(choice):
                preview = self.compare(self.a)
                self.describe(self.b, ids["inventory"], f"meanwhile {choice}")
                self.b.run()
                before, server = self.a.documents(), self.server_documents()
                job = self.confirm(self.a, choice, preview)
                self.assertEqual((job.state, job.error["code"]), ("failed", "sync_preview_outdated"))
                self.assertEqual((self.a.documents(), self.server_documents()), (before, server))
                preview = self.compare(self.a)
                self.describe(self.a, ids["inventory"], f"local again {choice}")
                job = self.confirm(self.a, choice, preview)
                self.assertEqual((job.state, job.error["code"]), ("failed", "sync_preview_outdated"))
                self.assertEqual(self.server_documents(), server)
                self.assertEqual(self.a.binding().reason, "generation-changed")
                self.assertEqual(self.a.sql("SELECT count(*) FROM sync_replacement"), [(0,)])
                self.assertEqual(self.a.call("GET", f"/inventories/{ids['inventory']}")["description"], f"local again {choice}")

    # Routes

    def test_the_routes_are_protected_and_answer_without_the_secret(self) -> None:
        app = local_app(self.a.root / "token", api_token=TOKEN)
        json_body = {"content-type": "application/json"}
        for path in ("/api/sync/comparison", "/api/sync/comparison/x/confirm"):
            for headers in ({}, {"origin": "http://evil.example", "x-inventory-local": "1"}, {"origin": WRITE_HEADERS["origin"]}):
                self.assertEqual(request(app, "POST", path, headers={**headers, **json_body}, body=b"{}")[0], 403, (path, headers))
        status, _, content = request(app, "POST", "/api/sync/comparison", headers={"authorization": f"Bearer {TOKEN}"})
        self.assertEqual((status, json.loads(content)["detail"]["code"]), (409, "sync_not_paired"))
        self.inventory(self.a)
        control = self.control(self.a)

        async def scenario() -> tuple:
            sent: list[dict] = []
            await exchange(self.a.app, "POST", "/api/sync/comparison", sent, headers=WRITE_HEADERS)
            compared = response(sent)
            preview = json.loads(compared[2])
            sent = []
            await exchange(self.a.app, "POST", f"/api/sync/comparison/{preview['id']}/confirm", sent,
                           headers={**WRITE_HEADERS, **json_body}, body=json.dumps({"choice": "connect"}).encode())
            await control.close()
            return compared, response(sent)

        compared, confirmed = asyncio.run(scenario())
        self.assertEqual((compared[0], compared[1]["cache-control"]), (200, "no-store"))
        self.assertEqual(confirmed[0], 202, confirmed)
        self.assertEqual(json.loads(confirmed[2])["choice"], "connect")
        status, _, content = request(self.a.app, "GET", "/api/sync/status")
        answer = json.loads(content)
        self.assertEqual((status, answer["job"]["state"], answer["binding"]["state"]), (200, "succeeded", "active"))
        self.assertTrue(answer["device_name"])
        self.assertNotIn(self.a.paired.credential.split(".")[1], content.decode())


class SqliteComparisonTests(ComparisonTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresComparisonTests(ComparisonTests, PostgresDatabase, unittest.TestCase):
    pass
