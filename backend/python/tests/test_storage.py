"""Settings, process configuration and storage relocation, including interrupted moves."""

import argparse
import http.client
import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from asgi import WRITE_HEADERS, local_app, request
from inventory_domain.errors import InputError
from inventory_domain.settings import parse_preferences_update, parse_storage_change
from inventory_local import runtime
from inventory_local.configuration import load_configuration
from inventory_local.database import connect
from inventory_local.paths import LocalPaths
from inventory_local.relocation import MARKER, StorageLocations, complete_storage_relocation
from inventory_local.settings import Settings

BACKEND = Path(__file__).resolve().parents[2]
STEPS = (
    "copied:dataDirectory", "published:dataDirectory", "retired:dataDirectory",
    "copied:backupsDirectory", "published:backupsDirectory", "retired:backupsDirectory",
    "activated", "cleaned:dataDirectory", "cleaned:backupsDirectory",
)


class Crash(BaseException):
    """A simulated process termination that no recovery code handles."""


def issues(parse, body: object) -> list[tuple]:
    with unittest.TestCase().assertRaises(InputError) as raised:
        parse(body)
    return [(issue.loc, issue.type, issue.msg) for issue in raised.exception.issues]


def arguments(**values: object) -> argparse.Namespace:
    return argparse.Namespace(**{"data_root": None, "temp_dir": None, "frontend_dir": None, "port": None, **values})


