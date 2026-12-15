"""Full data backups: consistent snapshots, verified ZIPs and the backup catalog.

Port of ``backups/archive.ts``, ``service.ts``, ``catalog.ts`` and
``sync-directory.ts``. Callers that create a backup must hold exclusive
access to the managed data (see ``runtime.py``).
"""

import errno
import hashlib
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, TypedDict
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

from inventory_domain import json_values
from inventory_domain.backups import (
    BackupFile, BackupKind, BackupManifest, backup_filename, invalid_backup, is_backup_filename,
    parse_backup_manifest,
)
from inventory_domain.errors import DomainError
from inventory_domain.identity import new_id, timestamp

from .database import connect
from .exchange import (
    BLOCK, ENTRY_LIMIT, MANIFEST_LIMIT, MAX_SAFE_INTEGER, STORAGE_ERRORS, ZIP_FILE_MODE, read_entry,
    create_private, finish, private_workspace,
)
from .paths import LocalPaths
from .sqlite.restore import database_files

ENTRY_NAME = re.compile(r"backup\.json|inventory\.db|attachments/[0-9a-f-]{36}\.blob", re.ASCII)
WINDOWS_SYNC_ERRORS = {errno.EISDIR, errno.EPERM, errno.EACCES, errno.EINVAL}
NO_FOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)


class CreatedBackup(TypedDict):
    id: str
    filename: str
    created_at: str
    kind: BackupKind
    byte_size: int


def sync_directory(path: Path) -> None:
    """Flush published directory entries; Windows cannot open directories for this.

    Raises:
        OSError: Supported synchronization fails.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError as error:
        if os.name == "nt" and error.errno in WINDOWS_SYNC_ERRORS:
            return
        raise
    try:
        os.fsync(descriptor)
    except OSError as error:
        if os.name != "nt" or error.errno not in WINDOWS_SYNC_ERRORS:
            raise
    finally:
        os.close(descriptor)


def sync_file(path: Path) -> None:
    """Make a completed file durable before it is read into an archive or published."""
    with path.open("r+b") as file:
        os.fsync(file.fileno())


def describe_file(path: Path, archive_path: str) -> BackupFile:
    """Hash a regular file with bounded memory, rejecting links and special files.

    Raises:
        DomainError: ``invalid_backup_archive`` for a non-regular source.
        OSError: The source cannot be inspected or read.
    """
    if not stat.S_ISREG(path.lstat().st_mode):
        raise invalid_backup("Backup sources must be regular files.")
    digest, size = hashlib.sha256(), 0
    with os.fdopen(os.open(path, os.O_RDONLY | NO_FOLLOW), "rb") as source:
        for block in iter(lambda: source.read(BLOCK), b""):
            size += len(block)
            digest.update(block)
    return {"path": archive_path, "byte_size": size, "sha256": digest.hexdigest()}


def write_backup(path: Path, manifest: BackupManifest, sources: dict[str, Path]) -> None:
    """Write a private ZIP; callers publish it only after ``verify_backup`` succeeds.

    Raises:
        DomainError: Metadata beyond the archive processing bounds.
        FileExistsError: ``path`` already exists.
        OSError: A source cannot be read or the ZIP cannot be written.
    """
    content = (json_values.dumps_indented(manifest) + "\n").encode()
    if len(content) > MANIFEST_LIMIT or len(manifest["files"]) + 1 > ENTRY_LIMIT:
        raise invalid_backup("Backup metadata exceeds the supported processing bounds.")

    def entry(name: str, size: int) -> ZipInfo:
        info = ZipInfo(name, date_time=stamp)
        info.compress_type, info.create_system, info.external_attr, info.file_size = (
            ZIP_DEFLATED, 3, ZIP_FILE_MODE, size,
        )
        return info

    stamp = time.localtime()[:6]
    with create_private(path) as output:
        with ZipFile(output, "w") as archive:
            archive.writestr(entry("backup.json", len(content)), content)
            for file in manifest["files"]:
                with (
                    os.fdopen(os.open(sources[file["path"]], os.O_RDONLY | NO_FOLLOW), "rb") as source,
                    archive.open(entry(file["path"], file["byte_size"]), "w") as target,
                ):
                    shutil.copyfileobj(source, target, BLOCK)
        finish(output)


def _strict_name(name: str) -> bool:
    """Apply yauzl's ``strictFileNames`` rules."""
    return not (
        "\\" in name or name.startswith("/") or re.match(r"[a-zA-Z]:", name) or ".." in name.split("/")
    )


