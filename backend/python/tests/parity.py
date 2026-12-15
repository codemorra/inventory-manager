"""Run the same domain operations against the Local and the server adapter and compare what they return."""

import itertools
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, is_dataclass
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import text

from inventory_domain.errors import DomainError
from inventory_local.database import load_migrations, prepare_database
from inventory_local.sqlite import SqliteStore

BACKEND = Path(__file__).resolve().parents[2]
MIGRATIONS = load_migrations(BACKEND / "drizzle")
# Modules that import ``new_id`` and ``timestamp`` by name.
CLOCKED = (
    "inventory_domain.inventories", "inventory_domain.items", "inventory_domain.options", "inventory_domain.fields",
    "inventory_domain.exchange", "inventory_domain.groups", "inventory_domain.templates",
)
IDENTIFIED = (*CLOCKED, "inventory_local.sqlite.items")


@contextmanager
def deterministic() -> Iterator[None]:
    """Give every new object a predictable ID and every operation a predictable, increasing time.

    Both adapters then produce comparable records. Resets with each use.
    """
    ids, ticks = itertools.count(1), itertools.count(1)

    def new_id() -> str:
        return f"00000000-0000-4000-8000-{next(ids):012d}"

    def timestamp() -> str:
        tick = next(ticks)
        return f"2026-01-01T00:{tick // 60:02d}:{tick % 60:02d}.000Z"

    with ExitStack() as stack:
        for module in IDENTIFIED:
            stack.enter_context(patch(f"{module}.new_id", new_id))
        for module in CLOCKED:
            stack.enter_context(patch(f"{module}.timestamp", timestamp))
        yield


def local_store(directory: Path) -> SqliteStore:
    """A Local store on a new database in ``directory``."""
    path = directory / "local.db"
    prepare_database(path, MIGRATIONS)
    return SqliteStore(path)


def plain(value):
    """Reduce records, errors and containers to comparable plain data."""
    if is_dataclass(value):
        return {name: plain(item) for name, item in asdict(value).items()}
    if isinstance(value, DomainError):
        return {"error": value.code}
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return value


def observe(store, operations: list[Callable]) -> list:
    """Run each operation in its own write transaction and record its result or domain error.

    An operation receives the transaction; a read-back operation may return records of any kind.
    """
    results = []
    with deterministic():
        for operation in operations:
            try:
                with store.transaction(write=True) as tx:
                    results.append(plain(operation(tx)))
            except DomainError as error:
                results.append(plain(error))
    return results


def revisions(tx) -> list[tuple]:
    """Configuration revisions of every inventory row, deleted ones included (Local's triggers count there too)."""
    return [tuple(row) for row in tx.connection.execute(text("SELECT id, configuration_revision FROM inventories ORDER BY id"))]
