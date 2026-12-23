"""Resolutions of open cases from the Local client (``contracts/sync/spec.md`` sections 10 and 11.6).

The choices of a case are decided with ``cases.resolve`` over the device's confirmed base, so the
numbers shown are those the server assigns unless its confirmed state moved on meanwhile (it then
answers ``number-changed`` with the new proposal). A confirmed choice becomes an operation with the
next sequence and is sent in sequence order with the batches. Every answer is stored with the
operation and none pauses the binding; the latest resolution of an open case keeps an error answer
the user acts on until a later resolution or the resolved case replaces it. A ``superseded`` answer
to ``proposed`` or ``both`` writes that alternative as a local change (``apply.write_local``), so the
next batch proposes it again; objects it restores are proposed on their state before the deletion.
Changes made on the device since the decision win over that alternative.
"""

import logging
from collections.abc import Collection, Mapping
from typing import Any

from sqlalchemy.engine import Connection

from inventory_domain.identity import new_id, timestamp
from inventory_domain.sync import cases
from inventory_domain.sync.canonical import canonical_text, content_hash
from inventory_domain.sync.order import key_between
from inventory_domain.sync.projection import UUID, Document

from . import state
from .projection import Unpublishable, project

# Decision answers of a resolution (spec section 12): stored as its answer, never a refusal.
DECISION_ERRORS = ("stale-case", "invalid-choice", "invalid-resolution", "number-changed", "number-exhausted")
# Choices whose late, different decision is proposed again as a local change.
ALTERNATIVES = ("proposed", "both")
logger = logging.getLogger("inventory_local.sync")


def confirmed_documents(connection: Connection) -> dict[str, Document]:
    """The device's confirmed base by object ID."""
    return {
        object_id: state.parse(text)
        for object_id, text in connection.exec_driver_sql("SELECT object_id, document FROM sync_base")
    }


def _live(doc: Document | None) -> bool:
    return doc is not None and doc.get("deleted") is not True


def order_after(documents: Mapping[str, Document], item: Document) -> str:
    """An order key directly after ``item`` among the live rows of its inventory."""
    later = sorted(
        doc["order_key"] for doc in documents.values()
        if doc.get("kind") == "item" and _live(doc) and doc.get("inventory_id") == item["inventory_id"]
        and doc["order_key"] > item["order_key"]
    )
    return key_between(item["order_key"], later[0] if later else None)


def _decide(case: Mapping[str, Any], resolution: dict[str, Any], documents: Mapping[str, Document]) -> dict[str, Any]:
    """``cases.resolve``, taking the numbers it proposes (the numbers this device would show)."""
    decision = cases.resolve(case, resolution, documents)
    if decision["status"] == "rejected" and decision["error"] == "number-changed":
        if decision["numbers"]:
            resolution["numbers"] = decision["numbers"]
        else:
            resolution.pop("numbers", None)
        decision = cases.resolve(case, resolution, documents)
    return decision


