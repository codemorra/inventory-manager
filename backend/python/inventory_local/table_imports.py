"""Previews of foreign CSV and Markdown tables, published once after an explicit mapping.

Port of ``exchange/table-import-service.ts``. Previews live in memory only;
nothing is written before confirmation.
"""

import asyncio
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass

from inventory_domain import json_values
from inventory_domain.errors import DomainError
from inventory_domain.exchange import materialize_inventory
from inventory_domain.identity import new_id
from inventory_domain.inventories import inventory_create_members, require_inventory
from inventory_domain.ports import Store
from inventory_domain.records import Inventory
from inventory_domain.table_files import (
    MAX_TABLE_BYTES, Table, parse_column_mappings, parse_table, unreadable, validate_table_mapping,
)
from inventory_domain.validation import Issues, enum_value, member, object_value, strict_object

from .attachments import iso_time
from .imports import IMPORT_LIFETIME

FORMATS = ("csv", "markdown")
DELIMITERS = (",", ";", "\t")


@dataclass(slots=True)
class _Session:
    format: str
    expires: float
    column_count: int
    row_count: int
    table: Table | None
    request: str | None = None
    pending: asyncio.Future | None = None
    inventory_id: str | None = None


def missing() -> DomainError:
    return DomainError(
        "inventory_import_not_found", "The prepared table import is unavailable or expired. Select the file again."
    )


def busy() -> DomainError:
    return DomainError("inventory_import_conflict", "This table import is already being confirmed or completed.")


def parse_prepare(query: object) -> dict:
    """Validate the format and CSV delimiter given as query parameters."""
    return strict_object(query, {
        "format": lambda value, at: enum_value(value, FORMATS, at),
        "delimiter": lambda value, at: enum_value(value, DELIMITERS, at),
    }, optional=("delimiter",))


def parse_confirm(body: object) -> dict:
    """Validate destination metadata and the mapping to publish."""
    data = object_value(body)
    issues = Issues()
    parsed = {
        **inventory_create_members(data, issues),
        "columns": issues.check(lambda: member(data, "columns", parse_column_mappings)),
    }
    issues.reject_unknown(data, ("name", "description", "group_id", "columns"))
    issues.raise_any(parsed)
    return parsed


def _normalized(columns: list[dict]) -> list[dict]:
    """Make equivalent mappings compare equal: sorted, with the default multiselect separator."""
    return [
        {
            "column": column["column"], "name": column["name"], "field_type": column["field_type"],
            **({"separator": column.get("separator", ";")} if column["field_type"] == "multiselect" else {}),
        }
        for column in sorted(columns, key=lambda column: column["column"])
    ]


