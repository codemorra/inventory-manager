"""Inventory metadata and the reads shared by every inventory operation."""

from typing import NotRequired, TypedDict

from .errors import DomainError
from .groups import require_group
from .identity import new_id, timestamp
from .ports import Transaction
from .records import Field, Inventory
from .validation import UNDEFINED, Issues, Location, member, name_value, object_value, string_value


class InventoryCreate(TypedDict):
    name: str
    description: str | None
    group_id: NotRequired[str | None]


class InventoryUpdate(TypedDict, total=False):
    name: str | None
    description: str | None
    group_id: str | None


def _group_id(value: object, location: tuple) -> str:
    return string_value(value, location, min_length=1)


def _present(values: dict) -> dict:
    """Drop absent optional members, as Zod omits them from its output."""
    return {key: value for key, value in values.items() if value is not UNDEFINED}


def inventory_create_members(data: dict, issues: Issues) -> InventoryCreate:
    """Parse the members of a new inventory, collecting their issues.

    Template instantiation extends these members with its own.
    """
    return _present({
        "name": issues.check(lambda: member(data, "name", name_value)),
        "description": issues.check(lambda: member(data, "description", string_value, nullable=True, default=None)),
        "group_id": issues.check(lambda: member(data, "group_id", _group_id, nullable=True, optional=True)),
    })


def parse_inventory_create(body: object) -> InventoryCreate:
    """Validate a new inventory; ``description`` defaults to ``null``.

    Raises:
        InputError: Invalid members, reported together.
    """
    data = object_value(body)
    issues = Issues()
    values = inventory_create_members(data, issues)
    issues.raise_any(values)
    return values


def parse_inventory_update(body: object, location: Location = (), *, editor: bool = False) -> InventoryUpdate:
    """Validate a partial inventory update; a ``null`` name means unchanged.

    Args:
        editor: Validate the configuration editor's metadata, which rejects
            unknown members including ``group_id``.

    Raises:
        InputError: Invalid members, reported together.
    """
    data = object_value(body, location)
    issues = Issues()
    values = {
        "name": issues.check(lambda: member(data, "name", name_value, location, nullable=True, optional=True)),
        "description": issues.check(
            lambda: member(data, "description", string_value, location, nullable=True, optional=True)
        ),
    }
    if editor:
        issues.reject_unknown(data, values, location)
    else:
        values["group_id"] = issues.check(
            lambda: member(data, "group_id", _group_id, location, nullable=True, optional=True)
        )
    issues.raise_any(_present(values))
    return _present(values)


def require_inventory(tx: Transaction, inventory_id: str) -> Inventory:
    """Return the active inventory.

    Raises:
        DomainError: ``inventory_not_found``.
    """
    inventory = tx.inventories.get(inventory_id)
    if inventory is None:
        raise DomainError("inventory_not_found", "Inventory not found.")
    return inventory


def list_fields(tx: Transaction, inventory_id: str) -> list[Field]:
    """Return the field definitions of an active inventory in display order."""
    require_inventory(tx, inventory_id)
    return tx.fields.list(inventory_id)


def create_inventory(tx: Transaction, data: InventoryCreate) -> Inventory:
    """Create an empty inventory, optionally in an existing group.

    Raises:
        DomainError: ``inventory_group_not_found``.
    """
    group_id = data.get("group_id")
    if group_id is not None:
        require_group(tx, group_id)
    stamp = timestamp()
    return tx.inventories.create(Inventory(
        id=new_id(), name=data["name"], description=data["description"], group_id=group_id,
        configuration_revision=1, created_at=stamp, updated_at=stamp,
    ))


def update_inventory(tx: Transaction, inventory_id: str, data: InventoryUpdate) -> Inventory:
    """Apply changed metadata; the adapter advances the configuration revision.

    Raises:
        DomainError: Missing inventory or target group.
    """
    inventory = require_inventory(tx, inventory_id)
    changes: dict[str, object] = {}
    if "group_id" in data and data["group_id"] != inventory.group_id:
        if data["group_id"] is not None:
            require_group(tx, data["group_id"])
        changes["group_id"] = data["group_id"]
    if data.get("name") is not None and data["name"] != inventory.name:
        changes["name"] = data["name"]
    if "description" in data and data["description"] != inventory.description:
        changes["description"] = data["description"]
    if not changes:
        return inventory
    return tx.inventories.update(inventory_id, changes, timestamp())
