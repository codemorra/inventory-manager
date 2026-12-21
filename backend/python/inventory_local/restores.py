"""Backup restore: checked previews, journaled activation and restart recovery.

Port of ``backups/restore-service.ts`` and ``restore-storage.ts``. The journal,
receipt and staging names are shared with the TypeScript backend, so either
backend recovers a restore the other one interrupted.
"""

import asyncio
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from inventory_domain import json_values
from inventory_domain.backups import (
    BackupManifest, RestoreJournal, RestoreReceipt, invalid_backup, parse_restore_journal, parse_restore_receipt,
)
from inventory_domain.errors import DomainError
from inventory_domain.identity import new_id, timestamp

from .attachments import iso_time
from .backups import BackupCatalog, describe_file, sync_directory, sync_file, verify_backup
from .database import Migration
from .exchange import BLOCK, create_private, finish, private_workspace
from .paths import LocalPaths
from .sqlite.restore import RestoreCounts, inspect_restore_database, migrate_restore_database, unbind

JOURNAL = ".restore-journal.json"
RECEIPT = ".restore-receipt.json"
MARKER = ".restore-owner"
WRITE_FILE = re.compile(r"\.restore-write-[0-9a-f-]{36}\.tmp", re.ASCII)
SIDECARS = ("-wal", "-shm", "-journal")
NO_FOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
DOCUMENT_LIMIT = 64 * 1024
RESTORE_LIFETIME = 30 * 60
STALE_WORKSPACE = 24 * 60 * 60
WORKSPACE = re.compile(r"restore-(?:preview|check)-[a-zA-Z0-9]{6}", re.ASCII)


class MalformedDocument(ValueError):
    """A state document is not valid JSON, like ``SyntaxError`` from ``JSON.parse``."""


def exists(path: Path | str) -> bool:
    """Test presence, including links, without hiding permission failures."""
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False


def canonical(path: Path | str) -> str:
    """Resolve links of the existing ancestors like ``canonicalPath``."""
    return os.path.realpath(path)


