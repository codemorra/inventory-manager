"""Cell values of all field types, ported from ``items/validation.ts``.

Every rule violation raises the same ``invalid_inventory_item_value`` error,
as in the reference. Values are checked only when they are submitted; stored
historical values stay readable and unchanged until a client replaces them.
"""

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .errors import DomainError
from .json_values import MAX_SAFE_INTEGER, JSONValue
from .records import Field
from .temporal import valid_temporal
from .urls import is_web_address
from .validation import JS_TRIM_EDGES


@dataclass(frozen=True, slots=True)
class CellInput:
    """One submitted cell of a complete row replacement."""

    field_id: str
    value: JSONValue


def invalid_value(message: str = "Inventory item values are invalid.") -> DomainError:
    """Build the stable error for an invalid edit or file claim."""
    return DomainError("invalid_inventory_item_value", message)


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _blank(value: object) -> bool:
    return (
        value is None
        or (isinstance(value, str) and not JS_TRIM_EDGES.sub("", value))
        or (isinstance(value, list) and not value)
    )


def _url_value(value: object) -> bool:
    """Match ``urlValueSchema``: ``{"url": …, "label"?: …}`` without other members."""
    return (
        isinstance(value, dict)
        and value.keys() <= {"url", "label"}
        and isinstance(value.get("url"), str)
        and is_web_address(value["url"])
        and isinstance(value.get("label", ""), str)
    )


def _valid(field: Field, value: object) -> bool:
    options = {option.id for option in field.options}
    match field.field_type:
        case "text":
            return isinstance(value, str) and len(value) <= (field.max_length or 255)
        case "number":
            return _number(value)
        case "boolean" | "checkbox":
            return isinstance(value, bool)
        case "duration":
            return _number(value) and float(value).is_integer() and 0 <= value <= MAX_SAFE_INTEGER
        case "url":
            return _url_value(value)
        case "date" | "time" | "datetime":
            return isinstance(value, str) and valid_temporal(field.field_type, value)
        case "select":
            return isinstance(value, str) and value in options
        case "multiselect":
            return (
                isinstance(value, list) and bool(value)
                and all(isinstance(entry, str) and entry in options for entry in value)
            )
        case "attachment":
            return (
                isinstance(value, list) and bool(value)
                and all(isinstance(entry, str) and entry for entry in value)
                and len(set(value)) == len(value)
            )
        # Automatic numbers cannot be supplied, cleared or overwritten by clients.
        case _:
            return False


def validate_values(cells: Sequence[CellInput], fields: Iterable[Field]) -> None:
    """Check a complete replacement of a row's editable values.

    Unknown or repeated fields are rejected first, then missing required
    values, then each value against its field type. Select and multiselect
    values must name active options of their field.

    Raises:
        DomainError: ``invalid_inventory_item_value``.
    """
    definitions = {field.id: field for field in fields}
    seen: set[str] = set()
    for cell in cells:
        if cell.field_id in seen or cell.field_id not in definitions:
            raise invalid_value()
        seen.add(cell.field_id)
    submitted = {cell.field_id: cell.value for cell in cells}
    for field in definitions.values():
        if field.is_required and field.field_type != "id" and _blank(submitted.get(field.id)):
            raise invalid_value()
    for cell in cells:
        if not _valid(definitions[cell.field_id], cell.value):
            raise invalid_value()
