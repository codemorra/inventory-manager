"""Scheduled server backups: due times with a controllable clock, run record, retention and the server thread."""

import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from inventory_server import accounts, backups, restores, schedule
from inventory_server.configuration import ServerConfiguration
from inventory_server.database import prepare_database
from inventory_server.root import hold_maintenance_lock
from inventory_server.schedule import Schedule, next_due

from server_dialects import PYTHON, PostgresDatabase, SqliteDatabase, requires_postgresql, serving
from test_server_backups import rewrite

BERLIN = ZoneInfo("Europe/Berlin")


def at(text: str) -> datetime:
    return datetime.fromisoformat(text)


class DueTests(unittest.TestCase):
    """When a scheduled run is due; pure rules with a fixed time zone."""

    def due(self, now: str, **settings) -> datetime | None:
        return next_due(Schedule(enabled=True, **settings), at(now), BERLIN)

    def test_a_disabled_schedule_is_never_due(self) -> None:
        self.assertIsNone(next_due(Schedule(), at("2026-12-21T12:00:00+00:00"), BERLIN))

    def test_a_daily_slot_is_due_until_a_backup_succeeded_in_it(self) -> None:
        # 03:00 in Berlin is 02:00 UTC in winter.
        self.assertEqual(self.due("2026-12-21T12:00:00+00:00"), at("2026-12-21T02:00:00+00:00"))
        self.assertEqual(self.due("2026-12-21T01:00:00+00:00"), at("2026-12-20T02:00:00+00:00"))
        done = {"last_success_at": "2026-12-21T02:00:05.000Z", "last_run_at": "2026-12-21T02:00:05.000Z",
                "last_result": "success"}
        self.assertEqual(self.due("2026-12-21T12:00:00+00:00", **done), at("2026-12-22T02:00:00+00:00"))

    def test_a_slot_missed_during_downtime_runs_once(self) -> None:
        # Last success three days ago: only the current slot is due, once.
        missed = {"last_success_at": "2026-12-18T02:00:00.000Z", "last_result": "success"}
        self.assertEqual(self.due("2026-12-21T12:00:00+00:00", **missed), at("2026-12-21T02:00:00+00:00"))
        caught_up = {"last_success_at": "2026-12-21T12:00:01.000Z", "last_result": "success"}
        self.assertEqual(self.due("2026-12-21T12:00:02+00:00", **caught_up), at("2026-12-22T02:00:00+00:00"))

    def test_a_failed_run_is_retried_after_the_retry_delay(self) -> None:
        failed = {"last_run_at": "2026-12-21T02:00:00.000Z", "last_result": "failure", "last_error": "x"}
        self.assertEqual(self.due("2026-12-21T02:10:00+00:00", **failed), at("2026-12-21T02:30:00+00:00"))

    def test_weekly_and_hourly_intervals(self) -> None:
        # 2026-12-21 is a Monday; weekday 2 is Wednesday.
        self.assertEqual(
            self.due("2026-12-21T12:00:00+00:00", frequency="weekly", weekday=2, time_of_day="04:30"),
            at("2026-12-16T03:30:00+00:00"),
        )
        hourly = {"frequency": "hours", "hours": 6, "last_success_at": "2026-12-21T10:00:00.000Z", "last_result": "success"}
        self.assertEqual(self.due("2026-12-21T12:00:00+00:00", **hourly), at("2026-12-21T16:00:00+00:00"))
        self.assertEqual(self.due("2026-12-21T12:00:00+00:00", frequency="hours", hours=6), at("2026-12-21T12:00:00+00:00"))

    def test_daily_slots_follow_the_local_clock_across_daylight_saving_time(self) -> None:
        # Berlin switches to summer time on 2026-03-29: 03:00 local is 02:00 UTC before and 01:00 UTC after.
        done = {"last_success_at": "2026-03-28T02:00:00.000Z", "last_result": "success"}
        self.assertEqual(self.due("2026-03-28T12:00:00+00:00", **done), at("2026-03-29T01:00:00+00:00"))

    def test_invalid_settings_are_refused(self) -> None:
        for settings, message in (
            ({"frequency": "hours"}, "--hours"), ({"frequency": "weekly"}, "--weekday"),
            ({"time_of_day": "25:00"}, "HH:MM"), ({"time_of_day": "3:00"}, "HH:MM"),
            ({"directory": "relative"}, "absolute"), ({"max_count": 0}, "at least 1"),
        ):
            with self.subTest(settings), self.assertRaisesRegex(ValueError, message):
                schedule.check(Schedule(**settings))


