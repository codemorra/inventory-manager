"""Managed originals in the legacy blob layout of the Local data root.

Port of ``attachments/service.ts``: uploads are streamed into a private
``<id>.upload`` file and published as ``<id>.blob`` before their metadata is
committed. Physical removal follows committed deletions and is retried by
``cleanup`` until it succeeds, also after a crash.
"""

import asyncio
import hashlib
import os
import re
import stat
import threading
import time
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from inventory_domain.attachments import get_attachment, require_attachment_field, stage_attachment
from inventory_domain.errors import DomainError
from inventory_domain.identity import new_id, timestamp
from inventory_domain.ports import Store
from inventory_domain.previews import MAX_PREVIEW_BYTES, PREVIEW_HEADER_BYTES, inspect_preview, preview_unavailable
from inventory_domain.records import Attachment


UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
STORAGE_NAME = re.compile(r"([0-9a-f-]{36})\.(blob|upload)")
# Abandoned editor uploads and interrupted files expire after one day.
STAGED_LIFETIME = 24 * 60 * 60


def blob_path(directory: Path, file_id: str, suffix: str = "blob") -> Path:
    """Resolve an opaque identifier to its storage basename.

    Raises:
        ValueError: For identifiers other than lowercase UUIDs or a linked directory.
    """
    if not re.fullmatch(UUID, file_id):
        raise ValueError("Invalid managed attachment identifier.")
    if directory.is_symlink() or directory.is_junction():
        raise ValueError("The attachment directory must be a regular directory.")
    return directory / f"{file_id}.{suffix}"


