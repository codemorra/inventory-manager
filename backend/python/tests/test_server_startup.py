"""Verify the server profiles: configuration, root checks, closed routes, readiness and process start."""

import argparse
import http.client
import json
import logging
import os
import shutil
import ssl
import signal
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy.engine import URL, make_url

from inventory_server.api import Access
from inventory_server.app import create_app as create_server_app
from inventory_server.configuration import (
    DEFAULT_PORT, ServerConfiguration, check_exposure, check_tls_files, load_configuration, parse_database_url,
)
from inventory_server.database import create_database_engine
from inventory_server.health import Check, readiness_checks
from inventory_server.logs import LOG_FILE, configure_logging
from inventory_server.root import LOCAL_MARKERS, ServerPaths, check_root, create_directories, hold_root_lock

from asgi import request

PYTHON = Path(__file__).resolve().parents[1]
PASSWORD = "s3cret-pass"
LOCAL_ROUTES = (
    "/api/health", "/health", "/inventories", "/api/inventories", "/backups", "/storage-locations",
    "/application-update", "/application-settings", "/backup-restores", "/docs", "/openapi.json", "/",
)


def arguments(**values) -> argparse.Namespace:
    return argparse.Namespace(**{
        "data_root": None, "host": None, "port": None, "log_level": None, "tls_cert_file": None, "tls_key_file": None,
        "free_space_reserve": None, "max_transfers": None, "feed_retention_days": None,
        "backup_directory": None, **values,
    })


def make_certificate(folder: Path) -> tuple[Path, Path]:
    """A self-signed certificate for 127.0.0.1 and its owner-only key."""
    certificate, key = folder / "cert.pem", folder / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "1",
         "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", str(key), "-out", str(certificate)],
        check=True, capture_output=True, timeout=30,
    )
    key.chmod(0o600)
    return certificate, key


