"""Compatibility adapter for the unchanged Drizzle SQLite schema."""

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


MIGRATION_TABLE = """CREATE TABLE IF NOT EXISTS "__drizzle_migrations" (
				id SERIAL PRIMARY KEY,
				hash text NOT NULL,
				created_at numeric
			)"""
# Legacy entries have a NULL id in SQLite's SERIAL column.
MIGRATION_HISTORY = "SELECT hash, created_at FROM __drizzle_migrations ORDER BY id, rowid"
SCHEMA_QUERY = """SELECT type, name, tbl_name, sql FROM sqlite_schema
WHERE name NOT GLOB 'sqlite_*' ORDER BY type, name"""


class IncompatibleDatabase(ValueError):
    """The database does not match a supported Drizzle migration state."""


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


def validate_schema(
    connection: sqlite3.Connection,
    migrations: tuple[Migration, ...],
    *,
    allow_upgrade: bool = False,
    integrity: bool = True,
) -> int:
    """Return the applied migration count or reject a schema or history mismatch.

    A pristine database and exact historical prefixes are accepted only for startup
    migration. A restore candidate must already match the complete schema.
    ``integrity=False`` leaves the integrity checks to the caller.
    """
    schema = connection.execute(SCHEMA_QUERY).fetchall()
    if not schema and allow_upgrade:
        return 0
    if not any(row[:2] == ("table", "__drizzle_migrations") for row in schema):
        raise IncompatibleDatabase("The database has no Drizzle migration table.")

    with closing(connect(":memory:")) as expected:
        matches = connection.execute(MIGRATION_HISTORY).fetchall()
        applied = len(matches)
        if applied > len(migrations) or (not allow_upgrade and applied != len(migrations)):
            raise IncompatibleDatabase("The Drizzle migration history is incompatible.")
        apply_migrations(expected, migrations[:applied])
        if (
            matches != expected.execute(MIGRATION_HISTORY).fetchall()
            or schema != expected.execute(SCHEMA_QUERY).fetchall()
        ):
            raise IncompatibleDatabase("The database schema or Drizzle migration hashes differ.")
    if integrity:
        check_integrity(connection)
    return applied


def prepare_database(path: Path, migrations: tuple[Migration, ...]) -> str:
    """Validate and upgrade the SQLite database atomically, then report its starting state."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as connection:
        # Reserve the write transaction before inspection so the prefix cannot change.
        connection.execute("BEGIN IMMEDIATE")
        try:
            applied = validate_schema(connection, migrations, allow_upgrade=True)
            if applied < len(migrations):
                apply_migrations(connection, migrations[applied:])
                validate_schema(connection, migrations)
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise

    if applied == 0:
        return "initialized"
    if applied < len(migrations):
        return "upgraded"
    return "existing"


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
