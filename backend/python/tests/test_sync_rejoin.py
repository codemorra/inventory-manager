"""Take local, rejoin, server change, disconnect and earlier conflicts, against the real Sync server app."""

import asyncio
import io
import json
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import text

from asgi import WRITE_HEADERS, local_app, request
from inventory_local.database import connect
from inventory_local.device_credentials import DeviceCredential
from inventory_server import accounts, backups, devices, restores, sync_compaction
from inventory_server.api import Access
from inventory_server.app import create_app
from inventory_server.configuration import ServerConfiguration
from inventory_server.database import create_database_engine, prepare_database
from inventory_server.files import FileStore
from inventory_server.root import ServerPaths, create_directories
from inventory_server.transfers import TransferSlots
from server_dialects import PostgresDatabase, SqliteDatabase, requires_postgresql
from test_sync_client import ORIGIN, Device, ServerTransport
from test_sync_comparison import ComparisonFixture

OTHER = "https://other.test"


class RejoinTests(ComparisonFixture):
    """Three devices of one account; mixed with a database class."""

    def setUp(self) -> None:
        super().setUp()
        self.c = Device(self, "Tablet")

    def shared(self) -> tuple[str, str, str, str]:
        """A publishes an inventory with one row; B and C bind to it. Returns inventory, fields and row."""
        inventory, text_field, files = self.inventory(self.a)
        item = self.item(self.a, inventory, text_field, "one")
        self.assertEqual(self.a.bind().outcome, "synchronized")
        for device in (self.b, self.c):
            self.assertEqual(device.bind().outcome, "synchronized")
        return inventory, text_field, files, item

    def edit(self, device: Device, inventory: str, item: str, field: str, value: str) -> None:
        revision = device.call("GET", f"/inventories/{inventory}/items/{item}")["revision"]
        device.call("PATCH", f"/inventories/{inventory}/items/{item}", {
            "expected_revision": revision, "values": [{"field_id": field, "value": value}],
        })

    def value(self, device: Device, inventory: str, item: str, field: str) -> object:
        values = device.call("GET", f"/inventories/{inventory}/items/{item}")["values"]
        return {entry["field_id"]: entry["value"] for entry in values}.get(field)

    def disconnect(self, device: Device) -> dict:
        self.control(device)
        return device.call("POST", "/sync/disconnect")

    def generation(self) -> int:
        with self.db.connect() as connection:
            return connection.execute(
                text("SELECT generation FROM account_data WHERE account_id = :a"), {"a": self.home.id},
            ).scalar_one()

    @staticmethod
    def sequences(db, device_id: str) -> dict[int, int]:
        """The last sequence the server applied for the device, by generation."""
        with db.connect() as connection:
            rows = connection.execute(text(
                "SELECT generation, last_sequence FROM sync_devices WHERE device_id = :d"
            ), {"d": device_id}).all()
        return dict(rows)

    def proposed(self, device: Device) -> list[object]:
        """Values the stored cases keep as the device's alternatives."""
        return [unit.get("proposed") for case in device.cases() for unit in case["withheld"]]

    # Take local

    def test_take_local_moves_the_others_to_a_comparison_that_keeps_their_pending_changes(self) -> None:
        inventory, text_field, files, item = self.shared()
        self.disconnect(self.a)
        self.edit(self.a, inventory, item, text_field, "from a")
        added = self.with_file(self.a, inventory, text_field, files, "added by a", b"a's original")
        # C edits offline before the replacement.
        self.edit(self.c, inventory, item, text_field, "from c")
        preview = self.compare(self.a)
        self.assertEqual(preview["mode"], "choose")
        self.assertEqual(preview["counts"]["item"]["different"], 1)
        job = self.confirm(self.a, "take-local", preview)
        self.assertEqual((job.state, job.run["outcome"]), ("succeeded", "synchronized"), job)
        self.assertEqual(self.generation(), 2)
        self.assertEqual(self.a.binding().generation, 2)
        self.assertEqual(self.a.sql("SELECT count(*) FROM sync_replacement"), [(0,)])
        self.assertEqual(json.loads(self.server_documents()[item])["cells"][text_field], "from a")
        (backup,) = backups.list_backups(self.root / "backups")
        self.assertEqual((backup.manifest["kind"], backup.manifest["origin"]), ("account", "pre-replacement"))
        # B writes online after the replacement; both others pause and keep their changes.
        self.edit(self.b, inventory, item, text_field, "from b")
        for device in (self.b, self.c):
            result = device.run()
            self.assertEqual((result.outcome, result.code), ("paused", "generation-changed"))
            self.assertEqual(device.sql("SELECT count(*) FROM sync_marks WHERE kind = 'item'"), [(1,)])
            status = asyncio.run(self.control(device).status())
            self.assertTrue(status["binding"]["rejoin"])
            job = self.confirm(device, "merge")
            self.assertEqual((job.state, job.run["outcome"]), ("succeeded", "synchronized"), job)
            self.assertEqual(device.binding().generation, 2)
            self.assertIn(added, self.live_items(device))
        self.assertEqual(self.a.run().outcome, "synchronized")
        self.assertEqual(self.b.run().outcome, "synchronized")
        # The server keeps A's value; B's and C's changes are the alternatives of creation cases.
        self.assertEqual(json.loads(self.server_documents()[item])["cells"][text_field], "from a")
        alternatives = json.dumps(self.proposed(self.a))
        self.assertIn("from b", alternatives)
        self.assertIn("from c", alternatives)
        for device in (self.a, self.b, self.c):
            self.assertEqual(self.value(device, inventory, item, text_field), "from a")

    def test_a_lost_activation_answer_is_resolved_after_a_restart(self) -> None:
        inventory, text_field, _files, item = self.shared()
        self.disconnect(self.a)
        self.edit(self.a, inventory, item, text_field, "from a")
        preview = self.compare(self.a)
        self.a.transport.lose.append("replacements/activate")
        self.a.transport.before.append("sync/replacements?")
        job = self.confirm(self.a, "take-local", preview)
        self.assertEqual((job.state, job.error["code"]), ("failed", "server_unreachable"))
        self.assertEqual(self.a.sql("SELECT phase FROM sync_replacement"), [("activating",)])
        self.service.join()
        # A new process on the same data finds the record and binds to the new generation.
        restarted = local_app(self.a.root)
        control = self.control(self.a, restarted)
        result = asyncio.run(control.runner.run())
        self.assertEqual(result.outcome, "synchronized", result)
        self.assertEqual(self.a.binding().generation, 2)
        self.assertEqual(self.a.sql("SELECT count(*) FROM sync_replacement"), [(0,)])
        self.assertEqual(json.loads(self.server_documents()[item])["cells"][text_field], "from a")

    def test_a_failed_replacement_keeps_the_earlier_binding(self) -> None:
        inventory, text_field, _files, item = self.shared()
        self.disconnect(self.b)
        self.edit(self.b, inventory, item, text_field, "from b")
        self.assertEqual(self.confirm(self.b, "take-local").state, "succeeded")
        self.assertEqual(self.a.run().code, "generation-changed")
        self.service.free_space_reserve = 2**62
        server = self.server_documents()
        job = self.confirm(self.a, "take-local")
        self.assertEqual((job.state, job.error["code"], job.error["reason"]),
                         ("failed", "sync_replacement_failed", "backup-failed"))
        binding = self.a.binding()
        self.assertEqual((binding.state, binding.reason, binding.generation), ("paused", "generation-changed", 1))
        self.assertEqual(self.a.sql("SELECT count(*) FROM sync_replacement"), [(0,)])
        self.assertEqual((self.server_documents(), self.generation()), (server, 2))

    def test_changes_during_the_upload_are_proposed_against_the_uploaded_documents(self) -> None:
        inventory, text_field, _files, item = self.shared()
        self.disconnect(self.a)
        self.edit(self.a, inventory, item, text_field, "staged")
        preview = self.compare(self.a)
        original = self.a.transport.request
        changed = []

        def during_staging(method, path, *, headers=None, body=None, limit):
            answer = original(method, path, headers=headers, body=body, limit=limit)
            if "replacements/stage" in path and not changed:
                changed.append(path)
                self.edit(self.a, inventory, item, text_field, "after the horizon")
            return answer

        self.a.transport.request = during_staging
        job = self.confirm(self.a, "take-local", preview)
        self.assertEqual((job.state, job.run["outcome"]), ("succeeded", "synchronized"), job)
        self.assertEqual(json.loads(self.server_documents()[item])["cells"][text_field], "after the horizon")
        self.assertEqual(self.a.cases(), [])
        self.assertEqual(self.a.sql("SELECT count(*) FROM sync_marks"), [(0,)])

    def test_a_late_batch_of_the_earlier_generation_is_never_sent_or_applied(self) -> None:
        inventory, text_field, files, item = self.shared()
        late = self.b.upload(inventory, files, b"late original")
        revision = self.b.call("GET", f"/inventories/{inventory}/items/{item}")["revision"]
        self.b.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": revision, "values": [
            {"field_id": text_field, "value": "late"}, {"field_id": files, "value": [late]},
        ]})
        self.b.transport.before.append("sync/operations")
        self.assertEqual(self.b.run().code, "transport")
        self.assertEqual(self.b.sql("SELECT state FROM sync_operations"), [("pending",)])
        self.disconnect(self.a)
        self.edit(self.a, inventory, item, text_field, "from a")
        self.assertEqual(self.confirm(self.a, "take-local").state, "succeeded")
        self.b.transport.log.clear()
        self.assertEqual(self.b.run().code, "generation-changed")
        self.assertEqual([entry[1] for entry in self.b.transport.log], ["/api/v1/sync/hello"])
        self.assertEqual(json.loads(self.server_documents()[item])["cells"][text_field], "from a")
        job = self.confirm(self.b, "merge")
        self.assertEqual(job.state, "succeeded", job)
        # The old operation is retired; the change itself is proposed again in the new generation.
        self.assertEqual(self.b.sql("SELECT holder_kind FROM sync_protected_originals WHERE holder_kind = 'operation'"), [])
        self.assertEqual(self.sequences(self.db, self.b.device_id), {1: 0, 2: 1})
        self.assertIn("late", json.dumps(self.proposed(self.b)))

    def test_a_long_offline_phase_beyond_retention_then_a_generation_change(self) -> None:
        inventory, text_field, _files, item = self.shared()
        self.edit(self.c, inventory, item, text_field, "offline")
        for number in range(3):
            self.item(self.b, inventory, text_field, f"online {number}")
            self.b.run()
        sync_compaction.compact_account(self.db, self.home.id, 0, datetime.now(UTC) + timedelta(days=1))
        self.disconnect(self.a)
        self.assertEqual(self.confirm(self.a, "take-local").state, "succeeded")
        self.assertEqual(self.c.run().code, "generation-changed")
        job = self.confirm(self.c, "merge")
        self.assertEqual((job.state, job.run["outcome"]), ("succeeded", "synchronized"), job)
        self.assertIn("offline", json.dumps(self.proposed(self.c)))

    # Server change, disconnect, earlier conflicts

    def test_pairing_with_another_server_pauses_and_the_comparison_runs_against_it(self) -> None:
        inventory, text_field, _files, item = self.shared()
        self.edit(self.a, inventory, item, text_field, "pending")
        self.a.transport.before.append("sync/operations")
        self.assertEqual(self.a.run().code, "transport")
        # A second server of its own.
        root = Path(self.enterContext(TemporaryDirectory()))
        paths = ServerPaths(root)
        create_directories(paths)
        db = create_database_engine(paths, None)
        self.addCleanup(db.dispose)
        prepare_database(db)
        other = accounts.bootstrap(db, "other")
        server = create_app("sync", (), Access(db, FileStore(db, paths, 0), TransferSlots(16)))
        paired = devices.redeem(db, devices.create_pairing_code(db, other.id).code, "Laptop")
        transport = ServerTransport(server, paired.credential)
        control = self.control(self.a)
        control.runner.transport = lambda origin: transport if origin == OTHER else self.a.transport
        control.credentials.hold(DeviceCredential(OTHER, paired.device.id, other.id, paired.credential))
        result = asyncio.run(control.runner.run())
        self.assertEqual((result.outcome, result.code), ("paused", "device-mismatch"))
        self.assertEqual(transport.log, [])
        status = asyncio.run(control.status())
        self.assertTrue(status["binding"]["rejoin"])

        async def connect() -> None:
            preview = await control.compare()
            self.assertEqual(preview["mode"], "connect")
            control.confirm(preview["id"], "connect")
            await control.close()

        asyncio.run(connect())
        self.assertEqual(control.job.state, "succeeded", control.job)
        binding = self.a.binding()
        self.assertEqual((binding.origin, binding.device_id), (OTHER, paired.device.id))
        # The other server received this device's data with its first operation; the first one nothing more.
        self.assertEqual(self.sequences(db, paired.device.id), {1: 1})
        self.assertEqual(self.sequences(self.db, self.a.device_id), {1: 1})
        self.assertEqual(json.loads(self.server_documents()[item])["cells"][text_field], "one")
        self.assertEqual(self.value(self.a, inventory, item, text_field), "pending")

    def file_case(self) -> tuple[str, str]:
        """A stores a content case whose alternative original only B had; returns case ID and attachment ID."""
        inventory, text_field, files, item = self.shared()
        mine = self.a.upload(inventory, files, b"from a")
        revision = self.a.call("GET", f"/inventories/{inventory}/items/{item}")["revision"]
        self.a.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": revision, "values": [
            {"field_id": text_field, "value": "x"}, {"field_id": files, "value": [mine]},
        ]})
        theirs = self.b.upload(inventory, files, b"from b")
        self.b.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": revision, "values": [
            {"field_id": text_field, "value": "x"}, {"field_id": files, "value": [theirs]},
        ]})
        self.a.run()
        self.b.run()
        self.a.run()
        cases = self.a.cases()
        self.assertEqual(len(cases), 1)
        return cases[0]["id"], theirs

    def test_disconnect_keeps_data_cases_and_originals_and_an_earlier_conflict_can_be_dismissed(self) -> None:
        case_id, theirs = self.file_case()
        status, _, content = request(self.a.app, "DELETE", f"/api/sync/cases/{case_id}", headers=WRITE_HEADERS)
        self.assertEqual((status, json.loads(content)["detail"]["code"]), (409, "sync_case_current"))
        before = self.a.documents()
        answer = self.disconnect(self.a)
        self.assertIsNone(answer["binding"])
        self.assertIsNone(answer["credential"]["credential"])
        self.assertIsNone(self.a.app.state.sync_control.credentials.current())
        self.assertEqual(self.a.documents(), before)
        self.assertEqual(self.a.sql("SELECT count(*) FROM sync_marks"), [(0,)])
        cases = self.a.call("GET", "/sync/cases")
        self.assertEqual([(case["id"], case["earlier"]) for case in cases], [(case_id, True)])
        self.assertEqual(self.a.sql("SELECT attachment_id FROM sync_protected_originals"), [(theirs,)])
        self.assertEqual(request(self.a.app, "DELETE", "/api/sync/cases/unknown", headers=WRITE_HEADERS)[0], 404)
        self.assertEqual(request(self.a.app, "DELETE", f"/api/sync/cases/{case_id}")[0], 403)
        self.a.call("DELETE", f"/sync/cases/{case_id}", status=204)
        self.assertEqual(self.a.cases(), [])
        self.assertEqual(self.a.sql("SELECT count(*) FROM sync_protected_originals"), [(0,)])

    # Server restores

    def restore_server(self, archive, drop: bool = False) -> None:
        url = self.url() if self.dialect == "postgresql" else None
        configuration = ServerConfiguration(self.root, url, "127.0.0.1", 0, "INFO", free_space_reserve=0)
        self.db.dispose()
        if drop:
            if self.dialect == "sqlite":
                for suffix in ("", "-wal", "-shm"):
                    (self.paths.database.parent / (self.paths.database.name + suffix)).unlink(missing_ok=True)
            else:
                from inventory_server.schema import metadata
                with self.db.connect() as connection, connection.begin():
                    for table in reversed(metadata.sorted_tables):
                        connection.execute(text(f'DROP TABLE "{table.name}" CASCADE'))
                    connection.execute(text("DROP TABLE alembic_version"))
        restores.restore(configuration, "full", archive, "full", io.StringIO(), None)

    def test_server_restores_end_in_the_comparison(self) -> None:
        inventory, text_field, _files, item = self.shared()
        archive = backups.create_backup(self.db, self.paths, self.root / "backups", "full", None).path
        self.restore_server(archive)
        self.edit(self.a, inventory, item, text_field, "after the restore")
        self.assertEqual(self.a.run().code, "generation-changed")
        job = self.confirm(self.a, "merge")
        self.assertEqual((job.state, job.run["outcome"]), ("succeeded", "synchronized"), job)
        # Without a usable current database the devices come back suspended under new account data.
        self.restore_server(archive, drop=True)
        result = self.b.run()
        self.assertEqual((result.outcome, result.code), ("paused", "unauthorized"))
        devices.resume(self.db, self.home.id, self.b.device_id)
        # "Retry" of a paused binding (K2a) sets it active again.
        with closing(connect(self.b.paths.database)) as db:
            db.execute("UPDATE sync_binding SET state = 'active', reason = NULL")
            db.commit()
        self.assertEqual(self.b.run().code, "foreign-account-data")
        job = self.confirm(self.b, "merge")
        self.assertEqual((job.state, job.run["outcome"]), ("succeeded", "synchronized"), job)
        self.assertEqual(self.value(self.b, inventory, item, text_field), "one")


class SqliteRejoinTests(RejoinTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresRejoinTests(RejoinTests, PostgresDatabase, unittest.TestCase):
    pass

