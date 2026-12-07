"""Row reads, single-row writes and atomic table saves."""

from typing import Annotated, Any, TypedDict

from pydantic import BaseModel, ConfigDict, Field as Constraint, StrictInt, ValidationError, model_validator

from .cells import CellInput, invalid_value, validate_values
from .errors import DomainError, Issue
from .identity import new_id, timestamp
from .inventories import require_inventory
from .json_values import MAX_SAFE_INTEGER
from .ports import Transaction
from .records import Field, Item
from .validation import (
    Issues, Location, array_value, integer_value, member, object_value, pydantic_issues, string_value,
)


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


def row_conflict() -> DomainError:
    """Build the stable stale-row error used by the table editor."""
    return DomainError("inventory_item_conflict", "The inventory item has changed. Reload it before saving.")


def list_items(tx: Transaction, inventory_id: str) -> list[Item]:
    """Return the rows of an active inventory in manual order."""
    require_inventory(tx, inventory_id)
    return tx.items.list(inventory_id)


def _cell(value: object, location: Location) -> CellInput:
    """Validate one ``{"field_id", "value"}`` entry; unknown members are ignored."""
    data = object_value(value, location)
    issues = Issues()
    field_id = issues.check(lambda: member(data, "field_id", string_value, location))
    if "value" not in data:
        issues.items.append(Issue((*location, "value"), "value_error", "Field value is required."))
    issues.raise_any(CellInput(field_id, data.get("value")))
    return CellInput(field_id, data["value"])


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
            replace_cells(tx, inventory_id, edit.item_id, _inputs(edit.values), definitions)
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
        replace_cells(tx, inventory_id, item_id, _inputs(row.values), definitions)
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


def _inputs(cells: list[Cell]) -> list[CellInput]:
    return [CellInput(cell.field_id, cell.value) for cell in cells]


def claim_revision(tx: Transaction, inventory_id: str, item_id: str, expected: int) -> None:
    """Advance a matching row revision while respecting the JavaScript integer bound."""
    if not tx.items.advance_revision(inventory_id, item_id, expected, MAX_SAFE_INTEGER, timestamp()):
        raise row_conflict()
