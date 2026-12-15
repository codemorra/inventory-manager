"""Run server database tests on SQLite and, when a URL is given, on PostgreSQL.

``INVENTORY_TEST_POSTGRES_URL`` names a PostgreSQL database the tests may create schemas in
(``postgresql://user:password@host:port/database``); without it the PostgreSQL classes are skipped.
Each test works in its own schema, which is dropped afterwards.
"""

import json
import os
import signal
import subprocess
import sys
import unittest
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import URL

from inventory_server.configuration import parse_database_url
from inventory_server.database import create_database_engine
from inventory_server.root import ServerPaths, create_directories

POSTGRES_URL = os.environ.get("INVENTORY_TEST_POSTGRES_URL")
PYTHON = Path(__file__).resolve().parents[1]
requires_postgresql = unittest.skipUnless(POSTGRES_URL, "INVENTORY_TEST_POSTGRES_URL is not set")


class SqliteDatabase:
    """Mixin for a ``TestCase``: ``self.engine()`` returns engines of one empty SQLite database file."""

    dialect = "sqlite"

    def setUpDatabase(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.paths = ServerPaths(self.root)
        create_directories(self.paths)

    def environment(self) -> dict[str, str]:
        """Environment variables that make a server process use this database."""
        return {}

    def engine(self) -> Engine:
        """A new engine (own connection pool) on the same database."""
        engine = create_database_engine(self.paths, None)
        self.addCleanup(engine.dispose)
        return engine


class PostgresDatabase:
    """Mixin for a ``TestCase``: ``self.engine()`` returns engines of one empty PostgreSQL schema."""

    dialect = "postgresql"

    def setUpDatabase(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.paths = ServerPaths(self.root)
        create_directories(self.paths)
        self.schema = f"test_{uuid.uuid4().hex}"
        admin = create_engine(parse_database_url(POSTGRES_URL), isolation_level="AUTOCOMMIT")
        with admin.connect() as connection:
            connection.execute(text(f'CREATE SCHEMA "{self.schema}"'))

        def drop() -> None:
            with admin.connect() as connection:
                connection.execute(text(f'DROP SCHEMA "{self.schema}" CASCADE'))
            admin.dispose()

        self.addCleanup(drop)

    def url(self) -> URL:
        return parse_database_url(POSTGRES_URL).update_query_dict({"options": f"-c search_path={self.schema}"})

    def environment(self) -> dict[str, str]:
        """Environment variables that make a server process use this schema."""
        return {"INVENTORY_DATABASE_URL": self.url().render_as_string(hide_password=False)}

    def engine(self) -> Engine:
        """A new engine (own connection pool) on the same schema."""
        engine = create_database_engine(self.paths, self.url())
        self.addCleanup(engine.dispose)
        return engine


@contextmanager
def serving(profile: str, root: Path, environment: dict[str, str] | None = None) -> Iterator[dict]:
    """Run ``python -m inventory_server.<profile>`` on a free port and yield its readiness event.

    The process is stopped on exit and must end through the SIGTERM it was sent.
    """
    process = subprocess.Popen(
        [sys.executable, "-m", f"inventory_server.{profile}", "--data-root", str(root), "--port", "0"],
        cwd=PYTHON, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env={**os.environ, **(environment or {})},
    )
    try:
        with ThreadPoolExecutor(max_workers=1) as threads:
            line = threads.submit(process.stdout.readline).result(timeout=20)
        if not line:
            process.wait(timeout=10)
            raise AssertionError(f"The server did not start: {process.stderr.read()}")
        yield json.loads(line)
    finally:
        process.terminate()
        process.wait(timeout=15)
        process.stdout.close()
        process.stderr.close()
    if process.returncode != -signal.SIGTERM:
        raise AssertionError(f"The server did not stop orderly: {process.returncode}")
