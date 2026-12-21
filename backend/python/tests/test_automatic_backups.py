"""Automatic backups: calendar periods, the shared ledger and settings documents, scheduling and routes."""

import asyncio
import json
import os
import time
import unittest
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from asgi import MIGRATIONS, PORT, WRITE_HEADERS, local_app, request
from inventory_domain.automatic_backups import (
    automatic_backup_due, automatic_backup_period, empty_automatic_state, parse_automatic_state,
)
from inventory_domain.backups import InvalidDocument, backup_filename
from inventory_domain.errors import DomainError, InputError
from inventory_domain.settings import parse_backup_policy_update, parse_settings_document
from inventory_local.automatic import AutomaticBackups, read_automatic_state, write_automatic_state
from inventory_local.backups import BackupCatalog, create_backup
from inventory_local.migration import prepare_database
from inventory_local.paths import LocalPaths
from inventory_local.settings import Settings, initialize_settings

IDENTITY = "6f1a3c1e-2b9d-4c7a-8e5f-0d4b6a9c2e71"


def instant(text: str) -> datetime:
    return datetime.fromisoformat(text)


@contextmanager
def time_zone(name: str) -> Iterator[None]:
    """Interpret local calendar dates in ``name``, as ``TZ`` does for Node."""
    previous = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if previous is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = previous
        time.tzset()


def record(created_at: str, record_id: str = IDENTITY) -> dict:
    return {
        "id": record_id, "created_at": created_at,
        "filename": backup_filename(record_id, created_at), "completed_at": created_at,
    }


