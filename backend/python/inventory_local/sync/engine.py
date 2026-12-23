"""One complete sync run of the Local backend against its bound server (contract 1).

A run: hello → send the pending operations in sequence order (unanswered ones with the same sequence
and payload; resolutions of open cases wait here, see ``resolutions``) → read the feed (or a snapshot)
to its head and apply it → build a batch from the marks against base or edit base → persist it →
send it → handle the answer → read the feed → … → confirm the applied position and the highest
answered sequence. Every step that changes local state commits in one local transaction together with
what it describes; an interrupted run leaves either the old or the new state, and the next run
continues from the stored state (pending operations are resent, never rebuilt).

The run ends early, keeping all pending work, on a transport error or ``busy``; it pauses the
binding (``paused`` with the error code) on a binding, device, cursor or sequence problem it cannot
resolve itself, and locks it (``locked`` with the missing capabilities) when an update is needed.
Local work continues in every case.
"""

import logging
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy.engine import Connection

from inventory_domain.identity import timestamp
from inventory_domain.sync.canonical import canonical_text, content_hash
from inventory_domain.sync.projection import Document
from inventory_domain.sync.protocol import assemble_snapshot

from ..attachments import ManagedOriginals
from ..device_credentials import CredentialError
from ..sqlite import SqliteStore
from . import originals as files
from . import resolutions, state
from .apply import apply_documents, case_attachments, reconcile, returning_attachments, unsupported, write_local
from .client import FileRefused, SyncClient, Unauthorized
from .originals import OriginalMissing
from .projection import PROJECTION_PROBLEMS, TABLES, Unpublishable, project, project_reported
from .transport import Transport, TransportError
from .units import Entry, Unit, deletion_units

# Capabilities this version supports beyond contract 1.
CAPABILITIES: tuple[str, ...] = ()
LOCKING = ("unsupported-contract", "client-update-required", "server-update-required")
SNAPSHOT_CODES = ("cursor-expired", "invalid-cursor")
RESTART_CODES = ("snapshot-incomplete", "snapshot-mixed", "snapshot-expired")
ATTEMPTS = 3
# Bytes of a batch message besides its documents.
ENVELOPE = 4096
logger = logging.getLogger("inventory_local.sync")


class Stop(Exception):
    """End the run with ``outcome`` (``paused``, ``locked``, ``interrupted``) and the reason code."""

    def __init__(self, outcome: str, code: str | None = None):
        super().__init__(outcome, code)
        self.outcome = outcome
        self.code = code


@dataclass(slots=True)
class RunResult:
    """How a run ended: ``synchronized``, ``unbound``, ``paused``, ``locked`` or ``interrupted``.

    ``retry_after`` is the delay in seconds a ``busy`` sync answer or a file refusal asked for.
    """

    outcome: str
    code: str | None = None
    sent: int = 0
    applied: int = 0
    uploaded: int = 0
    downloaded: int = 0
    cases: int = 0
    retry_after: float | None = None


def _live_attachment(document: Document) -> bool:
    return document.get("kind") == "attachment" and document.get("deleted") is not True


def _originals(payload: dict[str, Any]) -> dict[str, Document]:
    """The attachment documents of a batch by the SHA-256 of their original: those it makes live, and
    those only its base names (a case may need them although the server released their original)."""
    documents = [*payload.get("base", {}).values(), *payload.get("changes", [])]
    return {doc["sha256"]: doc for doc in documents if _live_attachment(doc) and "sha256" in doc}


def _references(document: Document | None) -> set[str]:
    """The IDs a document refers to: structural parents, the group, cell fields and IDs in cells."""
    if document is None:
        return set()
    found = {document[key] for key in ("inventory_id", "field_id", "item_id", "group_id") if isinstance(document.get(key), str)}
    cells = document.get("cells")
    if isinstance(cells, dict):
        for field_id, value in cells.items():
            found.add(field_id)
            found.update(entry for entry in (value if isinstance(value, list) else [value]) if isinstance(entry, str))
    return found


def _unchanged(connection: Connection, document: Document, real: Document | None) -> bool:
    """Whether a marked object needs no proposal: equal to the document its change was made on (``real``),
    or deleted here without one while the server does not hold it live.

    A live server version the deletion was not made on (deleted right after a merge) was never seen
    here: the deletion is proposed without a base, and the server opens a ``deletion`` case.
    """
    if real is not None:
        return canonical_text(document) == canonical_text(real)
    if document.get("deleted") is not True:
        return False
    confirmed = state.base_document(connection, document["kind"], document["id"])
    return confirmed is None or confirmed.get("deleted") is True


def _dependencies(document: Document, base: Document | None, priors: dict[str, Document]) -> dict[str, Document]:
    """The prior documents of every object the change references, transitively."""
    found: dict[str, Document] = {}
    pending = _references(document) | _references(base)
    while pending:
        object_id = pending.pop()
        if object_id not in found and object_id in priors:
            found[object_id] = priors[object_id]
            pending |= _references(priors[object_id])
    return found


