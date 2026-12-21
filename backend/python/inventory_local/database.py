"""Schema of the Local SQLite database: the unchanged Drizzle chain, then Local's own Alembic chain.

The Drizzle SQL files (``backend/drizzle``) and their ledger ``__drizzle_migrations`` stay byte-exact
as 1.1.0 wrote them. On top of their head, ``inventory_local/migrations`` holds Local's revisions
(base point ``0001`` = Drizzle head) with their own ``alembic_version``. A database is accepted only
in a state this version can build itself: empty, a Drizzle prefix, the Drizzle head or a known Local
revision; its schema text, ledger and revision must equal an in-memory build of that state.
"""

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Iterator

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, create_engine
from sqlalchemy.pool import NullPool


MIGRATION_TABLE = """CREATE TABLE IF NOT EXISTS "__drizzle_migrations" (
				id SERIAL PRIMARY KEY,
				hash text NOT NULL,
				created_at numeric
			)"""
# Legacy entries have a NULL id in SQLite's SERIAL column.
MIGRATION_HISTORY = "SELECT hash, created_at FROM __drizzle_migrations ORDER BY id, rowid"
SCHEMA_QUERY = """SELECT type, name, tbl_name, sql FROM sqlite_schema
WHERE name NOT GLOB 'sqlite_*' ORDER BY type, name"""


SCRIPTS = Path(__file__).resolve().parent / "migrations"
# Created before Alembic runs, so the stored text never depends on the installed Alembic version.
VERSION_TABLE = (
    "CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL, "
    "CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"
)
# The revision that adds the sync client tables; databases migrated from below it get the hash fill.
SYNC_REVISION = "0002"


class IncompatibleDatabase(ValueError):
    """The database does not match a supported schema state."""


@dataclass(frozen=True)
class Migration:
    """Keep the original SQL statements and the corresponding Drizzle ledger entry."""

    statements: tuple[str, ...]
    digest: str
    created_at: int


def load_migrations(directory: Path) -> tuple[Migration, ...]:
    """Load statements in journal order and hash the exact SQL file bytes."""
    entries = json.loads((directory / "meta" / "_journal.json").read_bytes())["entries"]
    migrations = []
    for entry in entries:
        source = (directory / f'{entry["tag"]}.sql').read_bytes()
        migrations.append(
            Migration(
                tuple(source.decode("utf-8").split("--> statement-breakpoint")),
                hashlib.sha256(source).hexdigest(),
                entry["when"],
            )
        )
    return tuple(migrations)


def connect(path: str | Path, *, read_only: bool = False) -> sqlite3.Connection:
    """Return a SQLite connection with foreign keys enabled and explicit transactions.

    Args:
        read_only: Open an existing file without write access, like ``readonly`` in better-sqlite3.
    """
    if read_only:
        connection = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", autocommit=True, uri=True)
    else:
        connection = sqlite3.connect(path, autocommit=True)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA trusted_schema = OFF")
    return connection


def apply_migrations(connection: sqlite3.Connection, migrations: tuple[Migration, ...]) -> None:
    """Execute the original statements and their ledger inserts in the caller's transaction."""
    connection.execute(MIGRATION_TABLE)
    for migration in migrations:
        for statement in migration.statements:
            connection.execute(statement)
        connection.execute(
            'INSERT INTO __drizzle_migrations ("hash", "created_at") VALUES (?, ?)',
            (migration.digest, migration.created_at),
        )


def check_integrity(connection: sqlite3.Connection) -> None:
    """Raise IncompatibleDatabase if SQLite integrity or foreign-key checks fail."""
    if (
        connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
        or connection.execute("PRAGMA foreign_key_check").fetchone() is not None
    ):
        raise IncompatibleDatabase("The SQLite database failed its integrity checks.")


@cache
def local_revisions() -> tuple[str, ...]:
    """This version's Local revisions, oldest first."""
    script = ScriptDirectory(str(SCRIPTS))
    return tuple(revision.revision for revision in reversed(list(script.walk_revisions())))


def head_revision() -> str:
    return local_revisions()[-1]


@dataclass(frozen=True)
class SchemaState:
    """A supported schema state: ``drizzle`` applied Drizzle migrations, then the Local ``revision`` if any."""

    drizzle: int
    revision: str | None

    @property
    def empty(self) -> bool:
        return self.drizzle == 0

    @property
    def name(self) -> str:
        """``empty``, ``drizzle-NNNN`` (last applied Drizzle file) or ``local-NNNN``."""
        if self.revision is not None:
            return f"local-{self.revision}"
        return f"drizzle-{self.drizzle - 1:04d}" if self.drizzle else "empty"

    def before(self, revision: str) -> bool:
        """Whether the state is older than the Local ``revision``."""
        return self.revision is None or local_revisions().index(self.revision) < local_revisions().index(revision)


