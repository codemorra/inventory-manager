"""Deterministic protocol decisions of sync contract 1 (``contracts/sync/spec.md`` section 11).

Message shapes and the decisions a peer takes on them: version and
capability negotiation, cursor validity, snapshot completeness and replay of
device operations. No transport, storage or clock.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any

from .merge import Document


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
}


def _error(code: str, **details: Any) -> dict[str, Any]:
    return {"status": "error", "error": code, **details}


def _names(value: object) -> set[str] | None:
    if not isinstance(value, list) or not all(isinstance(name, str) and CAPABILITY.match(name) for name in value):
        return None
    return set(value)


def _account_data(client: object, server: Mapping[str, Any]) -> dict[str, Any] | None:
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
    connection), the server its current ``account_data`` and ``limits``.

    Returns:
        ``ok`` with the highest common contract, the common capabilities, the
        binding state and the server limits; or an ``error`` with its code.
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
    mismatch = _account_data(client.get("account_data"), server["account_data"])
    if mismatch:
        return mismatch
    return {
        "status": "ok", "contract": common[-1],
        "capabilities": sorted(capabilities & set(server["capabilities"])),
        "binding": "first-connection" if client.get("account_data") is None else "bound",
        "account_data": server["account_data"], "limits": server["limits"],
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
    mismatch = _account_data({"id": cursor.get("data_id"), "generation": cursor.get("generation")},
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
