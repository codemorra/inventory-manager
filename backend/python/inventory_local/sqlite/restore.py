"""Read-only checks of backup databases, ported from ``backups/restore-database.ts``
and the attachment query of ``backups/archive.ts``."""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import TypedDict

from inventory_domain import json_values
from inventory_domain.backups import invalid_backup
from inventory_domain.exchange import read_snapshot
from inventory_domain.templates import parse_template_create
from inventory_domain.validation import name_value
from inventory_domain.views import parse_view_preferences

from ..database import IncompatibleDatabase, Migration, connect, validate_schema
from .store import SqliteStore

INVALID_REVISION = """SELECT 1 FROM inventories WHERE deleted_at IS NULL AND (typeof(configuration_revision) != 'integer' OR configuration_revision < 1 OR configuration_revision > 9007199254740991)
UNION ALL SELECT 1 FROM inventory_items WHERE deleted_at IS NULL AND (typeof(revision) != 'integer' OR revision < 1 OR revision > 9007199254740991)
UNION ALL SELECT 1 FROM inventory_templates WHERE deleted_at IS NULL AND (typeof(revision) != 'integer' OR revision < 1 OR revision > 9007199254740991)
UNION ALL SELECT 1 FROM inventory_views WHERE typeof(revision) != 'integer' OR revision < 1 OR revision > 9007199254740991 LIMIT 1"""
INACTIVE_PARENT = """SELECT 1 FROM inventory_fields f JOIN inventories i ON i.id = f.inventory_id WHERE f.deleted_at IS NULL AND i.deleted_at IS NOT NULL
UNION ALL SELECT 1 FROM inventory_items t JOIN inventories i ON i.id = t.inventory_id WHERE t.deleted_at IS NULL AND i.deleted_at IS NOT NULL
UNION ALL SELECT 1 FROM inventory_field_options o JOIN inventory_fields f ON f.id = o.field_id WHERE o.deleted_at IS NULL AND f.deleted_at IS NOT NULL
UNION ALL SELECT 1 FROM inventory_item_values v JOIN inventory_items t ON t.id = v.item_id JOIN inventory_fields f ON f.id = v.field_id WHERE v.deleted_at IS NULL AND (t.deleted_at IS NOT NULL OR f.deleted_at IS NOT NULL OR t.inventory_id != f.inventory_id)
UNION ALL SELECT 1 FROM inventories i JOIN inventory_groups g ON g.id = i.group_id WHERE i.deleted_at IS NULL AND g.deleted_at IS NOT NULL LIMIT 1"""
ORPHAN = """SELECT a.id FROM inventory_attachments a
JOIN inventory_fields f ON f.id = a.field_id JOIN inventories i ON i.id = a.inventory_id
LEFT JOIN inventory_items t ON t.id = a.item_id
WHERE a.deleted_at IS NULL AND (a.storage_purged != 0 OR f.deleted_at IS NOT NULL OR i.deleted_at IS NOT NULL
  OR f.field_type != 'attachment' OR f.inventory_id != a.inventory_id
  OR (a.item_id IS NOT NULL AND (t.deleted_at IS NOT NULL OR t.inventory_id != a.inventory_id))) LIMIT 1"""


class RestoreCounts(TypedDict):
    inventories: int
    items: int
    attachments: int


def _check_integrity(db: sqlite3.Connection, message: str) -> None:
    if (
        db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
        or db.execute("PRAGMA foreign_key_check").fetchone() is not None
    ):
        raise invalid_backup(message)


def database_files(path: Path) -> list[tuple[str, int, str | None]]:
    """Read the managed files a checked snapshot requires, ordered by identity.

    Unclaimed uploads are included, deleted files are not.

    Raises:
        DomainError: ``invalid_backup_archive`` when integrity or foreign-key checks fail.
        sqlite3.Error: The snapshot cannot be read.
    """
    with closing(connect(path, read_only=True)) as db:
        _check_integrity(db, "The backup database failed its integrity checks.")
        return db.execute(
            "SELECT id, byte_size, sha256 FROM inventory_attachments WHERE deleted_at IS NULL ORDER BY id"
        ).fetchall()


def inspect_restore_database(path: Path, migrations: tuple[Migration, ...]) -> RestoreCounts:
    """Validate an extracted restore database against the installed schema and saved rules.

    Returns:
        Active inventory, row and file counts for the restore preview.

    Raises:
        DomainError: ``invalid_backup_archive`` for an incompatible schema, failed
            integrity checks, invalid saved values or inconsistent lifecycle state.
        sqlite3.Error: SQLite cannot read the file.
    """
    with closing(connect(path, read_only=True)) as db:
        try:
            validate_schema(db, migrations, integrity=False)
        except IncompatibleDatabase as error:
            raise invalid_backup("The backup database schema is incompatible with this application.") from error
        _check_integrity(db, "The restore database failed its integrity checks.")
        inventories = [row[0] for row in db.execute("SELECT id FROM inventories WHERE deleted_at IS NULL")]
        claimed: set[str] = set()
        try:
            with SqliteStore(path, read_only=True).transaction() as tx:
                for inventory_id in inventories:
                    claimed.update(file.id for file in read_snapshot(tx, inventory_id).sources)
            for (name,) in db.execute("SELECT name FROM inventory_groups WHERE deleted_at IS NULL"):
                name_value(name)
            for name, description, fields in db.execute(
                "SELECT name, description, fields FROM inventory_templates WHERE deleted_at IS NULL"
            ):
                parse_template_create({"name": name, "description": description, "fields": json_values.loads(fields)})
            for (preferences,) in db.execute("SELECT preferences FROM inventory_views"):
                parse_view_preferences(json_values.loads(preferences))
        except Exception as error:
            raise invalid_backup("The backup contains invalid saved values, templates or views.") from error
        claimed_count = db.execute(
            "SELECT count(*) FROM inventory_attachments WHERE deleted_at IS NULL AND item_id IS NOT NULL"
        ).fetchone()[0]
        if (
            db.execute(INVALID_REVISION).fetchone() or db.execute(INACTIVE_PARENT).fetchone()
            or claimed_count != len(claimed)
        ):
            raise invalid_backup("The backup contains inconsistent lifecycle or revision state.")
        if db.execute(ORPHAN).fetchone():
            raise invalid_backup("An active attachment has inconsistent ownership.")
        return {
            "inventories": len(inventories),
            "items": db.execute("SELECT count(*) FROM inventory_items WHERE deleted_at IS NULL").fetchone()[0],
            "attachments": db.execute(
                "SELECT count(*) FROM inventory_attachments WHERE deleted_at IS NULL"
            ).fetchone()[0],
        }
