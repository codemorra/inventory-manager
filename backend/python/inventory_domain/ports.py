"""Persistence ports implemented by each storage adapter.

A :class:`Transaction` groups the repositories of one atomic unit of work.
Domain services receive it explicitly and never commit, roll back or retry;
any exception raised inside the adapter's transaction scope discards every
change, including revisions, numbers and file claims. Read methods return only
active (not deleted) records unless stated otherwise.
"""

from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager
from typing import Protocol

from .json_values import JSONValue
from .records import Attachment, Field, Group, Inventory, Item, ViewPreference


class GroupRepository(Protocol):
    def list(self) -> list[Group]:
        """Return groups ordered by name."""
        ...


class InventoryRepository(Protocol):
    def list(self) -> list[Inventory]:
        """Return inventories ordered by name."""
        ...

    def get(self, inventory_id: str) -> Inventory | None:
        ...


class FieldRepository(Protocol):
    def list(self, inventory_id: str) -> list[Field]:
        """Return fields and their options ordered by position, then ID."""
        ...

    def get(self, inventory_id: str, field_id: str) -> Field | None:
        """Return a field only if it belongs to the inventory."""
        ...

    def set_last_assigned_id(self, field_id: str, number: int) -> None:
        """Store the automatic ID high-water mark."""
        ...


class ItemRepository(Protocol):
    def list(self, inventory_id: str) -> list[Item]:
        """Return rows in manual order: position, newest first, then ID."""
        ...

    def get(self, inventory_id: str, item_id: str) -> Item | None:
        ...

    def revisions(self, inventory_id: str) -> dict[str, int]:
        """Return the current revision of every row in the inventory."""
        ...

    def advance_revision(self, inventory_id: str, item_id: str, expected: int, limit: int) -> bool:
        """Increment the revision if it equals ``expected`` and stays below ``limit``.

        Returns:
            Whether the row matched and was advanced.
        """
        ...

    def create(self, inventory_id: str, item_id: str, created_at: str) -> None:
        """Insert an empty row with revision 1 after the last active row."""
        ...

    def reorder(self, item_ids: list[str]) -> None:
        """Assign positions 0, 1, … in the given order."""
        ...

    def clear_values(self, item_id: str, deleted_at: str, keep_field_ids: Iterable[str]) -> None:
        """Delete the row's active cells except those of the given fields."""
        ...

    def add_value(self, item_id: str, field_id: str, value: JSONValue, created_at: str) -> None:
        ...

    def assigned_numbers(self, field_id: str) -> Iterator[int]:
        """Yield integer cell values of active rows for the field in ascending order."""
        ...


class AttachmentRepository(Protocol):
    def get(self, inventory_id: str, field_id: str, attachment_id: str) -> Attachment | None:
        """Return a staged or claimed file whose stored original has not been purged."""
        ...

    def add(self, attachment: Attachment) -> Attachment:
        """Publish metadata for an already durable original."""
        ...

    def claim(self, inventory_id: str, field_id: str, item_id: str, attachment_id: str) -> bool:
        """Bind a staged file, or keep a file already bound to the same row.

        Returns:
            Whether the file exists in the field, is unpurged and was free or owned by the row.
        """
        ...

    def claimed_by(self, item_id: str) -> list[str]:
        """Return the IDs of files currently bound to the row."""
        ...

    def remove(self, attachment_ids: Iterable[str], deleted_at: str) -> None:
        """Delete metadata; the original stays until storage cleanup purges it."""
        ...


class ViewRepository(Protocol):
    def list(self) -> list[ViewPreference]:
        """Return the saved view of every active inventory."""
        ...


class Transaction(Protocol):
    groups: GroupRepository
    inventories: InventoryRepository
    fields: FieldRepository
    items: ItemRepository
    attachments: AttachmentRepository
    views: ViewRepository


class Store(Protocol):
    def transaction(self, *, write: bool = False) -> AbstractContextManager[Transaction]:
        """Open a consistent read, or reserve the writer before reading revisions."""
        ...
