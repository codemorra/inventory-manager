"""Sync control of the Local backend: status, comparison and its confirmation (``backend/python/README.md``).

A comparison reads the server's account data and compares it with the Local data; the preview is
kept here for 30 minutes and can be confirmed once. A confirmation runs as a background job, one at
a time, whose phase and result the status shows. Network and binding work runs as sync work of the
runner (never beside a sync run or an exclusive storage operation); "take server" replaces the Local
data in an exclusive storage operation after a Local backup, "take local" replaces the server's
(``replacement.py``). Disconnecting, pausing and resuming automatic sync, "sync now", deciding open
conflicts (``resolutions.py``) and dismissing earlier ones are handled here too;
``worker.SyncWorker`` starts the runs.
"""

import asyncio
import logging
import socket
import ssl
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy.engine import Connection

from inventory_domain.identity import timestamp
from inventory_domain.sync import cases as case_rules
from inventory_domain.sync.order import MAX_LENGTH
from inventory_domain.sync.projection import UUID, valid_order_key

from ..device_credentials import CredentialError, CredentialStore
from ..runtime import StorageOperations
from ..sqlite.restore import UNBIND
from . import comparison, replacement, resolutions, state
from .apply import unsupported
from .client import FileRefused, Unauthorized
from .engine import FirstBindingRefused, RunResult, SyncEngine, bind_merged, bind_replacing, local_content, read_server
from .originals import OriginalMissing
from .runner import SyncBusy, SyncRunner
from .transport import TransportError
from .worker import SyncWorker

PREVIEW_LIFETIME = 30 * 60
# Waiting for the server to back up and activate a replacement.
POLL_START, POLL_MAX = 1.0, 10.0
MAX_NUMBER = 2**53 - 1
# The local object's own name (file name of an attachment) and its inventory's name, so a report
# can be found in the app; an object reported by an attachment's hash has neither.
REPORT_LABELS = {
    "group": "SELECT name, NULL FROM inventory_groups WHERE id = ?",
    "inventory": "SELECT name, NULL FROM inventories WHERE id = ?",
    "template": "SELECT name, NULL FROM inventory_templates WHERE id = ?",
    "field": """SELECT f.name, i.name FROM inventory_fields f LEFT JOIN inventories i ON i.id = f.inventory_id
        WHERE f.id = ?""",
    "option": """SELECT o.name, i.name FROM inventory_field_options o LEFT JOIN inventory_fields f ON f.id = o.field_id
        LEFT JOIN inventories i ON i.id = f.inventory_id WHERE o.id = ?""",
    "item": """SELECT NULL, i.name FROM inventory_items t LEFT JOIN inventories i ON i.id = t.inventory_id
        WHERE t.id = ?""",
    "attachment": """SELECT a.filename, i.name FROM inventory_attachments a
        LEFT JOIN inventories i ON i.id = a.inventory_id WHERE a.id = ?""",
}
logger = logging.getLogger("inventory_local.sync")


