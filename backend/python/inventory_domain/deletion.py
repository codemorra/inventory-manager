"""Inventory and field deletion cascades, ported from ``db/deletion.ts``.

Deleted records keep their identities as tombstones: names, values and file
metadata are cleared, deletion times are set, and the configuration revision
advances through the storage adapter. Physical removal of stored originals is
left to storage cleanup after commit.
"""

from .fields import require_field
from .identity import timestamp
from .inventories import require_inventory
from .ports import Transaction


def _clear_field_contents(tx: Transaction, field_id: str, deleted_at: str, *, advance_revisions: bool) -> None:
    tx.attachments.remove_for_field(field_id, deleted_at)
    tx.items.clear_field(field_id, deleted_at, advance_revisions=advance_revisions)
    tx.options.tombstone_for_field(field_id, deleted_at)


def delete_field(tx: Transaction, inventory_id: str, field_id: str) -> None:
    """Delete a field with its cells, options and files.

    Rows that lose a cell advance their revision so open row edits conflict.

    Raises:
        DomainError: ``inventory_not_found`` or ``inventory_field_not_found``.
    """
    require_field(tx, inventory_id, field_id)
    deleted_at = timestamp()
    _clear_field_contents(tx, field_id, deleted_at, advance_revisions=True)
    tx.fields.tombstone(inventory_id, field_id, deleted_at)


def delete_inventory(tx: Transaction, inventory_id: str) -> None:
    """Delete an inventory with its view, fields, options, rows, cells and files.

    Its group is kept. Contents of fields deleted earlier are included so that
    no active record remains below a deleted parent.

    Raises:
        DomainError: ``inventory_not_found``.
    """
    require_inventory(tx, inventory_id)
    deleted_at = timestamp()
    tx.views.delete(inventory_id)
    for field_id in tx.fields.all_ids(inventory_id):
        # The rows are deleted below, which advances their revisions once.
        _clear_field_contents(tx, field_id, deleted_at, advance_revisions=False)
    tx.items.tombstone_all(inventory_id, deleted_at)
    tx.fields.tombstone_all(inventory_id, deleted_at)
    tx.inventories.tombstone(inventory_id, deleted_at)
