"""Inventory template rows; field definitions are stored as JSON text."""

from sqlalchemy.engine import Connection

from inventory_domain import json_values
from inventory_domain.records import Template


COLUMNS = "id, name, description, revision, fields, created_at, updated_at"
EDITABLE = ("name", "description", "fields", "deleted_at")


def _template(row) -> Template:
    return Template(**{**row, "fields": tuple(json_values.loads(row["fields"]))})


class SqliteTemplates:
    def __init__(self, connection: Connection):
        self.db = connection

    def list(self) -> list[Template]:
        return [_template(row) for row in self.db.exec_driver_sql(
            f"SELECT {COLUMNS} FROM inventory_templates WHERE deleted_at IS NULL ORDER BY name, id"
        ).mappings()]

    def get(self, template_id: str) -> Template | None:
        row = self.db.exec_driver_sql(
            f"SELECT {COLUMNS} FROM inventory_templates WHERE id = ? AND deleted_at IS NULL", (template_id,)
        ).mappings().one_or_none()
        return None if row is None else _template(row)

    def create(self, template: Template) -> Template:
        self.db.exec_driver_sql(
            """INSERT INTO inventory_templates (id, name, description, revision, fields, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                template.id, template.name, template.description, template.revision,
                json_values.dumps(list(template.fields)), template.created_at, template.updated_at,
            ),
        )
        return self.get(template.id)

    def claim(self, template_id: str, expected: int, limit: int, updated_at: str) -> bool:
        return self.db.exec_driver_sql(
            """UPDATE inventory_templates SET revision = revision + 1, updated_at = ?
            WHERE id = ? AND deleted_at IS NULL AND revision = ? AND revision < ?""",
            (updated_at, template_id, expected, limit),
        ).rowcount == 1

    def update(self, template_id: str, changes: dict[str, object], updated_at: str) -> Template | None:
        columns = [name for name in EDITABLE if name in changes]
        values = [
            json_values.dumps(list(changes[name])) if name == "fields" else changes[name] for name in columns
        ]
        assignments = "".join(f"{name} = ?, " for name in columns)
        self.db.exec_driver_sql(
            f"UPDATE inventory_templates SET {assignments}updated_at = ? WHERE id = ? AND deleted_at IS NULL",
            (*values, updated_at, template_id),
        )
        return self.get(template_id)
