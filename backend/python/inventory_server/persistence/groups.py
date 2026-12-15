"""Inventory group rows of one account."""

from sqlalchemy import Connection, insert, select, update

from inventory_domain.records import Group

from ..schema import inventories, inventory_groups as groups
from .common import binary

COLUMNS = (groups.c.id, groups.c.name, groups.c.created_at, groups.c.updated_at)


class ServerGroups:
    def __init__(self, connection: Connection, account_id: str):
        self.db = connection
        self.account = account_id

    def list(self) -> list[Group]:
        rows = self.db.execute(
            select(*COLUMNS).where(groups.c.account_id == self.account, groups.c.deleted_at.is_(None))
            .order_by(*binary(self.db, groups.c.name, groups.c.id))
        )
        return [Group(**row._mapping) for row in rows]

    def get(self, group_id: str) -> Group | None:
        row = self.db.execute(
            select(*COLUMNS).where(
                groups.c.account_id == self.account, groups.c.id == group_id, groups.c.deleted_at.is_(None)
            )
        ).one_or_none()
        return None if row is None else Group(**row._mapping)

    def create(self, group: Group) -> Group:
        self.db.execute(insert(groups).values(
            account_id=self.account, id=group.id, name=group.name, created_at=group.created_at,
            updated_at=group.updated_at,
        ))
        return group

    def rename(self, group_id: str, name: str, updated_at: str) -> Group:
        self.db.execute(
            update(groups).where(groups.c.account_id == self.account, groups.c.id == group_id)
            .values(name=name, updated_at=updated_at)
        )
        return self.get(group_id)

    def delete(self, group_id: str, deleted_at: str) -> None:
        # Each former member changes its group, which advances its configuration revision (as Local's trigger).
        self.db.execute(
            update(inventories).where(inventories.c.account_id == self.account, inventories.c.group_id == group_id)
            .values(
                group_id=None, updated_at=deleted_at,
                configuration_revision=inventories.c.configuration_revision + 1,
            )
        )
        self.db.execute(
            update(groups).where(groups.c.account_id == self.account, groups.c.id == group_id)
            .values(name="", deleted_at=deleted_at, updated_at=deleted_at)
        )
