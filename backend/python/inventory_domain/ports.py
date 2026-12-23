"""Persistence ports implemented by each storage adapter.

A :class:`Transaction` groups the repositories of one atomic unit of work.
Domain services receive it explicitly and never commit, roll back or retry;
any exception raised inside the adapter's transaction scope discards every
change, including revisions, numbers and file claims. Read methods return only
active (not deleted) records unless stated otherwise.

Every change to an inventory's metadata, fields or options advances its
configuration revision inside the same transaction; the Local SQLite schema
does this with triggers, other adapters must do it explicitly.
"""

from collections.abc import Iterable
from contextlib import AbstractContextManager
from typing import Protocol

from .json_values import JSONValue
from .records import Attachment, Field, Group, Inventory, Item, Option, Template, ViewPreference


class GroupRepository(Protocol):
    def list(self) -> list[Group]:
        """Return groups ordered by name."""
        ...

    def get(self, group_id: str) -> Group | None:
        ...

    def create(self, group: Group) -> Group:
        ...

    def rename(self, group_id: str, name: str, updated_at: str) -> Group:
        ...

    def delete(self, group_id: str, deleted_at: str) -> None:
        """Delete the group and remove it from its inventories, changing their configuration."""
        ...


class InventoryRepository(Protocol):
    def list(self) -> list[Inventory]:
        """Return inventories ordered by name."""
        ...

    def get(self, inventory_id: str) -> Inventory | None:
        ...

    def create(self, inventory: Inventory) -> Inventory:
        ...

    def update(self, inventory_id: str, changes: dict[str, object], updated_at: str) -> Inventory:
        """Change ``name``, ``description`` or ``group_id`` and advance the configuration revision."""
        ...

    def claim_configuration(self, inventory_id: str, expected: int, limit: int, updated_at: str) -> bool:
        """Advance the configuration revision if it equals ``expected`` and stays below ``limit``.

        Returns:
            Whether the active inventory matched and was advanced.
        """
        ...

    def tombstone(self, inventory_id: str, deleted_at: str) -> None:
        """Delete the inventory, clearing its name, description and group."""
        ...


class TemplateRepository(Protocol):
    def list(self) -> list[Template]:
        """Return active templates ordered by name, then ID."""
        ...

    def get(self, template_id: str) -> Template | None:
        ...

    def create(self, template: Template) -> Template:
        ...

    def claim(self, template_id: str, expected: int, limit: int, updated_at: str) -> bool:
        """Advance the revision if it equals ``expected`` and stays below ``limit``.

        Returns:
            Whether the active template matched and was advanced.
        """
        ...

    def update(self, template_id: str, changes: dict[str, object], updated_at: str) -> Template | None:
        """Change ``name``, ``description``, ``fields`` or ``deleted_at`` of an active template.

        Returns:
            The changed template, or ``None`` if it is now deleted.
        """
        ...


class FieldRepository(Protocol):
    def list(self, inventory_id: str) -> list[Field]:
        """Return fields and their options ordered by position, then ID."""
        ...

    def get(self, inventory_id: str, field_id: str) -> Field | None:
        """Return a field only if it belongs to the inventory."""
        ...

    def next_position(self, inventory_id: str) -> int:
        """Return one past the largest active position, or 0."""
        ...

    def create(self, field: Field) -> None:
        """Insert a field without options and advance the inventory's configuration revision."""
        ...

    def update(self, inventory_id: str, field_id: str, changes: dict[str, object], updated_at: str) -> Field:
        """Change ``name``, ``position``, ``is_required``, ``is_sortable`` or ``reuse_deleted_ids``.

        Advances the inventory's configuration revision.
        """
        ...

    def set_last_assigned_id(self, field_id: str, number: int, updated_at: str | None = None) -> None:
        """Store the automatic ID high-water mark without a configuration change.

        ``updated_at`` also touches the field's timestamp, as the initial backfill does.
        """
        ...

    def all_ids(self, inventory_id: str) -> list[str]:
        """Return the IDs of all fields of the inventory, including deleted ones."""
        ...

    def tombstone(self, inventory_id: str, field_id: str, deleted_at: str) -> None:
        """Delete an active field, clearing its name, and advance the configuration revision."""
        ...

    def tombstone_all(self, inventory_id: str, deleted_at: str) -> None:
        """Delete every active field of the inventory, clearing their names."""
        ...


