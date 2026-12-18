"""Accounts of the Sync server: bootstrap, name, status and deletion.

Accounts are managed only by the operator CLI; devices authenticate for them (``devices``). There are
no passwords or roles: whoever runs the CLI on the server is the operator.

- SQLite serves exactly one account, created by :func:`bootstrap`; a second account and deleting the
  single one are refused. Locking it is allowed, because the CLI can always unlock it.
- PostgreSQL serves several isolated accounts.
- Names are compared in Unicode NFC and unique by their case-folded key.
"""

import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy import Connection, Engine, Row, delete, func, insert, select, update

from inventory_domain.identity import new_id, timestamp

from .database import write_connection
from .schema import account_data, account_profiles, accounts, metadata

NAME_LENGTH = (3, 64)
# Control, format, surrogate, private-use and unassigned characters and line/paragraph separators:
# invisible or unstable under case folding, so they could make two names look equal.
FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


class AccountError(Exception):
    """A refused account operation; nothing was changed.

    Attributes:
        code: Stable machine-readable reason.
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class Account:
    """An account of the server."""

    id: str
    name: str
    status: str
    created_at: str


def normalize_name(value: str) -> tuple[str, str]:
    """Return the NFC account name and its uniqueness key (case-folded NFC).

    Raises:
        AccountError: ``invalid_name`` for a name outside 3–64 characters, with surrounding
            whitespace, or with control, format or other invisible characters.
    """
    name = unicodedata.normalize("NFC", value)
    low, high = NAME_LENGTH
    if (
        not low <= len(name) <= high or name != name.strip()
        or any(unicodedata.category(char) in FORBIDDEN_CATEGORIES for char in name)
    ):
        raise AccountError(
            "invalid_name",
            f"An account name has {low} to {high} characters, no surrounding spaces and no control characters.",
        )
    return name, unicodedata.normalize("NFC", name.casefold())


@contextmanager
def _writing(engine: Engine) -> Iterator[Connection]:
    with write_connection(engine) as connection, connection.begin():
        yield connection


def _select():
    return select(
        accounts.c.id, accounts.c.created_at, account_profiles.c.name, account_profiles.c.status,
    ).join(account_profiles, account_profiles.c.account_id == accounts.c.id)


def _account(row: Row) -> Account:
    return Account(row.id, row.name, row.status, row.created_at)


def _row(connection: Connection, account_id: str) -> Row:
    row = connection.execute(_select().where(accounts.c.id == account_id)).one_or_none()
    if row is None:
        raise AccountError("account_not_found", "The account does not exist.")
    return row


def _single_account(connection: Connection) -> bool:
    return connection.dialect.name == "sqlite"


def _has_accounts(connection: Connection) -> bool:
    return bool(connection.execute(select(func.count()).select_from(accounts)).scalar_one())


def _insert(connection: Connection, name: str, key: str) -> str:
    taken = connection.execute(select(account_profiles.c.account_id).where(account_profiles.c.name_key == key)).first()
    if taken is not None:
        raise AccountError("name_taken", "The account name is already in use.")
    account_id, now = new_id(), timestamp()
    connection.execute(insert(accounts).values(id=account_id, created_at=now))
    connection.execute(insert(account_data).values(
        account_id=account_id, data_id=new_id(), generation=1, feed_head=0, retained_after=0,
    ))
    connection.execute(insert(account_profiles).values(
        account_id=account_id, name=name, name_key=key, status="active", updated_at=now,
    ))
    return account_id


def bootstrap(engine: Engine, name: str) -> Account:
    """Create the first account on a server without accounts.

    Raises:
        AccountError: ``invalid_name``, or ``already_bootstrapped`` when an account exists.
    """
    name, key = normalize_name(name)
    with _writing(engine) as connection:
        if _has_accounts(connection):
            raise AccountError("already_bootstrapped", "The server already has an account.")
        return _account(_row(connection, _insert(connection, name, key)))


def create_account(engine: Engine, name: str) -> Account:
    """Create a further active account with its empty account data (generation 1); PostgreSQL only.

    Raises:
        AccountError: ``invalid_name``, ``name_taken``, ``bootstrap_required`` on a server without
            accounts, ``single_account`` on SQLite.
    """
    name, key = normalize_name(name)
    with _writing(engine) as connection:
        if not _has_accounts(connection):
            raise AccountError("bootstrap_required", "The first account is created by bootstrap.")
        if _single_account(connection):
            raise AccountError("single_account", "A SQLite server has exactly one account; use PostgreSQL for more.")
        return _account(_row(connection, _insert(connection, name, key)))


def list_accounts(engine: Engine) -> list[Account]:
    """All accounts, ordered by name key."""
    with engine.connect() as connection:
        rows = connection.execute(_select().order_by(account_profiles.c.name_key)).all()
    return [_account(row) for row in rows]


def find_account(engine: Engine, reference: str) -> Account:
    """The account with ID or name ``reference`` (name compared by its key).

    Raises:
        AccountError: ``account_not_found``.
    """
    with engine.connect() as connection:
        row = connection.execute(_select().where(accounts.c.id == reference)).one_or_none()
        if row is None:
            try:
                key = normalize_name(reference)[1]
            except AccountError:
                key = None
            if key is not None:
                row = connection.execute(_select().where(account_profiles.c.name_key == key)).one_or_none()
    if row is None:
        raise AccountError("account_not_found", "The account does not exist.")
    return _account(row)


def rename_account(engine: Engine, account_id: str, name: str) -> Account:
    """Change the account name.

    Raises:
        AccountError: ``invalid_name``, ``name_taken``, ``account_not_found``.
    """
    name, key = normalize_name(name)
    with _writing(engine) as connection:
        _row(connection, account_id)
        taken = connection.execute(
            select(account_profiles.c.account_id).where(
                account_profiles.c.name_key == key, account_profiles.c.account_id != account_id,
            )
        ).first()
        if taken is not None:
            raise AccountError("name_taken", "The account name is already in use.")
        connection.execute(
            update(account_profiles).where(account_profiles.c.account_id == account_id)
            .values(name=name, name_key=key, updated_at=timestamp())
        )
        return _account(_row(connection, account_id))


def _set_status(engine: Engine, account_id: str, status: str) -> Account:
    with _writing(engine) as connection:
        _row(connection, account_id)
        connection.execute(
            update(account_profiles).where(account_profiles.c.account_id == account_id)
            .values(status=status, updated_at=timestamp())
        )
        return _account(_row(connection, account_id))


def lock_account(engine: Engine, account_id: str) -> Account:
    """Lock the account: its devices can no longer sync; data and devices are kept.

    Raises:
        AccountError: ``account_not_found``.
    """
    return _set_status(engine, account_id, "locked")


def unlock_account(engine: Engine, account_id: str) -> Account:
    """Let a locked account's devices sync again.

    Raises:
        AccountError: ``account_not_found``.
    """
    return _set_status(engine, account_id, "active")


def delete_account(engine: Engine, account_id: str, confirmation: str) -> None:
    """Delete the account and every row that belongs to it in one transaction.

    Args:
        confirmation: The account's name, repeated exactly (in NFC) by the operator.

    Raises:
        AccountError: ``account_not_found``, ``confirmation_mismatch``, ``single_account`` on SQLite.
    """
    with _writing(engine) as connection:
        row = _row(connection, account_id)
        if unicodedata.normalize("NFC", confirmation) != row.name:
            raise AccountError("confirmation_mismatch", "The confirmation does not repeat the account's name.")
        if _single_account(connection):
            raise AccountError("single_account", "The single account of a SQLite server cannot be deleted.")
        # Waits for a running account write and keeps new ones out until the rows are gone.
        connection.execute(
            select(account_data.c.account_id).where(account_data.c.account_id == account_id).with_for_update()
        )
        for table in reversed(metadata.sorted_tables):
            if "account_id" in table.c:
                connection.execute(delete(table).where(table.c.account_id == account_id))
        connection.execute(delete(accounts).where(accounts.c.id == account_id))
