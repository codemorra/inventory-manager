"""Attachment metadata rules independent of where originals are stored."""

import re

from .errors import DomainError, InputError, Issue
from .identity import timestamp
from .inventories import require_inventory
from .ports import Transaction
from .records import Attachment, Field
from .validation import JS_TRIM_EDGES


MEDIA_TYPE = r"[a-zA-Z0-9!#$&^_.+-]+/[a-zA-Z0-9!#$&^_.+-]+"
# Zod reports the pattern in its JavaScript notation.
MEDIA_TYPE_MESSAGE = "Invalid string: must match pattern /^[a-zA-Z0-9!#$&^_.+-]+\\/[a-zA-Z0-9!#$&^_.+-]+$/"


def valid_filename(filename: str) -> bool:
    """Check that the metadata is suitable for display and download headers."""
    return (
        0 < len(filename) <= 255 and bool(JS_TRIM_EDGES.sub("", filename)) and filename not in {".", ".."}
        and not any(ch in "/\\" or ord(ch) < 32 or ord(ch) == 127 for ch in filename)
    )


def valid_media_type(media_type: str) -> bool:
    """Accept a plain ``type/subtype`` without parameters."""
    return re.fullmatch(MEDIA_TYPE, media_type) is not None


def parse_attachment_metadata(filename: str, media_type: str) -> tuple[str, str]:
    """Check upload metadata like ``attachmentMetadataSchema``, reporting every issue.

    Raises:
        InputError: An empty or unsafe filename, or a media type that is not ``type/subtype``.
    """
    issues = []
    if not filename:
        issues.append(Issue(("filename",), "too_small", "Too small: expected string to have >=1 characters"))
    if not valid_filename(filename):
        issues.append(Issue(("filename",), "value_error", "Invalid filename."))
    if not valid_media_type(media_type):
        issues.append(Issue(("media_type",), "invalid_format", MEDIA_TYPE_MESSAGE))
    if issues:
        raise InputError(issues)
    return filename, media_type


def require_attachment_field(tx: Transaction, inventory_id: str, field_id: str) -> Field:
    """Return an active attachment field within the active parent inventory.

    Raises:
        DomainError: Missing inventory or field, or a field of another type.
    """
    require_inventory(tx, inventory_id)
    field = tx.fields.get(inventory_id, field_id)
    if field is None:
        raise DomainError("inventory_field_not_found", "Inventory field not found.")
    if field.field_type != "attachment":
        raise DomainError("invalid_inventory_field_configuration", "This field does not accept attachments.")
    return field


def get_attachment(tx: Transaction, inventory_id: str, field_id: str, attachment_id: str) -> Attachment:
    """Return a staged or claimed file, only within the requested field.

    Raises:
        DomainError: The field is unusable or the file is unknown there.
    """
    require_attachment_field(tx, inventory_id, field_id)
    attachment = tx.attachments.get(inventory_id, field_id, attachment_id)
    if attachment is None:
        raise DomainError("inventory_attachment_not_found", "Attachment not found.")
    return attachment


def stage_attachment(
    tx: Transaction, inventory_id: str, field_id: str, attachment_id: str,
    filename: str, media_type: str, byte_size: int, sha256: str,
) -> Attachment:
    """Publish metadata for a durable original as an unclaimed upload."""
    require_attachment_field(tx, inventory_id, field_id)
    stamp = timestamp()
    return tx.attachments.add(Attachment(
        id=attachment_id, inventory_id=inventory_id, field_id=field_id, item_id=None,
        filename=filename, media_type=media_type, byte_size=byte_size, sha256=sha256,
        created_at=stamp, updated_at=stamp,
    ))


def discard_attachment(tx: Transaction, inventory_id: str, field_id: str, attachment_id: str) -> None:
    """Delete an unclaimed upload while protecting files already bound by a saved draft.

    Raises:
        DomainError: ``attachment_already_attached`` for a claimed file.
    """
    attachment = get_attachment(tx, inventory_id, field_id, attachment_id)
    if attachment.item_id is not None:
        raise DomainError(
            "attachment_already_attached", "Saved attachments must be removed by editing their item."
        )
    tx.attachments.remove([attachment_id], timestamp())
