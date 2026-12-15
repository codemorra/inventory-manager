"""Verified copy of a 1.1.0 data root before the first start of the Python Local backend.

Python keeps the 1.1.0 file layout and database contract, so a root is upgraded in place. The copy
protects against everything Python writes afterwards. It holds ``config/`` (without the runtime
lock and Electron's ``desktop/`` user data), the data directory tree and the database. Backup archives, logs and temporary files are not
copied. The marker ``config/.python-local-runtime`` is written only after the copy is verified and
published, so an interrupted run is repeated at the next start.
"""

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import stat
import uuid
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from itertools import zip_longest
from pathlib import Path

from inventory_domain import json_values

from .backups import BLOCK, sync_directory
from .exchange import create_private, finish
from .paths import LocalPaths, canonical_path, contains
from .settings import Settings
from .version import application_version

logger = logging.getLogger("inventory_local")

BACKUP_DIRECTORY = "upgrade-backups"
MARKER = ".python-local-runtime"
OWNER = ".upgrade-backup-owner"
MANIFEST = "manifest.json"
RESERVE_MINIMUM = 64 * 1024 * 1024
LOCK_FILES = (".runtime-lock.sqlite", ".runtime-lock.sqlite-journal")
# Electron's user data is live while the desktop starts this backend (Chromium keeps sockets and links in it),
# and the backend never writes there.
ELECTRON_DATA = "desktop"
SIDECARS = ("-wal", "-shm", "-journal")
NO_FOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)


class UpgradeBackupFailed(ValueError):
    """The data could not be backed up safely; the root is left unchanged and startup stops."""


