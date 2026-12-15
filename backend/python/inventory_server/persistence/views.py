"""Saved table view preferences of one account (not synchronized)."""

from sqlalchemy import Connection, delete, insert, select, update

from inventory_domain import json_values
from inventory_domain.json_values import JSONValue
from inventory_domain.records import ViewPreference

from ..schema import inventories, inventory_views as views


class ServerViews:
    def __init__(self, connection: Connection, account_id: str):
        self.db = connection
        self.account = account_id

    def _mine(self, inventory_id: str):
        return (views.c.account_id == self.account, views.c.inventory_id == inventory_id)

    def saved_inventory_ids(self) -> list[str]:
        return list(self.db.execute(
            select(views.c.inventory_id).join(
                inventories, (inventories.c.account_id == views.c.account_id) & (inventories.c.id == views.c.inventory_id)
            ).where(views.c.account_id == self.account, inventories.c.deleted_at.is_(None))
        ).scalars())

    def get(self, inventory_id: str) -> ViewPreference | None:
        row = self.db.execute(select(views.c.revision, views.c.preferences).where(*self._mine(inventory_id))).one_or_none()
        return None if row is None else ViewPreference(inventory_id, row.revision, json_values.loads(row.preferences))

    def create(self, inventory_id: str, preferences: JSONValue) -> bool:
        # The account's write lock serializes writers, so checking first cannot race.
        if self.db.execute(select(views.c.inventory_id).where(*self._mine(inventory_id))).first() is not None:
            return False
        self.db.execute(insert(views).values(
            account_id=self.account, inventory_id=inventory_id, revision=1, preferences=json_values.dumps(preferences),
        ))
        return True

    def replace(self, inventory_id: str, revision: int, preferences: JSONValue) -> None:
        self.db.execute(
            update(views).where(*self._mine(inventory_id)).values(revision=revision, preferences=json_values.dumps(preferences))
        )

    def delete(self, inventory_id: str) -> None:
        self.db.execute(delete(views).where(*self._mine(inventory_id)))
