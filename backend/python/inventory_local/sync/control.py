"""Sync control of the Local backend: status, comparison and its confirmation (``backend/python/README.md``).

A comparison reads the server's account data and compares it with the Local data; the preview is
kept here for 30 minutes and can be confirmed once. A confirmation runs as a background job, one at
a time, whose phase and result the status shows. Network and binding work runs as sync work of the
runner (never beside a sync run or an exclusive storage operation); "take server" replaces the Local
data in an exclusive storage operation after a Local backup.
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

from ..device_credentials import CredentialError, CredentialStore
from ..runtime import StorageOperations
from . import comparison, state
from .apply import unsupported
from .client import FileRefused, Unauthorized
from .engine import FirstBindingRefused, RunResult, SyncEngine, bind_merged, bind_replacing, local_content, read_server
from .originals import OriginalMissing
from .runner import SyncBusy, SyncRunner
from .transport import TransportError

PREVIEW_LIFETIME = 30 * 60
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
        clock: Monotonic seconds, for the preview lifetime.
    """

    def __init__(
        self, runner: SyncRunner, operations: StorageOperations, credentials: CredentialStore,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.runner = runner
        self.operations = operations
        self.credentials = credentials
        self.clock = clock
        self._preview: comparison.Preview | None = None
        self.job: Job | None = None
        self._task: asyncio.Task | None = None

    # Status

    def _read[T](self, work: Callable[[Connection], T]) -> T:
        with self.runner.store.transaction() as tx:
            return work(tx.connection)

    @staticmethod
    def _counts(connection: Connection) -> dict[str, Any]:
        current = state.binding(connection)
        cases = connection.exec_driver_sql("SELECT account_data_id, generation, status FROM sync_cases").all()
        own = [] if current is None else [
            case for case in cases if (case.account_data_id, case.generation) == (current.account_data_id, current.generation)
        ]
        return {
            "binding": None if current is None else {
                "origin": current.origin, "account_data": {"id": current.account_data_id, "generation": current.generation},
                "device_id": current.device_id, "state": current.state, "reason": current.reason,
                "missing": current.missing, "position": current.position,
                "rejoin": current.state == "paused" and current.reason in comparison.REJOIN_REASONS,
            },
            "pending_changes": connection.exec_driver_sql("SELECT count(*) FROM sync_marks").scalar_one(),
            "pending_operations": len(state.pending_operations(connection)),
            "open_cases": sum(1 for case in own if case.status == "open"),
            "earlier_conflicts": len(cases) - len(own),
            "integrity_reports": connection.exec_driver_sql("SELECT count(*) FROM sync_integrity_reports").scalar_one(),
        }

    async def status(self) -> dict[str, Any]:
        """What the sync settings show; never the credential secret."""
        counts = await asyncio.to_thread(self._read, self._counts)
        store, credential = self.credentials, self.credentials.current()
        preview = self._current()
        return {
            "credential": {
                "storage": store.kind, "persistent": store.persistent, "protected": store.protected,
                "credential": None if credential is None else credential.public(),
            },
            "device_name": socket.gethostname(),
            **counts,
            "preview": None if preview is None else {"id": preview.id, "expires_at": preview.expires_at},
            "job": None if self.job is None else self.job.public(),
        }

    # Comparison

    def _current(self) -> comparison.Preview | None:
        if self._preview is not None and self.clock() - self._preview.created >= PREVIEW_LIFETIME:
            self._preview = None
        return self._preview

    @staticmethod
    def _bindable(connection: Connection) -> None:
        current = state.binding(connection)
        if current is not None and not (current.state == "paused" and current.reason in comparison.REJOIN_REASONS):
            raise SyncRefused(409, "sync_already_bound", "This device is already connected to its server.")

    def _engine(self) -> tuple[SyncEngine, str]:
        credential = self.credentials.current()
        if credential is None:
            raise CredentialError("No device credential is stored.")
        return self.runner.engine(credential.origin), credential.origin

    def _compare(self) -> comparison.Preview:
        engine, origin = self._engine()
        engine._read(self._bindable)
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
        if choice == "take-local":
            raise SyncRefused(409, "sync_choice_unavailable", "Replacing the server's data is not available yet.")
        if self.job is not None and self.job.state == "running":
            raise SyncRefused(409, "sync_job_running", "A confirmed comparison is still being carried out.")
        self._preview = None
        job = self.job = Job(str(uuid4()), choice, "checking", timestamp())
        work = self._take_server if choice == "take-server" else self._merge
        self._task = asyncio.create_task(self._carry_out(job, lambda: work(job, kept)))
        return job

    async def _carry_out(self, job: Job, work: Callable[[], Any]) -> None:
        try:
            result: RunResult = await work()
            job.run = asdict(result)
            job.state = "succeeded"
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
            engine._read(self._bindable)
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
                checked._read(self._bindable)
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
                self._bindable(connection)
                if state.clock(connection) != preview.clock:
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

    async def close(self) -> None:
        """Wait for a running confirmation; after shutdown began its remaining sync work is refused."""
        if self._task is not None and not self._task.done():
            await asyncio.gather(self._task, return_exceptions=True)