def write_document(path: Path, value: object) -> None:
    """Atomically replace a small JSON document and flush its directory.

    Raises:
        OSError: The document cannot be saved durably.
    """
    temporary = path.parent / f".restore-write-{uuid.uuid4()}.tmp"
    try:
        with create_private(temporary) as file:
            file.write((json_values.dumps(value) + "\n").encode())
            finish(file)
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def read_document(path: Path | str) -> object:
    """Read a bounded regular JSON document without following links.

    Returns:
        The parsed value, or ``None`` if the document does not exist.

    Raises:
        MalformedDocument: The content is not JSON.
        ValueError: The entry is not a regular file or exceeds 64 KiB.
        OSError: The document cannot be read.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | NO_FOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as file:
        details = os.fstat(file.fileno())
        if not stat.S_ISREG(details.st_mode) or details.st_size > DOCUMENT_LIMIT:
            raise ValueError("Invalid restore state document.")
        content = file.read().decode("utf-8", errors="replace")
    try:
        return json_values.loads(content)
    except ValueError as error:
        raise MalformedDocument("Invalid restore state document.") from error


def _owned_by(value: object, restore_id: str) -> bool:
    return isinstance(value, dict) and value.get("id") == restore_id


def restore_containers(journal: RestoreJournal) -> tuple[Path, Path]:
    """Return the staging directories beside the database and the attachment directory."""
    restore_id = journal["receipt"]["id"]
    return (
        Path(os.path.dirname(journal["database"])) / f".inventory-restore-{restore_id}-db",
        Path(os.path.dirname(journal["attachments"])) / f".inventory-restore-{restore_id}-files",
    )


def assert_restore_idle(paths: LocalPaths) -> None:
    """Refuse a new storage operation until a previous restore journal is resolved.

    Raises:
        DomainError: ``backup_conflict`` while recovery or cleanup is pending.
    """
    if exists(paths.config_directory / JOURNAL):
        raise DomainError("backup_conflict", "Restore recovery or cleanup is still pending.")


def read_restore_receipt(paths: LocalPaths) -> RestoreReceipt | None:
    """Return the latest successful restore receipt, also after a restart.

    Raises:
        ValueError, OSError: A saved document is invalid or unreadable.
    """
    pending = read_document(paths.config_directory / JOURNAL)
    if pending is not None:
        journal = parse_restore_journal(pending)
        if journal["phase"] == "committed":
            return journal["receipt"]
    value = read_document(paths.config_directory / RECEIPT)
    return None if value is None else parse_restore_receipt(value)


def _copy_verified(source: Path, target: Path) -> None:
    with source.open("rb") as input_file, create_private(target) as output:
        shutil.copyfileobj(input_file, output, BLOCK)
        finish(output)


def stage_restore(
    paths: LocalPaths, workspace: Path, manifest: BackupManifest, receipt: RestoreReceipt,
) -> RestoreJournal:
    """Copy checked contents beside each target and persist a pending journal.

    Nothing active is changed; a failure leaves the journal for recovery.

    Raises:
        DomainError: ``backup_conflict`` when an earlier journal is unresolved.
        OSError, ValueError: Staging, verification or journaling fails.
    """
    assert_restore_idle(paths)
    source = workspace / "verified.db"
    with closing(sqlite3.connect(source, autocommit=True)) as db:
        db.execute("PRAGMA journal_mode = DELETE")
    sync_file(source)
    journal: RestoreJournal = {
        "version": 1,
        "phase": "pending",
        "database": canonical(paths.database),
        "attachments": canonical(paths.attachments),
        "database_hash": describe_file(source, "inventory.db")["sha256"],
        "receipt": receipt,
    }
    write_document(paths.config_directory / JOURNAL, journal)
    database, attachments = restore_containers(journal)
    for directory in (database, attachments):
        directory.mkdir(mode=0o700)
        write_document(directory / MARKER, {"id": receipt["id"]})
    (attachments / "incoming").mkdir(mode=0o700)
    write_document(attachments / "incoming" / MARKER, {"id": receipt["id"]})
    _copy_verified(source, database / "incoming")
    if describe_file(database / "incoming", "inventory.db")["sha256"] != journal["database_hash"]:
        raise ValueError("Restore database copy changed.")
    for file in manifest["files"]:
        if file["path"] == "inventory.db":
            continue
        name = file["path"].removeprefix("attachments/")
        target = attachments / "incoming" / name
        _copy_verified(workspace / "attachments" / name, target)
        if describe_file(target, file["path"]) != file:
            raise ValueError("Restore attachment copy changed.")
    for directory in (attachments / "incoming", database, attachments):
        sync_directory(directory)
    return journal


def publish_restore(journal: RestoreJournal) -> None:
    """Swap the closed resources with the staged copies, keeping the originals as ``previous``.

    Raises:
        OSError, ValueError: A target or rename is unavailable; recovery must roll back.
    """
    containers = restore_containers(journal)
    if any(exists(journal["database"] + suffix) for suffix in SIDECARS):
        raise ValueError("SQLite sidecars remain after closing storage.")
    for container, target in zip(containers, (journal["database"], journal["attachments"]), strict=True):
        parent = Path(os.path.dirname(target))
        os.rename(target, container / "previous")
        sync_directory(parent)
        sync_directory(container)
        os.rename(container / "incoming", target)
        sync_directory(parent)
        sync_directory(container)


def commit_restore(paths: LocalPaths, journal: RestoreJournal) -> RestoreReceipt:
    """Record the activation as successful before any request can change the restored data.

    Raises:
        OSError: The decision cannot be saved.
    """
    journal["receipt"]["completed_at"] = timestamp()
    write_document(paths.config_directory / JOURNAL, {**journal, "phase": "committed"})
    return journal["receipt"]


def _remove(path: str | Path) -> None:
    if stat.S_ISDIR(os.lstat(path).st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def recover_restore(paths: LocalPaths, on_cleanup_failure: Callable[[Exception], None] | None = None) -> bool:
    """Roll back an interrupted activation, or finish the cleanup of a committed one.

    Runs before SQLite is opened at startup and after a failed activation.

    Args:
        on_cleanup_failure: Reports cleanup failures after a commit; the restored
            storage stays usable and the next start retries the cleanup.

    Returns:
        Whether the journal recorded a successful activation.

    Raises:
        ValueError, OSError: Ownership, paths or the original data cannot be established safely.
    """
    journal_path = paths.config_directory / JOURNAL
    value = read_document(journal_path)
    if value is None:
        return False
    journal = parse_restore_journal(value)
    if journal["database"] != canonical(paths.database) or journal["attachments"] != canonical(paths.attachments):
        raise ValueError("Restore target paths have changed.")
    containers = restore_containers(journal)
    restore_id = journal["receipt"]["id"]
    for directory in containers:
        if not exists(directory):
            continue
        if not stat.S_ISDIR(os.lstat(directory).st_mode) or canonical(directory) != str(directory):
            raise ValueError("Invalid restore staging directory.")
        try:
            owner = read_document(directory / MARKER)
        except MalformedDocument:
            owner = None
        if not _owned_by(owner, restore_id):
            entries = os.listdir(directory)
            # The first marker write can be interrupted before any data exists.
            if owner is not None or any(name != MARKER and not WRITE_FILE.fullmatch(name) for name in entries):
                raise ValueError("Restore staging ownership is unavailable.")
            for name in entries:
                if not stat.S_ISREG(os.lstat(directory / name).st_mode):
                    raise ValueError("Unrecognized restore initialization entry.")
                os.unlink(directory / name)
            os.rmdir(directory)
    targets = (journal["database"], journal["attachments"])
    if journal["phase"] == "pending":
        for index, (container, target) in enumerate(zip(containers, targets, strict=True)):
            previous = container / "previous"
            if exists(previous):
                if exists(target):
                    if index == 0:
                        if describe_file(Path(target), "inventory.db")["sha256"] != journal["database_hash"]:
                            raise ValueError("Unrecognized database during restore rollback.")
                    elif not _owned_by(read_document(os.path.join(target, MARKER)), restore_id):
                        raise ValueError("Unrecognized attachments during restore rollback.")
                    _remove(target)
                os.rename(previous, target)
                sync_directory(Path(os.path.dirname(target)))
            if not exists(target):
                raise ValueError("Original storage is unavailable during restore recovery.")
    elif not all(exists(target) for target in targets):
        raise ValueError("Committed restore storage is missing.")
    try:
        if journal["phase"] == "committed":
            write_document(paths.config_directory / RECEIPT, journal["receipt"])
            Path(journal["attachments"], MARKER).unlink(missing_ok=True)
        # Ownership evidence stays until a container is empty, so an interrupted cleanup can be retried.
        for directory in containers:
            if not exists(directory):
                continue
            for name in os.listdir(directory):
                if name != MARKER:
                    _remove(directory / name)
            os.unlink(directory / MARKER)
            os.rmdir(directory)
            sync_directory(directory.parent)
        journal_path.unlink()
        sync_directory(paths.config_directory)
    except Exception as error:
        if journal["phase"] != "committed" or on_cleanup_failure is None:
            raise
        on_cleanup_failure(error)
    return journal["phase"] == "committed"


def restore_fresh(archive: Path, data_directory: Path, migrations: tuple[Migration, ...]) -> BackupManifest:
    """Restore a verified backup into a new data directory, for the stopped command line.

    Applies the same archive and database checks as a confirmed restore and
    publishes the directory with one rename.

    Raises:
        ValueError: ``data_directory`` already exists.
        DomainError: ``invalid_backup_archive``.
    """
    if exists(data_directory):
        raise ValueError("Backup restore requires a new data directory.")
    data_directory.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with TemporaryDirectory(prefix=".restore-", dir=data_directory.parent) as temporary:
        workspace = Path(temporary)
        manifest = verify_backup(archive, workspace, True)
        database = workspace / "verified.db"
        migrate_restore_database(database, migrations, manifest["files"])
        inspect_restore_database(database, migrations)
        unbind(database)
        with closing(sqlite3.connect(database, autocommit=True)) as db:
            db.execute("PRAGMA journal_mode = DELETE")
        sync_file(database)
        staged = workspace / "data"
        staged.mkdir(mode=0o700)
        database.rename(staged / "inventory.db")
        (workspace / "attachments").rename(staged / "attachments")
        sync_directory(staged)
        staged.rename(data_directory)
        sync_directory(data_directory.parent)
    return manifest


def missing_restore() -> DomainError:
    return DomainError("backup_restore_not_found", "The restore preview is unavailable. Select the backup again.")


@dataclass(slots=True)
class _Session:
    workspace: Path
    manifest: BackupManifest
    digest: str
    expires: float
    counts: RestoreCounts
    busy: bool = False
    completed: RestoreReceipt | None = None


@dataclass(frozen=True, slots=True)
class CheckedRestore:
    """A fresh extraction of a confirmed selection; its owner disposes ``workspace``."""

    workspace: Path
    manifest: BackupManifest


class Restores:
    """Own private, expiring restore previews of immutable archive copies.

    Session changes run on the event loop or on worker threads under a lock.
    """

    def __init__(self, paths: LocalPaths, catalog: BackupCatalog, migrations: tuple[Migration, ...]):
        self.paths = paths
        self.catalog = catalog
        self.migrations = migrations
        self._lock = threading.Lock()
        self._sessions: dict[str, _Session] = {}
        self._active: set[Path] = set()

    def _get(self, restore_id: str) -> _Session:
        with self._lock:
            session = self._sessions.get(restore_id)
        if session is None or (not session.busy and session.expires <= time.time()):
            raise missing_restore()
        return session

    def _workspace(self, prefix: str) -> Path:
        with self._lock:
            workspace = private_workspace(self.paths.temp, prefix)
            self._active.add(workspace)
        return workspace

    def dispose(self, workspace: Path) -> None:
        """Remove an owned workspace; on failure it stays owned for a retry."""
        try:
            shutil.rmtree(workspace)
        except FileNotFoundError:
            pass
        with self._lock:
            self._active.discard(workspace)

    @staticmethod
    def _summary(restore_id: str, session: _Session) -> dict:
        return {
            "id": restore_id,
            "status": "completed" if session.completed else "restoring" if session.busy else "ready",
            "backup": {
                "id": session.manifest["id"],
                "created_at": session.manifest["created_at"],
                "kind": session.manifest["kind"],
            },
            "counts": session.counts,
            "attachment_bytes": sum(
                file["byte_size"] for file in session.manifest["files"] if file["path"].startswith("attachments/")
            ),
            "expires_at": iso_time(session.expires),
            "receipt": session.completed,
        }

    def _check(self, workspace: Path) -> dict:
        archive = workspace / "backup.zip"
        manifest = verify_backup(archive, workspace)
        migrate_restore_database(workspace / "verified.db", self.migrations, manifest["files"])
        counts = inspect_restore_database(workspace / "verified.db", self.migrations)
        digest = describe_file(archive, "backup.zip")["sha256"]
        restore_id = new_id()
        session = _Session(workspace, manifest, digest, time.time() + RESTORE_LIFETIME, counts)
        with self._lock:
            self._sessions[restore_id] = session
        return self._summary(restore_id, session)

    async def prepare(self, content: AsyncIterator[bytes]) -> dict:
        """Copy and fully validate an uploaded archive before offering it for confirmation.

        Raises:
            DomainError: ``invalid_backup_archive``.
        """
        workspace = await asyncio.to_thread(self._workspace, "restore-preview")
        try:
            with create_private(workspace / "backup.zip") as output:
                async for chunk in content:
                    await asyncio.to_thread(output.write, chunk)
                await asyncio.to_thread(finish, output)
            return await asyncio.to_thread(self._check, workspace)
        except BaseException:
            await asyncio.to_thread(self.dispose, workspace)
            raise

    def prepare_stored(self, filename: str) -> dict:
        """Validate an independent private copy of a managed backup.

        Raises:
            DomainError: ``backup_not_found``, ``backup_conflict`` or ``invalid_backup_archive``.
        """
        with self.catalog.opened(filename) as download:
            workspace = self._workspace("restore-preview")
            try:
                with create_private(workspace / "backup.zip") as output:
                    shutil.copyfileobj(download.file, output, BLOCK)
                    finish(output)
            except BaseException:
                self.dispose(workspace)
                raise
        try:
            return self._check(workspace)
        except BaseException:
            self.dispose(workspace)
            raise

    def read(self, restore_id: str) -> dict:
        """Report a preview, a running restore or its durable receipt.

        Raises:
            DomainError: ``backup_restore_not_found`` without a session or matching receipt.
        """
        receipt = read_restore_receipt(self.paths)
        if receipt is not None and receipt["id"] == restore_id:
            return {"id": restore_id, "status": "completed", "receipt": receipt}
        session = self._get(restore_id)
        if session.completed:
            return {"id": restore_id, "status": "completed", "receipt": session.completed}
        return self._summary(restore_id, session)

    def checked(self, restore_id: str) -> CheckedRestore:
        """Validate the unchanged selection again into a fresh extraction and mark it busy.

        Raises:
            DomainError: ``backup_conflict`` when it already started, ``invalid_backup_archive``
                when the copy or manifest changed.
        """
        session = self._get(restore_id)
        with self._lock:
            if session.busy or session.completed:
                raise DomainError("backup_conflict", "This restore has already started.")
            session.busy = True
        try:
            workspace = self._workspace("restore-check")
        except BaseException:
            session.busy = False
            raise
        try:
            archive = session.workspace / "backup.zip"
            if describe_file(archive, "backup.zip")["sha256"] != session.digest:
                raise invalid_backup("The selected archive has changed.")
            manifest = verify_backup(archive, workspace, True)
            if json_values.dumps(manifest) != json_values.dumps(session.manifest):
                raise invalid_backup("The selected backup manifest has changed.")
            migrate_restore_database(workspace / "verified.db", self.migrations, manifest["files"])
            inspect_restore_database(workspace / "verified.db", self.migrations)
            # The restored data starts without a sync binding, on this and on any other installation.
            unbind(workspace / "verified.db")
            return CheckedRestore(workspace, manifest)
        except BaseException:
            session.busy = False
            self.dispose(workspace)
            raise

    def complete(self, restore_id: str, receipt: RestoreReceipt) -> None:
        """Keep the receipt and drop the consumed archive copy."""
        with self._lock:
            session = self._sessions.get(restore_id)
        if session is None:
            return
        session.completed = receipt
        session.busy = False
        session.expires = time.time() + RESTORE_LIFETIME
        try:
            self.dispose(session.workspace)
        except OSError:
            pass  # The maintenance pass removes it once it is stale.

    def release(self, restore_id: str) -> None:
        """Allow an explicit retry after an attempt that did not activate."""
        with self._lock:
            session = self._sessions.get(restore_id)
            if session is not None:
                session.busy = False

    def discard(self, restore_id: str) -> None:
        """Cancel a preview; unknown identities are ignored.

        Raises:
            DomainError: ``backup_conflict`` while this restore runs.
        """
        with self._lock:
            session = self._sessions.get(restore_id)
            if session is None:
                return
            if session.busy:
                raise DomainError("backup_conflict", "The restore is already running.")
            del self._sessions[restore_id]
        self.dispose(session.workspace)

    def cleanup(self, now: float | None = None) -> None:
        """Expire idle previews and remove abandoned workspaces older than one day.

        Raises:
            OSError: A workspace could not be removed; the next pass retries it.
        """
        now = time.time() if now is None else now
        with self._lock:
            expired = [key for key, session in self._sessions.items() if not session.busy and session.expires <= now]
            disposed = [self._sessions.pop(key) for key in expired]
        for session in disposed:
            self.dispose(session.workspace)
        try:
            names = os.listdir(self.paths.temp)
        except FileNotFoundError:
            return
        for name in names:
            path = self.paths.temp / name
            with self._lock:
                if not WORKSPACE.fullmatch(name) or path in self._active:
                    continue
            details = path.lstat()
            if stat.S_ISDIR(details.st_mode) and details.st_mtime < now - STALE_WORKSPACE:
                self.dispose(path)
