"""Restore of server backups by the operator, with the server stopped: full and single-account.

A restore holds the root lock (so the server of this root is stopped) and the maintenance lock in
``restore`` mode (so no operator command or backup runs), verifies the archive completely and refuses
another kind, dialect or a newer schema. The current database decides what happens before any change:
missing (SQLite file absent or empty, PostgreSQL schema without tables) → no pre-restore backup;
present but unusable (damaged, foreign, revision other than head) → refused; usable → a pre-restore
backup of the same kind is written first and its failure stops the restore.

The archive is loaded into a working copy at the archive's schema revision and migrated to head:
SQLite uses a new database file next to the live one (``data/server.db.restore``, for an account
restore ``data/server.db.account-restore``), PostgreSQL a temporary schema inside the one restoring
transaction. Restore rules are applied there (:func:`_apply_rules`), relations are checked, and the
needed originals are written into ``files/`` as published instances. Only then is the result
activated, which is the point of no return:

- Full restore on SQLite: write ``config/recovery-pending`` naming the working file, checkpoint and
  close the old database and remove its ``-wal``/``-shm`` (a stale WAL must never be applied to the
  new file), rename, flush the directory, remove the marker. :func:`finish_interrupted` completes an
  activation a crash interrupted, at the next server start or restore.
- Full restore on PostgreSQL and every account restore: one transaction replaces the rows.

Anything before activation keeps the old state; originals written for a failed restore are removed
by the normal file cleanup, and instances the restored state no longer references are released by it.
"""

import hashlib
import json
import os
import sqlite3
import zipfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from sqlalchemy import Connection, Engine, delete, exists, inspect, insert, select, text, update
from sqlalchemy.exc import SQLAlchemyError

from inventory_domain.identity import new_id

from . import backups
from .accounts import find_account
from .backups import verify_backup
from .configuration import ServerConfiguration
from .database import (
    create_database_engine, create_sqlite_engine, head_revision, schema_status, upgrade_to, write_connection,
)
from .files import READ_BUFFER, _fsync_directory, verify
from .root import ServerPaths, check_root, create_directories, hold_maintenance_lock, hold_root_lock
from .schema import (
    account_data, accounts, backup_schedule, devices, feed_entries, file_instances, file_references, file_uploads, inventory_attachments,
    metadata, objects, pairing_codes, server_identity, sync_devices, sync_receipts,
)

WORKING_FILE = "server.db.restore"
ACCOUNT_WORKING_FILE = "server.db.account-restore"
SQLITE_SUFFIXES = ("-journal", "-wal", "-shm")
BATCH = 500
# Account restore keeps these rows of the account; every other account-scoped row is replaced.
ACCOUNT_KEPT = ("accounts", "account_profiles", "devices", "pairing_codes", "file_instances", "account_data")

# Test hook: called with the name of each stage (``verified``, ``pre-restore``, ``loaded``,
# ``originals``, ``marker``, ``activated``).
stage_hook: Callable[[str], None] | None = None


class RestoreError(Exception):
    """A restore was refused or failed before activation; the current state is unchanged."""


@dataclass(slots=True)
class Current:
    """What a usable current database contributes to a restore."""

    server_id: str
    generations: dict[str, int]
    devices: list[dict[str, Any]] = field(default_factory=list)
    schedule: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Restored:
    """The outcome of a restore."""

    accounts: dict[str, int]
    suspended: int
    pre_restore: Path | None


def _stage(name: str) -> None:
    if stage_hook is not None:
        stage_hook(name)


def _now_text() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# Activation of a SQLite full restore and its recovery


def _remove_sqlite(file: Path) -> None:
    for path in (file, *(file.with_name(file.name + suffix) for suffix in SQLITE_SUFFIXES)):
        path.unlink(missing_ok=True)


