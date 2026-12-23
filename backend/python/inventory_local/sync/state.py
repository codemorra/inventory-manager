"""The sync state tables of the Local database: binding, confirmed base, marks, operations and cases.

Every function runs inside a caller's write transaction, so the state changes together with what it
describes (``backend/python/README.md`` "Sync client").
"""

import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy.engine import Connection

from inventory_domain.sync.canonical import canonical_text, content_hash, parse_message
from inventory_domain.sync.projection import Document

KINDS = ("group", "inventory", "field", "option", "template", "item", "attachment")
CASE_KINDS = ("integrity", "creation", "deletion", "content", "number")


@dataclass(frozen=True, slots=True)
class Binding:
    """The binding to one account data generation of one server."""

    origin: str
    account_data_id: str
    generation: int
    device_id: str
    state: str
    reason: str | None
    missing: list[str] | None
    cursor: str | None
    position: int
    last_sequence: int


@dataclass(frozen=True, slots=True)
class Mark:
    kind: str
    object_id: str
    counter: int
    # The document the local change was made on, when the base advanced meanwhile.
    edit_base: Document | None


@dataclass(frozen=True, slots=True)
class Operation:
    sequence: int
    payload: dict[str, Any]
    payload_sha256: str
    state: str
    answer: dict[str, Any] | None


def parse(text: str) -> Any:
    """Parse stored canonical text strictly, as a received message is parsed."""
    return parse_message(text.encode("utf-8"))


@dataclass(frozen=True, slots=True)
class Replacement:
    """A replacement of the server's account data this device started (``sync_replacement``)."""

    id: str
    origin: str
    device_id: str
    account_data_id: str
    generation: int
    head: int
    horizon: int
    phase: str


def replacement(connection: Connection) -> Replacement | None:
    row = connection.exec_driver_sql(
        "SELECT id, origin, device_id, account_data_id, generation, head, horizon, phase FROM sync_replacement"
    ).first()
    return None if row is None else Replacement(*row)


def binding(connection: Connection) -> Binding | None:
    row = connection.exec_driver_sql(
        """SELECT origin, account_data_id, generation, device_id, state, reason, missing, cursor, position,
        last_sequence FROM sync_binding"""
    ).first()
    if row is None:
        return None
    return Binding(*row[:6], None if row.missing is None else json.loads(row.missing), *row[7:])


def create_binding(
    connection: Connection, origin: str, account_data: dict, device_id: str, last_sequence: int, bound_at: str,
) -> None:
    """Bind to fresh sync state: earlier marks, base, operations and the position are dropped.

    Stored cases and their protected originals stay as local conflict records.
    """
    for statement in (
        "DELETE FROM sync_marks", "DELETE FROM sync_base", "DELETE FROM sync_operations",
        "DELETE FROM sync_protected_originals WHERE holder_kind = 'operation'", "DELETE FROM sync_binding",
    ):
        connection.exec_driver_sql(statement)
    connection.exec_driver_sql(
        """INSERT INTO sync_binding (singleton, origin, account_data_id, generation, device_id, bound_at, state,
        position, last_sequence) VALUES (1, ?, ?, ?, ?, ?, 'active', 0, ?)""",
        (origin, account_data["id"], account_data["generation"], device_id, bound_at, last_sequence),
    )


def set_state(connection: Connection, state: str, reason: str | None = None, missing: list[str] | None = None) -> None:
    connection.exec_driver_sql(
        "UPDATE sync_binding SET state = ?, reason = ?, missing = ?",
        (state, reason, None if missing is None else json.dumps(missing)),
    )


def set_position(connection: Connection, cursor: str, position: int) -> None:
    connection.exec_driver_sql("UPDATE sync_binding SET cursor = ?, position = ?", (cursor, position))


def base_document(connection: Connection, kind: str, object_id: str) -> Document | None:
    text = connection.exec_driver_sql(
        "SELECT document FROM sync_base WHERE kind = ? AND object_id = ?", (kind, object_id)
    ).scalar()
    return None if text is None else parse(text)


def store_base(connection: Connection, document: Document) -> None:
    text = canonical_text(document)
    connection.exec_driver_sql(
        """INSERT INTO sync_base (kind, object_id, document, content_hash, deleted) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (kind, object_id) DO UPDATE SET document = excluded.document,
        content_hash = excluded.content_hash, deleted = excluded.deleted""",
        (document["kind"], document["id"], text, content_hash(document), int(document.get("deleted") is True)),
    )


def keep_prior(connection: Connection, kind: str, object_id: str) -> None:
    """Before a remote deletion replaces a live base while local changes are pending, keep that base as
    the object's prior document (the first one stays): those changes were made on it."""
    connection.exec_driver_sql(
        """UPDATE sync_base SET prior_document = document WHERE kind = ? AND object_id = ? AND deleted = 0
        AND prior_document IS NULL
        AND (EXISTS (SELECT 1 FROM sync_marks) OR EXISTS (SELECT 1 FROM sync_operation_objects))""",
        (kind, object_id),
    )


def set_prior(connection: Connection, document: Document) -> None:
    """Keep ``document`` as the prior document of an object the confirmed state holds as deleted, unless
    one is kept or no local change is pending."""
    connection.exec_driver_sql(
        """UPDATE sync_base SET prior_document = ? WHERE kind = ? AND object_id = ? AND deleted = 1
        AND prior_document IS NULL
        AND (EXISTS (SELECT 1 FROM sync_marks) OR EXISTS (SELECT 1 FROM sync_operation_objects))""",
        (canonical_text(document), document["kind"], document["id"]),
    )


