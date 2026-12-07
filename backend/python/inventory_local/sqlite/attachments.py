"""Managed file metadata rows."""

from collections.abc import Iterable

from sqlalchemy.engine import Connection

from inventory_domain.records import Attachment


COLUMNS = """id, inventory_id, field_id, item_id, filename, media_type, byte_size, sha256,
created_at, updated_at"""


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

    def claim(self, inventory_id: str, field_id: str, item_id: str, attachment_id: str) -> bool:
        return self.db.exec_driver_sql(
            """UPDATE inventory_attachments SET item_id = ?
            WHERE id = ? AND inventory_id = ? AND field_id = ?
            AND deleted_at IS NULL AND storage_purged = 0 AND (item_id IS NULL OR item_id = ?)""",
            (item_id, attachment_id, inventory_id, field_id, item_id),
        ).rowcount == 1

    def claimed_by(self, item_id: str) -> list[str]:
        return list(self.db.exec_driver_sql(
            "SELECT id FROM inventory_attachments WHERE item_id = ? AND deleted_at IS NULL", (item_id,)
        ).scalars())

    def remove(self, attachment_ids: Iterable[str], deleted_at: str) -> None:
        # Clearing the metadata keeps tombstones free of user content; the purge flag
        # stays unset so storage cleanup can still find and remove the original.
        parameters = [(deleted_at, deleted_at, attachment_id) for attachment_id in attachment_ids]
        if parameters:
            self.db.exec_driver_sql(
                """UPDATE inventory_attachments SET filename = '', media_type = '', byte_size = 0,
                sha256 = NULL, updated_at = ?, deleted_at = ? WHERE id = ?""",
                parameters,
            )