class ScheduleTests:
    """Scheduled runs on a real database; mixed with a database class."""

    def setUp(self) -> None:
        self.setUpDatabase()
        self.db = self.engine()
        prepare_database(self.db)
        self.home = accounts.bootstrap(self.db, "home").id
        self.target = self.root / "backups"
        url = self.url() if self.dialect == "postgresql" else None
        self.configuration = ServerConfiguration(self.root, url, "127.0.0.1", 0, "INFO", free_space_reserve=0)
        self.now = datetime.now(UTC)

    def run_at(self, hours: float = 0) -> str | None:
        return schedule.run_due(self.db, self.paths, self.configuration, self.now + timedelta(hours=hours))

    def scheduled(self) -> list[str]:
        return sorted(
            item.path.name for item in backups.list_backups(self.target)
            if item.manifest and item.manifest["origin"] == "scheduled"
        )

    def test_a_due_run_writes_a_scheduled_full_backup_and_records_it(self) -> None:
        self.assertIsNone(self.run_at())
        schedule.update_settings(self.db, enabled=True, frequency="hours", hours=6)
        self.assertEqual(self.run_at(), "success")
        self.assertIsNone(self.run_at(1))
        state = schedule.load(self.db)
        self.assertEqual((state.last_result, state.last_error), ("success", None))
        self.assertEqual(self.scheduled(), [state.last_backup])
        manifest = backups.verify_backup(self.target / state.last_backup)
        self.assertEqual((manifest["kind"], manifest["origin"]), ("full", "scheduled"))
        self.assertEqual(self.run_at(7), "success")
        self.assertEqual(len(self.scheduled()), 2)

    def test_a_failed_run_is_recorded_and_prunes_nothing(self) -> None:
        schedule.update_settings(self.db, enabled=True, frequency="hours", hours=1)
        for hours in (0, 2, 4):
            self.assertEqual(self.run_at(hours), "success")
        kept = self.scheduled()
        last = schedule.load(self.db).last_backup
        blocker = self.root / "not-a-directory"
        blocker.write_text("")
        schedule.update_settings(self.db, max_count=1, directory=str(blocker / "backups"))
        self.assertEqual(self.run_at(6), "failure")
        state = schedule.load(self.db)
        self.assertEqual((state.last_result, state.last_backup), ("failure", last))
        self.assertIn("NotADirectoryError", state.last_error)
        self.assertEqual(self.scheduled(), kept)
        # Not retried before the retry delay, then again after it.
        self.assertIsNone(self.run_at(6.2))
        schedule.update_settings(self.db, directory=None)
        self.assertEqual(self.run_at(6.6), "success")
        self.assertEqual(self.scheduled(), [schedule.load(self.db).last_backup])

    def test_retention_prunes_only_older_scheduled_backups_of_this_server(self) -> None:
        manual = backups.create_backup(self.db, self.paths, self.target, "full").path
        migration = backups.create_backup(self.db, self.paths, self.target, "full", origin="pre-migration").path
        schedule.update_settings(self.db, enabled=True, frequency="hours", hours=1, max_count=2)
        self.assertEqual(self.run_at(0), "success")
        first = schedule.load(self.db).last_backup
        foreign = self.target / (first[:-12] + "ffffffff.zip")

        def other_server(name: str, data: bytes) -> bytes:
            if name != backups.MANIFEST:
                return data
            manifest = json.loads(data)
            manifest["server_id"] = "00000000-0000-4000-8000-000000000000"
            return json.dumps(manifest).encode()

        rewrite(self.target / first, foreign, other_server)
        damaged = self.target / (first[:-12] + "eeeeeeee.zip")
        damaged.write_bytes(b"not a zip")
        for hours in (2, 4, 6):
            self.assertEqual(self.run_at(hours), "success")
        newest = schedule.load(self.db).last_backup
        names = {path.name for path in self.target.iterdir()}
        self.assertEqual(len([name for name in self.scheduled() if name != foreign.name]), 2)
        self.assertIn(newest, names)
        self.assertNotIn(first, names)
        self.assertTrue(manual.exists() and foreign.exists() and damaged.exists())
        # Max age never removes the backup just written, even far in the future.
        schedule.update_settings(self.db, max_count=None, max_age_days=1)
        self.assertEqual(self.run_at(24 * 30), "success")
        own = [name for name in self.scheduled() if name != foreign.name]
        self.assertEqual(own, [schedule.load(self.db).last_backup])
        self.assertTrue(manual.exists() and migration.exists())

    def test_a_running_backup_or_restore_postpones_the_run(self) -> None:
        schedule.update_settings(self.db, enabled=True, frequency="hours", hours=1)
        with hold_maintenance_lock(self.paths, "backup"):
            self.assertEqual(self.run_at(), "busy")
        self.assertIsNone(schedule.load(self.db).last_run_at)

    def test_the_thread_runs_a_missed_slot_at_once_and_ends_with_the_stop_event(self) -> None:
        schedule.update_settings(self.db, enabled=True)
        stop = threading.Event()
        thread = threading.Thread(
            target=schedule.maintain, args=(self.db, self.paths, self.configuration, stop), kwargs={"interval": 3600},
        )
        thread.start()
        deadline = time.monotonic() + 30
        while schedule.load(self.db).last_result is None and time.monotonic() < deadline:
            time.sleep(0.05)
        stop.set()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(schedule.load(self.db).last_result, "success")
        self.assertEqual(len(self.scheduled()), 1)

    def command(self, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "inventory_server.sync", "--data-root", str(self.root), *arguments],
            cwd=PYTHON, capture_output=True, text=True, timeout=60, env={**os.environ, **self.environment()},
        )

    def test_schedule_commands_change_and_show_the_settings(self) -> None:
        shown = self.command("backup", "schedule", "show")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("enabled: no\ninterval: daily at 03:00 (local time)\n", shown.stdout)
        self.assertIn("next run: -", shown.stdout)
        changed = self.command(
            "backup", "schedule", "set", "--interval", "weekly", "--weekday", "mon", "--time", "04:30", "--max-count", "3",
        )
        self.assertEqual(changed.returncode, 0, changed.stderr)
        self.assertIn("interval: weekly on mon at 04:30 (local time)", changed.stdout)
        self.assertIn("max count: 3", changed.stdout)
        self.assertIn(f"directory: {self.target} (backup directory)", changed.stdout)
        enabled = self.command("backup", "schedule", "enable")
        self.assertIn("enabled: yes", enabled.stdout)
        self.assertNotIn("next run: -", enabled.stdout)
        refused = self.command("backup", "schedule", "set", "--interval", "hours")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("--hours", refused.stderr)
        self.assertEqual(self.command("backup", "schedule", "set", "--time", "4h").returncode, 1)
        self.assertIn("enabled: no", self.command("backup", "schedule", "disable").stdout)
        self.assertEqual(schedule.load(self.db).frequency, "weekly")

    def test_a_full_restore_keeps_the_current_schedule(self) -> None:
        schedule.update_settings(self.db, enabled=True, frequency="hours", hours=12, max_count=5)
        archive = backups.create_backup(self.db, self.paths, self.target, "full").path
        schedule.update_settings(self.db, hours=3, max_count=None)
        before = schedule.load(self.db)
        self.db.dispose()
        restores.restore(self.configuration, "full", archive, "full", io.StringIO())
        self.assertEqual(schedule.load(self.db), before)

    def test_the_server_runs_a_due_backup_after_start(self) -> None:
        schedule.update_settings(self.db, enabled=True)
        with serving("sync", self.root, self.environment()):
            deadline = time.monotonic() + 30
            while schedule.load(self.db).last_result is None and time.monotonic() < deadline:
                time.sleep(0.1)
        self.assertEqual(schedule.load(self.db).last_result, "success")
        self.assertEqual(len(self.scheduled()), 1)


class SqliteScheduleTests(ScheduleTests, SqliteDatabase, unittest.TestCase):
    pass


@requires_postgresql
class PostgresScheduleTests(ScheduleTests, PostgresDatabase, unittest.TestCase):
    pass


if __name__ == "__main__":
    unittest.main()
