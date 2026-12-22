"""Sync runs inside the Local backend process.

At most one run per data root at a time. A run is tracked background work of the runtime barrier:
it does not start while an exclusive storage operation (restore, relocation, backup) runs or after
storage became unavailable, and such an operation waits until a running run has finished. The
comparison of ``control.SyncControl`` runs its network and binding work the same way.
``worker.SyncWorker`` decides when runs start.
"""

import asyncio
import threading
from collections.abc import Callable
from pathlib import Path

from ..attachments import ManagedOriginals
from ..device_credentials import CredentialError, CredentialStore
from ..runtime import Runtime
from ..sqlite import SqliteStore
from . import state
from .engine import RunResult, SyncEngine, bind_first
from .transport import HttpsTransport, Transport


class SyncBusy(Exception):
    """Sync work cannot start now; ``code`` is ``running`` (other sync work) or ``storage-busy``."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class SyncRunner:
    """Start sync runs for one Local data root.

    ``data_version`` grows whenever sync work wrote server data or cases into the Local data, so
    open pages can refresh what they show.

    Args:
        transport: Builds the transport for an origin; by default HTTPS with the stored credential.
    """

    def __init__(
        self, runtime: Runtime, store: SqliteStore, originals: ManagedOriginals, credentials: CredentialStore,
        ca_file: Path | None = None, transport: Callable[[str], Transport] | None = None,
    ):
        self.runtime = runtime
        self.store = store
        self.originals = originals
        self.credentials = credentials
        self.transport = transport or (lambda origin: HttpsTransport(origin, credentials, ca_file))
        self._lock = threading.Lock()
        self.data_version = 0

    def engine(self, origin: str, **options) -> SyncEngine:
        """An engine for ``origin`` with the device ID of the current credential."""
        credential = self.credentials.current()
        return SyncEngine(
            self.store, self.originals, self.transport(origin), None if credential is None else credential.device_id,
            **options,
        )

    async def call[T](self, work: Callable[[], T]) -> T:
        """Run ``work`` in a worker thread as the only sync work of this root, tracked by the runtime barrier.

        Raises:
            SyncBusy: Other sync work runs, an exclusive storage operation runs, storage became
                unavailable or shutdown has begun.
        """
        runtime = self.runtime
        if runtime.paused or runtime.unavailable or runtime.closing:
            raise SyncBusy("storage-busy")
        if not self._lock.acquire(blocking=False):
            raise SyncBusy("running")

        def guarded() -> T:
            try:
                result = work()
                if isinstance(result, RunResult) and (result.applied or result.cases):
                    # Serialized by the lock: only one sync work runs at a time.
                    self.data_version += 1
                return result
            finally:
                self._lock.release()

        try:
            future = runtime.track(asyncio.get_running_loop().run_in_executor(None, guarded))
        except BaseException:
            self._lock.release()
            raise
        return await asyncio.shield(future)

    async def _start(self, work: Callable[[], RunResult]) -> RunResult:
        try:
            return await self.call(work)
        except SyncBusy as busy:
            return RunResult("unavailable", busy.code)

    async def run(self, **options) -> RunResult:
        """Run once against the bound server; ``unbound`` without a binding or a started replacement."""

        def work() -> RunResult:
            with self.store.transaction() as tx:
                current, pending = state.binding(tx.connection), state.replacement(tx.connection)
            # A replacement this device started is settled first, also without a binding.
            if pending is not None:
                return self.engine(pending.origin, **options).run()
            if current is None:
                return RunResult("unbound", "unbound")
            return self.engine(current.origin, **options).run()

        return await self._start(work)

    async def bind(self, **options) -> RunResult:
        """Bind to the credential's server when one side is empty (``engine.bind_first``), then run.

        Raises:
            FirstBindingRefused: The binding is not possible; nothing changed.
            CredentialError: No credential is stored.
            TransportError, Unauthorized: The server could not be asked; nothing changed.
        """

        def work() -> RunResult:
            credential = self.credentials.current()
            if credential is None:
                raise CredentialError("No device credential is stored.")
            return bind_first(self.engine(credential.origin, **options), credential.origin)

        return await self._start(work)
