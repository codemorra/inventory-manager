"""Saved table view preferences."""

from sqlalchemy.engine import Connection

from inventory_domain import json_values
from inventory_domain.json_values import JSONValue
from inventory_domain.records import ViewPreference


class SqliteViews:
    def __init__(self, connection: Connection):
        self.db = connection

    def saved_inventory_ids(self) -> list[str]:
        return list(self.db.exec_driver_sql(
            """SELECT v.inventory_id FROM inventory_views v
            JOIN inventories i ON i.id = v.inventory_id WHERE i.deleted_at IS NULL"""
        ).scalars())

    def get(self, inventory_id: str) -> ViewPreference | None:
        row = self.db.exec_driver_sql(
            "SELECT revision, preferences FROM inventory_views WHERE inventory_id = ?", (inventory_id,)
        ).one_or_none()
        return None if row is None else ViewPreference(inventory_id, row[0], json_values.loads(row[1]))

    def create(self, inventory_id: str, preferences: JSONValue) -> bool:
        return self.db.exec_driver_sql(
            """INSERT INTO inventory_views (inventory_id, revision, preferences) VALUES (?, 1, ?)
            ON CONFLICT DO NOTHING""",
            (inventory_id, json_values.dumps(preferences)),
        ).rowcount == 1

    def replace(self, inventory_id: str, revision: int, preferences: JSONValue) -> None:
        self.db.exec_driver_sql(
            "UPDATE inventory_views SET revision = ?, preferences = ? WHERE inventory_id = ?",
            (revision, json_values.dumps(preferences), inventory_id),
        )

    def delete(self, inventory_id: str) -> None:
        self.db.exec_driver_sql("DELETE FROM inventory_views WHERE inventory_id = ?", (inventory_id,))