class RulesTest(unittest.TestCase):
    def test_periods_use_local_days_and_monday_weeks_across_daylight_saving_and_years(self) -> None:
        with time_zone("Europe/Berlin"):
            self.assertEqual(automatic_backup_period(instant("2026-03-28T23:30:00Z"), "daily"), "2026-03-29")
            self.assertEqual(automatic_backup_period(instant("2026-03-29T21:30:00Z"), "daily"), "2026-03-29")
            self.assertEqual(automatic_backup_period(instant("2026-03-29T22:30:00Z"), "daily"), "2026-03-30")
            self.assertEqual(
                automatic_backup_period(instant("2026-10-25T00:30:00Z"), "daily"),
                automatic_backup_period(instant("2026-10-25T01:30:00Z"), "daily"),
            )
            self.assertEqual(automatic_backup_period(instant("2025-12-29T12:00:00Z"), "weekly"), "2025-12-29")
            self.assertEqual(automatic_backup_period(instant("2026-01-04T12:00:00Z"), "weekly"), "2025-12-29")
            self.assertEqual(automatic_backup_period(instant("2026-01-05T12:00:00Z"), "weekly"), "2026-01-05")
        with time_zone("America/New_York"):
            # Sunday evening local time still belongs to the week that began on Monday.
            self.assertEqual(automatic_backup_period(instant("2026-11-02T03:00:00Z"), "daily"), "2026-11-01")
            self.assertEqual(automatic_backup_period(instant("2026-11-02T03:00:00Z"), "weekly"), "2026-10-26")

    def test_only_recorded_automatic_successes_satisfy_a_period(self) -> None:
        with time_zone("UTC"):
            now = instant("2026-10-28T12:00:00Z")
            daily = {"frequency": "daily", "retention": 2}
            state = empty_automatic_state()
            self.assertTrue(automatic_backup_due(daily, state, now))
            self.assertFalse(automatic_backup_due({"frequency": "disabled", "retention": 2}, state, now))
            state["archives"] = [record("2026-10-28T00:00:00.000Z")]
            self.assertFalse(automatic_backup_due(daily, state, now))
            # A deleted archive still counts through the last success.
            state = {**empty_automatic_state(), "last_success": record("2026-10-26T09:00:00.000Z")}
            self.assertTrue(automatic_backup_due(daily, state, now))
            self.assertFalse(automatic_backup_due({"frequency": "weekly", "retention": 2}, state, now))

    def test_ledger_documents_follow_the_typescript_schema(self) -> None:
        stored = {
            "version": 1, "pending": {"id": IDENTITY, "created_at": "2026-10-28T12:00:00.000Z"},
            "last_success": record("2026-10-27T12:00:00.000Z"), "archives": [record("2026-10-27T12:00:00.000Z")],
            "retention_pending": False, "last_failure": {"at": "2026-10-28T12:00:00Z", "stage": "retention"},
        }
        self.assertEqual(parse_automatic_state(stored), stored)
        for change in (
            {"pending": {"id": IDENTITY, "created_at": "2026-10-28T12:00:00Z"}},
            {"pending": {"id": IDENTITY, "created_at": "2026-10-28T12:00:00.000Z", "kind": "automatic"}},
            {"archives": [record("2026-10-27T12:00:00.000Z"), record("2026-10-26T12:00:00.000Z")]},
            {"archives": [{**record("2026-10-27T12:00:00.000Z"), "filename": "other.zip"}]},
            {"last_failure": {"at": "2026-10-28T12:00:00Z", "stage": "upload"}},
            {"retention_pending": 0},
            {"version": 2},
        ):
            with self.subTest(change=change), self.assertRaises(InvalidDocument):
                parse_automatic_state({**stored, **change})
        with self.assertRaises(InvalidDocument):
            parse_automatic_state({key: value for key, value in stored.items() if key != "last_failure"})

    def test_settings_documents_fill_defaults_and_keep_the_schema_order(self) -> None:
        directory = "C:\\Inventory" if os.name == "nt" else "/srv/inventory"
        document = parse_settings_document({
            "backups": {"retention": 3, "frequency": "weekly"},
            "storage": {"moveFailed": False, "dataDirectory": directory},
            "preferences": {"theme": "dark", "accent": "brand"},
            "version": 1,
        })
        self.assertEqual(json.dumps(document), json.dumps({
            "version": 1, "revision": 0, "preferences": {"theme": "dark", "accent": "turquoise"},
            "storage": {"dataDirectory": directory, "moveFailed": False},
            "backups": {"frequency": "weekly", "retention": 3},
        }))
        self.assertEqual(parse_settings_document({"version": 1, "storage": {"backupsDirectory": "~/backups"}})[
            "storage"], {"backupsDirectory": "~/backups"})
        for invalid in (
            {"version": 2}, {"version": 1, "unknown": True}, {"version": 1, "revision": -1},
            {"version": 1, "preferences": {"accent": "pink"}}, {"version": 1, "storage": {"dataDirectory": "data"}},
            {"version": 1, "storage": None}, {"version": 1, "backups": {"frequency": "hourly", "retention": 2}},
            {"version": 1, "backups": {"frequency": "daily", "retention": 1001}}, [],
        ):
            with self.subTest(document=invalid), self.assertRaises(InvalidDocument):
                parse_settings_document(invalid)

    def test_policy_updates_report_zod_issues(self) -> None:
        self.assertEqual(
            parse_backup_policy_update({"policy": {"frequency": "daily", "retention": 1000}, "expected_revision": 0}),
            {"expected_revision": 0, "policy": {"frequency": "daily", "retention": 1000}},
        )
        with self.assertRaises(InputError) as raised:
            parse_backup_policy_update({"expected_revision": 0, "policy": {"frequency": "daily", "retention": 0}})
        self.assertEqual(
            [(issue.loc, issue.type, issue.msg) for issue in raised.exception.issues],
            [(("policy", "retention"), "too_small", "Too small: expected number to be >=1")],
        )
        with self.assertRaises(InputError) as raised:
            parse_backup_policy_update({"expected_revision": "1", "policy": {"frequency": "hourly", "retention": 2}})
        self.assertEqual([issue.loc for issue in raised.exception.issues], [("expected_revision",), (
            "policy", "frequency")])


