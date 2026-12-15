"""Prepared inventory exports: completed files on disk, downloaded once.

Port of ``exchange/export-service.ts``. Archives and tables are written to a
private workspace under the temporary directory and are never buffered in full.
"""

import re
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal

from inventory_domain import json_values
from inventory_domain.errors import DomainError
from inventory_domain.exchange import Snapshot, archive_filename, read_snapshot, table_export_lines
from inventory_domain.identity import new_id
from inventory_domain.inventories import require_inventory
from inventory_domain.ports import Store

from .attachments import ManagedOriginals, iso_time
from .exchange import ENTRY_LIMIT, MANIFEST_LIMIT, create_private, finish, private_workspace, write_archive

EXPORT_LIFETIME = 15 * 60
STALE_WORKSPACE = 24 * 60 * 60
WORKSPACE = re.compile(r"export-[a-zA-Z0-9]{6}")
SURROGATE = re.compile("[\ud800-\udfff]")

type ExportFormat = Literal["zip", "csv", "markdown"]


@dataclass(frozen=True, slots=True)
class Artifact:
    """A completed export file; its consumer owns the disposal of ``workspace``."""

    path: Path
    workspace: Path
    filename: str
    media_type: str
    byte_size: int
    omitted_attachment_fields: int


@dataclass(frozen=True, slots=True)
class _Prepared:
    inventory_id: str
    artifact: Artifact
    expires: float


def missing() -> DomainError:
    return DomainError(
        "inventory_export_not_found",
        "The prepared export is unavailable or expired. Please export the inventory again.",
    )


def conflict() -> DomainError:
    return DomainError("inventory_export_conflict", "The inventory changed during export. Please export it again.")


def write_inventory_archive(
    store: Store, originals: ManagedOriginals, inventory_id: str, path: Path,
) -> Snapshot:
    """Write the v1 ZIP of a saved inventory and confirm it did not change meanwhile.

    Raises:
        DomainError: Missing inventory or attachment content, ``inventory_export_unavailable``
            for data beyond the archive bounds, ``inventory_export_conflict`` for a concurrent change.
    """
    with store.transaction() as tx:
        snapshot = read_snapshot(tx, inventory_id)
    if (
        len(json_values.dumps_indented(snapshot.manifest).encode()) + 1 > MANIFEST_LIMIT
        or len(snapshot.sources) + 1 > ENTRY_LIMIT
    ):
        raise DomainError(
            "inventory_export_unavailable", "Inventory metadata exceeds the supported archive processing bounds."
        )

    def opener(field_id: str, file_id: str) -> Callable[[], BinaryIO]:
        return lambda: originals.open(inventory_id, field_id, file_id)[1]

    write_archive(path, snapshot.manifest, [opener(file.field_id, file.id) for file in snapshot.sources])
    with store.transaction() as tx:
        if read_snapshot(tx, inventory_id).fingerprint != snapshot.fingerprint:
            raise conflict()
    return snapshot


