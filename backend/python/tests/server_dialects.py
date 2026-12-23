"""Run server database tests on SQLite and, when a URL is given, on PostgreSQL.

``INVENTORY_TEST_POSTGRES_URL`` names a PostgreSQL database the tests may create schemas in
(``postgresql://user:password@host:port/database``); without it the PostgreSQL classes are skipped.
Each test works in its own schema, which is dropped afterwards.
"""

import json
import os
import warnings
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

from sqlalchemy import Engine, Integer, create_engine, inspect, text
from sqlalchemy.engine import URL

from inventory_server.configuration import parse_database_url
from inventory_server.database import create_database_engine, write_connection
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
        self.schema = schema = f"test_{uuid.uuid4().hex}"
        admin = create_engine(parse_database_url(POSTGRES_URL), isolation_level="AUTOCOMMIT")
        with admin.connect() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))

        def drop() -> None:
            with admin.connect() as connection:
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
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
def serving(
    profile: str, root: Path, environment: dict[str, str] | None = None, earlier: list[dict] | None = None,
    port: int = 0,
) -> Iterator[dict]:
    """Run ``python -m inventory_server.<profile>`` on ``port`` (0: a free one) and yield its readiness event.

    The process is stopped on exit and must end through the SIGTERM it was sent.

    Args:
        earlier: Receives the events printed before readiness; without it there must be none.
    """
    process = subprocess.Popen(
        [sys.executable, "-m", f"inventory_server.{profile}", "--data-root", str(root), "--port", str(port)],
        cwd=PYTHON, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env={**os.environ, **(environment or {})},
    )
    try:
        while True:
            with ThreadPoolExecutor(max_workers=1) as threads:
                line = threads.submit(process.stdout.readline).result(timeout=20)
            if not line:
                process.wait(timeout=10)
                raise AssertionError(f"The server did not start: {process.stderr.read()}")
            event = json.loads(line)
            if event["event"] == "ready" or earlier is None:
                break
            earlier.append(event)
        yield event
    finally:
        process.terminate()
        process.wait(timeout=15)
        process.stdout.close()
        process.stderr.close()
    if process.returncode != -signal.SIGTERM:
        raise AssertionError(f"The server did not stop orderly: {process.returncode}")


STAMP = "2026-12-15T00:00:00.000Z"


def new_id() -> str:
    return str(uuid.uuid4())


def run(engine: Engine, statement: str, **parameters) -> None:
    """Execute one write statement in its own committed transaction."""
    with write_connection(engine) as connection, connection.begin():
        connection.execute(text(statement), parameters)


def add_account(engine: Engine, account: str | None = None) -> str:
    """Create an account with its data row (generation 1, empty feed)."""
    account = account or new_id()
    with write_connection(engine) as connection, connection.begin():
        connection.execute(text("INSERT INTO accounts (id, created_at) VALUES (:id, :now)"), {"id": account, "now": STAMP})
        connection.execute(
            text(
                "INSERT INTO account_data (account_id, data_id, generation, feed_head, retained_after) "
                "VALUES (:id, :data, 1, 0, 0)"
            ),
            {"id": account, "data": new_id()},
        )
    return account


OBJECT_INSERT = (
    "INSERT INTO objects (account_id, kind, id, revision, deleted, document, content_hash) "
    "VALUES (:a, :k, :i, :r, :d, '{}', '" + "0" * 64 + "')"
)


def feed_insert(generation: int, position: int, revision: int) -> str:
    """A feed entry insert of the item ``:i`` in account ``:a`` with placeholder documents."""
    return (
        "INSERT INTO feed_entries (account_id, generation, position, kind, object_id, revision, commit_start, "
        f"after_document, committed_at) VALUES (:a, {generation}, {position}, 'item', :i, {revision}, "
        f"{max(position, 1)}, '{{}}', '{STAMP}')"
    )


def add_object(engine: Engine, account: str, kind: str = "item", object_id: str | None = None) -> str:
    """Insert an object row directly, with a placeholder document (only for schema tests)."""
    object_id = object_id or new_id()
    run(engine, OBJECT_INSERT, a=account, k=kind, i=object_id, r=1, d=0)
    return object_id


@contextmanager
def reflection() -> Iterator[None]:
    """Reflect the SQLite-only expression index without its warning; the tests check that index by behaviour."""
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Skipped unsupported reflection of expression-based index")
        yield


def structure(engine: Engine) -> dict:
    """Dialect-neutral description of tables, columns, keys and indexes."""
    with reflection(), engine.connect() as connection:
        inspector = inspect(connection)
        result = {}
        for table in sorted(inspector.get_table_names()):
            result[table] = {
                "columns": sorted(
                    (column["name"], column["nullable"], isinstance(column["type"], Integer))
                    for column in inspector.get_columns(table)
                ),
                "primary_key": inspector.get_pk_constraint(table)["constrained_columns"],
                "foreign_keys": sorted(
                    (key["name"], tuple(key["constrained_columns"]), key["referred_table"], tuple(key["referred_columns"]))
                    for key in inspector.get_foreign_keys(table)
                ),
                "unique": sorted(
                    (item["name"], tuple(item["column_names"])) for item in inspector.get_unique_constraints(table)
                ),
            }
        return result


def snapshot(engine: Engine) -> dict:
    """Table names, structure and every row of every table, to prove that a refused start changed nothing."""
    with engine.connect() as connection:
        tables = sorted(inspect(connection).get_table_names())
        rows = {table: sorted(map(tuple, connection.execute(text(f'SELECT * FROM "{table}"')))) for table in tables}
    return {"structure": structure(engine), "rows": rows}