class SchedulerFixture(unittest.TestCase):
    """A prepared data root with a daily policy and a controllable UTC clock."""

    def setUp(self) -> None:
        self.enterContext(time_zone("UTC"))
        root = Path(self.enterContext(TemporaryDirectory()))
        self.paths = LocalPaths.for_root(root)
        initialize_settings(self.paths.config_directory / "settings.json")
        self.paths.create_directories()
        prepare_database(self.paths.database, MIGRATIONS)
        self.catalog = BackupCatalog(self.paths)
        self.settings = Settings(self.paths.config_directory / "settings.json")
        self.settings.update_backup_policy({"expected_revision": 0, "policy": {"frequency": "daily", "retention": 2}})
        self.clock = instant("2026-10-28T12:00:00.000Z")
        self.calls: list[str] = []
        self.errors: list[BaseException] = []

    def engine(
        self, create: Callable[[dict], dict] | None = None, exclusive: Callable | None = None,
    ) -> AutomaticBackups:
        async def run(work: Callable) -> bool:
            await work()
            return True

        def created(identity: dict) -> dict:
            self.calls.append(identity["id"])
            return create_backup(self.paths, "automatic", (identity["id"], identity["created_at"]))

        return AutomaticBackups(
            self.paths, self.catalog, self.settings, exclusive or run, create or created, self.errors.append,
            now=lambda: self.clock,
        )

    @staticmethod
    def tick(scheduler: AutomaticBackups) -> None:
        async def check() -> None:
            await scheduler.tick()

        asyncio.run(check())

    def policy(self, frequency: str, retention: int) -> None:
        revision = self.settings.read_backup_policy()["revision"]
        self.settings.update_backup_policy({
            "expected_revision": revision, "policy": {"frequency": frequency, "retention": retention},
        })

    def kinds(self) -> list[str]:
        return sorted(entry["metadata"]["kind"] for entry in self.catalog.list())


