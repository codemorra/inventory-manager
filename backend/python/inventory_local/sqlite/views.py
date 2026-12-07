"""Saved table view preferences."""

from sqlalchemy.engine import Connection

from inventory_domain import json_values
from inventory_domain.records import ViewPreference


class SqliteViews:
    def __init__(self, connection: Connection):
        self.db = connection

    def list(self) -> list[ViewPreference]:
        return [
            ViewPreference(row["inventory_id"], row["revision"], json_values.loads(row["preferences"]))
            for row in self.db.exec_driver_sql(
                """SELECT v.inventory_id, v.revision, v.preferences FROM inventory_views v
                JOIN inventories i ON i.id = v.inventory_id WHERE i.deleted_at IS NULL"""
            ).mappings()
        ]