class ConfigurationTest(unittest.TestCase):
    def test_options_win_over_variables_and_defaults_apply(self) -> None:
        environment = {"INVENTORY_DATA_DIR": "/srv/a", "INVENTORY_PORT": "9000", "INVENTORY_HOST": "10.0.0.1"}
        defaults = load_configuration(arguments(), {"INVENTORY_DATA_DIR": "/srv/a"})
        self.assertEqual((defaults.host, defaults.port, defaults.log_level), ("127.0.0.1", DEFAULT_PORT, "INFO"))
        self.assertEqual((defaults.free_space_reserve, defaults.max_transfers, defaults.feed_retention_days), (1024**3, 16, 90))
        self.assertIsNone(defaults.database_url)
        environment.update(INVENTORY_FREE_SPACE_RESERVE="0", INVENTORY_MAX_TRANSFERS="4", INVENTORY_FEED_RETENTION_DAYS="1")
        configured = load_configuration(arguments(), environment)
        self.assertEqual((configured.host, configured.port), ("10.0.0.1", 9000))
        self.assertEqual((configured.free_space_reserve, configured.max_transfers, configured.feed_retention_days), (0, 4, 1))
        limited = load_configuration(arguments(free_space_reserve=5, max_transfers=1024, feed_retention_days=36500), environment)
        self.assertEqual((limited.free_space_reserve, limited.max_transfers, limited.feed_retention_days), (5, 1024, 36500))
        overridden = load_configuration(
            arguments(data_root="/srv/b", port=0, host="::1", log_level="debug"), environment
        )
        self.assertEqual(
            (overridden.root, overridden.port, overridden.host, overridden.log_level),
            (Path("/srv/b"), 0, "::1", "DEBUG"),
        )

    def test_invalid_values_are_rejected(self) -> None:
        base = {"INVENTORY_DATA_DIR": "/srv/a"}
        for args, environment in (
            (arguments(), {}),
            (arguments(), {"INVENTORY_DATA_DIR": "relative/root"}),
            (arguments(), {"INVENTORY_DATA_DIR": ""}),
            (arguments(), {**base, "INVENTORY_PORT": "70000"}),
            (arguments(), {**base, "INVENTORY_PORT": "80x"}),
            (arguments(port=-1), base),
            (arguments(), {**base, "INVENTORY_HOST": ""}),
            (arguments(log_level="LOUD"), base),
            (arguments(), {**base, "INVENTORY_DATABASE_URL": "sqlite:////tmp/x.db"}),
            (arguments(), {**base, "INVENTORY_DATABASE_URL": "mysql://u:p@h/db"}),
            (arguments(), {**base, "INVENTORY_DATABASE_URL": "postgresql://u:p@h"}),
            (arguments(tls_cert_file="/etc/cert.pem"), base),
            (arguments(), {**base, "INVENTORY_TLS_KEY_FILE": "/etc/key.pem"}),
            (arguments(tls_cert_file="cert.pem", tls_key_file="/etc/key.pem"), base),
            (arguments(), {**base, "INVENTORY_TRUSTED_PROXIES": "10.0.0.1,"}),
            (arguments(), {**base, "INVENTORY_TRUSTED_PROXIES": "*"}),
            (arguments(), {**base, "INVENTORY_TRUSTED_PROXIES": "10.0.0.1/8"}),
            (arguments(), {**base, "INVENTORY_FREE_SPACE_RESERVE": "1GiB"}),
            (arguments(free_space_reserve=-1), base),
            (arguments(), {**base, "INVENTORY_MAX_TRANSFERS": "0"}),
            (arguments(max_transfers=1025), base),
            (arguments(), {**base, "INVENTORY_FEED_RETENTION_DAYS": "0"}),
            (arguments(feed_retention_days=36501), base),
        ):
            with self.subTest(args=args, environment=environment), self.assertRaises(ValueError):
                load_configuration(args, environment)

    def test_trusted_proxies_and_tls_files_are_read_from_options_and_variables(self) -> None:
        configured = load_configuration(
            arguments(tls_cert_file="/etc/a.pem"),
            {"INVENTORY_DATA_DIR": "/srv", "INVENTORY_TLS_CERT_FILE": "/etc/b.pem", "INVENTORY_TLS_KEY_FILE": "/etc/k.pem",
             "INVENTORY_TRUSTED_PROXIES": "10.0.0.0/8, 192.0.2.1, ::1"},
        )
        self.assertEqual((configured.tls_cert_file, configured.tls_key_file), (Path("/etc/a.pem"), Path("/etc/k.pem")))
        self.assertEqual(configured.trusted_proxies, ("10.0.0.0/8", "192.0.2.1/32", "::1/128"))
        self.assertTrue(configured.tls)

    def test_only_safe_listeners_are_exposed(self) -> None:
        def configuration(host: str, tls: bool = False, proxies: tuple[str, ...] = ()):
            return ServerConfiguration(
                Path("/srv"), None, host, 8000, "INFO", Path("/c") if tls else None, Path("/k") if tls else None, proxies,
            )

        for allowed, behind_proxy in (
            (configuration("127.0.0.1"), False), (configuration("::1"), False), (configuration("localhost"), False),
            (configuration("0.0.0.0", tls=True), False), (configuration("127.0.0.1", tls=True), False),
            (configuration("0.0.0.0", proxies=("10.0.0.0/8",)), True),
        ):
            with self.subTest(allowed=allowed):
                check_exposure(allowed)
                self.assertEqual(allowed.behind_proxy, behind_proxy)
        for refused in (configuration("0.0.0.0"), configuration("192.0.2.10"), configuration("::")):
            with self.subTest(refused=refused), self.assertRaisesRegex(ValueError, "Plain HTTP"):
                check_exposure(refused)

    @unittest.skipUnless(shutil.which("openssl"), "openssl is not installed")
    @unittest.skipUnless(os.name == "posix", "file modes are POSIX")
    def test_a_tls_key_readable_by_others_or_a_mismatched_pair_is_refused(self) -> None:
        folder = Path(self.enterContext(TemporaryDirectory()))
        certificate, key = make_certificate(folder)
        other = make_certificate(Path(self.enterContext(TemporaryDirectory())))[1]

        def configured(key_file: Path) -> ServerConfiguration:
            return ServerConfiguration(folder, None, "127.0.0.1", 8000, "INFO", certificate, key_file)

        check_tls_files(configured(key))
        key.chmod(0o640)
        with self.assertRaisesRegex(ValueError, "owner only"):
            check_tls_files(configured(key))
        with self.assertRaises(ssl.SSLError):
            check_tls_files(configured(other))

    def test_database_url_uses_psycopg_and_errors_never_repeat_it(self) -> None:
        url = parse_database_url(f"postgresql://inventory:{PASSWORD}@db.example:5433/inventory")
        self.assertEqual((url.drivername, url.host, url.port, url.database), ("postgresql+psycopg", "db.example", 5433, "inventory"))
        self.assertEqual(url.password, PASSWORD)
        self.assertNotIn(PASSWORD, url.render_as_string())
        for value in (f"postgresql://inventory:{PASSWORD}@h:port/db", f"mysql://inventory:{PASSWORD}@h/db", f"nonsense {PASSWORD}"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as caught:
                    parse_database_url(value)
                self.assertNotIn(PASSWORD, str(caught.exception))
                self.assertIsNone(caught.exception.__cause__)


class RootTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.paths = ServerPaths(self.root / "server")

    def test_fresh_root_is_prepared_and_changes_nothing_before_the_checks(self) -> None:
        check_root(self.paths)
        self.assertFalse(self.paths.root.exists())
        create_directories(self.paths)
        for directory in (self.paths.config, self.paths.logs, self.paths.data, self.paths.originals):
            self.assertTrue(directory.is_dir())
        check_root(self.paths)

    def test_local_root_and_files_are_refused(self) -> None:
        self.paths.root.parent.joinpath("file").write_text("x")
        with self.assertRaisesRegex(ValueError, "not a directory"):
            check_root(ServerPaths(self.root / "file"))
        for marker in LOCAL_MARKERS:
            with self.subTest(marker=str(marker)):
                path = self.paths.root / marker
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"")
                with self.assertRaisesRegex(ValueError, "Local profile"):
                    check_root(self.paths)
                path.unlink()
        check_root(self.paths)

    def test_second_holder_of_the_root_is_refused_until_release(self) -> None:
        create_directories(self.paths)
        with hold_root_lock(self.paths):
            with self.assertRaisesRegex(ValueError, "already in use"), hold_root_lock(self.paths):
                pass
        with hold_root_lock(self.paths):
            pass


