"""Field definitions and their choices."""

from collections.abc import Mapping

from sqlalchemy.engine import Connection

from inventory_domain.records import Field, Option


COLUMNS = """id, inventory_id, name, field_type, max_length, is_required, is_sortable,
reuse_deleted_ids, last_assigned_id, position, created_at, updated_at"""


class SqliteFields:
    def __init__(self, connection: Connection):
        self.db = connection

    def _field(self, row: Mapping) -> Field:
        """Convert Drizzle's integer flags and attach active options in display order."""
        options = tuple(Option(**option) for option in self.db.exec_driver_sql(
            """SELECT id, field_id, name, position, created_at, updated_at
            FROM inventory_field_options WHERE field_id = ? AND deleted_at IS NULL
            ORDER BY position, id""",
            (row["id"],),
        ).mappings())
        flags = {name: bool(row[name]) for name in ("is_required", "is_sortable", "reuse_deleted_ids")}
        return Field(**{**row, **flags}, options=options)

    def list(self, inventory_id: str) -> list[Field]:
        return [self._field(row) for row in self.db.exec_driver_sql(
            f"""SELECT {COLUMNS} FROM inventory_fields
            WHERE inventory_id = ? AND deleted_at IS NULL ORDER BY position, id""",
            (inventory_id,),
        ).mappings().all()]

    def get(self, inventory_id: str, field_id: str) -> Field | None:
        row = self.db.exec_driver_sql(
            f"""SELECT {COLUMNS} FROM inventory_fields
            WHERE id = ? AND inventory_id = ? AND deleted_at IS NULL""",
            (field_id, inventory_id),
        ).mappings().one_or_none()
        return None if row is None else self._field(row)

    def set_last_assigned_id(self, field_id: str, number: int) -> None:
        self.db.exec_driver_sql("UPDATE inventory_fields SET last_assigned_id = ? WHERE id = ?", (number, field_id))
