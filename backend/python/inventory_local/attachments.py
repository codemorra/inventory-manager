"""Staged attachment I/O using the original SQLite metadata and blob layout."""

import os
import re
import stat
from pathlib import Path
from typing import BinaryIO

from sqlalchemy.engine import Connection, RowMapping

from .persistence import ATTACHMENT_COLUMNS, LocalError, inventory, now


UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
MEDIA_TYPE = r"[a-zA-Z0-9!#$&^_.+-]+/[a-zA-Z0-9!#$&^_.+-]+"


def valid_filename(filename: str) -> bool:
    """Check that the metadata is suitable for display and download headers."""
    return (
        0 < len(filename) <= 255 and bool(filename.strip()) and filename not in {".", ".."}
        and not any(ch in "/\\" or ord(ch) < 32 or ord(ch) == 127 for ch in filename)
    )


def blob_path(directory: Path, file_id: str) -> Path:
    """Resolve an opaque identifier to the legacy blob basename."""
    if not re.fullmatch(UUID, file_id):
        raise ValueError("Invalid managed attachment identifier.")
    if directory.is_symlink() or directory.is_junction():
        raise ValueError("The attachment directory must be a regular directory.")
    return directory / f"{file_id}.blob"


def open_blob(directory: Path, file_id: str, expected_size: int) -> BinaryIO:
    """Open and verify a regular managed file using the returned descriptor."""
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


def require_attachment_field(db: Connection, inventory_id: str, field_id: str) -> None:
    """Require an active attachment field within the active parent inventory."""
    inventory(db, inventory_id)
    row = db.exec_driver_sql(
        """SELECT field_type FROM inventory_fields WHERE id = ? AND inventory_id = ?
        AND deleted_at IS NULL""",
        (field_id, inventory_id),
    ).one_or_none()
    if row is None:
        raise LocalError(404, "inventory_field_not_found", "Inventory field not found.")
    if row[0] != "attachment":
        raise LocalError(422, "invalid_inventory_field_configuration", "This field does not accept attachments.")


def attachment(db: Connection, inventory_id: str, field_id: str, file_id: str) -> RowMapping:
    """Read an active staged or claimed attachment only in the requested field."""
    require_attachment_field(db, inventory_id, field_id)
    row = db.exec_driver_sql(
        f"""SELECT {ATTACHMENT_COLUMNS} FROM inventory_attachments
        WHERE id = ? AND inventory_id = ? AND field_id = ?
        AND deleted_at IS NULL AND storage_purged = 0""",
        (file_id, inventory_id, field_id),
    ).mappings().one_or_none()
    if row is None:
        raise LocalError(404, "inventory_attachment_not_found", "Attachment not found.")
    return row


def add_stage(
    db: Connection, inventory_id: str, field_id: str, file_id: str,
    filename: str, media_type: str, size: int, digest: str,
) -> dict:
    """Publish metadata for an already durable managed file as a staged attachment."""
    require_attachment_field(db, inventory_id, field_id)
    stamp = now()
    row = db.exec_driver_sql(
        f"""INSERT INTO inventory_attachments
        (id, inventory_id, field_id, filename, media_type, byte_size, sha256, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING {ATTACHMENT_COLUMNS}""",
        (file_id, inventory_id, field_id, filename, media_type, size, digest, stamp, stamp),
    ).mappings().one()
    return dict(row)


def discard_stage(db: Connection, inventory_id: str, field_id: str, file_id: str) -> None:
    """Tombstone an unclaimed stage while protecting files already bound by a saved draft."""
    row = attachment(db, inventory_id, field_id, file_id)
    if row["item_id"] is not None:
        raise LocalError(409, "attachment_already_attached", "The attachment is already attached.")
    stamp = now()
    db.exec_driver_sql(
        """UPDATE inventory_attachments SET filename = '', media_type = '', byte_size = 0,
        sha256 = NULL, updated_at = ?, deleted_at = ? WHERE id = ?""",
        (stamp, stamp, file_id),
    )
