"""Managed file metadata rows of one account.

An attachment with a hash holds the account's stored original through an ``attachment`` reference
(``inventory_server.files``), written and dropped in the same transaction as the row; an attachment
whose original the server does not hold is refused.
"""

from collections.abc import Iterable

from sqlalchemy import Connection, case, insert, select, update

from inventory_domain.records import Attachment

from ..files import add_reference, remove_references
from ..schema import inventory_attachments as attachments
from .common import binary, next_ordinal

COLUMNS = (
    attachments.c.id, attachments.c.inventory_id, attachments.c.field_id, attachments.c.item_id, attachments.c.filename,
    attachments.c.media_type, attachments.c.byte_size, attachments.c.sha256, attachments.c.created_at,
    attachments.c.updated_at,
)


class ServerAttachments:
    def __init__(self, connection: Connection, account_id: str):
        self.db = connection
        self.account = account_id

    def _where(self, *conditions):
        return (attachments.c.account_id == self.account, *conditions)

    def _remove(self, deleted_at: str, *conditions) -> None:
        removed = self.db.execute(select(attachments.c.id).where(*self._where(*conditions))).scalars().all()
        remove_references(self.db, self.account, "attachment", removed)
        # Clearing the metadata keeps tombstones free of user content; the purge flag stays unset as in Local,
        # whose port contract it is; on the server the dropped reference lets file cleanup release the original.
        self.db.execute(
            update(attachments).where(*self._where(*conditions)).values(
                filename="", media_type="", byte_size=0, sha256=None, updated_at=deleted_at, deleted_at=deleted_at
            )
        )

    def get(self, inventory_id: str, field_id: str, attachment_id: str) -> Attachment | None:
        row = self.db.execute(select(*COLUMNS).where(*self._where(
            attachments.c.id == attachment_id, attachments.c.inventory_id == inventory_id,
            attachments.c.field_id == field_id, attachments.c.deleted_at.is_(None), attachments.c.storage_purged == 0,
        ))).one_or_none()
        return None if row is None else Attachment(**row._mapping)

    def for_item(self, item_id: str) -> tuple[Attachment, ...]:
        """Return the row's claimed files in insertion order."""
        rows = self.db.execute(
            select(*COLUMNS).where(*self._where(attachments.c.item_id == item_id, attachments.c.deleted_at.is_(None)))
            .order_by(attachments.c.ordinal)
        )
        return tuple(Attachment(**row._mapping) for row in rows)

    def add(self, attachment: Attachment) -> Attachment:
        """Insert the row and hold its original.

        Raises:
            FileError: ``file_not_found`` or ``hash_mismatch`` when the server does not hold the original.
        """
        if attachment.sha256 is not None:
            add_reference(self.db, self.account, attachment.sha256, "attachment", attachment.id, attachment.byte_size)
        self.db.execute(insert(attachments).values(
            account_id=self.account, id=attachment.id, inventory_id=attachment.inventory_id,
            field_id=attachment.field_id, item_id=attachment.item_id, filename=attachment.filename,
            media_type=attachment.media_type, byte_size=attachment.byte_size, sha256=attachment.sha256,
            created_at=attachment.created_at, updated_at=attachment.updated_at,
            ordinal=next_ordinal(self.db, attachments, self.account),
        ))
        row = self.db.execute(select(*COLUMNS).where(*self._where(attachments.c.id == attachment.id))).one()
        return Attachment(**row._mapping)

    def for_inventory(self, inventory_id: str) -> list[Attachment]:
        rows = self.db.execute(
            select(*COLUMNS).where(*self._where(
                attachments.c.inventory_id == inventory_id, attachments.c.deleted_at.is_(None)
            )).order_by(attachments.c.ordinal)
        )
        return [Attachment(**row._mapping) for row in rows]

    def claim(self, inventory_id: str, field_id: str, item_id: str, attachment_id: str, updated_at: str) -> bool:
        # Only a newly bound file is written, which touches its timestamp.
        free = attachments.c.item_id.is_(None)
        return self.db.execute(
            update(attachments).where(*self._where(
                attachments.c.id == attachment_id, attachments.c.inventory_id == inventory_id,
                attachments.c.field_id == field_id, attachments.c.deleted_at.is_(None),
                attachments.c.storage_purged == 0, free | (attachments.c.item_id == item_id),
            )).values(updated_at=case((free, updated_at), else_=attachments.c.updated_at), item_id=item_id)
        ).rowcount == 1

    def claimed_by(self, item_id: str) -> list[str]:
        return list(self.db.execute(
            select(attachments.c.id).where(*self._where(attachments.c.item_id == item_id, attachments.c.deleted_at.is_(None)))
            .order_by(attachments.c.ordinal)
        ).scalars())

    def remove(self, attachment_ids: Iterable[str], deleted_at: str) -> None:
        ids = list(attachment_ids)
        if ids:
            self._remove(deleted_at, attachments.c.id.in_(ids))

    def remove_for_item(self, item_id: str, deleted_at: str) -> None:
        self._remove(deleted_at, attachments.c.item_id == item_id, attachments.c.deleted_at.is_(None))

    def remove_for_field(self, field_id: str, deleted_at: str) -> None:
        self._remove(deleted_at, attachments.c.field_id == field_id, attachments.c.deleted_at.is_(None))

    def expire_unclaimed(self, created_before: str, deleted_at: str) -> None:
        self._remove(
            deleted_at, attachments.c.item_id.is_(None), binary(self.db, attachments.c.created_at)[0] < created_before,
            attachments.c.deleted_at.is_(None),
        )

    def unpurged_deleted(self) -> list[str]:
        return list(self.db.execute(
            select(attachments.c.id).where(*self._where(attachments.c.storage_purged == 0, attachments.c.deleted_at.is_not(None)))
            .order_by(attachments.c.ordinal)
        ).scalars())

    def mark_purged(self, attachment_id: str) -> None:
        self.db.execute(update(attachments).where(*self._where(attachments.c.id == attachment_id)).values(storage_purged=1))

    def known(self, attachment_id: str) -> bool:
        return self.db.execute(select(attachments.c.id).where(*self._where(attachments.c.id == attachment_id))).first() is not None