def head_state(migrations: tuple[Migration, ...]) -> SchemaState:
    return SchemaState(len(migrations), head_revision())


@contextmanager
def open_schema(path: str | Path) -> Iterator[tuple[Connection, sqlite3.Connection]]:
    """One SQLite connection as SQLAlchemy connection (for Alembic) and as the driver connection it wraps.

    Transactions are opened and ended on the driver connection; SQLAlchemy runs in it without its own.
    """
    engine = create_engine("sqlite://", creator=lambda: connect(path), poolclass=NullPool)
    try:
        with engine.connect() as connection:
            yield connection, connection.connection.driver_connection
    finally:
        engine.dispose()


def _upgrade_local(connection: Connection, revision: str) -> None:
    """Run Local revisions up to ``revision`` inside the transaction of the driver connection."""
    driver = connection.connection.driver_connection
    if not driver.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'alembic_version'").fetchone():
        driver.execute(VERSION_TABLE)
    config = Config()
    config.set_main_option("script_location", str(SCRIPTS))
    config.attributes["connection"] = connection
    command.upgrade(config, revision)


def build_schema(connection: Connection, migrations: tuple[Migration, ...], state: SchemaState) -> None:
    """Apply the Drizzle prefix and the Local revisions of ``state`` to an empty database."""
    driver = connection.connection.driver_connection
    if state.drizzle:
        apply_migrations(driver, migrations[:state.drizzle])
    if state.revision is not None:
        _upgrade_local(connection, state.revision)


@cache
def _expected(migrations: tuple[Migration, ...], state: SchemaState) -> tuple[list, list, list]:
    with open_schema(":memory:") as (connection, driver):
        if state.empty:
            # 1.1.0 may have stopped after creating the ledger, before the first migration.
            driver.execute(MIGRATION_TABLE)
        build_schema(connection, migrations, state)
        return _observed(driver)


def _observed(driver: sqlite3.Connection) -> tuple[list, list, list]:
    has_version = driver.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'alembic_version'"
    ).fetchone()
    return (
        driver.execute(SCHEMA_QUERY).fetchall(),
        driver.execute(MIGRATION_HISTORY).fetchall(),
        driver.execute("SELECT version_num FROM alembic_version").fetchall() if has_version else [],
    )