def prior_documents(connection: Connection) -> dict[str, Document]:
    """Kept prior documents by object ID."""
    return {
        object_id: parse(text)
        for object_id, text in connection.exec_driver_sql(
            "SELECT object_id, prior_document FROM sync_base WHERE prior_document IS NOT NULL"
        )
    }


def drop_priors(connection: Connection) -> None:
    """Drop the prior documents once no local change is pending and every proposed object follows the
    confirmed state (``settle_proposals``): later changes cannot reference them."""
    connection.exec_driver_sql(
        """UPDATE sync_base SET prior_document = NULL WHERE prior_document IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM sync_marks) AND NOT EXISTS (SELECT 1 FROM sync_operation_objects)"""
    )


def marks(connection: Connection, up_to: int | None = None) -> list[Mark]:
    """Marks in kind and ID order; with ``up_to`` only those whose counter is at most that value."""
    rows = connection.exec_driver_sql(
        "SELECT kind, object_id, counter, edit_base FROM sync_marks"
        + ("" if up_to is None else " WHERE counter <= ?"),
        () if up_to is None else (up_to,),
    ).all()
    found = [Mark(kind, object_id, counter, None if edit is None else parse(edit)) for kind, object_id, counter, edit in rows]
    return sorted(found, key=lambda mark: (KINDS.index(mark.kind), mark.object_id))


def mark(connection: Connection, kind: str, object_id: str) -> Mark | None:
    row = connection.exec_driver_sql(
        "SELECT counter, edit_base FROM sync_marks WHERE kind = ? AND object_id = ?", (kind, object_id)
    ).first()
    return None if row is None else Mark(kind, object_id, row.counter, None if row.edit_base is None else parse(row.edit_base))


def keep_edit_base(connection: Connection, kind: str, object_id: str, document: Document) -> None:
    """Record the document a marked change was made on, unless one is recorded already."""
    connection.exec_driver_sql(
        "UPDATE sync_marks SET edit_base = ? WHERE kind = ? AND object_id = ? AND edit_base IS NULL",
        (canonical_text(document), kind, object_id),
    )


def keep_proposed_bases(connection: Connection) -> None:
    """Record the proposed document as edit base of objects changed after their batch was answered and
    before they followed the confirmed state: until then the device shows what it proposed."""
    rows = connection.exec_driver_sql(
        """SELECT kind, object_id, MAX(sequence) FROM sync_marks JOIN sync_operation_objects USING (kind, object_id)
        JOIN sync_operations USING (sequence) WHERE state = 'answered' AND edit_base IS NULL GROUP BY kind, object_id"""
    ).all()
    proposed: dict[int, dict[str, Document]] = {}
    for kind, object_id, sequence in rows:
        if sequence not in proposed:
            proposed[sequence] = {doc["id"]: doc for doc in operation(connection, sequence).payload["changes"]}
        keep_edit_base(connection, kind, object_id, proposed[sequence][object_id])


def settle_proposals(connection: Connection, kind: str | None = None, object_id: str | None = None) -> None:
    """Forget which objects answered operations proposed (or one of them): they follow the confirmed state."""
    connection.exec_driver_sql(
        "DELETE FROM sync_operation_objects WHERE sequence IN (SELECT sequence FROM sync_operations WHERE state = 'answered')"
        + ("" if object_id is None else " AND kind = ? AND object_id = ?"),
        () if object_id is None else (kind, object_id),
    )


def set_edit_base(connection: Connection, kind: str, object_id: str, document: Document) -> None:
    connection.exec_driver_sql(
        "UPDATE sync_marks SET edit_base = ? WHERE kind = ? AND object_id = ?",
        (canonical_text(document), kind, object_id),
    )


def clear_mark(connection: Connection, kind: str, object_id: str, counter: int) -> bool:
    """Clear a mark unless the object changed again after ``counter``; whether it was cleared.

    An object without a mark has nothing left to send, so nothing holds it back any more.
    """
    cleared = connection.exec_driver_sql(
        "DELETE FROM sync_marks WHERE kind = ? AND object_id = ? AND counter = ?", (kind, object_id, counter)
    ).rowcount == 1
    if cleared:
        connection.exec_driver_sql(
            "DELETE FROM sync_integrity_reports WHERE kind = ? AND object_id = ? AND problem IN ('batch-limit', 'original-missing')",
            (kind, object_id),
        )
    return cleared


def clock(connection: Connection) -> int:
    return connection.exec_driver_sql("SELECT value FROM sync_clock").scalar_one()


def pending_operations(connection: Connection) -> list[Operation]:
    return [
        Operation(sequence, parse(payload), sha, state, None if answer is None else parse(answer))
        for sequence, payload, sha, state, answer in connection.exec_driver_sql(
            "SELECT sequence, payload, payload_sha256, state, answer FROM sync_operations WHERE state = 'pending' ORDER BY sequence"
        )
    ]


def operation(connection: Connection, sequence: int) -> Operation | None:
    row = connection.exec_driver_sql(
        "SELECT sequence, payload, payload_sha256, state, answer FROM sync_operations WHERE sequence = ?", (sequence,)
    ).first()
    if row is None:
        return None
    return Operation(row.sequence, parse(row.payload), row.payload_sha256, row.state, None if row.answer is None else parse(row.answer))


def operation_objects(connection: Connection, sequence: int) -> list[tuple[str, str, int]]:
    return [tuple(row) for row in connection.exec_driver_sql(
        "SELECT kind, object_id, counter FROM sync_operation_objects WHERE sequence = ?", (sequence,)
    )]


def highest_answered(connection: Connection) -> int:
    return connection.exec_driver_sql(
        "SELECT COALESCE(MAX(sequence), 0) FROM sync_operations WHERE state = 'answered'"
    ).scalar_one()
