import asyncio
import http.client
import json
import logging
import re
import subprocess
import sys
import threading
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from asgi import BACKEND, WRITE_HEADERS, exchange, local_app, response
from inventory_domain.errors import DomainError
from inventory_local import runtime as runtime_module
from inventory_local.logs import LOG_FILE, LogFile, LogFormat, configure_logging
from inventory_local.runtime import Runtime
from inventory_local.updates import UpdateChecker

TIME = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z"


def log_lines(root: Path) -> list[str]:
    return re.sub(rf"^{TIME} ", "<time> ", (root / "logs" / LOG_FILE).read_text(encoding="utf-8"), flags=re.M).split("\n")


class LogTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.logger = logging.getLogger("inventory_local.test_diagnostics")

    def attach(self, handler: logging.Handler) -> None:
        self.logger.addHandler(handler)
        self.addCleanup(handler.close)
        self.addCleanup(self.logger.removeHandler, handler)

    def test_lines_match_the_express_format_and_level(self) -> None:
        parent = logging.getLogger("inventory_local")
        level = parent.level
        self.addCleanup(parent.setLevel, level)
        handler = configure_logging(self.directory / "logs", "WARNING")
        self.addCleanup(handler.close)
        self.addCleanup(parent.removeHandler, handler)
        self.logger.info("Application started")
        try:
            raise ValueError("Broken value")
        except ValueError:
            self.logger.exception("Unexpected request error")
        parent.setLevel("INFO")
        self.logger.info("Application stopped")
        text = (self.directory / "logs" / LOG_FILE).read_text(encoding="utf-8")
        self.assertRegex(
            text, rf"\A{TIME} ERROR inventory_manager Unexpected request error Traceback \(most recent call last\):\n"
        )
        self.assertIn("ValueError: Broken value\n", text)
        self.assertRegex(text, rf"\n{TIME} INFO inventory_manager Application stopped\n\Z")

    def test_files_rotate_after_reaching_the_limit(self) -> None:
        path = self.directory / LOG_FILE
        handler = LogFile(path, maxBytes=100, backupCount=2, encoding="utf-8")
        handler.setFormatter(LogFormat())
        self.attach(handler)
        self.logger.setLevel("INFO")
        self.addCleanup(self.logger.setLevel, logging.NOTSET)
        message = "x" * 20
        for _ in range(3):
            self.logger.info(message)
        # Two lines of 69 bytes reach the limit; the third starts a new file.
        self.assertEqual(len((self.directory / f"{LOG_FILE}.1").read_text().splitlines()), 2)
        self.assertEqual(len(path.read_text().splitlines()), 1)
        for _ in range(6):
            self.logger.info(message)
        self.assertEqual(sorted(entry.name for entry in self.directory.iterdir()), [
            LOG_FILE, f"{LOG_FILE}.1", f"{LOG_FILE}.2",
        ])


class Blocked:
    """Hold a call in a worker thread until the test releases it."""

    def __init__(self, call):
        self.call = call
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self, *args: object):
        self.entered.set()
        self.release.wait(10)
        return self.call(*args)


class ShutdownTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    async def test_runtime_refuses_new_work_once_closing(self) -> None:
        runtime = Runtime()
        runtime.closing = True
        self.assertIsNone(await runtime.admit())
        with self.assertRaises(DomainError) as raised:
            await runtime.exclusive({}, asyncio.sleep)
        self.assertEqual(raised.exception.code, "backup_conflict")
        self.assertFalse(await runtime.attempt(asyncio.sleep))

    async def lifespan(self, app):
        received: asyncio.Queue = asyncio.Queue()
        sent: asyncio.Queue = asyncio.Queue()
        await received.put({"type": "lifespan.startup"})
        task = asyncio.create_task(app({"type": "lifespan", "asgi": {"version": "3.0"}}, received.get, sent.put))
        self.assertEqual((await sent.get())["type"], "lifespan.startup.complete")

        async def stop() -> None:
            await received.put({"type": "lifespan.shutdown"})
            self.assertEqual((await sent.get())["type"], "lifespan.shutdown.complete")
            await task

        return stop

    async def call(self, app, method: str, path: str, headers: dict[str, str] | None = None):
        sent: list[dict] = []
        await exchange(app, method, path, sent, headers=headers)
        return response(sent)

    async def test_admitted_requests_finish_while_new_ones_are_refused(self) -> None:
        def current(_request: urllib.request.Request, _timeout: float):
            raise OSError("offline")

        transport = Blocked(current)
        app = await asyncio.to_thread(local_app, self.root, updates=UpdateChecker("1.1.0", transport))
        stop_lifespan = await self.lifespan(app)
        running = asyncio.create_task(self.call(app, "GET", "/api/application-update"))
        await asyncio.to_thread(transport.entered.wait, 10)
        await app.state.stop()
        status, _, body = await self.call(app, "GET", "/api/health")
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["detail"]["code"], "application_settings_unavailable")
        transport.release.set()
        status, _, body = await running
        self.assertEqual((status, json.loads(body)["status"]), (200, "failed"))
        await stop_lifespan()

    async def test_shutdown_waits_for_a_running_storage_operation(self) -> None:
        backup = Blocked(runtime_module.create_backup)
        with mock.patch.object(runtime_module, "create_backup", backup):
            app = await asyncio.to_thread(local_app, self.root)
            stop_lifespan = await self.lifespan(app)
            running = asyncio.create_task(self.call(app, "POST", "/api/backups", WRITE_HEADERS))
            await asyncio.to_thread(backup.entered.wait, 10)
            stopping = asyncio.create_task(app.state.stop())
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertFalse(stopping.done())
            backup.release.set()
            await stopping
            status, _, _ = await running
            self.assertEqual(status, 201)
            await stop_lifespan()
        self.assertEqual(len(list((self.root / "backups").glob("backup-*.zip"))), 1)


class ParentLossTest(unittest.TestCase):
    def test_closing_the_control_pipe_stops_the_server_in_order(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with subprocess.Popen(
                [sys.executable, "-m", "inventory_local", "--data-root", directory, "--desktop-control"],
                cwd=BACKEND / "python", stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True,
            ) as process:
                try:
                    with ThreadPoolExecutor(max_workers=1) as threads:
                        line = threads.submit(process.stdout.readline)
                        try:
                            port = json.loads(line.result(timeout=15))["port"]
                        except BaseException:
                            process.kill()
                            raise
                    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                        client.request("GET", "/api/health")
                        self.assertEqual(client.getresponse().status, 200)
                    process.stdin.close()
                    self.assertEqual(process.wait(timeout=15), 0)
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.communicate(timeout=10)
            self.assertEqual(log_lines(root), [
                "<time> INFO inventory_manager Application started",
                "<time> INFO inventory_manager Application stopped",
                "",
            ])


if __name__ == "__main__":
    unittest.main()
