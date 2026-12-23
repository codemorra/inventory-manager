"""Start a server profile (configuration, fail-closed root checks, root lock, logs and HTTP) or run an operator command."""

import argparse
import json
import logging
import os
import socket
import sqlite3
import sys
import threading
from collections.abc import Sequence
from contextlib import closing

import uvicorn
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from . import backups, commands, restores, schedule, sync_compaction
from .api import Access
from .files import FileStore
from .replacements import Replacements
from .transfers import TransferSlots
from .app import Profile, create_app
from .configuration import ServerConfiguration, check_exposure, check_tls_files, load_configuration
from .database import create_database_engine, head_revision, prepare_database, upgradable_revision
from .health import readiness_checks
from .logs import configure_logging
from .root import MaintenanceBusy, ServerPaths, check_root, create_directories, hold_maintenance_lock, hold_root_lock

logger = logging.getLogger("inventory_server")


class ReadyServer(uvicorn.Server):
    """Report readiness on standard output once Uvicorn accepts connections."""

    def __init__(self, config: uvicorn.Config, profile: Profile, preparation: dict[str, str]):
        """
        Args:
            preparation: What :func:`prepare` returned; part of the readiness event.
        """
        super().__init__(config)
        self.profile = profile
        self.preparation = preparation

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        if self.started:
            print(
                json.dumps({"event": "ready", "port": self.config.port, "profile": self.profile, **self.preparation}),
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


def database_failure(error: SQLAlchemyError) -> str:
    """Describe a database error by the driver's first line; the statement and parameters can hold connection details."""
    driver = getattr(error, "orig", None) or error
    detail = (str(driver).splitlines() or [""])[0]
    return f"The database cannot be used ({type(driver).__name__}: {detail})."


def _remove_unused_backup(engine: Engine, revision: str, created: backups.CreatedBackup) -> None:
    """Remove the archive written before a failed migration, if the database is still at ``revision``.

    A failure can also follow the migration's commit; the archive is then the only copy of the old state
    and stays, as it does when the revision cannot be read.
    """
    try:
        if upgradable_revision(engine) == revision:
            created.path.unlink(missing_ok=True)
            logger.info("Backup removed after the failed migration", extra={"backup": created.path.name})
    except (OSError, SQLAlchemyError):
        logger.exception("Backup kept after the failed migration", extra={"backup": created.path.name})


def prepare(engine: Engine, paths: ServerPaths, configuration: ServerConfiguration) -> dict[str, str]:
    """Make the database usable (:func:`prepare_database`), with a full backup before it migrates existing data.

    Nothing is migrated without a complete archive. A failed migration changes nothing, so its archive is
    removed again: a server that is restarted automatically would otherwise write one on every attempt.

    Returns:
        ``database`` (``initialized``, ``upgraded`` or ``existing``) and, after a migration, ``backup``
        (the archive's file name).

    Raises:
        BackupError: The backup failed; the database is unchanged.
        MaintenanceBusy: A migration is needed while another backup or a restore runs.
        IncompatibleDatabase: As :func:`prepare_database`.
    """
    revision = upgradable_revision(engine)
    if revision is None:
        return {"database": prepare_database(engine)}
    with hold_maintenance_lock(paths, "backup"):
        migration = {"from": revision, "to": head_revision()}
        # The backup can take long; without this line a waiting operator sees nothing.
        print(json.dumps({"event": "migration-backup", **migration}), flush=True)
        logger.info("Backup before the migration started", extra=migration)
        try:
            created = backups.create_backup(
                engine, paths, backups.backup_directory(paths, configuration.backup_directory), "full",
                origin="pre-migration", free_space_reserve=configuration.free_space_reserve,
            )
        except (backups.BackupError, OSError) as error:
            raise backups.BackupError(
                f"The backup before the database upgrade failed, so nothing was upgraded: {error}"
            ) from error
        try:
            state = prepare_database(engine)
        except BaseException:
            _remove_unused_backup(engine, revision, created)
            raise
    return {"database": state, "backup": created.path.name}


def _release_backup_references(engine: Engine, paths: ServerPaths) -> None:
    """Drop references a crashed backup left, unless a backup is running now (it drops them itself)."""
    try:
        with hold_maintenance_lock(paths, "backup"):
            backups.release_references(engine)
    except MaintenanceBusy:
        logger.info("Backup running; its references are kept")


def parser_for(profile: Profile) -> argparse.ArgumentParser:
    """The command line: server options, optionally followed by an operator command."""
    parser = argparse.ArgumentParser(
        prog=f"python -m inventory_server.{profile}",
        description=f"Run the {profile} server, or run an operator command on its database.",
    )
    parser.add_argument("--data-root", help="Application root (default: INVENTORY_DATA_DIR)")
    parser.add_argument("--host", help="Listening address (default: INVENTORY_HOST, else 127.0.0.1)")
    parser.add_argument("--port", type=int, help="Listening port (default: INVENTORY_PORT, else 8000; 0 selects a free port)")
    parser.add_argument("--log-level", help="DEBUG, INFO, WARNING, ERROR or CRITICAL (default: INVENTORY_LOG_LEVEL)")
    parser.add_argument("--tls-cert-file", help="TLS certificate chain, PEM (default: INVENTORY_TLS_CERT_FILE)")
    parser.add_argument("--tls-key-file", help="TLS private key, PEM, owner-only (default: INVENTORY_TLS_KEY_FILE)")
    parser.add_argument(
        "--free-space-reserve", type=int,
        help="Bytes uploads leave free for the originals (default: INVENTORY_FREE_SPACE_RESERVE, else 1 GiB)",
    )
    parser.add_argument(
        "--max-transfers", type=int, help="Uploads and downloads running at once (default: INVENTORY_MAX_TRANSFERS, else 16)",
    )
    parser.add_argument(
        "--feed-retention-days", type=int,
        help="Days sync feed entries are kept at most (default: INVENTORY_FEED_RETENTION_DAYS, else 90; at least 1)",
    )
    parser.add_argument(
        "--backup-directory", help="Directory of server backups (default: INVENTORY_BACKUP_DIRECTORY, else <root>/backups)",
    )
    # After a command name the root options may follow again; SUPPRESS keeps a value given before it.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-root", default=argparse.SUPPRESS, help="Application root (default: INVENTORY_DATA_DIR)")
    common.add_argument(
        "--backup-directory", default=argparse.SUPPRESS,
        help="Directory of server backups (default: INVENTORY_BACKUP_DIRECTORY, else <root>/backups)",
    )
    commands.add_commands(parser, common)
    return parser


def run_command(args: argparse.Namespace) -> int:
    """Run an operator command; see ``commands`` for its exit codes."""
    try:
        if args.command == "backup" and args.action == "verify":
            commands.verify(args.file, sys.stdout)
            return 0
        configuration = load_configuration(args, os.environ)
        commands.run(args, configuration, sys.stdout)
    except (
        commands.Refused, commands.AccountError, backups.BackupError, restores.RestoreError, OSError, ValueError,
        sqlite3.Error,
    ) as error:
        return commands.report(error)
    except SQLAlchemyError as error:
        return commands.report(commands.Refused(database_failure(error)))
    return 0


def main(profile: Profile, argv: Sequence[str] | None = None) -> int:
    """Start the ``profile`` server and serve until shutdown, or run the operator command given.

    Returns:
        0 after an orderly stop, 1 if configuration, root, lock or listener make startup impossible;
        for a command 0, 1 (refused) or 2 (usage).
    """
    args = parser_for(profile).parse_args(argv)
    if args.command is not None:
        return run_command(args)
    logged = False
    try:
        configuration = load_configuration(args, os.environ)
        check_exposure(configuration)
        check_tls_files(configuration)
        paths = ServerPaths(configuration.root)
        check_root(paths)
        create_directories(paths)
        configure_logging(paths.logs, configuration.log_level)
        logged = True
        with hold_root_lock(paths):
            if restores.recover_at_start(paths):
                logger.warning("Interrupted restore completed")
            engine = create_database_engine(paths, configuration.database_url)
            try:
                preparation = prepare(engine, paths, configuration)
                logger.info("Database prepared", extra=preparation)
                files = FileStore(engine, paths, configuration.free_space_reserve)
                files.recover()
                _release_backup_references(engine, paths)
                files.cleanup()
                sync_compaction.compact(engine, configuration.feed_retention_days)
                replacements = Replacements(
                    engine, paths, backups.backup_directory(paths, configuration.backup_directory),
                    configuration.free_space_reserve,
                )
                replacements.recover()
                stop_cleanup = threading.Event()
                threading.Thread(
                    target=files.maintain, args=(stop_cleanup,), name="file-cleanup", daemon=True,
                ).start()
                threading.Thread(
                    target=sync_compaction.maintain, args=(engine, configuration.feed_retention_days, stop_cleanup),
                    name="feed-compaction", daemon=True,
                ).start()
                threading.Thread(
                    target=schedule.maintain, args=(engine, paths, configuration, stop_cleanup),
                    name="backup-schedule", daemon=True,
                ).start()
                threading.Thread(
                    target=replacements.maintain, args=(stop_cleanup,), name="replacement-expiry", daemon=True,
                ).start()
                access = Access(engine, files, TransferSlots(configuration.max_transfers), replacements)
                app = create_app(
                    profile, readiness_checks(paths, engine), access, configuration.trusted_proxies,
                    configuration.behind_proxy,
                )
                tls = {"ssl_certfile": configuration.tls_cert_file, "ssl_keyfile": configuration.tls_key_file} if configuration.tls else {}
                family = socket.AF_INET6 if ":" in configuration.host else socket.AF_INET
                with closing(socket.create_server((configuration.host, configuration.port), family=family)) as listener:
                    # Forwarded headers are handled by the application, only from trusted proxies.
                    config = uvicorn.Config(
                        app, port=listener.getsockname()[1], proxy_headers=False, access_log=False, loop="asyncio",
                        http="h11", ws="none", log_config=None, **tls,
                    )
                    try:
                        ReadyServer(config, profile, preparation).run(sockets=[listener])
                    finally:
                        stop_cleanup.set()
            finally:
                engine.dispose()
    except (backups.BackupError, OSError, ValueError, sqlite3.Error) as error:
        return fail(logged, str(error))
    except SQLAlchemyError as error:
        return fail(logged, database_failure(error))
    return 0
