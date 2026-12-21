"""Sync runs inside the Local backend process.

At most one run per data root at a time. A run is tracked background work of the runtime barrier:
it does not start while an exclusive storage operation (restore, relocation, backup) runs or after
storage became unavailable, and such an operation waits until a running run has finished. There is
no route or timer for it in this version; the desktop host's sync control comes later.
"""

import asyncio
import threading
from collections.abc import Callable
from pathlib import Path

from ..attachments import ManagedOriginals
from ..device_credentials import CredentialError, CredentialStore
from ..runtime import Runtime
from ..sqlite import SqliteStore
from .engine import RunResult, SyncEngine, bind_first
from .transport import HttpsTransport, Transport


class SyncRunner:
    """Start sync runs for one Local data root.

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

    def _engine(self, origin: str, **options) -> SyncEngine:
        credential = self.credentials.current()
        return SyncEngine(
            self.store, self.originals, self.transport(origin), None if credential is None else credential.device_id,
            **options,
        )

    async def _start(self, work: Callable[[], RunResult]) -> RunResult:
        runtime = self.runtime
        if runtime.paused or runtime.unavailable or runtime.closing:
            return RunResult("unavailable", "storage-busy")
        if not self._lock.acquire(blocking=False):
            return RunResult("unavailable", "running")

        def guarded() -> RunResult:
            try:
                return work()
            finally:
                self._lock.release()

        try:
            future = runtime.track(asyncio.get_running_loop().run_in_executor(None, guarded))
        except BaseException:
            self._lock.release()
            raise
        return await asyncio.shield(future)

    async def run(self, **options) -> RunResult:
        """Run once against the bound server; ``unbound`` without a binding."""

        def work() -> RunResult:
            with self.store.transaction() as tx:
                origin = tx.connection.exec_driver_sql("SELECT origin FROM sync_binding").scalar()
            if origin is None:
                return RunResult("unbound", "unbound")
            return self._engine(origin, **options).run()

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
            return bind_first(self._engine(credential.origin, **options), credential.origin)

        return await self._start(work)
