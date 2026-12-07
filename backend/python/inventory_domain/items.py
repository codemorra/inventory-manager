"""Row reads, single-row writes and atomic table saves."""

from typing import NotRequired, TypedDict

from .cells import CellInput, invalid_value, validate_values
from .errors import DomainError, Issue
from .identity import new_id, timestamp
from .inventories import require_inventory
from .json_values import MAX_SAFE_INTEGER
from .ports import Transaction
from .records import Field, Item
from .validation import (
    UNDEFINED, Issues, Location, array_value, integer_value, member, object_value, strict_object, string_value,
    union_value,
)


def list_items(tx: Transaction, inventory_id: str) -> list[Item]:
    """Return the rows of an active inventory in manual order."""
    require_inventory(tx, inventory_id)
    return tx.items.list(inventory_id)


def _cell(value: object, location: Location, *, strict: bool = False) -> CellInput:
    """Validate one ``{"field_id", "value"}`` entry; unknown members are ignored unless ``strict``."""
    data = object_value(value, location)
    issues = Issues()
    field_id = issues.check(lambda: member(data, "field_id", string_value, location))
    if "value" not in data:
        issues.items.append(Issue((*location, "value"), "value_error", "Field value is required."))
    if strict:
        issues.reject_unknown(data, ("field_id", "value"), location)
    issues.raise_any(CellInput(field_id, data.get("value")))
    return CellInput(field_id, data["value"])


def _strict_cells(value: object, location: Location) -> list[CellInput]:
    return array_value(value, lambda entry, at: _cell(entry, at, strict=True), location)


def _revision(value: object, location: Location) -> int:
    return integer_value(value, 1, MAX_SAFE_INTEGER, location, coerce=False)


def _row_id(value: object, location: Location) -> str:
    return string_value(value, location, min_length=1)


class RowEdit(TypedDict):
    item_id: str
    expected_revision: int
    values: list[CellInput]


class NewRow(TypedDict):
    values: list[CellInput]


class Batch(TypedDict):
    """A table draft; ``order`` entries hold ``item_id`` and ``expected_revision`` or ``new_item_index``."""

    expected_configuration_revision: int
    items: list[RowEdit]
    new_items: NotRequired[list[NewRow]]
    order: NotRequired[list[dict[str, str | int]]]


def _order_entry(value: object, location: Location) -> dict[str, str | int]:
    return union_value(value, (
        lambda entry, at: strict_object(entry, {"item_id": _row_id, "expected_revision": _revision}, at),
        lambda entry, at: strict_object(entry, {
            "new_item_index": lambda index, place: integer_value(index, 0, MAX_SAFE_INTEGER, place, coerce=False),
        }, at),
    ), location)


def parse_batch(body: object) -> Batch:
    """Validate a table draft like ``itemBatchUpdateSchema``.

    Besides the members, a draft must change, add or reorder rows, replace
    each row at most once, list each row once in ``order`` and reference
    every new row there if it references any.

    Raises:
        InputError: Invalid members or an inconsistent draft.
    """
    data = object_value(body)
    issues = Issues()
    batch = {
        "expected_configuration_revision": issues.check(
            lambda: member(data, "expected_configuration_revision", _revision)
        ),
        "items": issues.check(lambda: member(data, "items", lambda value, at: array_value(
            value, lambda entry, place: strict_object(
                entry, {"item_id": _row_id, "expected_revision": _revision, "values": _strict_cells}, place
            ), at,
        ))),
        "new_items": issues.check(lambda: member(data, "new_items", lambda value, at: array_value(
            value, lambda entry, place: strict_object(entry, {"values": _strict_cells}, place), at, minimum=1,
        ), optional=True)),
        "order": issues.check(lambda: member(
            data, "order", lambda value, at: array_value(value, _order_entry, at, minimum=1), optional=True
        )),
    }
    issues.reject_unknown(data, batch)
    if not issues.aborted:
        issues.items.extend(_batch_rules(batch))
    issues.raise_any()
    return {key: value for key, value in batch.items() if value is not UNDEFINED}


def _batch_rules(batch: dict) -> list[Issue]:
    """Report the draft rules that the TypeScript schema checks in ``superRefine``."""
    issues = []
    order = batch["order"]
    new_count = 0 if batch["new_items"] is UNDEFINED else len(batch["new_items"])
    if not batch["items"] and order is UNDEFINED and not new_count:
        issues.append(Issue(("items",), "value_error", "Provide changed items, new rows, or a complete row order."))
    if order is not UNDEFINED:
        keys = {f"item:{row['item_id']}" if "item_id" in row else f"new:{row['new_item_index']}" for row in order}
        if len(keys) != len(order):
            issues.append(Issue(("order",), "value_error", "Row order must contain unique item IDs."))
        new_rows = [row["new_item_index"] for row in order if "new_item_index" in row]
        if new_rows and (len(new_rows) != new_count or any(index >= new_count for index in new_rows)):
            issues.append(Issue(
                ("order",), "value_error", "Include every new row exactly once using its new_items index."
            ))
    seen: set[str] = set()
    for index, item in enumerate(batch["items"]):
        if item["item_id"] in seen:
            issues.append(Issue(("items", index, "item_id"), "value_error", "An item can only be replaced once per save."))
        seen.add(item["item_id"])
    return issues


