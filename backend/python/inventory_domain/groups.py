"""Single-level inventory groups."""

from typing import TypedDict

from .errors import DomainError
from .identity import new_id, timestamp
from .ports import Transaction
from .records import Group
from .validation import Issues, member, name_value, object_value


class GroupInput(TypedDict):
    name: str


def parse_group(body: object) -> GroupInput:
    """Validate a group creation or rename body.

    Raises:
        InputError: The body is not an object with a valid name.
    """
    data = object_value(body)
    issues = Issues()
    name = issues.check(lambda: member(data, "name", name_value))
    issues.raise_any()
    return {"name": name}


def require_group(tx: Transaction, group_id: str) -> Group:
    """Return an active group.

    Raises:
        DomainError: ``inventory_group_not_found``.
    """
    group = tx.groups.get(group_id)
    if group is None:
        raise DomainError("inventory_group_not_found", "Inventory group not found.")
    return group


def create_group(tx: Transaction, data: GroupInput) -> Group:
    stamp = timestamp()
    return tx.groups.create(Group(new_id(), data["name"], stamp, stamp))


def rename_group(tx: Transaction, group_id: str, data: GroupInput) -> Group:
    """Rename a group; an unchanged name leaves the record untouched."""
    group = require_group(tx, group_id)
    if group.name == data["name"]:
        return group
    return tx.groups.rename(group_id, data["name"], timestamp())


def delete_group(tx: Transaction, group_id: str) -> None:
    """Delete a group and keep its inventories without a group."""
    require_group(tx, group_id)
    tx.groups.delete(group_id, timestamp())
