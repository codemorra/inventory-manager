"""Server backups: archive format v1, consistent capture while the server runs, verification and listing.

An archive is one ZIP file ``inventory-server-<kind>-<UTC>-<run>.zip`` (kind ``full`` or ``account``)
with ``manifest.json`` as its last member, every captured table as JSON Lines below ``tables/`` and
every needed original below ``originals/<account-id>/<sha256>``. The manifest names format, kind,
origin, dialect, schema revision and family, server identity, the accounts, the creation time and,
per member, its path, byte size and SHA-256; table members also carry their columns and row count.
A row is one JSON array of its column values in manifest order; the schema has only text and integer
columns, so strings, integers and ``null`` keep every value exactly.

Capture (see :func:`create_backup`) reads every table row from one read snapshot while the server
may write. Originals are held by ``backup`` references (holder ID = run ID) from before the snapshot
until their bytes are copied and verified outside any transaction, so cleanup cannot release them
meanwhile. Not captured: uploads, ``upload`` holds, pairing codes, the device sync state, receipts
and the migration ledger. A full backup holds every account with the server identity and devices; an
account backup only the rows of that one account and none of its devices.

A database of an older revision can be captured too, which the server start does before it migrates one:
the archive then holds the captured tables and columns that database has and names its revision.

An archive is written as ``*.partial`` and renamed only after it is complete and flushed, so a run
never leaves a complete-looking archive behind. The caller holds the maintenance lock in ``backup``
mode (:func:`inventory_server.root.hold_maintenance_lock`): one run at a time, so a run removes the
references and partial files any earlier run left behind.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, Engine, Table, and_, column, delete, exists, inspect, select, text

from inventory_domain.identity import new_id

from .database import known_revisions, write_connection
from .files import READ_BUFFER, SHA256, UUID_TEXT, _fsync_directory, _upsert
from .root import ServerPaths
from .sync_service import read_connection
from .schema import (
    SCHEMA_FAMILY, account_data, account_profiles, accounts, devices, feed_entries, file_instances, file_references,
    objects, server_identity,
)

logger = logging.getLogger("inventory_server.backups")

FORMAT = "inventory-server-backup"
FORMAT_VERSION = 1
MANIFEST = "manifest.json"
MANIFEST_LIMIT = 64 * 1024 * 1024
# A row holds at most two documents of the sync message limit (16 MiB) plus escaping.
LINE_LIMIT = 256 * 1024 * 1024
KINDS = ("full", "account")
# Written by the server itself and never pruned: ``pre-replacement`` before a device replaces an account's
# data, ``pre-migration`` before a start migrates the database.
ORIGINS = ("manual", "scheduled", "pre-restore", "pre-replacement", "pre-migration")
PARTIAL = ".partial"
NAME = re.compile(r"inventory-server-(full|account)-[0-9]{8}T[0-9]{9}Z-[0-9a-f]{8}\.zip\Z")
# Rows that hold an original in an archive; ``upload`` holds and ``backup`` references are never captured.
CAPTURED_HOLDERS = ("attachment", "case")
# Captured tables, parents before children (the order restores insert in).
TABLES: tuple[Table, ...] = (
    server_identity, accounts, account_data, account_profiles, devices, objects, feed_entries, file_instances,
    file_references,
)
# Inventory domain tables archives of revisions up to 0008 hold; revision 0009 dropped them. Nothing ever
# wrote them, so such a member is accepted only when it is empty.
RETIRED_TABLES = (
    "inventory_groups", "inventories", "inventory_fields", "inventory_field_options", "inventory_items",
    "inventory_item_values", "inventory_templates", "inventory_attachments", "inventory_views",
)
# Tables only a full backup holds.
SERVER_TABLES = ("server_identity", "devices")

# Test hook: called with the name of each capture stage (``held``, ``captured``, ``copied``).
stage_hook: Callable[[str], None] | None = None


class BackupError(Exception):
    """A backup was not written or an archive was refused; nothing in the database changed for good."""


@dataclass(frozen=True, slots=True)
class CreatedBackup:
    """A complete archive."""

    path: Path
    kind: str
    accounts: tuple[str, ...]
    originals: int
    byte_size: int


@dataclass(frozen=True, slots=True)
class ListedBackup:
    """An archive found in a backup directory; ``manifest`` is ``None`` when it is damaged."""

    path: Path
    byte_size: int
    manifest: dict[str, Any] | None


def _stage(name: str) -> None:
    if stage_hook is not None:
        stage_hook(name)


def _now() -> datetime:
    return datetime.now(UTC)


def _text(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def backup_directory(paths: ServerPaths, configured: Path | None) -> Path:
    """The configured backup directory, else ``<root>/backups``."""
    return configured if configured is not None else paths.root / "backups"


# References


def _has_references(connection: Connection) -> bool:
    """Whether the database has the original tables; revisions before 0005 hold no originals."""
    return inspect(connection).has_table(file_references.name)


def release_references(engine: Engine, run_id: str | None = None) -> None:
    """Drop the ``backup`` references of one run, or of every run when ``run_id`` is ``None``.

    Without ``run_id`` the caller must hold the maintenance lock, so no run is still copying.
    """
    condition = [file_references.c.holder_kind == "backup"]
    if run_id is not None:
        condition.append(file_references.c.holder_id == run_id)
    with write_connection(engine) as connection, connection.begin():
        if _has_references(connection):
            connection.execute(delete(file_references).where(*condition))


def _referenced(account_id: str | None):
    """Published instances held by an attachment or case (of ``account_id`` if given)."""
    holder = exists().where(
        file_references.c.account_id == file_instances.c.account_id,
        file_references.c.instance_id == file_instances.c.id,
        file_references.c.holder_kind.in_(CAPTURED_HOLDERS),
    )
    condition = [file_instances.c.state == "published", holder]
    if account_id is not None:
        condition.append(file_instances.c.account_id == account_id)
    return and_(*condition)


def _hold(connection: Connection, run_id: str, instances: Iterable[tuple[str, str]]) -> None:
    rows = [
        {"account_id": account, "instance_id": instance, "holder_kind": "backup", "holder_id": run_id, "expires_at": None}
        for account, instance in instances
    ]
    if rows:
        connection.execute(_upsert(connection).on_conflict_do_nothing(
            index_elements=["account_id", "instance_id", "holder_kind", "holder_id"],
        ), rows)


def _hold_referenced(engine: Engine, run_id: str, account_id: str | None) -> tuple[set[tuple[str, str]], int]:
    """Hold every currently referenced published instance in scope; return them and their total size.

    The instance rows are locked for share first (PostgreSQL), so a release cannot start between
    reading them and committing the references.
    """
    with write_connection(engine) as connection, connection.begin():
        if not _has_references(connection):
            return set(), 0
        rows = connection.execute(
            select(file_instances.c.account_id, file_instances.c.id, file_instances.c.byte_size)
            .where(_referenced(account_id)).with_for_update(read=True, of=file_instances)
        ).all()
        held = {(row.account_id, row.id) for row in rows}
        _hold(connection, run_id, held)
    return held, sum(row.byte_size for row in rows)


def _hold_remaining(engine: Engine, run_id: str, wanted: set[tuple[str, str]]) -> None:
    """Hold instances the snapshot references that were published after the first hold.

    Raises:
        BackupError: One of them is no longer published (released after the snapshot).
    """
    if not wanted:
        return
    with write_connection(engine) as connection, connection.begin():
        for account, instance in sorted(wanted):
            row = connection.execute(select(file_instances.c.id).where(
                file_instances.c.account_id == account, file_instances.c.id == instance,
                file_instances.c.state == "published",
            ).with_for_update(read=True)).one_or_none()
            if row is None:
                raise BackupError("An original was released while the backup was taken; run the backup again.")
        _hold(connection, run_id, wanted)


# Capture


class _Archive(zipfile.ZipFile):
    """A ZIP file being written that knows its open member, so a failed run can be abandoned quietly."""

    member: "_Member | None" = None

    def abandon(self) -> None:
        """Close the open member and the directory of an archive whose file is deleted next.

        Errors are ignored here on purpose: the run already failed with its own error, which the caller
        re-raises, and the file is removed; this only keeps ``ZipFile`` from writing on a closed file later.
        """
        for close in ((self.member.stream.close,) if self.member else ()) + (self.close,):
            try:
                close()
            except (OSError, ValueError):
                pass


class _Member:
    """A ZIP member being written, with its byte count and SHA-256."""

    def __init__(self, archive: _Archive, path: str, compress: int, moment: datetime, size: int | None = None):
        info = zipfile.ZipInfo(path, date_time=moment.timetuple()[:6])
        info.compress_type = compress
        info.external_attr = 0o600 << 16
        if size is not None:
            info.file_size = size
        self.stream = archive.open(info, "w", force_zip64=size is None)
        archive.member = self
        self.archive = archive
        self.digest = hashlib.sha256()
        self.byte_size = 0

    def write(self, data: bytes) -> None:
        self.stream.write(data)
        self.digest.update(data)
        self.byte_size += len(data)

    def close(self) -> dict[str, Any]:
        self.stream.close()
        self.archive.member = None
        return {"bytes": self.byte_size, "sha256": self.digest.hexdigest()}


def _scope(table: Table, kind: str, account_id: str | None):
    """The rows of ``table`` a backup of ``kind`` captures."""
    condition = []
    if table is file_instances:
        condition.append(_referenced(None))
    elif table is file_references:
        condition.append(file_references.c.holder_kind.in_(CAPTURED_HOLDERS))
    if kind == "account":
        column = table.c.id if table is accounts else table.c.account_id
        condition.append(column == account_id)
    return and_(*condition) if condition else None


def _value(value: object) -> object:
    if value is None or isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool)):
        return value
    raise BackupError(f"A stored value of type {type(value).__name__} cannot be written to an archive.")


def _write_table(
    archive: _Archive, connection: Connection, table: Table, columns: list[str], kind: str, account_id: str | None,
    moment: datetime, instances: dict[tuple[str, str], tuple[str, int]],
) -> dict[str, Any]:
    """Write the rows of ``table`` in scope with ``columns``, the ones the database has at its revision."""
    query = select(*(table.c[name] if name in table.c else column(name) for name in columns)).select_from(table)
    query = query.order_by(*table.primary_key.columns)
    condition = _scope(table, kind, account_id)
    if condition is not None:
        query = query.where(condition)
    path = f"tables/{table.name}.jsonl"
    member = _Member(archive, path, zipfile.ZIP_DEFLATED, moment)
    count = 0
    for row in connection.execute(query.execution_options(yield_per=1000)):
        member.write((json.dumps([_value(value) for value in row], ensure_ascii=False, separators=(",", ":")) + "\n").encode())
        count += 1
        if table is file_instances:
            instances[row.account_id, row.id] = (row.sha256, row.byte_size)
    return {"path": path, **member.close(), "table": table.name, "columns": columns, "rows": count}


def _copy_original(
    archive: _Archive, paths: ServerPaths, account_id: str, instance_id: str, sha256: str, byte_size: int,
    moment: datetime,
) -> dict[str, Any]:
    """Copy one held original into the archive, verifying its bytes while they are read.

    Raises:
        BackupError: The stored file is missing or no longer has its size and hash.
    """
    source = paths.originals / account_id / "files" / instance_id
    try:
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise BackupError(f"The stored original {instance_id} of account {account_id} is missing.") from None
    path = f"originals/{account_id}/{sha256}"
    with os.fdopen(fd, "rb") as file:
        if os.fstat(file.fileno()).st_size != byte_size:
            raise BackupError(f"The stored original {instance_id} of account {account_id} is damaged.")
        member = _Member(archive, path, zipfile.ZIP_STORED, moment, byte_size)
        while chunk := file.read(READ_BUFFER):
            member.write(chunk)
        written = member.close()
    if written != {"bytes": byte_size, "sha256": sha256}:
        raise BackupError(f"The stored original {instance_id} of account {account_id} is damaged.")
    return {"path": path, **written}


def _database_bytes(engine: Engine, paths: ServerPaths) -> int:
    """The space the database occupies, as an upper estimate of its table members."""
    if engine.dialect.name == "sqlite":
        return sum(
            path.stat().st_size for path in (paths.database, paths.database.with_name(paths.database.name + "-wal"))
            if path.exists()
        )
    with engine.connect() as connection:
        return connection.execute(text(
            "SELECT coalesce(sum(pg_total_relation_size(c.oid)), 0) FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind = 'r' AND n.nspname = current_schema()"
        )).scalar_one()


def _remove_partials(directory: Path) -> None:
    for entry in directory.iterdir():
        if entry.name.endswith(PARTIAL) and NAME.match(entry.name[: -len(PARTIAL)]) and entry.is_file():
            entry.unlink(missing_ok=True)


def create_backup(
    engine: Engine, paths: ServerPaths, directory: Path, kind: str, account_id: str | None = None,
    origin: str = "manual", free_space_reserve: int = 0,
) -> CreatedBackup:
    """Write a complete, verified archive of the whole server or of one account into ``directory``.

    The caller holds the maintenance lock in ``backup`` mode (or ``restore`` mode for a pre-restore
    backup). Order: drop references of earlier runs → hold referenced originals → check free space →
    read all tables from one snapshot → hold originals published meanwhile → copy and verify originals
    → write the manifest → flush and rename. The run's references are dropped at the end, also on failure.

    Args:
        directory: Target directory; created owner-only if missing.
        kind: ``full`` or ``account``.
        account_id: The account of an ``account`` backup.
        origin: One of ``ORIGINS`` (retention prunes only scheduled ones).
        free_space_reserve: Bytes the target file system must keep free beyond the estimated size.

    Raises:
        BackupError: The account does not exist, space is short, an original is missing or damaged, or
            one was released in the short gap after the snapshot (run again).
        OSError: The archive cannot be written (a partial file is removed).
    """
    if kind not in KINDS or origin not in ORIGINS or (kind == "account") != (account_id is not None):
        raise ValueError("Invalid backup kind, origin or account.")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _remove_partials(directory)
    release_references(engine)
    run_id = new_id()
    moment = _now()
    name = f"inventory-server-{kind}-{moment.strftime('%Y%m%dT%H%M%S')}{moment.microsecond // 1000:03d}Z-{run_id[:8]}.zip"
    final = directory / name
    partial = directory / (name + PARTIAL)
    raw = archive = None
    try:
        held, held_bytes = _hold_referenced(engine, run_id, account_id)
        _stage("held")
        needed = held_bytes + _database_bytes(engine, paths)
        if _free_bytes(directory) < needed + free_space_reserve:
            raise BackupError(
                f"The backup directory has too little free space (about {needed} bytes needed plus the reserve)."
            )
        raw = os.fdopen(os.open(partial, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "wb")
        archive = _Archive(raw, "w", allowZip64=True)
        manifest, instances = _capture(archive, engine, kind, account_id, origin, moment)
        _stage("captured")
        _hold_remaining(engine, run_id, set(instances) - held)
        for (account, instance), (sha256, byte_size) in sorted(instances.items()):
            manifest["members"].append(_copy_original(archive, paths, account, instance, sha256, byte_size, moment))
        _stage("copied")
        content = (json.dumps(manifest, ensure_ascii=False, indent=1) + "\n").encode()
        member = _Member(archive, MANIFEST, zipfile.ZIP_DEFLATED, moment, len(content))
        member.write(content)
        member.close()
        archive.close()
        raw.flush()
        os.fsync(raw.fileno())
        raw.close()
        os.rename(partial, final)
        _fsync_directory(directory)
    except BaseException:
        if archive is not None:
            archive.abandon()
        if raw is not None:
            try:
                raw.close()
            except OSError:
                pass  # The run's own error is re-raised below and the file removed; a full disk can fail the flush.
        partial.unlink(missing_ok=True)
        raise
    finally:
        try:
            release_references(engine, run_id)
        except Exception:
            # Left for the next run, which drops every stale reference first.
            logger.exception("Backup references not released", extra={"backup": name})
    created = CreatedBackup(final, kind, tuple(manifest["accounts"]), len(instances), final.stat().st_size)
    logger.info("Backup created", extra={"backup": name, "kind": kind, "accounts": list(created.accounts)})
    return created


def _capture(
    archive: _Archive, engine: Engine, kind: str, account_id: str | None, origin: str, moment: datetime,
) -> tuple[dict[str, Any], dict[tuple[str, str], tuple[str, int]]]:
    """Write every table from one read snapshot; return the manifest so far and the originals it references."""
    instances: dict[tuple[str, str], tuple[str, int]] = {}
    with read_connection(engine) as connection:
        server = connection.execute(select(server_identity.c.id, server_identity.c.schema_family)).one()
        revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        query = select(accounts.c.id).order_by(accounts.c.id)
        if account_id is not None:
            query = query.where(accounts.c.id == account_id)
        scope = connection.execute(query).scalars().all()
        if account_id is not None and not scope:
            raise BackupError("The account no longer exists.")
        # The database's own columns, not this version's: before a migration it still has an older revision.
        schema = inspect(connection)
        present = set(schema.get_table_names())
        members = [
            _write_table(
                archive, connection, table, [item["name"] for item in schema.get_columns(table.name)], kind, account_id,
                moment, instances,
            )
            for table in TABLES if table.name in present and (kind == "full" or table.name not in SERVER_TABLES)
        ]
    manifest = {
        "format": FORMAT, "version": FORMAT_VERSION, "kind": kind, "origin": origin, "dialect": engine.dialect.name,
        "schema_revision": revision, "schema_family": server.schema_family, "server_id": server.id,
        "accounts": list(scope), "created_at": _text(moment), "members": members,
    }
    return manifest, instances


# Verification


def _refuse(member: str | None, reason: str) -> BackupError:
    return BackupError(f"Member {member}: {reason}" if member else reason)


def _check_manifest(manifest: object) -> dict[str, Any]:
    """Validate the manifest's shape, compatibility and member list.

    Raises:
        BackupError: With the first violated rule.
    """
    def require(condition: bool, reason: str) -> None:
        if not condition:
            raise _refuse(MANIFEST, reason)

    require(isinstance(manifest, dict), "not an object")
    require(manifest.get("format") == FORMAT, "not a server backup")
    require(manifest.get("version") == FORMAT_VERSION, "unsupported format version")
    require(manifest.get("kind") in KINDS and manifest.get("origin") in ORIGINS, "unknown kind or origin")
    require(manifest.get("dialect") in ("sqlite", "postgresql"), "unknown dialect")
    require(manifest.get("schema_family") == SCHEMA_FAMILY, "other schema family")
    revision = manifest.get("schema_revision")
    require(revision in known_revisions(), "newer or unknown schema revision; update the server")
    require(isinstance(manifest.get("server_id"), str) and UUID_TEXT.match(manifest["server_id"]), "invalid server ID")
    listed = manifest.get("accounts")
    require(
        isinstance(listed, list) and all(isinstance(a, str) and UUID_TEXT.match(a) for a in listed)
        and len(set(listed)) == len(listed), "invalid accounts",
    )
    require(manifest["kind"] == "full" or len(listed) == 1, "an account backup holds exactly one account")
    require(isinstance(manifest.get("created_at"), str), "invalid creation time")
    members = manifest.get("members")
    require(isinstance(members, list), "invalid member list")
    known_tables = {table.name for table in TABLES}
    paths, tables = set(), set()
    for member in members:
        require(isinstance(member, dict), "invalid member")
        path = member.get("path")
        require(isinstance(path, str) and path not in paths and path != MANIFEST, f"invalid or repeated path {path}")
        paths.add(path)
        require(
            type(member.get("bytes")) is int and member["bytes"] >= 0
            and isinstance(member.get("sha256"), str) and bool(SHA256.match(member["sha256"])),
            f"invalid size or hash of {path}",
        )
        if "table" in member:
            name, columns = member["table"], member.get("columns")
            require(
                name not in RETIRED_TABLES or member.get("rows") == 0,
                f"table {name} holds inventory domain rows, which no server version restores",
            )
            require(
                (name in known_tables or name in RETIRED_TABLES) and name not in tables and path == f"tables/{name}.jsonl"
                and (manifest["kind"] == "full" or name not in SERVER_TABLES),
                f"unexpected table {name}",
            )
            require(
                isinstance(columns, list) and columns and all(isinstance(c, str) for c in columns)
                and len(set(columns)) == len(columns) and type(member.get("rows")) is int and member["rows"] >= 0,
                f"invalid columns or row count of {path}",
            )
            tables.add(name)
        else:
            parts = path.split("/")
            require(
                len(parts) == 3 and parts[0] == "originals" and parts[1] in listed and parts[2] == member["sha256"],
                f"unexpected member {path}",
            )
    require({"accounts", "account_data"} <= tables, "required tables missing")
    require(manifest["kind"] == "account" or "server_identity" in tables, "server identity missing")
    return manifest


def _read_manifest(archive: zipfile.ZipFile) -> dict[str, Any]:
    try:
        info = archive.getinfo(MANIFEST)
    except KeyError:
        raise _refuse(None, "The file is not a server backup (no manifest).") from None
    if info.file_size > MANIFEST_LIMIT:
        raise _refuse(MANIFEST, "too large")
    try:
        with archive.open(info) as stream:
            content = stream.read(MANIFEST_LIMIT + 1)
        manifest = json.loads(content.decode("utf-8"))
    except (zipfile.BadZipFile, ValueError, OSError) as error:
        raise _refuse(MANIFEST, f"unreadable ({error})") from None
    manifest = _check_manifest(manifest)
    names = archive.namelist()
    expected = {member["path"] for member in manifest["members"]} | {MANIFEST}
    if len(names) != len(set(names)) or set(names) != expected:
        extra = sorted(set(names) - expected) or sorted(expected - set(names))
        raise _refuse(extra[0] if extra else None, "member list does not match the manifest")
    for member in manifest["members"]:
        if archive.getinfo(member["path"]).file_size != member["bytes"]:
            raise _refuse(member["path"], "size does not match the manifest")
    return manifest


def _check_row(line: bytes, columns: list[str], accounts_in_scope: set[str], table: str) -> None:
    row = json.loads(line.decode("utf-8"))
    if not isinstance(row, list) or len(row) != len(columns):
        raise ValueError("row does not match the columns")
    for value in row:
        if not (value is None or isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))):
            raise ValueError("value of an unsupported type")
    key = "id" if table == "accounts" else "account_id" if "account_id" in columns else None
    if key is not None and row[columns.index(key)] not in accounts_in_scope:
        raise ValueError("row of an account outside the backup")


def verify_backup(path: Path) -> dict[str, Any]:
    """Check an archive completely: manifest, member list, every size and hash, row shapes and counts.

    Returns:
        The manifest.

    Raises:
        BackupError: Naming the first failing member (or the archive itself if it is not a readable ZIP).
        OSError: The file cannot be read.
    """
    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise _refuse(None, "The file is not a complete backup archive (truncated or not a ZIP file).") from None
    with archive:
        manifest = _read_manifest(archive)
        scope = set(manifest["accounts"])
        for member in manifest["members"]:
            name = member["path"]
            digest, count, rows = hashlib.sha256(), 0, 0
            try:
                with archive.open(name) as stream:
                    if "table" in member:
                        while line := stream.readline(LINE_LIMIT + 1):
                            digest.update(line)
                            count += len(line)
                            if not line.endswith(b"\n"):
                                raise ValueError("incomplete or too long line")
                            _check_row(line, member["columns"], scope, member["table"])
                            rows += 1
                    else:
                        while chunk := stream.read(READ_BUFFER):
                            digest.update(chunk)
                            count += len(chunk)
            except (zipfile.BadZipFile, ValueError, OSError, EOFError) as error:
                raise _refuse(name, f"damaged ({error})") from None
            if count != member["bytes"] or digest.hexdigest() != member["sha256"]:
                raise _refuse(name, "content does not match its hash")
            if "table" in member and rows != member["rows"]:
                raise _refuse(name, "row count does not match the manifest")
    return manifest


def list_backups(directory: Path) -> list[ListedBackup]:
    """The archives in ``directory`` by name, each with its manifest if its ZIP directory and manifest are sound.

    Member hashes are not read; :func:`verify_backup` checks them.
    """
    if not directory.is_dir():
        return []
    found = []
    for entry in sorted(directory.iterdir()):
        if not NAME.match(entry.name) or not entry.is_file():
            continue
        try:
            with zipfile.ZipFile(entry) as archive:
                manifest = _read_manifest(archive)
        except (BackupError, zipfile.BadZipFile, OSError):
            manifest = None
        found.append(ListedBackup(entry, entry.stat().st_size, manifest))
    return found


def remove_account_backups(directory: Path, server_id: str, account_id: str) -> tuple[list[Path], list[Path]]:
    """Delete the account backups of a deleted account in ``directory``; full and damaged archives stay.

    Returns:
        The removed files and those that could not be removed.
    """
    removed, failed = [], []
    for item in list_backups(directory):
        manifest = item.manifest
        if manifest and manifest["kind"] == "account" and manifest["accounts"] == [account_id] \
                and manifest["server_id"] == server_id:
            try:
                item.path.unlink()
                removed.append(item.path)
            except OSError:
                failed.append(item.path)
    if removed:
        _fsync_directory(directory)
    logger.info("Account backups removed", extra={"account": account_id, "backups": [path.name for path in removed]})
    return removed, failed