def _read_json(archive: BinaryIO, info: ZipInfo) -> object:
    """Read bounded metadata after verifying its byte count and CRC."""
    if info.file_size > MANIFEST_LIMIT:
        raise invalid_backup("Missing or oversized backup metadata.")
    content = bytearray()
    read_entry(archive, info, content.extend)
    # ``TextDecoder`` with ``fatal`` rejects invalid UTF-8 and drops one byte order mark.
    return json_values.loads(bytes(content).decode("utf-8").removeprefix("﻿"))


def _verify(archive: BinaryIO, workspace: Path, extract_attachments: bool) -> BackupManifest:
    infos = ZipFile(archive).infolist()
    if len(infos) > ENTRY_LIMIT:
        raise invalid_backup("Too many backup entries.")
    entries: dict[str, ZipInfo] = {}
    for info in infos:
        name = info.orig_filename
        kind = stat.S_IFMT(info.external_attr >> 16)
        if (
            not _strict_name(name) or not ENTRY_NAME.fullmatch(name) or name in entries
            or info.flag_bits & 1 or info.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
            or kind not in {0, stat.S_IFREG} or info.external_attr & 0x10
            or max(info.file_size, info.compress_size, info.header_offset) > MAX_SAFE_INTEGER
        ):
            raise invalid_backup("Unexpected, duplicate or unsupported backup entry.")
        entries[name] = info
    if "backup.json" not in entries:
        raise invalid_backup("Missing or oversized backup metadata.")
    manifest = parse_backup_manifest(_read_json(archive, entries["backup.json"]))
    if len(entries) != len(manifest["files"]) + 1 or any(file["path"] not in entries for file in manifest["files"]):
        raise invalid_backup("Backup contents do not match the manifest.")
    database_path = workspace / "verified.db"
    if extract_attachments:
        (workspace / "attachments").mkdir(mode=0o700)
    for file in manifest["files"]:
        info = entries[file["path"]]
        if info.file_size != file["byte_size"]:
            raise invalid_backup("Backup entry size mismatch.")
        expected = (file["byte_size"], file["sha256"])
        if file["path"] == "inventory.db" or extract_attachments:
            target = database_path if file["path"] == "inventory.db" else (
                workspace / "attachments" / file["path"].removeprefix("attachments/")
            )
            with create_private(target) as output:
                read_entry(archive, info, output.write, expected)
                finish(output)
        else:
            read_entry(archive, info, lambda _block: None, expected)
    attachments = database_files(database_path)
    files = {file["path"]: file for file in manifest["files"]}
    if len(attachments) + 1 != len(files):
        raise invalid_backup("Backup attachments do not match the database.")
    for file_id, byte_size, sha256 in attachments:
        file = files.get(f"attachments/{file_id}.blob")
        if file is None or file["byte_size"] != byte_size or (sha256 is not None and file["sha256"] != sha256):
            raise invalid_backup("A backup attachment does not match its database record.")
    return manifest


def verify_backup(path: Path, workspace: Path, extract_attachments: bool = False) -> BackupManifest:
    """Validate entries, checksums and database references of a completed backup ZIP.

    Args:
        workspace: Existing private directory that receives ``verified.db`` and,
            with ``extract_attachments``, the checked originals under ``attachments``.

    Raises:
        DomainError: ``invalid_backup_archive`` for an invalid, damaged or unsupported archive.
        OSError: Storage failures such as missing permissions or a full disk.
    """
    try:
        with path.open("rb") as archive:
            return _verify(archive, workspace, extract_attachments)
    except OSError as error:
        if error.errno in STORAGE_ERRORS:
            raise
        raise invalid_backup("The backup archive is invalid, damaged or unsupported.") from error
    except Exception as error:
        raise invalid_backup("The backup archive is invalid, damaged or unsupported.") from error


