"""Device operations of the sync service: receipts, atomic batches, cases and file claims.

An operation (``contracts/sync/spec.md`` section 11.4) is decided and applied in one account
transaction: lock the account data, re-check the device (``devices.require_device``), classify the
operation against the device's stored sync state (``protocol.classify_operation``), apply it, store
its receipt and advance the device's sequence, then hold the originals the result needs (file rows
last). A replay answers the stored response without any effect. A refusal (``invalid-message``,
``server-update-required``, ``cursor-expired``, ``missing-file``) rolls everything back and consumes
no sequence; so does ``busy`` while a replacement of the account backs up and activates.

A resolution (section 10.2) is decided by ``cases.resolve`` against the current confirmed state: an
applied one publishes the changed documents and the resolved case together, holds the originals of
attachments it makes live and drops the case's own file references. Its other answers (``confirmed``,
``superseded`` and the decision errors) are stored as receipts like any applied operation.

A batch is merged on the server (``merge.merge``) against the base the device names: the state at
its ``base_position``, rebuilt from the current documents and the feed, overlaid by its base
overrides. Every merged document that differs from the confirmed one is published; every case of
the merge is opened as an object of kind ``case``; open cases that list a changed object, and withheld
deletions that would now also delete something of it, get their next version. Live attachments that
the batch makes new hold their original (``attachment`` reference), opened cases hold every original
they list (``case`` reference). References of deleted attachments stay until their deletion entry is
compacted.
"""

import logging
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import Connection, Engine, insert, select, update

from inventory_domain.identity import new_id
from inventory_domain.sync.canonical import ContractError, canonical_text, content_hash, parse_message
from inventory_domain.sync.cases import choices, open_case, resolve
from inventory_domain.sync.merge import changes_below, merge
from inventory_domain.sync.projection import UUID, valid_order_key
from inventory_domain.sync.protocol import batch_base, check_batch, classify_operation

from . import devices, replacements
from .devices import Device
from .files import FileError, add_reference, remove_references
from .http import SYNC_BODY_LIMIT
from .schema import account_data, objects, sync_devices, sync_receipts
from .store import AccountTransaction, Confirmed, GenerationChanged, ObjectChange, account_transaction
from .sync_service import (
    CAPABILITIES, MAX_BATCH_OBJECTS, Answer, error, feed_state, first_documents_after, read_connection,
)

logger = logging.getLogger("inventory_server.sync")
COUNTER_MAX = 2**53 - 1


class Refused(Exception):
    """An operation that writes nothing; raised inside the account transaction to roll it back."""

    def __init__(self, answer: Answer):
        super().__init__(answer.error)
        self.answer = answer


