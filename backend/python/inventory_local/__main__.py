"""Run the standalone Local qualification backend on an explicit data copy."""

import argparse
import json
import logging
import os
import re
import socket
import sqlite3
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from threading import Event, Lock, Thread
from zipfile import BadZipFile

import uvicorn

from inventory_domain import json_values
from inventory_domain.errors import DomainError

from .attachments import ManagedOriginals
from .backups import cleanup_backup_workspaces
from .configuration import load_configuration
from .database import Migration, hold_storage_lock, load_migrations
from .device_credentials import CredentialError, CredentialStore, DesktopStore, FileStore
from .example import prepare_example
from .exchange import inspect_archive
from .exports import write_inventory_archive
from .http import create_app
from .logs import configure_logging
from .migration import prepare_database
from .paths import LocalPaths
from .restores import restore_fresh
from .sqlite import SqliteStore
from .storage import prepare_storage
from .upgrade_backup import ensure_python_runtime

logger = logging.getLogger("inventory_local")
_control = Lock()


def control_event(event: dict) -> None:
    """Write one JSON line to standard output, the control stream the desktop host reads."""
    with _control:
        print(json.dumps(event), flush=True)


class StartupFailed(RuntimeError):
    """Raised when Uvicorn gave up starting the application (lifespan or listener failure)."""


class LocalServer(uvicorn.Server):
    """Report readiness after Uvicorn has started accepting connections, and shut down in order."""

    def __init__(
        self, config: uvicorn.Config, parent_closed: Event | None, stop_application: Callable[[], Awaitable[None]],
        database: str,
    ):
        """
        Args:
            database: How SQLite was prepared (``initialized``, ``upgraded`` or ``existing``), for the readiness event.
        """
        super().__init__(config)
        self.parent_closed = parent_closed
        self.stop_application = stop_application
        self.database = database

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        """Publish readiness only after application and listener initialization."""
        if self.parent_closed is not None and self.parent_closed.is_set():
            self.should_exit = True
            return
        try:
            await super().startup(sockets)
        except SystemExit as exit_request:
            # Uvicorn exits with its own code (3) after logging a lifespan or listener failure; report it like
            # every other startup failure so stderr and the desktop control stream carry a message.
            raise StartupFailed("The application could not start; see the log for details.") from exit_request
        if self.started:
            control_event({"event": "ready", "port": self.config.port, "database": self.database})
            logger.info("Application started")

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """Refuse new work and finish storage operations before draining connections.

        Used on signals and on parent loss alike. Running requests and streams are
        awaited without a time limit, as Express does. Logged here, because Uvicorn
        re-raises a received signal once serving has ended.
        """
        await self.stop_application()
        await super().shutdown(sockets)
        logger.info("Application stopped")

    async def on_tick(self, counter: int) -> bool:
        """Stop serving when the desktop parent closes its control stream."""
        return (
            self.parent_closed is not None and self.parent_closed.is_set()
        ) or await super().on_tick(counter)


def watch_parent(descriptor: int, pipe_closed: Event, receive: Callable[[dict], None] | None = None) -> None:
    """Read the private parent pipe: JSON control lines for ``receive``, and EOF as shutdown.

    EOF also arrives when the parent is killed. A line that is not a valid control message is
    logged by its error class only, because it may hold a secret, and otherwise ignored.
    """
    try:
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            for line in stream:
                if receive is None or not line.strip():
                    continue
                try:
                    message = json.loads(line)
                    if not isinstance(message, dict):
                        raise CredentialError("A control message is an object.")
                    receive(message)
                except (ValueError, CredentialError) as error:
                    logger.warning("Desktop control message ignored", extra={"error": type(error).__name__})
    finally:
        pipe_closed.set()