def _close_old_database(file: Path) -> None:
    """Fold the old database's WAL into it and remove its side files, so none can apply to the new file.

    Raises:
        sqlite3.Error: The old database cannot be opened or checkpointed.
    """
    if file.exists():
        connection = sqlite3.connect(file, timeout=10, autocommit=True)
        try:
            # A read rolls back a hot journal; TRUNCATE leaves an empty WAL once every frame is written back.
            connection.execute("SELECT count(*) FROM sqlite_master").fetchall()
            busy, _, _ = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy:
                raise sqlite3.OperationalError("The old database is still in use.")
        finally:
            connection.close()
    for suffix in SQLITE_SUFFIXES:
        file.with_name(file.name + suffix).unlink(missing_ok=True)


def _write_marker(paths: ServerPaths) -> None:
    content = json.dumps({"operation": "restore", "working": WORKING_FILE}).encode()
    fd = os.open(paths.recovery_marker, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, content)
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_directory(paths.config)


def _complete_activation(paths: ServerPaths) -> None:
    """Replace the live SQLite file by the working file named in the marker, then remove the marker."""
    working = paths.data / WORKING_FILE
    if working.exists():
        _close_old_database(paths.database)
        os.rename(working, paths.database)
        _fsync_directory(paths.data)
    _stage("activated")
    paths.recovery_marker.unlink()
    _fsync_directory(paths.config)


def finish_interrupted(paths: ServerPaths) -> bool:
    """Complete a SQLite full restore whose activation a crash interrupted; drop stale working files.

    The caller holds the root lock and the maintenance lock in ``restore`` mode.

    Returns:
        Whether an interrupted activation was completed.

    Raises:
        ValueError: The marker is not one a restore writes.
        OSError, sqlite3.Error: The activation cannot be completed; the marker stays.
    """
    if not paths.recovery_marker.exists():
        for name in (WORKING_FILE, ACCOUNT_WORKING_FILE):
            _remove_sqlite(paths.data / name)
        return False
    marker = json.loads(paths.recovery_marker.read_text())
    if marker != {"operation": "restore", "working": WORKING_FILE}:
        raise ValueError("config/recovery-pending was not written by a restore; check the data root by hand.")
    _complete_activation(paths)
    return True


def recover_at_start(paths: ServerPaths) -> bool:
    """Run :func:`finish_interrupted` at server start under the root lock the caller holds.

    Only a pending activation needs the maintenance lock, which keeps operator commands away while the
    database file is replaced.

    Returns:
        Whether an interrupted activation was completed.

    Raises:
        MaintenanceBusy: An operator command runs while an activation must be completed.
        ValueError, OSError, sqlite3.Error: As :func:`finish_interrupted`.
    """
    if not paths.recovery_marker.exists():
        return finish_interrupted(paths)
    with hold_maintenance_lock(paths, "restore"):
        return finish_interrupted(paths)


# Working copy


def _quoted(name: str) -> str:
    if '"' in name or not name:
        raise RestoreError(f"Invalid name {name!r} in the archive.")
    return f'"{name}"'


def _load(work: Connection, archive: zipfile.ZipFile, manifest: dict[str, Any]) -> None:
    """Create the archive's schema revision on ``work``, load every table, then migrate to head."""
    upgrade_to(work, manifest["schema_revision"])
    present = set(inspect(work).get_table_names())
    # Migrations seed rows (the server identity); the archive replaces all of them.
    for table in reversed(metadata.sorted_tables):
        if table.name in present:
            work.execute(delete(table))
    for member in manifest["members"]:
        if "table" not in member or not member["rows"]:
            continue
        columns = member["columns"]
        statement = text(
            f"INSERT INTO {_quoted(member['table'])} ({', '.join(map(_quoted, columns))}) "
            f"VALUES ({', '.join(f':p{index}' for index in range(len(columns)))})"
        )
        batch: list[dict[str, Any]] = []
        with archive.open(member["path"]) as stream:
            for line in stream:
                batch.append({f"p{index}": value for index, value in enumerate(json.loads(line))})
                if len(batch) == BATCH:
                    work.execute(statement, batch)
                    batch = []
        if batch:
            work.execute(statement, batch)
    upgrade_to(work, "head")


