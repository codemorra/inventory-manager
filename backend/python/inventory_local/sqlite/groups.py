"""Inventory group rows."""

from sqlalchemy.engine import Connection

from inventory_domain.records import Group


class SqliteGroups:
    def __init__(self, connection: Connection):
        self.db = connection

    def list(self) -> list[Group]:
        return [Group(**row) for row in self.db.exec_driver_sql(
            """SELECT id, name, created_at, updated_at FROM inventory_groups
            WHERE deleted_at IS NULL ORDER BY name"""
        ).mappings()]
