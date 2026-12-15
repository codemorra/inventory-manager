"""Transactional write interface of the server schema.

One account transaction is the only way to change object identities, revisions and the feed of an
account: it locks the account's data row, checks generation and expected revisions, assigns new
revisions and the next feed positions, and commits everything or nothing. Later branches write
domain rows through :attr:`AccountTransaction.connection` in the same transaction.

Writers of one account are serialized: PostgreSQL by a row lock on ``account_data`` held until commit,
SQLite by the database write lock taken at the start. Feed positions are therefore contiguous and
follow commit order. Nothing here sends data over a network or holds a transaction across a pause.
"""

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy import Connection, Engine, insert, select, update

from .database import write_connection
from .schema import OBJECT_KINDS, account_data, feed_entries, objects

UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")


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


class PreconditionFailed(StoreError):
    """An object is not at the revision the writer expected (sync error ``precondition-failed``).

    Attributes:
        conflicts: ``(kind, id, actual revision or None if the object does not exist)`` of every object that differs.
    """

    code = "precondition-failed"

    def __init__(self, conflicts: list[tuple[str, str, int | None]]):
        super().__init__(f"{len(conflicts)} object(s) are not at the expected revision.")
        self.conflicts = conflicts


@dataclass(frozen=True, slots=True)
class ObjectChange:
    """One confirmed change of an object.

    Attributes:
        expected_revision: The revision the writer based the change on; ``None`` means the object must not exist.
        deleted: Whether the change deletes the object; its identity stays as a tombstone.
    """

    kind: str
    id: str
    expected_revision: int | None
    deleted: bool = False


@dataclass(frozen=True, slots=True)
class Confirmed:
    """A change after commit order was assigned: the new object revision and its feed position."""

    kind: str
    id: str
    revision: int
    position: int


class AccountTransaction:
    """The locked state of one account inside an open transaction; use through :func:`account_transaction`."""

    def __init__(self, connection: Connection, account_id: str, generation: int, head: int):
        self.connection = connection
        self.account_id = account_id
        self.generation = generation
        self._head = head

    def publish(self, changes: Sequence[ObjectChange]) -> list[Confirmed]:
        """Check the expected revisions of all ``changes``, then confirm them in the given order.

        Raises:
            ValueError: A change has an unknown kind or a malformed ID, or an object appears twice.
            PreconditionFailed: At least one object is not at its expected revision; nothing is written.
        """
        keys = [(change.kind, change.id) for change in changes]
        if len(set(keys)) != len(keys):
            raise ValueError("An object may appear only once in a batch.")
        for kind, object_id in keys:
            if kind not in OBJECT_KINDS or not UUID_TEXT.match(object_id):
                raise ValueError(f"Invalid object {kind} {object_id}.")
        current: dict[tuple[str, str], int] = {}
        for kind, object_id in keys:
            revision = self.connection.execute(
                select(objects.c.revision).where(
                    objects.c.account_id == self.account_id, objects.c.kind == kind, objects.c.id == object_id,
                )
            ).scalar_one_or_none()
            if revision is not None:
                current[(kind, object_id)] = revision
        conflicts = [
            (change.kind, change.id, current.get((change.kind, change.id)))
            for change in changes if current.get((change.kind, change.id)) != change.expected_revision
        ]
        if conflicts:
            raise PreconditionFailed(conflicts)
        confirmed = []
        for change in changes:
            key = (change.kind, change.id)
            self._head += 1
            revision = current.get(key, 0) + 1
            if key in current:
                self.connection.execute(
                    update(objects).where(
                        objects.c.account_id == self.account_id, objects.c.kind == change.kind, objects.c.id == change.id,
                    ).values(revision=revision, deleted=int(change.deleted))
                )
            else:
                self.connection.execute(insert(objects).values(
                    account_id=self.account_id, kind=change.kind, id=change.id, revision=revision, deleted=int(change.deleted),
                ))
            self.connection.execute(insert(feed_entries).values(
                account_id=self.account_id, generation=self.generation, position=self._head, kind=change.kind,
                object_id=change.id, revision=revision,
            ))
            confirmed.append(Confirmed(change.kind, change.id, revision, self._head))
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