def create_backup(
    paths: LocalPaths, kind: BackupKind = "manual", identity: tuple[str, str] | None = None,
) -> CreatedBackup:
    """Build, verify and publish a full backup of the drained database and its originals.

    Args:
        identity: A durable scheduler identity ``(id, created_at)`` for recoverable publication.

    Raises:
        DomainError: ``invalid_backup_archive`` when a managed original or the archive fails its checks.
        OSError, sqlite3.Error: Snapshot, publication or cleanup fails.
    """
    workspace = private_workspace(paths.temp, "backup")
    # Staged beside the destination, so publication works across file systems.
    publication: Path | None = None
    try:
        backup_id, created_at = identity or (new_id(), timestamp())
        snapshot = workspace / "inventory.db"
        with closing(connect(paths.database)) as source, closing(sqlite3.connect(snapshot)) as target:
            source.backup(target)
        sync_file(snapshot)
        sources = {"inventory.db": snapshot}
        files = [describe_file(snapshot, "inventory.db")]
        for file_id, byte_size, sha256 in database_files(snapshot):
            if not re.fullmatch(r"[0-9a-f-]{36}", file_id, re.ASCII):
                raise invalid_backup("Invalid managed attachment identity.")
            name = f"attachments/{file_id}.blob"
            original = paths.attachments / f"{file_id}.blob"
            file = describe_file(original, name)
            if file["byte_size"] != byte_size or (sha256 is not None and file["sha256"] != sha256):
                raise invalid_backup("A managed attachment failed its saved size or checksum check.")
            files.append(file)
            sources[name] = original
        manifest = parse_backup_manifest({
            "format": "inventory-manager-backup", "version": 1, "id": backup_id,
            "created_at": created_at, "kind": kind, "files": files,
        })
        publication = private_workspace(paths.backups, ".backup")
        archive = publication / "backup.zip"
        write_backup(archive, manifest, sources)
        verify_backup(archive, workspace)
        filename = backup_filename(backup_id, created_at)
        byte_size = archive.lstat().st_size
        # Generated names and the root lock make the replacing rename safe without hard links.
        os.replace(archive, paths.backups / filename)
        sync_directory(paths.backups)
        return {"id": backup_id, "filename": filename, "created_at": created_at, "kind": kind, "byte_size": byte_size}
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
        if publication is not None:
            shutil.rmtree(publication, ignore_errors=True)


def cleanup_backup_workspaces(paths: LocalPaths) -> None:
    """Remove abandoned private backup workspaces while startup holds the root lock.

    Raises:
        OSError: A directory cannot be inspected or cleaned.
    """
    for directory, pattern in (
        (paths.temp, r"backup-[a-zA-Z0-9]{6}"),
        (paths.backups, r"\.backup-[a-zA-Z0-9]{6}"),
        (paths.temp, r"automatic-check-[a-zA-Z0-9]{6}"),
    ):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        for name in os.listdir(directory):
            path = directory / name
            if re.fullmatch(pattern, name, re.ASCII) and stat.S_ISDIR(path.lstat().st_mode):
                shutil.rmtree(path)
    for name in os.listdir(paths.config_directory):
        path = paths.config_directory / name
        if re.fullmatch(r"\.automatic-write-[0-9a-f-]{36}\.tmp", name, re.ASCII) and stat.S_ISREG(
            path.lstat().st_mode
        ):
            path.unlink()


def missing_backup() -> DomainError:
    return DomainError("backup_not_found", "The backup is no longer available. Reload the backup list.")


def backup_in_use() -> DomainError:
    return DomainError(
        "backup_conflict", "The backup is in use. Wait for the current operation to finish and try again."
    )