def _apply_rules(work: Connection, kind: str, current: Current | None, credentials_from_current: bool, now: str) -> int:
    """Turn the loaded archive into the state to activate; return the number of suspended devices.

    Every account gets a new generation above the archive's and the current one, with an empty feed;
    attachment references kept only for dropped feed entries go, and instances nothing references are
    not restored. A full restore takes the devices from the current database or restores them suspended;
    in the latter case the generations devices hold are unknown, so every account also gets a new account
    data ID and devices rebind (``foreign-account-data``) instead of taking an equal generation for theirs.
    """
    generations = dict(work.execute(select(account_data.c.account_id, account_data.c.generation)).all())
    for table in (sync_receipts, sync_devices, feed_entries, file_uploads, pairing_codes):
        work.execute(delete(table))
    for account_id, generation in generations.items():
        known = current.generations.get(account_id, 0) if current is not None else 0
        work.execute(update(account_data).where(account_data.c.account_id == account_id).values(
            generation=max(generation, known) + 1, feed_head=0, retained_after=0,
        ))
    work.execute(delete(file_references).where(file_references.c.holder_kind.not_in(backups.CAPTURED_HOLDERS)))
    deleted_attachment = exists().where(
        objects.c.account_id == file_references.c.account_id, objects.c.kind == "attachment",
        objects.c.id == file_references.c.holder_id, objects.c.deleted == 1,
    )
    bound_attachment = exists().where(
        inventory_attachments.c.account_id == file_references.c.account_id,
        inventory_attachments.c.id == file_references.c.holder_id, inventory_attachments.c.deleted_at.is_(None),
    )
    work.execute(delete(file_references).where(
        file_references.c.holder_kind == "attachment", deleted_attachment, ~bound_attachment,
    ))
    work.execute(delete(file_instances).where(~exists().where(
        file_references.c.account_id == file_instances.c.account_id, file_references.c.instance_id == file_instances.c.id,
    )))
    if kind != "full":
        return 0
    # Server settings are no archive content: the current ones stay (none without a current database).
    work.execute(delete(backup_schedule))
    if current is not None and current.schedule:
        work.execute(insert(backup_schedule), current.schedule)
    if credentials_from_current:
        work.execute(delete(devices))
        rows = [row for row in current.devices if row["account_id"] in generations]
        if rows:
            work.execute(insert(devices), rows)
        return 0
    for account_id in generations:
        work.execute(update(account_data).where(account_data.c.account_id == account_id).values(data_id=new_id()))
    return work.execute(
        update(devices).where(devices.c.revoked_at.is_(None), devices.c.suspended_at.is_(None)).values(suspended_at=now)
    ).rowcount


def _check(work: Connection, manifest: dict[str, Any], sqlite_file: bool) -> list[tuple[str, str, str, int]]:
    """Check the working copy's schema and relations; return its instances (account, id, SHA-256, size).

    Raises:
        RestoreError: With the first violated rule.
    """
    if work.execute(text("SELECT version_num FROM alembic_version")).scalars().all() != [head_revision()]:
        raise RestoreError("The working copy did not reach this version's schema.")
    listed = set(work.execute(select(accounts.c.id)).scalars())
    with_data = set(work.execute(select(account_data.c.account_id)).scalars())
    if listed != set(manifest["accounts"]) or with_data != listed:
        raise RestoreError("The archive's accounts and account data do not match its manifest.")
    if manifest["kind"] == "full" and work.execute(select(server_identity.c.id)).scalars().all() != [manifest["server_id"]]:
        raise RestoreError("The archive's server identity does not match its manifest.")
    if sqlite_file:
        if work.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
            raise RestoreError("The working copy has broken relations.")
        if work.exec_driver_sql("PRAGMA integrity_check").scalar_one() != "ok":
            raise RestoreError("The working copy is damaged.")
    instances = [tuple(row) for row in work.execute(select(
        file_instances.c.account_id, file_instances.c.id, file_instances.c.sha256, file_instances.c.byte_size,
    ).order_by(file_instances.c.account_id, file_instances.c.id))]
    originals = {member["path"] for member in manifest["members"] if "table" not in member}
    for account_id, _, sha256, _ in instances:
        if f"originals/{account_id}/{sha256}" not in originals:
            raise RestoreError(f"The archive lacks the original {sha256} of account {account_id}.")
    return instances


