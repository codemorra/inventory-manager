"""Exclusive storage operations under a request and background-work barrier.

Port of the backup, restore and automatic-backup coordination in ``server.ts`` and of
``runtime-activity.ts``: an exclusive operation holds new requests, waits for
running requests and tracked background work, and then runs alone.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import closing
from uuid import uuid4

from starlette.types import ASGIApp, Receive, Scope, Send

from inventory_domain.backups import RestoreJournal, RestoreReceipt
from inventory_domain.errors import DomainError
from inventory_domain.identity import timestamp

from .backups import CreatedBackup, create_backup
from .database import Migration, connect
from .exports import Exports
from .imports import Imports
from .migration import prepare_database
from .paths import LocalPaths
from .relocation import StorageLocations
from .restores import (
    CheckedRestore, Restores, assert_restore_idle, commit_restore, publish_restore, read_restore_receipt,
    recover_restore, stage_restore,
)
from .storage import prepare_storage
from .table_imports import TableImports

REQUEST_KEY = "inventory.request"
UNAVAILABLE = (
    b'{"detail":{"code":"application_settings_unavailable","message":"Application storage is unavailable."}}'
)
logger = logging.getLogger(__name__)


class Runtime:
    """Track requests and background work, and run storage operations exclusively.

    All methods run on the event loop.
    """

    def __init__(self) -> None:
        self.generation = str(uuid4())
        self.unavailable = False
        # Set when shutdown begins: requests not yet admitted and new storage work are refused.
        self.closing = False
        self._paused: asyncio.Future | None = None
        self._requests: set[object] = set()
        self._work: set[asyncio.Future] = set()
        self._operation: asyncio.Future | None = None
        self._changed = asyncio.Event()

    @property
    def paused(self) -> bool:
        return self._paused is not None

    def track(self, work: asyncio.Future) -> asyncio.Future:
        """Join background work, such as a cleanup pass, to the barrier."""
        self._work.add(work)

        def done(_future: asyncio.Future) -> None:
            self._work.discard(work)
            self._changed.set()

        work.add_done_callback(done)
        return work

    async def admit(self) -> object | None:
        """Wait for a running exclusive operation, then track a new request.

        Returns:
            The request's token, or ``None`` when storage is unavailable or shutdown has begun.
        """
        while self._paused is not None:
            await asyncio.shield(self._paused)
        if self.unavailable or self.closing:
            return None
        token = object()
        self._requests.add(token)
        return token

    def release(self, token: object) -> None:
        """End a request's participation, also before its response completes."""
        if token in self._requests:
            self._requests.discard(token)
            self._changed.set()

    def background(self) -> list[asyncio.Future]:
        """Return tracked background work and a running exclusive operation, for shutdown."""
        return [*self._work, *([self._operation] if self._operation else [])]

    async def settle(self) -> None:
        """Wait for a running exclusive operation; its outcome belongs to its requester."""
        if self._operation is not None:
            await asyncio.wait([self._operation])

    async def idle(self) -> None:
        """Wait until no tracked request or background work remains."""
        while self._requests or self._work:
            # A fresh event per wait keeps the barrier independent of the loop it was created on.
            self._changed = asyncio.Event()
            await self._changed.wait()

    async def exclusive[T](
        self, request: Scope, operation: Callable[[], Awaitable[T]], conflict: DomainError | None = None,
    ) -> T:
        """Run ``operation`` after the barrier has drained; new requests wait meanwhile.

        The operation continues if the requesting client disconnects.

        Raises:
            DomainError: ``conflict``, by default ``backup_conflict``, while another storage
                operation runs, after storage became unavailable or once shutdown has begun.
        """
        if self._paused is not None or self.unavailable or self.closing:
            raise conflict or DomainError("backup_conflict", "Another storage operation is in progress.")
        self.release(request.get(REQUEST_KEY))
        return await asyncio.shield(self._start(operation))

    async def attempt(self, operation: Callable[[], Awaitable[None]]) -> bool:
        """Run background ``operation`` exclusively, like ``exclusive`` without a request.

        Returns:
            ``False`` without running it while another storage operation runs, after
            storage became unavailable or once shutdown has begun.
        """
        if self._paused is not None or self.unavailable or self.closing:
            return False
        await asyncio.shield(self._start(operation))
        return True

    def _start[T](self, operation: Callable[[], Awaitable[T]]) -> asyncio.Future[T]:
        paused = self._paused = asyncio.get_running_loop().create_future()

        async def run() -> T:
            try:
                await self.idle()
                return await operation()
            finally:
                self._paused = None
                paused.set_result(None)

        operation_future = self._operation = asyncio.ensure_future(run())
        return operation_future


