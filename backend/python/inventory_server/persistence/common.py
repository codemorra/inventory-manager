"""Helpers shared by the repositories."""

from sqlalchemy import Column, Connection
from sqlalchemy.sql.elements import ColumnElement


def binary(connection: Connection, *columns: Column) -> list[ColumnElement]:
    """Order text by its UTF-8 bytes like SQLite's default; PostgreSQL's database collation would differ."""
    if connection.dialect.name == "postgresql":
        return [column.collate("C") for column in columns]
    return list(columns)
