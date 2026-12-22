"""Comparison of the Local data with the server's before a binding (``backend/python/README.md`` "Local sync client").

Pure parts of the comparison: the local documents, the category of every object, the originals each
choice transfers and the preview a user decides on. A preview is kept by ``control.SyncControl``.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.engine import Connection

from inventory_domain.sync.canonical import canonical_text
from inventory_domain.sync.projection import Document

from . import state
from .projection import TABLES, Unpublishable, project

# How an object relates on both sides, from the device's point of view.
CATEGORIES = ("equal", "local_only", "server_only", "deleted_here", "deleted_on_server", "different")
# Pause reasons of a binding that only a new comparison resolves.
REJOIN_REASONS = ("generation-changed", "foreign-account-data", "unknown-generation", "unknown-device", "device-mismatch")
CHOICES = ("take-local", "take-server", "merge")


def _live(doc: Document | None) -> bool:
    return doc is not None and doc.get("deleted") is not True


def local_documents(connection: Connection, supported: Collection[str]) -> tuple[dict[str, Document], list[dict]]:
    """The current document of every Local object (tombstones for deleted rows) and the unpublishable ones.

    Returns:
        The documents by ID, and ``{"kind", "id", "problem", "detail"}`` per object the projection
        refuses (it is missing from the documents).
    """
    documents: dict[str, Document] = {}
    refused: list[dict] = []
    for kind, table in TABLES.items():
        condition = " WHERE item_id IS NOT NULL" if kind == "attachment" else ""
        for (object_id,) in connection.exec_driver_sql(f"SELECT id FROM {table}{condition}").all():
            try:
                document = project(connection, kind, object_id, state.base_document(connection, kind, object_id), supported)
            except Unpublishable as error:
                refused.append({"kind": kind, "id": object_id, "problem": error.problem, "detail": error.detail})
                continue
            if document is not None:
                documents[object_id] = document
    return documents, refused


def category(local: Document | None, server: Document | None) -> str | None:
    """The category of one object, or ``None`` when neither side holds it live."""
    if _live(local) and _live(server):
        return "equal" if canonical_text(local) == canonical_text(server) else "different"
    if _live(local):
        return "local_only" if server is None else "deleted_on_server"
    if _live(server):
        return "server_only" if local is None else "deleted_here"
    return None


def compare(local: Mapping[str, Document], server: Mapping[str, Document]) -> dict[str, dict[str, int]]:
    """Counts per object kind and category (``CATEGORIES``); ``server`` holds object documents only."""
    counts = {kind: dict.fromkeys(CATEGORIES, 0) for kind in state.KINDS}
    for object_id in local.keys() | server.keys():
        mine, theirs = local.get(object_id), server.get(object_id)
        found = category(mine, theirs)
        if found is not None:
            counts[(mine if mine is not None else theirs)["kind"]][found] += 1
    return counts


def _attachments(documents: Mapping[str, Document]) -> dict[str, int]:
    return {
        doc["sha256"]: doc["byte_size"] for doc in documents.values()
        if doc.get("kind") == "attachment" and _live(doc)
    }


def transfers(
    local: Mapping[str, Document], server: Mapping[str, Document], cases: list[Document], available: Collection[str],
) -> dict[str, dict[str, int]]:
    """Originals to upload (local live attachments the server lacks) and to download (server live
    attachments without a local copy), as ``{"files", "bytes"}`` each."""
    held = set(_attachments(server)) | {sha256 for case in cases for sha256 in case.get("files", [])}
    upload = {sha256: size for sha256, size in _attachments(local).items() if sha256 not in held}
    download = {sha256: size for sha256, size in _attachments(server).items() if sha256 not in available}
    return {
        "upload": {"files": len(upload), "bytes": sum(upload.values())},
        "download": {"files": len(download), "bytes": sum(download.values())},
    }


def available_originals(connection: Connection) -> set[str]:
    """SHA-256 values of the originals stored locally (attachment rows and protected originals)."""
    return {row[0] for row in connection.exec_driver_sql(
        """SELECT sha256 FROM inventory_attachments WHERE sha256 IS NOT NULL AND storage_purged = 0
        UNION SELECT sha256 FROM sync_protected_originals"""
    )}


@dataclass(slots=True)
class Preview:
    """A comparison a user may confirm once: the server's data at one head and the local clock it saw."""

    id: str
    origin: str
    device_id: str
    account_data: dict[str, Any]
    last_sequence: int
    cursor: str
    position: int
    clock: int
    created: float
    expires_at: str
    documents: list[Document] = field(repr=False)
    summary: dict[str, Any] = field(repr=False)

    @property
    def choices(self) -> tuple[str, ...]:
        return tuple(self.summary["choices"])


def summarize(
    local: Mapping[str, Document], refused: list[dict], reports: list[dict], snapshot: Mapping[str, Document],
    local_content: bool, available: Collection[str], pending_changes: int, pending_operations: int, stored_cases: list[dict],
    account_data: Mapping[str, Any],
) -> dict[str, Any]:
    """The preview report of a comparison (without its ID and expiry).

    Args:
        refused: Objects the projection refused now; ``reports`` are the stored integrity reports.
        snapshot: The complete snapshot by ID, cases included.
        stored_cases: ``{"account_data_id", "generation", "status"}`` of every locally stored case.
    """
    server = {object_id: doc for object_id, doc in snapshot.items() if doc.get("kind") in state.KINDS}
    cases = [doc for doc in snapshot.values() if doc.get("kind") not in state.KINDS]
    counts = compare(local, server)
    server_empty = not snapshot
    unpublishable = {(entry["kind"], entry["id"], entry["problem"]): entry for entry in [*reports, *refused]}
    mode = "connect" if server_empty or not local_content else "choose"
    return {
        "mode": mode, "choices": ["connect"] if mode == "connect" else list(CHOICES),
        "server": {
            "account_data": dict(account_data), "empty": server_empty,
            "open_cases": sum(1 for case in cases if case.get("status") == "open"),
        },
        "local": {
            "empty": not local_content, "pending_changes": pending_changes, "pending_operations": pending_operations,
            "earlier_conflicts": sum(
                1 for case in stored_cases
                if (case["account_data_id"], case["generation"]) != (account_data["id"], account_data["generation"])
            ),
            "unpublishable": [unpublishable[key] for key in sorted(unpublishable)],
        },
        "counts": counts,
        "totals": {name: sum(kind[name] for kind in counts.values()) for name in CATEGORIES},
        "transfers": transfers(local, server, cases, available),
    }