class SchedulerTest(SchedulerFixture):
    def test_manual_backups_never_count_and_each_period_is_created_once(self) -> None:
        create_backup(self.paths, "manual", (IDENTITY, "2026-10-28T12:00:00.000Z"))
        create_backup(self.paths, "pre-restore", ("7a2b4d6e-8f01-4c3d-9e5f-1a2b3c4d5e6f", "2026-10-28T12:00:00.000Z"))
        revision = self.settings.read_backup_policy()["revision"]
        scheduler = self.engine()
        self.tick(scheduler)
        self.tick(scheduler)
        self.tick(self.engine())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.settings.read_backup_policy()["revision"], revision)
        self.clock = instant("2026-10-31T12:00:00Z")
        self.tick(scheduler)
        self.assertEqual(len(self.calls), 2)
        self.policy("weekly", 2)
        self.tick(scheduler)
        self.assertEqual(len(self.calls), 2)
        self.clock = instant("2026-11-02T12:00:00Z")
        self.tick(scheduler)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.kinds(), ["automatic", "automatic", "manual", "pre-restore"])
        state = read_automatic_state(self.paths)
        self.assertEqual([entry["id"] for entry in state["archives"]], self.calls[:0:-1])
        self.assertEqual(state["last_success"], state["archives"][0])
        self.assertEqual(self.errors, [])

    def test_failed_attempts_retry_after_five_minutes_and_keep_the_last_success(self) -> None:
        self.policy("daily", 1)
        self.tick(self.engine())
        kept = read_automatic_state(self.paths)["last_success"]
        self.clock = instant("2026-10-29T12:00:00Z")
        attempts = []

        def failing(identity: dict) -> dict:
            attempts.append(identity["id"])
            if len(attempts) == 1:
                raise OSError("Synthetic storage failure")
            return create_backup(self.paths, "automatic", (identity["id"], identity["created_at"]))

        scheduler = self.engine(create=failing)
        self.tick(scheduler)
        status = scheduler.read()
        self.assertEqual((status["last_success"], status["last_failure"]), (
            kept, {"at": "2026-10-29T12:00:00.000Z", "stage": "backup"},
        ))
        self.assertEqual(status["next_retry_at"], "2026-10-29T12:05:00.000Z")
        self.assertEqual(read_automatic_state(self.paths)["last_failure"], status["last_failure"])
        # The interrupted identity stays pending until the retry reconciles it.
        self.assertIsNotNone(read_automatic_state(self.paths)["pending"])
        self.assertEqual([entry["filename"] for entry in self.catalog.list()], [kept["filename"]])
        self.clock = instant("2026-10-29T12:04:59Z")
        self.tick(scheduler)
        self.assertEqual(len(attempts), 1)
        self.clock = instant("2026-10-29T12:05:00Z")
        self.tick(scheduler)
        self.assertEqual(len(attempts), 2)
        status = scheduler.read()
        self.assertEqual((status["last_success"]["id"], status["last_failure"], status["next_retry_at"]), (
            attempts[1], None, None,
        ))
        self.assertIsNone(read_automatic_state(self.paths)["pending"])
        self.assertEqual([entry["metadata"]["id"] for entry in self.catalog.list()], [attempts[1]])
        self.assertEqual(len(self.errors), 1)

    def test_a_clock_moved_back_does_not_postpone_the_retry(self) -> None:
        failures = [OSError("Synthetic storage failure")]

        def failing(identity: dict) -> dict:
            if failures:
                raise failures.pop()
            self.calls.append(identity["id"])
            return create_backup(self.paths, "automatic", (identity["id"], identity["created_at"]))

        scheduler = self.engine(create=failing)
        self.tick(scheduler)
        self.clock = instant("2026-10-28T11:00:00Z")
        self.tick(scheduler)
        self.assertEqual(len(self.calls), 1)

    def test_a_verified_interrupted_publication_is_adopted(self) -> None:
        identity = {"id": IDENTITY, "created_at": "2026-10-28T12:00:00.000Z"}
        write_automatic_state(self.paths, {**empty_automatic_state(), "pending": identity})
        create_backup(self.paths, "automatic", (IDENTITY, identity["created_at"]))
        scheduler = self.engine()
        self.tick(scheduler)
        self.assertEqual(self.calls, [])
        self.assertEqual(scheduler.read()["last_success"]["id"], IDENTITY)
        self.assertIsNone(read_automatic_state(self.paths)["pending"])
        self.assertEqual(len(self.catalog.list()), 1)
        self.assertEqual(os.listdir(self.paths.temp), [])

    def test_a_missing_publication_is_cleared_and_created_again(self) -> None:
        identity = {"id": IDENTITY, "created_at": "2026-10-28T12:00:00.000Z"}
        write_automatic_state(self.paths, {**empty_automatic_state(), "pending": identity})
        self.tick(self.engine())
        self.assertEqual(len(self.calls), 1)
        self.assertNotEqual(read_automatic_state(self.paths)["last_success"]["id"], IDENTITY)

    def test_a_mismatched_pending_publication_keeps_the_manual_archive(self) -> None:
        identity = {"id": IDENTITY, "created_at": "2026-10-28T12:00:00.000Z"}
        write_automatic_state(self.paths, {**empty_automatic_state(), "pending": identity})
        manual = create_backup(self.paths, "manual", (IDENTITY, identity["created_at"]))
        scheduler = self.engine()
        self.tick(scheduler)
        self.assertIsNone(scheduler.read()["last_success"])
        self.assertIsNone(read_automatic_state(self.paths)["pending"])
        self.clock = instant("2026-10-28T12:05:00Z")
        self.tick(scheduler)
        self.assertEqual(len(self.calls), 1)
        self.assertIn((manual["filename"], "manual"), [
            (entry["filename"], entry["metadata"]["kind"]) for entry in self.catalog.list()
        ])

    def test_overlapping_checks_coalesce_and_stop_joins_the_running_check(self) -> None:
        async def scenario() -> None:
            entered, release = asyncio.Event(), asyncio.Event()
            loop = asyncio.get_running_loop()

            def blocked(identity: dict) -> dict:
                loop.call_soon_threadsafe(entered.set)
                asyncio.run_coroutine_threadsafe(release.wait(), loop).result()
                self.calls.append(identity["id"])
                return create_backup(self.paths, "automatic", (identity["id"], identity["created_at"]))

            scheduler = self.engine(create=blocked)
            first, second = scheduler.tick(), scheduler.tick()
            await entered.wait()
            self.assertTrue(scheduler.read()["running"])
            stopping = asyncio.ensure_future(scheduler.stop())
            release.set()
            await asyncio.gather(first, second, stopping)
            self.assertFalse(scheduler.read()["running"])
            self.clock = instant("2026-10-29T12:00:00Z")
            await scheduler.tick()
            self.assertEqual(len(self.calls), 1)
            self.assertIsNotNone(scheduler.read()["last_success"])

        asyncio.run(scenario())

    def test_retention_waits_for_open_downloads_without_another_backup(self) -> None:
        self.policy("daily", 1)
        scheduler = self.engine()
        self.tick(scheduler)
        first = scheduler.read()["last_success"]
        download = self.catalog.download(first["filename"])
        self.clock = instant("2026-10-29T12:00:00Z")
        self.tick(scheduler)
        self.assertEqual(len(self.calls), 2)
        status = scheduler.read()
        self.assertEqual((status["last_failure"]["stage"], status["retention_pending"]), ("retention", True))
        self.assertIsInstance(self.errors[0], ExceptionGroup)
        self.assertEqual(len(self.catalog.list()), 2)
        download.file.close()
        download.release()
        self.clock = instant("2026-10-29T12:05:00Z")
        self.tick(scheduler)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual([entry["filename"] for entry in self.catalog.list()], [status["last_success"]["filename"]])
        status = scheduler.read()
        self.assertEqual((status["last_failure"], status["retention_pending"]), (None, False))
        self.assertEqual(read_automatic_state(self.paths)["archives"], [status["last_success"]])

    def test_retention_skips_changed_archives_and_forgets_deleted_ones(self) -> None:
        self.policy("daily", 1)
        scheduler = self.engine()
        self.tick(scheduler)
        first = scheduler.read()["last_success"]
        (self.paths.backups / first["filename"]).unlink()
        self.clock = instant("2026-10-29T12:00:00Z")
        self.tick(scheduler)
        second = scheduler.read()["last_success"]
        self.assertEqual(read_automatic_state(self.paths)["archives"], [second])
        # A manual archive now occupies a tracked name: it is reported, never deleted.
        (self.paths.backups / second["filename"]).unlink()
        create_backup(self.paths, "manual", (second["id"], second["created_at"]))
        self.clock = instant("2026-10-30T12:00:00Z")
        self.tick(scheduler)
        self.assertEqual(scheduler.read()["last_failure"]["stage"], "retention")
        self.assertIn(second["filename"], [entry["filename"] for entry in self.catalog.list()])
        self.assertEqual(len(self.catalog.list()), 2)


