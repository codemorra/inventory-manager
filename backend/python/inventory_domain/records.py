"""Typed inventory records of the 1.1.0 data model.

Field names follow the public API so transport adapters can project them
directly. Timestamps are ISO 8601 UTC strings with millisecond precision.
"""

from dataclasses import dataclass
from typing import Literal, get_args

from .json_values import JSONValue


FieldType = Literal[
    "text", "number", "boolean", "checkbox", "date", "time", "datetime", "duration",
    "select", "multiselect", "url", "attachment", "id",
]
FIELD_TYPES: tuple[FieldType, ...] = get_args(FieldType)


@dataclass(frozen=True, slots=True)
class Group:
    id: str
    name: str
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class Inventory:
    id: str
    name: str
    description: str | None
    group_id: str | None
    configuration_revision: int
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class Option:
    id: str
    field_id: str
    name: str
    position: int
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class Field:
    """An active field definition; ``last_assigned_id`` is the automatic ID high-water mark."""

    id: str
    inventory_id: str
    name: str
    field_type: FieldType
    max_length: int | None
    is_required: bool
    is_sortable: bool
    reuse_deleted_ids: bool
    last_assigned_id: int
    position: int
    created_at: str
    updated_at: str
    options: tuple[Option, ...] = ()


@dataclass(frozen=True, slots=True)
class Template:
    """A structure-only blueprint with its own revision.

    ``fields`` holds the ordered field definitions as stored JSON objects with
    the members ``name``, ``field_type``, ``max_length``, ``is_required``,
    ``is_sortable``, ``reuse_deleted_ids`` and ``options`` (``[{"name": …}]``).
    """

    id: str
    name: str
    description: str | None
    revision: int
    fields: tuple[dict[str, JSONValue], ...]
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class Attachment:
    """Managed file metadata; ``item_id`` is ``None`` while the upload is staged."""

    id: str
    inventory_id: str
    field_id: str
    item_id: str | None
    filename: str
    media_type: str
    byte_size: int
    sha256: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class ItemValue:
    id: str
    field_id: str
    value: JSONValue
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class Item:
    """An active row with its active cells and claimed files in storage order."""

    id: str
    inventory_id: str
    revision: int
    created_at: str
    updated_at: str
    values: tuple[ItemValue, ...] = ()
    attachments: tuple[Attachment, ...] = ()


@dataclass(frozen=True, slots=True)
class ViewPreference:
    inventory_id: str
    revision: int
    preferences: JSONValue