class SyncRefused(Exception):
    """A sync control request cannot be carried out; ``status`` and ``code`` form the error answer."""

    def __init__(self, status: int, code: str, message: str, reason: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.reason = reason

    def detail(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, **({"reason": self.reason} if self.reason else {})}


def _rejoin(binding: state.Binding, device_id: str | None) -> bool:
    """Whether only a comparison resumes the binding: a rejoin reason, or pairing gave another device."""
    paused = binding.state == "paused" and binding.reason in comparison.REJOIN_REASONS
    return paused or (device_id is not None and device_id != binding.device_id)


def _resolution_payload(case_id: str, body: object) -> dict[str, Any]:
    """The resolution operation's payload from a decision as ``SyncControl.case_choices`` offered it.

    Raises:
        SyncRefused: ``sync_resolution_invalid`` for a malformed decision.
    """
    invalid = SyncRefused(400, "sync_resolution_invalid", "The decision is malformed.")
    if not isinstance(body, dict):
        raise invalid
    version, choice, numbers = body.get("case_version"), body.get("choice"), body.get("numbers") or {}
    if type(version) is not int or version < 1 or choice not in ("confirmed", "proposed", "both"):
        raise invalid
    if not isinstance(numbers, dict) or not all(
        isinstance(item_id, str) and isinstance(assigned, dict) and assigned and all(
            isinstance(field_id, str) and type(number) is int and 1 <= number <= MAX_NUMBER
            for field_id, number in assigned.items()
        ) for item_id, assigned in numbers.items()
    ):
        raise invalid
    payload: dict[str, Any] = {"type": "resolution", "case_id": case_id, "case_version": version, "choice": choice}
    if numbers:
        payload["numbers"] = numbers
    new_ids, order_key = body.get("new_ids"), body.get("order_key")
    if choice != "both":
        if new_ids is not None or order_key is not None:
            raise invalid
        return payload
    if not isinstance(new_ids, dict) or not new_ids or not all(
        isinstance(key, str) and isinstance(value, str) and UUID.match(value) for key, value in new_ids.items()
    ) or len(set(new_ids.values())) != len(new_ids):
        raise invalid
    if not valid_order_key(order_key) or len(order_key) > MAX_LENGTH:
        raise invalid
    return payload | {"new_ids": new_ids, "order_key": order_key}


def _outdated() -> SyncRefused:
    return SyncRefused(409, "sync_preview_outdated", "The data changed since the comparison; compare again.")


def refusal(error: BaseException) -> SyncRefused | None:
    """The answer for an error of sync work, or ``None`` when it is unexpected."""
    if isinstance(error, SyncRefused):
        return error
    if isinstance(error, SyncBusy):
        return SyncRefused(409, "sync_busy", "Sync or a storage operation is running; try again shortly.", error.code)
    if isinstance(error, CredentialError):
        return SyncRefused(409, "sync_not_paired", "This device is not paired with a sync server.")
    if isinstance(error, Unauthorized):
        return SyncRefused(409, "sync_unauthorized", "The server refused this device (revoked, suspended or locked).")
    if isinstance(error, FirstBindingRefused):
        return SyncRefused(409, "sync_server_refused", f"The server refused the request ({error.code}).", error.code)
    if isinstance(error, TransportError):
        if isinstance(error.__cause__, ssl.SSLError):
            return SyncRefused(502, "server_certificate_untrusted", "The server's certificate is not trusted.")
        return SyncRefused(502, "server_unreachable", "The server cannot be reached.")
    if isinstance(error, replacement.ReplacementFailed):
        if error.reason == "precondition-failed":
            return _outdated()
        return SyncRefused(409, "sync_replacement_failed", "The server's data was not replaced.", error.reason)
    if isinstance(error, (FileRefused, OriginalMissing)):
        code = error.code if isinstance(error, FileRefused) else "original-mismatch"
        return SyncRefused(502, "sync_original_unavailable", "An original could not be transferred.", code)
    return None


@dataclass(slots=True)
class Job:
    """The confirmation of a preview: ``state`` is ``running``, ``succeeded`` or ``failed``."""

    id: str
    choice: str
    phase: str
    started_at: str
    state: str = "running"
    finished_at: str | None = None
    error: dict[str, str] | None = None
    run: dict[str, Any] | None = None

    def public(self) -> dict[str, Any]:
        return asdict(self)


class SyncControl:
    """Status, comparison and confirmation for one Local data root.

    Args:
        worker: Starts the runs; without it (tests) nothing runs automatically.
        clock: Monotonic seconds, for the preview lifetime.
    """

    def __init__(
        self, runner: SyncRunner, operations: StorageOperations, credentials: CredentialStore,
        worker: SyncWorker | None = None, clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ):
        self.runner = runner
        self.operations = operations
        self.credentials = credentials
        self.worker = worker
        self.clock = clock
        self.sleep = sleep
        self._preview: comparison.Preview | None = None
        self.job: Job | None = None
        self._task: asyncio.Task | None = None

    # Status

    def _read[T](self, work: Callable[[Connection], T]) -> T:
        with self.runner.store.transaction() as tx:
            return work(tx.connection)

    @staticmethod
    def _counts(connection: Connection, device_id: str | None) -> dict[str, Any]:
        current = state.binding(connection)
        cases = connection.exec_driver_sql("SELECT account_data_id, generation, status FROM sync_cases").all()
        own = [] if current is None else [
            case for case in cases if (case.account_data_id, case.generation) == (current.account_data_id, current.generation)
        ]
        return {
            "binding": None if current is None else {
                "origin": current.origin, "account_data": {"id": current.account_data_id, "generation": current.generation},
                "device_id": current.device_id, "state": current.state, "reason": current.reason,
                "missing": current.missing, "position": current.position, "rejoin": _rejoin(current, device_id),
            },
            "replacement": None if (pending := state.replacement(connection)) is None else {
                "id": pending.id, "origin": pending.origin, "phase": pending.phase,
            },
            "pending_changes": connection.exec_driver_sql("SELECT count(*) FROM sync_marks").scalar_one(),
            "pending_operations": len(state.pending_operations(connection)),
            "open_cases": sum(1 for case in own if case.status == "open"),
            "earlier_conflicts": len(cases) - len(own),
            "integrity_reports": connection.exec_driver_sql("SELECT count(*) FROM sync_integrity_reports").scalar_one(),
        }

    async def status(self) -> dict[str, Any]:
        """What the sync settings show; never the credential secret."""
        store, credential = self.credentials, self.credentials.current()
        device_id = None if credential is None else credential.device_id
        counts = await asyncio.to_thread(self._read, lambda connection: self._counts(connection, device_id))
        preview = self._current()
        binding = counts["binding"]
        enabled = counts["replacement"] is not None or (
            binding is not None and binding["state"] == "active" and not binding["rejoin"]
        )
        return {
            "credential": {
                "storage": store.kind, "persistent": store.persistent, "protected": store.protected,
                "credential": None if credential is None else credential.public(),
            },
            "device_name": socket.gethostname(),
            **counts,
            "preview": None if preview is None else {"id": preview.id, "expires_at": preview.expires_at},
            "job": None if self.job is None else self.job.public(),
            "automatic": None if self.worker is None else self.worker.status(enabled),
            "data_version": self.runner.data_version,
        }

    # Comparison

    def _current(self) -> comparison.Preview | None:
        if self._preview is not None and self.clock() - self._preview.created >= PREVIEW_LIFETIME:
            self._preview = None
        return self._preview

    @staticmethod
    def _bindable(engine: SyncEngine) -> None:
        """No binding, or one that only a comparison resumes (a rejoin), and no open replacement."""

        def check(connection: Connection) -> None:
            current = state.binding(connection)
            if current is not None and not _rejoin(current, engine.device_id):
                raise SyncRefused(409, "sync_already_bound", "This device is already connected to its server.")

        engine._read(check)

    @staticmethod
    def _settle(engine: SyncEngine) -> None:
        """Resolve a replacement left open by a lost answer or a restart before anything else."""
        if engine._read(state.replacement) is None:
            return
        try:
            if replacement.settle(engine) == "pending":
                raise SyncRefused(409, "sync_replacement_pending", "The server is still replacing its data.")
        except replacement.ReplacementFailed:
            pass

    def _engine(self) -> tuple[SyncEngine, str]:
        credential = self.credentials.current()
        if credential is None:
            raise CredentialError("No device credential is stored.")
        return self.runner.engine(credential.origin), credential.origin

    def _compare(self) -> comparison.Preview:
        engine, origin = self._engine()
        self._settle(engine)
        self._bindable(engine)
        answer, assembled, position = read_server(engine)
        snapshot = assembled["objects"]

        def local(connection: Connection) -> tuple:
            documents, refused = comparison.local_documents(connection, engine.supported)
            reports = [dict(row) for row in connection.exec_driver_sql(
                "SELECT kind, object_id AS id, problem, detail FROM sync_integrity_reports"
            ).mappings()]
            cases = [dict(row) for row in connection.exec_driver_sql(
                "SELECT account_data_id, generation, status FROM sync_cases"
            ).mappings()]
            return (
                documents, refused, reports, local_content(connection), comparison.available_originals(connection),
                connection.exec_driver_sql("SELECT count(*) FROM sync_marks").scalar_one(),
                len(state.pending_operations(connection)), cases, state.clock(connection),
            )

        documents, refused, reports, content, available, changes, operations, cases, clock = engine._read(local)
        report = comparison.summarize(
            documents, refused, reports, snapshot, content, available, changes, operations, cases, answer["account_data"],
        )
        report["server"]["requires"] = unsupported(snapshot.values(), engine.supported)
        created = self.clock()
        expires = datetime.now(UTC) + timedelta(seconds=PREVIEW_LIFETIME)
        preview = comparison.Preview(
            id=str(uuid4()), origin=origin, device_id=engine.device_id, account_data=answer["account_data"],
            last_sequence=answer["device"]["last_sequence"], cursor=assembled["cursor"], position=position, clock=clock,
            created=created, expires_at=expires.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            documents=list(snapshot.values()), summary=report,
        )
        logger.info("Sync comparison prepared", extra={"position": position, "mode": report["mode"]})
        return preview

    async def compare(self) -> dict[str, Any]:
        """Compare the Local data with the paired server's and keep the preview (replacing an earlier one).

        Raises:
            SyncRefused: Not paired, already bound, a job or sync runs, or the server refused or
                could not be reached.
        """
        if self.job is not None and self.job.state == "running":
            raise SyncRefused(409, "sync_job_running", "A confirmed comparison is still being carried out.")
        try:
            kept = await self.runner.call(self._compare)
        except Exception as error:
            answer = refusal(error)
            if answer is None:
                raise
            raise answer from error
        self._preview = kept
        return {"id": kept.id, "expires_at": kept.expires_at, **kept.summary}

    # Confirmation

    def confirm(self, preview_id: str, choice: object) -> Job:
        """Start carrying out ``choice`` for the kept preview; the preview is used up.

        Raises:
            SyncRefused: Unknown or expired preview, a choice the preview does not offer, or a running job.
        """
        kept = self._current()
        if kept is None or kept.id != preview_id:
            raise SyncRefused(404, "sync_preview_not_found", "The comparison expired or was replaced; compare again.")
        if not isinstance(choice, str) or choice not in kept.choices:
            raise SyncRefused(422, "invalid_sync_choice", "This comparison does not offer that choice.")
        if self.job is not None and self.job.state == "running":
            raise SyncRefused(409, "sync_job_running", "A confirmed comparison is still being carried out.")
        self._preview = None
        job = self.job = Job(str(uuid4()), choice, "checking", timestamp())
        work = {"take-server": self._take_server, "take-local": self._take_local}.get(choice, self._merge)
        self._task = asyncio.create_task(self._carry_out(job, lambda: work(job, kept)))
        return job

    async def _carry_out(self, job: Job, work: Callable[[], Any]) -> None:
        try:
            result: RunResult = await work()
            job.run = asdict(result)
            job.state = "succeeded"
            if self.worker is not None:
                # The job's run counts as the run after a comparison: it sets the next periodic run or the backoff.
                self.worker.record(result)
        except Exception as error:
            answer = refusal(error)
            if answer is None:
                logger.exception("Sync comparison could not be carried out")
                answer = SyncRefused(500, "sync_failed", "The confirmed comparison failed unexpectedly.")
            job.error = answer.detail()
            job.state = "failed"
        finally:
            job.finished_at = timestamp()
            logger.info("Sync comparison carried out", extra={"choice": job.choice, "state": job.state, "error": job.error})

    def _engine_for(self, preview: comparison.Preview) -> SyncEngine:
        engine, origin = self._engine()
        if (origin, engine.device_id) != (preview.origin, preview.device_id):
            raise _outdated()
        return engine

    async def _merge(self, job: Job, preview: comparison.Preview) -> RunResult:
        def work() -> RunResult:
            engine = self._engine_for(preview)
            self._settle(engine)
            self._bindable(engine)
            job.phase = "binding"
            bind_merged(
                engine, preview.origin, preview.account_data, preview.last_sequence, preview.documents, preview.cursor,
                preview.position,
            )
            job.phase = "synchronizing"
            return engine.run()

        return await self.runner.call(work)

    async def _take_server(self, job: Job, preview: comparison.Preview) -> RunResult:
        with ExitStack() as held:

            def check_and_transfer() -> SyncEngine:
                checked = self._engine_for(preview)
                self._settle(checked)
                self._bindable(checked)
                if unsupported(preview.documents, checked.supported):
                    raise FirstBindingRefused("unsupported-requires")
                answer = checked.client.hello(list(checked.supported), None)
                if answer["status"] != "ok":
                    raise FirstBindingRefused(answer.get("error", "invalid-answer"))
                if answer["account_data"] != preview.account_data:
                    raise _outdated()
                page = checked.client.feed(preview.cursor)
                if page["status"] != "ok" or page["head"] != preview.position:
                    raise _outdated()
                if checked._read(state.clock) != preview.clock:
                    raise _outdated()
                job.phase = "transferring"
                needed = checked.needed_originals(preview.documents, kept=())
                held.enter_context(checked.originals.retain(needed))
                checked.provide(needed)
                return checked

            engine = await self.runner.call(check_and_transfer)

            def unchanged(connection: Connection) -> None:
                current = state.binding(connection)
                if current is not None and not _rejoin(current, engine.device_id):
                    raise _outdated()
                if state.replacement(connection) is not None or state.clock(connection) != preview.clock:
                    raise _outdated()

            def replace() -> None:
                bind_replacing(
                    engine, preview.origin, preview.account_data, preview.last_sequence, preview.documents,
                    preview.cursor, preview.position, unchanged,
                )

            def backed_up() -> None:
                job.phase = "replacing"

            job.phase = "backing-up"
            try:
                started = await self.operations.replace_data(replace, backed_up)
            except Exception as error:
                if job.phase == "backing-up" and refusal(error) is None:
                    logger.exception("Backup before taking the server's data failed")
                    raise SyncRefused(500, "sync_backup_failed", "The backup before replacing the data failed.") from error
                raise
            if not started:
                raise SyncBusy("storage-busy")
        job.phase = "synchronizing"
        return await self.runner.call(engine.run)

    async def _take_local(self, job: Job, preview: comparison.Preview) -> RunResult:
        def send() -> tuple[SyncEngine, dict[str, Any]]:
            engine = self._engine_for(preview)
            self._settle(engine)
            self._bindable(engine)
            if engine.handshake()["account_data"] != preview.account_data:
                raise _outdated()

            def unchanged(clock: int) -> None:
                if clock != preview.clock:
                    raise _outdated()

            job.phase = "uploading"
            record, documents = replacement.begin(engine, preview.origin, preview.account_data, preview.position, unchanged)
            answer = replacement.send(engine, record, documents)
            job.phase = "activating"
            return engine, answer

        engine, answer = await self.runner.call(send)
        delay = POLL_START
        while await self.runner.call(lambda: replacement.settle(engine, answer)) != "activated":
            answer = None
            await self.sleep(delay)
            delay = min(delay * 2, POLL_MAX)
        job.phase = "synchronizing"
        return await self.runner.call(engine.run)

    # Automatic sync

    async def _change(self, work: Callable[[Connection, state.Binding], None], run: bool = False) -> dict[str, Any]:
        """Apply ``work`` to the binding, optionally request a run, and answer the status."""
        device_id = None if (credential := self.credentials.current()) is None else credential.device_id

        def change() -> None:
            with self.runner.store.transaction(write=True) as tx:
                current = state.binding(tx.connection)
                if current is None:
                    raise SyncRefused(409, "sync_not_bound", "This device is not connected to a server.")
                if _rejoin(current, device_id):
                    raise SyncRefused(409, "sync_rejoin_needed", "Compare the data to connect again.")
                work(tx.connection, current)

        await asyncio.to_thread(change)
        if run and self.worker is not None:
            self.worker.request()
        return await self.status()

    async def pause(self) -> dict[str, Any]:
        """Stop automatic sync until ``resume``; a running run finishes. Persists as ``paused``/``user``.

        Raises:
            SyncRefused: No binding, a rejoin is needed, or sync is stopped for another reason.
        """

        def pause(connection: Connection, current: state.Binding) -> None:
            if current.state == "paused" and current.reason == "user":
                return
            if current.state != "active":
                raise SyncRefused(409, "sync_not_active", "Synchronization is stopped already.")
            state.set_state(connection, "paused", "user")

        answer = await self._change(pause)
        logger.info("Automatic sync paused by the user")
        return answer

    async def resume(self) -> dict[str, Any]:
        """Set the binding active and run now: after a user pause, and as "retry" after a stop that
        needs no comparison (``unauthorized``, ``original-missing``, internal errors, update locks).

        Raises:
            SyncRefused: No binding, or only a comparison resumes it (``sync_rejoin_needed``).
        """

        def resume(connection: Connection, current: state.Binding) -> None:
            if current.state != "active":
                state.set_state(connection, "active")

        answer = await self._change(resume, run=True)
        logger.info("Automatic sync resumed")
        return answer

    async def run_now(self) -> dict[str, Any]:
        """Start a run at once, regardless of the backoff.

        Raises:
            SyncRefused: No binding, a rejoin is needed, or the binding is paused or locked.
        """

        def check(_connection: Connection, current: state.Binding) -> None:
            if current.state != "active":
                raise SyncRefused(409, "sync_not_active", "Synchronization is stopped; resume it first.")

        return await self._change(check, run=True)

    # Disconnect and earlier conflicts

    async def disconnect(self) -> dict[str, Any]:
        """Remove the binding and the device credential; local data, stored cases and their originals stay.

        Raises:
            SyncRefused: A job or other sync work runs, or the credential could not be removed.
        """
        if self.job is not None and self.job.state == "running":
            raise SyncRefused(409, "sync_job_running", "A confirmed comparison is still being carried out.")

        def unbind() -> None:
            with self.runner.store.transaction(write=True) as tx:
                for statement in UNBIND:
                    tx.connection.exec_driver_sql(statement)

        try:
            await self.runner.call(unbind)
        except SyncBusy as error:
            raise refusal(error) from error
        self._preview = None
        try:
            await asyncio.to_thread(self.credentials.clear)
        except OSError as error:
            raise SyncRefused(500, "device_credential_not_removed", "The device credential could not be removed.") from error
        logger.info("Sync disconnected")
        return await self.status()

    async def cases(self) -> list[dict[str, Any]]:
        """Every stored case with its document; ``earlier`` marks those of another binding (or none),
        ``resolution`` the latest decision sent or waiting to be sent (``resolutions.latest``),
        ``objects`` the confirmed documents it names (``resolutions.context``)."""

        def read(connection: Connection) -> list[dict[str, Any]]:
            current = state.binding(connection)
            decided = resolutions.latest(connection)
            rows = connection.exec_driver_sql(
                "SELECT id, account_data_id, generation, version, status, document, stored_at FROM sync_cases ORDER BY stored_at, id"
            ).mappings().all()
            return [{
                "id": row["id"], "status": row["status"], "version": row["version"], "stored_at": row["stored_at"],
                "account_data": {"id": row["account_data_id"], "generation": row["generation"]},
                "earlier": current is None
                or (row["account_data_id"], row["generation"]) != (current.account_data_id, current.generation),
                "document": (document := state.parse(row["document"])),
                "resolution": decided.get(row["id"]),
                "objects": resolutions.context(connection, document),
            } for row in rows]

        return await asyncio.to_thread(self._read, read)

    async def integrity_reports(self) -> list[dict[str, Any]]:
        """Local objects that cannot be published as they are, with the problem and its detail."""

        def read(connection: Connection) -> list[dict[str, Any]]:
            rows = connection.exec_driver_sql(
                """SELECT kind, object_id, problem, detail, reported_at FROM sync_integrity_reports
                ORDER BY reported_at, kind, object_id, problem"""
            ).mappings().all()
            reports = []
            for row in rows:
                label = connection.exec_driver_sql(REPORT_LABELS[row["kind"]], (row["object_id"],)).first()
                reports.append({
                    "kind": row["kind"], "id": row["object_id"], "problem": row["problem"], "detail": row["detail"],
                    "reported_at": row["reported_at"],
                    "name": label[0] if label else None, "inventory": label[1] if label else None,
                })
            return reports

        return await asyncio.to_thread(self._read, read)

    @staticmethod
    def _open_case(connection: Connection, case_id: str, device_id: str | None) -> dict[str, Any]:
        """The document of an open case of the current binding.

        Raises:
            SyncRefused: ``sync_case_not_found``, ``sync_case_earlier`` (another or no binding),
                ``sync_rejoin_needed`` or ``sync_case_resolved``.
        """
        row = connection.exec_driver_sql(
            "SELECT account_data_id, generation, status, document FROM sync_cases WHERE id = ?", (case_id,),
        ).first()
        if row is None:
            raise SyncRefused(404, "sync_case_not_found", "There is no such conflict.")
        current = state.binding(connection)
        if current is None or (row.account_data_id, row.generation) != (current.account_data_id, current.generation):
            raise SyncRefused(409, "sync_case_earlier", "A conflict of an earlier connection can only be dismissed.")
        if _rejoin(current, device_id):
            raise SyncRefused(409, "sync_rejoin_needed", "Compare the data to connect again.")
        if row.status != "open":
            raise SyncRefused(409, "sync_case_resolved", "This conflict is resolved already.")
        return state.parse(row.document)

    def _device_id(self) -> str | None:
        return None if (credential := self.credentials.current()) is None else credential.device_id

    async def case_choices(self, case_id: str) -> dict[str, Any]:
        """The choices of an open case of the current binding with the numbers and copy IDs each would
        use (``resolutions.choices``).

        Raises:
            SyncRefused: See ``_open_case``.
        """
        device_id = self._device_id()

        def read(connection: Connection) -> dict[str, Any]:
            case = self._open_case(connection, case_id, device_id)
            return {"case_id": case_id, "case_version": case["version"], "choices": resolutions.choices(connection, case)}

        return await asyncio.to_thread(self._read, read)

    async def resolve(self, case_id: str, body: object) -> dict[str, Any]:
        """Queue a decision on an open case as a resolution operation and request a run.

        Args:
            body: ``case_version``, ``choice`` and the ``numbers`` shown; for ``both`` also the
                ``new_ids`` and ``order_key`` that ``case_choices`` offered.

        Returns:
            The case as ``cases`` lists it, with the pending resolution.

        Raises:
            SyncRefused: ``sync_resolution_invalid`` (malformed or not allowed for the case),
                ``sync_case_changed`` (another case version), ``sync_resolution_pending`` (a decision
                waits for the server or was taken), ``sync_choices_outdated`` (the copy needs other
                IDs now), or one of ``_open_case``.
        """
        payload = _resolution_payload(case_id, body)
        device_id = self._device_id()

        def store() -> None:
            with self.runner.store.transaction(write=True) as tx:
                connection = tx.connection
                case = self._open_case(connection, case_id, device_id)
                if payload["case_version"] != case["version"]:
                    raise SyncRefused(409, "sync_case_changed", "The conflict changed; decide again.")
                if payload["choice"] not in case_rules.choices(case):
                    raise SyncRefused(400, "sync_resolution_invalid", "This choice is not possible for the conflict.")
                previous = resolutions.latest(connection).get(case_id)
                if previous is not None and (previous["state"] == "pending" or previous["answer"].get("status") != "error"):
                    raise SyncRefused(409, "sync_resolution_pending", "A decision on this conflict waits for the server.")
                if payload["choice"] == "both":
                    needed = case_rules.copied_ids(case, resolutions.confirmed_documents(connection))
                    if sorted(payload["new_ids"]) != sorted(needed):
                        raise SyncRefused(409, "sync_choices_outdated", "The conflict's data changed; load the choices again.")
                    if resolutions.used_ids(connection, list(payload["new_ids"].values())):
                        raise SyncRefused(400, "sync_resolution_invalid", "The decision names IDs that are in use.")
                resolutions.persist(connection, payload)

        await asyncio.to_thread(store)
        logger.info("Sync conflict decision queued", extra={"choice": payload["choice"]})
        if self.worker is not None:
            self.worker.request()
        return next(entry for entry in await self.cases() if entry["id"] == case_id)

    async def dismiss(self, case_id: str) -> None:
        """Delete an earlier conflict and release the originals it protects.

        Raises:
            SyncRefused: ``sync_case_not_found``, or ``sync_case_current`` for a case of the binding.
        """

        def delete() -> None:
            with self.runner.store.transaction(write=True) as tx:
                connection = tx.connection
                row = connection.exec_driver_sql(
                    "SELECT account_data_id, generation FROM sync_cases WHERE id = ?", (case_id,),
                ).first()
                if row is None:
                    raise SyncRefused(404, "sync_case_not_found", "There is no such conflict.")
                current = state.binding(connection)
                if current is not None and (row.account_data_id, row.generation) == (current.account_data_id, current.generation):
                    raise SyncRefused(409, "sync_case_current", "A conflict of the current connection is resolved, not dismissed.")
                connection.exec_driver_sql("DELETE FROM sync_cases WHERE id = ?", (case_id,))
                connection.exec_driver_sql(
                    "DELETE FROM sync_protected_originals WHERE holder_kind = 'case' AND holder_id = ?", (case_id,),
                )

        await asyncio.to_thread(delete)
        logger.info("Earlier sync conflict dismissed")

    async def close(self) -> None:
        """Wait for a running confirmation; after shutdown began its remaining sync work is refused."""
        if self._task is not None and not self._task.done():
            await asyncio.gather(self._task, return_exceptions=True)