class Exports:
    """Prepare, hand out and expire export artifacts. Thread-safe."""

    def __init__(self, store: Store, originals: ManagedOriginals, directory: Path):
        self.store = store
        self.originals = originals
        self.directory = directory
        self._lock = threading.Lock()
        self._active: set[Path] = set()
        self._prepared: dict[str, _Prepared] = {}

    def _workspace(self) -> Path:
        with self._lock:
            workspace = private_workspace(self.directory, "export")
            self._active.add(workspace)
        return workspace

    def _dispose(self, workspace: Path) -> None:
        try:
            shutil.rmtree(workspace)
        except FileNotFoundError:
            pass
        finally:
            with self._lock:
                self._active.discard(workspace)

    def _archive(self, inventory_id: str) -> Artifact:
        workspace = self._workspace()
        try:
            path = workspace / "inventory.zip"
            snapshot = write_inventory_archive(self.store, self.originals, inventory_id, path)
            return Artifact(
                path, workspace, archive_filename(snapshot.manifest["inventory"]["name"]), "application/zip",
                path.stat().st_size, 0,
            )
        except BaseException:
            self._dispose(workspace)
            raise

    def _table(self, inventory_id: str, table_format: Literal["csv", "markdown"]) -> Artifact:
        with self.store.transaction() as tx:
            snapshot = read_snapshot(tx, inventory_id, False)
        if not snapshot.manifest["fields"]:
            raise DomainError(
                "inventory_export_unavailable", "A table export requires at least one field other than attachments."
            )
        extension = "md" if table_format == "markdown" else "csv"
        workspace = self._workspace()
        try:
            path = workspace / f"inventory.{extension}"
            with create_private(path) as output:
                for line in table_export_lines(snapshot.manifest, table_format):
                    # Node encodes unpaired surrogates as U+FFFD.
                    output.write(SURROGATE.sub("�", line).encode())
                finish(output)
            with self.store.transaction() as tx:
                if read_snapshot(tx, inventory_id, False).fingerprint != snapshot.fingerprint:
                    raise conflict()
            return Artifact(
                path, workspace,
                archive_filename(snapshot.manifest["inventory"]["name"]).removesuffix(".zip") + f".{extension}",
                f"text/{table_format}; charset=utf-8", path.stat().st_size, snapshot.omitted_attachment_fields,
            )
        except BaseException:
            self._dispose(workspace)
            raise

    def prepare(self, inventory_id: str, export_format: ExportFormat = "zip") -> dict:
        """Complete an artifact before any download starts.

        Returns:
            The opaque single-use export identity and display metadata.
        """
        artifact = self._archive(inventory_id) if export_format == "zip" else self._table(inventory_id, export_format)
        export_id = new_id()
        expires = time.time() + EXPORT_LIFETIME
        with self._lock:
            self._prepared[export_id] = _Prepared(inventory_id, artifact, expires)
        return {
            "id": export_id,
            "filename": artifact.filename,
            "byte_size": artifact.byte_size,
            "expires_at": iso_time(expires),
            "omitted_attachment_fields": artifact.omitted_attachment_fields,
        }

    def take(self, inventory_id: str, export_id: str) -> Artifact:
        """Claim an artifact for exactly one download or discard; the caller disposes it.

        Raises:
            DomainError: ``inventory_export_not_found`` for unknown, foreign or expired
                exports, ``inventory_not_found`` once the source was deleted.
        """
        with self._lock:
            entry = self._prepared.get(export_id)
            if entry is None or entry.inventory_id != inventory_id:
                raise missing()
            del self._prepared[export_id]
        try:
            if entry.expires <= time.time():
                raise missing()
            # A deleted source must not leave a prepared copy available.
            with self.store.transaction() as tx:
                require_inventory(tx, inventory_id)
        except BaseException:
            self.dispose(entry.artifact)
            raise
        return entry.artifact

    def dispose(self, artifact: Artifact) -> None:
        """Remove a taken artifact's workspace."""
        self._dispose(artifact.workspace)

    def reset(self) -> None:
        """Invalidate all prepared exports after the application data was replaced.

        Raises:
            OSError: A workspace could not be removed; the maintenance pass retries it.
        """
        with self._lock:
            artifacts = [entry.artifact for entry in self._prepared.values()]
            self._prepared.clear()
        for artifact in artifacts:
            self.dispose(artifact)

    def cleanup(self, now: float | None = None) -> None:
        """Expire prepared exports and remove stale workspaces, also of an earlier process.

        Raises:
            OSError: A workspace could not be removed; the next pass retries it.
        """
        now = time.time() if now is None else now
        with self._lock:
            expired = [key for key, entry in self._prepared.items() if entry.expires <= now]
            artifacts = [self._prepared.pop(key).artifact for key in expired]
        for artifact in artifacts:
            self.dispose(artifact)
        remove_stale_workspaces(self.directory, WORKSPACE, now, self._active, self._lock)


def remove_stale_workspaces(
    directory: Path, pattern: re.Pattern[str], now: float, active: set[Path], lock: threading.Lock,
) -> None:
    """Remove generated workspaces older than one day that no operation is using."""
    try:
        names = [entry.name for entry in directory.iterdir()]
    except FileNotFoundError:
        return
    for name in names:
        if not pattern.fullmatch(name):
            continue
        path = directory / name
        with lock:
            if path in active:
                continue
        try:
            details = path.lstat()
            if path.is_dir() and not path.is_symlink() and details.st_mtime < now - STALE_WORKSPACE:
                shutil.rmtree(path)
        except FileNotFoundError:
            continue
