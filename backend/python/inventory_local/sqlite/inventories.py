"""Inventory rows."""

from sqlalchemy.engine import Connection

from inventory_domain.records import Inventory


COLUMNS = "id, name, description, group_id, configuration_revision, created_at, updated_at"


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
