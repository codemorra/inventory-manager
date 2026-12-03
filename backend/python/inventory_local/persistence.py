"""Transactions and read projections for the Local SQLite qualification."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.engine import Connection, RowMapping
from sqlalchemy.pool import NullPool

from .database import connect


INVENTORY_COLUMNS = "id, name, description, group_id, configuration_revision, created_at, updated_at"
FIELD_COLUMNS = """id, inventory_id, name, field_type, max_length, is_required,
is_sortable, reuse_deleted_ids, position, created_at, updated_at"""
ATTACHMENT_COLUMNS = """id, inventory_id, field_id, item_id, filename, media_type,
byte_size, created_at, updated_at"""


class LocalError(Exception):
    """Carry the established HTTP status and error detail for the Local adapter."""

    def __init__(self, status: int, code: str, message: str, item_id: str | None = None):
        super().__init__(message)
        self.status = status
        self.detail = {"code": code, "message": message}
        if item_id is not None:
            self.detail["item_id"] = item_id


class InventoryStore:
    """Open short-lived SQLAlchemy Core connections against a prepared SQLite database."""

    def __init__(self, path: Path):
        self.engine = create_engine("sqlite://", creator=lambda: connect(path), poolclass=NullPool)

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[Connection]:
        """Hold a consistent read or acquire SQLite's writer slot before reading revisions."""
        with self.engine.connect() as db:
            db.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield db
                db.exec_driver_sql("COMMIT")
            except BaseException:
                db.exec_driver_sql("ROLLBACK")
                raise


def now() -> str:
    """Generate an ISO UTC timestamp with the same precision as the TypeScript backend."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def inventory(db: Connection, inventory_id: str) -> RowMapping:
    """Read an active inventory or raise the established not-found error."""
    row = db.exec_driver_sql(
        f"SELECT {INVENTORY_COLUMNS} FROM inventories WHERE id = ? AND deleted_at IS NULL",
        (inventory_id,),
    ).mappings().one_or_none()
    if row is None:
        raise LocalError(404, "inventory_not_found", "Inventory not found.")
    return row


def fields(db: Connection, inventory_id: str) -> list[dict]:
    """Read active fields and choices in the corrected display order."""
    result = []
    for row in db.exec_driver_sql(
        f"""SELECT {FIELD_COLUMNS} FROM inventory_fields
        WHERE inventory_id = ? AND deleted_at IS NULL ORDER BY position, id""",
        (inventory_id,),
    ).mappings():
        field = dict(row)
        for flag in ("is_required", "is_sortable", "reuse_deleted_ids"):
            field[flag] = bool(field[flag])
        field["options"] = [
            dict(option) for option in db.exec_driver_sql(
                """SELECT id, field_id, name, position, created_at, updated_at
                FROM inventory_field_options WHERE field_id = ? AND deleted_at IS NULL
                ORDER BY position, id""",
                (row["id"],),
            ).mappings()
        ]
        result.append(field)
    return result


def item_rows(db: Connection, inventory_id: str) -> list[RowMapping]:
    """Read active rows in the legacy manual order with stable tie breakers."""
    return list(db.exec_driver_sql(
        """SELECT id, inventory_id, revision, created_at, updated_at FROM inventory_items
        WHERE inventory_id = ? AND deleted_at IS NULL ORDER BY position, created_at DESC, id""",
        (inventory_id,),
    ).mappings())


def item_response(db: Connection, row: RowMapping) -> dict:
    """Include saved cell data and public attachment metadata in a row response."""
    result = dict(row)
    result["values"] = [
        {**value, "value": json.loads(value["value"]) if value["value"] is not None else None}
        for value in db.exec_driver_sql(
            """SELECT id, field_id, value, created_at, updated_at FROM inventory_item_values
            WHERE item_id = ? AND deleted_at IS NULL ORDER BY rowid""",
            (row["id"],),
        ).mappings()
    ]
    attachments = [
        dict(file) for file in db.exec_driver_sql(
            f"""SELECT {ATTACHMENT_COLUMNS} FROM inventory_attachments
            WHERE item_id = ? AND deleted_at IS NULL ORDER BY rowid""",
            (row["id"],),
        ).mappings()
    ]
    if attachments:
        result["attachments"] = attachments
    return result


def insert_value(db: Connection, item_id: str, field_id: str, value: object, stamp: str) -> None:
    """Persist a cell using Drizzle's JSON-in-text representation."""
    db.exec_driver_sql(
        """INSERT INTO inventory_item_values
        (id, item_id, field_id, value, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)""",
        (str(uuid4()), item_id, field_id, json.dumps(value, ensure_ascii=True, allow_nan=False),
         stamp, stamp),
    )
