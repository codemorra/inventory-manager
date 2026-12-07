"""Field definitions and their choices."""

from collections.abc import Mapping

from sqlalchemy.engine import Connection

from inventory_domain.records import Field

from .options import SqliteOptions


COLUMNS = """id, inventory_id, name, field_type, max_length, is_required, is_sortable,
reuse_deleted_ids, last_assigned_id, position, created_at, updated_at"""
EDITABLE = ("name", "position", "is_required", "is_sortable", "reuse_deleted_ids")


class SqliteFields:
    def __init__(self, connection: Connection):
        self.db = connection

    def _field(self, row: Mapping) -> Field:
        """Convert Drizzle's integer flags and attach active options in display order."""
        flags = {name: bool(row[name]) for name in ("is_required", "is_sortable", "reuse_deleted_ids")}
        return Field(**{**row, **flags}, options=SqliteOptions(self.db).list(row["id"]))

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

    def next_position(self, inventory_id: str) -> int:
        return self.db.exec_driver_sql(
            """SELECT COALESCE(MAX(position), -1) + 1 FROM inventory_fields
            WHERE inventory_id = ? AND deleted_at IS NULL""",
            (inventory_id,),
        ).scalar_one()

    def create(self, field: Field) -> None:
        self.db.exec_driver_sql(
            f"INSERT INTO inventory_fields ({COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                field.id, field.inventory_id, field.name, field.field_type, field.max_length,
                field.is_required, field.is_sortable, field.reuse_deleted_ids, field.last_assigned_id,
                field.position, field.created_at, field.updated_at,
            ),
        )

    def update(self, inventory_id: str, field_id: str, changes: dict[str, object], updated_at: str) -> Field:
        columns = [name for name in EDITABLE if name in changes]
        assignments = ", ".join(f"{name} = ?" for name in columns)
        self.db.exec_driver_sql(
            f"""UPDATE inventory_fields SET {assignments}, updated_at = ?
            WHERE id = ? AND inventory_id = ? AND deleted_at IS NULL""",
            (*(changes[name] for name in columns), updated_at, field_id, inventory_id),
        )
        return self.get(inventory_id, field_id)

    def set_last_assigned_id(self, field_id: str, number: int, updated_at: str | None = None) -> None:
        self.db.exec_driver_sql(
            "UPDATE inventory_fields SET last_assigned_id = ?, updated_at = COALESCE(?, updated_at) WHERE id = ?",
            (number, updated_at, field_id),
        )

    def all_ids(self, inventory_id: str) -> list[str]:
        return list(self.db.exec_driver_sql(
            "SELECT id FROM inventory_fields WHERE inventory_id = ?", (inventory_id,)
        ).scalars())

    def tombstone(self, inventory_id: str, field_id: str, deleted_at: str) -> None:
        self.db.exec_driver_sql(
            """UPDATE inventory_fields SET name = '', deleted_at = ?, updated_at = ?
            WHERE id = ? AND inventory_id = ? AND deleted_at IS NULL""",
            (deleted_at, deleted_at, field_id, inventory_id),
        )

    def tombstone_all(self, inventory_id: str, deleted_at: str) -> None:
        self.db.exec_driver_sql(
            """UPDATE inventory_fields SET name = '', deleted_at = ?, updated_at = ?
            WHERE inventory_id = ? AND deleted_at IS NULL""",
            (deleted_at, deleted_at, inventory_id),
        )