# Originals


def _publish_original(paths: ServerPaths, archive: zipfile.ZipFile, account_id: str, instance_id: str, sha256: str,
                      byte_size: int) -> None:
    """Write one original from the archive as ``files/<instance_id>`` (read-only, flushed); keep an equal file."""
    folder = paths.originals / account_id
    files, staging = folder / "files", folder / "staging"
    for directory in (folder, files, staging):
        directory.mkdir(mode=0o700, exist_ok=True)
    target = files / instance_id
    if verify(target, sha256, byte_size):
        return
    temporary = staging / f"restore-{instance_id}"
    temporary.unlink(missing_ok=True)
    digest, written = hashlib.sha256(), 0
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        with archive.open(f"originals/{account_id}/{sha256}") as stream:
            while chunk := stream.read(READ_BUFFER):
                view = memoryview(chunk)
                while view:
                    view = view[os.write(fd, view):]
                digest.update(chunk)
                written += len(chunk)
        if (written, digest.hexdigest()) != (byte_size, sha256):
            raise RestoreError(f"The archive's original {sha256} does not match its hash.")
        os.fchmod(fd, 0o400)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        temporary.unlink(missing_ok=True)
        raise
    os.close(fd)
    os.rename(temporary, target)
    _fsync_directory(files)
    _fsync_directory(staging)


# Current database


def _database_state(engine: Engine, paths: ServerPaths) -> str:
    """``missing``, ``usable`` or ``unusable`` (see the module description)."""
    if engine.dialect.name == "sqlite" and (not paths.database.exists() or paths.database.stat().st_size == 0):
        return "missing"
    try:
        with engine.connect() as connection:
            if not inspect(connection).get_table_names():
                return "missing"
        return "usable" if schema_status(engine) == "ok" else "unusable"
    except (SQLAlchemyError, sqlite3.Error):
        return "unusable"


def _current(connection: Connection) -> Current:
    server_id = connection.execute(select(server_identity.c.id)).scalar_one()
    generations = dict(connection.execute(select(account_data.c.account_id, account_data.c.generation)).all())
    rows = [dict(row._mapping) for row in connection.execute(select(devices).order_by(devices.c.id))]
    settings = [dict(row._mapping) for row in connection.execute(select(backup_schedule))]
    return Current(server_id, generations, rows, settings)


@contextmanager
def _locked_tables(connection: Connection) -> Iterator[None]:
    """Keep other PostgreSQL sessions (servers of other roots on the same database) out until commit."""
    if connection.dialect.name == "postgresql":
        names = ", ".join(_quoted(table.name) for table in metadata.sorted_tables)
        connection.execute(text(f"LOCK TABLE {names} IN ACCESS EXCLUSIVE MODE"))
    yield


@contextmanager
def _postgresql_work(connection: Connection) -> Iterator[str]:
    """A temporary schema for the working copy inside the restoring transaction; yields its name.

    While the block runs, unqualified names resolve to the working schema; afterwards to the live one.
    """
    schema = f"restore_{new_id().replace('-', '')}"
    before = connection.execute(text("SHOW search_path")).scalar_one()
    connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
    try:
        yield schema
    finally:
        connection.execute(text(f"SET LOCAL search_path TO {before}"))