def _cells(data: dict, issues: Issues) -> list[CellInput] | None:
    return issues.check(lambda: member(
        data, "values", lambda value, at: array_value(value, _cell, at, maximum=MAX_SAFE_INTEGER), default=[]
    ))


def parse_item_create(body: object) -> list[CellInput]:
    """Validate the values of a new row like ``itemInputSchema``.

    Raises:
        InputError: Invalid members, reported together.
    """
    data = object_value(body)
    issues = Issues()
    cells = _cells(data, issues)
    issues.raise_any()
    return cells


class ItemUpdate(TypedDict):
    values: list[CellInput]
    expected_revision: int


def parse_item_update(body: object) -> ItemUpdate:
    """Validate a complete row replacement with the revision it was based on.

    The revision must be a JSON integer; strings and booleans are not coerced.

    Raises:
        InputError: Invalid members, reported together.
    """
    data = object_value(body)
    issues = Issues()
    values = {
        "values": _cells(data, issues),
        "expected_revision": issues.check(lambda: member(
            data, "expected_revision",
            lambda value, at: integer_value(value, 1, MAX_SAFE_INTEGER, at, coerce=False),
        )),
    }
    issues.raise_any()
    return values


def parse_item_revision(body: object) -> int:
    """Validate the ``expected_revision`` of a row deletion like ``itemRevisionSchema``.

    Raises:
        InputError: A missing body or an invalid revision.
    """
    return member(object_value(body), "expected_revision", _revision)


def read_item(tx: Transaction, inventory_id: str, item_id: str) -> Item:
    """Return an active row of an active inventory.

    Raises:
        DomainError: ``inventory_not_found`` or ``inventory_item_not_found``.
    """
    require_inventory(tx, inventory_id)
    item = tx.items.get(inventory_id, item_id)
    if item is None:
        raise DomainError("inventory_item_not_found", "Inventory item not found.")
    return item


def create_item(tx: Transaction, inventory_id: str, cells: list[CellInput]) -> Item:
    """Insert a row before the first active row, with its values, files and automatic IDs.

    Raises:
        DomainError: Missing inventory, invalid values or files, or exhausted IDs.
    """
    require_inventory(tx, inventory_id)
    fields = tx.fields.list(inventory_id)
    definitions = {field.id: field for field in fields}
    item_id, stamp = new_id(), timestamp()
    tx.items.create(inventory_id, item_id, stamp, first=True)
    replace_cells(tx, inventory_id, item_id, cells, definitions)
    automatic = [field for field in fields if field.field_type == "id"]
    allocate_ids(tx, item_id, automatic, {field.id: field.last_assigned_id for field in automatic}, stamp)
    return tx.items.get(inventory_id, item_id)


def update_item(tx: Transaction, inventory_id: str, item_id: str, data: ItemUpdate) -> Item:
    """Replace a row's editable values if its revision still matches; automatic IDs are kept.

    Raises:
        DomainError: Missing inventory or row, a stale revision
            (``inventory_item_conflict``) or invalid values or files.
    """
    read_item(tx, inventory_id, item_id)
    claim_revision(tx, inventory_id, item_id, data["expected_revision"])
    definitions = {field.id: field for field in tx.fields.list(inventory_id)}
    replace_cells(tx, inventory_id, item_id, data["values"], definitions)
    return tx.items.get(inventory_id, item_id)


def delete_item(tx: Transaction, inventory_id: str, item_id: str, expected_revision: int) -> None:
    """Delete a row with its cells and files unless it changed since it was read.

    Raises:
        DomainError: Missing inventory or row, or a stale or exhausted revision
            (``inventory_item_conflict``).
    """
    read_item(tx, inventory_id, item_id)
    claim_revision(
        tx, inventory_id, item_id, expected_revision, "The inventory item has changed. Reload it before deleting."
    )
    deleted_at = timestamp()
    tx.items.tombstone(inventory_id, item_id, deleted_at)
    tx.items.clear_values(item_id, deleted_at, ())
    tx.attachments.remove_for_item(item_id, deleted_at)


def replace_cells(
    tx: Transaction, inventory_id: str, item_id: str, cells: list[CellInput], definitions: dict[str, Field]
) -> None:
    """Validate, claim files and replace editable values; automatic IDs are kept."""
    validate_values(cells, definitions.values())
    stamp = timestamp()
    retained = set()
    for cell in cells:
        if definitions[cell.field_id].field_type != "attachment":
            continue
        for file_id in cell.value:
            if not tx.attachments.claim(inventory_id, cell.field_id, item_id, file_id, stamp):
                raise invalid_value("Attachment is unavailable or does not belong to this cell.")
            retained.add(file_id)
    tx.attachments.remove(
        [file_id for file_id in tx.attachments.claimed_by(item_id) if file_id not in retained], stamp
    )
    automatic = [field.id for field in definitions.values() if field.field_type == "id"]
    tx.items.clear_values(item_id, stamp, automatic)
    for cell in cells:
        tx.items.add_value(item_id, cell.field_id, cell.value, stamp)


