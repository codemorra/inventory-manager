"""Helpers shared by the repositories."""

from sqlalchemy import Column, Connection, Table, func, select, update
from sqlalchemy.sql.elements import ColumnElement

from ..schema import inventories


def binary(connection: Connection, *columns: Column) -> list[ColumnElement]:
    """Order text by its UTF-8 bytes like SQLite's default; PostgreSQL's database collation would differ."""
    if connection.dialect.name == "postgresql":
        return [column.collate("C") for column in columns]
    return list(columns)


def advance_configuration(connection: Connection, account_id: str, inventory_id: str, updated_at: str, times: int = 1) -> None:
    """Advance an inventory's configuration revision, as Local's triggers do once per changed row.

    Like the triggers this applies to a deleted inventory too, so deleting an inventory keeps counting
    the removal of its fields; ``times`` is the number of rows a statement changed.
    """
    if times:
        connection.execute(
            update(inventories).where(inventories.c.account_id == account_id, inventories.c.id == inventory_id)
            .values(configuration_revision=inventories.c.configuration_revision + times, updated_at=updated_at)
        )


def next_ordinal(connection: Connection, table: Table, account_id: str) -> int:
    """Return the next insertion ordinal of the account in ``table``.

    Local reads the insertion order of cells and files from ``rowid``. Writers of one account are serialized
    by its lock, so ``MAX + 1`` is unique; a unique key on ``(account_id, ordinal)`` guards it.
    """
    return connection.execute(
        select(func.coalesce(func.max(table.c.ordinal), 0) + 1).where(table.c.account_id == account_id)
    ).scalar_one()
