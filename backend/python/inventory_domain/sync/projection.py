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