class DocumentTest(SchedulerFixture):
    def test_damaged_ledger_and_settings_are_preserved(self) -> None:
        ledger = self.paths.config_directory / ".automatic-backups.json"
        ledger.write_text("damaged state")
        scheduler = self.engine()
        self.tick(scheduler)
        with self.assertRaises(DomainError) as raised:
            scheduler.read()
        self.assertEqual(raised.exception.code, "backup_schedule_unavailable")
        self.assertEqual(ledger.read_text(), "damaged state")
        self.assertEqual((self.calls, os.listdir(self.paths.backups)), ([], []))
        ledger.unlink()
        settings = self.paths.config_directory / "settings.json"
        settings.write_text('{"version": 2}')
        self.clock = instant("2026-10-28T12:05:00Z")
        self.tick(scheduler)
        with self.assertRaises(DomainError) as raised:
            scheduler.read()
        self.assertEqual(raised.exception.code, "application_settings_unavailable")
        self.assertEqual(settings.read_text(), '{"version": 2}')
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.errors), 2)

    def test_policy_updates_keep_other_settings_and_the_typescript_format(self) -> None:
        settings = self.paths.config_directory / "settings.json"
        settings.write_bytes(
            b'\xef\xbb\xbf{"preferences":{"accent":"rose","language":"de"},"version":1,"revision":4}'
        )
        result = self.settings.update_backup_policy({
            "expected_revision": 4, "policy": {"frequency": "weekly", "retention": 7},
        })
        self.assertEqual(result, {"revision": 5, "policy": {"frequency": "weekly", "retention": 7}})
        self.assertEqual(settings.read_text(), (
            '{\n  "version": 1,\n  "revision": 5,\n  "preferences": {\n    "language": "de",\n'
            '    "accent": "turquoise"\n  },\n  "backups": {\n    "frequency": "weekly",\n'
            '    "retention": 7\n  }\n}\n'
        ))
        self.assertEqual([name for name in os.listdir(self.paths.config_directory) if name.endswith(".tmp")], [])
        with self.assertRaises(DomainError) as raised:
            self.settings.update_backup_policy({
                "expected_revision": 4, "policy": {"frequency": "daily", "retention": 7},
            })
        self.assertEqual(raised.exception.code, "application_settings_conflict")
        settings.write_text(json.dumps({"version": 1, "revision": 2**53 - 1}))
        with self.assertRaises(DomainError) as raised:
            self.settings.update_backup_policy({
                "expected_revision": 2**53 - 1, "policy": {"frequency": "daily", "retention": 7},
            })
        self.assertEqual(raised.exception.message, "The settings revision is exhausted.")

    def test_ledger_writes_match_json_stringify(self) -> None:
        state = {**empty_automatic_state(), "archives": [record("2026-10-27T12:00:00.000Z")]}
        write_automatic_state(self.paths, state)
        self.assertEqual(
            (self.paths.config_directory / ".automatic-backups.json").read_text(),
            json.dumps(state, separators=(",", ":")) + "\n",
        )
        self.assertEqual(read_automatic_state(self.paths), state)


class RouteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.paths = LocalPaths.for_root(self.root)

    def call(self, app, method: str, body: object = None, headers: dict[str, str] | None = None) -> tuple:
        payload = None if body is None else json.dumps(body).encode()
        sent = {**WRITE_HEADERS, "content-type": "application/json"} if headers is None else headers
        status, response_headers, content = request(app, method, "/api/backups/schedule", headers=sent, body=payload)
        return status, response_headers, json.loads(content)

    def test_schedule_routes_validate_input_and_revisions(self) -> None:
        app = local_app(self.root)
        status, headers, body = self.call(app, "GET", headers={})
        self.assertEqual((status, headers["cache-control"]), (200, "no-store"))
        self.assertEqual(json.dumps(body), json.dumps({
            "revision": 0, "policy": {"frequency": "disabled", "retention": 10}, "running": False,
            "last_success": None, "last_failure": None, "retention_pending": False, "next_retry_at": None,
        }))
        disabled = {"expected_revision": 0, "policy": {"frequency": "disabled", "retention": 3}}
        self.assertEqual(self.call(app, "PUT", disabled, headers={"content-type": "application/json"})[0], 403)
        status, _, body = self.call(app, "PUT", {"expected_revision": 0, "policy": {"frequency": "daily", "retention": 0}})
        self.assertEqual((status, body["detail"][0]["loc"]), (422, ["body", "policy", "retention"]))
        status, headers, body = self.call(app, "PUT", disabled)
        self.assertEqual((status, headers["cache-control"], body["revision"], body["policy"]), (
            200, "no-store", 1, disabled["policy"],
        ))
        status, _, body = self.call(app, "PUT", disabled)
        self.assertEqual((status, body["detail"]["code"]), (409, "application_settings_conflict"))
        (self.paths.config_directory / ".automatic-backups.json").write_text("[]")
        status, _, body = self.call(app, "GET", headers={})
        self.assertEqual((status, body["detail"]["code"]), (503, "backup_schedule_unavailable"))
        self.assertEqual(os.listdir(self.paths.backups), [])

    def test_startup_and_saved_schedules_run_due_checks(self) -> None:
        config = self.root / "config"
        config.mkdir()
        (config / "settings.json").write_text(json.dumps({"version": 1, "backups": {"frequency": "daily", "retention": 2}}))

        async def served(app, scenario: Callable) -> None:
            received: asyncio.Queue[dict] = asyncio.Queue()
            sent: asyncio.Queue[dict] = asyncio.Queue()
            await received.put({"type": "lifespan.startup"})
            lifespan = asyncio.create_task(app({"type": "lifespan", "asgi": {"version": "3.0"}}, received.get, sent.put))
            self.assertEqual((await sent.get())["type"], "lifespan.startup.complete")
            await scenario(app)
            await received.put({"type": "lifespan.shutdown"})
            self.assertEqual((await sent.get())["type"], "lifespan.shutdown.complete")
            await lifespan

        async def call(app, method: str, body: object = None) -> tuple[int, dict]:
            content = b"" if body is None else json.dumps(body).encode()
            headers = [(b"host", f"127.0.0.1:{PORT}".encode()), (b"content-length", str(len(content)).encode())]
            if body is not None:
                headers += [(name.encode(), value.encode()) for name, value in WRITE_HEADERS.items()]
                headers.append((b"content-type", b"application/json"))
            messages: list[dict] = []

            async def receive() -> dict:
                return {"type": "http.request", "body": content, "more_body": False}

            async def send(message: dict) -> None:
                messages.append(message)

            await app({
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
                "scheme": "http", "path": "/api/backups/schedule", "raw_path": b"/api/backups/schedule",
                "query_string": b"", "root_path": "", "headers": headers, "client": ("127.0.0.1", 50000),
                "server": ("127.0.0.1", PORT),
            }, receive, send)
            return messages[0]["status"], json.loads(b"".join(message.get("body", b"") for message in messages[1:]))

        async def started(app) -> None:
            # The startup check completes before requests are served.
            status, body = await call(app, "GET")
            self.assertEqual((status, body["running"]), (200, False))
            self.assertIsNotNone(body["last_success"])
            status, body = await call(app, "PUT", {
                "expected_revision": body["revision"], "policy": {"frequency": "disabled", "retention": 2},
            })
            self.assertEqual(status, 200)

        asyncio.run(served(local_app(self.root), started))
        self.assertEqual([entry["metadata"]["kind"] for entry in BackupCatalog(self.paths).list()], ["automatic"])
        (config / ".automatic-backups.json").unlink()

        async def saved(app) -> None:
            status, body = await call(app, "GET")
            self.assertEqual((status, body["last_success"]), (200, None))
            status, _ = await call(app, "PUT", {
                "expected_revision": body["revision"], "policy": {"frequency": "weekly", "retention": 2},
            })
            self.assertEqual(status, 200)
            runtime = next(entry.kwargs["runtime"] for entry in app.user_middleware if "runtime" in entry.kwargs)

            async def paused() -> None:
                while not runtime.paused:
                    await asyncio.sleep(0)

            # The saved schedule starts a check; later requests wait until it has completed.
            await asyncio.wait_for(paused(), 30)
            status, body = await call(app, "GET")
            self.assertEqual((status, body["running"]), (200, False))
            self.assertIsNotNone(body["last_success"])

        asyncio.run(served(local_app(self.root), saved))
        kinds = [entry["metadata"]["kind"] for entry in BackupCatalog(self.paths).list()]
        self.assertEqual(kinds, ["automatic", "automatic"])
        self.assertIsNotNone(read_automatic_state(self.paths)["last_success"])
