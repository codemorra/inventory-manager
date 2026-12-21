"""Originals of synchronized attachments: verification, local copies, downloads and uploads.

Originals live as ``<attachment id>.blob`` in the attachment directory. A download is written to the
private ``<attachment id>.upload`` file, resumed there with one byte range after an interruption,
verified (size, SHA-256) and published by renaming before the apply that needs it commits. The
caller keeps the IDs retained (``ManagedOriginals.retain``) so the cleanup sweep leaves them alone.
"""

import hashlib
import os
import shutil
from collections.abc import Callable
from pathlib import Path

from sqlalchemy.engine import Connection

from ..attachments import blob_path
from .client import SyncClient
from .transport import TransportError

CHUNK = 4 * 1024 * 1024
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class OriginalMissing(Exception):
    """No verified local original exists for an attachment that needs one."""


def file_sha256(path: Path) -> tuple[int, str]:
    digest, size = hashlib.sha256(), 0
    with path.open("rb") as file:
        while chunk := file.read(CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def verified(directory: Path, attachment_id: str, sha256: str, byte_size: int) -> bool:
    """Whether ``<attachment id>.blob`` exists with exactly that size and SHA-256."""
    path = blob_path(directory, attachment_id)
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size != byte_size:
            return False
        return file_sha256(path) == (byte_size, sha256)
    except OSError:
        return False


def local_source(connection: Connection, directory: Path, sha256: str, byte_size: int) -> str | None:
    """An attachment ID whose stored original has that content: a Local row or a protected original."""
    candidates = connection.exec_driver_sql(
        """SELECT id FROM inventory_attachments WHERE sha256 = ? AND byte_size = ? AND storage_purged = 0
        UNION SELECT attachment_id FROM sync_protected_originals WHERE sha256 = ? AND byte_size = ?""",
        (sha256, byte_size, sha256, byte_size),
    ).scalars().all()
    for candidate in candidates:
        if verified(directory, candidate, sha256, byte_size):
            return candidate
    return None


def _publish(staging: Path, destination: Path) -> None:
    with staging.open("rb") as file:
        os.fsync(file.fileno())
    os.replace(staging, destination)


def provide(
    client: SyncClient, directory: Path, attachment_id: str, sha256: str, byte_size: int, source: str | None,
    fault: Callable[[str], None] | None = None,
) -> str:
    """Make ``<attachment id>.blob`` the verified original: kept, copied locally or downloaded.

    Args:
        source: An attachment ID with a verified local original of the same content (``local_source``).

    Returns:
        ``present``, ``copied`` or ``downloaded``.

    Raises:
        OriginalMissing: The downloaded bytes do not match.
        TransportError, FileRefused, Unauthorized: The download failed; a partial file stays for resuming.
    """
    if verified(directory, attachment_id, sha256, byte_size):
        return "present"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = blob_path(directory, attachment_id)
    staging = blob_path(directory, attachment_id, "upload")
    if byte_size == 0 and sha256 == EMPTY_SHA256:
        empty_original(directory, attachment_id)
        return "copied"
    if source is not None and source != attachment_id:
        shutil.copyfile(blob_path(directory, source), staging)
        _publish(staging, destination)
        return "copied"
    offset = staging.stat().st_size if staging.is_file() and not staging.is_symlink() else 0
    if offset > byte_size:
        staging.unlink()
        offset = 0
    with staging.open("ab") as file:
        while offset < byte_size:
            chunk = client.file_range(sha256, offset, min(CHUNK, byte_size - offset))
            if not chunk:
                raise OriginalMissing(f"The server sent no bytes for {sha256} at {offset}.")
            file.write(chunk)
            file.flush()
            offset += len(chunk)
            if fault is not None:
                fault("download")
    if file_sha256(staging) != (byte_size, sha256):
        staging.unlink()
        raise OriginalMissing(f"The downloaded original {sha256} does not match.")
    _publish(staging, destination)
    return "downloaded"


def upload(
    client: SyncClient, directory: Path, attachment_id: str, sha256: str, byte_size: int,
    fault: Callable[[str], None] | None = None,
) -> None:
    """Upload a verified local original with the server file protocol, resuming after a lost request.

    Raises:
        OriginalMissing: The local original is missing or does not match.
        FileRefused: ``507``, ``503 busy`` or another refusal; the run ends.
        TransportError, Unauthorized: The upload failed.
    """
    if not verified(directory, attachment_id, sha256, byte_size):
        raise OriginalMissing(f"The local original of attachment {attachment_id} is missing or changed.")
    created = client.create_upload(sha256, byte_size)
    if created.get("status") == "present":
        return
    upload_id = created["upload"]["id"]
    offset = created["upload"]["offset"]
    with blob_path(directory, attachment_id).open("rb") as file:
        while offset < byte_size:
            file.seek(offset)
            chunk = file.read(CHUNK)
            try:
                offset = client.append_upload(upload_id, offset, chunk)
            except TransportError:
                # The bytes may have arrived: continue at the offset the server confirms.
                offset = client.upload_offset(upload_id)
            if fault is not None:
                fault("upload")
    client.complete_upload(upload_id)


def empty_original(directory: Path, attachment_id: str) -> None:
    """Publish an empty original, which needs no transfer."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging = blob_path(directory, attachment_id, "upload")
    staging.write_bytes(b"")
    _publish(staging, blob_path(directory, attachment_id))