def read_metadata(path: Path) -> dict:
    """Read the identity, creation time and kind without decompressing other entries.

    Raises:
        Exception: The archive or its metadata cannot be read or validated.
    """
    with path.open("rb") as archive:
        infos = ZipFile(archive).infolist()
        if len(infos) > ENTRY_LIMIT:
            raise invalid_backup("Too many backup entries.")
        manifest: ZipInfo | None = None
        for info in infos:
            if not _strict_name(info.orig_filename):
                raise invalid_backup("Invalid backup entry name.")
            if info.orig_filename != "backup.json":
                continue
            if (
                manifest is not None or info.file_size > MANIFEST_LIMIT or info.flag_bits & 1
                or info.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
                or stat.S_IFMT(info.external_attr >> 16) not in {0, stat.S_IFREG}
            ):
                raise invalid_backup("Invalid backup metadata entry.")
            manifest = info
        if manifest is None:
            raise invalid_backup("Missing backup metadata.")
        parsed = parse_backup_manifest(_read_json(archive, manifest))
    return {"id": parsed["id"], "created_at": parsed["created_at"], "kind": parsed["kind"]}


@dataclass(slots=True)
class Download:
    """An opened archive; closing ``file`` and calling ``release`` ends the reservation."""

    filename: str
    byte_size: int
    file: BinaryIO
    release: Callable[[], None]


class BackupCatalog:
    """List, stream and delete published backups. Thread-safe.

    A running download protects its archive from deletion.
    """

    def __init__(self, paths: LocalPaths):
        self.paths = paths
        self._lock = threading.Lock()
        self._downloads: dict[str, int] = {}
        self._deleting: set[str] = set()

    def list(self) -> list[dict]:
        """List regular application-named archives, newest name first; unreadable metadata is ``null``.

        Raises:
            OSError: The backup directory cannot be read.
        """
        backups = []
        for filename in sorted(os.listdir(self.paths.backups), reverse=True):
            if not is_backup_filename(filename):
                continue
            path = self.paths.backups / filename
            try:
                details = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(details.st_mode):
                continue
            try:
                metadata = read_metadata(path)
            except Exception:
                metadata = None
            backups.append({"filename": filename, "byte_size": details.st_size, "metadata": metadata})
        return backups

    def download(self, filename: str) -> Download:
        """Open a regular archive without following links; the caller closes and releases it.

        Raises:
            DomainError: ``backup_not_found`` for invalid names and unavailable files,
                ``backup_conflict`` while the archive is being deleted.
        """
        if not is_backup_filename(filename):
            raise missing_backup()
        with self._lock:
            if filename in self._deleting:
                raise backup_in_use()
            self._downloads[filename] = self._downloads.get(filename, 0) + 1
        released = False

        def release() -> None:
            nonlocal released
            with self._lock:
                if released:
                    return
                released = True
                remaining = self._downloads[filename] - 1
                if remaining:
                    self._downloads[filename] = remaining
                else:
                    del self._downloads[filename]

        try:
            path = self.paths.backups / filename
            if not stat.S_ISREG(path.lstat().st_mode):
                raise missing_backup()
            descriptor = os.open(path, os.O_RDONLY | NO_FOLLOW | getattr(os, "O_NONBLOCK", 0))
            try:
                details = os.fstat(descriptor)
                if not stat.S_ISREG(details.st_mode):
                    raise missing_backup()
                return Download(filename, details.st_size, os.fdopen(descriptor, "rb"), release)
            except BaseException:
                os.close(descriptor)
                raise
        except BaseException as error:
            release()
            if isinstance(error, OSError) and error.errno in {errno.ENOENT, errno.ELOOP, errno.EISDIR}:
                raise missing_backup() from error
            raise

    @contextmanager
    def opened(self, filename: str) -> Iterator[Download]:
        """Hold a download reservation for the duration of a local copy."""
        download = self.download(filename)
        try:
            with download.file:
                yield download
        finally:
            download.release()

    def remove(self, filename: str) -> None:
        """Delete one selected regular archive.

        Raises:
            DomainError: ``backup_not_found`` or ``backup_conflict`` while it is downloaded or deleted.
            OSError: Permissions or another storage failure prevent the deletion.
        """
        if not is_backup_filename(filename):
            raise missing_backup()
        with self._lock:
            if filename in self._downloads or filename in self._deleting:
                raise backup_in_use()
            self._deleting.add(filename)
        try:
            path = self.paths.backups / filename
            if not stat.S_ISREG(path.lstat().st_mode):
                raise missing_backup()
            path.unlink()
        except FileNotFoundError as error:
            raise missing_backup() from error
        finally:
            with self._lock:
                self._deleting.discard(filename)
