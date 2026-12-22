"""Device sync service of the Sync server: handshake, feed, snapshots and the operator's sync status.

Transport-independent: every function takes the verified device's account (never one named in a
message) and returns an :class:`Answer` that ``sync_api`` sends. Decisions follow
``inventory_domain.sync.protocol``; documents leave the database as the canonical text they were
stored in, byte-exactly.

Reads run in one short read transaction each (:func:`read_connection`) and hold nothing between
pages. A snapshot is the state at a fixed feed head H, rebuilt per page from the current documents
and, for objects changed after H, the document before their first entry after H; it stays readable
while every entry after H is retained.
"""

import base64
import binascii
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Connection, Engine, func, insert, select, tuple_

from inventory_domain.identity import timestamp
from inventory_domain.sync.canonical import canonical_text, parse_message
from inventory_domain.sync.protocol import check_cursor, negotiate

from . import devices
from .devices import Device
from .http import SYNC_BODY_LIMIT
from .schema import OBJECT_KINDS, account_data, devices as device_rows, feed_entries, objects, replacements, sync_devices
from .store import CHUNK, UUID_TEXT, GenerationChanged, account_transaction

CONTRACT = 1
CONTRACTS = (CONTRACT,)
CAPABILITIES: tuple[str, ...] = ()
REQUIRES: tuple[str, ...] = ()
MAX_BATCH_OBJECTS = 500
MAX_PAGE_OBJECTS = 1000
LIMITS = {
    "max_batch_objects": MAX_BATCH_OBJECTS, "max_page_objects": MAX_PAGE_OBJECTS, "max_message_bytes": SYNC_BODY_LIMIT,
}
# Snapshot pages list objects in business kind order (cases last), then by ID.
KIND_RANK = {kind: rank for rank, kind in enumerate(OBJECT_KINDS)}
CURSOR = re.compile(r"c1:([0-9a-f-]{36}):([0-9]{1,16}):([0-9]{1,16})\Z")
SNAPSHOT = re.compile(r"s1:([0-9a-f-]{36}):([0-9]{1,16}):([0-9]{1,16})\Z")
COUNTER_MAX = 2**53 - 1


@dataclass(frozen=True, slots=True)
class Answer:
    """A sync answer: its members and, for pages, the canonical texts of the documents in ``objects``.

    ``stored`` is the complete text of an answer kept as a receipt; it is sent unchanged.
    ``retry_after`` is the delay in seconds a ``busy`` refusal names, if not the default.
    """

    members: dict[str, Any]
    documents: list[str] | None = field(default=None)
    stored: str | None = field(default=None)
    retry_after: int | None = field(default=None)

    @property
    def error(self) -> str | None:
        return self.members.get("error") if self.members.get("status") == "error" else None

    def body(self) -> bytes:
        """The JSON body with ``contract``; stored documents are inserted as stored, not re-encoded."""
        if self.stored is not None:
            return self.stored.encode("utf-8")
        text = canonical_text({"contract": CONTRACT, **self.members})
        if self.documents is not None:
            text = f'{text[:-1]},"objects":[{",".join(self.documents)}]}}'
        return text.encode("utf-8")


def error(code: str, **details: Any) -> Answer:
    return Answer({"status": "error", "error": code, **details})


@dataclass(frozen=True, slots=True)
class FeedState:
    """The feed of an account: data identity, generation, last position and the retention bound."""

    data_id: str
    generation: int
    head: int
    retained_after: int

    def as_feed(self) -> dict[str, Any]:
        """The ``feed`` argument of ``protocol.check_cursor``."""
        return {"data_id": self.data_id, "generation": self.generation, "head": self.head, "retained_after": self.retained_after}

    def diagnostics(self) -> dict[str, int]:
        """What a cursor or snapshot error tells the device about its own account's feed."""
        return {"head": self.head, "retained_after": self.retained_after}


@contextmanager
def read_connection(engine: Engine) -> Iterator[Connection]:
    """A short read-only transaction that sees one consistent state across its statements.

    PostgreSQL uses ``REPEATABLE READ``; SQLite in WAL mode keeps the snapshot of its first read.
    """
    with engine.connect() as connection:
        if connection.dialect.name == "postgresql":
            connection.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
        with connection.begin():
            yield connection


def feed_state(connection: Connection, account_id: str) -> FeedState:
    row = connection.execute(
        select(account_data.c.data_id, account_data.c.generation, account_data.c.feed_head, account_data.c.retained_after)
        .where(account_data.c.account_id == account_id)
    ).one()
    return FeedState(row.data_id, row.generation, row.feed_head, row.retained_after)