def _copy_all(connection: Connection, schema: str) -> None:
    """Replace every live row by the working schema's rows (PostgreSQL full restore)."""
    for table in reversed(metadata.sorted_tables):
        connection.execute(delete(table))
    for table in metadata.sorted_tables:
        columns = ", ".join(_quoted(column.name) for column in table.columns)
        connection.execute(text(
            f"INSERT INTO {_quoted(table.name)} ({columns}) SELECT {columns} FROM \"{schema}\".{_quoted(table.name)}"
        ))
    connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


# Restores


def _print(stdout: TextIO, message: str) -> None:
    print(message, file=stdout, flush=True)


def _check_space(paths: ServerPaths, manifest: dict[str, Any], reserve: int) -> None:
    tables = sum(member["bytes"] for member in manifest["members"] if "table" in member)
    originals = sum(member["bytes"] for member in manifest["members"] if "table" not in member)
    needed = 2 * tables + originals
    if backups._free_bytes(paths.data) < needed + reserve:
        raise RestoreError(f"The data root has too little free space (about {needed} bytes needed plus the reserve).")


def _point_of_no_return(stdout: TextIO) -> None:
    _print(stdout, "Point of no return: activating the restored state. Until here a failure kept the current state.")


def _restore_full(
    engine: Engine, paths: ServerPaths, archive: zipfile.ZipFile, manifest: dict[str, Any], current: Current | None,
    stdout: TextIO,
) -> tuple[dict[str, int], int]:
    now = _now_text()
    trusted = current is not None and current.server_id == manifest["server_id"]
    if engine.dialect.name == "sqlite":
        working = paths.data / WORKING_FILE
        _remove_sqlite(working)
        work_engine = create_sqlite_engine(working)
        try:
            with write_connection(work_engine) as work, work.begin():
                _load(work, archive, manifest)
                suspended = _apply_rules(work, "full", current, trusted, now)
                instances = _check(work, manifest, sqlite_file=True)
                generations = dict(work.execute(select(account_data.c.account_id, account_data.c.generation)).all())
        except BaseException:
            work_engine.dispose()
            _remove_sqlite(working)
            raise
        work_engine.dispose()
        _stage("loaded")
        for account_id, instance_id, sha256, byte_size in instances:
            _publish_original(paths, archive, account_id, instance_id, sha256, byte_size)
        _stage("originals")
        _point_of_no_return(stdout)
        _write_marker(paths)
        _stage("marker")
        _complete_activation(paths)
        return generations, suspended
    with write_connection(engine) as connection, connection.begin():
        if current is None:
            upgrade_to(connection, "head")
        with _locked_tables(connection):
            if current is not None:
                current = _current(connection)
                trusted = current.server_id == manifest["server_id"]
            with _postgresql_work(connection) as schema:
                _load(connection, archive, manifest)
                suspended = _apply_rules(connection, "full", current, trusted, now)
                instances = _check(connection, manifest, sqlite_file=False)
                generations = dict(connection.execute(select(account_data.c.account_id, account_data.c.generation)).all())
            _copy_all(connection, schema)
            _stage("loaded")
            for account_id, instance_id, sha256, byte_size in instances:
                _publish_original(paths, archive, account_id, instance_id, sha256, byte_size)
            _stage("originals")
            _point_of_no_return(stdout)
    _stage("activated")
    return generations, suspended