class SyncEngine:
    """Runs sync for the Local database behind ``store`` with the originals of ``originals``.

    Args:
        transport: Requests to the bound server with the device credential.
        device_id: The device ID of the current credential; it must equal the binding's.
        fault: Test hook called at defined steps (``persisted``, ``answered``, ``apply``,
            ``download``, ``upload``); an exception it raises aborts the run there.
        stopping: Whether the backend shuts down; the run then ends ``interrupted`` (``closing``)
            before its next operation or feed page.
    """

    def __init__(
        self, store: SqliteStore, originals: ManagedOriginals, transport: Transport, device_id: str | None,
        *, supported: Collection[str] = CAPABILITIES, fault: Callable[[str], None] | None = None,
        stopping: Callable[[], bool] | None = None,
    ):
        self.store = store
        self.originals = originals
        self.client = SyncClient(transport)
        self.device_id = device_id
        self.supported = tuple(supported)
        self.fault = fault or (lambda _step: None)
        self.stopping = stopping or (lambda: False)
        self.result = RunResult("synchronized")
        # Announced by the handshake of the run.
        self.limits: dict[str, int] = {}
        # Attachments a base names whose original neither the server nor this device holds any more.
        self.lost: set[str] = set()

    @property
    def directory(self) -> Path:
        return self.originals.directory

    def _read[T](self, work: Callable[[Connection], T]) -> T:
        with self.store.transaction() as tx:
            return work(tx.connection)

    def _write[T](self, work: Callable[[Connection], T]) -> T:
        with self.store.transaction(write=True) as tx:
            return work(tx.connection)

    def binding(self) -> state.Binding:
        found = self._read(state.binding)
        if found is None:
            raise Stop("unbound", "unbound")
        return found

    def handshake(self) -> dict[str, Any]:
        """Hello without account data (registers the device in the current generation); sets the limits.

        Raises:
            FirstBindingRefused: The server's refusal code.
            TransportError, Unauthorized: The server could not be asked.
        """
        answer = self.client.hello(list(self.supported), None)
        if answer["status"] != "ok":
            raise FirstBindingRefused(answer.get("error", "invalid-answer"))
        self.client.max_message_bytes = answer["limits"]["max_message_bytes"]
        self.limits = answer["limits"]
        return answer

    # Run

    def run(self) -> RunResult:
        """Run once; never raises for server, transport or binding problems (see ``RunResult``)."""
        try:
            if self._read(state.replacement) is not None:
                self._settle_replacement()
            current = self.binding()
            if current.state != "active":
                raise Stop(current.state, current.reason)
            if self.device_id is None:
                # A credential kept in memory only is gone after a restart: wait for new input.
                raise Stop("interrupted", "no-credential")
            if self.device_id != current.device_id:
                self._pause("device-mismatch")
            self._run(current)
        except Stop as stop:
            self.result.outcome, self.result.code = stop.outcome, stop.code
            if stop.code == "busy":
                self.result.retry_after = self.client.retry_after
        except Unauthorized:
            self._end(lambda: self._pause("unauthorized"))
        except FileRefused as refused:
            self.result.outcome, self.result.code = "interrupted", refused.code
            self.result.retry_after = refused.retry_after
        except TransportError:
            self.result.outcome, self.result.code = "interrupted", "transport"
        except CredentialError:
            self.result.outcome, self.result.code = "interrupted", "no-credential"
        except OriginalMissing:
            self.result.outcome, self.result.code = "interrupted", "original-mismatch"
        except FirstBindingRefused as refused:
            self.result.outcome, self.result.code = "interrupted", refused.code
        logger.info("Sync run ended", extra={
            "outcome": self.result.outcome, "code": self.result.code, "sent": self.result.sent,
            "applied": self.result.applied, "uploaded": self.result.uploaded, "downloaded": self.result.downloaded,
            "cases": self.result.cases,
        })
        return self.result

    def _settle_replacement(self) -> None:
        """A replacement this device started comes first: no batch is sent while it is open."""
        # The replacement module builds on this one.
        from .replacement import ReplacementFailed, settle

        try:
            if settle(self) == "pending":
                raise Stop("interrupted", "replacement-pending")
        except ReplacementFailed as failed:
            # Nothing changed on the server; the earlier binding (or none) continues.
            logger.info("Sync replacement ended without a change", extra={"reason": failed.reason})

    def _end(self, stop: Callable[[], None]) -> None:
        try:
            stop()
        except Stop as ended:
            self.result.outcome, self.result.code = ended.outcome, ended.code

    def _run(self, current: state.Binding) -> None:
        answer = self.client.hello(list(self.supported), {"id": current.account_data_id, "generation": current.generation})
        if answer["status"] != "ok":
            self._refused(answer, "hello")
        self.client.max_message_bytes = answer["limits"]["max_message_bytes"]
        self.limits = answer["limits"]
        self._check_sequence(current, answer["device"])
        # Read one at a time: a resolution may be added meanwhile, a refused batch moves later ones down.
        while (pending := self._read(state.pending_operations)):
            self._check_stopping()
            self._send(pending[0])
        self._catch_up()
        horizon = self._read(state.clock)
        while (built := self._build(horizon)) is not None:
            self._check_stopping()
            self._send(built)
            self._catch_up()
        self._reconcile()
        self._confirm()

    def _check_stopping(self) -> None:
        if self.stopping():
            raise Stop("interrupted", "closing")

    # Refusals

    def _refused(self, answer: dict[str, Any], route: str) -> None:
        code = answer.get("error")
        logger.info("Sync request refused", extra={
            "route": route, "error": code, "head": answer.get("head"), "retained_after": answer.get("retained_after"),
            "expected": answer.get("expected"), "missing": answer.get("missing"),
        })
        if code in LOCKING:
            self._lock(code, answer.get("missing"))
        if code == "busy":
            raise Stop("interrupted", "busy")
        self._pause(code if isinstance(code, str) else "invalid-answer")

    def _pause(self, reason: str) -> None:
        self._write(lambda connection: state.set_state(connection, "paused", reason))
        raise Stop("paused", reason)

    def _lock(self, reason: str, missing: list[str] | None) -> None:
        self._write(lambda connection: state.set_state(connection, "locked", reason, missing))
        raise Stop("locked", reason)

    def _check_sequence(self, current: state.Binding, device: dict[str, Any]) -> None:
        """Continue when the local counter equals the server's or every sequence after the server's is a
        pending operation (a batch and resolutions made meanwhile)."""
        server = device["last_sequence"]
        if current.last_sequence == server:
            return
        pending = {operation.sequence for operation in self._read(state.pending_operations)}
        if 0 < current.last_sequence - server <= len(pending) and all(
            sequence in pending for sequence in range(server + 1, current.last_sequence + 1)
        ):
            return
        logger.info("Sync sequence mismatch", extra={"local": current.last_sequence, "server": server})
        self._pause("sequence-mismatch")

    # Operations

    def _send(self, operation: state.Operation, depth: int = 0) -> None:
        current = self.binding()
        message = {
            "device_id": current.device_id, "generation": current.generation, "sequence": operation.sequence,
            "payload_sha256": operation.payload_sha256, "payload": operation.payload,
        }
        for _attempt in range(ATTEMPTS):
            answer = self.client.operation(message)
            self.result.sent += 1
            self.fault("answered")
            code = answer.get("error")
            if answer["status"] != "error" or (
                operation.payload.get("type") == "resolution" and code in resolutions.DECISION_ERRORS
            ):
                self._store_answer(operation, answer)
                return
            if code == "missing-file":
                lost = self._upload(operation, answer.get("files", []))
                if not lost:
                    continue
                # The refused operation consumed no sequence: the batch is rebuilt without these files.
                logger.info("Sync originals lost", extra={"attachments": len(lost)})
                self.lost |= lost
                self._write(lambda connection: self._retire_refused(connection, operation))
                return
            if code == "cursor-expired":
                logger.info("Sync request refused", extra={
                    "route": "operations", "error": code, "head": answer.get("head"),
                    "retained_after": answer.get("retained_after"),
                })
                # A refused operation consumed no sequence: the batch is rebuilt after a snapshot.
                self._write(lambda connection: self._retire_refused(connection, operation))
                self._snapshot()
                return
            if code == "sequence-gap" and depth == 0:
                # Operations persisted while this one was built (resolutions) go first, in order.
                expected = answer.get("expected")
                earlier = [
                    pending for pending in self._read(state.pending_operations)
                    if isinstance(expected, int) and expected <= pending.sequence < operation.sequence
                ]
                if earlier and earlier[0].sequence == expected:
                    for pending in earlier:
                        self._send(pending, depth + 1)
                    continue
            self._refused(answer, "operations")
        raise Stop("interrupted", "missing-file")

    def _store_answer(self, operation: state.Operation, answer: dict[str, Any]) -> None:
        """Store the answer; a superseded ``proposed`` or ``both`` resolution also writes its alternative
        as a local change in the same transaction, once the originals it needs are present."""
        alternative: list[Document] = []
        payload = operation.payload
        if payload.get("type") == "resolution":
            logger.info("Sync resolution answered", extra={
                "sequence": operation.sequence, "outcome": answer.get("error") or answer.get("status"),
            })
            if answer.get("status") == "superseded" and payload.get("choice") in resolutions.ALTERNATIVES:
                alternative = self._read(lambda connection: resolutions.alternative(connection, payload, self.supported))

        def store(connection: Connection) -> None:
            # Decided again on the state it is written to: a change made meanwhile wins.
            written = resolutions.alternative(connection, payload, self.supported) if alternative else []
            self._answered(connection, operation, answer, written)

        with self.provided(alternative, kept=()):
            self._write(store)

    def _answered(
        self, connection: Connection, operation: state.Operation, answer: dict[str, Any],
        alternative: list[Document] | None = None,
    ) -> None:
        connection.exec_driver_sql(
            "UPDATE sync_operations SET state = 'answered', answer = ?, answered_at = ? WHERE sequence = ?",
            (canonical_text(answer), timestamp(), operation.sequence),
        )
        proposed = {doc["id"]: doc for doc in operation.payload.get("changes", [])}
        for kind, object_id, counter in state.operation_objects(connection, operation.sequence):
            if not state.clear_mark(connection, kind, object_id, counter) and object_id in proposed:
                # Changed again after the batch was built: that change was made on what was proposed.
                state.set_edit_base(connection, kind, object_id, proposed[object_id])
        connection.exec_driver_sql(
            "DELETE FROM sync_protected_originals WHERE holder_kind = 'operation' AND holder_id = ?",
            (str(operation.sequence),),
        )
        if alternative:
            self.result.applied += write_local(connection, alternative)
            resolutions.propose_restored(connection, operation.payload, alternative)

    def _retire_refused(self, connection: Connection, operation: state.Operation) -> None:
        connection.exec_driver_sql("DELETE FROM sync_operations WHERE sequence = ?", (operation.sequence,))
        connection.exec_driver_sql(
            "DELETE FROM sync_protected_originals WHERE holder_kind = 'operation' AND holder_id = ?",
            (str(operation.sequence),),
        )
        # Later operations (resolutions persisted meanwhile) were never accepted: the server expects
        # this sequence next, so they move down by one and the sequence stays without a gap.
        later = [row[0] for row in connection.exec_driver_sql(
            "SELECT sequence FROM sync_operations WHERE sequence > ? ORDER BY sequence", (operation.sequence,),
        )]
        if later:
            connection.exec_driver_sql("PRAGMA defer_foreign_keys = ON")
        for sequence in later:
            connection.exec_driver_sql("UPDATE sync_operations SET sequence = ? WHERE sequence = ?", (sequence - 1, sequence))
            connection.exec_driver_sql(
                "UPDATE sync_operation_objects SET sequence = ? WHERE sequence = ?", (sequence - 1, sequence),
            )
            connection.exec_driver_sql(
                """UPDATE sync_protected_originals SET holder_id = ? WHERE holder_kind = 'operation' AND holder_id = ?""",
                (str(sequence - 1), str(sequence)),
            )
        last = operation.sequence + len(later)
        connection.exec_driver_sql("UPDATE sync_binding SET last_sequence = ? WHERE last_sequence = ?", (last - 1, last))

    def _upload(self, operation: state.Operation, hashes: list[str]) -> set[str]:
        """Upload the originals the server needs for a batch.

        Returns:
            The IDs of attachments only the batch's base names whose original this device does not hold
            either: it is gone, so nothing can bring them back.
        """
        lost: set[str] = set()
        live = {doc["id"] for doc in operation.payload.get("changes", []) if _live_attachment(doc)}
        attachments = _originals(operation.payload)
        for sha256 in hashes:
            doc = attachments.get(sha256)
            source = None
            if doc is not None and files.verified(self.directory, doc["id"], sha256, doc["byte_size"]):
                source = doc["id"]
            elif doc is not None:
                source = self._read(lambda c: files.local_source(c, self.directory, sha256, doc["byte_size"]))
            if source is None and doc is not None and doc["id"] not in live:
                lost.add(doc["id"])
                continue
            if source is None:
                self._write(lambda c: c.exec_driver_sql(
                    """INSERT OR REPLACE INTO sync_integrity_reports (kind, object_id, problem, detail, reported_at)
                    VALUES ('attachment', ?, 'original-missing', ?, ?)""",
                    (doc["id"] if doc else sha256, f"The server needs original {sha256}.", timestamp()),
                ))
                self._pause("original-missing")
            files.upload(self.client, self.directory, source, sha256, doc["byte_size"], self.fault)
            self.result.uploaded += 1
        return lost

    # Feed, snapshot and apply

    def _catch_up(self) -> None:
        current = self.binding()
        if current.cursor is None:
            self._snapshot()
            return
        cursor = current.cursor
        while True:
            self._check_stopping()
            page = self.client.feed(cursor)
            if page["status"] != "ok":
                if page.get("error") in SNAPSHOT_CODES:
                    logger.info("Sync request refused", extra={
                        "route": "feed", "error": page["error"], "head": page.get("head"),
                        "retained_after": page.get("retained_after"),
                    })
                    self._snapshot()
                    return
                self._refused(page, "feed")
            if not page["objects"] and page["cursor"] == cursor:
                return
            self._apply(page["objects"], page["cursor"], page["position"])
            cursor = page["cursor"]
            if page["position"] >= page["head"]:
                return

    def _snapshot(self) -> None:
        """Read a complete snapshot and apply it; marked objects keep their real base as edit base."""
        for _attempt in range(ATTEMPTS):
            first = self.client.snapshot()
            if first["status"] != "ok":
                if first.get("error") in RESTART_CODES:
                    continue
                self._refused(first, "snapshot")
            pages = [first]
            while pages[-1].get("last") is not True:
                page = self.client.snapshot(first["snapshot"], len(pages) + 1)
                if page["status"] != "ok":
                    if page.get("error") in RESTART_CODES:
                        break
                    self._refused(page, "snapshot")
                pages.append(page)
            else:
                assembled = assemble_snapshot(pages)
                if assembled["status"] == "complete":
                    self._apply(list(assembled["objects"].values()), assembled["cursor"], pages[-1]["position"])
                    return
        raise Stop("interrupted", "snapshot-incomplete")

    def _apply(self, documents: list[Document], cursor: str, position: int) -> None:
        missing = unsupported(documents, self.supported)
        if missing:
            logger.info("Sync content needs capabilities", extra={"missing": missing, "position": position})
            self._lock("unsupported-requires", missing)
        with self.provided(documents):
            self.commit(documents, cursor, position)

    @contextmanager
    def provided(self, documents: list[Document], kept: Collection[str] | None = None) -> Iterator[None]:
        """Verify, copy or download the originals an apply of ``documents`` needs and keep them from cleanup.

        Args:
            kept: IDs of objects whose local version the apply keeps; by default the marked ones.
        """
        needed = self.needed_originals(documents, kept)
        with self.originals.retain(needed):
            self.provide(needed)
            yield

    def needed_originals(self, documents: list[Document], kept: Collection[str] | None = None) -> dict[str, tuple[str, int]]:
        """``{attachment ID: (sha256, byte size)}`` an apply of ``documents`` needs (see ``provided``)."""
        return self._read(lambda c: self._needed_originals(c, documents, kept))

    def provide(self, needed: dict[str, tuple[str, int]]) -> None:
        """Make every needed original present: kept, copied from a local original or downloaded.

        Raises:
            TransportError, FileRefused, Unauthorized, OriginalMissing: A download failed.
        """
        for attachment_id, (sha256, byte_size) in needed.items():
            source = None
            if not files.verified(self.directory, attachment_id, sha256, byte_size):
                source = self._read(lambda c: files.local_source(c, self.directory, sha256, byte_size))
            outcome = files.provide(self.client, self.directory, attachment_id, sha256, byte_size, source, self.fault)
            self.result.downloaded += outcome == "downloaded"

    def commit(
        self, documents: list[Document], cursor: str, position: int, *, account_data: dict | None = None,
        prepare: Callable[[Connection], None] | None = None, finish: Callable[[Connection], None] | None = None,
    ) -> None:
        """Apply ``documents`` and move to ``position`` in one local transaction; the originals are provided.

        Args:
            account_data: Recorded with stored cases; by default the binding's.
            prepare: Runs first in the same transaction (a new binding).
            finish: Runs after the apply in the same transaction.
        """
        if account_data is None:
            current = self.binding()
            account_data = {"id": current.account_data_id, "generation": current.generation}

        def apply(connection: Connection) -> None:
            if prepare is not None:
                prepare(connection)
            applied = apply_documents(connection, documents, self.supported, account_data)
            if finish is not None:
                finish(connection)
            self.fault("apply")
            state.set_position(connection, cursor, position)
            self.result.applied += applied.written
            self.result.cases += applied.cases

        self._write(apply)

    def _needed_originals(
        self, connection: Connection, documents: list[Document], kept: Collection[str] | None = None,
    ) -> dict[str, tuple[str, int]]:
        """Originals the apply needs: live attachments it writes and the attachments open cases hold."""
        needed: dict[str, tuple[str, int]] = {}
        def keeps(object_id: str) -> bool:
            return state.mark(connection, "attachment", object_id) is not None if kept is None else object_id in kept

        for doc in documents:
            if _live_attachment(doc) and not keeps(doc["id"]):
                needed[doc["id"]] = (doc["sha256"], doc["byte_size"])
            elif doc.get("kind") not in state.KINDS and doc.get("status") == "open":
                for attachment_id, held in case_attachments(doc).items():
                    needed.setdefault(attachment_id, (held["sha256"], held["byte_size"]))
        return needed

    # Batches

    def _build(self, horizon: int) -> state.Operation | None:
        """Persist the next batch from marks up to ``horizon``, or ``None`` when nothing is left to send."""
        candidates = self._read(lambda c: self._attachment_candidates(c, horizon))
        verified = {
            key for key in candidates if files.verified(self.directory, key[0], key[1], key[2])
        }
        while True:
            built, returning = self._write(lambda c: self._persist_batch(c, horizon, verified))
            if returning:
                self._return(returning)
            if built is not None or not returning:
                return built

    def _return(self, marks: list[state.Mark]) -> None:
        """Clear marks whose change is not sent and bring their objects to the confirmed state, in one
        transaction, with the originals of returning attachments provided first. An object changed
        again meanwhile keeps its mark and content."""
        objects = [(mark.kind, mark.object_id) for mark in marks]

        def work(connection: Connection) -> None:
            cleared = [
                (mark.kind, mark.object_id) for mark in marks
                if state.clear_mark(connection, mark.kind, mark.object_id, mark.counter)
            ]
            self.result.applied += reconcile(connection, cleared, self.supported)
            state.drop_priors(connection)

        with self.provided(self._read(lambda c: returning_attachments(c, objects, self.supported)), kept=()):
            self._write(work)

    def _attachment_candidates(self, connection: Connection, horizon: int) -> set[tuple[str, str, int]]:
        found = set()
        for mark in state.marks(connection, horizon):
            if mark.kind != "attachment":
                continue
            row = connection.exec_driver_sql(
                "SELECT sha256, byte_size FROM inventory_attachments WHERE id = ? AND deleted_at IS NULL AND item_id IS NOT NULL",
                (mark.object_id,),
            ).first()
            if row is not None and row.sha256 is not None:
                found.add((mark.object_id, row.sha256, row.byte_size))
        return found

    def _entries(self, connection: Connection, horizon: int) -> tuple[list[Entry], list[state.Mark]]:
        """The changes to send; clears the marks of unchanged objects.

        Returns:
            The changes, and the still marked objects that are unchanged although their base advanced
            while they were marked: remote apply kept the confirmed state from them (``_return``).
        """
        entries = []
        outdated: list[state.Mark] = []

        def clear(mark: state.Mark) -> None:
            if mark.edit_base is not None:
                outdated.append(mark)
            else:
                state.clear_mark(connection, mark.kind, mark.object_id, mark.counter)

        priors = state.prior_documents(connection)
        for mark in state.marks(connection, horizon):
            base = mark.edit_base if mark.edit_base is not None else state.base_document(connection, mark.kind, mark.object_id)
            real = None if base is None or base.get("absent") is True else base
            document = project_reported(connection, mark.kind, mark.object_id, real, self.supported)
            if document is None:
                reported = connection.exec_driver_sql(
                    f"""SELECT 1 FROM sync_integrity_reports WHERE kind = ? AND object_id = ?
                    AND problem IN ({", ".join("?" * len(PROJECTION_PROBLEMS))})""",
                    (mark.kind, mark.object_id, *PROJECTION_PROBLEMS),
                ).first()
                if reported is None:
                    clear(mark)
                continue
            if _unchanged(connection, document, real):
                clear(mark)
                continue
            override = mark.edit_base
            if override is not None and real is not None and (
                state.base_document(connection, mark.kind, mark.object_id) is None
            ):
                # Proposed and withheld into a case, then changed again: the server does not know the
                # object and refuses a base for it. A deletion needs no proposal, a change is new to it.
                if document.get("deleted") is True:
                    clear(mark)
                    continue
                override = real = None
            entries.append(Entry(mark, document, override, _dependencies(document, real, priors)))
        return entries, outdated

    def _live_units(
        self, connection: Connection, live: list[Entry], verified: set[tuple[str, str, int]], limit_objects: int, limit_bytes: int,
    ) -> list[Unit]:
        """The units of live changes by kind (an item with its new attachments, a new field with its options),
        without those an original is missing for."""
        items = {entry.document["id"]: Unit([entry]) for entry in live if entry.document["kind"] == "item"}
        # The server withholds a new field together with its options only if they arrive together.
        fields: dict[str, tuple[Unit, int]] = {}
        units: list[Unit] = []
        for entry in live:
            kind = entry.document["kind"]
            if kind == "item":
                units.append(items[entry.document["id"]])
            elif kind == "attachment" and entry.document["item_id"] in items:
                items[entry.document["item_id"]].entries.append(entry)
            elif kind == "option" and entry.document["field_id"] in fields:
                unit, size = fields[entry.document["field_id"]]
                size += entry.size()
                if unit.objects() + Unit([entry]).objects() <= limit_objects and size <= limit_bytes:
                    unit.entries.append(entry)
                    fields[entry.document["field_id"]] = unit, size
                else:
                    units.append(Unit([entry]))
            else:
                units.append(Unit([entry]))
                if kind == "field" and state.base_document(connection, kind, entry.document["id"]) is None:
                    fields[entry.document["id"]] = units[-1], entry.size()
        sendable = []
        for unit in units:
            missing = [
                entry for entry in unit.entries if _live_attachment(entry.document)
                and (entry.document["id"], entry.document["sha256"], entry.document["byte_size"]) not in verified
            ]
            for entry in missing:
                connection.exec_driver_sql(
                    """INSERT OR REPLACE INTO sync_integrity_reports (kind, object_id, problem, detail, reported_at)
                    VALUES ('attachment', ?, 'original-missing', ?, ?)""",
                    (entry.document["id"], "The stored original is missing or does not match its hash.", timestamp()),
                )
            if not missing:
                sendable.append(unit)
        return sendable

    def _persist_batch(
        self, connection: Connection, horizon: int, verified: set[tuple[str, str, int]],
    ) -> tuple[state.Operation | None, list[state.Mark]]:
        """Persist the next batch, if anything can be sent.

        Returns:
            The operation, and the marks whose objects return to the confirmed state (``_return``).
        """
        current = state.binding(connection)
        limit_objects = self.limits["max_batch_objects"]
        limit_bytes = self.limits["max_message_bytes"] - ENVELOPE
        state.keep_proposed_bases(connection)
        entries, returning = self._entries(connection, horizon)
        state.drop_priors(connection)
        live = [entry for entry in entries if entry.document.get("deleted") is not True]
        deletions, withdrawn = deletion_units(
            connection, [entry for entry in entries if entry.document.get("deleted") is True],
            {entry.id: entry.document for entry in live}, self.supported, limit_objects, limit_bytes,
        )
        returning += [entry.mark for entry in withdrawn]
        units = self._live_units(connection, live, verified, limit_objects, limit_bytes) + deletions
        chosen: list[Entry] = []
        objects = size = 0
        for unit in units:
            if not unit.needs <= {entry.id for entry in chosen}:
                continue
            if unit.objects() > limit_objects or unit.size() > limit_bytes:
                for entry in unit.entries:
                    connection.exec_driver_sql(
                        """INSERT OR REPLACE INTO sync_integrity_reports (kind, object_id, problem, detail, reported_at)
                        VALUES (?, ?, 'batch-limit', ?, ?)""",
                        (entry.mark.kind, entry.mark.object_id, "The object with its attachments exceeds one batch.", timestamp()),
                    )
                continue
            if objects + unit.objects() > limit_objects or size + unit.size() > limit_bytes:
                break
            chosen.extend(unit.entries)
            objects += unit.objects()
            size += unit.size()
        if not chosen:
            return None, returning
        payload: dict[str, Any] = {"type": "batch", "base_position": current.position}
        overrides = {entry.document["id"]: entry.override for entry in chosen if entry.override is not None}
        changed = {entry.document["id"] for entry in chosen}
        for entry in chosen:
            for object_id, prior in entry.dependencies.items():
                if object_id not in changed:
                    overrides.setdefault(object_id, prior)
        overrides = {object_id: base for object_id, base in overrides.items() if object_id not in self.lost}
        if overrides:
            payload["base"] = overrides
        payload["changes"] = [entry.document for entry in chosen]
        sequence = current.last_sequence + 1
        digest = content_hash(payload)
        connection.exec_driver_sql(
            """INSERT INTO sync_operations (sequence, payload, payload_sha256, state, created_at)
            VALUES (?, ?, ?, 'pending', ?)""",
            (sequence, canonical_text(payload), digest, timestamp()),
        )
        connection.exec_driver_sql(
            "INSERT INTO sync_operation_objects (sequence, kind, object_id, counter) VALUES (?, ?, ?, ?)",
            [(sequence, entry.mark.kind, entry.mark.object_id, entry.mark.counter) for entry in chosen],
        )
        protected = [
            (entry.document["id"], entry.document["sha256"], entry.document["byte_size"], str(sequence))
            for entry in chosen if _live_attachment(entry.document)
        ]
        if protected:
            connection.exec_driver_sql(
                """INSERT INTO sync_protected_originals (attachment_id, sha256, byte_size, holder_kind, holder_id)
                VALUES (?, ?, ?, 'operation', ?)""",
                protected,
            )
        connection.exec_driver_sql("UPDATE sync_binding SET last_sequence = ?", (sequence,))
        built = state.Operation(sequence, state.parse(canonical_text(payload)), digest, "pending", None)
        self.fault("persisted")
        return built, returning

    def _reconcile(self) -> None:
        """Let objects of answered operations follow the confirmed state once the feed is applied; the
        originals of attachments that return are provided first."""

        def answered(connection: Connection) -> list[tuple[str, str]]:
            return [tuple(row) for row in connection.exec_driver_sql(
                """SELECT kind, object_id FROM sync_operation_objects WHERE sequence IN
                (SELECT sequence FROM sync_operations WHERE state = 'answered')"""
            )]

        def returning(connection: Connection) -> list[Document]:
            unmarked = [pair for pair in answered(connection) if state.mark(connection, *pair) is None]
            return returning_attachments(connection, unmarked, self.supported)

        def work(connection: Connection) -> None:
            self.result.applied += reconcile(connection, answered(connection), self.supported)
            state.settle_proposals(connection)
            state.drop_priors(connection)

        with self.provided(self._read(returning), kept=()):
            self._write(work)

    # Confirmation

    def _confirm(self) -> None:
        current = self.binding()
        if current.cursor is None:
            return
        sequence = self._read(state.highest_answered)
        answer = self.client.confirm(current.cursor, sequence)
        if answer["status"] != "ok":
            self._refused(answer, "confirm")
        self._write(lambda c: resolutions.retire_answered(c, answer["lower_bound"]))


