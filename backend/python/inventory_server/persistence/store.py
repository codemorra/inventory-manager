"""Account-bound transactions: the ``Store`` port of the domain on the server schema."""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Connection, Engine, select

from ..schema import account_data
from ..store import GenerationChanged, UnknownAccount, account_transaction
from .attachments import ServerAttachments
from .fields import ServerFields
from .groups import ServerGroups
from .inventories import ServerInventories
from .items import ServerItems
from .options import ServerOptions
from .templates import ServerTemplates
from .views import ServerViews


class ServerTransaction:
    """The repositories bound to one open transaction of one account.

    ``connection`` and ``account_id`` stay available to later server-only operations.
    """

    def __init__(self, connection: Connection, account_id: str):
        self.connection = connection
        self.account_id = account_id
        self.groups = ServerGroups(connection, account_id)
        self.inventories = ServerInventories(connection, account_id)
        self.templates = ServerTemplates(connection, account_id)
        self.fields = ServerFields(connection, account_id)
        self.options = ServerOptions(connection, account_id)
        self.items = ServerItems(connection, account_id)
        self.attachments = ServerAttachments(connection, account_id)
        self.views = ServerViews(connection, account_id)


class ServerStore:
    """Open transactions on one account of the server database.

    Args:
        generation: The account data generation the caller works on; a transaction of another
            generation is refused.
    """

    def __init__(self, engine: Engine, account_id: str, generation: int):
        self.engine = engine
        self.account_id = account_id
        self.generation = generation

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[ServerTransaction]:
        """Hold a consistent read, or the account's write lock before anything is read.

        Commits on normal exit and rolls back on any exception.

        Raises:
            UnknownAccount: The account has no data in this database.
            GenerationChanged: The account data is in another generation.
        """
        if write:
            with account_transaction(self.engine, self.account_id, self.generation) as account:
                yield ServerTransaction(account.connection, self.account_id)
            return
        connection = self.engine.connect()
        if connection.dialect.name == "postgresql":
            # One snapshot for every read of the transaction, and no write by mistake.
            connection = connection.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
        with connection, connection.begin():
            row = connection.execute(
                select(account_data.c.generation).where(account_data.c.account_id == self.account_id)
            ).one_or_none()
            if row is None:
                raise UnknownAccount("The account has no data in this database.")
            if row.generation != self.generation:
                raise GenerationChanged(self.generation, row.generation)
            yield ServerTransaction(connection, self.account_id)
