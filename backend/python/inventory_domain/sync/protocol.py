"""Deterministic protocol decisions of sync contract 1 (``contracts/sync/spec.md`` section 11).

Message shapes and the decisions a peer takes on them: version and
capability negotiation, cursor validity, snapshot completeness, replay of
device operations, the checks of a batch and the base it is merged against,
and the checks of a replacement of account data (section 11.7).
No transport, storage or clock.
"""

import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .canonical import content_hash
from .merge import PARENTS, Document
from .projection import document_problem, valid_requires


CAPABILITY = re.compile(r"[a-z][a-z0-9-]*(\.[a-z0-9-]+)*\Z")

# Stable error codes with what the receiving peer does next (spec section 12).
ERRORS: dict[str, str] = {
    "invalid-message": "fix",
    "unsupported-contract": "update",
    "client-update-required": "update",
    "server-update-required": "update",
    "foreign-account-data": "rebind",
    "generation-changed": "snapshot",
    "unknown-generation": "rebind",
    "invalid-cursor": "snapshot",
    "cursor-expired": "snapshot",
    "snapshot-incomplete": "restart-snapshot",
    "snapshot-mixed": "restart-snapshot",
    "snapshot-expired": "restart-snapshot",
    "unknown-device": "rebind",
    "sequence-gap": "resend",
    "sequence-compacted": "fix",
    "replay-mismatch": "fix",
    "stale-case": "reload-case",
    "invalid-choice": "fix",
    "invalid-resolution": "fix",
    "number-changed": "confirm-again",
    "number-exhausted": "decide",
    "precondition-failed": "merge",
    "busy": "retry",
    "missing-file": "upload",
    "unknown-replacement": "compare",
}
# The kind each reference member of a live document names (spec section 9.6).
REFERENCE_KINDS = {"inventory_id": "inventory", "field_id": "field", "item_id": "item", "group_id": "group"}


def _error(code: str, **details: Any) -> dict[str, Any]:
    return {"status": "error", "error": code, **details}


def _names(value: object) -> set[str] | None:
    if not isinstance(value, list) or not all(isinstance(name, str) and CAPABILITY.match(name) for name in value):
        return None
    return set(value)


def check_account_data(client: object, server: Mapping[str, Any]) -> dict[str, Any] | None:
    """Compare a binding with the server's account data; ``None`` when they match."""
    if client is None:
        return None
    if not isinstance(client, dict):
        return _error("invalid-message")
    if client.get("id") != server["id"]:
        return _error("foreign-account-data")
    if client.get("generation") != server["generation"]:
        newer = isinstance(client.get("generation"), int) and client["generation"] < server["generation"]
        return _error("generation-changed" if newer else "unknown-generation", generation=server["generation"])
    return None


def negotiate(client: Mapping[str, Any], server: Mapping[str, Any]) -> dict[str, Any]:
    """Decide the handshake between a device hello and the server's offer.

    Both carry ``contracts`` (supported versions), ``capabilities`` and
    ``requires`` (capabilities the other side must support); the client its
    ``account_data`` binding (``{id, generation}`` or ``null`` before the first
    connection), the server its current ``account_data``, ``limits`` and
    ``device``: the device's sync state in the current generation after
    registration (``last_sequence``, ``lower_bound``, ``position``; all ``0``
    for a new registration).

    Returns:
        ``ok`` with the highest common contract, the common capabilities, the
        binding state, the server limits and the device state; or an ``error``
        with its code. A device that binds anew continues at
        ``last_sequence + 1`` and never resends operations it retired.
        ``client-update-required`` names the missing capabilities: the device
        must not apply, write or confirm server content but keeps working locally.
    """
    contracts = client.get("contracts")
    capabilities, requires = _names(client.get("capabilities")), _names(client.get("requires"))
    if not isinstance(contracts, list) or capabilities is None or requires is None:
        return _error("invalid-message")
    common = sorted({c for c in contracts if isinstance(c, int)} & set(server["contracts"]))
    if not common:
        return _error("unsupported-contract", contracts=sorted(server["contracts"]))
    missing = sorted(set(server["requires"]) - capabilities)
    if missing:
        return _error("client-update-required", missing=missing)
    missing = sorted(requires - set(server["capabilities"]))
    if missing:
        return _error("server-update-required", missing=missing)
    mismatch = check_account_data(client.get("account_data"), server["account_data"])
    if mismatch:
        return mismatch
    return {
        "status": "ok", "contract": common[-1],
        "capabilities": sorted(capabilities & set(server["capabilities"])),
        "binding": "first-connection" if client.get("account_data") is None else "bound",
        "account_data": server["account_data"], "limits": server["limits"], "device": dict(server["device"]),
    }


