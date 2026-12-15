"""Inventory archive imports: validated previews, confirmed once.

Port of ``exchange/import-service.ts``. An uploaded archive is copied and
checked in a private workspace; only a confirmation copies its originals into
managed storage and publishes the inventory in one transaction.
"""

import asyncio
import hashlib
import os
import re
import shutil
import stat
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

from inventory_domain import json_values
from inventory_domain.errors import DomainError
from inventory_domain.exchange import Manifest, invalid_archive, materialize_inventory
from inventory_domain.identity import new_id
from inventory_domain.inventories import InventoryCreate, parse_inventory_create, require_inventory
from inventory_domain.ports import Store
from inventory_domain.records import Inventory
from inventory_domain.validation import name_value, string_value, strict_object

from .attachments import ManagedOriginals, blob_path, iso_time
from .exchange import BLOCK, create_private, finish, private_workspace, validate_archive
from .exports import remove_stale_workspaces

IMPORT_LIFETIME = 30 * 60
WORKSPACE = re.compile(r"import-[a-zA-Z0-9]{6}")


@dataclass(slots=True)
class _Session:
    manifest: Manifest
    files: dict[str, Path]
    workspace: Path
    expires: float
    pending: asyncio.Future | None = None
    request: str | None = None
    inventory_id: str | None = None


def missing() -> DomainError:
    return DomainError(
        "inventory_import_not_found", "The prepared import is unavailable or expired. Select the archive again."
    )


def busy() -> DomainError:
    return DomainError("inventory_import_conflict", "This import is already being confirmed.")


def _nullable_string(value: object, location: tuple) -> str | None:
    return None if value is None else string_value(value, location)


def _group_id(value: object, location: tuple) -> str | None:
    return None if value is None else string_value(value, location, min_length=1)


def parse_overrides(body: object) -> dict:
    """Validate optional replacements of the archive's name, description and group.

    An omitted description keeps the archive's, unlike the create-time default.
    """
    return strict_object(
        body, {"name": name_value, "description": _nullable_string, "group_id": _group_id},
        optional=("name", "description", "group_id"),
    )