def _replace_account(
    connection: Connection, paths: ServerPaths, archive: zipfile.ZipFile, account_id: str, schema: str,
    stdout: TextIO,
) -> None:
    """Replace the account's inventory data by the working copy in ``schema`` inside the caller's transaction.

    Instances: the account's published instance of the same content is reused; other content gets its
    archive instance ID, or a new one if that ID is taken, and its file is written before the commit.
    """
    work = f'"{schema}".'
    work_instances = connection.execute(text(
        f"SELECT id, sha256, byte_size FROM {work}file_instances WHERE account_id = :a ORDER BY id"
    ), {"a": account_id}).all()
    live = connection.execute(select(file_instances.c.id, file_instances.c.sha256, file_instances.c.byte_size,
                                     file_instances.c.state).where(file_instances.c.account_id == account_id)).all()
    published = {row.sha256: row for row in live if row.state == "published"}
    taken = {row.id for row in live}
    mapping: dict[str, str] = {}
    created = []
    for instance_id, sha256, byte_size in work_instances:
        if sha256 in published:
            if published[sha256].byte_size != byte_size:
                raise RestoreError(f"The stored original {sha256} has another size than the archive's.")
            mapping[instance_id] = published[sha256].id
            continue
        target = instance_id if instance_id not in taken else new_id()
        mapping[instance_id] = target
        created.append({"account_id": account_id, "id": target, "sha256": sha256, "byte_size": byte_size,
                        "state": "published", "created_at": _now_text()})
    references = [
        {"account_id": account_id, "instance_id": mapping[row.instance_id], "holder_kind": row.holder_kind,
         "holder_id": row.holder_id, "expires_at": row.expires_at}
        for row in connection.execute(text(
            f"SELECT instance_id, holder_kind, holder_id, expires_at FROM {work}file_references WHERE account_id = :a"
        ), {"a": account_id})
    ]
    for table in reversed(metadata.sorted_tables):
        if "account_id" in table.c and table.name not in ACCOUNT_KEPT:
            connection.execute(delete(table).where(table.c.account_id == account_id))
    data = connection.execute(text(
        f"SELECT data_id, generation FROM {work}account_data WHERE account_id = :a"
    ), {"a": account_id}).one()
    connection.execute(update(account_data).where(account_data.c.account_id == account_id).values(
        data_id=data.data_id, generation=data.generation, feed_head=0, retained_after=0,
    ))
    for table in metadata.sorted_tables:
        if "account_id" in table.c and table.name not in ACCOUNT_KEPT and table.name != "file_references":
            columns = ", ".join(_quoted(column.name) for column in table.columns)
            connection.execute(text(
                f"INSERT INTO {_quoted(table.name)} ({columns}) SELECT {columns} FROM {work}{_quoted(table.name)} "
                "WHERE account_id = :a"
            ), {"a": account_id})
    if created:
        connection.execute(insert(file_instances), created)
    if references:
        connection.execute(insert(file_references), references)
    _stage("loaded")
    for row in created:
        _publish_original(paths, archive, account_id, row["id"], row["sha256"], row["byte_size"])
    _stage("originals")
    _point_of_no_return(stdout)


def _restore_account(
    engine: Engine, paths: ServerPaths, archive: zipfile.ZipFile, manifest: dict[str, Any], account_id: str,
    stdout: TextIO,
) -> int:
    if engine.dialect.name == "sqlite":
        with engine.connect() as connection:
            current = _current(connection)
        working = paths.data / ACCOUNT_WORKING_FILE
        _remove_sqlite(working)
        work_engine = create_sqlite_engine(working)
        try:
            with write_connection(work_engine) as work, work.begin():
                _load(work, archive, manifest)
                _apply_rules(work, "account", current, False, _now_text())
                _check(work, manifest, sqlite_file=True)
            work_engine.dispose()
            with write_connection(engine) as connection:
                driver = connection.connection.driver_connection
                driver.execute("ATTACH DATABASE ? AS restore_work", (str(working),))
                try:
                    with connection.begin():
                        _replace_account(connection, paths, archive, account_id, "restore_work", stdout)
                finally:
                    driver.execute("DETACH DATABASE restore_work")
        finally:
            work_engine.dispose()
            _remove_sqlite(working)
    else:
        with write_connection(engine) as connection, connection.begin():
            connection.execute(
                select(account_data.c.account_id).where(account_data.c.account_id == account_id).with_for_update()
            )
            current = _current(connection)
            with _postgresql_work(connection) as schema:
                _load(connection, archive, manifest)
                _apply_rules(connection, "account", current, False, _now_text())
                _check(connection, manifest, sqlite_file=False)
            _replace_account(connection, paths, archive, account_id, schema, stdout)
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    _stage("activated")
    with engine.connect() as connection:
        return connection.execute(
            select(account_data.c.generation).where(account_data.c.account_id == account_id)
        ).scalar_one()


