"""Inventory rows of one account.

Local's SQLite triggers advance ``configuration_revision`` when metadata changes; here every method
that changes metadata does it explicitly, under the same conditions.
"""

from sqlalchemy import Connection, insert, select, update

from inventory_domain.records import Inventory

from ..schema import inventories
from .common import binary

COLUMNS = (
    inventories.c.id, inventories.c.name, inventories.c.description, inventories.c.group_id,
    inventories.c.configuration_revision, inventories.c.created_at, inventories.c.updated_at,
)
EDITABLE = ("name", "description", "group_id")


class ServerInventories:
    def __init__(self, connection: Connection, account_id: str):
        self.db = connection
        self.account = account_id

    def _active(self, inventory_id: str):
        return (
            inventories.c.account_id == self.account, inventories.c.id == inventory_id,
            inventories.c.deleted_at.is_(None),
        )

    def list(self) -> list[Inventory]:
        rows = self.db.execute(
            select(*COLUMNS).where(inventories.c.account_id == self.account, inventories.c.deleted_at.is_(None))
            .order_by(*binary(self.db, inventories.c.name, inventories.c.id))
        )
        return [Inventory(**row._mapping) for row in rows]

    def get(self, inventory_id: str) -> Inventory | None:
        row = self.db.execute(select(*COLUMNS).where(*self._active(inventory_id))).one_or_none()
        return None if row is None else Inventory(**row._mapping)

    def create(self, inventory: Inventory) -> Inventory:
        self.db.execute(insert(inventories).values(
            account_id=self.account, id=inventory.id, name=inventory.name, description=inventory.description,
            group_id=inventory.group_id, created_at=inventory.created_at, updated_at=inventory.updated_at,
        ))
        return self.get(inventory.id)

    def update(self, inventory_id: str, changes: dict[str, object], updated_at: str) -> Inventory:
        current = self.get(inventory_id)
        values = {name: changes[name] for name in EDITABLE if name in changes}
        if current is not None and any(getattr(current, name) != value for name, value in values.items()):
            values["configuration_revision"] = inventories.c.configuration_revision + 1
        self.db.execute(update(inventories).where(*self._active(inventory_id)).values(**values, updated_at=updated_at))
        return self.get(inventory_id)

    def claim_configuration(self, inventory_id: str, expected: int, limit: int, updated_at: str) -> bool:
        return self.db.execute(
            update(inventories).where(
                *self._active(inventory_id), inventories.c.configuration_revision == expected,
                inventories.c.configuration_revision < limit,
            ).values(configuration_revision=inventories.c.configuration_revision + 1, updated_at=updated_at)
        ).rowcount == 1

    def tombstone(self, inventory_id: str, deleted_at: str) -> None:
        self.db.execute(
            update(inventories).where(*self._active(inventory_id)).values(
                name="", description=None, group_id=None, deleted_at=deleted_at, updated_at=deleted_at,
                configuration_revision=inventories.c.configuration_revision + 1,
            )
        )