class RulesTest(unittest.TestCase):
    def test_preference_updates_report_zod_issues(self) -> None:
        self.assertEqual(
            parse_preferences_update({"preferences": {"attachmentWarnings": "hide", "theme": "dark"},
                                      "expected_revision": 2}),
            {"expected_revision": 2, "preferences": {"theme": "dark", "attachmentWarnings": "hide"}},
        )
        self.assertEqual(issues(parse_preferences_update, {"expected_revision": 0, "preferences": {}}), [
            (("preferences",), "value_error", "At least one preference is required."),
        ])
        self.assertEqual(issues(parse_preferences_update, {"expected_revision": 0, "preferences": {"extra": 1}}), [
            (("preferences",), "unrecognized_keys", 'Unrecognized key: "extra"'),
            (("preferences",), "value_error", "At least one preference is required."),
        ])
        self.assertEqual(
            issues(parse_preferences_update, {"preferences": {"language": "fr", "accent": "brand"}}),
            [
                (("expected_revision",), "invalid_type", "Invalid input: expected number, received undefined"),
                (("preferences", "language"), "invalid_value", 'Invalid option: expected one of "system"|"de"|"en"'),
                (("preferences", "accent"), "invalid_value", "Invalid option: expected one of "
                 '"turquoise"|"cyan"|"blue"|"purple"|"orange"|"green"|"slate"'),
            ],
        )

    def test_storage_changes_report_zod_issues(self) -> None:
        self.assertEqual(issues(parse_storage_change, {
            "expected_revision": 0, "dataDirectory": "", "backupsDirectory": "relative",
        }), [
            (("dataDirectory",), "too_small", "Too small: expected string to have >=1 characters"),
            (("dataDirectory",), "value_error", "An absolute storage directory is required."),
            (("backupsDirectory",), "value_error", "An absolute storage directory is required."),
        ])
        self.assertEqual(issues(parse_storage_change, {
            "expected_revision": 0, "dataDirectory": "/" + "x" * 4096, "backupsDirectory": "/a\0b",
        }), [
            (("dataDirectory",), "too_big", "Too big: expected string to have <=4096 characters"),
            (("backupsDirectory",), "value_error", "An absolute storage directory is required."),
        ])
        self.assertEqual(
            parse_storage_change({"expected_revision": 0, "dataDirectory": "~", "backupsDirectory": "~/b"}),
            {"expected_revision": 0, "dataDirectory": "~", "backupsDirectory": "~/b"},
        )

    def test_configuration_reads_the_environment_and_options_win(self) -> None:
        environment = {
            "INVENTORY_DATA_DIR": "~/inventory", "INVENTORY_DB_PATH": "/srv/inventory.db",
            "INVENTORY_FRONTEND_DIR": "/srv/frontend", "INVENTORY_HOST": "127.0.0.1", "INVENTORY_PORT": " 0x1F40 ",
            "INVENTORY_LOG_LEVEL": "debug",
        }
        configuration = load_configuration(arguments(), environment)
        self.assertEqual(configuration.root, Path.home() / "inventory")
        self.assertEqual(configuration.database, Path("/srv/inventory.db"))
        self.assertEqual((configuration.frontend, configuration.port, configuration.log_level), (
            Path("/srv/frontend"), 8000, "DEBUG",
        ))
        chosen = load_configuration(arguments(data_root=Path("/data"), port=0, frontend_dir=Path("/ui"),
                                              temp_dir=Path("/scratch")), environment)
        self.assertEqual((chosen.root, chosen.port, chosen.frontend, chosen.temp), (
            Path("/data"), 0, Path("/ui"), Path("/scratch"),
        ))
        self.assertEqual(load_configuration(arguments(), {}).port, 0)
        self.assertEqual(
            load_configuration(arguments(), {}).host, "127.0.0.1",
        )
        container = load_configuration(arguments(), {"INVENTORY_HOST": "0.0.0.0", "INVENTORY_PUBLIC_PORT": "8080"})
        self.assertEqual((container.host, container.public_port), ("0.0.0.0", 8080))
        for value in ("0", "65536", "http", "80.5"):
            with self.assertRaises(ValueError, msg=value):
                load_configuration(arguments(), {"INVENTORY_PUBLIC_PORT": value})
        for variable, value in (
            ("INVENTORY_DATA_DIR", ""), ("INVENTORY_DATA_DIR", "relative"), ("INVENTORY_DB_PATH", ""),
            ("INVENTORY_FRONTEND_DIR", "frontend"), ("INVENTORY_HOST", "::"), ("INVENTORY_HOST", "localhost"),
            ("INVENTORY_PORT", "0"), ("INVENTORY_PORT", "80.5"), ("INVENTORY_PORT", "port"),
            ("INVENTORY_LOG_LEVEL", "verbose"),
        ):
            with self.subTest(variable=variable, value=value), self.assertRaises(ValueError):
                load_configuration(arguments(), {variable: value})

    def test_overlap_check_fails_instead_of_ignoring_unresolvable_ancestors(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        (root / "file").write_text("not a directory")
        (root / "loop-a").symlink_to(root / "loop-b")
        (root / "loop-b").symlink_to(root / "loop-a")
        base = LocalPaths.for_root(root / "application")
        for blocked in (root / "file" / "data", root / "loop-a" / "data"):
            with self.subTest(blocked=blocked), self.assertRaises(OSError):
                base.located({"dataDirectory": str(blocked)}).validate()
        # Missing parts remain fine, as in TypeScript.
        base.located({"dataDirectory": str(root / "missing" / "deeper")}).validate()
        if os.name != "nt" and os.geteuid() != 0:
            (root / "closed").mkdir(mode=0)
            self.addCleanup((root / "closed").chmod, 0o700)
            with self.assertRaises(PermissionError):
                base.located({"dataDirectory": str(root / "closed" / "data")}).validate()

    def test_layout_rejects_overlapping_locations_including_aliases(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        base = LocalPaths.for_root(root / "application")
        base.validate()
        (root / "alias").symlink_to(root / "application")
        for storage in (
            {"backupsDirectory": str(root / "application" / "data" / "backups")},
            {"dataDirectory": str(root / "application")},
            {"backupsDirectory": str(root / "application" / "temp" / "backups")},
            {"dataDirectory": str(root / "alias" / "config" / "data")},
        ):
            with self.subTest(storage=storage), self.assertRaises(ValueError):
                base.located(storage).validate()
        with self.assertRaises(ValueError):
            LocalPaths.for_root(root / "application", root / "application" / "backups" / "inventory.db").validate()
        moved = base.located({"dataDirectory": "~/elsewhere"})
        self.assertEqual((moved.database, moved.attachments), (
            Path.home() / "elsewhere" / "inventory.db", Path.home() / "elsewhere" / "attachments",
        ))
        fixed = LocalPaths.for_root(root / "application", root / "independent.db").located(
            {"dataDirectory": str(root / "elsewhere")}
        )
        self.assertEqual(fixed.database, root / "independent.db")


class Fixture(unittest.TestCase):
    """A served application root with one row, a saved original and an unrelated backup file."""

    database: Path | None = None

    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.base = LocalPaths.for_root(self.root / "application", self.database)
        self.app = local_app(self.base.root, self.database)
        self.inventory = self.ok("POST", "/inventories", {"name": "Move me"}, 201)
        base = f"/inventories/{self.inventory['id']}"
        self.field = self.ok("POST", f"{base}/fields", {"name": "Files", "field_type": "attachment"}, 201)
        status, _, content = request(self.app, "POST", f"/api{base}/fields/{self.field['id']}/attachments", headers={
            **WRITE_HEADERS, "content-type": "application/octet-stream", "x-file-name": "saved.txt",
        }, body=b"Attachment bytes")
        self.assertEqual(status, 201)
        self.file = json.loads(content)
        self.ok("POST", f"{base}/items", {"values": [{"field_id": self.field["id"], "value": [self.file["id"]]}]}, 201)
        (self.base.backups / "saved.zip").write_text("Existing backup")

    def call(self, method: str, path: str, body: object = None) -> tuple[int, dict[str, str], object]:
        headers = dict(WRITE_HEADERS)
        payload = None
        if body is not None:
            headers["content-type"] = "application/json"
            payload = json.dumps(body).encode()
        status, response_headers, content = request(self.app, method, "/api" + path, headers=headers, body=payload)
        return status, response_headers, json.loads(content) if content else None

    def ok(self, method: str, path: str, body: object = None, status: int = 200) -> object:
        actual, _, result = self.call(method, path, body)
        self.assertEqual(actual, status, result)
        return result

    @property
    def settings(self) -> Settings:
        return Settings(self.base.settings)

    def active(self) -> LocalPaths:
        return self.base.located(self.settings.read_storage_state()["storage"])

    def plan(self, data: str | None = None, backups: str | None = None) -> dict:
        """Journal a move without carrying it out, like a plan saved before a crash."""
        state = self.settings.read_storage_state()
        plan = StorageLocations(self.active(), self.settings).schedule({
            "expected_revision": state["revision"],
            "dataDirectory": data or str(self.root / "new-data"),
            "backupsDirectory": backups or str(self.root / "new-backups"),
        })
        self.assertIsNotNone(plan["pending"])
        return plan

    def restart(self) -> None:
        self.app = local_app(self.base.root, self.database)

    def assert_served(self, paths: LocalPaths) -> None:
        self.assertEqual([entry["name"] for entry in self.ok("GET", "/inventories")], ["Move me"])
        self.assertEqual((paths.attachments / f"{self.file['id']}.blob").read_text(), "Attachment bytes")
        self.assertEqual((paths.backups / "saved.zip").read_text(), "Existing backup")


class SettingsTest(Fixture):
    def test_preferences_merge_at_the_expected_revision_and_keep_other_settings(self) -> None:
        self.plan()
        status, headers, body = self.call("GET", "/application-settings")
        self.assertEqual((status, headers["cache-control"]), (200, "no-store"))
        self.assertEqual(body, {"version": 1, "revision": 1, "preferences": {
            "language": "system", "theme": "system", "accent": "turquoise", "attachmentWarnings": "show",
        }})
        stored = self.settings.read()
        body = self.ok("PATCH", "/application-settings", {"expected_revision": 1, "preferences": {"theme": "dark"}})
        self.assertEqual((body["revision"], body["preferences"]["theme"]), (2, "dark"))
        self.assertEqual(self.settings.read()["storage"], stored["storage"])
        status, headers, body = self.call("PATCH", "/application-settings", {
            "expected_revision": 1, "preferences": {"theme": "light"},
        })
        self.assertEqual((status, headers["cache-control"], body["detail"]), (409, "no-store", {
            "code": "application_settings_conflict",
            "message": "The application settings have changed. Reload them before saving again.",
        }))
        status, _, body = self.call("PATCH", "/application-settings", {"expected_revision": 2, "preferences": {}})
        self.assertEqual((status, body["detail"][0]["loc"]), (422, ["body", "preferences"]))
        self.assertEqual(self.call("PATCH", "/application-settings", None)[0], 422)
        status, _, _ = request(self.app, "PATCH", "/api/application-settings", headers={
            "content-type": "application/json",
        }, body=b'{"expected_revision": 2, "preferences": {"theme": "light"}}')
        self.assertEqual(status, 403)
        self.assertEqual(self.settings.read()["preferences"], {"theme": "dark"})

    def test_damaged_settings_answer_503_and_stay_unchanged(self) -> None:
        self.base.settings.write_text('{"version": 1, "preferences": {"theme": "neon"}}')
        for method, path, body in (
            ("GET", "/application-settings", None), ("GET", "/storage-locations", None),
            ("PATCH", "/application-settings", {"expected_revision": 0, "preferences": {"theme": "dark"}}),
        ):
            status, _, result = self.call(method, path, body)
            self.assertEqual((status, result["detail"]["code"]), (503, "application_settings_unavailable"))
        self.assertEqual(self.base.settings.read_text(), '{"version": 1, "preferences": {"theme": "neon"}}')
        with self.assertRaises(Exception):
            self.restart()


class RelocationTest(Fixture):
    def test_a_planned_move_completes_at_restart_and_removes_the_sources(self) -> None:
        with closing(connect(self.base.database)) as db:
            db.execute("PRAGMA journal_mode = WAL")
        plan = self.plan()
        self.assertEqual(plan["paths"]["dataDirectory"], str(self.base.data))
        self.assertFalse((self.root / "new-data").exists())
        # Planning neither freezes the data nor blocks preference saves.
        self.ok("POST", "/inventories", {"name": "Saved after planning"}, 201)
        self.ok("PATCH", "/application-settings", {"expected_revision": plan["revision"], "preferences": {
            "theme": "dark",
        }})
        self.restart()
        status = self.ok("GET", "/storage-locations")
        self.assertEqual((status["pending"], status["cleanupPending"], status["moveFailed"]), (None, False, False))
        self.assertEqual(status["paths"]["dataDirectory"], str(self.root / "new-data"))
        self.assertEqual(status["paths"]["databasePath"], str(self.root / "new-data" / "inventory.db"))
        self.assertEqual(status["defaults"], {
            "dataDirectory": str(self.base.data), "backupsDirectory": str(self.base.backups),
        })
        moved = self.active()
        self.assertEqual(sorted(entry["name"] for entry in self.ok("GET", "/inventories")), [
            "Move me", "Saved after planning",
        ])
        self.assertEqual((moved.attachments / f"{self.file['id']}.blob").read_text(), "Attachment bytes")
        self.assertFalse(self.base.data.exists() or self.base.backups.exists())
        self.assertEqual(sorted(os.listdir(self.root)), ["application", "new-backups", "new-data"])
        self.assertNotIn(MARKER, os.listdir(moved.data))
        self.assertEqual(self.ok("GET", "/application-settings")["preferences"]["theme"], "dark")

    def test_destinations_are_validated_and_plans_can_be_canceled(self) -> None:
        state = self.ok("GET", "/storage-locations")
        change = {
            "expected_revision": state["revision"], "dataDirectory": str(self.root / "new-data"),
            "backupsDirectory": str(self.root / "new-backups"),
        }
        occupied = self.root / "occupied"
        occupied.mkdir()
        (occupied / "keep.txt").write_text("Keep")
        for update, code in (
            ({"dataDirectory": "relative"}, None),
            ({"dataDirectory": str(self.base.root)}, "storage_location_invalid"),
            ({"backupsDirectory": str(occupied)}, "storage_location_invalid"),
            ({"backupsDirectory": str(self.root / "new-data" / "backups")}, "storage_location_invalid"),
        ):
            status, _, body = self.call("PUT", "/storage-locations", {**change, **update})
            self.assertEqual(status, 422, body)
            if code:
                self.assertEqual(body["detail"]["code"], code)
        plan = self.plan()
        status, _, body = self.call("DELETE", "/storage-locations", {"expected_revision": state["revision"]})
        self.assertEqual((status, body["detail"]["code"]), (409, "application_settings_conflict"))
        status, _, body = self.call("PUT", "/storage-locations", {**change, "expected_revision": plan["revision"]})
        self.assertEqual((status, body["detail"]["code"]), (409, "storage_location_conflict"))
        canceled = self.ok("DELETE", "/storage-locations", {"expected_revision": plan["revision"]})
        self.assertEqual((canceled["pending"], canceled["revision"]), (None, plan["revision"] + 1))
        self.restart()
        self.assertEqual(self.active(), LocalPaths.for_root(self.base.root))
        self.assertFalse((self.root / "new-data").exists())
        self.assertEqual((occupied / "keep.txt").read_text(), "Keep")

    def test_an_occupied_destination_keeps_the_current_storage(self) -> None:
        self.plan()
        (self.root / "new-data").mkdir()
        (self.root / "new-data" / "keep.txt").write_text("Unrelated content")
        with self.assertLogs("inventory_local", "ERROR"):
            self.restart()
        status = self.ok("GET", "/storage-locations")
        self.assertEqual((status["moveFailed"], status["pending"]), (True, None))
        self.assert_served(self.active())
        self.assertEqual(os.listdir(self.root / "new-data"), ["keep.txt"])
        self.assertFalse((self.root / "new-backups").exists())

    def test_a_failed_second_directory_rolls_back_the_first(self) -> None:
        self.plan()
        (self.base.backups / "unsupported-link").symlink_to(self.root / "missing")
        with self.assertLogs("inventory_local", "ERROR"):
            self.restart()
        self.assertTrue(self.ok("GET", "/storage-locations")["moveFailed"])
        self.assertEqual(self.active(), LocalPaths.for_root(self.base.root))
        self.assert_served(self.base)
        self.assertEqual(sorted(os.listdir(self.root)), ["application"])
        self.assertNotIn(MARKER, os.listdir(self.base.data))

    def test_a_changed_copy_rolls_back_both_directories(self) -> None:
        self.plan()

        def fault(step: str) -> None:
            if step == "copied:backupsDirectory":
                stage = next(self.root.glob("new-backups.inventory-move-*"))
                (stage / "saved.zip").write_text("Changed during the copy")

        with self.assertLogs("inventory_local", "ERROR"):
            complete_storage_relocation(self.base, fault=fault, on_failure=lambda error: runtime.logger.error(
                "Storage relocation could not be completed", exc_info=error,
            ))
        self.restart()
        self.assertTrue(self.ok("GET", "/storage-locations")["moveFailed"])
        self.assert_served(self.base)
        self.assertEqual(sorted(os.listdir(self.root)), ["application"])

    def test_every_interruption_completes_after_a_restart(self) -> None:
        for step in STEPS:
            with self.subTest(step=step):
                self.setUp()
                self.plan()

                def crash(reached: str, step: str = step) -> None:
                    if reached == step:
                        raise Crash(step)

                with self.assertRaises(Crash):
                    complete_storage_relocation(self.base, fault=crash)
                self.restart()
                status = self.ok("GET", "/storage-locations")
                self.assertEqual((status["pending"], status["cleanupPending"], status["moveFailed"]), (
                    None, False, False,
                ))
                moved = self.active()
                self.assertEqual(moved.data, self.root / "new-data")
                self.assert_served(moved)
                self.assertEqual(sorted(os.listdir(self.root)), ["application", "new-backups", "new-data"])
                self.assertNotIn(MARKER, os.listdir(moved.data) + os.listdir(moved.backups))
                self.ok("POST", "/inventories", {"name": "After restart"}, 201)

    def test_a_live_switch_keeps_data_files_and_exports_usable(self) -> None:
        base = f"/inventories/{self.inventory['id']}"
        prepared = self.ok("POST", f"{base}/exports", None, 201)
        state = self.ok("GET", "/storage-locations")
        target = {"dataDirectory": str(self.root / "live-data"), "backupsDirectory": str(self.root / "live-backups")}
        moved = self.ok("PUT", "/storage-locations", {"expected_revision": state["revision"], **target})
        self.assertEqual((moved["pending"], moved["moveFailed"]), (None, False))
        self.assertEqual(moved["paths"]["dataDirectory"], target["dataDirectory"])
        self.assertFalse(self.base.data.exists())
        self.assertEqual([entry["id"] for entry in self.ok("GET", "/inventories")], [self.inventory["id"]])
        download = f"/api{base}/fields/{self.field['id']}/attachments/{self.file['id']}/download"
        status, _, content = request(self.app, "GET", download)
        self.assertEqual((status, content), (200, b"Attachment bytes"))
        status, _, _ = request(self.app, "GET", f"/api{base}/exports/{prepared['id']}/download")
        self.assertEqual(status, 200)
        self.ok("POST", "/inventories", {"name": "Created after the switch"}, 201)
        backup = self.ok("POST", "/backups", None, 201)
        self.assertTrue((self.root / "live-backups" / backup["filename"]).is_file())
        # A confirmed move cannot be confirmed again with its old revision.
        status, _, body = self.call("PUT", "/storage-locations", {"expected_revision": state["revision"], **target})
        self.assertEqual((status, body["detail"]["code"]), (409, "application_settings_conflict"))
        restored = self.ok("PUT", "/storage-locations", {"expected_revision": moved["revision"], **moved["defaults"]})
        self.assertEqual((restored["paths"]["dataDirectory"], restored["moveFailed"]), (str(self.base.data), False))
        self.assertEqual(len(self.ok("GET", "/inventories")), 2)
        self.restart()
        self.assertEqual(len(self.ok("GET", "/inventories")), 2)
        self.assertEqual(sorted(os.listdir(self.root)), ["application"])

    def test_a_failed_live_move_is_reported_and_keeps_serving(self) -> None:
        state = self.ok("GET", "/storage-locations")
        target = {"dataDirectory": str(self.root / "live-data"), "backupsDirectory": str(self.base.backups)}
        with (
            mock.patch("inventory_local.relocation._check_database", side_effect=OSError("Synthetic check failure")),
            self.assertLogs("inventory_local", "ERROR"),
        ):
            moved = self.ok("PUT", "/storage-locations", {"expected_revision": state["revision"], **target})
        self.assertEqual((moved["moveFailed"], moved["paths"]["dataDirectory"]), (True, str(self.base.data)))
        self.assert_served(self.base)
        self.assertEqual(sorted(os.listdir(self.root)), ["application"])

    def test_a_failed_reopen_after_a_live_move_stops_requests(self) -> None:
        state = self.ok("GET", "/storage-locations")
        target = {"dataDirectory": str(self.root / "live-data"), "backupsDirectory": str(self.base.backups)}
        with (
            mock.patch.object(runtime, "prepare_database", side_effect=OSError("Synthetic open failure")),
            self.assertLogs("inventory_local", "ERROR") as logged,
        ):
            status, _, _ = self.call("PUT", "/storage-locations", {"expected_revision": state["revision"], **target})
        self.assertEqual(status, 500)
        self.assertIn("Storage could not be reopened", "\n".join(logged.output))
        status, _, body = self.call("GET", "/inventories")
        self.assertEqual((status, body["detail"]["code"]), (503, "application_settings_unavailable"))
        # The move itself was activated; the next start serves the moved data.
        self.restart()
        self.assertEqual(self.active().data, self.root / "live-data")
        self.assert_served(self.active())


class FixedDatabaseTest(Fixture):
    def setUp(self) -> None:
        self.database = Path(self.enterContext(TemporaryDirectory())).resolve() / "independent.db"
        super().setUp()

    def test_an_explicit_database_stays_fixed_while_backups_move(self) -> None:
        state = self.ok("GET", "/storage-locations")
        self.assertFalse(state["dataMovable"])
        self.assertEqual(state["paths"]["databasePath"], str(self.database))
        status, _, body = self.call("PUT", "/storage-locations", {
            "expected_revision": state["revision"], "dataDirectory": str(self.root / "new-data"),
            "backupsDirectory": str(self.root / "new-backups"),
        })
        self.assertEqual((status, body["detail"]["code"]), (409, "storage_location_conflict"))
        moved = self.ok("PUT", "/storage-locations", {
            "expected_revision": state["revision"], "dataDirectory": state["paths"]["dataDirectory"],
            "backupsDirectory": str(self.root / "new-backups"),
        })
        self.assertEqual(moved["paths"]["backupsDirectory"], str(self.root / "new-backups"))
        self.assertEqual(moved["paths"]["databasePath"], str(self.database))
        self.restart()
        self.assert_served(self.active())
        with closing(connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM inventories").fetchone()[0], 1)


class ProcessTest(unittest.TestCase):
    def test_environment_variables_configure_the_process(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        environment = {
            **os.environ, "INVENTORY_DATA_DIR": str(root / "application"),
            "INVENTORY_DB_PATH": str(root / "independent.db"), "INVENTORY_HOST": "127.0.0.1",
        }
        command = [sys.executable, "-m", "inventory_local", "--temp-dir", str(root / "scratch")]
        with subprocess.Popen(
            command, cwd=BACKEND / "python", env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        ) as process:
            try:
                with ThreadPoolExecutor(max_workers=1) as threads:
                    ready = threads.submit(process.stdout.readline)
                    try:
                        port = json.loads(ready.result(timeout=15))["port"]
                    except BaseException:
                        process.kill()
                        raise
                with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                    client.request("GET", "/api/storage-locations")
                    state = json.load(client.getresponse())
            finally:
                process.terminate()
                process.communicate(timeout=10)
        self.assertEqual(state["paths"], {
            "dataDirectory": str(root / "application" / "data"),
            "backupsDirectory": str(root / "application" / "backups"),
            "databasePath": str(root / "independent.db"),
            "settingsPath": str(root / "application" / "config" / "settings.json"),
            "logsDirectory": str(root / "application" / "logs"), "tempDirectory": str(root / "scratch"),
        })
        self.assertFalse(state["dataMovable"])
        failed = subprocess.run(
            [sys.executable, "-m", "inventory_local"], cwd=BACKEND / "python",
            env={**environment, "INVENTORY_HOST": "192.168.1.5"}, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(failed.returncode, 1)
        self.assertIn("listens only on 127.0.0.1 or, in a container, on 0.0.0.0", failed.stderr)


if __name__ == "__main__":
    unittest.main()
