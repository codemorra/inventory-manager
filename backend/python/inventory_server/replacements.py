"""Replacement of an account's data by one of its devices (``contracts/sync/spec.md`` section 11.7).

A device that decided to keep its own data starts a replacement against the account data and feed
head it compared with, stages its live object documents page by page and activates. An accepted
activation runs as a job of this server process: under the maintenance lock in ``backup`` mode it
writes an account backup with origin ``pre-replacement`` (never pruned) and then activates the staged
state in one account transaction: staged documents become the objects' documents, every other object
becomes a tombstone, the account's cases and feed go, the account data gets the next generation with
an empty feed and the starting device is registered in it. While a replacement backs up and activates
(state ``backing-up``), operations and confirmations of the account answer ``busy``
(:func:`running`).

Every request works on the requesting device's own replacements in its own account and runs in a
short transaction that locks the account data row first, like every writer of the account. Records,
pages and staged documents are server state, never part of a backup archive. A replacement that is
not activated within ``STAGING_LIFETIME`` is dropped; a finished one is kept for ``FINISHED_LIFETIME``
so that a device that lost an answer can still ask for the outcome. A job interrupted by a server stop
leaves its record ``backing-up``; :meth:`Replacements.recover` marks it ``failed`` (``interrupted``)
at the next start; nothing of it was committed.
"""

import logging
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, Engine, Row, delete, func, insert, select, update

from inventory_domain.sync.canonical import canonical_text, content_hash, parse_message
from inventory_domain.sync.protocol import (
    check_account_data, check_replacement_page, replacement_digest, unresolved_references,
)

from . import backups, devices, files
from .database import write_connection
from .devices import Device, DeviceRevoked
from .files import FileError
from .root import MaintenanceBusy, ServerPaths, hold_maintenance_lock
from .schema import (
    account_data, feed_entries, file_references, objects, replacement_documents, replacement_pages, replacements,
)
from .store import CHUNK, UUID_TEXT
from .sync_service import (
    CAPABILITIES, MAX_BATCH_OBJECTS, Answer, encode_cursor, error, read_connection, register_device,
)

logger = logging.getLogger("inventory_server.sync")

STAGING_LIFETIME = timedelta(hours=24)
FINISHED_LIFETIME = timedelta(days=30)
# ``Retry-After`` of a ``busy`` refusal while a replacement backs up and activates.
BUSY_RETRY_SECONDS = 10
EXPIRY_INTERVAL_SECONDS = 600
COUNTER_MAX = 2**53 - 1
SHA256_LENGTH = 64

# Test hook: called in the job thread with the name of each stage (``locked`` after the maintenance
# lock is held, ``accepted`` after the record is ``backing-up``, ``backed-up`` after the backup).
stage_hook: Callable[[str], None] | None = None


def _stage(name: str) -> None:
    if stage_hook is not None:
        stage_hook(name)


def _now() -> datetime:
    return datetime.now(UTC)


