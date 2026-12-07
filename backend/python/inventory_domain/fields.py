"""Field definitions and their initial choices."""

from typing import TypedDict

from .errors import DomainError, Issue
from .identity import new_id, timestamp
from .inventories import require_inventory
from .json_values import MAX_SAFE_INTEGER
from .options import OptionInput, parse_option
from .ports import Transaction
from .records import FIELD_TYPES, Field, FieldType, Option
from .validation import (
    UNDEFINED, Issues, Location, array_value, boolean_value, case_fold, enum_value, integer_value,
    member, name_value, object_value,
)


class FieldCreate(TypedDict):
    name: str
    field_type: FieldType
    max_length: int | None
    options: list[OptionInput]
    is_required: bool
    is_sortable: bool
    reuse_deleted_ids: bool


class FieldUpdate(TypedDict, total=False):
    name: str | None
    position: int | None
    is_required: bool
    is_sortable: bool
    reuse_deleted_ids: bool


def supports_options(field_type: str) -> bool:
    return field_type in {"select", "multiselect"}


def parse_field_create(body: object, location: Location = ()) -> FieldCreate:
    """Validate a new field like ``fieldCreateSchema``; unknown members are ignored.

    Type-dependent rules run unless a member failed with an aborting issue,
    as in Zod. Text fields default to a maximum length of 255; other types
    store no length.

    Raises:
        InputError: Invalid members or an inconsistent combination.
    """
    data = object_value(body, location)
    issues = Issues()
    values = {
        "name": issues.check(lambda: member(data, "name", name_value, location)),
        "field_type": issues.check(lambda: member(
            data, "field_type", lambda value, at: enum_value(value, FIELD_TYPES, at), location, default="text"
        )),
        "max_length": issues.check(lambda: member(
            data, "max_length", lambda value, at: integer_value(value, 1, 1000, at), location,
            nullable=True, default=None,
        )),
        "options": issues.check(lambda: member(
            data, "options", lambda value, at: array_value(value, parse_option, at, maximum=100), location,
            default=[],
        )),
        "is_required": issues.check(lambda: member(data, "is_required", boolean_value, location, default=False)),
        "is_sortable": issues.check(lambda: member(data, "is_sortable", boolean_value, location, default=True)),
        "reuse_deleted_ids": issues.check(
            lambda: member(data, "reuse_deleted_ids", boolean_value, location, default=False)
        ),
    }
    if issues.aborted:
        issues.raise_any()
    rules = []
    if values["field_type"] != "id" and values["reuse_deleted_ids"]:
        rules.append("Only ID fields can reuse deleted numbers.")
    if values["field_type"] != "text" and values["max_length"] is not None:
        rules.append("Only text fields can define a maximum length.")
    if supports_options(values["field_type"]):
        if not values["options"]:
            rules.append("Select and multiselect fields require at least one option.")
        names = [case_fold(option["name"]) for option in values["options"]]
        if len(set(names)) != len(names):
            rules.append("Field options must have unique names.")
    elif values["options"]:
        rules.append("Only select and multiselect fields can define options.")
    issues.items.extend(Issue(location, "value_error", message) for message in rules)
    # Like Zod, the transform that fills in the default length runs only on valid input.
    issues.raise_any(values)
    values["max_length"] = (values["max_length"] or 255) if values["field_type"] == "text" else None
    return values


UPDATE_KEYS = ("name", "position", "is_required", "is_sortable", "reuse_deleted_ids")


def parse_field_update(body: object, location: Location = (), *, strict: bool = False) -> FieldUpdate:
    """Validate a partial field update; ``null`` name or position means unchanged.

    Args:
        strict: Reject unknown members, as the configuration editor does.

    Raises:
        InputError: Invalid members, reported together.
    """
    data = object_value(body, location)
    issues = Issues()
    values = {
        "name": issues.check(lambda: member(data, "name", name_value, location, nullable=True, optional=True)),
        "position": issues.check(lambda: member(
            data, "position", lambda value, at: integer_value(value, 0, None, at), location,
            nullable=True, optional=True,
        )),
        "is_required": issues.check(lambda: member(data, "is_required", boolean_value, location, optional=True)),
        "is_sortable": issues.check(lambda: member(data, "is_sortable", boolean_value, location, optional=True)),
        "reuse_deleted_ids": issues.check(
            lambda: member(data, "reuse_deleted_ids", boolean_value, location, optional=True)
        ),
    }
    if strict:
        issues.reject_unknown(data, UPDATE_KEYS, location)
    present = {key: value for key, value in values.items() if value is not UNDEFINED}
    issues.raise_any(present)
    return present


def require_field(tx: Transaction, inventory_id: str, field_id: str) -> Field:
    """Return an active field of an active inventory.

    Raises:
        DomainError: ``inventory_not_found`` or ``inventory_field_not_found``.
    """
    require_inventory(tx, inventory_id)
    field = tx.fields.get(inventory_id, field_id)
    if field is None:
        raise DomainError("inventory_field_not_found", "Inventory field not found.")
    return field


def create_field(tx: Transaction, inventory_id: str, data: FieldCreate) -> Field:
    """Append a field after the last active position, with its initial options.

    New ID fields number the existing rows in creation order and advance
    their revisions.

    Raises:
        DomainError: Missing inventory or exhausted positions.
    """
    require_inventory(tx, inventory_id)
    position = tx.fields.next_position(inventory_id)
    if position > MAX_SAFE_INTEGER:
        raise DomainError(
            "invalid_inventory_field_configuration", "The inventory field order has no remaining positions."
        )
    stamp = timestamp()
    field = Field(
        id=new_id(), inventory_id=inventory_id, name=data["name"], field_type=data["field_type"],
        max_length=data["max_length"], is_required=data["is_required"], is_sortable=data["is_sortable"],
        reuse_deleted_ids=data["reuse_deleted_ids"], last_assigned_id=0, position=position,
        created_at=stamp, updated_at=stamp,
    )
    tx.fields.create(field)
    for index, option in enumerate(data["options"]):
        tx.options.create(Option(new_id(), field.id, option["name"], index, stamp, stamp))
    if field.field_type == "id":
        _backfill_ids(tx, inventory_id, field.id)
    return tx.fields.get(inventory_id, field.id)


def _backfill_ids(tx: Transaction, inventory_id: str, field_id: str) -> None:
    """Number existing rows 1, 2, … by creation time and invalidate their open snapshots."""
    stamp = timestamp()
    item_ids = tx.items.ids_by_creation(inventory_id)
    for number, item_id in enumerate(item_ids, start=1):
        tx.items.add_value(item_id, field_id, number, stamp)
    tx.fields.set_last_assigned_id(field_id, len(item_ids), stamp)
    tx.items.advance_all_revisions(inventory_id, stamp)


def update_field(tx: Transaction, inventory_id: str, field_id: str, data: FieldUpdate) -> Field:
    """Apply changed field attributes; the adapter advances the configuration revision.

    Raises:
        DomainError: Missing field, or number reuse on a non-ID field.
    """
    field = require_field(tx, inventory_id, field_id)
    if "reuse_deleted_ids" in data and field.field_type != "id":
        raise DomainError("invalid_inventory_field_configuration", "Only ID fields can configure number reuse.")
    changes = {
        key: data[key] for key in ("name", "position", "is_required", "is_sortable", "reuse_deleted_ids")
        if data.get(key) is not None and data[key] != getattr(field, key)
    }
    if not changes:
        return field
    return tx.fields.update(inventory_id, field_id, changes, timestamp())
