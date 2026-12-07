"""Inventory group rows."""

from sqlalchemy.engine import Connection

from inventory_domain.records import Group


COLUMNS = "id, name, created_at, updated_at"


class SqliteGroups:
    def __init__(self, connection: Connection):
        self.db = connection

    def list(self) -> list[Group]:
        return [Group(**row) for row in self.db.exec_driver_sql(
            f"SELECT {COLUMNS} FROM inventory_groups WHERE deleted_at IS NULL ORDER BY name"
        ).mappings()]

    def get(self, group_id: str) -> Group | None:
        row = self.db.exec_driver_sql(
            f"SELECT {COLUMNS} FROM inventory_groups WHERE id = ? AND deleted_at IS NULL", (group_id,)
        ).mappings().one_or_none()
        return None if row is None else Group(**row)

    def create(self, group: Group) -> Group:
        self.db.exec_driver_sql(
            "INSERT INTO inventory_groups (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (group.id, group.name, group.created_at, group.updated_at),
        )
        return group

    def rename(self, group_id: str, name: str, updated_at: str) -> Group:
        self.db.exec_driver_sql(
            "UPDATE inventory_groups SET name = ?, updated_at = ? WHERE id = ?", (name, updated_at, group_id)
        )
        return self.get(group_id)

    def delete(self, group_id: str, deleted_at: str) -> None:
        # The inventory trigger advances each former member's configuration revision.
        self.db.exec_driver_sql(
            "UPDATE inventories SET group_id = NULL, updated_at = ? WHERE group_id = ?", (deleted_at, group_id)
        )
        self.db.exec_driver_sql(
            "UPDATE inventory_groups SET name = '', deleted_at = ?, updated_at = ? WHERE id = ?",
            (deleted_at, deleted_at, group_id),
        )
