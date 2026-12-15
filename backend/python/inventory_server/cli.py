"""Start a server profile: configuration, fail-closed root checks, root lock, logs and HTTP."""

import argparse
import json
import logging
import os
import socket
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing

import uvicorn
from sqlalchemy.exc import SQLAlchemyError

from .app import Profile, create_app
from .configuration import load_configuration
from .database import create_database_engine, prepare_database
from .health import readiness_checks
from .logs import configure_logging
from .root import ServerPaths, check_root, create_directories, hold_root_lock

logger = logging.getLogger("inventory_server")


class ReadyServer(uvicorn.Server):
    """Report readiness on standard output once Uvicorn accepts connections."""

    def __init__(self, config: uvicorn.Config, profile: Profile, database: str):
        """
        Args:
            database: How the database was prepared (``initialized``, ``upgraded`` or ``existing``).
        """
        super().__init__(config)
        self.profile = profile
        self.database = database

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        if self.started:
            print(
                json.dumps({"event": "ready", "port": self.config.port, "profile": self.profile, "database": self.database}),
                flush=True,
            )
            logger.info("Application started", extra={"profile": self.profile})

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """Drain running requests, then log; Uvicorn re-raises a received signal afterwards, so a stopped
        server exits through that signal."""
        await super().shutdown(sockets)
        logger.info("Application stopped")


def fail(logged: bool, message: str) -> int:
    """Report a startup failure on standard error and in the log if it is open; return the exit code."""
    if logged:
        logger.error("Application startup failed", extra={"error": message})
    print(f"Server startup failed: {message}", file=sys.stderr)
    return 1


def main(profile: Profile, argv: Sequence[str] | None = None) -> int:
    """Start the ``profile`` server and serve until shutdown.

    Returns:
        0 after an orderly stop, 1 if configuration, root, lock or listener make startup impossible.
    """
    parser = argparse.ArgumentParser(prog=f"python -m inventory_server.{profile}", description=f"Run the {profile} server.")
    parser.add_argument("--data-root", help="Application root (default: INVENTORY_DATA_DIR)")
    parser.add_argument("--host", help="Listening address (default: INVENTORY_HOST, else 127.0.0.1)")
    parser.add_argument("--port", type=int, help="Listening port (default: INVENTORY_PORT, else 8000; 0 selects a free port)")
    parser.add_argument("--log-level", help="DEBUG, INFO, WARNING, ERROR or CRITICAL (default: INVENTORY_LOG_LEVEL)")
    args = parser.parse_args(argv)
    logged = False
    try:
        configuration = load_configuration(args, os.environ)
        paths = ServerPaths(configuration.root)
        check_root(paths)
        create_directories(paths)
        configure_logging(paths.logs, configuration.log_level)
        logged = True
        with hold_root_lock(paths):
            engine = create_database_engine(paths, configuration.database_url)
            try:
                state = prepare_database(engine)
                logger.info("Database prepared", extra={"database": state})
                app = create_app(profile, readiness_checks(paths, engine))
                family = socket.AF_INET6 if ":" in configuration.host else socket.AF_INET
                with closing(socket.create_server((configuration.host, configuration.port), family=family)) as listener:
                    config = uvicorn.Config(
                        app, port=listener.getsockname()[1], proxy_headers=False, access_log=False, loop="asyncio",
                        http="h11", ws="none", log_config=None,
                    )
                    ReadyServer(config, profile, state).run(sockets=[listener])
            finally:
                engine.dispose()
    except (OSError, ValueError, sqlite3.Error) as error:
        return fail(logged, str(error))
    except SQLAlchemyError as error:
        # The statement and parameters of a SQLAlchemy error can hold connection details; report the driver's message.
        driver = getattr(error, "orig", None) or error
        detail = (str(driver).splitlines() or [""])[0]
        return fail(logged, f"The database cannot be used ({type(driver).__name__}: {detail}).")
    return 0
