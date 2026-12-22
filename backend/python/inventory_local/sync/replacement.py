"""Take local: replace the server's account data by the Local data (contract section 11.7).

The device reads its live objects and the change clock (the horizon), records the replacement in
``sync_replacement``, starts it, stages the objects page by page and activates it, uploading the
originals the server lacks. The server backs up the account and activates the replacement as a
new account data generation; the device then binds to it in one local transaction. Changes made
after the horizon keep their marks and are proposed against the uploaded documents. While the
record exists no batch is sent; after a lost answer or a restart ``settle`` asks for the state.
"""

import hashlib
import logging
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from sqlalchemy.engine import Connection

from inventory_domain.identity import timestamp
from inventory_domain.sync.canonical import canonical_text, content_hash
from inventory_domain.sync.projection import Document

from . import originals as files
from . import state
from .comparison import local_documents
from .engine import ENVELOPE, FirstBindingRefused, SyncEngine, read_server
from .originals import OriginalMissing
from .transport import TransportError

ATTEMPTS = 3
logger = logging.getLogger("inventory_local.sync")


class ReplacementFailed(Exception):
    """The replacement ended without a change of the server's data; ``reason`` names why."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _drop(connection: Connection) -> None:
    connection.exec_driver_sql("DELETE FROM sync_replacement")


def digest(documents: list[Document]) -> str:
    """The activation digest: SHA-256 over the content hashes ordered by object ID, each with a line feed."""
    text = "".join(f"{content_hash(doc)}\n" for doc in sorted(documents, key=lambda doc: doc["id"]))
    return hashlib.sha256(text.encode()).hexdigest()


def pages(documents: list[Document], max_objects: int, max_bytes: int) -> list[list[Document]]:
    """Split the documents into stage pages within the server's limits, in kind and ID order."""
    found: list[list[Document]] = [[]]
    size = 0
    for doc in sorted(documents, key=lambda doc: (state.KINDS.index(doc["kind"]), doc["id"])):
        length = len(canonical_text(doc).encode())
        if found[-1] and (len(found[-1]) >= max_objects or size + length > max_bytes - ENVELOPE):
            found.append([])
            size = 0
        found[-1].append(doc)
        size += length
    return found if found[-1] else []


