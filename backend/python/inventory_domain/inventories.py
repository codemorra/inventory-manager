"""Reads shared by every inventory operation."""

from .errors import DomainError
from .ports import Transaction
from .records import Field, Inventory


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