def create_app(profile: str, checks: tuple[Check, ...], trusted_proxies: tuple[str, ...] = (), https_only: bool = False):
    """The application with a device API on no database (unused by these routes)."""
    return create_server_app(profile, checks, Access(None), trusted_proxies, https_only)


class ApplicationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.paths = ServerPaths(Path(self.enterContext(TemporaryDirectory())))
        create_directories(self.paths)
        self.engine = create_database_engine(self.paths, None)
        self.addCleanup(self.engine.dispose)

    def ready(self, profile: str = "sync", checks: tuple[Check, ...] | None = None) -> tuple[int, dict]:
        app = create_app(profile, checks if checks is not None else readiness_checks(self.paths, self.engine))
        status, headers, body = request(app, "GET", "/health/ready")
        self.assertEqual(headers["cache-control"], "no-store")
        return status, json.loads(body)

    def test_only_health_device_file_and_sync_routes_exist(self) -> None:
        for profile in ("sync",):
            with self.subTest(profile=profile):
                app = create_app(profile, ())
                operations = sorted(
                    (path, method) for path, methods in app.openapi()["paths"].items() for method in methods
                )
                self.assertEqual(operations, [
                    ("/api/v1/device", "get"), ("/api/v1/device/rotate", "post"), ("/api/v1/devices/pair", "post"),
                    ("/api/v1/files/{sha256}", "get"), ("/api/v1/files/{sha256}", "head"),
                    ("/api/v1/sync/confirm", "post"), ("/api/v1/sync/feed", "get"), ("/api/v1/sync/hello", "post"),
                    ("/api/v1/sync/operations", "post"), ("/api/v1/sync/replacements", "get"),
                    ("/api/v1/sync/replacements", "post"), ("/api/v1/sync/replacements/activate", "post"),
                    ("/api/v1/sync/replacements/stage", "post"), ("/api/v1/sync/snapshot", "get"), ("/api/v1/uploads", "post"),
                    ("/api/v1/uploads/{upload_id}", "delete"), ("/api/v1/uploads/{upload_id}", "head"),
                    ("/api/v1/uploads/{upload_id}", "patch"), ("/api/v1/uploads/{upload_id}/complete", "post"),
                    ("/health/live", "get"), ("/health/ready", "get"),
                ])
                self.assertEqual(request(app, "GET", "/health/live")[0::2], (200, b'{"status":"ok"}'))
                for path in LOCAL_ROUTES:
                    for method in ("GET", "POST", "PATCH", "PUT", "DELETE"):
                        status, _, body = request(app, method, path)
                        self.assertEqual((status, json.loads(body)), (404, {"detail": "Not Found"}), (method, path))
                self.assertEqual(request(app, "POST", "/health/live")[0], 405)

    def test_behind_proxies_the_api_needs_a_forwarded_https_scheme(self) -> None:
        app = create_app("sync", (), ("10.0.0.0/8",), https_only=True)
        forwarded = {"x-forwarded-proto": "https", "x-forwarded-for": "198.51.100.7"}
        for client, headers in (("10.0.0.2", {}), ("10.0.0.2", {"x-forwarded-proto": "http"}), ("192.0.2.9", forwarded)):
            with self.subTest(client=client, headers=headers):
                status, response_headers, body = request(app, "GET", "/api/v1/device", headers=headers, client=client)
                self.assertEqual((status, json.loads(body)["detail"]["code"]), (403, "https_required"))
                self.assertEqual(response_headers["cache-control"], "no-store")
        status, response_headers, _ = request(app, "GET", "/api/v1/unknown", headers=forwarded, client="10.0.0.2")
        self.assertEqual((status, response_headers["cache-control"]), (404, "no-store"))
        self.assertEqual(request(app, "GET", "/health/live", client="10.0.0.2")[0], 200)

    def test_api_bodies_are_limited(self) -> None:
        app = create_app("sync", ())
        status, _, body = request(app, "POST", "/api/v1/devices/pair", body=b"x" * (64 * 1024 + 1))
        self.assertEqual((status, json.loads(body)["detail"]["code"]), (413, "body_too_large"))

    def test_readiness_names_each_failing_condition(self) -> None:
        # A new SQLite file has no schema yet; the database itself answers.
        status, body = self.ready("sync")
        self.assertEqual(status, 503)
        self.assertEqual(body["profile"], "sync")
        self.assertEqual(body["checks"], {"database": "ok", "schema": "missing", "storage": "ok", "recovery": "ok"})
        everything_else = tuple(check for check in readiness_checks(self.paths, self.engine) if check.name != "schema")
        schema_ok = (*everything_else, Check("schema", lambda: "ok"))
        self.assertEqual(self.ready(checks=schema_ok)[0], 200)
        self.paths.recovery_marker.write_bytes(b"")
        status, body = self.ready(checks=schema_ok)
        self.assertEqual((status, body["status"], body["checks"]["recovery"]), (503, "unavailable", "pending"))
        self.paths.recovery_marker.unlink()
        self.paths.originals.rmdir()
        with self.assertLogs("inventory_server", "WARNING") as logged:
            status, body = self.ready(checks=schema_ok)
        self.assertEqual((status, body["checks"]["storage"]), (503, "unavailable"))
        self.assertEqual(logged.records[0].check, "storage")

    def test_unreachable_postgresql_reports_unavailable_without_secrets(self) -> None:
        directory = self.paths.logs
        handler = configure_logging(directory, "DEBUG")
        self.addCleanup(logging.getLogger("inventory_server").removeHandler, handler)
        self.addCleanup(handler.close)
        url = make_url(f"postgresql://inventory:{PASSWORD}@127.0.0.1:1/inventory?connect_timeout=2")
        engine = create_database_engine(self.paths, parse_database_url(url.render_as_string(hide_password=False)))
        self.addCleanup(engine.dispose)
        app = create_app("sync", readiness_checks(self.paths, engine))
        status, _, body = request(app, "GET", "/health/ready")
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["checks"]["database"], "unavailable")
        self.assertEqual(json.loads(body)["checks"]["schema"], "unavailable")
        handler.flush()
        text = (directory / LOG_FILE).read_text()
        self.assertNotIn(PASSWORD, text + body.decode())
        self.assertIn("Readiness check failed", text)


