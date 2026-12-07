"""Atomic configuration drafts of the inventory editor.

Ported from ``inventories/editor-validation.ts`` and ``editor-service.ts``.
"""

from typing import Literal, NotRequired, TypedDict

from .errors import DomainError, InputError, Issue
from .fields import (
    FieldCreate, FieldUpdate, create_field, parse_field_create, parse_field_update, require_field, update_field,
)
from .identity import timestamp
from .inventories import InventoryUpdate, parse_inventory_update, require_inventory, update_inventory
from .json_values import MAX_SAFE_INTEGER
from .options import (
    OptionInput, OptionUpdate, create_option, parse_option, parse_option_update, rename_option, require_option,
)
from .ports import Transaction
from .records import Field, Inventory
from .validation import (
    UNDEFINED, Issues, Location, array_value, integer_value, member, object_value, string_value, tagged_value,
    union_value,
)

MAX_CHANGES = 1000


class FieldChange(TypedDict):
    action: Literal["create", "update", "delete"]
    field_id: NotRequired[str]
    client_id: NotRequired[str]
    data: NotRequired[FieldCreate | FieldUpdate]


class OptionChange(TypedDict):
    action: Literal["create", "update", "delete"]
    field_id: str
    option_id: NotRequired[str]
    data: NotRequired[OptionInput | OptionUpdate]


class Draft(TypedDict):
    expected_revision: int
    inventory: InventoryUpdate
    fields: list[FieldChange]
    options: list[OptionChange]
    field_order: NotRequired[list[dict[str, str]]]


def _identifier(value: object, location: Location) -> str:
    return string_value(value, location, min_length=1)


def _change(
    data: dict, location: Location, members: dict[str, tuple], *, optional: tuple[str, ...] = ()
) -> dict:
    """Parse a strict change object whose ``action`` was already matched."""
    issues = Issues()
    values = {"action": data["action"]}
    for key, parse in members.items():
        values[key] = issues.check(lambda: member(data, key, parse, location, optional=key in optional))
    issues.reject_unknown(data, ("action", *members), location)
    values = {key: value for key, value in values.items() if value is not UNDEFINED}
    issues.raise_any(values)
    return values


FIELD_CHANGES = {
    "create": lambda data, location: _change(
        data, location, {"client_id": _identifier, "data": parse_field_create}, optional=("client_id",)
    ),
    "update": lambda data, location: _change(data, location, {
        "field_id": _identifier,
        "data": lambda value, at: parse_field_update(value, at, strict=True),
    }),
    "delete": lambda data, location: _change(data, location, {"field_id": _identifier}),
}
OPTION_CHANGES = {
    "create": lambda data, location: _change(data, location, {
        "field_id": _identifier,
        "data": lambda value, at: parse_option(value, at, strict=True),
    }),
    "update": lambda data, location: _change(data, location, {
        "field_id": _identifier,
        "option_id": _identifier,
        "data": lambda value, at: parse_option_update(value, at, strict=True),
    }),
    "delete": lambda data, location: _change(data, location, {"field_id": _identifier, "option_id": _identifier}),
}


def _reference(key: str):
    def parse(value: object, location: Location) -> dict[str, str]:
        data = object_value(value, location)
        issues = Issues()
        reference = {key: issues.check(lambda: member(data, key, _identifier, location))}
        issues.reject_unknown(data, (key,), location)
        issues.raise_any(reference)
        return reference

    return parse


def _field_order(value: object, location: Location) -> list[dict[str, str]]:
    return array_value(
        value, lambda entry, at: union_value(entry, (_reference("field_id"), _reference("client_id")), at),
        location, maximum=MAX_CHANGES,
    )


def _changes(branches: dict):
    return lambda value, location: array_value(
        value, lambda entry, at: tagged_value(entry, "action", branches, at), location, maximum=MAX_CHANGES
    )


def parse_draft(body: object) -> Draft:
    """Validate a configuration draft like ``inventoryEditorSchema``.

    Besides member validation, the draft must name each saved field and option
    at most once, use unique draft identifiers, leave options of deleted fields
    alone, and not mix ``field_order`` with individual position updates.

    Raises:
        InputError: Invalid members or an ambiguous draft.
    """
    data = object_value(body)
    issues = Issues()
    values = {
        "expected_revision": issues.check(lambda: member(
            data, "expected_revision",
            lambda value, at: integer_value(value, 1, MAX_SAFE_INTEGER, at, coerce=False),
        )),
        "inventory": issues.check(lambda: member(
            data, "inventory", lambda value, at: parse_inventory_update(value, at, editor=True), default={}
        )),
        "fields": issues.check(lambda: member(data, "fields", _changes(FIELD_CHANGES), default=[])),
        "options": issues.check(lambda: member(data, "options", _changes(OPTION_CHANGES), default=[])),
        "field_order": issues.check(lambda: member(data, "field_order", _field_order, optional=True)),
    }
    issues.reject_unknown(data, values)
    if not issues.aborted:
        issues.items.extend(_ambiguities(values))
    issues.raise_any()
    if values["field_order"] is UNDEFINED:
        del values["field_order"]
    return values


