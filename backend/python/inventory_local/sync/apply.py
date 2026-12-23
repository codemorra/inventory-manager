"""Identity-preserving remote apply of server documents into the Local tables.

Documents of a feed page or snapshot are written with their UUIDs and stored values, without today's
input rules, inside one write transaction together with their base documents and the new position.
While the transaction holds a row in ``sync_apply_guard`` the capture triggers mark nothing.

- A marked object (an unconfirmed local change) is not overwritten: its base advances and the
  document the change was made on stays as its edit base, so the next batch merges the local edit
  against it. One that turns out unchanged loses its mark and follows the base (``reconcile``).
- A tombstone that replaces a live base while local changes are pending keeps that base as prior
  document; batches send it for changes that reference the object (``state.keep_prior``).
- An unmarked object whose local projection already equals the document only gets the new base;
  otherwise its row is written and its local revision advances (item, configuration, template), so
  an open draft gets the existing revision conflict.
- A tombstone soft-deletes the row as received, clearing its content as a local deletion does;
  dependants arrive as their own tombstones. Absence never deletes.
- Integer positions of every touched container are renumbered in key order, so the 1.1.0 API order
  equals the business order.
- Cases are stored and their originals protected; a resolved case releases them.
"""

from collections.abc import Collection, Iterable
from dataclasses import dataclass, field

from sqlalchemy.engine import Connection

from inventory_domain import json_values
from inventory_domain.identity import new_id, timestamp
from inventory_domain.sync.canonical import canonical_text
from inventory_domain.sync.projection import Document

from . import state
from .projection import Unpublishable, project

# Table, container column and active order of the ordered kinds.
ORDERED = {
    "item": ("inventory_items", "inventory_id"),
    "field": ("inventory_fields", "inventory_id"),
    "option": ("inventory_field_options", "field_id"),
}


@dataclass(slots=True)
class Applied:
    """What an apply changed: written rows, base-only updates and stored cases."""

    written: int = 0
    based: int = 0
    kept: int = 0
    cases: int = 0
    containers: set[tuple[str, str]] = field(default_factory=set)


def unsupported(documents: Iterable[Document], supported: Collection[str]) -> list[str]:
    """The capabilities named in ``requires`` of any document that this version lacks."""
    missing: set[str] = set()
    for document in documents:
        names = document.get("requires", []) if isinstance(document, dict) else []
        missing.update(name for name in names if isinstance(name, str) and name not in supported)
    return sorted(missing)


def case_attachments(case: Document) -> dict[str, Document]:
    """The attachment documents a case holds whose originals it lists in ``files``, by attachment ID."""
    files = set(case.get("files", []))
    found: dict[str, Document] = {}

    def visit(value: object) -> None:
        if isinstance(value, dict):
            if value.get("kind") == "attachment" and value.get("sha256") in files and isinstance(value.get("id"), str):
                found[value["id"]] = value
            for member in value.values():
                visit(member)
        elif isinstance(value, list):
            for member in value:
                visit(member)

    visit({key: value for key, value in case.items() if key != "files"})
    return found


def apply_documents(
    connection: Connection, documents: list[Document], supported: Collection[str], account_data: dict,
) -> Applied:
    """Apply object documents and cases inside the caller's write transaction.

    Args:
        documents: Object documents, tombstones and case documents, each object once.
        supported: The capabilities this version supports; the caller has refused documents whose
            ``requires`` names others.
        account_data: The binding's ``{id, generation}``, recorded with stored cases.

    Raises:
        ContractError: A received document cannot be stored (the transaction rolls back).
    """
    applied = Applied()
    now = timestamp()
    connection.exec_driver_sql("INSERT INTO sync_apply_guard (singleton) VALUES (1)")
    state.keep_proposed_bases(connection)
    objects = [doc for doc in documents if doc.get("kind") in state.KINDS]
    cases = [doc for doc in documents if doc.get("kind") not in state.KINDS]
    for document in sorted(objects, key=lambda doc: state.KINDS.index(doc["kind"])):
        _apply_object(connection, document, supported, now, applied)
    for case in cases:
        _store_case(connection, case, account_data, now)
        applied.cases += 1
    for kind, container_id in sorted(applied.containers):
        _renumber(connection, kind, container_id)
    # Positions now follow the keys, so the containers need no re-keying at commit.
    connection.exec_driver_sql("DELETE FROM sync_order_dirty")
    connection.exec_driver_sql("DELETE FROM sync_apply_guard")
    return applied