def _encode(prefix: str, data_id: str, generation: int, position: int) -> str:
    raw = f"{prefix}:{data_id}:{generation}:{position}".encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _decode(pattern: re.Pattern[str], token: object) -> dict[str, Any] | None:
    if not isinstance(token, str) or not 0 < len(token) <= 128:
        return None
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("ascii")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    match = pattern.match(raw)
    if match is None or not UUID_TEXT.match(match[1]):
        return None
    generation, position = int(match[2]), int(match[3])
    if not 1 <= generation <= COUNTER_MAX or position > COUNTER_MAX:
        return None
    return {"data_id": match[1], "generation": generation, "position": position}


def encode_cursor(data_id: str, generation: int, position: int) -> str:
    """The opaque cursor after ``position`` in the feed of one account data generation."""
    return _encode("c1", data_id, generation, position)


def decode_cursor(cursor: object) -> dict[str, Any] | None:
    """``data_id``, ``generation`` and ``position`` of a cursor, or ``None`` if it is malformed."""
    return _decode(CURSOR, cursor)


def _snapshot_id(data_id: str, generation: int, head: int) -> str:
    return _encode("s1", data_id, generation, head)


# Handshake.

def server_offer(state: FeedState, device: dict[str, int]) -> dict[str, Any]:
    """The server side of ``protocol.negotiate`` for the account of ``state`` and the device state ``device``."""
    return {
        "contracts": list(CONTRACTS), "capabilities": list(CAPABILITIES), "requires": list(REQUIRES),
        "account_data": {"id": state.data_id, "generation": state.generation}, "limits": dict(LIMITS),
        "device": device,
    }


def hello(engine: Engine, device: Device, message: dict[str, Any]) -> Answer:
    """Decide a handshake; on ``ok`` register the device's sync state for the current generation.

    Raises:
        DeviceRevoked: The device was revoked or its account locked before the registration committed.
    """
    with read_connection(engine) as connection:
        state = feed_state(connection, device.account_id)
        known = device_state(connection, device.account_id, device.id, state.generation)
    result = negotiate(message, server_offer(state, known))
    if result["status"] != "ok":
        return Answer(result)
    try:
        with account_transaction(engine, device.account_id, state.generation) as transaction:
            devices.require_device(transaction.connection, device.account_id, device.id)
            register_device(transaction.connection, device.account_id, device.id, state.generation)
            # Read again under the account lock: an operation may have committed since the first read.
            result["device"] = device_state(transaction.connection, device.account_id, device.id, state.generation)
    except GenerationChanged as changed:
        return error("generation-changed", generation=changed.current)
    return Answer(result)


def device_state(connection: Connection, account_id: str, device_id: str, generation: int) -> dict[str, int]:
    """The device's ``last_sequence``, ``lower_bound`` and confirmed ``position`` in ``generation``; zeros if unregistered."""
    row = connection.execute(
        select(sync_devices.c.last_sequence, sync_devices.c.lower_bound, sync_devices.c.confirmed_position).where(
            sync_devices.c.account_id == account_id, sync_devices.c.device_id == device_id,
            sync_devices.c.generation == generation,
        )
    ).first()
    if row is None:
        return {"last_sequence": 0, "lower_bound": 0, "position": 0}
    return {"last_sequence": row.last_sequence, "lower_bound": row.lower_bound, "position": row.confirmed_position}


def register_device(connection: Connection, account_id: str, device_id: str, generation: int) -> None:
    """Create the device's sync state of ``generation`` (sequence 0, nothing confirmed) unless it exists.

    Must run inside the account transaction, which serializes concurrent registrations.
    """
    known = connection.execute(
        select(sync_devices.c.device_id).where(
            sync_devices.c.account_id == account_id, sync_devices.c.device_id == device_id,
            sync_devices.c.generation == generation,
        )
    ).first()
    if known is None:
        connection.execute(insert(sync_devices).values(
            account_id=account_id, device_id=device_id, generation=generation, last_sequence=0, lower_bound=0,
            confirmed_position=0, confirmed_at=None,
        ))


# Feed.

def feed_page(engine: Engine, account_id: str, cursor: object, max_objects: int = MAX_PAGE_OBJECTS) -> Answer:
    """The objects changed after the cursor, as of the end of the page.

    A page ends after whole commits only and lists at most ``max_objects`` objects, unless its first
    commit alone changed more; each object appears once, with the document of its last entry on the
    page, in the order of those entries. ``cursor`` and ``position`` name the end of the page,
    ``head`` the last position of the feed.
    """
    with read_connection(engine) as connection:
        state = feed_state(connection, account_id)
        decoded = decode_cursor(cursor)
        decision = check_cursor(decoded, state.as_feed()) if decoded else {"status": "error", "error": "invalid-cursor"}
        if decision["status"] != "ok":
            return Answer(decision | state.diagnostics())
        end, last = _page_end(connection, account_id, state.generation, decision["from"], max_objects)
        positions = sorted(last.values())
        documents = _entry_documents(connection, account_id, state.generation, positions, feed_entries.c.after_document)
    return Answer(
        {"status": "ok", "cursor": encode_cursor(state.data_id, state.generation, end), "position": end, "head": state.head},
        [documents[position] for position in positions],
    )


