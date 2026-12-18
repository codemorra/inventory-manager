"""Server configuration from command-line options and ``INVENTORY_*`` environment variables.

The database password never has a command-line option, because arguments are visible in process
listings; ``INVENTORY_DATABASE_URL`` carries a PostgreSQL URL, and without it SQLite below the root is used.

Exposure rule (:func:`check_exposure`): a listener serves TLS itself (certificate and key file), or
plain HTTP on a loopback address, or plain HTTP behind trusted proxies, which must then forward every
API request as ``https`` (``http.HttpsOnly``). Any other plain listener refuses to start, so a
misconfiguration never sends device credentials unencrypted over a network.
"""

import argparse
import ipaddress
import os
import re
import ssl
import stat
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
    tls_cert_file: Path | None = None
    tls_key_file: Path | None = None
    trusted_proxies: tuple[str, ...] = ()

    @property
    def tls(self) -> bool:
        return self.tls_cert_file is not None

    @property
    def behind_proxy(self) -> bool:
        """Plain HTTP on a non-loopback listener, allowed only behind trusted proxies."""
        return not self.tls and not is_loopback(self.host)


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


def is_loopback(host: str) -> bool:
    """Whether the listening address ``host`` is ``localhost`` or a loopback IP literal."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def parse_trusted_proxies(value: str) -> tuple[str, ...]:
    """Parse comma-separated IP addresses and networks.

    Raises:
        ValueError: An entry is empty or not an address or network.
    """
    networks = []
    for entry in value.split(","):
        try:
            networks.append(str(ipaddress.ip_network(entry.strip())))
        except ValueError:
            raise ValueError("INVENTORY_TRUSTED_PROXIES must list IP addresses or networks, separated by commas.") from None
    return tuple(networks)


def check_exposure(configuration: ServerConfiguration) -> None:
    """Refuse a plain listener on a network address without trusted proxies.

    Raises:
        ValueError: With the reason and what to configure instead.
    """
    if configuration.behind_proxy and not configuration.trusted_proxies:
        raise ValueError(
            "Plain HTTP is only served on a loopback address or behind INVENTORY_TRUSTED_PROXIES; "
            "configure --tls-cert-file and --tls-key-file otherwise."
        )


def check_tls_files(configuration: ServerConfiguration) -> None:
    """Refuse a key file readable by others and load the pair once, so a broken pair stops startup early.

    Raises:
        ValueError: The key file is readable by group or others (POSIX).
        OSError, ssl.SSLError: A file is missing, unreadable or does not match.
    """
    if not configuration.tls:
        return
    if os.name == "posix" and configuration.tls_key_file.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ValueError("The TLS key file must be readable by its owner only (chmod 600).")
    ssl.create_default_context(ssl.Purpose.CLIENT_AUTH).load_cert_chain(
        configuration.tls_cert_file, configuration.tls_key_file,
    )


def _file(value: str | None, name: str) -> Path | None:
    if value is None:
        return None
    if not os.path.isabs(value) or "\0" in value:
        raise ValueError(f"{name} must be an absolute path.")
    return Path(value)


def load_configuration(args: argparse.Namespace, environment: Mapping[str, str]) -> ServerConfiguration:
    """Combine options and environment variables; an option wins over its variable.

    Args:
        args: Parsed ``data_root``, ``host``, ``port``, ``log_level``, ``tls_cert_file`` and
            ``tls_key_file``; ``None`` when absent.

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
    certificate = _file(
        args.tls_cert_file if args.tls_cert_file is not None else _present(environment, "INVENTORY_TLS_CERT_FILE"),
        "The TLS certificate file",
    )
    key = _file(
        args.tls_key_file if args.tls_key_file is not None else _present(environment, "INVENTORY_TLS_KEY_FILE"),
        "The TLS key file",
    )
    if (certificate is None) != (key is None):
        raise ValueError("TLS needs both a certificate file and a key file.")
    proxies = _present(environment, "INVENTORY_TRUSTED_PROXIES")
    return ServerConfiguration(
        root=Path(os.path.abspath(data)),
        database_url=parse_database_url(url) if url is not None else None,
        host=host or DEFAULT_HOST,
        port=port,
        log_level=level,
        tls_cert_file=certificate,
        tls_key_file=key,
        trusted_proxies=parse_trusted_proxies(proxies) if proxies is not None else (),
    )
