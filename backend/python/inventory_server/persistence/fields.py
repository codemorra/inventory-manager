"""Field definition rows of one account; each relevant change advances the inventory's configuration revision."""

from sqlalchemy import Connection, func, insert, select, update

from inventory_domain.records import Field

from ..schema import inventory_fields as fields
from .common import advance_configuration, binary
from .options import ServerOptions

COLUMNS = (
    fields.c.id, fields.c.inventory_id, fields.c.name, fields.c.field_type, fields.c.max_length, fields.c.is_required,
    fields.c.is_sortable, fields.c.reuse_deleted_ids, fields.c.last_assigned_id, fields.c.position,
    fields.c.created_at, fields.c.updated_at,
)
EDITABLE = ("name", "position", "is_required", "is_sortable", "reuse_deleted_ids")
FLAGS = ("is_required", "is_sortable", "reuse_deleted_ids")


class ServerFields:
    def __init__(self, connection: Connection, account_id: str):
        self.db = connection
        self.account = account_id
        self.options = ServerOptions(connection, account_id)

    def _field(self, row) -> Field:
        values = dict(row._mapping)
        flags = {name: bool(values[name]) for name in FLAGS}
        return Field(**{**values, **flags}, options=self.options.list(values["id"]))

    def _active(self, inventory_id: str):
        return (fields.c.account_id == self.account, fields.c.inventory_id == inventory_id, fields.c.deleted_at.is_(None))

    def list(self, inventory_id: str) -> list[Field]:
        rows = self.db.execute(
            select(*COLUMNS).where(*self._active(inventory_id)).order_by(fields.c.position, *binary(self.db, fields.c.id))
        )
        return [self._field(row) for row in rows]

    def get(self, inventory_id: str, field_id: str) -> Field | None:
        row = self.db.execute(select(*COLUMNS).where(*self._active(inventory_id), fields.c.id == field_id)).one_or_none()
        return None if row is None else self._field(row)

    def next_position(self, inventory_id: str) -> int:
        return self.db.execute(
            select(func.coalesce(func.max(fields.c.position), -1) + 1).where(*self._active(inventory_id))
        ).scalar_one()

    def create(self, field: Field) -> None:
        self.db.execute(insert(fields).values(
            account_id=self.account, id=field.id, inventory_id=field.inventory_id, name=field.name,
            field_type=field.field_type, max_length=field.max_length, is_required=int(field.is_required),
            is_sortable=int(field.is_sortable), reuse_deleted_ids=int(field.reuse_deleted_ids),
            last_assigned_id=field.last_assigned_id, position=field.position, created_at=field.created_at,
            updated_at=field.updated_at,
        ))
        advance_configuration(self.db, self.account, field.inventory_id, field.updated_at)

    def update(self, inventory_id: str, field_id: str, changes: dict[str, object], updated_at: str) -> Field:
        current = self.get(inventory_id, field_id)
        values = {name: int(changes[name]) if name in FLAGS else changes[name] for name in EDITABLE if name in changes}
        self.db.execute(
            update(fields).where(*self._active(inventory_id), fields.c.id == field_id).values(**values, updated_at=updated_at)
        )
        if current is not None and any(
            getattr(current, name) != (bool(value) if name in FLAGS else value) for name, value in values.items()
        ):
            advance_configuration(self.db, self.account, inventory_id, updated_at)
        return self.get(inventory_id, field_id)

    def set_last_assigned_id(self, field_id: str, number: int, updated_at: str | None = None) -> None:
        values = {"last_assigned_id": number} if updated_at is None else {"last_assigned_id": number, "updated_at": updated_at}
        self.db.execute(update(fields).where(fields.c.account_id == self.account, fields.c.id == field_id).values(**values))

    def all_ids(self, inventory_id: str) -> list[str]:
        return list(self.db.execute(
            select(fields.c.id).where(fields.c.account_id == self.account, fields.c.inventory_id == inventory_id)
        ).scalars())

    def tombstone(self, inventory_id: str, field_id: str, deleted_at: str) -> None:
        changed = self.db.execute(
            update(fields).where(*self._active(inventory_id), fields.c.id == field_id)
            .values(name="", deleted_at=deleted_at, updated_at=deleted_at)
        ).rowcount
        advance_configuration(self.db, self.account, inventory_id, deleted_at, changed)

    def tombstone_all(self, inventory_id: str, deleted_at: str) -> None:
        changed = self.db.execute(
            update(fields).where(*self._active(inventory_id)).values(name="", deleted_at=deleted_at, updated_at=deleted_at)
        ).rowcount
        advance_configuration(self.db, self.account, inventory_id, deleted_at, changed)