def open_blob(directory: Path, file_id: str, expected_size: int) -> BinaryIO:
    """Open and verify a regular managed file using the returned descriptor.

    Used for exchange and backup copies, where any deviation is a hard failure.

    Raises:
        OSError: The file cannot be opened.
        ValueError: The entry is not a regular file, changed while opening or has another size.
    """
    path = blob_path(directory, file_id)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("Invalid managed attachment file.")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    try:
        opened = os.fstat(fd)
        after = path.lstat()
        if (
            not os.path.samestat(opened, before) or not os.path.samestat(opened, after)
            or not stat.S_ISREG(opened.st_mode) or opened.st_size != expected_size
        ):
            raise ValueError("The managed attachment changed while opening.")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def iso_time(seconds: float) -> str:
    """Format epoch seconds like ``Date.toISOString``."""
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class ManagedOriginals:
    """Stage, open and purge the originals of one attachment directory.

    Thread-safe: uploads run on the event loop, cleanup and opening run on worker threads.
    """

    def __init__(self, directory: Path, store: Store):
        self.directory = directory
        self.store = store
        # Files being written have no metadata yet; the sweep must not take them for orphans.
        self._inflight: set[str] = set()
        self._inflight_lock = threading.Lock()
        self._cleaning = threading.Lock()

    @contextmanager
    def retain(self, file_ids: Iterable[str]) -> Iterator[None]:
        """Protect originals that are written or reused before their metadata is committed from cleanup."""
        file_ids = set(file_ids)
        with self._inflight_lock:
            self._inflight.update(file_ids)
        try:
            yield
        finally:
            with self._inflight_lock:
                self._inflight.difference_update(file_ids)

    def _get(self, inventory_id: str, field_id: str, file_id: str) -> Attachment:
        with self.store.transaction() as tx:
            return get_attachment(tx, inventory_id, field_id, file_id)

    async def upload(
        self, inventory_id: str, field_id: str, filename: str, media_type: str,
        chunks: AsyncIterator[bytes],
    ) -> Attachment:
        """Stream an upload into a managed file and publish it as a staged attachment.

        File size is not limited by the application. Every failure, including a
        client disconnect, removes the partial file before the error propagates.

        Args:
            filename: Validated display name.
            media_type: Validated declared media type (display metadata only).
            chunks: The request body.

        Returns:
            The unclaimed attachment, to be bound by a later row save.

        Raises:
            DomainError: The inventory or field is missing, or deleted while streaming.
        """
        with self.store.transaction() as tx:
            require_attachment_field(tx, inventory_id, field_id)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        file_id = new_id()
        destination = blob_path(self.directory, file_id)
        staging = blob_path(self.directory, file_id, "upload")
        digest, size = hashlib.sha256(), 0
        with self.retain([file_id]):
            try:
                fd = os.open(staging, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
                with os.fdopen(fd, "wb") as file:
                    async for chunk in chunks:
                        # Keep disk writes off the event loop and outside any transaction.
                        await asyncio.to_thread(file.write, chunk)
                        size += len(chunk)
                        digest.update(chunk)
                    await asyncio.to_thread(file.flush)
                    await asyncio.to_thread(os.fsync, file.fileno())
                staging.rename(destination)

                def publish() -> Attachment:
                    # The field may have been deleted while the bytes were streaming.
                    with self.store.transaction(write=True) as tx:
                        return stage_attachment(
                            tx, inventory_id, field_id, file_id, filename, media_type, size, digest.hexdigest()
                        )

                return await asyncio.to_thread(publish)
            except BaseException:
                # If removal fails, the sweep retries the unreferenced file later.
                for path in (staging, destination):
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise

    def open(self, inventory_id: str, field_id: str, file_id: str, *, preview: bool = False) -> tuple[Attachment, BinaryIO]:
        """Open an active original without following links or trusting its path.

        Returns:
            The metadata and an open binary file owned by the caller.

        Raises:
            DomainError: Unknown file or missing content (404); for previews also
                ``attachment_preview_unavailable`` for oversized or mismatched content.
            RuntimeError: The stored entry is not a regular file or was replaced,
                which is reported as an internal error like in TypeScript.
        """
        metadata = self._get(inventory_id, field_id, file_id)
        if preview and metadata.byte_size > MAX_PREVIEW_BYTES:
            raise preview_unavailable()
        path = blob_path(self.directory, file_id)
        try:
            # Windows has no O_NOFOLLOW: compare the directory entry before and after opening.
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode):
                raise RuntimeError("Managed attachment must be a regular file.")
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        except FileNotFoundError as error:
            raise DomainError("inventory_attachment_not_found", "Attachment content not found.") from error
        file = os.fdopen(fd, "rb")
        try:
            opened = os.fstat(file.fileno())
            after = path.lstat()
            if (
                not stat.S_ISREG(after.st_mode)
                or not os.path.samestat(before, opened) or not os.path.samestat(after, opened)
            ):
                raise RuntimeError("Managed attachment changed while opening.")
            if not stat.S_ISREG(opened.st_mode) or opened.st_size != metadata.byte_size:
                if preview:
                    raise preview_unavailable()
                raise RuntimeError("Managed attachment content is unavailable.")
            # A concurrent discard may have committed meanwhile.
            self._get(inventory_id, field_id, file_id)
            return metadata, file
        except FileNotFoundError as error:
            file.close()
            raise DomainError("inventory_attachment_not_found", "Attachment content not found.") from error
        except BaseException:
            file.close()
            raise

    def preview(self, inventory_id: str, field_id: str, file_id: str) -> tuple[Attachment, str, BinaryIO]:
        """Open a bounded raster original for inline display.

        Returns:
            The metadata, the signature-derived image type and the open file at offset 0.

        Raises:
            DomainError: As for ``open``, or ``attachment_preview_unavailable`` for other content.
        """
        metadata, file = self.open(inventory_id, field_id, file_id, preview=True)
        try:
            media_type = inspect_preview(file.read(min(metadata.byte_size, PREVIEW_HEADER_BYTES)))
            self._get(inventory_id, field_id, file_id)
            file.seek(0)
            return metadata, media_type, file
        except BaseException:
            file.close()
            raise

    def cleanup(self, *, sweep: bool = True, now: float | None = None) -> None:
        """Expire abandoned uploads, purge deleted originals and optionally sweep orphans.

        A call during a running pass waits for that pass instead of starting another.

        Args:
            sweep: Also remove old generated files without metadata (interrupted uploads).
            now: Epoch seconds for expiry decisions; tests pass a fixed time.

        Raises:
            ExceptionGroup: Some files could not be removed; their tombstones stay
                unpurged and the next pass retries them.
        """
        if not self._cleaning.acquire(blocking=False):
            with self._cleaning:
                return
        try:
            self._cleanup(sweep, time.time() if now is None else now)
        finally:
            self._cleaning.release()

    def _cleanup(self, sweep: bool, now: float) -> None:
        cutoff = now - STAGED_LIFETIME
        with self.store.transaction(write=True) as tx:
            tx.attachments.expire_unclaimed(iso_time(cutoff), timestamp())
        with self.store.transaction() as tx:
            deleted = tx.attachments.unpurged_deleted()
        errors: list[Exception] = []
        for file_id in deleted:
            try:
                # Sync may need a listed original again: it retains the file, then makes the record live.
                with self.store.transaction(write=True) as tx:
                    with self._inflight_lock:
                        if file_id in self._inflight or not tx.attachments.purgeable(file_id):
                            continue
                        blob_path(self.directory, file_id).unlink(missing_ok=True)
                    tx.attachments.mark_purged(file_id)
            except Exception as error:
                errors.append(error)
        if sweep:
            errors.extend(self._sweep(cutoff))
        if errors:
            raise ExceptionGroup("Attachment cleanup failed; retry is required.", errors)

    def _sweep(self, cutoff: float) -> list[Exception]:
        """Remove old generated files that no record references; other names stay untouched."""
        try:
            names = os.listdir(self.directory)
        except FileNotFoundError:
            return []
        errors: list[Exception] = []
        for name in names:
            match = STORAGE_NAME.fullmatch(name)
            if not match or not re.fullmatch(UUID, match[1]):
                continue
            with self._inflight_lock:
                if match[1] in self._inflight:
                    continue
            with self.store.transaction() as tx:
                if tx.attachments.known(match[1]):
                    continue
            path = self.directory / name
            try:
                if path.stat().st_mtime >= cutoff:
                    continue
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError as error:
                errors.append(error)
        return errors