def restore(
    configuration: ServerConfiguration, kind: str, file: Path, confirm: str, stdout: TextIO, account: str | None = None,
) -> Restored:
    """Restore a full or account backup into the stopped server's root.

    Args:
        kind: ``full`` or ``account``; must match the archive.
        confirm: ``full`` for a full restore, the account's ID for an account restore.
        account: The account (ID or name) of an account restore; it must exist and be the archive's account.

    Raises:
        RestoreError, BackupError: Refused or failed before activation; nothing changed.
        AccountError: The account does not exist.
        ValueError: The server runs on this root, or another maintenance holds the lock.
        OSError, sqlite3.Error, SQLAlchemyError: The root or database cannot be used.
    """
    paths = ServerPaths(configuration.root)
    check_root(paths)
    create_directories(paths)
    with ExitStack() as locks:
        try:
            locks.enter_context(hold_root_lock(paths))
        except ValueError:
            raise RestoreError("The server is running on this data root; stop it before restoring.") from None
        locks.enter_context(hold_maintenance_lock(paths, "restore"))
        if finish_interrupted(paths):
            _print(stdout, "Completed the activation of an interrupted restore.")
        manifest = verify_backup(file)
        _stage("verified")
        _print(stdout, f"Verified {file}: {manifest['kind']} backup of {len(manifest['accounts'])} account(s), "
                       f"created {manifest['created_at']}.")
        if manifest["kind"] != kind:
            raise RestoreError(f"The archive is a {manifest['kind']} backup; this restore needs a {kind} backup.")
        engine = create_database_engine(paths, configuration.database_url)
        try:
            if manifest["dialect"] != engine.dialect.name:
                raise RestoreError(
                    f"The archive was taken on {manifest['dialect']}; it restores only into {manifest['dialect']}."
                )
            state = _database_state(engine, paths)
            if state == "unusable":
                raise RestoreError(
                    "The current database cannot be used (damaged, foreign or another schema revision). Start "
                    "this version's server once to upgrade it, or move it away (SQLite: data/server.db and its "
                    "side files; PostgreSQL: use an empty database), then restore again."
                )
            account_id = None
            if kind == "account":
                if state != "usable":
                    raise RestoreError("An account restore needs the current database with that account.")
                account_id = find_account(engine, account).id
                if manifest["accounts"] != [account_id]:
                    raise RestoreError("The archive belongs to another account; an account restores only into itself.")
            if confirm != (account_id if kind == "account" else "full"):
                raise RestoreError(
                    "The confirmation does not match; repeat --confirm "
                    + (f"{account_id}." if kind == "account" else "full.")
                )
            _check_space(paths, manifest, configuration.free_space_reserve)
            pre_restore = None
            current = None
            if state == "usable":
                created = backups.create_backup(
                    engine, paths, backups.backup_directory(paths, configuration.backup_directory), kind, account_id,
                    origin="pre-restore", free_space_reserve=configuration.free_space_reserve,
                )
                pre_restore = created.path
                _print(stdout, f"Pre-restore backup of the current state: {pre_restore}")
                with engine.connect() as connection:
                    current = _current(connection)
            else:
                _print(stdout, "No current database: nothing to back up before the restore.")
            _stage("pre-restore")
            with zipfile.ZipFile(file) as archive:
                if kind == "full":
                    if engine.dialect.name == "sqlite":
                        engine.dispose()
                    generations, suspended = _restore_full(engine, paths, archive, manifest, current, stdout)
                else:
                    generations = {account_id: _restore_account(engine, paths, archive, manifest, account_id, stdout)}
                    suspended = 0
        finally:
            engine.dispose()
    return Restored(generations, suspended, pre_restore)
