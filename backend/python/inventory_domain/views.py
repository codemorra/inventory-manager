"""Saved table views, ported from ``backend/src/views``.

A view is presentation only: it has its own revision, starting at 0 before
the first save, and never changes configuration or row revisions. Stored and
submitted views are normalized against the active fields on every read and
write.
"""

from typing import TypedDict

from .errors import DomainError, InputError, Issue
from .inventories import require_inventory
from .json_values import MAX_SAFE_INTEGER, JSONValue
from .ports import Transaction
from .records import Field, ViewPreference
from .validation import (
    Location, array_value, boolean_value, enum_value, integer_value, record_value,
    string_value, strict_object,
)

MINIMUM_COLUMN_WIDTH = 48
MAXIMUM_COLUMN_WIDTH = 32768
DIRECTIONS = ("ascending", "descending")


class ViewUpdate(TypedDict):
    expected_revision: int
    preferences: dict[str, JSONValue]


def _identifier(value: object, location: Location) -> str:
    return string_value(value, location, min_length=1)


def _version(value: object, location: Location) -> int:
    if value != 1 or isinstance(value, bool):
        raise InputError([Issue(location, "invalid_value", "Invalid input: expected 1", aborts=True)])
    return 1


def _sort(value: object, location: Location) -> dict | None:
    if value is None:
        return None
    return strict_object(value, {
        "fieldId": _identifier,
        "direction": lambda entry, at: enum_value(entry, DIRECTIONS, at),
    }, location)


def _width(value: object, location: Location) -> int:
    return integer_value(value, MINIMUM_COLUMN_WIDTH, MAXIMUM_COLUMN_WIDTH, location, coerce=False)


def _preferences(value: object, location: Location) -> dict:
    return strict_object(value, {
        "version": _version,
        "sort": _sort,
        "hiddenFieldIds": lambda entry, at: array_value(entry, _identifier, at),
        "wrapText": boolean_value,
        "attachmentPreviews": boolean_value,
        "columnWidths": lambda entry, at: record_value(entry, _identifier, _width, at),
    }, location)


def parse_view_preferences(value: object) -> dict:
    """Validate a complete stored view document like ``viewPreferencesSchema``.

    Raises:
        InputError: Invalid or unknown members.
    """
    return _preferences(value, ())


def parse_view_update(body: object) -> ViewUpdate:
    """Validate a revision-checked view replacement like ``viewUpdateSchema``.

    Raises:
        InputError: Invalid or unknown members.
    """
    return strict_object(body, {
        "expected_revision": lambda value, at: integer_value(value, 0, MAX_SAFE_INTEGER, at, coerce=False),
        "preferences": _preferences,
    })


def normalize_view(stored: object, fields: list[Field]) -> dict[str, JSONValue]:
    """Complete a stored or submitted view and drop references to inactive fields.

    Unknown versions start from defaults. At least one column stays visible,
    sorting requires a visible sortable field, and widths outside the allowed
    range are removed; a missing width means automatic width.
    """
    saved = stored if isinstance(stored, dict) and _is_one(stored.get("version")) else {}
    ids = [field.id for field in fields]
    hidden_input = saved.get("hiddenFieldIds")
    hidden = list(dict.fromkeys(
        entry for entry in hidden_input if isinstance(entry, str) and entry in ids
    )) if isinstance(hidden_input, list) else []
    if fields and len(hidden) == len(fields):
        hidden = [entry for entry in hidden if entry != ids[0]]
    sort = saved.get("sort")
    valid_sort = (
        isinstance(sort, dict)
        and sort.get("direction") in DIRECTIONS
        and any(field.id == sort.get("fieldId") and field.is_sortable for field in fields)
        and sort.get("fieldId") not in hidden
    )
    widths = saved.get("columnWidths")
    wrap = saved.get("wrapText")
    return {
        "version": 1,
        "sort": {"fieldId": sort["fieldId"], "direction": sort["direction"]} if valid_sort else None,
        "hiddenFieldIds": hidden,
        "wrapText": wrap if isinstance(wrap, bool) else True,
        "attachmentPreviews": saved.get("attachmentPreviews") is True,
        "columnWidths": {
            key: width for key, width in widths.items()
            if key in ids and _is_number(width) and float(width).is_integer()
            and MINIMUM_COLUMN_WIDTH <= width <= MAXIMUM_COLUMN_WIDTH
        } if isinstance(widths, dict) else {},
    }


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_one(value: object) -> bool:
    return _is_number(value) and value == 1


def read_view(tx: Transaction, inventory_id: str) -> ViewPreference:
    """Return the normalized view of an active inventory; revision 0 if never saved.

    Raises:
        DomainError: ``inventory_not_found``.
    """
    require_inventory(tx, inventory_id)
    stored = tx.views.get(inventory_id)
    return ViewPreference(
        inventory_id,
        0 if stored is None else stored.revision,
        normalize_view(None if stored is None else stored.preferences, tx.fields.list(inventory_id)),
    )


def list_views(tx: Transaction) -> list[ViewPreference]:
    """Return the normalized saved views of all active inventories."""
    return [read_view(tx, inventory_id) for inventory_id in tx.views.saved_inventory_ids()]


def update_view(tx: Transaction, inventory_id: str, data: ViewUpdate) -> ViewPreference:
    """Replace the view if its revision still matches.

    Raises:
        DomainError: Missing inventory, or a stale or exhausted revision
            (``inventory_view_conflict``).
    """
    current = read_view(tx, inventory_id)
    if current.revision != data["expected_revision"] or current.revision >= MAX_SAFE_INTEGER:
        raise _conflict()
    preferences = normalize_view(data["preferences"], tx.fields.list(inventory_id))
    if current.revision == 0:
        if not tx.views.create(inventory_id, preferences):
            raise _conflict()
    else:
        tx.views.replace(inventory_id, current.revision + 1, preferences)
    return read_view(tx, inventory_id)


def _conflict() -> DomainError:
    return DomainError("inventory_view_conflict", "The inventory view has changed. Reload it before saving again.")
