"""Rows and cell values."""

from collections.abc import Iterable, Mapping

from sqlalchemy.engine import Connection

from inventory_domain import json_values
from inventory_domain.identity import new_id
from inventory_domain.json_values import JSONValue
from inventory_domain.records import Item, ItemValue

from .attachments import SqliteAttachments


COLUMNS = "id, inventory_id, revision, created_at, updated_at"


class SqliteItems:
    def __init__(self, connection: Connection):
        self.db = connection

    def _item(self, row: Mapping) -> Item:
        """Decode Drizzle's JSON-in-text cells and attach claimed files."""
        values = tuple(
            ItemValue(
                value["id"], value["field_id"],
                None if value["value"] is None else json_values.loads(value["value"]),
                value["created_at"], value["updated_at"],
            )
            for value in self.db.exec_driver_sql(
                """SELECT id, field_id, value, created_at, updated_at FROM inventory_item_values
                WHERE item_id = ? AND deleted_at IS NULL ORDER BY rowid""",
                (row["id"],),
            ).mappings()
        )
        return Item(**row, values=values, attachments=SqliteAttachments(self.db).for_item(row["id"]))

    def list(self, inventory_id: str) -> list[Item]:
        return [self._item(row) for row in self.db.exec_driver_sql(
            f"""SELECT {COLUMNS} FROM inventory_items WHERE inventory_id = ? AND deleted_at IS NULL
            ORDER BY position, created_at DESC, id""",
            (inventory_id,),
        ).mappings().all()]

    def get(self, inventory_id: str, item_id: str) -> Item | None:
        row = self.db.exec_driver_sql(
            f"""SELECT {COLUMNS} FROM inventory_items
            WHERE id = ? AND inventory_id = ? AND deleted_at IS NULL""",
            (item_id, inventory_id),
        ).mappings().one_or_none()
        return None if row is None else self._item(row)

    def revisions(self, inventory_id: str) -> dict[str, int]:
        return dict(self.db.exec_driver_sql(
            "SELECT id, revision FROM inventory_items WHERE inventory_id = ? AND deleted_at IS NULL",
            (inventory_id,),
        ).all())

    def advance_revision(self, inventory_id: str, item_id: str, expected: int, limit: int, updated_at: str) -> bool:
        return self.db.exec_driver_sql(
            """UPDATE inventory_items SET revision = revision + 1, updated_at = ? WHERE inventory_id = ? AND id = ?
            AND revision = ? AND revision < ? AND deleted_at IS NULL""",
            (updated_at, inventory_id, item_id, expected, limit),
        ).rowcount == 1

    def create(self, inventory_id: str, item_id: str, created_at: str, *, first: bool = False) -> None:
        position = "COALESCE(MIN(position), 1) - 1" if first else "COALESCE(MAX(position), -1) + 1"
        self.db.exec_driver_sql(
            f"""INSERT INTO inventory_items (id, inventory_id, created_at, updated_at, position)
            VALUES (?, ?, ?, ?, (SELECT {position} FROM inventory_items
            WHERE inventory_id = ? AND deleted_at IS NULL))""",
            (item_id, inventory_id, created_at, created_at, inventory_id),
        )

    def import_row(self, inventory_id: str, item_id: str, created_at: str, updated_at: str) -> None:
        self.db.exec_driver_sql(
            "INSERT INTO inventory_items (id, inventory_id, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (item_id, inventory_id, created_at, updated_at),
        )

    def reorder(self, item_ids: list[str], updated_at: str) -> None:
        self.db.exec_driver_sql(
            "UPDATE inventory_items SET position = ?, updated_at = ? WHERE id = ?",
            [(position, updated_at, item_id) for position, item_id in enumerate(item_ids)],
        )

    def ids_by_creation(self, inventory_id: str) -> list[str]:
        return list(self.db.exec_driver_sql(
            """SELECT id FROM inventory_items WHERE inventory_id = ? AND deleted_at IS NULL
            ORDER BY created_at, id""",
            (inventory_id,),
        ).scalars())

    def advance_all_revisions(self, inventory_id: str, updated_at: str) -> None:
        self.db.exec_driver_sql(
            """UPDATE inventory_items SET revision = revision + 1, updated_at = ?
            WHERE inventory_id = ? AND deleted_at IS NULL""",
            (updated_at, inventory_id),
        )

    def tombstone(self, inventory_id: str, item_id: str, deleted_at: str) -> None:
        self.db.exec_driver_sql(
            """UPDATE inventory_items SET deleted_at = ?, updated_at = ?
            WHERE id = ? AND inventory_id = ? AND deleted_at IS NULL""",
            (deleted_at, deleted_at, item_id, inventory_id),
        )

    def clear_field(self, field_id: str, deleted_at: str, *, advance_revisions: bool) -> None:
        if advance_revisions:
            self.db.exec_driver_sql(
                """UPDATE inventory_items SET revision = revision + 1, updated_at = ?
                WHERE deleted_at IS NULL AND id IN (
                    SELECT item_id FROM inventory_item_values WHERE field_id = ? AND deleted_at IS NULL
                )""",
                (deleted_at, field_id),
            )
        self.db.exec_driver_sql(
            """UPDATE inventory_item_values SET value = NULL, updated_at = ?, deleted_at = ?
            WHERE field_id = ? AND deleted_at IS NULL""",
            (deleted_at, deleted_at, field_id),
        )

    def tombstone_all(self, inventory_id: str, deleted_at: str) -> None:
        self.db.exec_driver_sql(
            """UPDATE inventory_item_values SET value = NULL, updated_at = ?, deleted_at = ?
            WHERE deleted_at IS NULL AND item_id IN (SELECT id FROM inventory_items WHERE inventory_id = ?)""",
            (deleted_at, deleted_at, inventory_id),
        )
        self.db.exec_driver_sql(
            """UPDATE inventory_items SET revision = revision + 1, updated_at = ?, deleted_at = ?
            WHERE inventory_id = ? AND deleted_at IS NULL""",
            (deleted_at, deleted_at, inventory_id),
        )

    def clear_values(self, item_id: str, deleted_at: str, keep_field_ids: Iterable[str]) -> None:
        keep = list(keep_field_ids)
        placeholders = ", ".join("?" * len(keep))
        self.db.exec_driver_sql(
            f"""UPDATE inventory_item_values SET value = NULL, updated_at = ?, deleted_at = ?
            WHERE item_id = ? AND deleted_at IS NULL AND field_id NOT IN ({placeholders})""",
            (deleted_at, deleted_at, item_id, *keep),
        )

    def add_value(self, item_id: str, field_id: str, value: JSONValue, created_at: str) -> None:
        self.db.exec_driver_sql(
            """INSERT INTO inventory_item_values
            (id, item_id, field_id, value, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)""",
            (new_id(), item_id, field_id, json_values.dumps(value), created_at, created_at),
        )

    def assigned_numbers(self, field_id: str) -> list[int | float]:
        # Like the reference, every numeric value reserves its number, not only integers.
        values = self.db.exec_driver_sql(
            """SELECT v.value FROM inventory_item_values v
            JOIN inventory_items i ON i.id = v.item_id WHERE v.field_id = ?
            AND v.deleted_at IS NULL AND i.deleted_at IS NULL
            AND json_type(v.value) IN ('integer', 'real')""",
            (field_id,),
        ).scalars()
        return sorted(json_values.loads(value) for value in values)
