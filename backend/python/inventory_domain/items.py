"""Row reads and atomic table saves.

The table save covers the qualified field types text, number, select,
attachment and automatic IDs; drafts touching other field types are rejected
as a whole while their saved values remain readable.
"""

import sys
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field as Constraint, StrictInt, ValidationError, model_validator

from .errors import DomainError
from .identity import new_id, timestamp
from .inventories import require_inventory
from .json_values import MAX_SAFE_INTEGER
from .ports import Transaction
from .records import Field, Item
from .validation import pydantic_issues


Revision = Annotated[StrictInt, Constraint(ge=1, le=MAX_SAFE_INTEGER)]
RowId = Annotated[str, Constraint(min_length=1)]


class BatchInput(BaseModel):
    """Use strict request objects for complete replacements and reorder references."""

    model_config = ConfigDict(extra="forbid", strict=True)


class Cell(BatchInput):
    field_id: str
    value: Any


class NewRow(BatchInput):
    values: list[Cell]


class ExistingRef(BatchInput):
    item_id: RowId
    expected_revision: Revision


class Edit(ExistingRef, NewRow):
    pass


class NewRef(BatchInput):
    new_item_index: Annotated[StrictInt, Constraint(ge=0, le=MAX_SAFE_INTEGER)]


class Batch(BatchInput):
    """Match the table draft contract shared with the existing frontend service."""

    expected_configuration_revision: Revision
    items: list[Edit]
    new_items: Annotated[list[NewRow], Constraint(min_length=1)] | None = None
    order: Annotated[list[ExistingRef | NewRef], Constraint(min_length=1)] | None = None

    @model_validator(mode="after")
    def validate_references(self) -> "Batch":
        if any(name in self.model_fields_set and getattr(self, name) is None for name in ("order", "new_items")):
            raise ValueError("Optional row collections must be omitted or nonempty.")
        if not (self.items or self.new_items or self.order):
            raise ValueError("Provide changed items, new rows, or a complete row order.")
        if len({item.item_id for item in self.items}) != len(self.items):
            raise ValueError("An item can only be replaced once per save.")
        order = self.order or []
        keys = [row.item_id if isinstance(row, ExistingRef) else row.new_item_index for row in order]
        if len(set(keys)) != len(keys):
            raise ValueError("Row order must contain unique item IDs.")
        new_rows = {row.new_item_index for row in order if isinstance(row, NewRef)}
        if new_rows and new_rows != set(range(len(self.new_items or []))):
            raise ValueError("Include every new row exactly once using its new_items index.")
        return self


def parse_batch(body: object) -> Batch:
    """Validate a parsed request body as a table draft.

    Raises:
        InputError: The body does not match the draft contract.
    """
    try:
        return Batch.model_validate(body)
    except ValidationError as error:
        raise pydantic_issues(error) from error


def invalid_value(message: str = "Inventory item values are invalid.") -> DomainError:
    """Build the stable error for an invalid edit or file claim."""
    return DomainError("invalid_inventory_item_value", message)


def row_conflict() -> DomainError:
    """Build the stable stale-row error used by the table editor."""
    return DomainError("inventory_item_conflict", "The inventory item has changed. Reload it before saving.")


def list_items(tx: Transaction, inventory_id: str) -> list[Item]:
    """Return the rows of an active inventory in manual order."""
    require_inventory(tx, inventory_id)
    return tx.items.list(inventory_id)