def choices(connection: Connection, case: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every choice the case allows, decided over the confirmed base.

    Returns:
        Per choice ``{"choice", "numbers"}`` (``{item ID: {field ID: number}}`` the resolution assigns)
        and for ``both`` the ``new_ids`` and ``order_key`` of the copy; or ``{"choice", "error"}``
        when it cannot be decided on this base (``number-exhausted``, ``invalid-resolution``).
    """
    documents = confirmed_documents(connection)
    found = []
    for choice in cases.choices(case):
        resolution: dict[str, Any] = {"case_id": case["id"], "case_version": case["version"], "choice": choice}
        if choice == "both":
            ids = cases.copied_ids(case, documents)
            if not ids:
                found.append({"choice": choice, "error": "invalid-resolution"})
                continue
            resolution["new_ids"] = {object_id: new_id() for object_id in ids}
            resolution["order_key"] = order_after(documents, documents[ids[0]])
        decision = _decide(case, resolution, documents)
        if decision["status"] != "applied":
            found.append({"choice": choice, "error": decision.get("error", decision["status"])})
            continue
        found.append({
            "choice": choice, "numbers": resolution.get("numbers", {}),
            **({"new_ids": resolution["new_ids"], "order_key": resolution["order_key"]} if choice == "both" else {}),
        })
    return found


def _ids(value: object, found: set[str]) -> None:
    if isinstance(value, str):
        if UUID.match(value):
            found.add(value)
    elif isinstance(value, dict):
        for key, member in value.items():
            _ids(key, found)
            _ids(member, found)
    elif isinstance(value, list):
        for member in value:
            _ids(member, found)


def context(connection: Connection, case: Mapping[str, Any]) -> dict[str, Document]:
    """The confirmed documents a case names, with their structural parents and the fields of named
    rows, for showing it: names of objects and fields, field types, options and attachment file
    names. A deleted object is shown by its kept prior document, when there is one."""
    pending: set[str] = set()
    _ids(dict(case), pending)
    found: dict[str, Document] = {}
    looked: set[str] = set()
    while pending:
        # One query per round of IDs; a round adds the parents of what it found.
        wanted = sorted(pending)[:500]
        pending.difference_update(wanted)
        looked.update(wanted)
        rows = connection.exec_driver_sql(
            f"SELECT object_id, document, prior_document FROM sync_base WHERE object_id IN ({', '.join('?' * len(wanted))})",
            tuple(wanted),
        )
        for object_id, text, prior in rows:
            document = state.parse(prior if prior is not None else text)
            found[object_id] = document
            # A row's fields too, so its values can be shown with their names and types.
            related = [document.get(key) for key in ("inventory_id", "field_id", "item_id")]
            related += list(document["cells"]) if isinstance(document.get("cells"), dict) else []
            pending.update(key for key in related if isinstance(key, str) and key not in looked)
    return found


def used_ids(connection: Connection, ids: list[str]) -> bool:
    """Whether any of ``ids`` names a known object, a local row or a stored case."""
    placeholders = ", ".join("?" * len(ids))
    tables = ("sync_base", "sync_cases", "inventory_items", "inventory_attachments")
    return any(
        connection.exec_driver_sql(
            f"SELECT 1 FROM {table} WHERE {'object_id' if table == 'sync_base' else 'id'} IN ({placeholders}) LIMIT 1",
            tuple(ids),
        ).first() is not None
        for table in tables
    )


def persist(connection: Connection, payload: dict[str, Any]) -> int:
    """Store the resolution as the pending operation with the next sequence; returns the sequence."""
    current = state.binding(connection)
    sequence = current.last_sequence + 1
    connection.exec_driver_sql(
        """INSERT INTO sync_operations (sequence, payload, payload_sha256, state, created_at)
        VALUES (?, ?, ?, 'pending', ?)""",
        (sequence, canonical_text(payload), content_hash(payload), timestamp()),
    )
    connection.exec_driver_sql("UPDATE sync_binding SET last_sequence = ?", (sequence,))
    return sequence


def latest(connection: Connection) -> dict[str, dict[str, Any]]:
    """The latest stored resolution per case ID: ``state`` (``pending``, ``answered``), the decision
    sent and the server's ``answer``."""
    found: dict[str, dict[str, Any]] = {}
    rows = connection.exec_driver_sql(
        """SELECT sequence, payload, state, answer FROM sync_operations
        WHERE json_extract(payload, '$.type') = 'resolution' ORDER BY sequence"""
    )
    for sequence, payload, operation_state, answer in rows:
        sent = state.parse(payload)
        found[sent["case_id"]] = {
            "sequence": sequence, "state": operation_state, "case_version": sent["case_version"],
            "choice": sent["choice"], "numbers": sent.get("numbers", {}),
            "answer": None if answer is None else state.parse(answer),
        }
    return found


def retire_answered(connection: Connection, lower_bound: int) -> None:
    """Drop answered operations up to the confirmed ``lower_bound``, except the latest resolution of an
    open case answered with an error: the user decides again from it."""
    connection.exec_driver_sql(
        """DELETE FROM sync_operations WHERE state = 'answered' AND sequence <= ? AND NOT (
            json_extract(payload, '$.type') = 'resolution' AND json_extract(answer, '$.status') = 'error'
            AND EXISTS (SELECT 1 FROM sync_cases WHERE sync_cases.id = json_extract(sync_operations.payload, '$.case_id')
                AND sync_cases.status = 'open')
            AND NOT EXISTS (SELECT 1 FROM sync_operations AS later WHERE later.sequence > sync_operations.sequence
                AND json_extract(later.payload, '$.type') = 'resolution'
                AND json_extract(later.payload, '$.case_id') = json_extract(sync_operations.payload, '$.case_id')))""",
        (lower_bound,),
    )


def propose_restored(connection: Connection, payload: Mapping[str, Any], documents: list[Document]) -> None:
    """Base the written ``documents`` of a superseded restore on what the deletion removed.

    The confirmed state holds these objects as deleted. Proposed on that they would be revived
    tombstones; proposed on the document the case kept (or on none), they are changes of an object
    deleted meanwhile, so the server opens a ``deletion`` case that can be decided again.

    A file the alternative had to leave out was not removed by it. The base does not name it either,
    so the proposal takes no file from a row that another decision restored with it.
    """
    fields = {document["id"]: document for document in documents if document["kind"] == "field"}

    def without_left_out(base: Document, document: Document) -> Document:
        cells = {}
        for field_id, value in base["cells"].items():
            field = fields.get(field_id) or state.base_document(connection, "field", field_id) or {}
            if field.get("field_type") == "attachment":
                value = [entry for entry in value if entry in document["cells"].get(field_id, [])]
                if not value:
                    continue
            cells[field_id] = value
        return {**base, "cells": cells}

    text = connection.exec_driver_sql("SELECT document FROM sync_cases WHERE id = ?", (payload["case_id"],)).scalar_one()
    bases = {unit["object"]["id"]: unit["base"] for unit in state.parse(text).get("deleted", []) if not unit["path"]}
    for document in documents:
        kind, object_id = document["kind"], document["id"]
        confirmed = state.base_document(connection, kind, object_id)
        if not _live(document) or confirmed is None or _live(confirmed):
            continue
        base = bases.get(object_id)
        if base is not None:
            base = without_left_out(base, document) if kind == "item" else base
            state.set_prior(connection, base)
        state.keep_edit_base(connection, kind, object_id, base or {"kind": kind, "id": object_id, "absent": True})


def _shown_documents(
    connection: Connection, case: Mapping[str, Any], supported: Collection[str],
) -> tuple[dict[str, Document], set[str]]:
    """The confirmed base with this device's unsent changes on top, except those of the case's own object
    and its attachments (the decision was made on their confirmed state), and the IDs of all changed objects."""
    documents = confirmed_documents(connection)
    decided = (case.get("object") or {}).get("id")
    changed = set()
    for mark in state.marks(connection):
        confirmed = documents.get(mark.object_id)
        changed.add(mark.object_id)
        try:
            local = project(connection, mark.kind, mark.object_id, confirmed, supported)
        except Unpublishable:
            continue
        if local is None:
            continue
        own = decided is not None and decided in (mark.object_id, local.get("item_id"), (confirmed or {}).get("item_id"))
        if not own:
            documents[mark.object_id] = local
    return documents, changed


def alternative(connection: Connection, payload: Mapping[str, Any], supported: Collection[str]) -> list[Document]:
    """The documents of a superseded ``proposed`` or ``both`` decision, decided over what the device shows
    as if the case were still open at the version it was decided on; empty when that is not possible.

    Newer local changes win: their objects and the attachments of their rows are left out, and nothing is
    deleted when the deletion would take one of them along.
    """
    text = connection.exec_driver_sql("SELECT document FROM sync_cases WHERE id = ?", (payload["case_id"],)).scalar()
    if text is None:
        return []
    case = state.parse(text)
    opened = {**case, "status": "open", "version": payload["case_version"]}
    documents, changed = _shown_documents(connection, case, supported)
    decision = _decide(opened, {key: value for key, value in payload.items() if key != "type"}, documents)
    if decision["status"] != "applied":
        logger.info("Sync alternative not proposed again", extra={"error": decision.get("error", decision["status"])})
        return []
    found: list[Document] = decision["documents"]
    if case["kind"] == "deletion" and case["deleted_by"] == "proposed":
        if any(doc["id"] in changed for doc in found):
            logger.info("Sync alternative not proposed again", extra={"error": "changed-since"})
            return []
        return found
    return [
        doc for doc in found
        if not {doc["id"], doc.get("item_id"), documents.get(doc["id"], {}).get("item_id")} & changed
    ]
