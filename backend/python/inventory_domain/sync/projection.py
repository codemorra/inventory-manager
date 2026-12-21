"""Object documents of sync contract 1 built from domain records.

Normative text: ``contracts/sync/spec.md`` section 5. Local revisions, cell
row identities, timestamps and integer positions are not content; business
order travels as an ``order_key`` that the caller maps from local positions.
"""

import re
from typing import Literal

from ..json_values import JSONValue
from ..records import Attachment, Field, Group, Inventory, Item, Option, Template
from .canonical import ContractError


type ObjectKind = Literal["group", "inventory", "field", "option", "template", "item", "attachment"]
type Document = dict[str, JSONValue]

ORDER_KEY = re.compile(r"[0-9A-Za-z]{0,127}[1-9A-Za-z]\Z")


def valid_order_key(key: object) -> bool:
    """Whether a value is a valid ``order_key``: 1–128 of ``0-9A-Za-z``, not ending with ``0``."""
    return isinstance(key, str) and ORDER_KEY.match(key) is not None


def _order_key(key: str) -> str:
    if not valid_order_key(key):
        raise ContractError("invalid-order-key", f"Invalid order key {key!r}.")
    return key


def group_document(group: Group) -> Document:
    return {"kind": "group", "id": group.id, "name": group.name}


def inventory_document(inventory: Inventory) -> Document:
    return {
        "kind": "inventory", "id": inventory.id, "name": inventory.name,
        "description": inventory.description, "group_id": inventory.group_id,
    }


def field_document(field: Field, order_key: str) -> Document:
    """Project a field definition; its options are separate documents.

    Raises:
        ContractError: ``invalid-order-key``.
    """
    return {
        "kind": "field", "id": field.id, "inventory_id": field.inventory_id, "name": field.name,
        "field_type": field.field_type, "max_length": field.max_length, "is_required": field.is_required,
        "is_sortable": field.is_sortable, "reuse_deleted_ids": field.reuse_deleted_ids,
        "last_assigned_id": field.last_assigned_id, "order_key": _order_key(order_key),
    }


def option_document(option: Option, order_key: str) -> Document:
    """Project a field option.

    Raises:
        ContractError: ``invalid-order-key``.
    """
    return {
        "kind": "option", "id": option.id, "field_id": option.field_id, "name": option.name,
        "order_key": _order_key(order_key),
    }


def template_document(template: Template) -> Document:
    return {
        "kind": "template", "id": template.id, "name": template.name,
        "description": template.description, "fields": list(template.fields),
    }


def item_document(item: Item, order_key: str) -> Document:
    """Project a row with its cells keyed by field ID, stored values unchanged.

    Raises:
        ContractError: ``invalid-order-key``, or ``duplicate-cell`` when the
            local data holds two active cells for one field.
    """
    cells: dict[str, JSONValue] = {}
    for cell in item.values:
        if cell.field_id in cells:
            raise ContractError("duplicate-cell", f"Item {item.id} has two cells for field {cell.field_id}.")
        cells[cell.field_id] = cell.value
    return {
        "kind": "item", "id": item.id, "inventory_id": item.inventory_id,
        "order_key": _order_key(order_key), "cells": cells,
    }


def attachment_document(attachment: Attachment) -> Document:
    """Project the metadata of a bound attachment.

    Raises:
        ContractError: ``unbound-attachment`` for a staged upload,
            ``missing-hash`` for an active attachment without SHA-256.
    """
    if attachment.item_id is None:
        raise ContractError("unbound-attachment", f"Attachment {attachment.id} is not bound to an item.")
    if attachment.sha256 is None:
        raise ContractError("missing-hash", f"Attachment {attachment.id} has no SHA-256.")
    return {
        "kind": "attachment", "id": attachment.id, "inventory_id": attachment.inventory_id,
        "field_id": attachment.field_id, "item_id": attachment.item_id, "filename": attachment.filename,
        "media_type": attachment.media_type, "byte_size": attachment.byte_size, "sha256": attachment.sha256,
    }


def tombstone_document(kind: ObjectKind, object_id: str) -> Document:
    """Represent a deleted object by its identity only."""
    return {"kind": kind, "id": object_id, "deleted": True}


