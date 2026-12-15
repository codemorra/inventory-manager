"""Prepare the packaged synthetic test inventory in a fresh data root."""

from pathlib import Path
from tempfile import TemporaryDirectory

from inventory_domain.identity import new_id, timestamp

from .database import Migration
from .restores import restore_fresh
from .sqlite import SqliteStore


def prepare_example(backup: Path, root: Path, migrations: tuple[Migration, ...]) -> None:
    """Restore the reference backup and add a synthetic automatic ID field before publication."""
    data = root / "data"
    if data.exists():
        raise ValueError("Choose a fresh copied root for the example.")
    with TemporaryDirectory(prefix=".example-", dir=root) as work:
        staging = Path(work)
        restore_fresh(backup, staging / "data", migrations)
        store = SqliteStore(staging / "data" / "inventory.db")
        with store.transaction(write=True) as tx:
            db = tx.connection
            inventory_id = db.exec_driver_sql(
                "SELECT id FROM inventories WHERE name = 'Synthetic equipment' AND deleted_at IS NULL"
            ).scalar_one()
            rows = tx.items.list(inventory_id)
            stamp, field_id = timestamp(), new_id()
            db.exec_driver_sql(
                """INSERT INTO inventory_fields
                (id, inventory_id, name, field_type, position, created_at, updated_at, last_assigned_id)
                VALUES (?, ?, 'Number', 'id', 4, ?, ?, ?)""",
                (field_id, inventory_id, stamp, stamp, len(rows)),
            )
            for number, row in enumerate(rows, 1):
                tx.items.add_value(row.id, field_id, number, stamp)
            db.exec_driver_sql(
                "UPDATE inventory_items SET revision = revision + 1 WHERE inventory_id = ? AND deleted_at IS NULL",
                (inventory_id,),
            )
        (staging / "data").rename(data)