def _is_live(document: Document | None) -> bool:
    return document is not None and document.get("deleted") is not True and document.get("absent") is not True


def _apply_object(
    connection: Connection, document: Document, supported: Collection[str], now: str, applied: Applied,
) -> None:
    kind, object_id = document["kind"], document["id"]
    base = state.base_document(connection, kind, object_id)
    marked = state.mark(connection, kind, object_id)
    if document.get("deleted") is True:
        # Also for a marked object: a mark that turns out unchanged is dropped, its dependants are not.
        state.keep_prior(connection, kind, object_id)
    if marked is not None:
        state.keep_edit_base(
            connection, kind, object_id, base if base is not None else {"kind": kind, "id": object_id, "absent": True},
        )
        state.store_base(connection, document)
        if base is None and _is_live(marked.edit_base):
            state.set_prior(connection, marked.edit_base)
        applied.kept += 1
        return
    try:
        local = project(connection, kind, object_id, document, supported)
    except Unpublishable:
        local = None
    state.store_base(connection, document)
    if base is None and _is_live(local):
        # Proposed here and deleted elsewhere before the device read it: changes were made on what it proposed.
        state.set_prior(connection, local)
    state.settle_proposals(connection, kind, object_id)
    if local is not None and canonical_text(local) == canonical_text(document):
        applied.based += 1
        return
    if document.get("deleted") is True:
        _tombstone(connection, kind, object_id, now)
    else:
        _write(connection, document, now, applied)
    applied.written += 1


def differing_base(
    connection: Connection, kind: str, object_id: str, supported: Collection[str],
) -> tuple[bool, Document | None]:
    """Whether the object's local content differs from its confirmed base, and that base.

    Without a base the object differs unless it is deleted locally.
    """
    base = state.base_document(connection, kind, object_id)
    try:
        local = project(connection, kind, object_id, base, supported)
    except Unpublishable:
        local = {}
    if local is None:
        return False, base
    if base is None:
        return local.get("deleted") is not True, None
    return canonical_text(local) != canonical_text(base), base


def returning_attachments(
    connection: Connection, objects: Iterable[tuple[str, str]], supported: Collection[str],
) -> list[Document]:
    """The confirmed documents of the attachments among ``objects`` that ``reconcile`` would write live.

    Marks are not checked: the caller names only objects that have none or are about to lose it.
    """
    found = []
    for kind, object_id in objects:
        if kind != "attachment":
            continue
        differs, base = differing_base(connection, kind, object_id, supported)
        if differs and base is not None and base.get("deleted") is not True:
            found.append(base)
    return found


def reconcile(connection: Connection, objects: Iterable[tuple[str, str]], supported: Collection[str]) -> int:
    """Return unmarked objects whose local content differs from their confirmed base to that base.

    After a batch the server may keep its confirmed state for a proposed change (withheld into a case,
    which keeps the proposed alternative) without publishing anything; the local rows then follow the
    confirmed state. So does an object that was marked during a remote apply but is unchanged. An
    object the server never confirmed is deleted locally. Runs inside the caller's write transaction;
    returns how many objects changed. The caller provides the originals of ``returning_attachments``.
    """
    applied = Applied()
    now = timestamp()
    connection.exec_driver_sql("INSERT INTO sync_apply_guard (singleton) VALUES (1)")
    for kind, object_id in sorted(set(objects), key=lambda pair: (state.KINDS.index(pair[0]), pair[1])):
        if state.mark(connection, kind, object_id) is not None:
            continue
        differs, base = differing_base(connection, kind, object_id, supported)
        if not differs:
            continue
        if base is None or base.get("deleted") is True:
            _tombstone(connection, kind, object_id, now)
        else:
            _write(connection, base, now, applied)
        applied.written += 1
    for kind, container_id in sorted(applied.containers):
        _renumber(connection, kind, container_id)
    connection.exec_driver_sql("DELETE FROM sync_order_dirty")
    connection.exec_driver_sql("DELETE FROM sync_apply_guard")
    return applied.written


