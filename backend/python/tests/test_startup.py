"""Verify the SQLite and HTTP startup contracts on real database copies."""

import asyncio
import http.client
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import unittest
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi import FastAPI

from inventory_local.__main__ import main

from inventory_local.database import (
    MIGRATION_HISTORY,
    SCHEMA_QUERY,
    IncompatibleDatabase,
    apply_migrations,
    connect,
    load_migrations,
)
from inventory_local.migration import prepare_database


BACKEND = Path(__file__).resolve().parents[2]
FIXTURE = BACKEND / "test" / "fixtures" / "compatibility-1.1.0" / "inventory.db"
MIGRATIONS = load_migrations(BACKEND / "drizzle")
STAMP = "2026-12-15T00:00:00.000Z"


def fingerprint(path: Path) -> tuple[list[tuple], list[tuple]]:
    """Read the schema text and ordered Drizzle journal without modifying the input."""
    with closing(connect(path)) as db:
        return db.execute(SCHEMA_QUERY).fetchall(), db.execute(MIGRATION_HISTORY).fetchall()


def head_fingerprint() -> tuple[list[tuple], list[tuple]]:
    """The fingerprint of a database this version creates."""
    with TemporaryDirectory() as directory:
        path = Path(directory) / "inventory.db"
        prepare_database(path, MIGRATIONS)
        return fingerprint(path)


class DatabaseStartupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "inventory.db"

    def test_new_and_migrated_databases_have_the_same_schema_and_keep_the_drizzle_ledger(self) -> None:
        self.assertEqual(prepare_database(self.path, MIGRATIONS), "initialized")
        source = self.root / "reference.db"
        shutil.copyfile(FIXTURE, source)
        legacy = fingerprint(source)
        self.assertEqual(prepare_database(source, MIGRATIONS, root=self.root, attachments=self.root), "upgraded")
        self.assertEqual(fingerprint(self.path), fingerprint(source))
        self.assertEqual(fingerprint(source)[1], legacy[1])
        self.assertTrue({row[:2] for row in legacy[0]} < {row[:2] for row in fingerprint(source)[0]})
        copied_bytes = source.read_bytes()
        self.assertEqual(prepare_database(source, MIGRATIONS), "existing")
        self.assertEqual(source.read_bytes(), copied_bytes)

    def test_connections_enforce_foreign_keys_without_cascades_and_roll_back_failed_transactions(self) -> None:
        prepare_database(self.path, MIGRATIONS)
        inventory = "INSERT INTO inventories (id, created_at, updated_at, name) VALUES (?, ?, ?, ?)"
        item = "INSERT INTO inventory_items (id, created_at, updated_at, inventory_id) VALUES (?, ?, ?, ?)"
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone(), (1,))
            db.execute(inventory, ("parent", STAMP, STAMP, "Synthetic inventory"))
            db.execute(item, ("child", STAMP, STAMP, "parent"))
            with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY constraint failed"):
                db.execute("DELETE FROM inventories WHERE id = 'parent'")
            db.execute("BEGIN")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(inventory, ("rolled-back", STAMP, STAMP, "Must roll back"))
                db.execute(item, ("orphan", STAMP, STAMP, "missing-inventory"))
            db.execute("ROLLBACK")
            self.assertEqual(db.execute("SELECT id FROM inventories").fetchall(), [("parent",)])

    def test_upgrade_exact_prefix(self) -> None:
        with closing(connect(self.path)) as db:
            apply_migrations(db, MIGRATIONS[:1])
            db.execute(
                "INSERT INTO inventories (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                ("an-old-id", "Legacy inventory", "2026-01-01", "2026-01-01"),
            )
        self.assertEqual(prepare_database(self.path, MIGRATIONS, root=self.root, attachments=self.root), "upgraded")
        self.assertEqual(fingerprint(self.path), head_fingerprint())
        with closing(connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT id FROM inventories").fetchall(), [("an-old-id",)])

    def test_reject_incompatible_schema_and_history_without_writes(self) -> None:
        changes = (
            "CREATE TABLE alembic_version (version_num text)",
            "UPDATE __drizzle_migrations SET hash = 'invalid' WHERE rowid = 1",
        )
        for change in changes:
            with self.subTest(change=change):
                shutil.copyfile(FIXTURE, self.path)
                with closing(connect(self.path)) as db:
                    db.execute(change)
                original = self.path.read_bytes()
                with self.assertRaises(IncompatibleDatabase):
                    prepare_database(self.path, MIGRATIONS)
                self.assertEqual(self.path.read_bytes(), original)


class LocalStartupTest(unittest.TestCase):
    def test_process_binds_and_rejects_another_backend_on_the_same_root(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            command = [sys.executable, "-m", "inventory_local", "--data-root", str(root)]
            with subprocess.Popen(
                command,
                cwd=BACKEND / "python",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as process:
                try:
                    with ThreadPoolExecutor(max_workers=1) as threads:
                        ready_line = threads.submit(process.stdout.readline)
                        try:
                            readiness = json.loads(ready_line.result(timeout=15))
                        except BaseException:
                            process.kill()
                            raise
                    self.assertEqual(readiness["event"], "ready")
                    self.assertEqual(readiness["database"], "initialized")
                    port = readiness["port"]
                    self.assertGreater(port, 0)
                    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                        client.request("GET", "/api/health")
                        healthy = client.getresponse()
                        self.assertEqual(healthy.status, 200)
                        self.assertEqual(json.load(healthy), {"status": "ok"})
                        # A restore replaces the attachment directory, so startup creates it.
                        self.assertTrue((root / "data" / "attachments").is_dir())
                        client.request("GET", "/api/health", headers={"Host": "127.0.0.1:42"})
                        self.assertEqual(client.getresponse().status, 400)
                    second = subprocess.run(
                        command, cwd=BACKEND / "python", capture_output=True, text=True, timeout=15
                    )
                    self.assertNotEqual(second.returncode, 0)
                    self.assertIn("already in use", second.stderr)
                    self.assertEqual(second.stdout, "")
                finally:
                    if process.poll() is None:
                        process.terminate()
                    _, diagnostics = process.communicate(timeout=10)
                if os.name != "nt":
                    self.assertIn("Application shutdown complete", diagnostics)
                    log = (root / "logs" / "inventory-manager.log").read_text(encoding="utf-8")
                    self.assertEqual(
                        [line.split(" ", 3)[1:] for line in log.splitlines() if " inventory_manager " in line], [
                            ["INFO", "inventory_manager", "Application started"],
                            ["ERROR", "inventory_manager", "Application startup failed Traceback (most recent call last):"],
                            ["INFO", "inventory_manager", "Application stopped"],
                        ],
                    )
                    self.assertIn("already in use", log)

    @unittest.skipIf(os.name == "nt", "Windows must not share a listening port")
    def test_a_fixed_port_can_be_rebound_right_after_a_stop_with_served_connections(self) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        with TemporaryDirectory() as directory:
            for attempt in (1, 2):
                process = subprocess.Popen(
                    [sys.executable, "-m", "inventory_local", "--data-root", directory, "--port", str(port),
                     "--desktop-control"],
                    cwd=BACKEND / "python", stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True,
                )
                # The server ends this kept-alive connection, which leaves its side in TIME_WAIT.
                client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    self.assertEqual(json.loads(process.stdout.readline())["port"], port, attempt)
                    client.request("GET", "/api/health")
                    self.assertEqual(client.getresponse().read(), b'{"status":"ok"}')
                finally:
                    process.stdin.close()
                    _, diagnostics = process.communicate(timeout=30)
                    client.close()
                self.assertEqual(process.returncode, 0, diagnostics)

    def test_wrong_schema_fails_before_readiness(self) -> None:
        with TemporaryDirectory() as directory:
            data = Path(directory) / "data"
            data.mkdir()
            with closing(connect(data / "inventory.db")) as db:
                db.execute("CREATE TABLE unexpected_data (value text)")
            failed = subprocess.run(
                [sys.executable, "-m", "inventory_local", "--data-root", directory],
                cwd=BACKEND / "python",
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(failed.returncode, 1)
            self.assertEqual(failed.stdout, "")
            self.assertIn("no Drizzle migration table", failed.stderr)


class LifespanFailureTest(unittest.TestCase):
    def test_failed_application_startup_ends_with_a_readable_error_and_exit_code(self) -> None:
        @asynccontextmanager
        async def failing(_app: FastAPI) -> AsyncIterator[None]:
            raise RuntimeError("simulated startup failure")
            yield

        app = FastAPI(lifespan=failing)
        app.state.stop = lambda: asyncio.sleep(0)
        with TemporaryDirectory() as directory, redirect_stderr(StringIO()) as stderr, \
                patch("inventory_local.__main__.create_app", return_value=app), \
                patch("sys.argv", ["inventory_local", "--data-root", directory, "--port", "0"]):
            self.assertEqual(main(), 1)
        self.assertIn("Local backend startup failed: The application could not start", stderr.getvalue())
        self.assertIn("simulated startup failure", stderr.getvalue())