def local_content(connection: Connection) -> bool:
    """Whether the Local data holds any active synchronized object."""
    return connection.exec_driver_sql(
        """SELECT EXISTS (SELECT 1 FROM inventory_groups WHERE deleted_at IS NULL)
        OR EXISTS (SELECT 1 FROM inventories WHERE deleted_at IS NULL)
        OR EXISTS (SELECT 1 FROM inventory_templates WHERE deleted_at IS NULL)"""
    ).scalar_one() == 1


# Active synchronized objects of the Local data, marked for a first binding against an empty server.
MARK_ALL = tuple(
    f"""INSERT INTO sync_marks (kind, object_id, counter)
    SELECT '{kind}', id, (SELECT value FROM sync_clock) FROM {table} WHERE deleted_at IS NULL{condition}"""
    for kind, table, condition in (
        ("group", "inventory_groups", ""), ("inventory", "inventories", ""), ("field", "inventory_fields", ""),
        ("option", "inventory_field_options", ""), ("template", "inventory_templates", ""), ("item", "inventory_items", ""),
        ("attachment", "inventory_attachments", " AND item_id IS NOT NULL"),
    )
)


class FirstBindingRefused(Exception):
    """A first binding is not possible here; ``code`` names why."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def read_server(engine: SyncEngine) -> tuple[dict[str, Any], dict[str, Any], int]:
    """Handshake without account data, then read a complete snapshot of the server's account data.

    Returns:
        The hello answer, the assembled snapshot (``objects`` by ID, cases included, and ``cursor``)
        and the snapshot's position.

    Raises:
        FirstBindingRefused: The server's refusal code of the handshake or snapshot.
        TransportError, Unauthorized: The server could not be asked.
    """
    answer = engine.handshake()
    pages = [engine.client.snapshot()]
    while pages[-1]["status"] == "ok" and pages[-1].get("last") is not True:
        pages.append(engine.client.snapshot(pages[0]["snapshot"], len(pages) + 1))
    if pages[-1]["status"] != "ok":
        raise FirstBindingRefused(pages[-1].get("error", "invalid-answer"))
    assembled = assemble_snapshot(pages)
    if assembled["status"] != "complete":
        raise FirstBindingRefused(assembled.get("error", "snapshot-incomplete"))
    return answer, assembled, pages[-1]["position"]


def bind_first(engine: SyncEngine, origin: str) -> RunResult:
    """Bind the Local data to the server's account data when one side is empty, then run once.

    Local data and empty server data: bind at the snapshot's position and propose every active local
    object against an empty base. Empty local data: bind and apply the snapshot. Data on both sides
    needs the first comparison of a later version and is refused.

    Raises:
        FirstBindingRefused: ``already-bound``, ``device-mismatch``, ``data-on-both-sides`` or the
            server's refusal code of the handshake or snapshot.
        TransportError, Unauthorized: The server could not be asked.
    """
    if engine._read(state.binding) is not None:
        raise FirstBindingRefused("already-bound")
    if engine.device_id is None:
        raise FirstBindingRefused("device-mismatch")
    answer, assembled, position = read_server(engine)
    server_data = bool(assembled["objects"])
    if server_data and engine._read(local_content):
        raise FirstBindingRefused("data-on-both-sides")

    def bind(connection: Connection) -> None:
        state.create_binding(
            connection, origin, answer["account_data"], engine.device_id, answer["device"]["last_sequence"], timestamp(),
        )
        if not server_data:
            state.set_position(connection, assembled["cursor"], position)
            connection.exec_driver_sql("UPDATE sync_clock SET value = value + 1")
            for statement in MARK_ALL:
                connection.exec_driver_sql(statement)

    engine._write(bind)
    logger.info("Sync binding created", extra={"server_data": server_data, "position": position})
    if server_data:
        try:
            engine._apply(list(assembled["objects"].values()), assembled["cursor"], position)
        except Stop as stop:
            return RunResult(stop.outcome, stop.code)
    return engine.run()


def _settle_equal(connection: Connection, supported: Collection[str]) -> None:
    """Drop the marks of objects whose local document equals their new base: nothing is sent for them."""
    for mark in state.marks(connection):
        base = state.base_document(connection, mark.kind, mark.object_id)
        if base is None or base.get("deleted") is True:
            continue
        try:
            local = project(connection, mark.kind, mark.object_id, base, supported)
        except Unpublishable:
            continue
        if local is not None and canonical_text(local) == canonical_text(base):
            connection.exec_driver_sql(
                "DELETE FROM sync_marks WHERE kind = ? AND object_id = ?", (mark.kind, mark.object_id),
            )


def bind_merged(
    engine: SyncEngine, origin: str, account_data: dict, last_sequence: int, documents: list[Document], cursor: str,
    position: int,
) -> None:
    """Bind anew at a snapshot and merge it with the Local data as a union (spec section 9 on the server).

    In one local transaction: fresh sync state at the snapshot's position (earlier marks, base and
    operations retired; stored cases kept), every active local object marked, then the snapshot
    applied. A marked object keeps its local version with an absent edit base, so the server opens a
    ``creation`` case where it holds it differently; an object equal on both sides gets its base and no
    mark; server-only objects are written, also over a local deletion. The next run sends the marks.
    With one side empty this is the first binding of ``bind_first``.

    Raises:
        FirstBindingRefused: ``unsupported-requires`` when the snapshot needs capabilities this version lacks.
        TransportError, FileRefused, Unauthorized, OriginalMissing: An original could not be provided; nothing changed.
    """
    if unsupported(documents, engine.supported):
        raise FirstBindingRefused("unsupported-requires")

    def bind(connection: Connection) -> None:
        state.create_binding(connection, origin, account_data, engine.device_id, last_sequence, timestamp())
        connection.exec_driver_sql("UPDATE sync_clock SET value = value + 1")
        for statement in MARK_ALL:
            connection.exec_driver_sql(statement)

    # Every active local object is marked by the bind and keeps its local version.
    kept = {object_id for _kind, object_id in engine._read(live_objects)}
    with engine.provided(documents, kept):
        engine.commit(
            documents, cursor, position, account_data=account_data, prepare=bind,
            finish=lambda connection: _settle_equal(connection, engine.supported),
        )
    logger.info("Sync binding created by merge", extra={"position": position, "objects": len(documents)})


def live_objects(connection: Connection) -> list[tuple[str, str]]:
    """``(kind, id)`` of every active synchronized object of the Local data."""
    found = []
    for kind, table in TABLES.items():
        condition = " AND item_id IS NOT NULL" if kind == "attachment" else ""
        found += [(kind, row[0]) for row in connection.exec_driver_sql(f"SELECT id FROM {table} WHERE deleted_at IS NULL{condition}")]
    return found


def bind_replacing(
    engine: SyncEngine, origin: str, account_data: dict, last_sequence: int, documents: list[Document], cursor: str,
    position: int, check: Callable[[Connection], None] | None = None,
) -> None:
    """Replace the Local data by a snapshot and bind at its position, in one local transaction.

    The caller runs this as an exclusive storage operation after a Local backup, with the originals
    provided (``engine.provided(documents, kept=())``). Every active local object the
    snapshot lacks as a live object is removed as a tombstone apply would; every snapshot document is
    written and its open cases stored; fresh sync state replaces the binding (marks, base and
    operations retired, stored cases kept). Capture marks nothing.

    Args:
        check: Runs first in the transaction; what it raises leaves everything unchanged.

    Raises:
        FirstBindingRefused: ``unsupported-requires`` when the snapshot needs capabilities this version lacks.
    """
    if unsupported(documents, engine.supported):
        raise FirstBindingRefused("unsupported-requires")
    # Objects the snapshot holds as tombstones are removed by their own document.
    known = {doc["id"] for doc in documents if doc.get("kind") in state.KINDS}
    removed: list[Document] = []

    def bind(connection: Connection) -> None:
        if check is not None:
            check(connection)
        state.create_binding(connection, origin, account_data, engine.device_id, last_sequence, timestamp())
        removed.extend(
            {"kind": kind, "id": object_id, "deleted": True}
            for kind, object_id in live_objects(connection) if object_id not in known
        )
        applied = apply_documents(connection, removed, engine.supported, account_data)
        engine.result.applied += applied.written
        # The server never confirmed these objects: they get no base.
        for doc in removed:
            connection.exec_driver_sql("DELETE FROM sync_base WHERE kind = ? AND object_id = ?", (doc["kind"], doc["id"]))

    engine.commit(documents, cursor, position, account_data=account_data, prepare=bind)
    logger.info("Local data replaced by the server's", extra={"position": position, "removed": len(removed)})