def inspect_schema(driver: sqlite3.Connection, migrations: tuple[Migration, ...]) -> SchemaState:
    """Identify the database's schema state by comparing it exactly with an in-memory build of that state.

    Raises:
        IncompatibleDatabase: Another application's database (a server database too), a newer or
            unknown Local revision, or any difference in schema text, Drizzle ledger or revision.
    """
    tables = {row[0] for row in driver.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
    if not driver.execute(SCHEMA_QUERY).fetchone():
        return SchemaState(0, None)
    if "__drizzle_migrations" not in tables:
        raise IncompatibleDatabase("The database has no Drizzle migration table; it is not a Local database.")
    applied = len(driver.execute(MIGRATION_HISTORY).fetchall())
    if applied > len(migrations):
        raise IncompatibleDatabase("The Drizzle migration history is incompatible.")
    revision = None
    if "alembic_version" in tables:
        versions = [row[0] for row in driver.execute("SELECT version_num FROM alembic_version")]
        if len(versions) != 1 or versions[0] not in local_revisions():
            raise IncompatibleDatabase("The database has a newer or unknown schema revision; update the application.")
        if applied != len(migrations):
            raise IncompatibleDatabase("The database schema or Drizzle migration hashes differ.")
        revision = versions[0]
    state = SchemaState(applied, revision)
    if _observed(driver) != _expected(migrations, state):
        raise IncompatibleDatabase("The database schema or Drizzle migration hashes differ.")
    return state


def migrate_schema(connection: Connection, migrations: tuple[Migration, ...], state: SchemaState) -> None:
    """Apply the remaining Drizzle migrations and Local revisions to head in the caller's transaction."""
    if state.drizzle < len(migrations):
        apply_migrations(connection.connection.driver_connection, migrations[state.drizzle:])
    _upgrade_local(connection, head_revision())


# Content fingerprint


def table_columns(driver: sqlite3.Connection) -> dict[str, tuple[str, ...]]:
    """Every content table with its columns in declaration order; the revision marker is no content."""
    names = [row[0] for row in driver.execute(
        "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT GLOB 'sqlite_*' "
        "AND name != 'alembic_version' ORDER BY name"
    )]
    return {
        name: tuple(row[1] for row in driver.execute(f'PRAGMA table_info("{name}")'))
        for name in names
    }


def content_fingerprint(driver: sqlite3.Connection, tables: dict[str, tuple[str, ...]]) -> str:
    """SHA-256 over every row of ``tables`` (only the named columns), with each value's storage type.

    Tables in name order, rows ordered by all their values; the fingerprint is equal exactly when
    every row and value is, independent of physical layout and rowids.
    """
    digest = hashlib.sha256()

    def frame(data: bytes) -> None:
        digest.update(len(data).to_bytes(8, "big") + data)

    factory = driver.text_factory
    driver.text_factory = bytes
    try:
        for table, columns in sorted(tables.items()):
            frame(table.encode())
            quoted = [f'"{column}"' for column in columns]
            frame(json.dumps(list(columns)).encode())
            selected = ", ".join(f"typeof({column}), {column}" for column in quoted)
            rows = driver.execute(f'SELECT {selected} FROM "{table}" ORDER BY {", ".join(quoted)}')
            count = 0
            for row in rows:
                count += 1
                for kind, value in zip(row[::2], row[1::2], strict=True):
                    frame(kind)
                    if isinstance(value, float):
                        frame(value.hex().encode())
                    elif isinstance(value, int):
                        frame(str(value).encode())
                    else:
                        frame(b"" if value is None else bytes(value))
            frame(str(count).encode())
    finally:
        driver.text_factory = factory
    return digest.hexdigest()


# Attachments without a hash (filled when migrating from below ``SYNC_REVISION``)

HashSource = Callable[[str, int], str | None]
UNHASHED = """SELECT id, byte_size FROM inventory_attachments
WHERE deleted_at IS NULL AND item_id IS NOT NULL AND sha256 IS NULL ORDER BY id"""


def fill_attachment_hashes(driver: sqlite3.Connection, hashes: HashSource, now: str) -> tuple[int, int]:
    """Give every active bound attachment without hash the hash of its stored original.

    ``hashes(attachment_id, byte_size)`` returns the SHA-256 of the original when it exists with the
    recorded size, else ``None``; such an attachment is reported and stays without hash.

    Returns:
        The numbers of filled and reported attachments.
    """
    filled = reported = 0
    for attachment_id, byte_size in driver.execute(UNHASHED).fetchall():
        sha256 = hashes(attachment_id, byte_size)
        if sha256 is not None:
            driver.execute("UPDATE inventory_attachments SET sha256 = ? WHERE id = ?", (sha256, attachment_id))
            filled += 1
        else:
            driver.execute(
                "INSERT OR REPLACE INTO sync_integrity_reports (kind, object_id, problem, detail, reported_at) "
                "VALUES ('attachment', ?, 'original-missing', ?, ?)",
                (attachment_id, "The stored original is missing or does not have the recorded size.", now),
            )
            reported += 1
    return filled, reported


@dataclass(frozen=True)
class Upgraded:
    """The outcome of :func:`upgrade_connection`, for logs and the migration proof."""

    origin: SchemaState
    head: SchemaState
    content_before: str
    content_after: str
    filled_hashes: int
    reported_attachments: int


def upgrade_connection(
    connection: Connection, migrations: tuple[Migration, ...], hashes: HashSource, now: str,
) -> Upgraded:
    """Migrate a private working copy to head with every check, in one transaction.

    The origin state must pass the integrity checks; Local revisions must keep every row of every
    table that existed before them (content fingerprint over their old columns); the result must be
    the exact head schema and pass the integrity checks. Drizzle migrations still missing transform
    data as in 1.1.0, so the comparison starts at the Drizzle head.

    Raises:
        IncompatibleDatabase: Unsupported origin, failed checks or changed content; nothing committed.
    """
    driver = connection.connection.driver_connection
    driver.execute("BEGIN IMMEDIATE")
    try:
        origin = inspect_schema(driver, migrations)
        check_integrity(driver)
        tables = table_columns(driver)
        before = content_fingerprint(driver, tables)
        if origin.drizzle < len(migrations):
            apply_migrations(driver, migrations[origin.drizzle:])
            tables = table_columns(driver)
        kept = content_fingerprint(driver, tables)
        _upgrade_local(connection, head_revision())
        if content_fingerprint(driver, tables) != kept:
            raise IncompatibleDatabase("The migration changed existing content.")
        filled = reported = 0
        if origin.before(SYNC_REVISION):
            filled, reported = fill_attachment_hashes(driver, hashes, now)
        after = content_fingerprint(driver, tables)
        head = inspect_schema(driver, migrations)
        if head != head_state(migrations):
            raise IncompatibleDatabase("The migration did not reach this version's schema.")
        driver.execute("COMMIT")
    except BaseException:
        driver.execute("ROLLBACK")
        raise
    check_integrity(driver)
    return Upgraded(origin, head, before, after, filled, reported)


@contextmanager
def hold_storage_lock(root: Path) -> Iterator[None]:
    """Use the same lifetime lock as the TypeScript backend for the copied root."""
    config_directory = root / "config"
    config_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(
        sqlite3.connect(config_directory / ".runtime-lock.sqlite", timeout=0, autocommit=True)
    ) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise ValueError("The data root is already in use.") from error
            raise
        yield