def _ambiguities(draft: dict) -> list[Issue]:
    """Report the draft rules that the TypeScript schema checks in ``superRefine``."""
    issues = []
    fields: set[str] = set()
    deleted: set[str] = set()
    client_ids: set[str] = set()
    for index, change in enumerate(draft["fields"]):
        if change["action"] == "create":
            if "client_id" in change:
                if change["client_id"] in client_ids:
                    issues.append(Issue(
                        ("fields", index, "client_id"), "value_error", "A draft field identifier must be unique."
                    ))
                client_ids.add(change["client_id"])
            continue
        if draft["field_order"] is not UNDEFINED and change["action"] == "update" and "position" in change["data"]:
            issues.append(Issue(
                ("fields", index, "data", "position"), "value_error",
                "Use field_order instead of individual positions when reordering a draft.",
            ))
        if change["field_id"] in fields:
            issues.append(Issue(("fields", index), "value_error", "A field can only be changed once per save."))
        fields.add(change["field_id"])
        if change["action"] == "delete":
            deleted.add(change["field_id"])
    options: set[str] = set()
    for index, change in enumerate(draft["options"]):
        if change["field_id"] in deleted:
            issues.append(Issue(("options", index), "value_error", "Options of a deleted field cannot be changed."))
        if change["action"] == "create":
            continue
        if change["option_id"] in options:
            issues.append(Issue(("options", index), "value_error", "An option can only be changed once per save."))
        options.add(change["option_id"])
    return issues


def _deletion_pending() -> DomainError:
    # Temporary limit of the Python port until the deletion cascade is ported.
    return DomainError(
        "invalid_inventory_field_configuration",
        "Deleting fields or options in the configuration editor is not available in this backend yet.",
    )


def save_draft(tx: Transaction, inventory_id: str, draft: Draft) -> tuple[Inventory, list[Field]]:
    """Apply a configuration draft in one transaction after claiming its revision.

    Changes apply in order: metadata, field changes, option changes, then the
    complete ``field_order``. Any failure must roll back the whole transaction,
    including the claimed revision.

    Returns:
        The inventory and its active fields with options.

    Raises:
        DomainError: Missing records, a stale revision
            (``inventory_configuration_conflict``) or an invalid change.
        InputError: ``field_order`` does not list every active field exactly once.
    """
    require_inventory(tx, inventory_id)
    if not tx.inventories.claim_configuration(inventory_id, draft["expected_revision"], MAX_SAFE_INTEGER, timestamp()):
        raise DomainError(
            "inventory_configuration_conflict", "The inventory configuration has changed. Reload it before saving."
        )
    update_inventory(tx, inventory_id, draft["inventory"])
    created: dict[str, str] = {}
    for change in draft["fields"]:
        if change["action"] == "create":
            # New fields already append after the largest active position.
            field = create_field(tx, inventory_id, change["data"])
            if "client_id" in change:
                created[change["client_id"]] = field.id
        elif change["action"] == "update":
            update_field(tx, inventory_id, change["field_id"], change["data"])
        else:
            require_field(tx, inventory_id, change["field_id"])
            raise _deletion_pending()
    for change in draft["options"]:
        if change["action"] == "create":
            create_option(tx, inventory_id, change["field_id"], change["data"])
        elif change["action"] == "update":
            rename_option(tx, inventory_id, change["field_id"], change["option_id"], change["data"])
        else:
            require_option(tx, inventory_id, change["field_id"], change["option_id"])
            raise _deletion_pending()
    if "field_order" in draft:
        _reorder(tx, inventory_id, draft["field_order"], created)
    return require_inventory(tx, inventory_id), tx.fields.list(inventory_id)


def _reorder(tx: Transaction, inventory_id: str, order: list[dict[str, str]], created: dict[str, str]) -> None:
    active = {field.id for field in tx.fields.list(inventory_id)}
    ordered = [
        reference["field_id"] if "field_id" in reference else created.get(reference["client_id"])
        for reference in order
    ]
    # Validate the complete final order before writing any position.
    if len(ordered) != len(active) or set(ordered) != active:
        raise InputError([Issue(
            ("field_order",), "value_error", "Field order must reference every active field exactly once."
        )])
    for position, field_id in enumerate(ordered):
        update_field(tx, inventory_id, field_id, {"position": position})
