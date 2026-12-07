"""Inventory rows."""

from sqlalchemy.engine import Connection

from inventory_domain.records import Inventory


COLUMNS = "id, name, description, group_id, configuration_revision, created_at, updated_at"
EDITABLE = ("name", "description", "group_id")


class SqliteInventories:
    def __init__(self, connection: Connection):
        self.db = connection

    def list(self) -> list[Inventory]:
        return [Inventory(**row) for row in self.db.exec_driver_sql(
            f"SELECT {COLUMNS} FROM inventories WHERE deleted_at IS NULL ORDER BY name"
        ).mappings()]

    def get(self, inventory_id: str) -> Inventory | None:
        row = self.db.exec_driver_sql(
            f"SELECT {COLUMNS} FROM inventories WHERE id = ? AND deleted_at IS NULL", (inventory_id,)
        ).mappings().one_or_none()
        return None if row is None else Inventory(**row)

    def create(self, inventory: Inventory) -> Inventory:
        self.db.exec_driver_sql(
            """INSERT INTO inventories (id, name, description, group_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)""",
            (
                inventory.id, inventory.name, inventory.description, inventory.group_id,
                inventory.created_at, inventory.updated_at,
            ),
        )
        return self.get(inventory.id)

    def update(self, inventory_id: str, changes: dict[str, object], updated_at: str) -> Inventory:
        columns = [name for name in EDITABLE if name in changes]
        assignments = ", ".join(f"{name} = ?" for name in columns)
        self.db.exec_driver_sql(
            f"UPDATE inventories SET {assignments}, updated_at = ? WHERE id = ? AND deleted_at IS NULL",
            (*(changes[name] for name in columns), updated_at, inventory_id),
        )
        # The metadata trigger runs after the update; read its revision and timestamp.
        return self.get(inventory_id)

    def claim_configuration(self, inventory_id: str, expected: int, limit: int, updated_at: str) -> bool:
        # Only the revision and timestamp change, so the metadata trigger does not fire.
        return self.db.exec_driver_sql(
            """UPDATE inventories SET configuration_revision = configuration_revision + 1, updated_at = ?
            WHERE id = ? AND deleted_at IS NULL AND configuration_revision = ? AND configuration_revision < ?""",
            (updated_at, inventory_id, expected, limit),
        ).rowcount == 1

    def tombstone(self, inventory_id: str, deleted_at: str) -> None:
        self.db.exec_driver_sql(
            """UPDATE inventories SET name = '', description = NULL, group_id = NULL,
            deleted_at = ?, updated_at = ? WHERE id = ? AND deleted_at IS NULL""",
            (deleted_at, deleted_at, inventory_id),
        )