class TableImports:
    """Prepare, page, validate and confirm table previews. Thread-safe."""

    def __init__(self, store: Store):
        self.store = store
        self._lock = threading.Lock()
        self._sessions: dict[str, _Session] = {}

    def _get(self, import_id: str) -> _Session:
        with self._lock:
            entry = self._sessions.get(import_id)
            if entry is None:
                raise missing()
            if entry.pending is None and entry.expires <= time.time():
                del self._sessions[import_id]
                raise missing()
            return entry

    @staticmethod
    def _ready(entry: _Session) -> Table:
        if entry.pending is not None or entry.inventory_id or entry.table is None:
            raise busy()
        return entry.table

    @staticmethod
    def _summary(import_id: str, entry: _Session) -> dict:
        summary = {
            "id": import_id,
            "expires_at": iso_time(entry.expires),
            "format": entry.format,
            "column_count": entry.column_count,
            "row_count": entry.row_count,
            "status": "completed" if entry.inventory_id else "importing" if entry.pending else "ready",
        }
        if entry.inventory_id:
            summary["inventory_id"] = entry.inventory_id
        return summary

    async def prepare(self, content: AsyncIterator[bytes], query: object) -> dict:
        """Read a bounded table upload and check its structure without assigning field types.

        Raises:
            InputError: Invalid format or delimiter.
            DomainError: A file that cannot be read as a supported table.
        """
        options = parse_prepare(query)
        data, size = [], 0
        async for chunk in content:
            size += len(chunk)
            if size > MAX_TABLE_BYTES:
                raise unreadable("table_too_large")
            data.append(chunk)
        table = await asyncio.to_thread(
            parse_table, b"".join(data), options["format"], options.get("delimiter", ",")
        )
        import_id = new_id()
        entry = _Session(options["format"], time.time() + IMPORT_LIFETIME, len(table.headers), len(table.rows), table)
        with self._lock:
            self._sessions[import_id] = entry
        return self._summary(import_id, entry)

    def read(self, import_id: str) -> dict:
        return self._summary(import_id, self._get(import_id))

    def rows(self, import_id: str, offset: int = 0, limit: int = 50) -> dict:
        """Page the raw source rows; coordinates are independent of any mapping."""
        table = self._ready(self._get(import_id))
        return {
            "offset": offset,
            "limit": limit,
            "total_rows": len(table.rows),
            "headers": list(table.headers),
            "rows": [list(row) for row in table.rows[offset:offset + limit]],
        }

    def validate(self, import_id: str, body: object) -> dict:
        """Check all source rows against a mapping without retaining it."""
        table = self._ready(self._get(import_id))
        columns = strict_object(body, {"columns": parse_column_mappings})["columns"]
        result = validate_table_mapping(table, columns)
        return {"valid": result.valid, "issues": result.issues}

    async def confirm(self, import_id: str, body: object) -> Inventory:
        """Revalidate the mapping and publish one inventory; equivalent retries share the result.

        Raises:
            DomainError: ``inventory_import_not_found``, ``inventory_import_conflict``,
                ``invalid_inventory_table_values`` or the publication's own errors.
            InputError: Invalid metadata or mapping.
        """
        entry = self._get(import_id)
        data = parse_confirm(body)
        columns = _normalized(data["columns"])
        metadata = {"name": data["name"], "description": data["description"], "group_id": data.get("group_id")}
        request = json_values.dumps({**metadata, "columns": columns})
        if entry.request is not None and entry.request != request:
            raise busy()
        if entry.inventory_id is not None:
            with self.store.transaction() as tx:
                return require_inventory(tx, entry.inventory_id)
        if entry.pending is None:
            # Checked on the event loop, so no second confirmation can start meanwhile.
            result = validate_table_mapping(self._ready(entry), columns)
            if not result.valid:
                raise DomainError(
                    "invalid_inventory_table_values",
                    "Some table values do not match their mapped fields. Validate the mapping before confirming.",
                )
            manifest = {
                "format": "inventory-manager", "version": 1,
                "inventory": {"name": metadata["name"], "description": metadata["description"]},
                "fields": result.fields, "items": result.items, "attachments": [],
            }
            entry.request = request
            entry.pending = asyncio.ensure_future(self._publish(import_id, entry, manifest, metadata))
            entry.pending.add_done_callback(lambda task: task.cancelled() or task.exception())
        return await asyncio.shield(entry.pending)

    async def _publish(self, import_id: str, entry: _Session, manifest: dict, metadata: dict) -> Inventory:
        def publish() -> Inventory:
            # A discarded session must not authorize a publication.
            with self._lock:
                if self._sessions.get(import_id) is not entry:
                    raise missing()
            with self.store.transaction(write=True) as tx:
                return materialize_inventory(tx, manifest, metadata, {})

        try:
            inventory = await asyncio.to_thread(publish)
        except BaseException:
            entry.request = None
            raise
        finally:
            entry.pending = None
        entry.inventory_id = inventory.id
        entry.expires = time.time() + IMPORT_LIFETIME
        entry.table = None
        return inventory

    def discard(self, import_id: str) -> None:
        entry = self._get(import_id)
        if entry.pending is not None:
            raise busy()
        with self._lock:
            self._sessions.pop(import_id, None)

    def reset(self) -> None:
        """Invalidate all previews and receipts after the application data was replaced."""
        with self._lock:
            self._sessions.clear()

    def cleanup(self, now: float | None = None) -> None:
        """Expire inactive previews and receipts; pending publications stay."""
        now = time.time() if now is None else now
        with self._lock:
            for import_id in [
                key for key, entry in self._sessions.items() if entry.pending is None and entry.expires <= now
            ]:
                del self._sessions[import_id]
