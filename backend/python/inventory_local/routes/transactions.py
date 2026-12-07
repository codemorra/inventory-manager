"""Run blocking SQLite transactions from asynchronous routes."""

import asyncio
from collections.abc import Callable

from ..sqlite import SqliteStore, SqliteTransaction


async def in_transaction[T](store: SqliteStore, operation: Callable[[SqliteTransaction], T]) -> T:
    """Run ``operation`` in a write transaction on a worker thread.

    Waiting for SQLite's writer slot must not block the event loop.
    """

    def run() -> T:
        with store.transaction(write=True) as tx:
            return operation(tx)

    return await asyncio.to_thread(run)