class OptionRepository(Protocol):
    def get(self, field_id: str, option_id: str) -> Option | None:
        ...

    def next_position(self, field_id: str) -> int:
        """Return one past the largest active position, or 0."""
        ...

    def create(self, option: Option, *, deleted_at: str | None = None) -> Option:
        """Insert an option and advance the inventory's configuration revision.

        An imported option that is no longer available is inserted already deleted.
        """
        ...

    def history(self, inventory_id: str) -> list[tuple[Option, bool]]:
        """Return the options of the inventory's active fields, deleted ones included,
        ordered by position, then ID, each with its availability."""
        ...

    def rename(self, field_id: str, option_id: str, name: str, updated_at: str) -> Option:
        """Rename an option and advance the inventory's configuration revision."""
        ...

    def tombstone(self, field_id: str, option_id: str, deleted_at: str) -> None:
        """Delete an option, clearing its name, and advance the configuration revision.

        Stored cell values keep referring to it.
        """
        ...

    def tombstone_for_field(self, field_id: str, deleted_at: str) -> None:
        """Delete every active option of the field, clearing their names."""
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

    def advance_revision(self, inventory_id: str, item_id: str, expected: int, limit: int, updated_at: str) -> bool:
        """Increment the revision and set ``updated_at`` if it equals ``expected`` and stays below ``limit``.

        Returns:
            Whether the row matched and was advanced.
        """
        ...

    def create(self, inventory_id: str, item_id: str, created_at: str, *, first: bool = False) -> None:
        """Insert an empty row with revision 1 after the last active row, or before the first."""
        ...

    def import_row(self, inventory_id: str, item_id: str, created_at: str, updated_at: str) -> None:
        """Insert an imported row at the default position 0 with revision 1."""
        ...

    def reorder(self, item_ids: list[str], updated_at: str) -> None:
        """Assign positions 0, 1, … in the given order and touch the rows' timestamps."""
        ...

    def ids_by_creation(self, inventory_id: str) -> list[str]:
        """Return active row IDs ordered by creation time, then ID."""
        ...

    def advance_all_revisions(self, inventory_id: str, updated_at: str) -> None:
        """Increment the revision of every active row, invalidating open row snapshots."""
        ...

    def clear_values(self, item_id: str, deleted_at: str, keep_field_ids: Iterable[str]) -> None:
        """Delete the row's active cells except those of the given fields."""
        ...

    def add_value(self, item_id: str, field_id: str, value: JSONValue, created_at: str) -> None:
        ...

    def assigned_numbers(self, field_id: str) -> list[int | float]:
        """Return the numeric cell values of active rows for the field in ascending order."""
        ...

    def tombstone(self, inventory_id: str, item_id: str, deleted_at: str) -> None:
        """Delete an active row without changing its revision."""
        ...

    def clear_field(self, field_id: str, deleted_at: str, *, advance_revisions: bool) -> None:
        """Delete the field's active cells in all rows.

        With ``advance_revisions``, active rows that lose a cell advance their
        revision first, invalidating open row snapshots.
        """
        ...

    def tombstone_all(self, inventory_id: str, deleted_at: str) -> None:
        """Delete the cells of all rows, including deleted ones, then every active row.

        Deleted rows advance their revision.
        """
        ...


class AttachmentRepository(Protocol):
    def get(self, inventory_id: str, field_id: str, attachment_id: str) -> Attachment | None:
        """Return a staged or claimed file whose stored original has not been purged."""
        ...

    def add(self, attachment: Attachment) -> Attachment:
        """Publish metadata for an already durable original."""
        ...

    def for_inventory(self, inventory_id: str) -> list[Attachment]:
        """Return the staged and claimed files of an inventory."""
        ...

    def claim(self, inventory_id: str, field_id: str, item_id: str, attachment_id: str, updated_at: str) -> bool:
        """Bind a staged file, touching its timestamp, or keep a file already bound to the same row.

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

    def remove_for_item(self, item_id: str, deleted_at: str) -> None:
        """Delete the metadata of every file bound to the row."""
        ...

    def remove_for_field(self, field_id: str, deleted_at: str) -> None:
        """Delete the metadata of every staged or bound file of the field."""
        ...

    def expire_unclaimed(self, created_before: str, deleted_at: str) -> None:
        """Delete the metadata of active staged files created before the cutoff."""
        ...

    def unpurged_deleted(self) -> list[str]:
        """Return deleted files whose stored original has not been removed yet."""
        ...

    def purgeable(self, attachment_id: str) -> bool:
        """Whether the attachment is still deleted, unpurged and not protected by sync."""
        ...

    def mark_purged(self, attachment_id: str) -> None:
        """Record that the original is gone, keeping the deletion timestamps."""
        ...

    def known(self, attachment_id: str) -> bool:
        """Report whether any record, active or deleted, uses the identifier."""
        ...


class ViewRepository(Protocol):
    def saved_inventory_ids(self) -> list[str]:
        """Return the active inventories that have a saved view."""
        ...

    def get(self, inventory_id: str) -> ViewPreference | None:
        """Return the stored view as saved, without normalization."""
        ...

    def create(self, inventory_id: str, preferences: JSONValue) -> bool:
        """Insert the first view with revision 1.

        Returns:
            ``False`` if a view already exists.
        """
        ...

    def replace(self, inventory_id: str, revision: int, preferences: JSONValue) -> None:
        ...

    def delete(self, inventory_id: str) -> None:
        """Remove the saved view physically; views keep no deletion history."""
        ...


class Transaction(Protocol):
    groups: GroupRepository
    inventories: InventoryRepository
    templates: TemplateRepository
    fields: FieldRepository
    options: OptionRepository
    items: ItemRepository
    attachments: AttachmentRepository
    views: ViewRepository


class Store(Protocol):
    def transaction(self, *, write: bool = False) -> AbstractContextManager[Transaction]:
        """Open a consistent read, or reserve the writer before reading revisions."""
        ...