def _page_end(
    connection: Connection, account_id: str, generation: int, start: int, max_objects: int,
) -> tuple[int, dict[tuple[str, str], int]]:
    """The last position of a page from ``start`` and, per object on it, the position of its last entry."""
    rows = connection.execute(
        select(feed_entries.c.position, feed_entries.c.kind, feed_entries.c.object_id, feed_entries.c.commit_start)
        .where(feed_entries.c.account_id == account_id, feed_entries.c.generation == generation, feed_entries.c.position >= start)
        .order_by(feed_entries.c.position),
        execution_options={"stream_results": True, "yield_per": CHUNK},
    )
    taken: dict[tuple[str, str], int] = {}
    end = start - 1
    commit: dict[tuple[str, str], int] = {}
    commit_start = None

    def fits() -> bool:
        return not taken or len(taken.keys() | commit.keys()) <= max_objects

    with rows:
        for row in rows:
            if row.commit_start != commit_start and commit:
                if not fits():
                    return end, taken
                taken.update(commit)
                end = max(commit.values())
                commit = {}
            commit_start = row.commit_start
            commit[(row.kind, row.object_id)] = row.position
    if commit and fits():
        taken.update(commit)
        end = max(commit.values())
    return end, taken


def _entry_documents(connection: Connection, account_id: str, generation: int, positions: Sequence[int], column) -> dict[int, str | None]:
    found: dict[int, str | None] = {}
    for start in range(0, len(positions), CHUNK):
        rows = connection.execute(
            select(feed_entries.c.position, column).where(
                feed_entries.c.account_id == account_id, feed_entries.c.generation == generation,
                feed_entries.c.position.in_(positions[start:start + CHUNK]),
            )
        )
        found.update((row[0], row[1]) for row in rows)
    return found


# Snapshots.

def _first_entries(account_id: str, generation: int, position: int, *columns):
    """Select ``columns`` of the first feed entry after ``position`` of every object changed since."""
    firsts = (
        select(feed_entries.c.kind, feed_entries.c.object_id, func.min(feed_entries.c.position).label("position"))
        .where(feed_entries.c.account_id == account_id, feed_entries.c.generation == generation, feed_entries.c.position > position)
        .group_by(feed_entries.c.kind, feed_entries.c.object_id)
        .subquery()
    )
    return (
        select(firsts.c.kind, firsts.c.object_id, firsts.c.position, *columns)
        .join(feed_entries, (feed_entries.c.account_id == account_id) & (feed_entries.c.generation == generation)
              & (feed_entries.c.position == firsts.c.position))
    )


def first_changes_after(
    connection: Connection, account_id: str, generation: int, position: int,
) -> dict[tuple[str, str], tuple[int, bool]]:
    """Per object changed after ``position``: its first entry's position and whether that entry created it."""
    rows = connection.execute(_first_entries(account_id, generation, position, feed_entries.c.before_document.is_(None)))
    return {(row[0], row[1]): (row[2], bool(row[3])) for row in rows}


def first_documents_after(
    connection: Connection, account_id: str, generation: int, position: int,
) -> list[tuple[str, str, str | None]]:
    """``(kind, id, document before)`` of the first entry after ``position`` of every object changed since,
    in feed order; the document is ``None`` if that entry created the object."""
    rows = connection.execute(_first_entries(account_id, generation, position, feed_entries.c.before_document))
    return [(row[0], row[1], row[3]) for row in sorted(rows, key=lambda row: row[2])]


def documents_at(
    connection: Connection, account_id: str, generation: int, keys: Sequence[tuple[str, str]],
    firsts: dict[tuple[str, str], tuple[int, bool]],
) -> dict[tuple[str, str], str]:
    """The canonical documents of existing objects as of the position ``firsts`` was taken after.

    An object changed after that position has the document before its first later entry; the
    others have their current one. Objects created after it must not be among ``keys``.
    """
    current = [key for key in keys if key not in firsts]
    found: dict[tuple[str, str], str] = {}
    for start in range(0, len(current), CHUNK):
        rows = connection.execute(
            select(objects.c.kind, objects.c.id, objects.c.document).where(
                objects.c.account_id == account_id, tuple_(objects.c.kind, objects.c.id).in_(current[start:start + CHUNK]),
            )
        )
        found.update(((row.kind, row.id), row.document) for row in rows)
    earlier = {firsts[key][0]: key for key in keys if key in firsts}
    befores = _entry_documents(connection, account_id, generation, sorted(earlier), feed_entries.c.before_document)
    found.update((earlier[position], document) for position, document in befores.items())
    return found


