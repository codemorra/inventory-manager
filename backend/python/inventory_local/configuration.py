"""Process configuration from command-line options and the TypeScript environment variables.

Port of ``config.ts``: ``INVENTORY_DATA_DIR``, ``INVENTORY_DB_PATH``,
``INVENTORY_FRONTEND_DIR``, ``INVENTORY_HOST``, ``INVENTORY_PORT`` and
``INVENTORY_LOG_LEVEL`` are read with the same rules; a command-line option
wins over its variable. ``INVENTORY_DEVICE_CREDENTIAL_FILE`` and ``INVENTORY_SERVER_CA_FILE``
name the device credential file and an own CA for server connections; they hold paths, never secrets. The Local backend binds to IPv4 loopback; a container may set
``INVENTORY_HOST=0.0.0.0`` and names the port its host publishes in ``INVENTORY_PUBLIC_PORT``.
"""

import argparse
import os
import ssl
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from inventory_domain.validation import js_number

from .paths import storage_path

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
HOST = "127.0.0.1"
CONTAINER_HOST = "0.0.0.0"


@dataclass(frozen=True, slots=True)
class Configuration:
    root: Path | None
    database: Path | None
    temp: Path | None
    frontend: Path | None
    port: int
    log_level: str
    host: str = HOST
    public_port: int | None = None
    device_credential_file: Path | None = None
    server_ca_file: Path | None = None


def _present(environment: Mapping[str, str], name: str) -> str | None:
    value = environment.get(name)
    if value == "":
        raise ValueError(f"{name} must not be empty.")
    return value


def _port(environment: Mapping[str, str], name: str) -> int:
    number = js_number(environment[name])
    if not isinstance(number, (int, float)) or not float(number).is_integer() or not 1 <= number <= 65535:
        raise ValueError(f"{name} must be an integer from 1 to 65535.")
    return int(number)


def load_configuration(args: argparse.Namespace, environment: Mapping[str, str]) -> Configuration:
    """Combine options and environment variables.

    Args:
        args: Parsed ``data_root``, ``temp_dir``, ``frontend_dir``, ``port``, ``device_credential_file``
            and ``server_ca_file``; ``None`` when absent.

    Raises:
        ValueError: A variable is empty or invalid, the server CA file is not a readable PEM file, or the
            host is neither ``127.0.0.1`` nor ``0.0.0.0``.
    """
    data = _present(environment, "INVENTORY_DATA_DIR")
    database = _present(environment, "INVENTORY_DB_PATH")
    frontend = environment.get("INVENTORY_FRONTEND_DIR")
    if frontend is not None and not os.path.isabs(frontend):
        raise ValueError("Frontend directory must be absolute.")
    host = _present(environment, "INVENTORY_HOST")
    if host is not None and host not in (HOST, CONTAINER_HOST):
        raise ValueError(f"The Local backend listens only on {HOST} or, in a container, on {CONTAINER_HOST}.")
    port = args.port
    if port is None and "INVENTORY_PORT" in environment:
        port = _port(environment, "INVENTORY_PORT")
    public_port = _port(environment, "INVENTORY_PUBLIC_PORT") if "INVENTORY_PUBLIC_PORT" in environment else None
    files = {}
    for option, variable in (
        ("device_credential_file", "INVENTORY_DEVICE_CREDENTIAL_FILE"), ("server_ca_file", "INVENTORY_SERVER_CA_FILE"),
    ):
        value = getattr(args, option, None)
        value = str(value) if value is not None else _present(environment, variable)
        if value is not None and not os.path.isabs(value):
            raise ValueError(f"{variable} must be an absolute path.")
        files[option] = Path(value) if value is not None else None
    if files["server_ca_file"] is not None:
        # Checked at start, so a wrong path is not reported later as an unreachable server.
        try:
            ssl.create_default_context().load_verify_locations(cafile=str(files["server_ca_file"]))
        except (OSError, ValueError):
            raise ValueError(
                f"The server CA file {files['server_ca_file']} is not a readable PEM certificate file."
            ) from None
    log_level = environment.get("INVENTORY_LOG_LEVEL", "INFO").upper()
    if log_level not in LOG_LEVELS:
        raise ValueError(f"INVENTORY_LOG_LEVEL must be one of {', '.join(LOG_LEVELS)}.")
    return Configuration(
        root=Path(os.path.abspath(args.data_root)) if args.data_root is not None else (
            storage_path(data) if data is not None else None
        ),
        database=storage_path(database) if database is not None else None,
        temp=Path(os.path.abspath(args.temp_dir)) if args.temp_dir is not None else None,
        frontend=args.frontend_dir if args.frontend_dir is not None else (
            Path(frontend) if frontend is not None else None
        ),
        port=0 if port is None else port,
        log_level=log_level,
        host=host or HOST,
        public_port=public_port,
        **files,
    )
