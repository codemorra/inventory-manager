"""Field option rows."""

from sqlalchemy.engine import Connection

from inventory_domain.records import Option


COLUMNS = "id, field_id, name, position, created_at, updated_at"


class SqliteOptions:
    def __init__(self, connection: Connection):
        self.db = connection

    def list(self, field_id: str) -> tuple[Option, ...]:
        """Return the field's active options ordered by position, then ID."""
        return tuple(Option(**row) for row in self.db.exec_driver_sql(
            f"""SELECT {COLUMNS} FROM inventory_field_options
            WHERE field_id = ? AND deleted_at IS NULL ORDER BY position, id""",
            (field_id,),
        ).mappings())

    def get(self, field_id: str, option_id: str) -> Option | None:
        row = self.db.exec_driver_sql(
            f"""SELECT {COLUMNS} FROM inventory_field_options
            WHERE id = ? AND field_id = ? AND deleted_at IS NULL""",
            (option_id, field_id),
        ).mappings().one_or_none()
        return None if row is None else Option(**row)

    def next_position(self, field_id: str) -> int:
        return self.db.exec_driver_sql(
            """SELECT COALESCE(MAX(position), -1) + 1 FROM inventory_field_options
            WHERE field_id = ? AND deleted_at IS NULL""",
            (field_id,),
        ).scalar_one()

    def create(self, option: Option, *, deleted_at: str | None = None) -> Option:
        self.db.exec_driver_sql(
            """INSERT INTO inventory_field_options
            (id, field_id, name, position, created_at, updated_at, deleted_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                option.id, option.field_id, option.name, option.position, option.created_at,
                option.updated_at, deleted_at,
            ),
        )
        return option

    def history(self, inventory_id: str) -> list[tuple[Option, bool]]:
        return [
            (Option(**{name: row[name] for name in Option.__slots__}), row["deleted_at"] is None)
            for row in self.db.exec_driver_sql(
                """SELECT o.id, o.field_id, o.name, o.position, o.created_at, o.updated_at, o.deleted_at
                FROM inventory_field_options o JOIN inventory_fields f ON f.id = o.field_id
                WHERE f.inventory_id = ? AND f.deleted_at IS NULL ORDER BY o.position, o.id""",
                (inventory_id,),
            ).mappings()
        ]

    def rename(self, field_id: str, option_id: str, name: str, updated_at: str) -> Option:
        self.db.exec_driver_sql(
            "UPDATE inventory_field_options SET name = ?, updated_at = ? WHERE id = ? AND field_id = ?",
            (name, updated_at, option_id, field_id),
        )
        return self.get(field_id, option_id)

    def tombstone(self, field_id: str, option_id: str, deleted_at: str) -> None:
        self.db.exec_driver_sql(
            """UPDATE inventory_field_options SET name = '', deleted_at = ?, updated_at = ?
            WHERE id = ? AND field_id = ? AND deleted_at IS NULL""",
            (deleted_at, deleted_at, option_id, field_id),
        )

    def tombstone_for_field(self, field_id: str, deleted_at: str) -> None:
        self.db.exec_driver_sql(
            """UPDATE inventory_field_options SET name = '', deleted_at = ?, updated_at = ?
            WHERE field_id = ? AND deleted_at IS NULL""",
            (deleted_at, deleted_at, field_id),
        )