def _counter(value: object, low: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= COUNTER_MAX


def operate(engine: Engine, device: Device, message: Mapping[str, Any]) -> Answer:
    """Decide and apply one device operation ``{device_id, generation, sequence, payload_sha256, payload}``.

    Raises:
        DeviceRevoked: The device was revoked or its account locked before the operation committed.
    """
    payload, sequence = message.get("payload"), message.get("sequence")
    if (
        not isinstance(message.get("device_id"), str) or not _counter(message.get("generation"), 1)
        or not _counter(sequence, 1) or not isinstance(message.get("payload_sha256"), str) or not isinstance(payload, dict)
    ):
        return error("invalid-message")
    if content_hash(payload) != message["payload_sha256"]:
        return error("invalid-message")
    with read_connection(engine) as connection:
        generation = feed_state(connection, device.account_id).generation
    try:
        with account_transaction(engine, device.account_id, generation) as transaction:
            devices.require_device(transaction.connection, device.account_id, device.id)
            if replacements.running(transaction.connection, device.account_id):
                return replacements.busy()
            record = _device_record(transaction.connection, device, generation, sequence)
            if record is None:
                stale = message["device_id"] == device.id and message["generation"] != generation
                return error("generation-changed", generation=generation) if stale else error("unknown-device")
            decision = classify_operation(message, record)
            if decision["status"] == "replay":
                return Answer(parse_message(decision["response"]), stored=decision["response"])
            if decision["status"] != "new":
                return Answer(decision)
            if payload.get("type") == "batch":
                answer = apply_batch(transaction, payload)
            elif payload.get("type") == "resolution":
                answer = apply_resolution(transaction, payload)
            else:
                raise Refused(error("invalid-message"))
            _store_receipt(transaction.connection, device, generation, sequence, message["payload_sha256"], answer)
    except Refused as refused:
        return refused.answer
    except GenerationChanged as changed:
        return error("generation-changed", generation=changed.current)
    logger.info("Sync operation applied", extra={
        "account": device.account_id, "device": device.id, "sequence": sequence,
        "outcome": answer.error or answer.members["status"], "position": answer.members.get("position"),
    })
    return answer


def _device_record(connection: Connection, device: Device, generation: int, sequence: int) -> dict[str, Any] | None:
    """The device's sync state in the form ``protocol.classify_operation`` reads, with the receipt of ``sequence``."""
    row = connection.execute(
        select(sync_devices.c.last_sequence, sync_devices.c.lower_bound).where(
            sync_devices.c.account_id == device.account_id, sync_devices.c.device_id == device.id,
            sync_devices.c.generation == generation,
        )
    ).one_or_none()
    if row is None:
        return None
    receipt = connection.execute(
        select(sync_receipts.c.payload_sha256, sync_receipts.c.response).where(
            sync_receipts.c.account_id == device.account_id, sync_receipts.c.device_id == device.id,
            sync_receipts.c.generation == generation, sync_receipts.c.sequence == sequence,
        )
    ).one_or_none()
    receipts = {} if receipt is None else {str(sequence): {"payload_sha256": receipt.payload_sha256, "response": receipt.response}}
    return {
        "id": device.id, "generation": generation, "last_sequence": row.last_sequence, "lower_bound": row.lower_bound,
        "receipts": receipts,
    }


def _store_receipt(
    connection: Connection, device: Device, generation: int, sequence: int, payload_sha256: str, answer: Answer,
) -> None:
    connection.execute(insert(sync_receipts).values(
        account_id=device.account_id, device_id=device.id, generation=generation, sequence=sequence,
        payload_sha256=payload_sha256, response=answer.body().decode("utf-8"),
    ))
    connection.execute(
        update(sync_devices).where(
            sync_devices.c.account_id == device.account_id, sync_devices.c.device_id == device.id,
            sync_devices.c.generation == generation,
        ).values(last_sequence=sequence)
    )


def _confirmed_state(transaction: AccountTransaction) -> tuple[dict[str, dict], dict[str, tuple[int, dict]]]:
    """The account's confirmed object documents by ID, and its cases by ID with their revisions."""
    state: dict[str, dict] = {}
    cases: dict[str, tuple[int, dict]] = {}
    rows = transaction.connection.execute(
        select(objects.c.kind, objects.c.id, objects.c.revision, objects.c.document)
        .where(objects.c.account_id == transaction.account_id)
    )
    for row in rows:
        document = parse_message(row.document)
        if row.kind != "case":
            state[row.id] = document
        else:
            cases[row.id] = (row.revision, document)
    return state, cases


def _open(cases: Mapping[str, tuple[int, dict]]) -> dict[str, tuple[int, dict]]:
    return {case_id: entry for case_id, entry in cases.items() if entry[1].get("status") == "open"}


def listed_objects(case: Mapping[str, Any]) -> set[str]:
    """The IDs of every object a stored case lists: its object or root, its units and number holders."""
    found = {ref["id"] for ref in (case.get("object"), case.get("root")) if isinstance(ref, dict)}
    for key in ("withheld", "deleted", "confirmed"):
        units = case.get(key)
        if isinstance(units, list):
            found.update(unit["object"]["id"] for unit in units if isinstance(unit, dict) and "object" in unit)
    for collision in case.get("collisions", []):
        found.update(collision["holders"])
    return found


def touch_cases(
    transaction: AccountTransaction, cases: Mapping[str, tuple[int, dict]], confirmed: Mapping[str, dict],
    documents: Iterable[dict],
) -> list[Confirmed]:
    """Publish the next version of every open case that the changed ``documents`` touch (spec section 10.1):
    it lists one of them, or it is a withheld deletion that would now also delete something of them.

    Args:
        confirmed: The confirmed state before the change, by object ID.
    """
    changed = {doc["id"]: doc for doc in documents}

    def touched(case: Mapping[str, Any]) -> bool:
        if listed_objects(case) & changed.keys():
            return True
        return case["kind"] == "deletion" and case["deleted_by"] == "proposed" and changes_below(case["root"]["id"], confirmed, changed)

    return transaction.publish([
        ObjectChange("case", {**case, "version": revision + 1}) for _, (revision, case) in sorted(cases.items()) if touched(case)
    ])


def hold_originals(transaction: AccountTransaction, holders: Iterable[tuple[str, str, str, int | None]]) -> None:
    """Hold the account's published original of each ``(sha256, holder kind, holder ID, byte size)``.

    Raises:
        Refused: ``missing-file`` with every hash the account does not hold (sorted), or
            ``invalid-message`` if an attachment names a size other than the stored original's.
    """
    missing: set[str] = set()
    for sha256, kind, holder, byte_size in holders:
        try:
            add_reference(transaction.connection, transaction.account_id, sha256, kind, holder, byte_size)
        except FileError as failure:
            if failure.code != "file_not_found":
                raise Refused(error("invalid-message")) from failure
            missing.add(sha256)
    if missing:
        raise Refused(error("missing-file", files=sorted(missing)))


def _check_sizes(documents: Iterable[dict]) -> None:
    """Refuse a document that would not fit into one message (``max_message_bytes``)."""
    if any(len(canonical_text(doc).encode("utf-8")) > SYNC_BODY_LIMIT for doc in documents):
        raise Refused(error("invalid-message"))


def _attachment_holders(documents: Iterable[dict]) -> list[tuple[str, str, str, int | None]]:
    """The originals that published live attachments hold."""
    return [
        (doc["sha256"], "attachment", doc["id"], doc["byte_size"])
        for doc in documents if doc["kind"] == "attachment" and doc.get("deleted") is not True
    ]


def apply_batch(transaction: AccountTransaction, payload: Mapping[str, Any]) -> Answer:
    """Merge a batch onto the confirmed state and publish the result with its cases and file claims.

    Raises:
        Refused: The batch is refused (``protocol.check_batch``, invalid base overrides, a merge that
            would reference a deleted object, a document over the message limit, or ``missing-file``).
    """
    connection, account_id = transaction.connection, transaction.account_id
    retained_after = connection.execute(
        select(account_data.c.retained_after).where(account_data.c.account_id == account_id)
    ).scalar_one()
    decision = check_batch(payload, {
        "capabilities": list(CAPABILITIES), "max_batch_objects": MAX_BATCH_OBJECTS, "head": transaction.head,
        "retained_after": retained_after,
    })
    if decision["status"] != "ok":
        if decision["error"] == "cursor-expired":
            decision |= {"head": transaction.head, "retained_after": retained_after}
        raise Refused(Answer(decision))
    confirmed, cases = _confirmed_state(transaction)
    open_cases = _open(cases)
    overrides = payload.get("base", {})
    for object_id, doc in overrides.items():
        known = confirmed.get(object_id)
        if (known is None and doc.get("absent") is not True) or (known is not None and known["kind"] != doc["kind"]):
            raise Refused(error("invalid-message"))
    later = [
        {"id": object_id, "before": None if before is None else parse_message(before)}
        for kind, object_id, before in first_documents_after(connection, account_id, transaction.generation, payload["base_position"])
        if kind != "case"
    ]
    base = batch_base(confirmed, later, overrides)
    try:
        result = merge(base, confirmed, {doc["id"]: doc for doc in payload["changes"]})
    except ContractError as failure:
        logger.warning("Sync batch would break references", extra={"account": account_id, "error": failure.code})
        raise Refused(error("invalid-message")) from failure
    changed = [
        doc for object_id, doc in result.documents.items()
        if object_id not in confirmed or canonical_text(doc) != canonical_text(confirmed[object_id])
    ]
    _check_sizes(changed)
    published = transaction.publish([ObjectChange(doc["kind"], doc) for doc in changed])
    opened = [open_case(found, new_id()) for found in result.cases]
    case_versions = transaction.publish([ObjectChange("case", case) for case in opened])
    case_versions += touch_cases(transaction, open_cases, confirmed, changed)
    hold_originals(transaction, [
        *_attachment_holders(changed), *((sha256, "case", case["id"], None) for case in opened for sha256 in case["files"]),
    ])
    return Answer({
        "status": "ok", "position": transaction.head,
        "changed": [{"kind": item.kind, "id": item.id, "revision": item.revision} for item in published],
        "cases": [{"id": item.id, "version": item.revision} for item in case_versions],
    })


def _resolution_shape(payload: Mapping[str, Any]) -> bool:
    """Whether a resolution payload has the member types of spec section 10.2 (``invalid-message`` otherwise)."""
    new_ids = payload.get("new_ids", {})
    numbers = payload.get("numbers", {})
    return (
        isinstance(payload.get("case_id"), str) and _counter(payload.get("case_version"), 1)
        and isinstance(payload.get("choice"), str) and isinstance(numbers, dict)
        and all(isinstance(value, dict) for value in numbers.values())
        and isinstance(new_ids, dict) and all(isinstance(value, str) and UUID.match(value) for value in new_ids.values())
        and isinstance(payload.get("order_key", ""), str)
    )


def apply_resolution(transaction: AccountTransaction, payload: Mapping[str, Any]) -> Answer:
    """Decide a resolution against the current state and publish an applied one with the resolved case.

    Returns:
        ``applied`` (``position``, ``changed``, ``cases``), ``confirmed`` or ``superseded`` (with the
        ``resolution`` that was decided), or an error answer of the decision (``invalid-resolution``,
        ``invalid-choice``, ``stale-case`` with ``case_version``, ``number-changed`` with ``numbers``,
        ``number-exhausted``); every one of them is stored as the operation's receipt.

    Raises:
        Refused: ``invalid-message`` for a malformed payload or a document over the message limit,
            ``missing-file`` if an original the result needs is not stored.
    """
    if not _resolution_shape(payload):
        raise Refused(error("invalid-message"))
    confirmed, cases = _confirmed_state(transaction)
    stored = cases.get(payload["case_id"])
    if stored is None:
        return error("invalid-resolution")
    case = stored[1]
    new_ids = list(payload.get("new_ids", {}).values())
    current = case.get("status") == "open" and case.get("version") == payload["case_version"]
    if payload.get("choice") == "both" and current and "both" in choices(case) and (
        len(set(new_ids)) != len(new_ids) or any(value in confirmed or value in cases for value in new_ids)
        or not valid_order_key(payload.get("order_key"))
    ):
        return error("invalid-resolution")
    decision = resolve(case, payload, confirmed)
    if decision["status"] in ("confirmed", "superseded"):
        return Answer({"status": decision["status"], "resolution": decision["resolution"]})
    if decision["status"] == "rejected":
        return Answer({"status": "error", **{key: value for key, value in decision.items() if key != "status"}})
    documents, resolved = decision["documents"], decision["case"]
    _check_sizes(documents)
    published = transaction.publish([ObjectChange(doc["kind"], doc) for doc in documents])
    case_versions = transaction.publish([ObjectChange("case", resolved)])
    others = {case_id: entry for case_id, entry in _open(cases).items() if case_id != resolved["id"]}
    case_versions += touch_cases(transaction, others, confirmed, documents)
    hold_originals(transaction, _attachment_holders(documents))
    remove_references(transaction.connection, transaction.account_id, "case", [resolved["id"]])
    return Answer({
        "status": "applied", "position": transaction.head,
        "changed": [{"kind": item.kind, "id": item.id, "revision": item.revision} for item in published],
        "cases": [{"id": item.id, "version": item.revision} for item in case_versions],
    })