def main() -> int:
    """Validate the copied database and serve it on IPv4 loopback until shutdown."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, help="Application root (default: INVENTORY_DATA_DIR)")
    parser.add_argument("--port", type=int, help="Loopback port (default: INVENTORY_PORT, else a free port)")
    parser.add_argument("--api-token-file", type=Path, help="File containing a random API token")
    parser.add_argument(
        "--frontend-dir", type=Path, help="Directory containing the built qualification UI (default: INVENTORY_FRONTEND_DIR)"
    )
    parser.add_argument("--temp-dir", type=Path, help="Temporary working directory (default: <root>/temp)")
    parser.add_argument(
        "--device-credential-file", type=Path,
        help="Owner-only file holding the device credential for a server (default: INVENTORY_DEVICE_CREDENTIAL_FILE)",
    )
    parser.add_argument(
        "--server-ca-file", type=Path,
        help="Own CA certificate trusted besides the system for server connections (default: INVENTORY_SERVER_CA_FILE)",
    )
    parser.add_argument("--desktop-control", action="store_true", help=argparse.SUPPRESS)
    exchange = parser.add_mutually_exclusive_group()
    exchange.add_argument("--restore-backup", type=Path, metavar="ARCHIVE")
    exchange.add_argument("--inspect-archive", type=Path, metavar="ARCHIVE")
    exchange.add_argument("--export-archive", nargs=2, metavar=("INVENTORY_ID", "OUTPUT"))
    exchange.add_argument(
        "--prepare-example", type=Path, metavar="BACKUP", help="Test helper: restore a reference backup and add an ID field"
    )
    args = parser.parse_args()
    if args.port is not None and not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if args.data_root is None and "INVENTORY_DATA_DIR" not in os.environ and args.inspect_archive is None:
        parser.error("--data-root or INVENTORY_DATA_DIR is required for this operation")

    serving = not (args.prepare_example is not None or args.restore_backup is not None or args.export_archive is not None)
    logged = False
    try:
        if args.inspect_archive is not None:
            print(json_values.dumps(inspect_archive(args.inspect_archive)))
            return 0
        configuration = load_configuration(args, os.environ)
        logger.setLevel(configuration.log_level)
        token = args.api_token_file.read_text(encoding="ascii").strip() if args.api_token_file else None
        if token is not None and not re.fullmatch(r"[a-zA-Z0-9_-]{32,}", token):
            raise ValueError("The API token must have at least 32 URL-safe characters.")
        root = configuration.root
        if root is None:
            raise ValueError("--data-root or INVENTORY_DATA_DIR is required for this operation.")
        config_directory = root / "config"
        if config_directory.is_symlink() or config_directory.is_junction():
            raise ValueError("The copied data root must use a regular config directory.")
        if (config_directory / ".server-lock.sqlite").exists():
            raise ValueError("The data root belongs to a server profile; use a separate root for Local.")
        if serving:
            # Like Express, the server logs to its file from before the storage lock on.
            configure_logging(LocalPaths.for_root(root).logs, configuration.log_level)
            logged = True
        source_root = Path(__file__).resolve().parents[2]
        bundle = Path(__file__).resolve().parent
        frozen = getattr(sys, "frozen", False)
        migrations = load_migrations((bundle if frozen else source_root) / "drizzle")
        frontend = configuration.frontend or (bundle / "frontend" if frozen else None)
        credentials: CredentialStore | None = None
        if serving:
            if configuration.device_credential_file is not None:
                credentials = FileStore(configuration.device_credential_file)
            elif args.desktop_control:
                credentials = DesktopStore(control_event)
            else:
                credentials = CredentialStore()
        parent_closed = Event() if args.desktop_control else None
        if parent_closed is not None:
            receive = credentials.receive if isinstance(credentials, DesktopStore) else None
            Thread(target=watch_parent, args=(sys.stdin.fileno(), parent_closed, receive), daemon=True).start()
        with hold_storage_lock(root):
            base = LocalPaths.for_root(root, configuration.database, configuration.temp)

            def report(error: Exception) -> None:
                logger.error("Storage relocation could not be completed", exc_info=error)

            if args.prepare_example is not None or args.restore_backup is not None or args.export_archive is not None:
                paths = prepare_storage(base, report, create=False)
                if args.export_archive is not None:
                    if not paths.database.is_file():
                        raise ValueError("The data root has no inventory database.")
                    inventory_id, output = args.export_archive
                    store = SqliteStore(paths.database)
                    originals = ManagedOriginals(paths.attachments, store)
                    snapshot = write_inventory_archive(store, originals, inventory_id, Path(output))
                    print(json_values.dumps(snapshot.manifest))
                    return 0
                if paths != LocalPaths.for_root(root, temp=configuration.temp):
                    raise ValueError("Use the default storage locations of a fresh root for this operation.")
                if args.prepare_example is not None:
                    prepare_example(args.prepare_example, root, migrations)
                    print(json.dumps({"data_root": str(root), "example": "Synthetic equipment"}))
                    return 0
                if paths.data.exists():
                    raise ValueError("Choose a fresh copied root for backup restore.")
                print(json_values.dumps(restore_fresh(args.restore_backup, paths.data, migrations)))
                return 0
            # A root last written by 1.1.0 is backed up before anything below changes it.
            ensure_python_runtime(base)
            paths = prepare_storage(base, report)
            cleanup_backup_workspaces(paths)
            state = prepare_database(paths.database, migrations, root=root, attachments=paths.attachments)
            serve(
                paths, base, configuration.host, configuration.port, configuration.public_port, state, token,
                migrations, frontend, parent_closed, credentials, configuration.server_ca_file,
            )
    except (OSError, sqlite3.Error, ValueError, BadZipFile, DomainError, KeyError, StartupFailed) as error:
        if logged:
            logger.error("Application startup failed", exc_info=error)
        print(f"Local backend startup failed: {error}", file=sys.stderr)
        if args.desktop_control:
            try:
                control_event({"event": "failed", "message": str(error)})
            except BrokenPipeError:
                # The parent has already closed the control pipe.
                pass
        return 1
    except Exception as error:
        if logged:
            logger.error("Application startup failed", exc_info=error)
        raise
    return 0


def serve(
    paths: LocalPaths, base: LocalPaths, host: str, requested_port: int, public_port: int | None, state: str,
    api_token: str | None, migrations: tuple[Migration, ...], frontend: Path | None, parent_closed: Event | None,
    credentials: CredentialStore | None = None, server_ca_file: Path | None = None,
) -> None:
    """Run HTTP on the private IPv4 listener with forwarding headers disabled."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if os.name != "nt":
            # Like Node and Uvicorn's own binding: a restart on a fixed port must not wait for TIME_WAIT sockets.
            # Windows would let another process take over the port with this option.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, requested_port))
        port = listener.getsockname()[1]
        app = create_app(
            port, api_token, paths, base, migrations, frontend, public_port=public_port, credentials=credentials,
            server_ca_file=server_ca_file,
        )
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            proxy_headers=False,
            access_log=False,
            loop="asyncio",
            http="h11",
            ws="none",
        )
        LocalServer(config, parent_closed, app.state.stop, state).run(sockets=[listener])


if __name__ == "__main__":
    sys.exit(main())
