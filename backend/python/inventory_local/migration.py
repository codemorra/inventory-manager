"""Opening the Local database: create it, accept it at head, or migrate it on a verified working copy.

A database below head is never changed in place. The flow (under the root lock):

1. copy the live database to ``<database>.upgrade`` beside it (SQLite backup API);
2. on the copy check the origin state, integrity and relations, migrate to head and check the head
   schema, integrity and that every old row is unchanged (:func:`database.upgrade_connection`);
3. write a database-only upgrade backup ``upgrade-backups/schema-<from>-<UTC>-<random>/`` with a hashed
   manifest, verified before it is published; it is never deleted automatically;
4. replace the live database by the copy: checkpoint and close it, require that no ``-wal``,
   ``-shm`` or ``-journal`` file is left, rename, flush the directory.

A crash before step 4 leaves the old database (the next start repeats the flow and removes the stale
copy); after it the complete new one. An empty database is created in place in one transaction.
The upgrade backup of a database migrated from the Drizzle head is exactly what 1.1.0 and the
Python Local before the sync client accept, so it is the way back until the first sync write.
"""

import hashlib
import logging
import os
import shutil
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from inventory_domain import json_values
from inventory_domain.identity import timestamp

from .backups import BLOCK, sync_directory
from .database import (
    HashSource, IncompatibleDatabase, Migration, Upgraded, check_integrity, content_fingerprint,
    head_state, inspect_schema, migrate_schema, open_schema, table_columns, upgrade_connection,
)
from .exchange import create_private, finish
from .upgrade_backup import (
    BACKUP_DIRECTORY, OWNER, RESERVE_MINIMUM, UpgradeBackupFailed, _copy_database, _describe, _megabytes,
    _remove_stale,
)
from .version import application_version

logger = logging.getLogger("inventory_local")

WORKING_SUFFIX = ".upgrade"
SIDECARS = ("-wal", "-shm", "-journal")
MANIFEST = "manifest.json"


def working_copy(path: Path) -> Path:
    return path.with_name(path.name + WORKING_SUFFIX)


def _discard(path: Path) -> None:
    for candidate in (path, *(path.with_name(path.name + suffix) for suffix in SIDECARS)):
        candidate.unlink(missing_ok=True)


def file_hashes(attachments: Path) -> HashSource:
    """Hash stored originals ``<id>.blob`` that exist with the recorded size."""
    def hashes(attachment_id: str, byte_size: int) -> str | None:
        original = attachments / f"{attachment_id}.blob"
        try:
            if not original.is_file() or original.stat().st_size != byte_size:
                return None
            digest = hashlib.sha256()
            with original.open("rb") as file:
                for block in iter(lambda: file.read(BLOCK), b""):
                    digest.update(block)
            return digest.hexdigest()
        except FileNotFoundError:
            return None
    return hashes