def begin(
    engine: SyncEngine, origin: str, account_data: dict, head: int, check: Callable[[int], None],
) -> tuple[state.Replacement, list[Document]]:
    """Read the live local objects and the change clock, then record the replacement.

    Args:
        check: Called with the change clock read with the objects; what it raises records nothing.

    Returns:
        The record and the documents to stage (objects that cannot be published stay local).
    """

    def read(connection: Connection) -> tuple[list[Document], int]:
        documents, _refused = local_documents(connection, engine.supported)
        live = [doc for doc in documents.values() if doc.get("deleted") is not True]
        return live, state.clock(connection)

    documents, horizon = engine._read(read)
    check(horizon)
    record = state.Replacement(
        str(uuid4()), origin, engine.device_id, account_data["id"], account_data["generation"], head, horizon, "staging",
    )

    def insert(connection: Connection) -> None:
        if state.replacement(connection) is not None:
            raise ReplacementFailed("replacement-pending")
        connection.exec_driver_sql(
            """INSERT INTO sync_replacement (singleton, id, origin, device_id, account_data_id, generation, head,
            horizon, phase, started_at) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (record.id, origin, record.device_id, record.account_data_id, record.generation, head, horizon,
             record.phase, timestamp()),
        )

    engine._write(insert)
    logger.info("Sync replacement recorded", extra={"objects": len(documents), "horizon": horizon})
    return record, documents


def _refused(engine: SyncEngine, answer: dict[str, Any]) -> None:
    """End the replacement on a refusal: the record goes, nothing changed on the server."""
    code = answer.get("error")
    engine._write(_drop)
    logger.info("Sync replacement refused", extra={"error": code, "head": answer.get("head")})
    if code == "precondition-failed":
        raise ReplacementFailed(code)
    raise FirstBindingRefused(code if isinstance(code, str) else "invalid-answer")


def _upload(engine: SyncEngine, documents: list[Document], hashes: list[str]) -> None:
    attachments = {doc["sha256"]: doc for doc in documents if doc["kind"] == "attachment"}
    for sha256 in hashes:
        doc = attachments.get(sha256)
        if doc is None:
            raise OriginalMissing(f"The server needs original {sha256}, which was not staged.")
        source = doc["id"]
        if not files.verified(engine.directory, source, sha256, doc["byte_size"]):
            source = engine._read(lambda c: files.local_source(c, engine.directory, sha256, doc["byte_size"]))
        if source is None:
            raise OriginalMissing(f"The local original {sha256} is missing.")
        files.upload(engine.client, engine.directory, source, sha256, doc["byte_size"], engine.fault)
        engine.result.uploaded += 1


def send(engine: SyncEngine, record: state.Replacement, documents: list[Document]) -> dict[str, Any]:
    """Start, stage and activate the replacement; returns its state after the activation.

    Raises:
        ReplacementFailed: The server refused it with ``precondition-failed``; the record is gone.
        FirstBindingRefused: Another refusal; the record is gone.
        TransportError, Unauthorized, FileRefused, OriginalMissing: The outcome is open; the record
            stays and ``settle`` asks for the state later.
    """
    account_data = {"id": record.account_data_id, "generation": record.generation}
    answer = engine.client.start_replacement(record.id, account_data, record.head)
    if answer["status"] != "staging":
        _refused(engine, answer)
    limits = engine.limits
    split = pages(documents, limits["max_batch_objects"], limits["max_message_bytes"])
    for number, page in enumerate(split, 1):
        answer = engine.client.stage_replacement(record.id, number, page)
        if answer["status"] != "staging":
            _refused(engine, answer)
        engine.fault("stage")
    engine._write(lambda c: c.exec_driver_sql("UPDATE sync_replacement SET phase = 'activating'"))
    for _attempt in range(ATTEMPTS):
        try:
            answer = engine.client.activate_replacement(record.id, len(split), len(documents), digest(documents))
        except TransportError:
            # The answer was lost: the state tells whether the activation arrived.
            answer = engine.client.replacement_status(record.id)
            if answer["status"] == "staging":
                continue
        if answer.get("error") == "missing-file":
            _upload(engine, documents, answer.get("files", []))
            continue
        if answer["status"] in ("backing-up", "activated", "failed") or answer.get("error") == "unknown-replacement":
            return answer
        _refused(engine, answer)
    raise TransportError("The replacement could not be activated.")


def settle(engine: SyncEngine, answer: dict[str, Any] | None = None) -> str:
    """Act on the state of the recorded replacement: bind after ``activated``, drop it after a failure.

    Args:
        answer: The state just received; otherwise it is asked for.

    Returns:
        ``activated`` (bound to the new generation) or ``pending`` (the server is still working).

    Raises:
        ReplacementFailed: The replacement failed, is unknown, or was never activated (after a
            restart); the record is gone and the earlier binding is unchanged.
    """
    record = engine._read(state.replacement)
    if record is None:
        raise ReplacementFailed("unknown-replacement")
    if answer is None:
        answer = engine.client.replacement_status(record.id)
    status = answer["status"]
    if status == "backing-up":
        return "pending"
    if status == "activated":
        _bind(engine, record, answer)
        return "activated"
    if status == "failed":
        reason = answer.get("reason", "interrupted")
    elif answer.get("error") == "unknown-replacement":
        reason = "unknown-replacement"
    elif status == "staging":
        # Activation never arrived and the staged documents are gone with the process.
        reason = "interrupted"
    else:
        # The outcome stays open: the record is kept for the next attempt.
        raise FirstBindingRefused(answer.get("error", "invalid-answer"))
    engine._write(_drop)
    logger.info("Sync replacement failed", extra={"reason": reason})
    raise ReplacementFailed(reason)


def _bind(engine: SyncEngine, record: state.Replacement, activated: dict[str, Any]) -> None:
    """Bind to the new generation: its snapshot is the base, marks up to the horizon are confirmed."""
    answer, assembled, position = read_server(engine)
    if answer["account_data"] != activated["account_data"]:
        # Another replacement followed: compare again (the server holds this device's data or newer).
        engine._write(_drop)
        raise ReplacementFailed("superseded")
    documents = list(assembled["objects"].values())
    live = {doc["id"] for doc in documents if doc.get("kind") in state.KINDS and doc.get("deleted") is not True}

    def keeps(mark: state.Mark) -> bool:
        # Later changes and objects the server does not hold live stay marked, so they stay local.
        return mark.counter > record.horizon or mark.object_id not in live

    kept: list[state.Mark] = []

    def prepare(connection: Connection) -> None:
        if state.replacement(connection) != record:
            raise ReplacementFailed("unknown-replacement")
        kept.extend(mark for mark in state.marks(connection) if keeps(mark))
        state.create_binding(connection, record.origin, answer["account_data"], record.device_id,
                             answer["device"]["last_sequence"], timestamp())
        for mark in kept:
            connection.exec_driver_sql(
                "INSERT INTO sync_marks (kind, object_id, counter) VALUES (?, ?, ?)", (mark.kind, mark.object_id, mark.counter),
            )

    def finish(connection: Connection) -> None:
        # A later change of a staged object was made on the uploaded document, which is now its base.
        for mark in kept:
            if mark.object_id in live:
                connection.exec_driver_sql(
                    "UPDATE sync_marks SET edit_base = NULL WHERE kind = ? AND object_id = ?", (mark.kind, mark.object_id),
                )
        _drop(connection)

    marked = {mark.object_id for mark in engine._read(state.marks) if keeps(mark)}
    with engine.provided(documents, kept=marked):
        engine.commit(documents, assembled["cursor"], position, account_data=answer["account_data"],
                      prepare=prepare, finish=finish)
    logger.info("Sync binding created by replacement", extra={"position": position, "kept": len(kept)})

