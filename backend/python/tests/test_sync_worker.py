"""Automatic sync of the Local backend: the worker's triggers, backoff and resume, with a controllable clock."""

import asyncio
import hashlib
import json
import unittest
from contextlib import closing

from sqlalchemy import text

from asgi import WRITE_HEADERS, exchange, local_app, request, response
from inventory_domain.sync.canonical import canonical_bytes
from inventory_local.database import connect
from inventory_local.sync.engine import RunResult
from inventory_local.sync.transport import Response, TransportError
from inventory_local.sync.worker import BACKOFF_MAX, PERIOD, QUIET, SHORT, START, SyncWorker
from server_dialects import PostgresDatabase, SqliteDatabase, requires_postgresql
from test_sync_client import Device
from test_sync_comparison import ComparisonFixture

BUSY = canonical_bytes({"status": "error", "error": "busy"})


class Offline:
    """A transport without a network."""

    def request(self, method, path, *, headers=None, body=None, limit):
        raise TransportError("offline")


class WorkerTests(ComparisonFixture):
    """The worker of each device's Local app, driven tick by tick; mixed with a database class."""

    def worker(self, device: Device, app=None) -> SyncWorker:
        app = app or device.app
        self.control(device, app)
        worker: SyncWorker = app.state.sync_worker
        worker.clock = lambda: self.now
        return worker

    def tick(self, device: Device, seconds: float = 0.0, app=None) -> RunResult | None:
        """Advance the clock by ``seconds`` and let the device's worker check its triggers once."""
        self.now += seconds
        return asyncio.run(self.worker(device, app).step())

    def bound(self) -> tuple[str, str, str]:
        """A's inventory on both devices, each worker having seen the current change clock."""
        inventory, text_field, files = self.inventory(self.a)
        self.assertEqual(self.a.bind().outcome, "synchronized")
        self.assertEqual(self.b.bind().outcome, "synchronized")
        for device in (self.a, self.b):
            self.assertIsNone(self.tick(device))
        return inventory, text_field, files

    def value(self, device: Device, inventory: str, item: str, field: str) -> object:
        values = device.call("GET", f"/inventories/{inventory}/items/{item}")["values"]
        return next(value["value"] for value in values if value["field_id"] == field)

    def set_binding(self, device: Device, state: str, reason: str | None) -> None:
        with closing(connect(device.paths.database)) as db:
            db.execute("UPDATE sync_binding SET state = ?, reason = ?", (state, reason))
            db.commit()

    def binding_state(self, device: Device) -> tuple[str, str | None]:
        current = device.binding()
        return current.state, current.reason

    def answer(self, device: Device, fragment: str, status: int, headers: dict[str, str], body: bytes) -> None:
        """Answer the next request whose path contains ``fragment`` with a fixed response."""
        original = device.transport.request
        left = [1]

        def answering(method, path, *, headers=None, body=None, limit):
            if fragment in path and left[0]:
                left[0] = 0
                return Response(status, dict(fixed_headers), fixed_body)
            return original(method, path, headers=headers, body=body, limit=limit)

        fixed_headers, fixed_body = headers, body
        device.transport.request = answering

    def status(self, device: Device, app=None) -> dict:
        return asyncio.run((app or device.app).state.sync_control.status())

    def server_has(self, item: str) -> bool:
        return item in self.server_documents()

    # Triggers

    def test_a_change_runs_after_the_quiet_time_and_later_changes_are_bundled_into_that_run(self) -> None:
        inventory, text_field, _files = self.bound()
        sent = self.sent_operations(self.a)
        first = self.item(self.a, inventory, text_field, "first")
        self.assertIsNone(self.tick(self.a, 1))
        self.assertIsNone(self.tick(self.a, QUIET - 1))
        second = self.item(self.a, inventory, text_field, "second")
        # The second change restarts the quiet time.
        self.assertIsNone(self.tick(self.a, 1))
        self.assertIsNone(self.tick(self.a, QUIET - 1))
        result = self.tick(self.a, 1)
        self.assertEqual((result.outcome, result.sent), ("synchronized", 1))
        self.assertEqual(len(sent), 1)
        self.assertLessEqual({first, second}, {change["id"] for change in sent[0]["changes"]})
        self.assertIsNone(self.tick(self.a, QUIET))

    def test_the_periodic_run_brings_remote_changes_and_a_start_run_is_due_shortly_after_the_start(self) -> None:
        inventory, text_field, _files = self.bound()
        item = self.item(self.a, inventory, text_field, "from a")
        self.assertIsNone(self.tick(self.a, 1))
        self.assertEqual(self.tick(self.a, QUIET).outcome, "synchronized")
        worker = self.worker(self.b)
        worker.arm()
        self.assertIsNone(self.tick(self.b, START - 1))
        self.assertEqual(self.tick(self.b, 1).applied, 1)
        self.assertEqual(self.value(self.b, inventory, item, text_field), "from a")
        self.assertEqual(self.status(self.b)["data_version"], 1)
        self.a.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "edited in a"},
        ]})
        self.assertIsNone(self.tick(self.a, 1))
        self.assertEqual(self.tick(self.a, QUIET).outcome, "synchronized")
        self.assertIsNone(self.tick(self.b, PERIOD - 1 - 1 - QUIET))
        self.assertEqual(self.tick(self.b, QUIET + 1).applied, 1)
        self.assertEqual(self.value(self.b, inventory, item, text_field), "edited in a")
        self.assertEqual(self.status(self.b)["data_version"], 2)

    def test_triggers_during_a_run_are_bundled_into_one_follow_up_run(self) -> None:
        inventory, text_field, _files = self.bound()
        worker = self.worker(self.a)
        item = self.item(self.a, inventory, text_field, "before")
        original = self.a.transport.request
        changed: list[str] = []

        def during(method, path, *, headers=None, body=None, limit):
            if path.startswith("/api/v1/sync/operations") and not changed:
                # A local change and two "sync now" requests arrive while the run sends.
                changed.append(self.item(self.a, inventory, text_field, "during"))
                worker.request()
                worker.request()
            return original(method, path, headers=headers, body=body, limit=limit)

        self.a.transport.request = during
        self.assertIsNone(self.tick(self.a, 1))
        self.assertEqual(self.tick(self.a, QUIET).outcome, "synchronized")
        self.assertTrue(self.server_has(item))
        self.assertFalse(self.server_has(changed[0]))
        # One follow-up run sends the change made during the run; then nothing is due.
        self.assertEqual(self.tick(self.a).sent, 1)
        self.assertTrue(self.server_has(changed[0]))
        self.assertIsNone(self.tick(self.a, QUIET))

    def test_the_run_of_a_confirmed_comparison_sets_the_next_periodic_run(self) -> None:
        self.inventory(self.a)
        worker = self.worker(self.a)
        job = self.confirm(self.a, "connect")
        self.assertEqual((job.state, worker.last_run["outcome"]), ("succeeded", "synchronized"))
        self.assertIsNone(self.tick(self.a, PERIOD - 1))
        self.assertEqual(self.tick(self.a, 1).outcome, "synchronized")

    # Backoff

    def test_backoff_doubles_up_to_its_cap_and_success_resets_it(self) -> None:
        self.bound()
        self.a.transport.before = ["/api/v1/sync/hello"] * 7
        worker = self.worker(self.a)
        worker.arm()
        expected = [10.0, 20.0, 40.0, 80.0, 160.0, BACKOFF_MAX, BACKOFF_MAX]
        result = self.tick(self.a, START)
        for step, backoff in enumerate(expected):
            self.assertEqual((result.outcome, result.code, worker.backoff), ("interrupted", "transport", backoff), step)
            self.assertIsNone(self.tick(self.a, backoff - 1))
            result = self.tick(self.a, 1)
        self.assertEqual(result.outcome, "synchronized")
        self.assertIsNone(worker.backoff)
        self.assertIsNone(self.tick(self.a, PERIOD - 1))
        self.assertEqual(self.tick(self.a, 1).outcome, "synchronized")

    def test_a_retry_after_of_a_busy_server_or_a_file_refusal_is_the_minimum_wait(self) -> None:
        inventory, text_field, files = self.bound()
        worker = self.worker(self.a)
        self.answer(self.a, "/api/v1/sync/hello", 503, {"retry-after": "42"}, BUSY)
        worker.request()
        result = self.tick(self.a)
        self.assertEqual((result.outcome, result.code, result.retry_after, worker.backoff), ("interrupted", "busy", 42.0, 10.0))
        self.assertIsNone(self.tick(self.a, 41))
        self.assertEqual(self.tick(self.a, 1).outcome, "synchronized")
        # File protocol: 503 with Retry-After, then 507 without one.
        self.with_file(self.a, inventory, text_field, files, "file", b"original")
        self.answer(self.a, "/api/v1/uploads", 503, {"retry-after": "60"}, b'{"detail":{"code":"busy","message":"x"}}')
        worker.request()
        result = self.tick(self.a)
        self.assertEqual((result.code, result.retry_after), ("busy", 60.0))
        self.assertIsNone(self.tick(self.a, 59))
        self.answer(self.a, "/api/v1/uploads", 507, {}, b'{"detail":{"code":"insufficient_storage","message":"x"}}')
        result = self.tick(self.a, 1)
        self.assertEqual((result.code, result.retry_after, worker.backoff), ("insufficient_storage", None, 20.0))
        self.assertIsNone(self.tick(self.a, 19))
        result = self.tick(self.a, 1)
        self.assertEqual((result.outcome, result.uploaded), ("synchronized", 1))
        self.assertIn(hashlib.sha256(b"original").hexdigest(), {
            json.loads(document).get("sha256") for document in self.server_documents().values()
        })

    def test_sync_now_ignores_the_backoff(self) -> None:
        self.bound()
        self.a.transport.before = ["/api/v1/sync/hello"]
        worker = self.worker(self.a)
        worker.arm()
        self.assertEqual(self.tick(self.a, START).code, "transport")
        self.assertIsNone(self.tick(self.a, 1))
        status = asyncio.run(self.control(self.a).run_now())
        self.assertEqual((status["automatic"]["backoff"], status["automatic"]["enabled"]), (10.0, True))
        self.assertEqual(self.tick(self.a).outcome, "synchronized")
        self.assertIsNone(worker.backoff)

    def test_storage_operations_and_other_sync_work_delay_runs_without_growing_the_backoff(self) -> None:
        inventory, text_field, _files = self.bound()
        worker = self.worker(self.a)
        runtime = worker.runner.runtime
        worker.backoff = 20.0
        self.item(self.a, inventory, text_field, "waiting")
        self.assertIsNone(self.tick(self.a, 1))
        self.now += QUIET

        async def during_operation() -> tuple[RunResult | None, RunResult | None]:
            release = asyncio.Event()
            operation = asyncio.create_task(runtime.attempt(release.wait))
            while not runtime.paused:
                await asyncio.sleep(0)
            held = await worker.step()
            release.set()
            await operation
            return held, await worker.step()

        held, after = asyncio.run(during_operation())
        self.assertIsNone(held)
        self.assertEqual(after.outcome, "synchronized")
        # Other sync work (a comparison job) holds the runner: retried shortly, same backoff.
        worker.backoff = 20.0
        worker.request()
        self.assertTrue(worker.runner._lock.acquire(blocking=False))
        try:
            self.assertEqual(self.tick(self.a).outcome, "unavailable")
        finally:
            worker.runner._lock.release()
        self.assertEqual(worker.backoff, 20.0)
        self.assertIsNone(self.tick(self.a, SHORT - 1))
        self.assertEqual(self.tick(self.a, 1).outcome, "synchronized")

    # Pause, resume, locks

    def test_a_user_pause_persists_across_a_restart_and_resume_runs_at_once(self) -> None:
        inventory, text_field, _files = self.bound()
        status = asyncio.run(self.control(self.a).pause())
        self.assertEqual((status["binding"]["state"], status["binding"]["reason"]), ("paused", "user"))
        self.assertEqual((status["automatic"]["enabled"], status["automatic"]["next_run"]), (False, None))
        item = self.item(self.a, inventory, text_field, "while paused")
        restarted = local_app(self.a.root)
        worker = self.worker(self.a, restarted)
        worker.arm()
        self.assertIsNone(self.tick(self.a, START, restarted))
        self.assertIsNone(self.tick(self.a, PERIOD, restarted))
        self.assertEqual(self.binding_state(self.a), ("paused", "user"))
        self.assertFalse(self.server_has(item))
        status = asyncio.run(self.control(self.a, restarted).resume())
        self.assertEqual((status["binding"]["state"], status["automatic"]["enabled"]), ("active", True))
        self.assertEqual(self.tick(self.a, 0, restarted).outcome, "synchronized")
        self.assertTrue(self.server_has(item))

    def test_pause_resume_and_sync_now_refuse_what_they_cannot_do_and_are_protected(self) -> None:
        def call(path: str, headers: dict | None = None) -> tuple[int, dict]:
            status, _, content = request(self.a.app, "POST", f"/api/sync/{path}", headers=WRITE_HEADERS if headers is None else headers)
            return status, json.loads(content)

        self.assertEqual(call("run")[1]["detail"]["code"], "sync_not_bound")
        self.bound()
        self.control(self.a)
        self.assertEqual(call("pause", {})[0], 403)
        self.set_binding(self.a, "paused", "generation-changed")
        for path in ("run", "pause", "resume"):
            self.assertEqual(call(path), (409, call(path)[1]))
            self.assertEqual(call(path)[1]["detail"]["code"], "sync_rejoin_needed", path)
        self.set_binding(self.a, "paused", "unauthorized")
        self.assertEqual(call("pause")[1]["detail"]["code"], "sync_not_active")
        self.assertEqual(call("run")[1]["detail"]["code"], "sync_not_active")
        # "Retry" after a stop that needs no comparison.
        status, body = call("resume")
        self.assertEqual((status, body["binding"]["state"], body["binding"]["reason"]), (200, "active", None))
        self.assertEqual(call("pause")[1]["binding"]["reason"], "user")
        self.assertEqual(call("pause")[0], 200)

    def test_a_locked_binding_is_checked_again_at_start_and_server_updates_at_each_period(self) -> None:
        self.bound()
        self.set_binding(self.a, "locked", "client-update-required")
        restarted = local_app(self.a.root)
        worker = self.worker(self.a, restarted)
        worker.arm()
        self.assertEqual(self.tick(self.a, START, restarted).outcome, "synchronized")
        self.assertEqual(self.binding_state(self.a), ("active", None))
        # Only once per start for a client update; a server update is checked at every period.
        self.set_binding(self.a, "locked", "client-update-required")
        self.assertIsNone(self.tick(self.a, PERIOD, restarted))
        self.set_binding(self.a, "locked", "server-update-required")
        self.assertEqual(self.tick(self.a, 0, restarted).outcome, "synchronized")
        self.assertEqual(self.binding_state(self.a), ("active", None))

    def test_without_a_credential_nothing_runs_until_one_is_entered(self) -> None:
        inventory, text_field, _files = self.bound()
        # A memory credential is gone after a restart.
        restarted = local_app(self.a.root)
        worker = self.worker(self.a, restarted)
        credentials = worker.runner.credentials
        held = credentials.current()
        credentials.clear()
        worker.arm()
        self.item(self.a, inventory, text_field, "waiting")
        for seconds in (START, QUIET, PERIOD):
            self.now += seconds
            self.assertIsNone(asyncio.run(worker.step()))
        credentials.hold(held)
        self.assertEqual(asyncio.run(worker.step()).outcome, "synchronized")

    # Through the worker

    def test_concurrent_edits_converge_with_a_case_and_originals_through_the_workers(self) -> None:
        inventory, text_field, files = self.bound()
        item = self.item(self.a, inventory, text_field, "x")
        self.assertIsNone(self.tick(self.a, 1))
        self.assertEqual(self.tick(self.a, QUIET).outcome, "synchronized")
        self.worker(self.b).request()
        self.assertEqual(self.tick(self.b).applied, 1)
        self.a.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "a"},
        ]})
        attachment = self.b.upload(inventory, files, b"from b")
        self.b.call("PATCH", f"/inventories/{inventory}/items/{item}", {"expected_revision": 1, "values": [
            {"field_id": text_field, "value": "b"}, {"field_id": files, "value": [attachment]},
        ]})
        for device in (self.a, self.b):
            self.assertIsNone(self.tick(device, 1))
        self.assertEqual(self.tick(self.a, QUIET).outcome, "synchronized")
        result = self.tick(self.b)
        self.assertEqual((result.outcome, result.cases, result.uploaded), ("synchronized", 1, 1))
        self.assertEqual(self.tick(self.a, PERIOD).downloaded, 1)
        for device in (self.a, self.b):
            local = device.documents()
            server = self.server_documents()
            self.assertEqual({key: local.get(key) for key in server}, server)
            self.assertEqual([(case["kind"], case["status"]) for case in device.cases()], [("content", "open")])
        self.assertEqual((self.a.paths.attachments / f"{attachment}.blob").read_bytes(), b"from b")

    def test_a_lost_answer_and_a_restart_lose_nothing_and_send_nothing_twice(self) -> None:
        inventory, text_field, _files = self.bound()
        item = self.item(self.a, inventory, text_field, "once")
        self.a.transport.lose = ["/api/v1/sync/operations"]
        sent = self.sent_operations(self.a)
        self.assertIsNone(self.tick(self.a, 1))
        self.assertEqual(self.tick(self.a, QUIET).code, "transport")
        restarted = local_app(self.a.root)
        worker = self.worker(self.a, restarted)
        worker.arm()
        result = self.tick(self.a, START, restarted)
        self.assertEqual(result.outcome, "synchronized")
        self.assertTrue(self.server_has(item))
        # The restart replays the same operation; the server applied it once.
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1])
        with self.db.connect() as connection:
            applied = connection.execute(
                text("SELECT last_sequence FROM sync_devices WHERE device_id = :d"), {"d": self.a.device_id},
            ).scalar_one()
        self.assertEqual(applied, self.a.binding().last_sequence)
        self.worker(self.b).request()
        self.assertEqual(self.tick(self.b).applied, 1)
        self.assertEqual(self.value(self.b, inventory, item, text_field), "once")

    def test_an_offline_start_keeps_local_work_going_and_shutdown_stops_the_worker(self) -> None:
        inventory, text_field, _files = self.bound()
        restarted = local_app(self.a.root)
        worker = self.worker(self.a, restarted)
        worker.runner.transport = lambda _origin: Offline()

        async def tick(_seconds: float) -> None:
            self.now += 1
            await asyncio.sleep(0.001)

        worker.sleep = tick

        async def scenario() -> tuple[int, dict]:
            received: asyncio.Queue = asyncio.Queue()
            sent: asyncio.Queue = asyncio.Queue()
            await received.put({"type": "lifespan.startup"})
            task = asyncio.create_task(restarted({"type": "lifespan", "asgi": {"version": "3.0"}}, received.get, sent.put))
            self.assertEqual((await sent.get())["type"], "lifespan.startup.complete")
            # Local work answers at once while the worker tries the server in the background.
            messages: list[dict] = []
            await exchange(restarted, "POST", f"/api/inventories/{inventory}/items", messages, body=json.dumps(
                {"values": [{"field_id": text_field, "value": "offline"}]},
            ).encode(), headers={**WRITE_HEADERS, "content-type": "application/json"})
            created = response(messages)[0]
            for _ in range(10000):
                if worker.last_run is not None:
                    break
                await asyncio.sleep(0.001)
            status = await restarted.state.sync_control.status()
            await received.put({"type": "lifespan.shutdown"})
            self.assertEqual((await sent.get())["type"], "lifespan.shutdown.complete")
            await task
            return created, status

        created, status = asyncio.run(scenario())
        self.assertEqual(created, 201)
        automatic = status["automatic"]
        self.assertEqual((automatic["last_run"]["outcome"], automatic["last_run"]["code"]), ("interrupted", "transport"))
        self.assertEqual((automatic["backoff"], automatic["enabled"]), (10.0, True))
        self.assertGreaterEqual(status["pending_changes"], 1)
        self.assertEqual(self.binding_state(self.a), ("active", None))
        self.assertIsNone(worker._task)


class SqliteWorkerTests(WorkerTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresWorkerTests(WorkerTests, PostgresDatabase, unittest.TestCase):
    pass


if __name__ == "__main__":
    unittest.main()