def snapshot_page(
    engine: Engine, account_id: str, snapshot: object, page: int, max_objects: int = MAX_PAGE_OBJECTS,
) -> Answer:
    """Page ``page`` of the snapshot ``snapshot``, or page 1 of a new snapshot at the head if it is ``None``.

    Pages list the objects that existed at the snapshot's head H (tombstones and cases included) in
    kind order, then by ID, ``max_objects`` per page; the last page carries the cursor and position H.
    """
    with read_connection(engine) as connection:
        state = feed_state(connection, account_id)
        if snapshot is None:
            if page != 1:
                return error("invalid-message", **state.diagnostics())
            head = state.head
        else:
            decoded = _decode(SNAPSHOT, snapshot)
            if decoded is None:
                return error("invalid-message", **state.diagnostics())
            decision = check_cursor(decoded, state.as_feed())
            if decision["status"] != "ok":
                code = {"cursor-expired": "snapshot-expired", "invalid-cursor": "invalid-message"}.get(decision["error"])
                return Answer((decision | {"error": code} if code else decision) | state.diagnostics())
            head = decoded["position"]
        firsts = first_changes_after(connection, account_id, state.generation, head)
        keys = sorted(
            (key for key in map(tuple, connection.execute(
                select(objects.c.kind, objects.c.id).where(objects.c.account_id == account_id)
            )) if not firsts.get(key, (0, False))[1]),
            key=lambda key: (KIND_RANK[key[0]], key[1]),
        )
        count = max(1, -(-len(keys) // max_objects))
        if page > count:
            return error("invalid-message", **state.diagnostics())
        chosen = keys[(page - 1) * max_objects:page * max_objects]
        documents = documents_at(connection, account_id, state.generation, chosen, firsts)
    members: dict[str, Any] = {
        "status": "ok", "snapshot": _snapshot_id(state.data_id, state.generation, head), "page": page, "last": page == count,
    }
    if page == count:
        members |= {"cursor": encode_cursor(state.data_id, state.generation, head), "position": head}
    return Answer(members, [documents[key] for key in chosen])


# Operator diagnostics.

@dataclass(frozen=True, slots=True)
class DeviceSyncState:
    device_id: str
    name: str
    revoked: bool
    confirmed_position: int
    last_sequence: int
    lower_bound: int
    confirmed_at: str | None


@dataclass(frozen=True, slots=True)
class ReplacementState:
    """A replacement of the account's data that has not finished: ``staging`` or ``backing-up``."""

    replacement_id: str
    device_id: str
    device_name: str
    state: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class SyncStatus:
    """What ``sync status`` shows: feed bounds, the sync state of every device in the current generation and
    the replacements that have not finished."""

    generation: int
    head: int
    retained_after: int
    open_cases: int
    devices: list[DeviceSyncState]
    replacements: list[ReplacementState] = field(default_factory=list)


def sync_status(engine: Engine, account_id: str) -> SyncStatus:
    with read_connection(engine) as connection:
        state = feed_state(connection, account_id)
        rows = connection.execute(
            select(
                sync_devices.c.device_id, device_rows.c.name, device_rows.c.revoked_at, sync_devices.c.confirmed_position,
                sync_devices.c.last_sequence, sync_devices.c.lower_bound, sync_devices.c.confirmed_at,
            )
            .join(device_rows, device_rows.c.id == sync_devices.c.device_id)
            .where(sync_devices.c.account_id == account_id, sync_devices.c.generation == state.generation)
            .order_by(device_rows.c.created_at, sync_devices.c.device_id)
        ).all()
        cases = connection.execute(
            select(objects.c.document).where(objects.c.account_id == account_id, objects.c.kind == "case")
        ).scalars().all()
        unfinished = connection.execute(
            select(replacements.c.id, replacements.c.device_id, device_rows.c.name, replacements.c.state,
                   replacements.c.updated_at)
            .join(device_rows, device_rows.c.id == replacements.c.device_id)
            .where(
                replacements.c.account_id == account_id,
                (replacements.c.state == "backing-up")
                | ((replacements.c.state == "staging") & (replacements.c.expires_at > timestamp())),
            )
            .order_by(replacements.c.updated_at, replacements.c.id)
        ).all()
    open_cases = sum(1 for document in cases if parse_message(document).get("status") == "open")
    return SyncStatus(state.generation, state.head, state.retained_after, open_cases, [
        DeviceSyncState(row.device_id, row.name, row.revoked_at is not None, row.confirmed_position, row.last_sequence,
                        row.lower_bound, row.confirmed_at)
        for row in rows
    ], [ReplacementState(*row) for row in unfinished])