def _megabytes(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MiB"


def _write_marker(directory: Path, backup: str | None) -> None:
    """Publish the marker atomically, after everything it vouches for is durable."""
    temporary = directory / f".python-runtime-{uuid.uuid4()}.tmp"
    try:
        with create_private(temporary) as file:
            document = {"version": 1, "created_at": datetime.now(UTC).isoformat(), "upgrade_backup": backup}
            file.write((json_values.dumps_indented(document) + "\n").encode())
            finish(file)
        os.replace(temporary, directory / MARKER)
        sync_directory(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _walk(directory: Path, skip: frozenset[str] = frozenset()) -> list[tuple[Path, str]]:
    """List regular files below ``directory`` as ``(path, relative POSIX path)``.

    Raises:
        UpgradeBackupFailed: An entry is neither a regular file nor a directory.
    """
    files: list[tuple[Path, str]] = []

    def visit(current: Path, prefix: str) -> None:
        with os.scandir(current) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                relative = prefix + entry.name
                if not prefix and entry.name in skip:
                    continue
                mode = entry.stat(follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):
                    visit(Path(entry.path), relative + "/")
                elif stat.S_ISREG(mode):
                    files.append((Path(entry.path), relative))
                else:
                    raise UpgradeBackupFailed(
                        f"{entry.path} is neither a regular file nor a directory, so it cannot be backed up. "
                        "Move it away and start again."
                    )

    if directory.is_dir():
        visit(directory, "")
    return files


def _copy(source: Path, target: Path) -> dict:
    """Copy one file privately and durably; return its manifest entry."""
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    digest, size = hashlib.sha256(), 0
    with os.fdopen(os.open(source, os.O_RDONLY | NO_FOLLOW), "rb") as reader, create_private(target) as writer:
        for block in iter(lambda: reader.read(BLOCK), b""):
            size += len(block)
            digest.update(block)
            writer.write(block)
        finish(writer)
    return {"byte_size": size, "sha256": digest.hexdigest()}


def _copy_database(source: Path, target: Path) -> dict:
    """Copy a database consistently with the SQLite backup API and compare the copy with its source.

    The copy is logically identical, not byte-identical: SQLite writes its own page layout.
    """
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(source, autocommit=True)) as reader, closing(sqlite3.connect(target, autocommit=True)) as writer:
        reader.backup(writer)
        if writer.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise UpgradeBackupFailed("The copy of the database failed its integrity check.")
        if any(a != b for a, b in zip_longest(reader.iterdump(), writer.iterdump())):
            raise UpgradeBackupFailed("The copy of the database differs from its source.")
    with target.open("r+b") as file:
        os.fsync(file.fileno())
    return _describe(target)


def _describe(path: Path) -> dict:
    digest, size = hashlib.sha256(), 0
    with os.fdopen(os.open(path, os.O_RDONLY | NO_FOLLOW), "rb") as reader:
        for block in iter(lambda: reader.read(BLOCK), b""):
            size += len(block)
            digest.update(block)
    return {"byte_size": size, "sha256": digest.hexdigest()}


def _remove_stale(backups: Path) -> None:
    """Delete unfinished copies of earlier runs; only directories carrying this module's owner file."""
    if not backups.is_dir():
        return
    for entry in backups.iterdir():
        if entry.name.startswith(".incomplete-") and entry.is_dir() and (entry / OWNER).is_file():
            shutil.rmtree(entry)


def ensure_python_runtime(
    base: LocalPaths, *, free_space: Callable[[Path], int] | None = None, fault: Callable[[str], None] | None = None,
) -> Path | None:
    """Back up a data root last written by 1.1.0 before Python changes anything, then mark it.

    Call under the root lock and before storage preparation. A root that has the marker is left
    alone; a root without any application data only receives the marker.

    Args:
        base: The configured locations without stored directories.
        free_space: Returns the free bytes where the copy is written; defaults to the root's file system.
        fault: Test hook called after the steps ``copied``, ``verified`` and ``published``; a ``BaseException``
            raised here simulates a crash and leaves the files as they are.

    Returns:
        The published backup directory, or ``None`` when no backup was needed.

    Raises:
        UpgradeBackupFailed: Not enough space, an unsupported entry or a failed verification.
        DomainError: The settings document is unavailable.
        ValueError, OSError: Invalid stored locations or a file operation failed.
    """
    fault = fault or (lambda _step: None)
    config = base.config_directory
    if os.path.lexists(config / MARKER):
        return None
    stored = Settings(base.settings).read_storage_state()["storage"] if base.settings.exists() else {}
    paths = base.located(stored)
    paths.validate()
    backups = base.root / BACKUP_DIRECTORY
    if not (base.settings.exists() or paths.database.exists() or (paths.data.is_dir() and any(paths.data.iterdir()))):
        _write_marker(config, None)
        return None

    canonical_backups = canonical_path(backups)
    for location in (paths.data, paths.backups):
        canonical = canonical_path(location)
        if contains(canonical, canonical_backups) or contains(canonical_backups, canonical):
            raise UpgradeBackupFailed(f"The storage locations must not overlap {backups}.")
    _remove_stale(backups)

    database = paths.database
    database_inside = contains(canonical_path(paths.data), canonical_path(database))
    database_files = {database, *(database.with_name(database.name + suffix) for suffix in SIDECARS)}
    plan = [("config", path, relative) for path, relative in _walk(config, frozenset((*LOCK_FILES, ELECTRON_DATA)))]
    plan += [
        ("data", path, relative) for path, relative in _walk(paths.data)
        if not (database_inside and path in database_files)
    ]
    needed = sum(path.stat().st_size for _, path, _ in plan) + sum(
        path.stat().st_size for path in database_files if path.is_file()
    )
    needed += max(needed // 10, RESERVE_MINIMUM)
    available = (free_space or (lambda path: shutil.disk_usage(path).free))(base.root)
    if available < needed:
        raise UpgradeBackupFailed(
            f"There is not enough free space for the backup before the first start of this version: "
            f"{_megabytes(needed)} are needed in {base.root}, {_megabytes(available)} are available. "
            "Free up space and start again; no data was changed."
        )

    logger.info("Backing up the data root before its first start with this version")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    staging = backups / f".incomplete-{uuid.uuid4()}"
    staging.mkdir(parents=True, mode=0o700)
    try:
        with create_private(staging / OWNER) as file:
            finish(file)
        entries: list[dict] = []
        for name, path, relative in plan:
            entries.append({"location": name, "path": relative, **_copy(path, staging / name / relative)})
        locations = {"config": str(config), "data": str(paths.data)}
        if database.is_file():
            # A database outside the data directory is restored from its own location.
            location = "data" if database_inside else "database"
            relative = (
                Path(canonical_path(database)).relative_to(canonical_path(paths.data)).as_posix()
                if database_inside else database.name
            )
            if not database_inside:
                locations["database"] = str(database.parent)
            entries.append({"location": location, "path": relative, **_copy_database(database, staging / location / relative)})
        manifest = {
            "version": 1, "created_at": datetime.now(UTC).isoformat(), "application_version": application_version(),
            "locations": locations, "files": entries,
        }
        with create_private(staging / MANIFEST) as file:
            file.write((json_values.dumps_indented(manifest) + "\n").encode())
            finish(file)
        fault("copied")
        for entry in entries:
            copy = staging / entry["location"] / entry["path"]
            if _describe(copy) != {"byte_size": entry["byte_size"], "sha256": entry["sha256"]}:
                raise UpgradeBackupFailed(f"The backup copy of {entry['path']} does not match its source.")
        fault("verified")
        (staging / OWNER).unlink()
        final = backups / f"python-{stamp}-{uuid.uuid4().hex[:8]}"
        os.rename(staging, final)
        sync_directory(backups)
        fault("published")
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    _write_marker(config, final.name)
    logger.info("Data root backed up to %s", final)
    return final
