"""Atomic table edits for the bounded Local compatibility qualification."""

import sys
from typing import Annotated, Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator
from sqlalchemy.engine import Connection

from .persistence import (
    LocalError, fields, insert_value, inventory, item_response, item_rows, now,
)


MAX_SAFE_INTEGER = 2**53 - 1
Revision = Annotated[StrictInt, Field(ge=1, le=MAX_SAFE_INTEGER)]
RowId = Annotated[str, Field(min_length=1)]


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
    new_item_index: Annotated[StrictInt, Field(ge=0, le=MAX_SAFE_INTEGER)]


class Batch(BatchInput):
    """Match the table draft contract shared with the existing frontend service."""

    expected_configuration_revision: Revision
    items: list[Edit]
    new_items: Annotated[list[NewRow], Field(min_length=1)] | None = None
    order: Annotated[list[ExistingRef | NewRef], Field(min_length=1)] | None = None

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


def invalid_value(message: str = "Inventory item values are invalid.") -> LocalError:
    """Build the stable error for an invalid edit or file claim."""
    return LocalError(422, "invalid_inventory_item_value", message)


def row_conflict() -> LocalError:
    """Build the stable stale-row error used by the table editor."""
    return LocalError(409, "inventory_item_conflict", "The inventory item has changed. Reload it before saving.")


def validate_cells(cells: list[Cell], definitions: dict[str, dict]) -> None:
    """Check the qualified field types and enforce full replacement semantics.

    A draft for any unqualified field type is rejected as a whole; saved values
    for those types can still be read from a legacy database.
    """
    submitted = {cell.field_id: cell.value for cell in cells}
    if len(cells) != len(submitted) or not submitted.keys() <= definitions.keys():
        raise invalid_value()
    for field in definitions.values():
        value = submitted.get(field["id"])
        if field["field_type"] == "id":
            continue
        if field["field_type"] not in {"text", "number", "select", "attachment"}:
            raise invalid_value("This field type is outside the Local qualification.")
        if field["is_required"] and (
            value is None or value == [] or (isinstance(value, str) and not value.strip())
        ):
            raise invalid_value()
    for field_id, value in submitted.items():
        field = definitions[field_id]
        match field["field_type"]:
            case "text":
                valid = isinstance(value, str) and len(value) <= (field["max_length"] or 255)
            case "number":
                valid = type(value) in (int, float) and abs(value) <= sys.float_info.max
            case "select":
                valid = isinstance(value, str) and any(value == option["id"] for option in field["options"])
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
    db: Connection, inventory_id: str, item_id: str, cells: list[Cell], definitions: dict[str, dict]
) -> None:
    """Claim files and replace editable values in the caller's table transaction."""
    validate_cells(cells, definitions)
    stamp = now()
    retained = set()
    for cell in cells:
        if definitions[cell.field_id]["field_type"] != "attachment":
            continue
        for file_id in cell.value:
            claimed = db.exec_driver_sql(
                """UPDATE inventory_attachments SET item_id = ?
                WHERE id = ? AND inventory_id = ? AND field_id = ?
                AND deleted_at IS NULL AND storage_purged = 0 AND (item_id IS NULL OR item_id = ?)""",
                (item_id, file_id, inventory_id, cell.field_id, item_id),
            )
            if claimed.rowcount != 1:
                raise invalid_value("Attachment is unavailable or does not belong to this cell.")
            retained.add(file_id)
    for (file_id,) in db.exec_driver_sql(
        "SELECT id FROM inventory_attachments WHERE item_id = ? AND deleted_at IS NULL", (item_id,)
    ).all():
        if file_id not in retained:
            db.exec_driver_sql(
                """UPDATE inventory_attachments SET filename = '', media_type = '', byte_size = 0,
                sha256 = NULL, updated_at = ?, deleted_at = ? WHERE id = ?""",
                (stamp, stamp, file_id),
            )
    db.exec_driver_sql(
        """UPDATE inventory_item_values SET value = NULL, updated_at = ?, deleted_at = ?
        WHERE item_id = ? AND deleted_at IS NULL AND field_id NOT IN
        (SELECT id FROM inventory_fields WHERE inventory_id = ?
         AND field_type = 'id' AND deleted_at IS NULL)""",
        (stamp, stamp, item_id, inventory_id),
    )
    for cell in cells:
        insert_value(db, item_id, cell.field_id, cell.value, stamp)


