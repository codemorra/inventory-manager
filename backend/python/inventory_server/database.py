"""Database engines of the server and the checks and migrations that make a database usable."""

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine, create_engine, event, inspect, select, text
from sqlalchemy.engine import URL

from .root import ServerPaths
from .schema import SCHEMA_FAMILY, server_identity

SCRIPTS = Path(__file__).resolve().parent / "migrations"
LOCAL_LEDGER = "__drizzle_migrations"
# How long a SQLite start retries switching to WAL while another connection holds the file.
WAL_SWITCH_SECONDS = 10.0
# Serializes concurrent first starts against one PostgreSQL database.
POSTGRESQL_MIGRATION_LOCK = 7_240_013_001


class IncompatibleDatabase(ValueError):
    """The database is not a server database this version can use."""


def create_database_engine(paths: ServerPaths, url: URL | None, **options: object) -> Engine:
    """Return the engine for the PostgreSQL ``url``, or for the SQLite file below the root.

    The engine connects lazily and never shows statement parameters in errors or logs, as they can hold
    credential check values. SQLite connections enforce foreign keys and wait for locks;
    a transaction starts with ``BEGIN IMMEDIATE`` when its connection was opened through
    :func:`write_connection`.

    Args:
        options: Passed to ``create_engine``.
    """
    options = {"hide_parameters": True, **options}
    if url is not None:
        return create_engine(url, pool_pre_ping=True, **options)
    return create_sqlite_engine(paths.database, **options)


def create_sqlite_engine(file: Path, **options: object) -> Engine:
    """Return an engine on the SQLite ``file`` configured as :func:`create_database_engine` describes."""
    options = {"hide_parameters": True, **options}
    engine = create_engine(URL.create("sqlite", database=str(file)), **options)

    @event.listens_for(engine, "connect")
    def configure(connection, _record) -> None:
        # Take over transaction control from pysqlite, which does not begin before DDL.
        connection.isolation_level = None
        cursor = connection.cursor()
        for pragma in ("foreign_keys = ON", "trusted_schema = OFF", "busy_timeout = 10000"):
            cursor.execute(f"PRAGMA {pragma}")
        cursor.close()

    @event.listens_for(engine, "begin")
    def begin(connection: Connection) -> None:
        mode = "IMMEDIATE" if connection.get_execution_options().get("write") else "DEFERRED"
        connection.exec_driver_sql(f"BEGIN {mode}")

    return engine


@contextmanager
def write_connection(engine: Engine) -> Iterator[Connection]:
    """Open a connection whose transaction takes the SQLite write lock at its start.

    PostgreSQL ignores the mode; its writers lock rows (see ``store``). The caller commits with
    ``with connection.begin():``.
    """
    with engine.connect().execution_options(write=True) as connection:
        yield connection


def _head() -> str:
    return ScriptDirectory(str(SCRIPTS)).get_current_head()


def head_revision() -> str:
    """This version's schema revision."""
    return _head()


def known_revisions() -> list[str]:
    """This version's schema revisions, oldest first."""
    return [revision.revision for revision in reversed(list(ScriptDirectory(str(SCRIPTS)).walk_revisions()))]


def upgrade_to(connection: Connection, revision: str) -> None:
    """Run the migrations up to ``revision`` on ``connection`` inside the caller's transaction."""
    config = Config()
    config.set_main_option("script_location", str(SCRIPTS))
    config.attributes["connection"] = connection
    command.upgrade(config, revision)


def _versions(connection: Connection) -> list[str]:
    return [row[0] for row in connection.execute(text("SELECT version_num FROM alembic_version"))]


def schema_status(engine: Engine) -> str:
    """Tell whether the database holds the schema of this version.

    Returns:
        ``ok``, ``missing`` (no migration history yet) or ``unsupported`` (other revision or schema family).
    """
    with engine.connect() as connection:
        if not inspect(connection).has_table("alembic_version"):
            return "missing"
        if _versions(connection) != [_head()]:
            return "unsupported"
        families = connection.execute(select(server_identity.c.schema_family)).scalars().all()
    return "ok" if families == [SCHEMA_FAMILY] else "unsupported"


def upgradable_revision(engine: Engine) -> str | None:
    """The older known revision :func:`prepare_database` would migrate this database from; changes nothing.

    Returns:
        ``None`` for a new, current, newer or foreign database, which :func:`prepare_database` handles without
        migrating existing data.
    """
    with engine.connect() as connection:
        tables = set(inspect(connection).get_table_names())
        if LOCAL_LEDGER in tables or not {"alembic_version", server_identity.name} <= tables:
            return None
        versions = _versions(connection)
        if len(versions) != 1 or versions[0] not in known_revisions() or versions[0] == _head():
            return None
        families = connection.execute(select(server_identity.c.schema_family)).scalars().all()
    return versions[0] if families == [SCHEMA_FAMILY] else None


def prepare_database(engine: Engine) -> str:
    """Create the schema in an empty database, or upgrade a known older revision; refuse anything else.

    Everything runs in one transaction that holds the write lock; nothing is changed if a check fails.
    A SQLite database is switched to WAL only afterwards.

    Returns:
        ``initialized`` for an empty database, ``upgraded`` for an older known revision, else ``existing``.

    Raises:
        IncompatibleDatabase: A Local database, a server database of an unknown or newer revision or
            schema family, or a database with other content.
    """
    script = ScriptDirectory(str(SCRIPTS))
    config = Config()
    config.set_main_option("script_location", str(SCRIPTS))
    with write_connection(engine) as connection, connection.begin():
        if connection.dialect.name == "postgresql":
            connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": POSTGRESQL_MIGRATION_LOCK})
        tables = set(inspect(connection).get_table_names())
        if not tables:
            state = "initialized"
        elif LOCAL_LEDGER in tables:
            raise IncompatibleDatabase("The database is a Local database; a server needs its own database.")
        elif "alembic_version" not in tables:
            raise IncompatibleDatabase("The database has other content and is not a server database.")
        else:
            known = {revision.revision for revision in script.walk_revisions()}
            versions = _versions(connection)
            if len(versions) != 1 or versions[0] not in known:
                raise IncompatibleDatabase("The database revision is unknown to this version; update the server.")
            state = "existing" if versions[0] == script.get_current_head() else "upgraded"
        if state != "existing":
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        families = connection.execute(select(server_identity.c.schema_family)).scalars().all()
        if families != [SCHEMA_FAMILY]:
            raise IncompatibleDatabase("The database belongs to another schema family; update the server.")
    if engine.dialect.name == "sqlite":
        # Only a verified server database is switched, never a refused one. The mode is stored in the
        # file; it cannot change inside a transaction, so this uses the driver connection directly.
        _switch_to_wal(engine)
    return state


def _switch_to_wal(engine: Engine) -> None:
    """Switch the SQLite file to WAL, retrying while another connection holds it.

    While another connection holds a write transaction, as concurrent starts do, SQLite refuses the
    switch at once without its busy timeout (to avoid a deadlock): with "database is locked" or by
    answering with the unchanged mode.

    Raises:
        sqlite3.OperationalError: The file was not switched within ``WAL_SWITCH_SECONDS``, or another error.
    """
    deadline = time.monotonic() + WAL_SWITCH_SECONDS
    while True:
        driver = engine.raw_connection()
        try:
            cursor = driver.cursor()
            mode = cursor.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            cursor.close()
            if mode == "wal":
                return
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                raise
        finally:
            driver.close()
        if time.monotonic() >= deadline:
            raise sqlite3.OperationalError(f"The database stayed in journal mode {mode} instead of WAL.")
        time.sleep(0.05)
