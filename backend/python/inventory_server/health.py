"""Liveness and readiness: the only routes of a server before authentication exists."""

import logging
import tempfile
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import Engine, text

from .database import schema_status
from .root import ServerPaths

logger = logging.getLogger(__name__)
OK = "ok"


@dataclass(frozen=True, slots=True)
class Check:
    """One readiness condition; ``run`` returns ``ok`` or a short stable status and may raise."""

    name: str
    run: Callable[[], str]


def readiness_checks(paths: ServerPaths, engine: Engine) -> tuple[Check, ...]:
    """The conditions for serving: database, schema revision, original storage and recovery."""

    def database() -> str:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return OK

    def storage() -> str:
        # A real write: a directory can look writable by mode bits and still refuse (read-only mount, quota).
        with tempfile.TemporaryFile(dir=paths.originals):
            return OK

    def recovery() -> str:
        return "pending" if paths.recovery_marker.exists() else OK

    return (
        Check("database", database), Check("schema", lambda: schema_status(engine)), Check("storage", storage),
        Check("recovery", recovery),
    )


def run_checks(checks: tuple[Check, ...]) -> dict[str, str]:
    """Run every check independently.

    A failing check reports ``unavailable``. Only the exception class is logged: the message of a
    database error can name the connection.
    """
    results = {}
    for check in checks:
        try:
            results[check.name] = check.run()
        except Exception as error:
            logger.warning("Readiness check failed", extra={"check": check.name, "error": type(error).__name__})
            results[check.name] = "unavailable"
    return results
