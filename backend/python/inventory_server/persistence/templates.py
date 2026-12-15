"""Inventory template rows of one account; field definitions are stored as JSON text."""

from sqlalchemy import Connection, insert, select, update

from inventory_domain import json_values
from inventory_domain.records import Template

from ..schema import inventory_templates as templates
from .common import binary

COLUMNS = (
    templates.c.id, templates.c.name, templates.c.description, templates.c.revision, templates.c.fields,
    templates.c.created_at, templates.c.updated_at,
)
EDITABLE = ("name", "description", "fields", "deleted_at")


def _template(row) -> Template:
    values = dict(row._mapping)
    return Template(**{**values, "fields": tuple(json_values.loads(values["fields"]))})


class ServerTemplates:
    def __init__(self, connection: Connection, account_id: str):
        self.db = connection
        self.account = account_id

    def _active(self, template_id: str):
        return (templates.c.account_id == self.account, templates.c.id == template_id, templates.c.deleted_at.is_(None))

    def list(self) -> list[Template]:
        rows = self.db.execute(
            select(*COLUMNS).where(templates.c.account_id == self.account, templates.c.deleted_at.is_(None))
            .order_by(*binary(self.db, templates.c.name, templates.c.id))
        )
        return [_template(row) for row in rows]

    def get(self, template_id: str) -> Template | None:
        row = self.db.execute(select(*COLUMNS).where(*self._active(template_id))).one_or_none()
        return None if row is None else _template(row)

    def create(self, template: Template) -> Template:
        self.db.execute(insert(templates).values(
            account_id=self.account, id=template.id, name=template.name, description=template.description,
            revision=template.revision, fields=json_values.dumps(list(template.fields)),
            created_at=template.created_at, updated_at=template.updated_at,
        ))
        return self.get(template.id)

    def claim(self, template_id: str, expected: int, limit: int, updated_at: str) -> bool:
        return self.db.execute(
            update(templates).where(
                *self._active(template_id), templates.c.revision == expected, templates.c.revision < limit
            ).values(revision=templates.c.revision + 1, updated_at=updated_at)
        ).rowcount == 1

    def update(self, template_id: str, changes: dict[str, object], updated_at: str) -> Template | None:
        values = {
            name: json_values.dumps(list(changes[name])) if name == "fields" else changes[name]
            for name in EDITABLE if name in changes
        }
        self.db.execute(update(templates).where(*self._active(template_id)).values(**values, updated_at=updated_at))
        return self.get(template_id)
