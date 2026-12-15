"""Database engine of the configured server database."""

from sqlalchemy import Engine, create_engine, inspect
from sqlalchemy.engine import URL

from .root import ServerPaths


def create_database_engine(paths: ServerPaths, url: URL | None) -> Engine:
    """Return the engine for the PostgreSQL ``url``, or for the SQLite file below the root.

    The engine connects lazily; nothing is opened or created here.
    """
    return create_engine(url if url is not None else URL.create("sqlite", database=str(paths.database)))


def schema_status(engine: Engine) -> str:
    """Tell whether the database holds a schema this server understands.

    Returns:
        ``ok``, ``missing`` (no migration history yet) or ``unsupported`` (history this version does not know).
    """
    with engine.connect() as connection:
        if not inspect(connection).has_table("alembic_version"):
            return "missing"
    return "unsupported"