# Structural validity of received documents (section 5): members, types and identities only. Values
# that today's input rules would reject but that were historically accepted stay valid.

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
SAFE_INTEGER = 2**53 - 1
KINDS = ("group", "inventory", "field", "option", "template", "item", "attachment")


def _uuid(value: object) -> bool:
    return isinstance(value, str) and UUID.match(value) is not None


def _integer(value: object, low: int = -SAFE_INTEGER) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return (isinstance(value, int) or value.is_integer()) and low <= value <= SAFE_INTEGER


_MEMBER_RULES = {
    "string": lambda value: isinstance(value, str),
    "string?": lambda value: value is None or isinstance(value, str),
    "uuid": _uuid,
    "uuid?": lambda value: value is None or _uuid(value),
    "boolean": lambda value: isinstance(value, bool),
    "integer?": lambda value: value is None or _integer(value),
    "counter": lambda value: _integer(value, 0),
    "order_key": valid_order_key,
    "array": lambda value: isinstance(value, list),
    "cells": lambda value: isinstance(value, dict) and all(_uuid(key) for key in value),
    "sha256": lambda value: isinstance(value, str) and SHA256.match(value) is not None,
}
MEMBERS: dict[str, dict[str, str]] = {
    "group": {"name": "string"},
    "inventory": {"name": "string", "description": "string?", "group_id": "uuid?"},
    "field": {
        "inventory_id": "uuid", "name": "string", "field_type": "string", "max_length": "integer?",
        "is_required": "boolean", "is_sortable": "boolean", "reuse_deleted_ids": "boolean", "last_assigned_id": "counter",
        "order_key": "order_key",
    },
    "option": {"field_id": "uuid", "name": "string", "order_key": "order_key"},
    "template": {"name": "string", "description": "string?", "fields": "array"},
    "item": {"inventory_id": "uuid", "order_key": "order_key", "cells": "cells"},
    "attachment": {
        "inventory_id": "uuid", "field_id": "uuid", "item_id": "uuid", "filename": "string", "media_type": "string",
        "byte_size": "counter", "sha256": "sha256",
    },
}
# The field types of contract 1; any other needs ``field-type.<name>`` in the document's ``requires``.
FIELD_TYPES = (
    "text", "number", "boolean", "checkbox", "date", "time", "datetime", "duration", "select", "multiselect", "url",
    "attachment", "id",
)
CAPABILITY = re.compile(r"[a-z][a-z0-9-]*(\.[a-z0-9-]+)*\Z")


def valid_requires(value: object) -> bool:
    """Whether a ``requires`` member is a sorted list of distinct capability names."""
    return (
        isinstance(value, list) and all(isinstance(name, str) and CAPABILITY.match(name) for name in value)
        and value == sorted(set(value))
    )


def document_problem(doc: object, *, absent: bool = False) -> str | None:
    """Why a received object document is structurally invalid, or ``None`` if it is valid.

    A document is an object document of section 5 (its members present with their types, further
    members allowed and kept), or a tombstone ``{"kind", "id", "deleted": true}``. With ``absent``
    the base marker ``{"kind", "id", "absent": true}`` is also accepted.

    Returns:
        ``not-an-object``, ``unknown-kind``, ``invalid-id``, ``invalid-tombstone``, ``invalid-requires``,
        ``invalid-member`` or ``unknown-field-type``.
    """
    if not isinstance(doc, dict):
        return "not-an-object"
    if doc.get("kind") not in KINDS:
        return "unknown-kind"
    if not _uuid(doc.get("id")):
        return "invalid-id"
    if "deleted" in doc or "absent" in doc:
        marker = "absent" if absent and "absent" in doc else "deleted"
        return None if set(doc) == {"kind", "id", marker} and doc[marker] is True else "invalid-tombstone"
    if "requires" in doc and not valid_requires(doc["requires"]):
        return "invalid-requires"
    for member, rule in MEMBERS[doc["kind"]].items():
        if member not in doc or not _MEMBER_RULES[rule](doc[member]):
            return "invalid-member"
    if doc["kind"] == "field" and doc["field_type"] not in FIELD_TYPES:
        if f"field-type.{doc['field_type']}" not in doc.get("requires", []):
            return "unknown-field-type"
    return None