def check_cursor(cursor: Mapping[str, Any], feed: Mapping[str, Any]) -> dict[str, Any]:
    """Decide whether the feed can continue after a cursor.

    Args:
        cursor: The decoded cursor: ``data_id``, ``generation``, ``position``.
        feed: The account's feed: ``data_id``, ``generation``, ``head`` (last
            committed position) and ``retained_after`` (every entry after this
            position is still kept).

    Returns:
        ``ok`` with ``from`` (the next position to read), or an ``error``.
        ``cursor-expired`` and ``generation-changed`` require a complete
        snapshot compared against the device's base; nothing is deleted because
        entries are missing.
    """
    mismatch = check_account_data({"id": cursor.get("data_id"), "generation": cursor.get("generation")},
                             {"id": feed["data_id"], "generation": feed["generation"]})
    if mismatch:
        return mismatch
    position = cursor.get("position")
    if not isinstance(position, int) or isinstance(position, bool) or not 0 <= position <= feed["head"]:
        return _error("invalid-cursor")
    if position < feed["retained_after"]:
        return _error("cursor-expired")
    return {"status": "ok", "from": position + 1}


def assemble_snapshot(pages: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Join the pages of one snapshot into a complete state.

    Each page has ``snapshot`` (read set ID), ``page`` (from 1), ``last``,
    ``objects`` and, on the last page, the ``cursor`` the feed continues
    after. A page received twice must be identical.

    Returns:
        ``complete`` with ``objects`` by ID and the ``cursor``, or an error:
        ``snapshot-mixed`` (pages of different read sets or a differing
        repeat) or ``snapshot-incomplete`` (a page is missing). An incomplete
        snapshot is discarded and restarted; it never implies a deletion.
    """
    if not pages:
        return _error("snapshot-incomplete")
    snapshot_ids = {page.get("snapshot") for page in pages}
    if len(snapshot_ids) != 1:
        return _error("snapshot-mixed")
    by_number: dict[int, Mapping[str, Any]] = {}
    for page in pages:
        number = page.get("page")
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            return _error("invalid-message")
        if number in by_number and by_number[number] != page:
            return _error("snapshot-mixed")
        by_number[number] = page
    count = max(by_number)
    lasts = [number for number, page in by_number.items() if page.get("last") is True]
    if lasts != [count] or sorted(by_number) != list(range(1, count + 1)):
        return _error("snapshot-incomplete")
    objects: dict[str, Document] = {}
    for number in range(1, count + 1):
        for doc in by_number[number].get("objects", []):
            if doc.get("id") in objects:
                return _error("invalid-message")
            objects[doc["id"]] = doc
    return {"status": "complete", "objects": objects, "cursor": by_number[count].get("cursor")}


def classify_operation(operation: Mapping[str, Any], device: Mapping[str, Any]) -> dict[str, Any]:
    """Decide what the server does with a device operation, before looking at any data.

    Args:
        operation: ``device_id``, ``generation``, ``sequence`` and
            ``payload_sha256`` (content hash of the canonical payload).
        device: The server's record: ``id``, ``generation``, ``last_sequence``
            (highest applied), ``lower_bound`` (receipts up to it are compacted
            after the device confirmed them) and ``receipts`` by sequence text,
            each with ``payload_sha256`` and the stored ``response``.

    Returns:
        ``new`` (apply as the next operation), ``replay`` with the stored
        ``response`` (same payload: same effect, never applied twice, whatever
        the data looks like now), or an ``error``.
    """
    if operation.get("device_id") != device["id"]:
        return _error("unknown-device")
    if operation.get("generation") != device["generation"]:
        return _error("generation-changed", generation=device["generation"])
    sequence = operation.get("sequence")
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
        return _error("invalid-message")
    if sequence <= device["lower_bound"]:
        return _error("sequence-compacted")
    receipt = device["receipts"].get(str(sequence))
    if receipt is not None:
        if receipt["payload_sha256"] != operation.get("payload_sha256"):
            return _error("replay-mismatch")
        return {"status": "replay", "response": receipt["response"]}
    if sequence == device["last_sequence"] + 1:
        return {"status": "new"}
    if sequence > device["last_sequence"]:
        return _error("sequence-gap", expected=device["last_sequence"] + 1)
    raise AssertionError(f"Receipt {sequence} above the lower bound is missing.")


def batch_base(
    current: Mapping[str, Document], later: Sequence[Mapping[str, Any]], overrides: Mapping[str, Document],
) -> dict[str, Document]:
    """The base a batch is merged against: the state at its ``base_position``, overlaid by its overrides.

    Args:
        current: The confirmed state now, by object ID.
        later: The feed entries after ``base_position`` in feed order, each with ``id`` and ``before``
            (the object's document before that entry, ``None`` if the entry created it).
        overrides: The batch's ``base``: per object ID the device's base document, a tombstone, or
            ``{"kind", "id", "absent": true}`` for an object its base lacks.

    Returns:
        By object ID: the document before the object's first later entry if it has one (objects
        created later are omitted), else its current document; then each override replaces the
        object's entry, and an absent marker removes it.
    """
    state = dict(current)
    seen: set[str] = set()
    for entry in later:
        if entry["id"] in seen:
            continue
        seen.add(entry["id"])
        if entry["before"] is None:
            state.pop(entry["id"], None)
        else:
            state[entry["id"]] = entry["before"]
    for object_id, doc in overrides.items():
        if doc.get("absent") is True:
            state.pop(object_id, None)
        else:
            state[object_id] = doc
    return state


def check_batch(payload: Mapping[str, Any], server: Mapping[str, Any]) -> dict[str, Any]:
    """Decide whether the server may merge a batch, before it reads any document.

    A batch payload is ``{"type": "batch", "base_position", "base"?, "changes", "requires"?}``.

    Args:
        server: ``capabilities``, ``max_batch_objects``, the feed's ``head`` and ``retained_after``.

    Returns:
        ``ok``, or an error: ``invalid-message`` (malformed members, more than
        ``max_batch_objects`` base and changed objects together, an object changed twice, a base key
        that is not its document's ID, a structurally invalid document, a base position beyond the
        head), ``server-update-required`` with the ``missing`` capabilities of the payload and its
        documents, or ``cursor-expired`` when the base position is no longer retained.
    """
    position, base, changes = payload.get("base_position"), payload.get("base", {}), payload.get("changes")
    if (
        payload.get("type") != "batch" or not isinstance(position, int) or isinstance(position, bool) or position < 0
        or not isinstance(base, dict) or not isinstance(changes, list)
        or ("requires" in payload and not valid_requires(payload["requires"]))
    ):
        return _error("invalid-message")
    if len(base) + len(changes) > server["max_batch_objects"]:
        return _error("invalid-message")
    documents = [*base.values(), *changes]
    required = set(payload.get("requires", []))
    for doc in documents:
        if isinstance(doc, dict) and "requires" in doc:
            if not valid_requires(doc["requires"]):
                return _error("invalid-message")
            required.update(doc["requires"])
    missing = sorted(required - set(server["capabilities"]))
    if missing:
        return _error("server-update-required", missing=missing)
    if any(document_problem(doc, absent=True) or key != doc["id"] for key, doc in base.items()):
        return _error("invalid-message")
    if any(document_problem(doc) for doc in changes) or len({doc["id"] for doc in changes}) != len(changes):
        return _error("invalid-message")
    if position > server["head"]:
        return _error("invalid-message")
    if position < server["retained_after"]:
        return _error("cursor-expired")
    return {"status": "ok"}


def check_replacement_page(message: Mapping[str, Any], server: Mapping[str, Any]) -> dict[str, Any]:
    """Decide whether the server may stage a page of a replacement, before it reads any stored state.

    A page is ``{"page", "documents"}`` (spec section 11.7): live object documents only.

    Args:
        server: ``capabilities`` and ``max_batch_objects``.

    Returns:
        ``ok``, or an error: ``invalid-message`` (a page number below 1, malformed documents, a
        tombstone, an object twice, more than ``max_batch_objects`` documents) or
        ``server-update-required`` with the ``missing`` capabilities the documents require.
    """
    page, documents = message.get("page"), message.get("documents")
    if not isinstance(page, int) or isinstance(page, bool) or page < 1 or not isinstance(documents, list):
        return _error("invalid-message")
    if len(documents) > server["max_batch_objects"]:
        return _error("invalid-message")
    required: set[str] = set()
    for doc in documents:
        if isinstance(doc, dict) and "requires" in doc:
            if not valid_requires(doc["requires"]):
                return _error("invalid-message")
            required.update(doc["requires"])
    missing = sorted(required - set(server["capabilities"]))
    if missing:
        return _error("server-update-required", missing=missing)
    if any(document_problem(doc) or doc.get("deleted") is True for doc in documents):
        return _error("invalid-message")
    if len({doc["id"] for doc in documents}) != len(documents):
        return _error("invalid-message")
    return {"status": "ok"}


def replacement_digest(documents: Iterable[Mapping[str, Any]]) -> str:
    """The ``digest`` of a replacement's staged documents (spec section 11.7).

    Returns:
        The lowercase hexadecimal SHA-256 of the documents' content hashes, ordered by object ID,
        each followed by a line feed (U+000A); for no documents the SHA-256 of the empty text.
    """
    digest = hashlib.sha256()
    for doc in sorted(documents, key=lambda doc: doc["id"]):
        digest.update(f"{content_hash(doc)}\n".encode("ascii"))
    return digest.hexdigest()


def unresolved_references(documents: Mapping[str, Document]) -> list[dict[str, Any]]:
    """The references of a complete state's live documents that name no live document of the expected kind.

    A reference is a structural parent, an inventory's ``group_id``, a cell's field and every
    attachment an attachment cell names (spec section 9.6). A replacement whose staged state has one is
    refused, because every object it does not stage becomes a tombstone.

    Args:
        documents: The state by object ID.

    Returns:
        ``{"object": {"kind", "id"}, "reference": ID}`` per unresolved reference, ordered by object ID
        and reference.
    """
    def live(object_id: object, kind: str) -> bool:
        doc = documents.get(object_id) if isinstance(object_id, str) else None
        return doc is not None and doc.get("deleted") is not True and doc.get("kind") == kind

    found: set[tuple[str, str, str]] = set()
    for object_id, doc in documents.items():
        if doc.get("deleted") is True:
            continue
        kind = doc.get("kind")
        members = [*PARENTS.get(kind, ()), *(("group_id",) if kind == "inventory" else ())]
        wanted = [(doc[member], REFERENCE_KINDS[member]) for member in members if isinstance(doc.get(member), str)]
        cells = doc.get("cells") if kind == "item" else None
        for field_id, value in (cells.items() if isinstance(cells, dict) else ()):
            wanted.append((field_id, "field"))
            field = documents.get(field_id)
            if live(field_id, "field") and field.get("field_type") == "attachment":
                names = [value] if isinstance(value, str) else value if isinstance(value, list) else []
                wanted += [(name, "attachment") for name in names if isinstance(name, str)]
        found.update((object_id, str(kind), reference) for reference, expected in wanted if not live(reference, expected))
    return [
        {"object": {"kind": kind, "id": object_id}, "reference": reference}
        for object_id, kind, reference in sorted(found, key=lambda entry: (entry[0], entry[2]))
    ]
