"""Server configuration from command-line options and ``INVENTORY_*`` environment variables.

The database password never has a command-line option, because arguments are visible in process
listings; ``INVENTORY_DATABASE_URL`` carries a PostgreSQL URL, and without it SQLite below the root is used.
"""

import argparse
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
POSTGRESQL_DRIVER = "postgresql+psycopg"


@dataclass(frozen=True, slots=True)
class ServerConfiguration:
    """Validated process configuration.

    Attributes:
        root: Absolute application root (originals, ``config/``, ``logs/``, default SQLite database).
        database_url: PostgreSQL URL for Psycopg 3, or ``None`` for the SQLite file below the root.
    """

    root: Path
    database_url: URL | None
    host: str
    port: int
    log_level: str


def _present(environment: Mapping[str, str], name: str) -> str | None:
    value = environment.get(name)
    if value == "":
        raise ValueError(f"{name} must not be empty.")
    return value


def _port(value: str, name: str) -> int:
    if not re.fullmatch(r"[0-9]{1,5}", value) or int(value) > 65535:
        raise ValueError(f"{name} must be an integer from 0 to 65535.")
    return int(value)


def parse_database_url(value: str) -> URL:
    """Return the PostgreSQL URL with the Psycopg 3 driver.

    Raises:
        ValueError: The value is not a PostgreSQL URL with a host and a database. The message never
            repeats the value, which contains the password.
    """
    try:
        url = make_url(value)
    except (ArgumentError, ValueError):
        raise ValueError("INVENTORY_DATABASE_URL is not a valid database URL.") from None
    if url.get_backend_name() != "postgresql" or url.drivername not in ("postgresql", POSTGRESQL_DRIVER):
        raise ValueError("INVENTORY_DATABASE_URL must be a PostgreSQL URL (postgresql://…).")
    if not url.database:
        raise ValueError("INVENTORY_DATABASE_URL must name a database.")
    return url.set(drivername=POSTGRESQL_DRIVER)


def load_configuration(args: argparse.Namespace, environment: Mapping[str, str]) -> ServerConfiguration:
    """Combine options and environment variables; an option wins over its variable.

    Args:
        args: Parsed ``data_root``, ``host``, ``port`` and ``log_level``; ``None`` when absent.

    Raises:
        ValueError: A required value is missing, or a value is empty, relative or invalid.
    """
    data = args.data_root if args.data_root is not None else _present(environment, "INVENTORY_DATA_DIR")
    if data is None:
        raise ValueError("--data-root or INVENTORY_DATA_DIR is required.")
    if not os.path.isabs(data) or "\0" in str(data):
        raise ValueError("The data root must be an absolute path.")
    host = args.host if args.host is not None else _present(environment, "INVENTORY_HOST")
    if args.port is not None:
        port = _port(str(args.port), "--port")
    elif (variable := _present(environment, "INVENTORY_PORT")) is not None:
        port = _port(variable, "INVENTORY_PORT")
    else:
        port = DEFAULT_PORT
    level = (args.log_level or environment.get("INVENTORY_LOG_LEVEL", "INFO")).upper()
    if level not in LOG_LEVELS:
        raise ValueError(f"The log level must be one of {', '.join(LOG_LEVELS)}.")
    url = _present(environment, "INVENTORY_DATABASE_URL")
    return ServerConfiguration(
        root=Path(os.path.abspath(data)),
        database_url=parse_database_url(url) if url is not None else None,
        host=host or DEFAULT_HOST,
        port=port,
        log_level=level,
    )
