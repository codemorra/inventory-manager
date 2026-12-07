"""SQLite adapter for the unchanged Drizzle schema of the Local profile.

Implements :mod:`inventory_domain.ports` with SQLAlchemy Core connections.
SQLite-specific SQL stays in this package (``project.md`` 1.4).
"""

from .store import SqliteStore, SqliteTransaction

__all__ = ["SqliteStore", "SqliteTransaction"]
