"""Transactional write interface of the server schema.

One account transaction is the only way to change the confirmed state of an account: it locks the
account's data row, checks the generation, stores each new object document with its next revision and
appends one feed entry per change (document before and after) at the next feed position, and commits
everything or nothing. Writers that also check the device or hold files lock in this order: account
data (here), then the device and account profile (``devices.require_device``), then file rows.

Writers of one account are serialized: PostgreSQL by a row lock on ``account_data`` held until commit,
SQLite by the database write lock taken at the start. Feed positions are therefore contiguous and
follow commit order, so no reader sees a position before every earlier one is visible. Nothing here
sends data over a network or holds a transaction across a pause.
"""

import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection, Engine, insert, select, tuple_, update

from inventory_domain.identity import timestamp
from inventory_domain.sync.canonical import canonical_text, content_hash

from .database import write_connection
from .schema import OBJECT_KINDS, account_data, feed_entries, objects

UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
# Keys per ``IN`` list, well below the bound-parameter limits of both dialects.
CHUNK = 500


class StoreError(Exception):
    """Base of the errors a write is refused with; nothing was written."""


class UnknownAccount(StoreError):
    """The account has no data in this database."""


class GenerationChanged(StoreError):
    """The account data is in another generation than the writer expected (sync error ``generation-changed``)."""

    code = "generation-changed"

    def __init__(self, expected: int, current: int):
        super().__init__(f"The account data is in generation {current}, not {expected}.")
        self.expected = expected
        self.current = current


@dataclass(frozen=True, slots=True)
class ObjectChange:
    """The new document of one object.

    Attributes:
        kind: The object kind (``schema.OBJECT_KINDS``); equal to the document's ``kind`` except for
            ``case``, whose document carries the case kind.
        document: The complete object document, a tombstone ``{"kind", "id", "deleted": true}`` or a case.
    """

    kind: str
    document: Mapping[str, Any]

    @property
    def id(self) -> object:
        return self.document.get("id")


@dataclass(frozen=True, slots=True)
class Confirmed:
    """A change after commit order was assigned: the new object revision and its feed position."""

    kind: str
    id: str
    revision: int
    position: int


def stored_documents(
    connection: Connection, account_id: str, keys: Sequence[tuple[str, str]],
) -> dict[tuple[str, str], tuple[int, str]]:
    """The current revision and canonical document text of the given ``(kind, id)`` objects that exist."""
    found: dict[tuple[str, str], tuple[int, str]] = {}
    for start in range(0, len(keys), CHUNK):
        rows = connection.execute(
            select(objects.c.kind, objects.c.id, objects.c.revision, objects.c.document).where(
                objects.c.account_id == account_id, tuple_(objects.c.kind, objects.c.id).in_(keys[start:start + CHUNK]),
            )
        )
        for row in rows:
            found[(row.kind, row.id)] = (row.revision, row.document)
    return found


class AccountTransaction:
    """The locked state of one account inside an open transaction; use through :func:`account_transaction`."""

    def __init__(self, connection: Connection, account_id: str, generation: int, head: int):
        self.connection = connection
        self.account_id = account_id
        self.generation = generation
        self._head = head
        # Every entry of this transaction belongs to one commit, which starts after the head it found.
        self._commit_start = head + 1
        self._committed_at = timestamp()

    @property
    def head(self) -> int:
        """The last feed position, including the entries this transaction appended."""
        return self._head

    def publish(self, changes: Sequence[ObjectChange]) -> list[Confirmed]:
        """Store the new documents in the given order with their next revisions and feed positions.

        Each document is stored as its canonical text, byte-exactly including members unknown to the
        server. A document equal to the stored one is still published; callers pass changed objects only.

        Raises:
            ValueError: A change has an unknown kind, a malformed ID, a document of another kind, an
                object appears twice, or a document cannot be encoded (``ContractError``).
        """
        keys: list[tuple[str, str]] = []
        texts: list[str] = []
        for change in changes:
            object_id = change.id
            if change.kind not in OBJECT_KINDS or not isinstance(object_id, str) or not UUID_TEXT.match(object_id):
                raise ValueError(f"Invalid object {change.kind} {object_id!r}.")
            if change.kind != "case" and change.document.get("kind") != change.kind:
                raise ValueError(f"The document of {change.kind} {object_id} names another kind.")
            keys.append((change.kind, object_id))
            texts.append(canonical_text(dict(change.document)))
        if len(set(keys)) != len(keys):
            raise ValueError("An object may appear only once in a batch.")
        current = stored_documents(self.connection, self.account_id, keys)
        confirmed = []
        for change, key, text in zip(changes, keys, texts, strict=True):
            kind, object_id = key
            revision, before = current.get(key, (0, None))
            revision += 1
            self._head += 1
            values = {
                "revision": revision, "deleted": int(change.document.get("deleted") is True and kind != "case"),
                "document": text, "content_hash": content_hash(change.document),
            }
            if before is None:
                self.connection.execute(insert(objects).values(account_id=self.account_id, kind=kind, id=object_id, **values))
            else:
                self.connection.execute(
                    update(objects).where(
                        objects.c.account_id == self.account_id, objects.c.kind == kind, objects.c.id == object_id,
                    ).values(**values)
                )
            self.connection.execute(insert(feed_entries).values(
                account_id=self.account_id, generation=self.generation, position=self._head, kind=kind,
                object_id=object_id, revision=revision, commit_start=self._commit_start, before_document=before,
                after_document=text, committed_at=self._committed_at,
            ))
            confirmed.append(Confirmed(kind, object_id, revision, self._head))
        if confirmed:
            self.connection.execute(
                update(account_data).where(account_data.c.account_id == self.account_id).values(feed_head=self._head)
            )
        return confirmed


@contextmanager
def account_transaction(engine: Engine, account_id: str, generation: int) -> Iterator[AccountTransaction]:
    """Open a write transaction on one account, committed when the block ends and rolled back if it raises.

    Args:
        generation: The account data generation the writer works on.

    Raises:
        UnknownAccount: The account has no data; nothing was locked or written.
        GenerationChanged: The account data is in another generation.
    """
    with write_connection(engine) as connection, connection.begin():
        # ``FOR UPDATE`` serializes writers of this account on PostgreSQL and is omitted on SQLite, whose
        # transaction already holds the write lock.
        row = connection.execute(
            select(account_data.c.generation, account_data.c.feed_head)
            .where(account_data.c.account_id == account_id).with_for_update()
        ).one_or_none()
        if row is None:
            raise UnknownAccount("The account has no data in this database.")
        if row.generation != generation:
            raise GenerationChanged(generation, row.generation)
        yield AccountTransaction(connection, account_id, generation, row.feed_head)
