"""Field option rows of one account; each change advances the owning inventory's configuration revision."""

from sqlalchemy import Connection, func, insert, select, update

from inventory_domain.records import Option

from ..schema import inventory_field_options as options, inventory_fields as fields
from .common import advance_configuration, binary

COLUMNS = (
    options.c.id, options.c.field_id, options.c.name, options.c.position, options.c.created_at, options.c.updated_at,
)


class ServerOptions:
    def __init__(self, connection: Connection, account_id: str):
        self.db = connection
        self.account = account_id

    def _inventory_of(self, field_id: str) -> str | None:
        return self.db.execute(
            select(fields.c.inventory_id).where(fields.c.account_id == self.account, fields.c.id == field_id)
        ).scalar_one_or_none()

    def _advance(self, field_id: str, updated_at: str, times: int = 1) -> None:
        inventory_id = self._inventory_of(field_id)
        if inventory_id is not None:
            advance_configuration(self.db, self.account, inventory_id, updated_at, times)

    def _active(self, field_id: str):
        return (options.c.account_id == self.account, options.c.field_id == field_id, options.c.deleted_at.is_(None))

    def list(self, field_id: str) -> tuple[Option, ...]:
        """Return the field's active options ordered by position, then ID."""
        rows = self.db.execute(
            select(*COLUMNS).where(*self._active(field_id)).order_by(options.c.position, *binary(self.db, options.c.id))
        )
        return tuple(Option(**row._mapping) for row in rows)

    def get(self, field_id: str, option_id: str) -> Option | None:
        row = self.db.execute(select(*COLUMNS).where(*self._active(field_id), options.c.id == option_id)).one_or_none()
        return None if row is None else Option(**row._mapping)

    def next_position(self, field_id: str) -> int:
        return self.db.execute(
            select(func.coalesce(func.max(options.c.position), -1) + 1).where(*self._active(field_id))
        ).scalar_one()

    def create(self, option: Option, *, deleted_at: str | None = None) -> Option:
        self.db.execute(insert(options).values(
            account_id=self.account, id=option.id, field_id=option.field_id, name=option.name, position=option.position,
            created_at=option.created_at, updated_at=option.updated_at, deleted_at=deleted_at,
        ))
        self._advance(option.field_id, option.updated_at)
        return option

    def history(self, inventory_id: str) -> list[tuple[Option, bool]]:
        rows = self.db.execute(
            select(*COLUMNS, options.c.deleted_at).join(
                fields, (fields.c.account_id == options.c.account_id) & (fields.c.id == options.c.field_id)
            ).where(
                options.c.account_id == self.account, fields.c.inventory_id == inventory_id,
                fields.c.deleted_at.is_(None),
            ).order_by(options.c.position, *binary(self.db, options.c.id))
        )
        return [
            (Option(**{name: row._mapping[name] for name in Option.__slots__}), row.deleted_at is None) for row in rows
        ]

    def rename(self, field_id: str, option_id: str, name: str, updated_at: str) -> Option:
        # Like Local, a deleted option can still be renamed by this method; the domain never does.
        row = self.db.execute(
            select(options.c.name).where(
                options.c.account_id == self.account, options.c.field_id == field_id, options.c.id == option_id
            )
        ).one_or_none()
        self.db.execute(
            update(options).where(
                options.c.account_id == self.account, options.c.field_id == field_id, options.c.id == option_id
            ).values(name=name, updated_at=updated_at)
        )
        if row is not None and row.name != name:
            self._advance(field_id, updated_at)
        return self.get(field_id, option_id)

    def tombstone(self, field_id: str, option_id: str, deleted_at: str) -> None:
        changed = self.db.execute(
            update(options).where(*self._active(field_id), options.c.id == option_id)
            .values(name="", deleted_at=deleted_at, updated_at=deleted_at)
        ).rowcount
        self._advance(field_id, deleted_at, changed)

    def tombstone_for_field(self, field_id: str, deleted_at: str) -> None:
        changed = self.db.execute(
            update(options).where(*self._active(field_id)).values(name="", deleted_at=deleted_at, updated_at=deleted_at)
        ).rowcount
        self._advance(field_id, deleted_at, changed)
