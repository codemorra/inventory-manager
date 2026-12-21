"""Object documents of the Local data (``contracts/sync/spec.md`` section 5) and integrity reports.

The projection of an object is built from the Local tables plus the members of its base document that
this version does not know, carried unchanged, so content another version added is never lost. An
object that cannot be published as it is (an active bound attachment without hash, two active cells
for one field, a base that requires capabilities this version lacks) is listed in
``sync_integrity_reports`` until a later projection succeeds.
"""

from collections.abc import Collection

from sqlalchemy.engine import Connection

from inventory_domain import json_values
from inventory_domain.identity import timestamp
from inventory_domain.records import Attachment, Field, Group, Inventory, Item, ItemValue, Option, Template
from inventory_domain.sync.canonical import ContractError
from inventory_domain.sync.projection import (
    MEMBERS, Document, ObjectKind, attachment_document, field_document, group_document, inventory_document,
    item_document, option_document, template_document, tombstone_document,
)

TABLES: dict[str, str] = {
    "group": "inventory_groups", "inventory": "inventories", "field": "inventory_fields",
    "option": "inventory_field_options", "template": "inventory_templates", "item": "inventory_items",
    "attachment": "inventory_attachments",
}
# Problems a projection reports; other problems (missing originals) are reported elsewhere.
PROJECTION_PROBLEMS = ("missing-hash", "duplicate-cell", "unsupported-requires")


class Unpublishable(Exception):
    """The object cannot be published as it is; ``problem`` names why."""

    def __init__(self, problem: str, detail: str) -> None:
        super().__init__(detail)
        self.problem = problem
        self.detail = detail


def _row(connection: Connection, kind: ObjectKind, object_id: str) -> dict | None:
    row = connection.exec_driver_sql(f"SELECT * FROM {TABLES[kind]} WHERE id = ?", (object_id,)).mappings().first()
    return None if row is None else dict(row)


def _cells(connection: Connection, item_id: str) -> tuple[ItemValue, ...]:
    return tuple(
        ItemValue(row["id"], row["field_id"], None if row["value"] is None else json_values.loads(row["value"]), "", "")
        for row in connection.exec_driver_sql(
            "SELECT id, field_id, value FROM inventory_item_values WHERE item_id = ? AND deleted_at IS NULL ORDER BY rowid",
            (item_id,),
        ).mappings()
    )


def _local(connection: Connection, kind: ObjectKind, row: dict) -> Document | None:
    """The document of an active row from its Local columns; ``None`` for a staged upload."""
    stamps = {"created_at": row["created_at"], "updated_at": row["updated_at"]}
    match kind:
        case "group":
            return group_document(Group(row["id"], row["name"], **stamps))
        case "inventory":
            return inventory_document(Inventory(
                row["id"], row["name"], row["description"], row["group_id"], row["configuration_revision"], **stamps,
            ))
        case "field":
            return field_document(Field(
                row["id"], row["inventory_id"], row["name"], row["field_type"], row["max_length"],
                bool(row["is_required"]), bool(row["is_sortable"]), bool(row["reuse_deleted_ids"]),
                row["last_assigned_id"], row["position"], **stamps,
            ), row["order_key"])
        case "option":
            return option_document(Option(row["id"], row["field_id"], row["name"], row["position"], **stamps), row["order_key"])
        case "template":
            return template_document(Template(
                row["id"], row["name"], row["description"], row["revision"], tuple(json_values.loads(row["fields"])),
                **stamps,
            ))
        case "item":
            return item_document(Item(
                row["id"], row["inventory_id"], row["revision"], **stamps, values=_cells(connection, row["id"]),
            ), row["order_key"])
        case "attachment":
            if row["item_id"] is None:
                return None
            return attachment_document(Attachment(
                row["id"], row["inventory_id"], row["field_id"], row["item_id"], row["filename"], row["media_type"],
                row["byte_size"], row["sha256"], **stamps,
            ))


def project(
    connection: Connection, kind: ObjectKind, object_id: str, base: Document | None, supported: Collection[str],
) -> Document | None:
    """The current local document of an object, or ``None`` when it is not synchronized content.

    Args:
        base: The object's base document (confirmed, or the edit base), if any.
        supported: The capabilities this version supports.

    Returns:
        The document with the base's unknown members; a tombstone for a deleted object (or one whose
        row is gone while a base exists); ``None`` for an object that never existed locally or is a
        staged upload.

    Raises:
        Unpublishable: ``missing-hash``, ``duplicate-cell`` or ``unsupported-requires``.
    """
    known_base = base if base is not None and "deleted" not in base and "absent" not in base else None
    if known_base is not None:
        missing = sorted(set(known_base.get("requires", [])) - set(supported))
        if missing:
            raise Unpublishable("unsupported-requires", f"The base requires {', '.join(missing)}.")
    row = _row(connection, kind, object_id)
    if row is None:
        return tombstone_document(kind, object_id) if base is not None else None
    if row["deleted_at"] is not None:
        return tombstone_document(kind, object_id)
    try:
        document = _local(connection, kind, row)
    except ContractError as error:
        if error.code in ("missing-hash", "duplicate-cell"):
            raise Unpublishable(error.code, str(error)) from error
        raise
    if document is None or known_base is None:
        return document
    known = {"kind", "id", *MEMBERS[kind]}
    return {**{member: value for member, value in known_base.items() if member not in known}, **document}


def project_reported(
    connection: Connection, kind: ObjectKind, object_id: str, base: Document | None, supported: Collection[str],
) -> Document | None:
    """:func:`project`, recording an unpublishable object in ``sync_integrity_reports`` (``None`` then).

    A successful projection clears the object's earlier projection problems.
    """
    try:
        document = project(connection, kind, object_id, base, supported)
    except Unpublishable as error:
        connection.exec_driver_sql(
            "DELETE FROM sync_integrity_reports WHERE kind = ? AND object_id = ? AND problem IN (?, ?, ?)",
            (kind, object_id, *PROJECTION_PROBLEMS),
        )
        connection.exec_driver_sql(
            "INSERT INTO sync_integrity_reports (kind, object_id, problem, detail, reported_at) VALUES (?, ?, ?, ?, ?)",
            (kind, object_id, error.problem, error.detail, timestamp()),
        )
        return None
    connection.exec_driver_sql(
        "DELETE FROM sync_integrity_reports WHERE kind = ? AND object_id = ? AND problem IN (?, ?, ?)",
        (kind, object_id, *PROJECTION_PROBLEMS),
    )
    return document
