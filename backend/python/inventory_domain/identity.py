"""Object identities and timestamps assigned by the domain, not by a database."""

from datetime import UTC, datetime
from uuid import uuid4


def new_id() -> str:
    """Create a random UUID in the lowercase text form used by every 1.1.0 table."""
    return str(uuid4())


def timestamp() -> str:
    """Return the current UTC time with the millisecond precision of ``Date.toISOString``."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