class Imports:
    """Preview, confirm and expire archive imports.

    Session changes run on the event loop; ``cleanup`` may run on a worker
    thread and shares the session table under a lock.
    """

    def __init__(self, store: Store, originals: ManagedOriginals, directory: Path):
        self.store = store
        self.originals = originals
        self.directory = directory
        self._lock = threading.Lock()
        self._active: set[Path] = set()
        self._sessions: dict[str, _Session] = {}

    def _dispose(self, workspace: Path) -> None:
        try:
            shutil.rmtree(workspace)
        except FileNotFoundError:
            pass
        finally:
            with self._lock:
                self._active.discard(workspace)

    @staticmethod
    def _summary(import_id: str, entry: _Session) -> dict:
        manifest = entry.manifest
        summary = {
            "id": import_id,
            "expires_at": iso_time(entry.expires),
            "inventory": dict(manifest["inventory"]),
            "field_count": len(manifest["fields"]),
            "item_count": len(manifest["items"]),
            "attachment_count": len(manifest["attachments"]),
            "attachment_bytes": sum(file["byte_size"] for file in manifest["attachments"]),
            "status": "completed" if entry.inventory_id else "importing" if entry.pending else "ready",
        }
        if entry.inventory_id:
            summary["inventory_id"] = entry.inventory_id
        return summary

    def _get(self, import_id: str) -> _Session:
        with self._lock:
            entry = self._sessions.get(import_id)
            if entry is None:
                raise missing()
            if entry.pending is not None or entry.expires > time.time():
                return entry
            del self._sessions[import_id]
        self._dispose(entry.workspace)
        raise missing()

    async def prepare(self, content: AsyncIterator[bytes]) -> dict:
        """Copy and validate one ZIP without creating an inventory.

        Returns:
            An opaque expiring identity and the preview summary.

        Raises:
            DomainError: Invalid or unsupported archive.
        """
        with self._lock:
            workspace = private_workspace(self.directory, "import")
            self._active.add(workspace)
        try:
            path = workspace / "inventory.zip"
            with create_private(path) as output:
                async for chunk in content:
                    await asyncio.to_thread(output.write, chunk)
                await asyncio.to_thread(finish, output)
            manifest, files = await asyncio.to_thread(validate_archive, path, workspace)
            # The checked manifest and staged originals suffice; no second archive copy is kept.
            path.unlink()
            import_id = new_id()
            entry = _Session(manifest, files, workspace, time.time() + IMPORT_LIFETIME)
            with self._lock:
                self._sessions[import_id] = entry
            return self._summary(import_id, entry)
        except BaseException:
            await asyncio.to_thread(self._dispose, workspace)
            raise

    def read(self, import_id: str) -> dict:
        return self._summary(import_id, self._get(import_id))

    def _publish(self, entry: _Session, metadata: InventoryCreate) -> Inventory:
        """Copy verified originals into managed storage, then publish all records at once."""
        ids = {file["key"]: new_id() for file in entry.manifest["attachments"]}
        created: list[Path] = []
        self.originals.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.originals.retain(ids.values()):
            try:
                for file in entry.manifest["attachments"]:
                    temporary = blob_path(self.originals.directory, ids[file["key"]], "upload")
                    destination = blob_path(self.originals.directory, ids[file["key"]])
                    created += [temporary, destination]
                    self._copy(entry.files[file["key"]], temporary, file["byte_size"], file["sha256"])
                    temporary.rename(destination)
                with self.store.transaction(write=True) as tx:
                    return materialize_inventory(tx, entry.manifest, metadata, ids)
            except BaseException:
                # Remaining files are unreferenced and removed by the ordinary sweep.
                for path in created:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise

    @staticmethod
    def _copy(source_path: Path, target_path: Path, byte_size: int, sha256: str) -> None:
        fd = os.open(source_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as source:
            details = os.fstat(source.fileno())
            if not stat.S_ISREG(details.st_mode) or details.st_size != byte_size:
                raise invalid_archive("A staged attachment is unavailable or has changed. Select the archive again.")
            digest, size = hashlib.sha256(), 0
            with create_private(target_path) as target:
                for block in iter(lambda: source.read(BLOCK), b""):
                    size += len(block)
                    if size > byte_size:
                        raise invalid_archive("A staged attachment exceeds its declared size.")
                    digest.update(block)
                    target.write(block)
                if size != byte_size or digest.hexdigest() != sha256:
                    raise invalid_archive("A staged attachment failed checksum verification.")
                finish(target)

    async def _confirm(self, entry: _Session, metadata: InventoryCreate) -> Inventory:
        try:
            inventory = await asyncio.to_thread(self._publish, entry, metadata)
        except BaseException:
            entry.request = None
            raise
        finally:
            entry.pending = None
        # Record success before cleanup: a lost response must never duplicate the inventory.
        entry.inventory_id = inventory.id
        entry.expires = time.time() + IMPORT_LIFETIME
        try:
            await asyncio.to_thread(self._dispose, entry.workspace)
        except OSError:
            pass  # The maintenance pass retries the removal of completed workspaces.
        return inventory

    async def confirm(self, import_id: str, body: object) -> Inventory:
        """Publish the previewed archive; identical repeated confirmations share one result.

        The publication continues when the requesting client disconnects, so a
        retry with the same identity recovers its receipt.

        Raises:
            DomainError: ``inventory_import_not_found``, ``inventory_import_conflict``
                for differing parallel metadata, or the publication's own errors.
            InputError: Invalid overrides.
        """
        entry = self._get(import_id)
        metadata = parse_inventory_create({**entry.manifest["inventory"], **parse_overrides(body)})
        request = json_values.dumps({
            "name": metadata["name"], "description": metadata["description"],
            "group_id": metadata.get("group_id"),
        })
        if entry.request is not None and entry.request != request:
            raise busy()
        if entry.inventory_id is not None:
            with self.store.transaction() as tx:
                return require_inventory(tx, entry.inventory_id)
        if entry.pending is None:
            entry.request = request
            entry.pending = asyncio.ensure_future(self._confirm(entry, metadata))
            # Retrieve failures of a publication whose requests have all gone.
            entry.pending.add_done_callback(lambda task: task.cancelled() or task.exception())
        return await asyncio.shield(entry.pending)

    def discard(self, import_id: str) -> None:
        entry = self._get(import_id)
        if entry.pending is not None:
            raise busy()
        with self._lock:
            self._sessions.pop(import_id, None)
        self._dispose(entry.workspace)

    def reset(self) -> None:
        """Invalidate all previews and receipts after the application data was replaced.

        Raises:
            OSError: A workspace could not be removed; the maintenance pass retries it.
        """
        with self._lock:
            entries = list(self._sessions.values())
            self._sessions.clear()
        for entry in entries:
            self._dispose(entry.workspace)

    def cleanup(self, now: float | None = None) -> None:
        """Expire previews and receipts, retry staging removal and remove stale workspaces.

        Raises:
            OSError: A workspace could not be removed; the next pass retries it.
        """
        now = time.time() if now is None else now
        with self._lock:
            expired = [key for key, entry in self._sessions.items() if entry.pending is None and entry.expires <= now]
            disposed = [self._sessions.pop(key) for key in expired]
            completed = [
                entry for entry in self._sessions.values() if entry.pending is None and entry.inventory_id
            ]
        for entry in disposed + completed:
            self._dispose(entry.workspace)
        remove_stale_workspaces(self.directory, WORKSPACE, now, self._active, self._lock)
