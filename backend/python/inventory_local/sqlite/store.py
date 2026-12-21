"""Transactions over short-lived SQLite connections."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import Connection
from sqlalchemy.pool import NullPool

from ..database import connect
from .attachments import SqliteAttachments
from .fields import SqliteFields
from .groups import SqliteGroups
from .inventories import SqliteInventories
from .items import SqliteItems
from .options import SqliteOptions
from .ordering import settle_order
from .templates import SqliteTemplates
from .views import SqliteViews


class SqliteTransaction:
    """Bundle the repositories bound to one open SQLite transaction.

    ``connection`` remains available to Local-only operations such as the
    v1 exchange that read adapter-specific columns.
    """

    def __init__(self, connection: Connection):
        self.connection = connection
        self.groups = SqliteGroups(connection)
        self.inventories = SqliteInventories(connection)
        self.templates = SqliteTemplates(connection)
        self.fields = SqliteFields(connection)
        self.options = SqliteOptions(connection)
        self.items = SqliteItems(connection)
        self.attachments = SqliteAttachments(connection)
        self.views = SqliteViews(connection)


class SqliteStore:
    """Open SQLAlchemy Core connections against a prepared SQLite database."""

    def __init__(self, path: Path, *, read_only: bool = False):
        # Connections are not pooled, so a storage relocation switches ``path`` between transactions.
        self.path = path
        self.engine = create_engine(
            "sqlite://", creator=lambda: connect(self.path, read_only=read_only), poolclass=NullPool
        )

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[SqliteTransaction]:
        """Hold a consistent read, or acquire SQLite's writer slot before reading revisions.

        A write transaction gives inserted and moved rows their order keys before it commits
        (``ordering.settle_order``). Commits on normal exit and rolls back on any exception.
        """
        with self.engine.connect() as db:
            db.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield SqliteTransaction(db)
                if write:
                    settle_order(db)
                db.exec_driver_sql("COMMIT")
            except BaseException:
                db.exec_driver_sql("ROLLBACK")
                raise