class LogTest(unittest.TestCase):
    def test_entries_are_json_lines_with_context(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        handler = configure_logging(directory / "logs", "INFO")
        self.addCleanup(logging.getLogger("inventory_server").removeHandler, handler)
        self.addCleanup(handler.close)
        logger = logging.getLogger("inventory_server.test")
        logger.info("Hello ü", extra={"check": "storage"})
        logger.debug("not written")
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            logger.error("Failed", exc_info=True)
        handler.flush()
        first, second = (json.loads(line) for line in (directory / "logs" / LOG_FILE).read_text().splitlines())
        self.assertEqual((first["level"], first["logger"], first["message"], first["check"]), ("INFO", "inventory_server.test", "Hello ü", "storage"))
        self.assertRegex(first["time"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertIn("RuntimeError: boom", second["exception"])
        self.assertNotIn("exception", first)


class ProcessTest(unittest.TestCase):
    def start(self, profile: str, root: Path, **environment: str) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, "-m", f"inventory_server.{profile}", "--data-root", str(root), "--port", "0"],
            cwd=PYTHON, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment or None,
        )

    def test_the_server_starts_serves_health_and_excludes_a_second_server(self) -> None:
        for profile in ("sync",):
            with self.subTest(profile=profile), TemporaryDirectory() as directory, self.start(profile, Path(directory)) as process:
                try:
                    with ThreadPoolExecutor(max_workers=1) as threads:
                        readiness = json.loads(threads.submit(process.stdout.readline).result(timeout=15))
                    self.assertEqual(
                        (readiness["event"], readiness["profile"], readiness["database"]), ("ready", profile, "initialized")
                    )
                    with closing(http.client.HTTPConnection("127.0.0.1", readiness["port"], timeout=5)) as client:
                        client.request("GET", "/health/live")
                        live = client.getresponse()
                        live.read()
                        self.assertEqual(live.status, 200)
                        client.request("GET", "/health/ready")
                        response = client.getresponse()
                        self.assertEqual(response.status, 200)
                        self.assertEqual(
                            json.load(response)["checks"], {"database": "ok", "schema": "ok", "storage": "ok", "recovery": "ok"}
                        )
                    second = subprocess.run(
                        [sys.executable, "-m", f"inventory_server.{profile}", "--data-root", directory, "--port", "0"],
                        cwd=PYTHON, capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual((second.returncode, second.stdout), (1, ""))
                    self.assertIn("already in use", second.stderr)
                finally:
                    process.terminate()
                    process.wait(timeout=15)
                # Uvicorn re-raises the signal it handled once it has stopped serving.
                self.assertEqual(process.returncode, -signal.SIGTERM)
                messages = [
                    json.loads(line)["message"] for line in (Path(directory) / "logs" / LOG_FILE).read_text().splitlines()
                ]
                # The refused second server logs its failure into the same file.
                self.assertEqual(
                    messages, ["Database prepared", "Application started", "Application startup failed", "Application stopped"]
                )

    def test_startup_fails_closed_without_touching_the_root(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config").mkdir()
            (root / "config" / ".python-local-runtime").write_bytes(b"")
            result = subprocess.run(
                [sys.executable, "-m", "inventory_server.sync", "--data-root", directory],
                cwd=PYTHON, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual((result.returncode, result.stdout), (1, ""))
            self.assertIn("Local profile", result.stderr)
            self.assertEqual(sorted(path.name for path in root.iterdir()), ["config"])
            self.assertEqual(sorted(path.name for path in (root / "config").iterdir()), [".python-local-runtime"])

    def test_local_refuses_a_server_root_without_touching_it(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            create_directories(ServerPaths(root))
            with hold_root_lock(ServerPaths(root)):
                pass
            before = sorted(str(path.relative_to(root)) for path in root.rglob("*"))
            result = subprocess.run(
                [sys.executable, "-m", "inventory_local", "--data-root", directory],
                cwd=PYTHON, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual((result.returncode, result.stdout), (1, ""))
            self.assertIn("server profile", result.stderr)
            self.assertEqual(sorted(str(path.relative_to(root)) for path in root.rglob("*")), before)

    def test_an_unreachable_database_stops_startup_with_a_diagnosis_but_no_secret(self) -> None:
        with TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, "-m", "inventory_server.sync", "--data-root", directory],
                cwd=PYTHON, capture_output=True, text=True, timeout=30,
                env={
                    "INVENTORY_DATABASE_URL": f"postgresql://inventory:{PASSWORD}@127.0.0.1:1/inventory?connect_timeout=2",
                    "PATH": "/usr/bin",
                },
            )
            self.assertEqual((result.returncode, result.stdout), (1, ""))
            self.assertIn("The database cannot be used (OperationalError", result.stderr)
            log = (Path(directory) / "logs" / LOG_FILE).read_text()
            self.assertIn("Application startup failed", log)
            self.assertNotIn(PASSWORD, result.stderr + log)

    def test_a_plain_listener_on_the_network_is_refused_without_touching_the_root(self) -> None:
        with TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, "-m", "inventory_server.sync", "--data-root", directory, "--host", "0.0.0.0"],
                cwd=PYTHON, capture_output=True, text=True, timeout=15,
                env={key: value for key, value in os.environ.items() if key != "INVENTORY_TRUSTED_PROXIES"},
            )
            self.assertEqual((result.returncode, result.stdout), (1, ""))
            self.assertIn("Plain HTTP is only served on a loopback address", result.stderr)
            self.assertEqual(list(Path(directory).iterdir()), [])

    @unittest.skipUnless(shutil.which("openssl"), "openssl is not installed")
    def test_tls_listener_serves_https_only(self) -> None:
        with TemporaryDirectory() as directory, TemporaryDirectory() as keys:
            certificate, key = make_certificate(Path(keys))
            process = subprocess.Popen(
                [sys.executable, "-m", "inventory_server.sync", "--data-root", directory, "--port", "0",
                 "--tls-cert-file", str(certificate), "--tls-key-file", str(key)],
                cwd=PYTHON, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                with ThreadPoolExecutor(max_workers=1) as threads:
                    port = json.loads(threads.submit(process.stdout.readline).result(timeout=20))["port"]
                context = ssl.create_default_context(cafile=str(certificate))
                with closing(http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=10)) as client:
                    client.request("GET", "/health/live")
                    response = client.getresponse()
                    self.assertEqual((response.status, response.read()), (200, b'{"status":"ok"}'))
                with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as plain:
                    with self.assertRaises((http.client.HTTPException, ConnectionError)):
                        plain.request("GET", "/health/live")
                        plain.getresponse().read()
            finally:
                process.terminate()
                process.wait(timeout=15)
                process.stdout.close()
                process.stderr.close()

    def test_invalid_configuration_stops_without_leaking_the_url(self) -> None:
        with TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, "-m", "inventory_server.sync", "--data-root", directory],
                cwd=PYTHON, capture_output=True, text=True, timeout=15,
                env={"INVENTORY_DATABASE_URL": f"mysql://u:{PASSWORD}@h/db", "PATH": "/usr/bin"},
            )
            self.assertEqual((result.returncode, result.stdout), (1, ""))
            self.assertIn("PostgreSQL", result.stderr)
            self.assertNotIn(PASSWORD, result.stderr)
            self.assertEqual(list(Path(directory).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