def allocate_ids(db: Connection, item_id: str, inventory_id: str, stamp: str) -> None:
    """Assign one automatic number per active ID field and retain its high-water mark."""
    for field_id, high_water, reuse in db.exec_driver_sql(
        """SELECT id, last_assigned_id, reuse_deleted_ids FROM inventory_fields
        WHERE inventory_id = ? AND field_type = 'id' AND deleted_at IS NULL ORDER BY position, id""",
        (inventory_id,),
    ):
        number = high_water + 1
        if reuse:
            number = 1
            occupied = db.exec_driver_sql(
                """SELECT CAST(value AS INTEGER) FROM inventory_item_values v
                JOIN inventory_items i ON i.id = v.item_id WHERE v.field_id = ?
                AND v.deleted_at IS NULL AND i.deleted_at IS NULL
                AND json_type(v.value) = 'integer' ORDER BY CAST(value AS INTEGER)""",
                (field_id,),
            )
            for (value,) in occupied:
                if value == number:
                    number += 1
                elif value > number:
                    break
        if not 1 <= number <= MAX_SAFE_INTEGER:
            raise LocalError(422, "automatic_id_exhausted", "No safe automatic ID number is available.")
        insert_value(db, item_id, field_id, number, stamp)
        if number > high_water:
            db.exec_driver_sql("UPDATE inventory_fields SET last_assigned_id = ? WHERE id = ?", (number, field_id))


def apply_batch(db: Connection, inventory_id: str, batch: Batch) -> list[dict]:
    """Save replacements, creations and manual order against one original snapshot.

    The caller owns an immediate write transaction. Any LocalError rolls back
    the complete draft, including claims, automatic numbers and revisions.
    """
    if inventory(db, inventory_id)["configuration_revision"] != batch.expected_configuration_revision:
        raise LocalError(
            409, "inventory_configuration_conflict",
            "The inventory configuration has changed. Reload it before saving.",
        )
    current = {row["id"]: row["revision"] for row in item_rows(db, inventory_id)}
    if batch.order and current != {
        row.item_id: row.expected_revision for row in batch.order if isinstance(row, ExistingRef)
    }:
        raise LocalError(
            409, "inventory_item_conflict",
            "The inventory rows have changed. Reload before saving their order.",
        )
    definitions = {field["id"]: field for field in fields(db, inventory_id)}
    saved = []
    for edit in batch.items:
        try:
            if edit.item_id not in current:
                raise LocalError(404, "inventory_item_not_found", "Inventory item not found.")
            claim_revision(db, inventory_id, edit.item_id, edit.expected_revision)
            replace_cells(db, inventory_id, edit.item_id, edit.values, definitions)
        except LocalError as error:
            error.detail["item_id"] = edit.item_id
            raise
        saved.append(edit.item_id)

    created = []
    for row in batch.new_items or []:
        item_id, stamp = str(uuid4()), now()
        db.exec_driver_sql(
            """INSERT INTO inventory_items (id, inventory_id, created_at, updated_at, position)
            VALUES (?, ?, ?, ?, (SELECT COALESCE(MAX(position), -1) + 1 FROM inventory_items
            WHERE inventory_id = ? AND deleted_at IS NULL))""",
            (item_id, inventory_id, stamp, stamp, inventory_id),
        )
        replace_cells(db, inventory_id, item_id, row.values, definitions)
        allocate_ids(db, item_id, inventory_id, stamp)
        created.append(item_id)

    if batch.order:
        ordered_ids = []
        for entry in batch.order:
            if isinstance(entry, NewRef):
                ordered_ids.append(created[entry.new_item_index])
                continue
            if entry.item_id not in saved:
                claim_revision(db, inventory_id, entry.item_id, entry.expected_revision)
                saved.append(entry.item_id)
            ordered_ids.append(entry.item_id)
        if not any(isinstance(entry, NewRef) for entry in batch.order):
            ordered_ids.extend(created)
        db.exec_driver_sql(
            "UPDATE inventory_items SET position = ? WHERE id = ?",
            list(enumerate(ordered_ids)),
        )
    rows = {row["id"]: row for row in item_rows(db, inventory_id)}
    return [item_response(db, rows[item_id]) for item_id in saved + created]


def claim_revision(db: Connection, inventory_id: str, item_id: str, expected: int) -> None:
    """Advance a matching row revision while respecting the JavaScript integer bound."""
    changed = db.exec_driver_sql(
        """UPDATE inventory_items SET revision = revision + 1 WHERE inventory_id = ? AND id = ?
        AND revision = ? AND revision < ? AND deleted_at IS NULL""",
        (inventory_id, item_id, expected, MAX_SAFE_INTEGER),
    )
    if changed.rowcount != 1:
        raise row_conflict()