def write_local(connection: Connection, documents: Iterable[Document]) -> int:
    """Write documents into the Local tables as a local change inside the caller's write transaction.

    The capture triggers mark them and advance the change clock, so the next batch proposes them
    against the base. An object with an unconfirmed local change keeps that newer change. Returns how
    many objects were written.
    """
    applied = Applied()
    now = timestamp()
    for document in sorted(documents, key=lambda doc: (state.KINDS.index(doc["kind"]), doc["id"])):
        if state.mark(connection, document["kind"], document["id"]) is not None:
            continue
        if document.get("deleted") is True:
            _tombstone(connection, document["kind"], document["id"], now)
        else:
            _write(connection, document, now, applied)
        applied.written += 1
    for kind, container_id in sorted(applied.containers):
        _renumber(connection, kind, container_id)
    # Positions follow the written keys; re-keying from positions at commit would move them.
    connection.exec_driver_sql("DELETE FROM sync_order_dirty")
    return applied.written


def _write(connection: Connection, doc: Document, now: str, applied: Applied) -> None:
    kind, object_id = doc["kind"], doc["id"]

    def upsert(table: str, values: dict, on_update: str = "") -> None:
        columns = ", ".join(values)
        # An update keeps the position until the container is renumbered: SQLite ignores the trigger's
        # INSERT OR IGNORE into sync_order_dirty inside the DO UPDATE of an upsert.
        updates = ", ".join(
            f"{column} = excluded.{column}" for column in values if column not in ("id", "created_at", "position")
        )
        connection.exec_driver_sql(
            f"""INSERT INTO {table} ({columns}) VALUES ({", ".join("?" * len(values))})
            ON CONFLICT (id) DO UPDATE SET {updates}{on_update}""",
            tuple(values.values()),
        )

    stamps = {"id": object_id, "created_at": now, "updated_at": now, "deleted_at": None}
    match kind:
        case "group":
            upsert("inventory_groups", {**stamps, "name": doc["name"]})
        case "inventory":
            upsert("inventories", {**stamps, "name": doc["name"], "description": doc["description"], "group_id": doc["group_id"]})
        case "field":
            upsert("inventory_fields", {
                **stamps, "inventory_id": doc["inventory_id"], "name": doc["name"], "field_type": doc["field_type"],
                "max_length": doc["max_length"], "position": 0, "is_required": int(doc["is_required"]),
                "is_sortable": int(doc["is_sortable"]), "reuse_deleted_ids": int(doc["reuse_deleted_ids"]),
                "last_assigned_id": doc["last_assigned_id"], "order_key": doc["order_key"],
            })
            applied.containers.add(("field", doc["inventory_id"]))
        case "option":
            upsert("inventory_field_options", {
                **stamps, "field_id": doc["field_id"], "name": doc["name"], "position": 0, "order_key": doc["order_key"],
            })
            applied.containers.add(("option", doc["field_id"]))
        case "template":
            upsert(
                "inventory_templates", {**stamps, "name": doc["name"], "description": doc["description"],
                                        "fields": json_values.dumps(doc["fields"])},
                ", revision = inventory_templates.revision + 1",
            )
        case "item":
            upsert(
                "inventory_items", {**stamps, "inventory_id": doc["inventory_id"], "position": 0, "order_key": doc["order_key"]},
                ", revision = inventory_items.revision + 1",
            )
            _write_cells(connection, object_id, doc["cells"], now)
            applied.containers.add(("item", doc["inventory_id"]))
        case "attachment":
            upsert("inventory_attachments", {
                **stamps, "inventory_id": doc["inventory_id"], "field_id": doc["field_id"], "item_id": doc["item_id"],
                "filename": doc["filename"], "media_type": doc["media_type"], "byte_size": doc["byte_size"],
                "sha256": doc["sha256"], "storage_purged": 0,
            })