def _text(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _counter(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= COUNTER_MAX


def _uuid(value: object) -> bool:
    return isinstance(value, str) and UUID_TEXT.match(value) is not None


def busy() -> Answer:
    """The refusal of a write while a replacement of the account backs up and activates."""
    return Answer({"status": "error", "error": "busy"}, retry_after=BUSY_RETRY_SECONDS)


def running(connection: Connection, account_id: str) -> bool:
    """Whether a replacement of the account backs up or activates; writers answer :func:`busy` then."""
    return connection.execute(
        select(replacements.c.id).where(replacements.c.account_id == account_id, replacements.c.state == "backing-up")
    ).first() is not None


@dataclass(frozen=True, slots=True)
class AccountState:
    """The locked account data row: identity, generation and feed head."""

    data_id: str
    generation: int
    head: int


@contextmanager
def _locked(engine: Engine, account_id: str) -> Iterator[tuple[Connection, AccountState]]:
    """A write transaction holding the account data row lock (see ``store.account_transaction``)."""
    with write_connection(engine) as connection, connection.begin():
        row = connection.execute(
            select(account_data.c.data_id, account_data.c.generation, account_data.c.feed_head)
            .where(account_data.c.account_id == account_id).with_for_update()
        ).one()
        yield connection, AccountState(row.data_id, row.generation, row.feed_head)


def _record(connection: Connection, account_id: str, replacement_id: str, now: datetime) -> Row | None:
    """The account's replacement ``replacement_id`` unless it expired."""
    return connection.execute(
        select(replacements).where(
            replacements.c.account_id == account_id, replacements.c.id == replacement_id,
            (replacements.c.state == "backing-up") | (replacements.c.expires_at > _text(now)),
        )
    ).one_or_none()


def _own(connection: Connection, device: Device, replacement_id: str, now: datetime) -> Row | None:
    row = _record(connection, device.account_id, replacement_id, now)
    return row if row is not None and row.device_id == device.id else None


def _state(connection: Connection, row: Row) -> Answer:
    """The answer naming the replacement's state with its members (spec section 11.7)."""
    members: dict[str, Any] = {"status": row.state, "replacement_id": row.id}
    if row.state == "staging":
        counts = connection.execute(
            select(func.count(), func.coalesce(func.sum(replacement_pages.c.objects), 0)).where(
                replacement_pages.c.account_id == row.account_id, replacement_pages.c.replacement_id == row.id,
            )
        ).one()
        members |= {"pages": counts[0], "objects": int(counts[1])}
    elif row.state == "activated":
        members |= {
            "account_data": {"id": row.data_id, "generation": row.new_generation},
            "cursor": encode_cursor(row.data_id, row.new_generation, 0), "position": 0,
        }
    elif row.state == "failed":
        members["reason"] = row.reason
    return Answer(members)


def _drop_staged(connection: Connection, account_id: str, replacement_ids: list[str]) -> None:
    """Delete the staged pages and documents of the given replacements."""
    for start in range(0, len(replacement_ids), CHUNK):
        chunk = replacement_ids[start:start + CHUNK]
        for table in (replacement_documents, replacement_pages):
            connection.execute(delete(table).where(table.c.account_id == account_id, table.c.replacement_id.in_(chunk)))


def _finish(connection: Connection, account_id: str, replacement_ids: list[str], now: datetime, **values: Any) -> None:
    """Move replacements to a final state, drop what they staged and keep the records ``FINISHED_LIFETIME``."""
    if not replacement_ids:
        return
    _drop_staged(connection, account_id, replacement_ids)
    connection.execute(
        update(replacements).where(replacements.c.account_id == account_id, replacements.c.id.in_(replacement_ids))
        .values(updated_at=_text(now), expires_at=_text(now + FINISHED_LIFETIME), **values)
    )


def _staged(connection: Connection, account_id: str, replacement_id: str) -> list[Row]:
    return connection.execute(
        select(replacement_documents.c.object_id, replacement_documents.c.kind, replacement_documents.c.page,
               replacement_documents.c.document, replacement_documents.c.content_hash)
        .where(replacement_documents.c.account_id == account_id, replacement_documents.c.replacement_id == replacement_id)
    ).all()


@dataclass(slots=True)
class _Activation:
    """The hand-over between an activation request and its job thread: the answer, or what the job raised."""

    answer: Answer | BaseException | None = None
    decided: threading.Event = field(default_factory=threading.Event)

    def decide(self, answer: Answer | BaseException) -> None:
        self.answer = answer
        self.decided.set()


class Replacements:
    """The replacement service of one server process: requests, jobs, recovery and expiry.

    Args:
        engine: The server database.
        paths: The server root (maintenance lock and originals for the backup).
        backup_directory: Where the ``pre-replacement`` account backups are written.
        free_space_reserve: Bytes a backup leaves free on the backup directory's file system.
    """

    def __init__(self, engine: Engine, paths: ServerPaths, backup_directory: Path, free_space_reserve: int = 0):
        self.engine = engine
        self.paths = paths
        self.backup_directory = backup_directory
        self.free_space_reserve = free_space_reserve
        self._jobs: list[threading.Thread] = []
        self._jobs_lock = threading.Lock()

    # Requests.

    def start(self, device: Device, message: Mapping[str, Any]) -> Answer:
        """Start a replacement ``{replacement_id, account_data, head}`` or answer the state of the same one.

        Raises:
            DeviceRevoked: The device was revoked or its account locked.
        """
        replacement_id, binding, head = message.get("replacement_id"), message.get("account_data"), message.get("head")
        if (
            not _uuid(replacement_id) or not isinstance(binding, dict) or set(binding) != {"id", "generation"}
            or not _uuid(binding["id"]) or not _counter(binding["generation"]) or binding["generation"] < 1
            or not _counter(head)
        ):
            return error("invalid-message")
        now = _now()
        with _locked(self.engine, device.account_id) as (connection, state):
            devices.require_device(connection, device.account_id, device.id)
            existing = connection.execute(
                select(replacements).where(replacements.c.account_id == device.account_id, replacements.c.id == replacement_id)
            ).one_or_none()
            if existing is not None and _record(connection, device.account_id, replacement_id, now) is None:
                # Expired but not yet removed: the ID is free again.
                _drop_staged(connection, device.account_id, [replacement_id])
                connection.execute(delete(replacements).where(
                    replacements.c.account_id == device.account_id, replacements.c.id == replacement_id,
                ))
                existing = None
            if existing is not None:
                same = (existing.device_id, existing.data_id, existing.generation, existing.head) == (
                    device.id, binding["id"], binding["generation"], head,
                )
                return _state(connection, existing) if same else error("invalid-message")
            mismatch = check_account_data(binding, {"id": state.data_id, "generation": state.generation})
            if mismatch is not None:
                return Answer(mismatch)
            if running(connection, device.account_id):
                return busy()
            if head != state.head:
                return error("precondition-failed", head=state.head)
            earlier = connection.execute(
                select(replacements.c.id).where(
                    replacements.c.account_id == device.account_id, replacements.c.device_id == device.id,
                    replacements.c.state.in_(("staging", "failed")),
                )
            ).scalars().all()
            _drop_staged(connection, device.account_id, list(earlier))
            if earlier:
                connection.execute(delete(replacements).where(
                    replacements.c.account_id == device.account_id, replacements.c.id.in_(earlier),
                ))
            connection.execute(insert(replacements).values(
                account_id=device.account_id, id=replacement_id, device_id=device.id, data_id=state.data_id,
                generation=state.generation, head=state.head, state="staging", reason=None, new_generation=None,
                created_at=_text(now), updated_at=_text(now), expires_at=_text(now + STAGING_LIFETIME),
            ))
            row = _own(connection, device, replacement_id, now)
            answer = _state(connection, row)
        logger.info("Replacement started", extra={"account": device.account_id, "device": device.id, "replacement": replacement_id})
        return answer

    def stage(self, device: Device, message: Mapping[str, Any]) -> Answer:
        """Stage one page ``{replacement_id, page, documents}`` of the device's replacement.

        Raises:
            DeviceRevoked: The device was revoked or its account locked.
        """
        replacement_id = message.get("replacement_id")
        if not _uuid(replacement_id):
            return error("invalid-message")
        decision = check_replacement_page(message, {"capabilities": list(CAPABILITIES), "max_batch_objects": MAX_BATCH_OBJECTS})
        if decision["status"] != "ok":
            return Answer(decision)
        documents: list[dict] = message["documents"]
        page = message["page"]
        page_hash = content_hash(documents)
        now = _now()
        with _locked(self.engine, device.account_id) as (connection, _state_now):
            devices.require_device(connection, device.account_id, device.id)
            row = _own(connection, device, replacement_id, now)
            if row is None:
                return error("unknown-replacement")
            if row.state != "staging":
                return _state(connection, row)
            staged_page = connection.execute(
                select(replacement_pages.c.content_hash).where(
                    replacement_pages.c.account_id == device.account_id,
                    replacement_pages.c.replacement_id == replacement_id, replacement_pages.c.page == page,
                )
            ).scalar_one_or_none()
            if staged_page is not None:
                return _state(connection, row) if staged_page == page_hash else error("invalid-message")
            ids = [doc["id"] for doc in documents]
            for start in range(0, len(ids), CHUNK):
                if connection.execute(select(replacement_documents.c.object_id).where(
                    replacement_documents.c.account_id == device.account_id,
                    replacement_documents.c.replacement_id == replacement_id,
                    replacement_documents.c.object_id.in_(ids[start:start + CHUNK]),
                )).first() is not None:
                    return error("invalid-message")
            connection.execute(insert(replacement_pages).values(
                account_id=device.account_id, replacement_id=replacement_id, page=page, objects=len(documents),
                content_hash=page_hash,
            ))
            if documents:
                connection.execute(insert(replacement_documents), [
                    {"account_id": device.account_id, "replacement_id": replacement_id, "object_id": doc["id"],
                     "kind": doc["kind"], "page": page, "document": canonical_text(doc), "content_hash": content_hash(doc)}
                    for doc in documents
                ])
            connection.execute(update(replacements).where(
                replacements.c.account_id == device.account_id, replacements.c.id == replacement_id,
            ).values(updated_at=_text(now)))
            return _state(connection, row)

    def status(self, device: Device, replacement_id: object) -> Answer:
        """The state of the device's replacement, or ``unknown-replacement``."""
        if not _uuid(replacement_id):
            return error("invalid-message")
        with read_connection(self.engine) as connection:
            row = _own(connection, device, replacement_id, _now())
            return error("unknown-replacement") if row is None else _state(connection, row)

    def activate(self, device: Device, message: Mapping[str, Any]) -> Answer:
        """Activate the device's staged replacement ``{replacement_id, pages, objects, digest}``.

        The checks that read only the staged documents run here; the job thread then takes the
        maintenance lock, re-checks generation, head and originals under the account lock, moves the
        record to ``backing-up`` and answers through :class:`_Activation` before it backs up.

        Raises:
            DeviceRevoked: The device was revoked or its account locked.
        """
        replacement_id, pages, count, digest = (
            message.get("replacement_id"), message.get("pages"), message.get("objects"), message.get("digest"),
        )
        if (
            not _uuid(replacement_id) or not _counter(pages) or not _counter(count) or not isinstance(digest, str)
            or len(digest) != SHA256_LENGTH
        ):
            return error("invalid-message")
        with read_connection(self.engine) as connection:
            row = _own(connection, device, replacement_id, _now())
            if row is None:
                return error("unknown-replacement")
            if row.state != "staging":
                return _state(connection, row)
            staged = _staged(connection, device.account_id, replacement_id)
            numbers = sorted(connection.execute(select(replacement_pages.c.page).where(
                replacement_pages.c.account_id == device.account_id, replacement_pages.c.replacement_id == replacement_id,
            )).scalars())
            documents = {entry.object_id: parse_message(entry.document) for entry in staged}
            if (
                numbers != list(range(1, pages + 1)) or len(staged) != count
                or replacement_digest(documents.values()) != digest or unresolved_references(documents)
                or self._kind_conflict(connection, device.account_id, {entry.object_id: entry.kind for entry in staged})
            ):
                return error("invalid-message")
        attachments = sorted(
            {(doc["sha256"], doc["byte_size"]) for doc in documents.values() if doc["kind"] == "attachment"}
        )
        handover = _Activation()
        job = threading.Thread(
            target=self._job, args=(device, row, attachments, handover), name="sync-replacement", daemon=True,
        )
        with self._jobs_lock:
            self._jobs = [thread for thread in self._jobs if thread.is_alive()]
            self._jobs.append(job)
        job.start()
        handover.decided.wait()
        if isinstance(handover.answer, BaseException):
            raise handover.answer
        return handover.answer

    @staticmethod
    def _kind_conflict(connection: Connection, account_id: str, kinds: dict[str, str]) -> bool:
        """Whether a staged ID names an object of another kind or a case of the account."""
        ids = list(kinds)
        for start in range(0, len(ids), CHUNK):
            rows = connection.execute(select(objects.c.kind, objects.c.id).where(
                objects.c.account_id == account_id, objects.c.id.in_(ids[start:start + CHUNK]),
            ))
            if any(row.kind != kinds[row.id] for row in rows):
                return True
        return False

    # The job.

    def _job(self, device: Device, row: Row, attachments: list[tuple[str, int]], handover: _Activation) -> None:
        """Decide the activation, then back up and activate an accepted replacement."""
        account_id, replacement_id = device.account_id, row.id
        with ExitStack() as stack:
            try:
                try:
                    stack.enter_context(hold_maintenance_lock(self.paths, "backup"))
                    locked = True
                except MaintenanceBusy:
                    locked = False
                _stage("locked")
                answer, accepted = self._accept(device, replacement_id, attachments, locked)
            except BaseException as failure:
                handover.decide(failure)
                return
            handover.decide(answer)
            if not accepted:
                return
            logger.info("Replacement accepted", extra={"account": account_id, "device": device.id, "replacement": replacement_id})
            _stage("accepted")
            try:
                created = backups.create_backup(
                    self.engine, self.paths, self.backup_directory, "account", account_id, origin="pre-replacement",
                    free_space_reserve=self.free_space_reserve,
                )
            except Exception as failure:
                cause = getattr(failure, "orig", None) or failure
                logger.error("Replacement backup failed", extra={
                    "account": account_id, "replacement": replacement_id,
                    "error": f"{type(cause).__name__}: {(str(cause).splitlines() or [''])[0]}",
                })
                self._fail(account_id, replacement_id, "backup-failed")
                return
            logger.info("Replacement backup written", extra={"account": account_id, "replacement": replacement_id, "backup": created.path.name})
            _stage("backed-up")
            try:
                outcome = self._activate(account_id, replacement_id)
            except Exception:
                logger.exception("Replacement activation failed", extra={"account": account_id, "replacement": replacement_id})
                self._fail(account_id, replacement_id, "interrupted")
                return
            logger.info("Replacement finished", extra={"account": account_id, "replacement": replacement_id, "outcome": outcome})

    def _accept(
        self, device: Device, replacement_id: str, attachments: list[tuple[str, int]], locked: bool,
    ) -> tuple[Answer, bool]:
        """Re-check under the account lock and move the record to ``backing-up`` (spec steps 3 and 5–8).

        Holds of the needed originals for the device are renewed, so none is released before the job
        adds the attachments' references; they are harmless if the answer is a refusal.
        """
        now = _now()
        with _locked(self.engine, device.account_id) as (connection, state):
            devices.require_device(connection, device.account_id, device.id)
            row = _own(connection, device, replacement_id, now)
            if row is None:
                return error("unknown-replacement"), False
            if row.state != "staging":
                return _state(connection, row), False
            if (row.data_id, row.generation, row.head) != (state.data_id, state.generation, state.head):
                _finish(connection, device.account_id, [replacement_id], now, state="failed", reason="precondition-failed")
                return error("precondition-failed", head=state.head), False
            missing: set[str] = set()
            for sha256, byte_size in attachments:
                instance = files.published(connection, device.account_id, sha256, lock=True)
                if instance is None:
                    missing.add(sha256)
                elif instance.byte_size != byte_size:
                    return error("invalid-message"), False
                else:
                    files.hold(connection, device.account_id, instance.id, device.id, now)
            if missing:
                return error("missing-file", files=sorted(missing)), False
            if not locked or running(connection, device.account_id):
                return busy(), False
            connection.execute(update(replacements).where(
                replacements.c.account_id == device.account_id, replacements.c.id == replacement_id,
            ).values(state="backing-up", updated_at=_text(now), expires_at=_text(now + FINISHED_LIFETIME)))
            return _state(connection, _own(connection, device, replacement_id, now)), True

    def _fail(self, account_id: str, replacement_id: str, reason: str) -> None:
        """End a ``backing-up`` replacement as failed; nothing if something else ended it meanwhile."""
        with _locked(self.engine, account_id) as (connection, _state_now):
            if connection.execute(select(replacements.c.id).where(
                replacements.c.account_id == account_id, replacements.c.id == replacement_id,
                replacements.c.state == "backing-up",
            )).first() is not None:
                _finish(connection, account_id, [replacement_id], _now(), state="failed", reason=reason)

    def _activate(self, account_id: str, replacement_id: str) -> str:
        """Activate a ``backing-up`` replacement in one transaction; return ``activated`` or the failure reason."""
        now = _now()
        with _locked(self.engine, account_id) as (connection, state):
            row = connection.execute(select(replacements).where(
                replacements.c.account_id == account_id, replacements.c.id == replacement_id,
            )).one()
            if row.state != "backing-up":
                # Marked interrupted meanwhile (a start of another server process on the same database).
                return row.state
            if (row.data_id, row.generation, row.head) != (state.data_id, state.generation, state.head):
                _finish(connection, account_id, [replacement_id], now, state="failed", reason="precondition-failed")
                return "precondition-failed"
            try:
                devices.require_device(connection, account_id, row.device_id)
            except DeviceRevoked:
                _finish(connection, account_id, [replacement_id], now, state="failed", reason="interrupted")
                return "interrupted"
            self._replace(connection, account_id, replacement_id, state.generation + 1)
            register_device(connection, account_id, row.device_id, state.generation + 1)
            _finish(connection, account_id, [replacement_id], now, state="activated", new_generation=state.generation + 1)
            others = connection.execute(select(replacements.c.id).where(
                replacements.c.account_id == account_id, replacements.c.state == "staging",
            )).scalars().all()
            _finish(connection, account_id, list(others), now, state="failed", reason="precondition-failed")
        return "activated"

    @staticmethod
    def _replace(connection: Connection, account_id: str, replacement_id: str, generation: int) -> None:
        """Make the staged documents the account's state in ``generation`` (inside the activation transaction)."""
        staged = {entry.object_id: entry for entry in _staged(connection, account_id, replacement_id)}
        current = {
            row.id: row for row in connection.execute(
                select(objects.c.kind, objects.c.id, objects.c.revision, objects.c.deleted, objects.c.document)
                .where(objects.c.account_id == account_id)
            )
        }
        cases = [object_id for object_id, row in current.items() if row.kind == "case"]
        # The feed of the earlier generation goes first: its entries reference the cases.
        connection.execute(delete(feed_entries).where(feed_entries.c.account_id == account_id))
        for start in range(0, len(cases), CHUNK):
            connection.execute(delete(objects).where(
                objects.c.account_id == account_id, objects.c.kind == "case", objects.c.id.in_(cases[start:start + CHUNK]),
            ))
        # Originals follow the new state: cases and attachments hold again only what is staged live.
        connection.execute(delete(file_references).where(
            file_references.c.account_id == account_id, file_references.c.holder_kind.in_(("case", "attachment")),
        ))
        inserts: list[dict[str, Any]] = []
        for object_id, entry in staged.items():
            known = current.get(object_id)
            if known is None:
                inserts.append({
                    "account_id": account_id, "kind": entry.kind, "id": object_id, "revision": 1, "deleted": 0,
                    "document": entry.document, "content_hash": entry.content_hash,
                })
            elif known.document != entry.document:
                connection.execute(update(objects).where(
                    objects.c.account_id == account_id, objects.c.kind == entry.kind, objects.c.id == object_id,
                ).values(revision=known.revision + 1, deleted=0, document=entry.document, content_hash=entry.content_hash))
        if inserts:
            connection.execute(insert(objects), inserts)
        for object_id, known in current.items():
            if known.kind == "case" or known.deleted or object_id in staged:
                continue
            tombstone = {"kind": known.kind, "id": object_id, "deleted": True}
            connection.execute(update(objects).where(
                objects.c.account_id == account_id, objects.c.kind == known.kind, objects.c.id == object_id,
            ).values(
                revision=known.revision + 1, deleted=1, document=canonical_text(tombstone),
                content_hash=content_hash(tombstone),
            ))
        for object_id, entry in staged.items():
            if entry.kind == "attachment":
                doc = parse_message(entry.document)
                try:
                    files.add_reference(connection, account_id, doc["sha256"], "attachment", object_id, doc["byte_size"])
                except FileError as failure:
                    raise RuntimeError(f"The original of attachment {object_id} is not held: {failure.code}") from failure
        connection.execute(update(account_data).where(account_data.c.account_id == account_id).values(
            generation=generation, feed_head=0, retained_after=0,
        ))

    # Process lifecycle.

    def join(self, timeout: float | None = None) -> None:
        """Wait for the running jobs (tests and orderly shutdown)."""
        with self._jobs_lock:
            jobs = list(self._jobs)
        for job in jobs:
            job.join(timeout)

    def recover(self) -> int:
        """Mark replacements a stopped server left ``backing-up`` as failed (``interrupted``); drop expired ones.

        Called at server start, before requests are served. Returns the number of interrupted replacements.
        """
        now = _now()
        with write_connection(self.engine) as connection, connection.begin():
            interrupted = connection.execute(
                select(replacements.c.account_id, replacements.c.id).where(replacements.c.state == "backing-up")
            ).all()
            for account_id, replacement_id in interrupted:
                _finish(connection, account_id, [replacement_id], now, state="failed", reason="interrupted")
        if interrupted:
            logger.warning("Interrupted replacements failed", extra={"replacements": [row[1] for row in interrupted]})
        self.expire(now)
        return len(interrupted)

    def expire(self, now: datetime | None = None) -> int:
        """Drop replacements whose lifetime ended (never one that is backing up); return how many."""
        now = now or _now()
        with write_connection(self.engine) as connection, connection.begin():
            expired = connection.execute(
                select(replacements.c.account_id, replacements.c.id).where(
                    replacements.c.state != "backing-up", replacements.c.expires_at <= _text(now),
                )
            ).all()
            by_account: dict[str, list[str]] = {}
            for account_id, replacement_id in expired:
                by_account.setdefault(account_id, []).append(replacement_id)
            for account_id, ids in by_account.items():
                _drop_staged(connection, account_id, ids)
                for start in range(0, len(ids), CHUNK):
                    connection.execute(delete(replacements).where(
                        replacements.c.account_id == account_id, replacements.c.id.in_(ids[start:start + CHUNK]),
                    ))
        return len(expired)

    def maintain(self, stop: threading.Event, interval: float = EXPIRY_INTERVAL_SECONDS) -> None:
        """Drop expired replacements every ``interval`` seconds until ``stop`` is set; failures are logged."""
        while not stop.wait(interval):
            try:
                self.expire()
            except Exception:
                logger.exception("Replacement expiry failed")
