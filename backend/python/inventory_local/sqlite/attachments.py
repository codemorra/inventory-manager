"""Managed file metadata rows."""

from collections.abc import Iterable

from sqlalchemy.engine import Connection

from inventory_domain.records import Attachment


COLUMNS = """id, inventory_id, field_id, item_id, filename, media_type, byte_size, sha256,
created_at, updated_at"""
# Clearing the metadata keeps tombstones free of user content; the purge flag
# stays unset so storage cleanup can still find and remove the original.
REMOVE = """UPDATE inventory_attachments SET filename = '', media_type = '', byte_size = 0,
sha256 = NULL, updated_at = ?, deleted_at = ?"""
# Deleted attachments whose original may go. Sync still needs those an operation or a case holds, and
# those deleted elsewhere while a local change made with them is pending: a conflict may bring them back.
PURGEABLE = """storage_purged = 0 AND deleted_at IS NOT NULL AND id NOT IN (
SELECT attachment_id FROM sync_protected_originals
UNION SELECT object_id FROM sync_base WHERE kind = 'attachment' AND prior_document IS NOT NULL)"""


class SqliteAttachments:
    def __init__(self, connection: Connection):
        self.db = connection

    def get(self, inventory_id: str, field_id: str, attachment_id: str) -> Attachment | None:
        row = self.db.exec_driver_sql(
            f"""SELECT {COLUMNS} FROM inventory_attachments
            WHERE id = ? AND inventory_id = ? AND field_id = ?
            AND deleted_at IS NULL AND storage_purged = 0""",
            (attachment_id, inventory_id, field_id),
        ).mappings().one_or_none()
        return None if row is None else Attachment(**row)

    def for_item(self, item_id: str) -> tuple[Attachment, ...]:
        """Return the row's claimed files in insertion order."""
        return tuple(Attachment(**row) for row in self.db.exec_driver_sql(
            f"""SELECT {COLUMNS} FROM inventory_attachments
            WHERE item_id = ? AND deleted_at IS NULL ORDER BY rowid""",
            (item_id,),
        ).mappings())

    def add(self, attachment: Attachment) -> Attachment:
        row = self.db.exec_driver_sql(
            f"""INSERT INTO inventory_attachments
            (id, inventory_id, field_id, item_id, filename, media_type, byte_size, sha256,
            created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING {COLUMNS}""",
            (
                attachment.id, attachment.inventory_id, attachment.field_id, attachment.item_id,
                attachment.filename, attachment.media_type, attachment.byte_size, attachment.sha256,
                attachment.created_at, attachment.updated_at,
            ),
        ).mappings().one()
        return Attachment(**row)

    def for_inventory(self, inventory_id: str) -> list[Attachment]:
        return [Attachment(**row) for row in self.db.exec_driver_sql(
            f"SELECT {COLUMNS} FROM inventory_attachments WHERE inventory_id = ? AND deleted_at IS NULL",
            (inventory_id,),
        ).mappings()]

    def claim(self, inventory_id: str, field_id: str, item_id: str, attachment_id: str, updated_at: str) -> bool:
        # Only a newly bound file is written in the reference, which touches its timestamp.
        return self.db.exec_driver_sql(
            """UPDATE inventory_attachments
            SET updated_at = CASE WHEN item_id IS NULL THEN ? ELSE updated_at END, item_id = ?
            WHERE id = ? AND inventory_id = ? AND field_id = ?
            AND deleted_at IS NULL AND storage_purged = 0 AND (item_id IS NULL OR item_id = ?)""",
            (updated_at, item_id, attachment_id, inventory_id, field_id, item_id),
        ).rowcount == 1

    def claimed_by(self, item_id: str) -> list[str]:
        return list(self.db.exec_driver_sql(
            "SELECT id FROM inventory_attachments WHERE item_id = ? AND deleted_at IS NULL", (item_id,)
        ).scalars())

    def remove(self, attachment_ids: Iterable[str], deleted_at: str) -> None:
        parameters = [(deleted_at, deleted_at, attachment_id) for attachment_id in attachment_ids]
        if parameters:
            self.db.exec_driver_sql(f"{REMOVE} WHERE id = ?", parameters)

    def remove_for_item(self, item_id: str, deleted_at: str) -> None:
        self.db.exec_driver_sql(
            f"{REMOVE} WHERE item_id = ? AND deleted_at IS NULL", (deleted_at, deleted_at, item_id)
        )

    def remove_for_field(self, field_id: str, deleted_at: str) -> None:
        self.db.exec_driver_sql(
            f"{REMOVE} WHERE field_id = ? AND deleted_at IS NULL", (deleted_at, deleted_at, field_id)
        )

    def expire_unclaimed(self, created_before: str, deleted_at: str) -> None:
        self.db.exec_driver_sql(
            f"{REMOVE} WHERE item_id IS NULL AND created_at < ? AND deleted_at IS NULL",
            (deleted_at, deleted_at, created_before),
        )

    def unpurged_deleted(self) -> list[str]:
        """Deleted attachments whose original may go: none that sync still needs."""
        return list(self.db.exec_driver_sql(f"SELECT id FROM inventory_attachments WHERE {PURGEABLE}").scalars())

    def purgeable(self, attachment_id: str) -> bool:
        """Whether the original of the attachment may still go (see ``unpurged_deleted``)."""
        return self.db.exec_driver_sql(
            f"SELECT 1 FROM inventory_attachments WHERE id = ? AND {PURGEABLE}", (attachment_id,)
        ).first() is not None

    def mark_purged(self, attachment_id: str) -> None:
        self.db.exec_driver_sql(
            "UPDATE inventory_attachments SET storage_purged = 1 WHERE id = ?", (attachment_id,)
        )

    def known(self, attachment_id: str) -> bool:
        """Whether an attachment record or a sync protection references the original."""
        return self.db.exec_driver_sql(
            """SELECT 1 FROM inventory_attachments WHERE id = ?
            UNION ALL SELECT 1 FROM sync_protected_originals WHERE attachment_id = ?""",
            (attachment_id, attachment_id),
        ).first() is not None
