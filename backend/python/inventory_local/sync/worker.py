"""Automatic sync runs of the Local backend (``backend/python/README.md`` "Automatic sync").

One worker per Local backend process decides when ``SyncRunner`` runs; it never blocks the start or
local work. It looks once per tick at the change clock, the binding and the started replacement:

- a local change (the change clock advanced) runs after ``QUIET`` seconds without a further change;
- a run is due ``PERIOD`` seconds after the last one and ``START`` seconds after the start;
- ``request`` (sync now, resume, a regained credential) runs at the next tick and ignores the backoff;
- triggers during a run are bundled into one follow-up run.

Transient outcomes (transport errors, ``busy``, file refusals, an incomplete snapshot) back off from
``BACKOFF_START`` doubling to ``BACKOFF_MAX``; a ``Retry-After`` is the minimum; success resets the
backoff. Other sync work or an exclusive storage operation is retried after ``SHORT`` seconds without
growing the backoff. Paused bindings wait for the user; a locked binding is set active and run once
at the start, and ``server-update-required`` again at every periodic interval. Without a credential
(memory store after a restart) nothing runs until one is entered.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.engine import Connection

from inventory_domain.identity import timestamp

from . import state
from .engine import RunResult
from .runner import SyncBusy, SyncRunner

QUIET = 5.0
PERIOD = 5 * 60.0
START = 2.0
BACKOFF_START, BACKOFF_MAX = 10.0, 5 * 60.0
SHORT = 2.0
TICK = 1.0
logger = logging.getLogger("inventory_local.sync")


@dataclass(frozen=True, slots=True)
class View:
    """What the worker reads at a tick."""

    binding: state.Binding | None
    replacement: bool
    clock: int


def _view(connection: Connection) -> View:
    return View(state.binding(connection), state.replacement(connection) is not None, state.clock(connection))


def _wall(seconds: float) -> str:
    moment = datetime.now(UTC) + timedelta(seconds=max(seconds, 0.0))
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class SyncWorker:
    """Start sync runs automatically for one Local data root.

    Args:
        clock: Monotonic seconds; injectable so tests control time.
        sleep: Waits one tick in the loop; injectable for tests.
    """

    def __init__(
        self, runner: SyncRunner, clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ):
        self.runner = runner
        self.clock = clock
        self.sleep = sleep
        self.running = False
        self.last_run: dict[str, Any] | None = None
        self.backoff: float | None = None
        self._retry_at: float | None = None
        self._quiet_until: float | None = None
        self._periodic_at: float | None = None
        self._requested = False
        # Locked bindings are checked again once per process start.
        self._unlock = True
        self._observed: int | None = None
        self._credential: bool | None = None
        self._task: asyncio.Task | None = None

    # Lifecycle

    def arm(self) -> None:
        """Make the first run due ``START`` seconds from now."""
        self._periodic_at = self.clock() + START

    def start(self) -> None:
        """Arm the first run and begin the tick loop."""
        self.arm()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        """End the tick loop; a running run is left to the runtime's shutdown drain."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.step()
            except Exception:
                logger.exception("Automatic sync check failed; it is repeated")
            await self.sleep(TICK)

    # Triggers

    def request(self) -> None:
        """Run at the next tick, regardless of the backoff (sync now, resume)."""
        self._requested = True

    async def _observe(self) -> View | None:
        runtime = self.runner.runtime
        if runtime.closing or runtime.paused or runtime.unavailable:
            return None

        def read() -> View:
            with self.runner.store.transaction() as tx:
                return _view(tx.connection)

        # Tracked, so an exclusive storage operation waits for the read.
        return await runtime.track(asyncio.get_running_loop().run_in_executor(None, read))

    def _due(self, view: View, now: float) -> bool:
        current = view.binding
        if not view.replacement:
            if current is None or current.state == "paused":
                return False
            if current.state == "locked":
                periodic = self._periodic_at is not None and now >= self._periodic_at
                return periodic and (self._unlock or current.reason == "server-update-required")
        if self._requested:
            return True
        if self._retry_at is not None:
            return now >= self._retry_at
        return any(moment is not None and now >= moment for moment in (self._quiet_until, self._periodic_at))

    async def step(self) -> RunResult | None:
        """Check the triggers once and run when one is due.

        Returns:
            The run's result, or ``None`` when nothing ran.
        """
        view = await self._observe()
        if view is None:
            return None
        now = self.clock()
        if view.clock != self._observed:
            if self._observed is not None:
                self._quiet_until = now + QUIET
            self._observed = view.clock
        credential = self.runner.credentials.current() is not None
        if self._credential is False and credential:
            # A credential entered again after a restart resumes waiting work.
            self.request()
        self._credential = credential
        if not credential or not self._due(view, now):
            return None
        return await self._run(view)

    async def _run(self, view: View) -> RunResult:
        self._requested = False
        self._quiet_until = None
        unlock = view.binding is not None and view.binding.state == "locked"
        self.running = True
        try:
            if unlock:
                await self.runner.call(self._activate)
            result = await self.runner.run(stopping=lambda: self.runner.runtime.closing)
        except SyncBusy as busy:
            result = RunResult("unavailable", busy.code)
        finally:
            self.running = False
        if result.outcome != "unavailable":
            self._unlock = False
        self.record(result)
        return result

    def _activate(self) -> None:
        with self.runner.store.transaction(write=True) as tx:
            current = state.binding(tx.connection)
            if current is not None and current.state == "locked":
                state.set_state(tx.connection, "active")

    def record(self, result: RunResult) -> None:
        """Schedule the next run after ``result``, also for a run a comparison started."""
        now = self.clock()
        if result.outcome == "unavailable":
            # Other sync work or a storage operation runs: try again shortly, the backoff stays.
            self._retry_at = now + SHORT
            return
        self.last_run = {
            "outcome": result.outcome, "code": result.code, "finished_at": timestamp(), "sent": result.sent,
            "applied": result.applied, "uploaded": result.uploaded, "downloaded": result.downloaded,
            "cases": result.cases,
        }
        self._periodic_at = now + PERIOD
        if result.outcome == "interrupted" and result.code not in ("no-credential", "closing"):
            self.backoff = BACKOFF_START if self.backoff is None else min(self.backoff * 2, BACKOFF_MAX)
            delay = max(self.backoff, result.retry_after or 0.0)
            self._retry_at = now + delay
            logger.info("Sync run will be retried", extra={"code": result.code, "delay": delay})
        else:
            self.backoff = None
            self._retry_at = None

    # Status

    def status(self, enabled: bool) -> dict[str, Any]:
        """The automatic sync part of the sync status.

        Args:
            enabled: Whether the binding lets runs start (active, or a replacement to settle).
        """
        now = self.clock()
        if not enabled:
            upcoming = None
        elif self._requested or self.running:
            upcoming = now
        elif self._retry_at is not None:
            upcoming = self._retry_at
        else:
            upcoming = min((moment for moment in (self._quiet_until, self._periodic_at) if moment is not None), default=None)
        return {
            "enabled": enabled, "running": self.running, "next_run": None if upcoming is None else _wall(upcoming - now),
            "last_run": self.last_run, "backoff": self.backoff,
        }