class RequestBarrier:
    """Outermost middleware: requests wait for exclusive operations and are tracked until complete."""

    def __init__(self, app: ASGIApp, runtime: Runtime):
        self.app = app
        self.runtime = runtime

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        runtime = self.runtime
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Writes queued behind a restore keep the generation they were sent against.
        if not any(name == b"x-inventory-generation" for name, _ in scope["headers"]):
            scope["headers"] = [*scope["headers"], (b"x-inventory-generation", runtime.generation.encode())]
        token = await runtime.admit()
        if token is None:
            await send({
                "type": "http.response.start", "status": 503,
                "headers": [(b"content-type", b"application/json"), (b"content-length", b"%d" % len(UNAVAILABLE))],
            })
            await send({"type": "http.response.body", "body": UNAVAILABLE})
            return
        scope[REQUEST_KEY] = token
        try:
            await self.app(scope, receive, send)
        finally:
            runtime.release(token)


class StorageOperations:
    """Manual backups, confirmed restores and live storage relocations of one data root."""

    def __init__(
        self, runtime: Runtime, paths: LocalPaths, migrations: tuple[Migration, ...], restores: Restores,
        exports: Exports, imports: Imports, tables: TableImports, *, base: LocalPaths, locations: StorageLocations,
        cleanup: Callable[[], None], switch: Callable[[LocalPaths], None],
    ):
        """
        Args:
            base: The configured locations without stored directories, for relocations.
            cleanup: The managed file cleanup pass that runs before data is moved.
            switch: Points the runtime's services at newly prepared locations.
        """
        self.runtime = runtime
        self.paths = paths
        self.migrations = migrations
        self.restores = restores
        self.exports = exports
        self.imports = imports
        self.tables = tables
        self.base = base
        self.locations = locations
        self.cleanup = cleanup
        self.switch = switch

    def _open(self, paths: LocalPaths) -> None:
        """Open the database of ``paths`` at this version's schema, migrating it if needed."""
        prepare_database(paths.database, self.migrations, root=self.base.root, attachments=paths.attachments)

    async def backup(self, request: Scope) -> CreatedBackup:
        """Publish a verified manual backup while writes and background work are held.

        Raises:
            DomainError: ``backup_conflict`` or ``invalid_backup_archive``.
        """

        async def operation() -> CreatedBackup:
            result = await asyncio.to_thread(create_backup, self.paths)
            logger.info("Manual application backup completed")
            return result

        return await self.runtime.exclusive(request, operation)

    def _finish(self, restore_id: str, receipt: RestoreReceipt) -> RestoreReceipt:
        """Invalidate sessions of the replaced data; cleanup failures are retried later."""
        self._reset(lambda: self.restores.complete(restore_id, receipt))
        return receipt

    def _reset(self, *more: Callable[[], None]) -> None:
        for reset in (self.imports.reset, self.tables.reset, self.exports.reset, *more):
            try:
                reset()
            except Exception:
                logger.exception("Restore session cleanup will be retried")

    async def replace_data(self, replace: Callable[[], None], backed_up: Callable[[], None] = lambda: None) -> bool:
        """Back up the data, then replace it by ``replace`` while requests and background work are held.

        Sync's "take server": a ``pre-restore`` backup first, as before a restore; after the
        replacement the data generation changes and prepared imports and exports are reset.

        Args:
            replace: Replaces the data in one transaction; it runs in a worker thread.
            backed_up: Called once the backup is published, before ``replace``.

        Returns:
            ``False`` without doing anything while another storage operation runs, after storage
            became unavailable or once shutdown has begun.

        Raises:
            DomainError, OSError, sqlite3.Error: The backup failed; nothing changed.
            Exception: What ``replace`` raises; its transaction rolled back.
        """

        async def operation() -> None:
            await asyncio.to_thread(create_backup, self.paths, "pre-restore")
            backed_up()
            await asyncio.to_thread(replace)
            logger.info("Application data replaced by the sync server's")
            self.runtime.generation = str(uuid4())
            await asyncio.to_thread(self._reset)

        return await self.runtime.attempt(operation)

    @staticmethod
    def _log_cleanup(error: Exception) -> None:
        logger.error("Restore cleanup will be retried", exc_info=error)

    def _stage(self, restore_id: str, checked: CheckedRestore) -> RestoreJournal:
        """Back up the current data, then stage the checked copy under a pending journal."""
        safety = create_backup(self.paths, "pre-restore")
        return stage_restore(self.paths, checked.workspace, checked.manifest, {
            "id": restore_id, "backup_id": checked.manifest["id"],
            "safety_backup": safety["filename"], "completed_at": timestamp(),
        })

    def _switch(self, journal: RestoreJournal) -> RestoreReceipt:
        """Swap the closed resources, reopen the database and record the activation."""
        with closing(connect(self.paths.database)) as db:
            busy, _, _ = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy:
            raise RuntimeError("SQLite checkpoint could not drain external readers.")
        publish_restore(journal)
        # Opening validates the restored schema before the activation is recorded.
        self._open(self.paths)
        receipt = commit_restore(self.paths, journal)
        recover_restore(self.paths, self._log_cleanup)
        return receipt

    def _recover(self, restore_id: str, switched: bool, error: BaseException) -> RestoreReceipt | None:
        """Return to a usable state after a failed attempt; ``None`` means the current data stays."""
        try:
            committed = recover_restore(self.paths, self._log_cleanup)
            if switched:
                if not self.paths.database.is_file():
                    raise RuntimeError("Recovered database is missing.") from error
                self._open(self.paths)
            if not committed:
                return None
            receipt = read_restore_receipt(self.paths)
            if receipt is None or receipt["id"] != restore_id:
                raise RuntimeError("Committed restore receipt is unavailable.") from error
            return receipt
        except Exception:
            self.runtime.unavailable = True
            logger.exception("Restore recovery requires attention")
            return None

    async def restore(self, restore_id: str, request: Scope) -> RestoreReceipt:
        """Replace the data with a confirmed preview; a repeated confirmation returns the receipt.

        Raises:
            DomainError: ``backup_restore_not_found``, ``backup_conflict`` or
                ``invalid_backup_archive``; the current data stays active.
        """
        status = await asyncio.to_thread(self.restores.read, restore_id)
        if status["status"] == "completed":
            return status["receipt"]

        async def operation() -> RestoreReceipt:
            checked: CheckedRestore | None = None
            switched = False
            try:
                assert_restore_idle(self.paths)
                checked = await asyncio.to_thread(self.restores.checked, restore_id)
                journal = await asyncio.to_thread(self._stage, restore_id, checked)
                switched = True
                receipt = await asyncio.to_thread(self._switch, journal)
                logger.info("Application data restored")
                self.runtime.generation = str(uuid4())
                return await asyncio.to_thread(self._finish, restore_id, receipt)
            except BaseException as error:
                if checked is not None:
                    receipt = await asyncio.to_thread(self._recover, restore_id, switched, error)
                    if receipt is not None:
                        self.runtime.generation = str(uuid4())
                        return await asyncio.to_thread(self._finish, restore_id, receipt)
                raise
            finally:
                self.restores.release(restore_id)
                if checked is not None:
                    try:
                        await asyncio.to_thread(self.restores.dispose, checked.workspace)
                    except OSError:
                        logger.exception("Restore staging cleanup will be retried")

        return await self.runtime.exclusive(request, operation)

    @staticmethod
    def _log_relocation(error: Exception) -> None:
        logger.error("Storage relocation could not be completed", exc_info=error)

    def _reopen(self, on_failure: Callable[[Exception], None]) -> None:
        """Prepare the stored locations, including a journaled move, and open their database."""
        active = prepare_storage(self.base, on_failure)
        self._open(active)
        self.switch(active)

    async def relocate(self, body: object, request: Scope) -> dict:
        """Journal a move and carry it out while requests and background work are held.

        Like Express, a failed move is rolled back and reported through ``moveFailed``.

        Raises:
            InputError: Invalid input.
            DomainError: ``storage_location_conflict`` while storage is being changed, a restore
                is pending or the move conflicts, ``storage_location_invalid`` for unusable
                destinations, and settings errors.
        """

        async def operation() -> dict:
            released = False
            try:
                await asyncio.to_thread(assert_restore_idle, self.paths)
                plan = await asyncio.to_thread(self.locations.schedule, body)
                if not plan["pending"]:
                    return plan
                await asyncio.to_thread(self.cleanup)
                await self.runtime.idle()
                # Connections are opened per transaction, so none stays on the moved files.
                released = True
                await asyncio.to_thread(self._reopen, self._log_relocation)
                return await asyncio.to_thread(self.locations.read)
            except BaseException:
                if released:
                    try:
                        await asyncio.to_thread(self._reopen, self._log_recovery)
                    except Exception:
                        self.runtime.unavailable = True
                        logger.exception("Storage could not be reopened")
                raise

        return await self.runtime.exclusive(request, operation, DomainError(
            "storage_location_conflict", "Storage is currently being changed.",
        ))

    @staticmethod
    def _log_recovery(error: Exception) -> None:
        logger.error("Storage recovery requires attention", exc_info=error)