def next_number(assigned: list[int] | None, high_water: int) -> int:
    """Choose the next automatic ID.

    Args:
        assigned: Ascending numbers in use if deleted numbers may be reused,
            otherwise ``None``.
        high_water: The largest number ever assigned in the field.

    Returns:
        The smallest free positive number when reusing, else ``high_water + 1``.

    Raises:
        DomainError: ``automatic_id_exhausted`` beyond the safe integer range.
    """
    number = high_water + 1
    if assigned is not None:
        number = 1
        for value in assigned:
            if value == number:
                number += 1
            elif value > number:
                break
    if not 1 <= number <= MAX_SAFE_INTEGER:
        raise DomainError("automatic_id_exhausted", "No safe automatic ID number is available.")
    return number


def allocate_ids(
    tx: Transaction, item_id: str, automatic: list[Field], high_water: dict[str, int], stamp: str
) -> None:
    """Assign one number per ID field and advance the tracked high-water marks."""
    for field in automatic:
        reused = list(tx.items.assigned_numbers(field.id)) if field.reuse_deleted_ids else None
        number = next_number(reused, high_water[field.id])
        tx.items.add_value(item_id, field.id, number, stamp)
        if number > high_water[field.id]:
            high_water[field.id] = number
            tx.fields.set_last_assigned_id(field.id, number)


def save_table(tx: Transaction, inventory_id: str, batch: Batch) -> list[Item]:
    """Save replacements, creations and manual order against one original snapshot.

    Requires a write transaction. Any error discards the complete draft,
    including claims, automatic numbers and revisions. Errors of replaced rows
    carry the row's ID.

    Returns:
        The changed or moved rows followed by the created rows.

    Raises:
        DomainError: Missing inventory or row, stale revisions, or invalid values.
    """
    if require_inventory(tx, inventory_id).configuration_revision != batch["expected_configuration_revision"]:
        raise DomainError(
            "inventory_configuration_conflict",
            "The inventory configuration has changed. Reload it before saving.",
        )
    order = batch.get("order")
    current = tx.items.revisions(inventory_id)
    if order and current != {row["item_id"]: row["expected_revision"] for row in order if "item_id" in row}:
        raise DomainError(
            "inventory_item_conflict", "The inventory rows have changed. Reload before saving their order."
        )
    definitions = {field.id: field for field in tx.fields.list(inventory_id)}
    saved = []
    for edit in batch["items"]:
        try:
            if edit["item_id"] not in current:
                raise DomainError("inventory_item_not_found", "Inventory item not found.")
            claim_revision(tx, inventory_id, edit["item_id"], edit["expected_revision"])
            replace_cells(tx, inventory_id, edit["item_id"], edit["values"], definitions)
        except DomainError as error:
            error.item_id = edit["item_id"]
            raise
        saved.append(edit["item_id"])

    automatic = [field for field in definitions.values() if field.field_type == "id"]
    high_water = {field.id: field.last_assigned_id for field in automatic}
    created = []
    for row in batch.get("new_items", []):
        item_id, stamp = new_id(), timestamp()
        tx.items.create(inventory_id, item_id, stamp)
        replace_cells(tx, inventory_id, item_id, row["values"], definitions)
        allocate_ids(tx, item_id, automatic, high_water, stamp)
        created.append(item_id)

    if order:
        ordered_ids = []
        for entry in order:
            if "new_item_index" in entry:
                ordered_ids.append(created[entry["new_item_index"]])
                continue
            if entry["item_id"] not in saved:
                claim_revision(
                    tx, inventory_id, entry["item_id"], entry["expected_revision"],
                    "The inventory item has changed. Reload before saving.",
                )
                saved.append(entry["item_id"])
            ordered_ids.append(entry["item_id"])
        if not any("new_item_index" in entry for entry in order):
            ordered_ids.extend(created)
        tx.items.reorder(ordered_ids, timestamp())
    return [tx.items.get(inventory_id, item_id) for item_id in saved + created]


def claim_revision(
    tx: Transaction, inventory_id: str, item_id: str, expected: int,
    message: str = "The inventory item has changed. Reload it before saving.",
) -> None:
    """Advance a matching row revision while respecting the JavaScript integer bound.

    Raises:
        DomainError: ``inventory_item_conflict`` with ``message``.
    """
    if not tx.items.advance_revision(inventory_id, item_id, expected, MAX_SAFE_INTEGER, timestamp()):
        raise DomainError("inventory_item_conflict", message)