def validate_cells(cells: list[Cell], definitions: dict[str, Field]) -> None:
    """Check the qualified field types and enforce full replacement semantics."""
    submitted = {cell.field_id: cell.value for cell in cells}
    if len(cells) != len(submitted) or not submitted.keys() <= definitions.keys():
        raise invalid_value()
    for field in definitions.values():
        value = submitted.get(field.id)
        if field.field_type == "id":
            continue
        if field.field_type not in {"text", "number", "select", "attachment"}:
            raise invalid_value("This field type is outside the Local qualification.")
        if field.is_required and (
            value is None or value == [] or (isinstance(value, str) and not value.strip())
        ):
            raise invalid_value()
    for field_id, value in submitted.items():
        field = definitions[field_id]
        match field.field_type:
            case "text":
                valid = isinstance(value, str) and len(value) <= (field.max_length or 255)
            case "number":
                valid = type(value) in (int, float) and abs(value) <= sys.float_info.max
            case "select":
                valid = isinstance(value, str) and any(value == option.id for option in field.options)
            case "attachment":
                valid = (
                    isinstance(value, list) and bool(value)
                    and all(isinstance(file_id, str) and file_id for file_id in value)
                    and len(set(value)) == len(value)
                )
            case _:
                valid = False
        if not valid:
            raise invalid_value()


def replace_cells(
    tx: Transaction, inventory_id: str, item_id: str, cells: list[Cell], definitions: dict[str, Field]
) -> None:
    """Claim files and replace editable values; automatic IDs are kept."""
    validate_cells(cells, definitions)
    stamp = timestamp()
    retained = set()
    for cell in cells:
        if definitions[cell.field_id].field_type != "attachment":
            continue
        for file_id in cell.value:
            if not tx.attachments.claim(inventory_id, cell.field_id, item_id, file_id):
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
    including claims, automatic numbers and revisions.

    Returns:
        The changed or moved rows followed by the created rows.

    Raises:
        DomainError: Missing inventory or row, stale revisions, or invalid values.
    """
    if require_inventory(tx, inventory_id).configuration_revision != batch.expected_configuration_revision:
        raise DomainError(
            "inventory_configuration_conflict",
            "The inventory configuration has changed. Reload it before saving.",
        )
    current = tx.items.revisions(inventory_id)
    if batch.order and current != {
        row.item_id: row.expected_revision for row in batch.order if isinstance(row, ExistingRef)
    }:
        raise DomainError(
            "inventory_item_conflict", "The inventory rows have changed. Reload before saving their order."
        )
    definitions = {field.id: field for field in tx.fields.list(inventory_id)}
    saved = []
    for edit in batch.items:
        try:
            if edit.item_id not in current:
                raise DomainError("inventory_item_not_found", "Inventory item not found.")
            claim_revision(tx, inventory_id, edit.item_id, edit.expected_revision)
            replace_cells(tx, inventory_id, edit.item_id, edit.values, definitions)
        except DomainError as error:
            error.item_id = edit.item_id
            raise
        saved.append(edit.item_id)

    automatic = [field for field in definitions.values() if field.field_type == "id"]
    high_water = {field.id: field.last_assigned_id for field in automatic}
    created = []
    for row in batch.new_items or []:
        item_id, stamp = new_id(), timestamp()
        tx.items.create(inventory_id, item_id, stamp)
        replace_cells(tx, inventory_id, item_id, row.values, definitions)
        allocate_ids(tx, item_id, automatic, high_water, stamp)
        created.append(item_id)

    if batch.order:
        ordered_ids = []
        for entry in batch.order:
            if isinstance(entry, NewRef):
                ordered_ids.append(created[entry.new_item_index])
                continue
            if entry.item_id not in saved:
                claim_revision(tx, inventory_id, entry.item_id, entry.expected_revision)
                saved.append(entry.item_id)
            ordered_ids.append(entry.item_id)
        if not any(isinstance(entry, NewRef) for entry in batch.order):
            ordered_ids.extend(created)
        tx.items.reorder(ordered_ids)
    return [tx.items.get(inventory_id, item_id) for item_id in saved + created]


def claim_revision(tx: Transaction, inventory_id: str, item_id: str, expected: int) -> None:
    """Advance a matching row revision while respecting the JavaScript integer bound."""
    if not tx.items.advance_revision(inventory_id, item_id, expected, MAX_SAFE_INTEGER):
        raise row_conflict()