def _require_space(database: Path, backups: Path, free_space: Callable[[Path], int]) -> None:
    """Room for the working copy beside the database and the upgrade backup, each with the reserve."""
    size = sum(
        candidate.stat().st_size for candidate in (database, *(database.with_name(database.name + s) for s in SIDECARS))
        if candidate.is_file()
    )
    needed = size + max(size // 10, RESERVE_MINIMUM)
    backups.mkdir(parents=True, exist_ok=True, mode=0o700)
    places = {database.parent: needed}
    if os.stat(backups).st_dev == os.stat(database.parent).st_dev:
        places[database.parent] += size
    else:
        places[backups] = needed
    for place, amount in places.items():
        available = free_space(place)
        if available < amount:
            raise UpgradeBackupFailed(
                f"There is not enough free space to update the database: {_megabytes(amount)} are needed in "
                f"{place}, {_megabytes(available)} are available. Free up space and start again; no data was changed."
            )


def _write_upgrade_backup(
    database: Path, backups: Path, upgraded: Upgraded, migrations: tuple[Migration, ...],
) -> Path:
    """Copy the unchanged live database into a verified, published upgrade backup."""
    _remove_stale(backups)
    staging = backups / f".incomplete-{uuid.uuid4()}"
    staging.mkdir(parents=True, mode=0o700)
    try:
        with create_private(staging / OWNER) as file:
            finish(file)
        entry = {"path": "inventory.db", **_copy_database(database, staging / "inventory.db")}
        with closing(sqlite3.connect(staging / "inventory.db", autocommit=True)) as copy:
            if inspect_schema(copy, migrations) != upgraded.origin:
                raise UpgradeBackupFailed("The upgrade backup does not have the schema of the database.")
            if content_fingerprint(copy, table_columns(copy)) != upgraded.content_before:
                raise UpgradeBackupFailed("The upgrade backup does not have the content of the database.")
        manifest = {
            "version": 1, "kind": "schema", "created_at": timestamp(), "application_version": application_version(),
            "from": upgraded.origin.name, "to": upgraded.head.name, "content_sha256": upgraded.content_before,
            "files": [entry],
        }
        with create_private(staging / MANIFEST) as file:
            file.write((json_values.dumps_indented(manifest) + "\n").encode())
            finish(file)
        if _describe(staging / "inventory.db") != {"byte_size": entry["byte_size"], "sha256": entry["sha256"]}:
            raise UpgradeBackupFailed("The upgrade backup of the database does not match its source.")
        (staging / OWNER).unlink()
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        final = backups / f"schema-{upgraded.origin.name}-{stamp}-{uuid.uuid4().hex[:8]}"
        os.rename(staging, final)
        sync_directory(backups)
        return final
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _replace(database: Path, work: Path) -> None:
    """Swap the verified copy in; the old file must not leave sidecars a later open would apply."""
    with closing(sqlite3.connect(database, autocommit=True)) as live:
        live.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    if any(database.with_name(database.name + suffix).exists() for suffix in SIDECARS):
        raise UpgradeBackupFailed("The database still has SQLite journal files; it cannot be updated now.")
    if any(work.with_name(work.name + suffix).exists() for suffix in SIDECARS):
        raise UpgradeBackupFailed("The updated copy still has SQLite journal files.")
    os.replace(work, database)
    sync_directory(database.parent)


def upgrade_database(
    database: Path, migrations: tuple[Migration, ...], *, backups: Path, hashes: HashSource,
    free_space: Callable[[Path], int] | None = None, fault: Callable[[str], None] | None = None,
) -> tuple[Upgraded, Path]:
    """Migrate a live database below head through a verified working copy (see the module).

    Args:
        backups: The ``upgrade-backups`` directory of the root.
        hashes: Hash source for attachments without hash (see ``database.fill_attachment_hashes``).
        fault: Test hook called after the steps ``copied``, ``migrated``, ``backed-up`` and
            ``replaced``; a ``BaseException`` raised there simulates a crash.

    Returns:
        The migration outcome and the published upgrade backup.

    Raises:
        IncompatibleDatabase: The database or the migrated copy failed a check; nothing changed.
        UpgradeBackupFailed: Not enough space or a failed backup; nothing changed.
    """
    fault = fault or (lambda _step: None)
    work = working_copy(database)
    _discard(work)
    _require_space(database, backups, free_space or (lambda path: shutil.disk_usage(path).free))
    try:
        with closing(sqlite3.connect(database, autocommit=True)) as source, \
                closing(sqlite3.connect(work, autocommit=True)) as target:
            source.backup(target)
        fault("copied")
        with open_schema(work) as (connection, _driver):
            upgraded = upgrade_connection(connection, migrations, hashes, timestamp())
        with work.open("r+b") as file:
            os.fsync(file.fileno())
        fault("migrated")
        backup = _write_upgrade_backup(database, backups, upgraded, migrations)
        fault("backed-up")
        _replace(database, work)
    except Exception:
        _discard(work)
        raise
    fault("replaced")
    return upgraded, backup


def prepare_database(
    path: Path, migrations: tuple[Migration, ...], *, root: Path | None = None, attachments: Path | None = None,
    free_space: Callable[[Path], int] | None = None, fault: Callable[[str], None] | None = None,
) -> str:
    """Open the database at head: create an empty one, accept one at head, migrate an older one.

    Args:
        root: The data root, whose ``upgrade-backups`` receives the backup of a migrated database.
        attachments: The directory of stored originals (hashes for attachments without one).
        free_space, fault: Test hooks of :func:`upgrade_database`.

    Returns:
        ``initialized``, ``existing`` or ``upgraded``.

    Raises:
        IncompatibleDatabase: Another application's database, a newer or unknown revision, a schema
            or content mismatch or failed integrity checks; the database is not changed.
        UpgradeBackupFailed: The database could not be backed up before its migration.
        ValueError: A migration is needed but ``root`` or ``attachments`` is missing.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    _discard(working_copy(path))
    with open_schema(path) as (connection, driver):
        # Reserve the write transaction before inspection so the state cannot change.
        driver.execute("BEGIN IMMEDIATE")
        try:
            state = inspect_schema(driver, migrations)
            if state.empty:
                migrate_schema(connection, migrations, state)
                if inspect_schema(driver, migrations) != head_state(migrations):
                    raise IncompatibleDatabase("The new database does not have this version's schema.")
            driver.execute("COMMIT")
        except BaseException:
            driver.execute("ROLLBACK")
            raise
        if state.empty:
            return "initialized"
        if state == head_state(migrations):
            check_integrity(driver)
            return "existing"
    if root is None or attachments is None:
        raise ValueError("Migrating the database needs the data root and the attachments directory.")
    upgraded, backup = upgrade_database(
        path, migrations, backups=root / BACKUP_DIRECTORY, hashes=file_hashes(attachments),
        free_space=free_space, fault=fault,
    )
    # The log line carries no content, only states, fingerprints and counts.
    logger.info(
        "Database schema migrated from %s to %s; content %s before, %s after; %d attachment hashes filled, "
        "%d attachments reported; upgrade backup %s",
        upgraded.origin.name, upgraded.head.name, upgraded.content_before, upgraded.content_after,
        upgraded.filled_hashes, upgraded.reported_attachments, backup.name,
    )
    return "upgraded"

