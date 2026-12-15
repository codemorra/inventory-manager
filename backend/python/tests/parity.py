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
# Modules that import ``new_id`` and ``timestamp`` by name (the adapters import only ``new_id``).
IDENTIFIED = (
    "inventory_domain.inventories", "inventory_domain.items", "inventory_domain.options", "inventory_domain.fields",
    "inventory_domain.exchange", "inventory_domain.groups", "inventory_domain.templates", "inventory_local.sqlite.items",
    "inventory_server.persistence.items",
)
CLOCKED = (
    "inventory_domain.inventories", "inventory_domain.items", "inventory_domain.options", "inventory_domain.fields",
    "inventory_domain.exchange", "inventory_domain.groups", "inventory_domain.templates",
    "inventory_domain.attachments", "inventory_domain.deletion", "inventory_domain.editor",
)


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


# Columns that both schemas have; ``inventories.updated_at`` is left out because Local's triggers stamp it with SQLite's clock.
DUMPED = {
    "inventory_groups": "id, created_at, updated_at, deleted_at, name",
    "inventories": "id, created_at, deleted_at, name, description, group_id, configuration_revision",
    "inventory_fields": (
        "id, created_at, updated_at, deleted_at, inventory_id, name, field_type, max_length, position, is_required, "
        "is_sortable, reuse_deleted_ids, last_assigned_id"
    ),
    "inventory_field_options": "id, created_at, updated_at, deleted_at, field_id, name, position",
    "inventory_items": "id, created_at, updated_at, deleted_at, inventory_id, revision, position",
    "inventory_item_values": "id, created_at, updated_at, deleted_at, item_id, field_id, value",
    "inventory_templates": "id, created_at, updated_at, deleted_at, revision, name, description, fields",
    "inventory_attachments": (
        "id, created_at, updated_at, deleted_at, inventory_id, field_id, item_id, filename, media_type, byte_size, "
        "sha256, storage_purged"
    ),
    "inventory_views": "inventory_id, revision, preferences",
}


def dump(tx) -> dict[str, list[tuple]]:
    """Every row of every domain table, deleted ones included, ordered by the first column in Python.

    The deterministic IDs increase with creation, so the order of ``id`` is also the insertion order Local reads
    from ``rowid`` and the server from ``ordinal``.
    """
    return {
        table: sorted(tuple(row) for row in tx.connection.execute(text(f"SELECT {columns} FROM {table}")))
        for table, columns in DUMPED.items()
    }