def _write_cells(connection: Connection, item_id: str, cells: dict, now: str) -> None:
    """Make the item's active cells exactly ``cells``; unchanged cells keep their rows."""
    kept: set[str] = set()
    rows = connection.exec_driver_sql(
        "SELECT id, field_id, value FROM inventory_item_values WHERE item_id = ? AND deleted_at IS NULL ORDER BY rowid",
        (item_id,),
    ).all()
    for row_id, field_id, value in rows:
        current = None if value is None else json_values.loads(value)
        if field_id in cells and field_id not in kept and canonical_text(current) == canonical_text(cells[field_id]):
            kept.add(field_id)
            continue
        connection.exec_driver_sql(
            "UPDATE inventory_item_values SET value = NULL, updated_at = ?, deleted_at = ? WHERE id = ?", (now, now, row_id),
        )
    added = [
        (new_id(), item_id, field_id, json_values.dumps(value), now, now)
        for field_id, value in cells.items() if field_id not in kept
    ]
    if added:
        connection.exec_driver_sql(
            "INSERT INTO inventory_item_values (id, item_id, field_id, value, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            added,
        )


# Soft deletions as a local deletion writes them: content cleared, identity kept.
TOMBSTONES = {
    "group": ("UPDATE inventory_groups SET name = '', deleted_at = ?, updated_at = ? WHERE id = ? AND deleted_at IS NULL",),
    "inventory": (
        "DELETE FROM inventory_views WHERE inventory_id = ?",
        """UPDATE inventories SET name = '', description = NULL, group_id = NULL, deleted_at = ?, updated_at = ?
        WHERE id = ? AND deleted_at IS NULL""",
    ),
    "field": ("UPDATE inventory_fields SET name = '', deleted_at = ?, updated_at = ? WHERE id = ? AND deleted_at IS NULL",),
    "option": (
        "UPDATE inventory_field_options SET name = '', deleted_at = ?, updated_at = ? WHERE id = ? AND deleted_at IS NULL",
    ),
    "template": (
        """UPDATE inventory_templates SET revision = revision + 1, deleted_at = ?, updated_at = ?
        WHERE id = ? AND deleted_at IS NULL""",
    ),
    "item": (
        """UPDATE inventory_item_values SET value = NULL, deleted_at = ?, updated_at = ?
        WHERE item_id = ? AND deleted_at IS NULL""",
        """UPDATE inventory_items SET revision = revision + 1, deleted_at = ?, updated_at = ?
        WHERE id = ? AND deleted_at IS NULL""",
    ),
    "attachment": (
        """UPDATE inventory_attachments SET filename = '', media_type = '', byte_size = 0, sha256 = NULL,
        deleted_at = ?, updated_at = ? WHERE id = ? AND deleted_at IS NULL""",
    ),
}


def _tombstone(connection: Connection, kind: str, object_id: str, now: str) -> None:
    for statement in TOMBSTONES[kind]:
        parameters = (object_id,) if statement.startswith("DELETE") else (now, now, object_id)
        connection.exec_driver_sql(statement, parameters)


def _renumber(connection: Connection, kind: str, container_id: str) -> None:
    """Give the container's active rows positions 0, 1, … in key order, changing only differing ones."""
    table, container = ORDERED[kind]
    rows = connection.exec_driver_sql(
        f"SELECT id, position FROM {table} WHERE {container} = ? AND deleted_at IS NULL ORDER BY order_key, id",
        (container_id,),
    ).all()
    changed = [(index, row_id) for index, (row_id, position) in enumerate(rows) if position != index]
    if changed:
        connection.exec_driver_sql(f"UPDATE {table} SET position = ? WHERE id = ?", changed)


def _store_case(connection: Connection, case: Document, account_data: dict, now: str) -> None:
    case_id = case["id"]
    connection.exec_driver_sql(
        """INSERT INTO sync_cases (id, account_data_id, generation, version, status, document, stored_at)
        VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET version = excluded.version,
        status = excluded.status, document = excluded.document, stored_at = excluded.stored_at""",
        (case_id, account_data["id"], account_data["generation"], case["version"], case["status"],
         canonical_text(case), now),
    )
    connection.exec_driver_sql(
        "DELETE FROM sync_protected_originals WHERE holder_kind = 'case' AND holder_id = ?", (case_id,)
    )
    if case.get("status") != "open":
        return
    protected = [
        (attachment_id, doc["sha256"], doc["byte_size"], case_id)
        for attachment_id, doc in case_attachments(case).items()
    ]
    if protected:
        connection.exec_driver_sql(
            """INSERT INTO sync_protected_originals (attachment_id, sha256, byte_size, holder_kind, holder_id)
            VALUES (?, ?, ?, 'case', ?)""",
            protected,
        )
