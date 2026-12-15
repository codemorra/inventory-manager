"""Row and cell persistence of one account."""

from collections.abc import Iterable

from sqlalchemy import Connection, func, insert, select, update

from inventory_domain import json_values
from inventory_domain.identity import new_id
from inventory_domain.json_values import JSONValue
from inventory_domain.records import Item, ItemValue

from ..schema import inventory_item_values as values, inventory_items as items
from .attachments import ServerAttachments
from .common import binary, next_ordinal

COLUMNS = (items.c.id, items.c.inventory_id, items.c.revision, items.c.created_at, items.c.updated_at)


class ServerItems:
    def __init__(self, connection: Connection, account_id: str):
        self.db = connection
        self.account = account_id
        self.attachments = ServerAttachments(connection, account_id)

    def _active(self, inventory_id: str):
        return (items.c.account_id == self.account, items.c.inventory_id == inventory_id, items.c.deleted_at.is_(None))

    def _item(self, row) -> Item:
        """Decode the stored JSON cells in insertion order and attach the claimed files."""
        cells = self.db.execute(
            select(values.c.id, values.c.field_id, values.c.value, values.c.created_at, values.c.updated_at).where(
                values.c.account_id == self.account, values.c.item_id == row.id, values.c.deleted_at.is_(None)
            ).order_by(values.c.ordinal)
        )
        cells = tuple(
            ItemValue(
                cell.id, cell.field_id, None if cell.value is None else json_values.loads(cell.value),
                cell.created_at, cell.updated_at,
            ) for cell in cells
        )
        return Item(**row._mapping, values=cells, attachments=self.attachments.for_item(row.id))

    def list(self, inventory_id: str) -> list[Item]:
        created, identity = binary(self.db, items.c.created_at, items.c.id)
        rows = self.db.execute(
            select(*COLUMNS).where(*self._active(inventory_id)).order_by(items.c.position, created.desc(), identity)
        )
        return [self._item(row) for row in rows]

    def get(self, inventory_id: str, item_id: str) -> Item | None:
        row = self.db.execute(select(*COLUMNS).where(*self._active(inventory_id), items.c.id == item_id)).one_or_none()
        return None if row is None else self._item(row)

    def revisions(self, inventory_id: str) -> dict[str, int]:
        return dict(self.db.execute(select(items.c.id, items.c.revision).where(*self._active(inventory_id))).all())

    def advance_revision(self, inventory_id: str, item_id: str, expected: int, limit: int, updated_at: str) -> bool:
        return self.db.execute(
            update(items).where(
                *self._active(inventory_id), items.c.id == item_id, items.c.revision == expected, items.c.revision < limit
            ).values(revision=items.c.revision + 1, updated_at=updated_at)
        ).rowcount == 1

    def create(self, inventory_id: str, item_id: str, created_at: str, *, first: bool = False) -> None:
        edge = self.db.execute(
            select(func.min(items.c.position) if first else func.max(items.c.position)).where(*self._active(inventory_id))
        ).scalar_one()
        if first:
            position = (1 if edge is None else edge) - 1
        else:
            position = (-1 if edge is None else edge) + 1
        self.db.execute(insert(items).values(
            account_id=self.account, id=item_id, inventory_id=inventory_id, created_at=created_at,
            updated_at=created_at, position=position,
        ))

    def import_row(self, inventory_id: str, item_id: str, created_at: str, updated_at: str) -> None:
        self.db.execute(insert(items).values(
            account_id=self.account, id=item_id, inventory_id=inventory_id, created_at=created_at, updated_at=updated_at,
        ))

    def reorder(self, item_ids: list[str], updated_at: str) -> None:
        for position, item_id in enumerate(item_ids):
            self.db.execute(
                update(items).where(items.c.account_id == self.account, items.c.id == item_id)
                .values(position=position, updated_at=updated_at)
            )

    def ids_by_creation(self, inventory_id: str) -> list[str]:
        return list(self.db.execute(
            select(items.c.id).where(*self._active(inventory_id)).order_by(*binary(self.db, items.c.created_at, items.c.id))
        ).scalars())

    def advance_all_revisions(self, inventory_id: str, updated_at: str) -> None:
        self.db.execute(
            update(items).where(*self._active(inventory_id)).values(revision=items.c.revision + 1, updated_at=updated_at)
        )

    def clear_values(self, item_id: str, deleted_at: str, keep_field_ids: Iterable[str]) -> None:
        self.db.execute(
            update(values).where(
                values.c.account_id == self.account, values.c.item_id == item_id, values.c.deleted_at.is_(None),
                values.c.field_id.not_in(list(keep_field_ids)),
            ).values(value=None, updated_at=deleted_at, deleted_at=deleted_at)
        )

    def add_value(self, item_id: str, field_id: str, value: JSONValue, created_at: str) -> None:
        self.db.execute(insert(values).values(
            account_id=self.account, id=new_id(), item_id=item_id, field_id=field_id, value=json_values.dumps(value),
            created_at=created_at, updated_at=created_at, ordinal=next_ordinal(self.db, values, self.account),
        ))

    def assigned_numbers(self, field_id: str) -> list[int | float]:
        # Like the reference, every numeric value reserves its number, not only integers. Decoding here keeps
        # the rule independent of a database's JSON functions.
        stored = self.db.execute(
            select(values.c.value).join(
                items, (items.c.account_id == values.c.account_id) & (items.c.id == values.c.item_id)
            ).where(
                values.c.account_id == self.account, values.c.field_id == field_id, values.c.deleted_at.is_(None),
                items.c.deleted_at.is_(None), values.c.value.is_not(None),
            )
        ).scalars()
        numbers = [json_values.loads(text) for text in stored]
        return sorted(number for number in numbers if isinstance(number, (int, float)) and not isinstance(number, bool))

    def tombstone(self, inventory_id: str, item_id: str, deleted_at: str) -> None:
        self.db.execute(
            update(items).where(*self._active(inventory_id), items.c.id == item_id)
            .values(deleted_at=deleted_at, updated_at=deleted_at)
        )

    def clear_field(self, field_id: str, deleted_at: str, *, advance_revisions: bool) -> None:
        if advance_revisions:
            holders = select(values.c.item_id).where(
                values.c.account_id == self.account, values.c.field_id == field_id, values.c.deleted_at.is_(None)
            )
            self.db.execute(
                update(items).where(
                    items.c.account_id == self.account, items.c.deleted_at.is_(None), items.c.id.in_(holders)
                ).values(revision=items.c.revision + 1, updated_at=deleted_at)
            )
        self.db.execute(
            update(values).where(
                values.c.account_id == self.account, values.c.field_id == field_id, values.c.deleted_at.is_(None)
            ).values(value=None, updated_at=deleted_at, deleted_at=deleted_at)
        )

    def tombstone_all(self, inventory_id: str, deleted_at: str) -> None:
        members = select(items.c.id).where(items.c.account_id == self.account, items.c.inventory_id == inventory_id)
        self.db.execute(
            update(values).where(
                values.c.account_id == self.account, values.c.deleted_at.is_(None), values.c.item_id.in_(members)
            ).values(value=None, updated_at=deleted_at, deleted_at=deleted_at)
        )
        self.db.execute(
            update(items).where(*self._active(inventory_id))
            .values(revision=items.c.revision + 1, updated_at=deleted_at, deleted_at=deleted_at)
        )
