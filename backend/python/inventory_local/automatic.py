"""Automatic backups: ledger, publication recovery, retries and retention.

Port of ``backups/automatic-state.ts`` and ``createAutomaticBackups`` in
``automatic.ts``. The ledger ``config/.automatic-backups.json`` is shared with
the TypeScript backend. Only successful automatic creations satisfy a period,
and retention removes only automatic archives the ledger still matches.
"""

import asyncio
import os
import shutil
import stat
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from inventory_domain import json_values
from inventory_domain.automatic_backups import (
    AutomaticFailure, AutomaticIdentity, AutomaticRecord, AutomaticState, automatic_backup_due,
    empty_automatic_state, iso_time, parse_automatic_state,
)
from inventory_domain.backups import backup_filename, invalid_backup
from inventory_domain.errors import DomainError
from inventory_domain.identity import new_id

from .backups import BackupCatalog, CreatedBackup, sync_directory, verify_backup
from .exchange import create_private, finish, private_workspace
from .paths import LocalPaths
from .settings import Settings

STATE_FILE = ".automatic-backups.json"
STATE_LIMIT = 16 * 1024 * 1024
RETRY_DELAY = timedelta(minutes=5)
NO_FOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)


def schedule_unavailable() -> DomainError:
    return DomainError(
        "backup_schedule_unavailable", "Automatic backup status is unavailable. Existing state was preserved."
    )


def read_automatic_state(paths: LocalPaths) -> AutomaticState:
    """Load the bounded regular ledger without resetting damaged state.

    Returns:
        The recorded attempts and managed archives, or empty state for a new installation.

    Raises:
        DomainError: ``backup_schedule_unavailable`` when existing state cannot be read or validated.
    """
    try:
        descriptor = os.open(paths.config_directory / STATE_FILE, os.O_RDONLY | NO_FOLLOW)
    except FileNotFoundError:
        return empty_automatic_state()
    except OSError as error:
        raise schedule_unavailable() from error
    try:
        with os.fdopen(descriptor, "rb") as file:
            details = os.fstat(file.fileno())
            if not stat.S_ISREG(details.st_mode) or details.st_size > STATE_LIMIT:
                raise schedule_unavailable()
            content = file.read(STATE_LIMIT + 1)
        if len(content) > STATE_LIMIT:
            raise schedule_unavailable()
        return parse_automatic_state(json_values.loads(content.decode("utf-8-sig")))
    except (OSError, ValueError) as error:
        raise schedule_unavailable() from error


def write_automatic_state(paths: LocalPaths, state: AutomaticState) -> None:
    """Validate and atomically replace the ledger, then flush its directory.

    Raises:
        InvalidDocument: The state does not match the ledger schema.
        ValueError: The state exceeds 16 MiB.
        OSError: Durable publication fails.
    """
    content = (json_values.dumps(parse_automatic_state(state)) + "\n").encode()
    if len(content) > STATE_LIMIT:
        raise ValueError("Automatic backup state exceeds its processing bound.")
    temporary = paths.config_directory / f".automatic-write-{uuid.uuid4()}.tmp"
    try:
        with create_private(temporary) as file:
            file.write(content)
            finish(file)
        os.replace(temporary, paths.config_directory / STATE_FILE)
        sync_directory(paths.config_directory)
    finally:
        temporary.unlink(missing_ok=True)


def _success(state: AutomaticState, identity: AutomaticIdentity, filename: str, completed_at: str) -> AutomaticState:
    """Record a published automatic archive as the newest success with retention still to run."""
    record: AutomaticRecord = {**identity, "filename": filename, "completed_at": completed_at}
    return {
        **state, "pending": None, "last_success": record,
        "archives": [record, *(entry for entry in state["archives"] if entry["id"] != record["id"])],
        "retention_pending": True, "last_failure": None,
    }


class AutomaticBackups:
    """Schedule status, policy updates and a coalescing check for one data root.

    ``tick`` and ``stop`` run on the event loop; ``read`` and ``update`` block
    and belong on a worker thread. Creation and retention run under
    ``exclusive``, which returns ``False`` when another storage operation runs.
    """

    def __init__(
        self, paths: LocalPaths, catalog: BackupCatalog, settings: Settings,
        exclusive: Callable[[Callable[[], Awaitable[None]]], Awaitable[bool]],
        create: Callable[[AutomaticIdentity], CreatedBackup],
        on_error: Callable[[BaseException], None],
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.paths = paths
        self.catalog = catalog
        self.settings = settings
        self._exclusive = exclusive
        self._create = create
        self._on_error = on_error
        self._now = now
        self._checking: asyncio.Task | None = None
        self._stopped = False
        self._running = False
        self._next_attempt: datetime | None = None
        self._failure: AutomaticFailure | None = None

    def _recover(self, state: AutomaticState) -> AutomaticState:
        """Adopt a verified pending publication, or clear an absent or mismatched one.

        Raises:
            DomainError: ``invalid_backup_archive`` after clearing a mismatched publication.
            OSError: The archive or the ledger cannot be reconciled.
        """
        identity = state["pending"]
        if identity is None:
            return state
        filename = backup_filename(identity["id"], identity["created_at"])
        path = self.paths.backups / filename
        workspace: Path | None = None
        try:
            try:
                details = path.lstat()
            except FileNotFoundError:
                cleared: AutomaticState = {**state, "pending": None}
                write_automatic_state(self.paths, cleared)
                return cleared
            if not stat.S_ISREG(details.st_mode):
                raise invalid_backup("The pending automatic backup is not a regular archive.")
            workspace = private_workspace(self.paths.temp, "automatic-check")
            manifest = verify_backup(path, workspace)
            if (manifest["kind"], manifest["id"], manifest["created_at"]) != (
                "automatic", identity["id"], identity["created_at"]
            ):
                raise invalid_backup("The pending automatic backup has inconsistent metadata.")
            sync_directory(self.paths.backups)
            recovered = _success(state, identity, filename, iso_time(self._now()))
            write_automatic_state(self.paths, recovered)
            return recovered
        except DomainError as error:
            if error.code == "invalid_backup_archive":
                write_automatic_state(self.paths, {**state, "pending": None})
            raise
        finally:
            if workspace is not None:
                shutil.rmtree(workspace, ignore_errors=True)

    def _prune(self, state: AutomaticState, retention: int) -> AutomaticState:
        """Delete excess tracked automatic archives whose metadata still matches the ledger.

        Raises:
            ExceptionGroup: An archive is in use, unreadable, replaced or cannot be removed;
                the ledger keeps ``retention_pending`` for a later retry.
        """
        listed = {entry["filename"]: entry for entry in self.catalog.list()}
        absent: set[str] = set()
        matching: list[AutomaticRecord] = []
        errors: list[Exception] = []
        for record in state["archives"]:
            entry = listed.get(record["filename"])
            if entry is None:
                try:
                    (self.paths.backups / record["filename"]).lstat()
                    errors.append(RuntimeError("A tracked automatic archive is not a regular file."))
                except FileNotFoundError:
                    absent.add(record["id"])
                except OSError as error:
                    errors.append(error)
            elif (metadata := entry["metadata"]) is not None and (
                metadata["kind"], metadata["id"], metadata["created_at"]
            ) == ("automatic", record["id"], record["created_at"]):
                matching.append(record)
            else:
                errors.append(RuntimeError("A tracked automatic archive has unreadable or changed metadata."))
        for record in matching[retention:]:
            try:
                self.catalog.remove(record["filename"])
                absent.add(record["id"])
            except DomainError as error:
                if error.code == "backup_not_found":
                    absent.add(record["id"])
                else:
                    errors.append(error)
            except Exception as error:
                errors.append(error)
        updated: AutomaticState = {
            **state,
            "archives": [entry for entry in state["archives"] if entry["id"] not in absent],
            "retention_pending": bool(errors),
            "last_failure": {"at": iso_time(self._now()), "stage": "retention"} if errors else None,
        }
        sync_directory(self.paths.backups)
        write_automatic_state(self.paths, updated)
        if errors:
            raise ExceptionGroup("Automatic backup retention will be retried.", errors)
        return updated

    def _work(self) -> None:
        """Create a due backup and apply retention; failures are recorded and retried later."""
        if self._stopped:
            return
        stage = "backup"
        try:
            current = self.settings.read_backup_policy()["policy"]
            if current["frequency"] == "disabled":
                return
            self._running = True
            state = self._recover(read_automatic_state(self.paths))
            if automatic_backup_due(current, state, self._now()):
                identity: AutomaticIdentity = {"id": new_id(), "created_at": iso_time(self._now())}
                write_automatic_state(self.paths, {**state, "pending": identity})
                artifact = self._create(identity)
                filename = backup_filename(identity["id"], identity["created_at"])
                if (artifact["id"], artifact["created_at"], artifact["filename"], artifact["kind"]) != (
                    identity["id"], identity["created_at"], filename, "automatic"
                ):
                    raise RuntimeError("Automatic backup publication identity changed.")
                state = _success(state, identity, filename, iso_time(self._now()))
                write_automatic_state(self.paths, state)
            stage = "retention"
            if state["retention_pending"]:
                self._prune(state, current["retention"])
            self._failure = None
            self._next_attempt = None
        except Exception as error:
            failure: AutomaticFailure = {"at": iso_time(self._now()), "stage": stage}  # type: ignore[typeddict-item]
            self._failure = failure
            self._next_attempt = self._now() + RETRY_DELAY
            try:
                write_automatic_state(self.paths, {**read_automatic_state(self.paths), "last_failure": failure})
            except Exception as state_error:
                self._on_error(state_error)
            self._on_error(error)
        finally:
            self._running = False

    def _due(self) -> bool:
        """Cheap pre-check outside the barrier, so idle periods never pause requests."""
        time = self._now()
        if self._next_attempt is not None and time < self._next_attempt - RETRY_DELAY:
            # The clock went back; do not wait for a retry time that may lie far ahead.
            self._next_attempt = None
        if self._stopped or (self._next_attempt is not None and time < self._next_attempt):
            return False
        policy = self.settings.read_backup_policy()["policy"]
        if policy["frequency"] == "disabled":
            return False
        snapshot = read_automatic_state(self.paths)
        return bool(snapshot["pending"]) or snapshot["retention_pending"] or automatic_backup_due(
            policy, snapshot, self._now()
        )

    async def _check(self) -> None:
        try:
            if not await asyncio.to_thread(self._due):
                return

            async def work() -> None:
                await asyncio.to_thread(self._work)

            await self._exclusive(work)
        except Exception as error:
            self._failure = {"at": iso_time(self._now()), "stage": "backup"}
            self._next_attempt = self._now() + RETRY_DELAY
            self._on_error(error)

    def read(self) -> dict:
        """Return the policy with its settings revision and the operational status.

        Raises:
            DomainError: ``application_settings_unavailable`` or ``backup_schedule_unavailable``.
        """
        policy = self.settings.read_backup_policy()
        state = read_automatic_state(self.paths)
        next_attempt = self._next_attempt
        return {
            **policy,
            "running": self._running,
            "last_success": state["last_success"],
            "last_failure": self._failure or state["last_failure"],
            "retention_pending": state["retention_pending"],
            "next_retry_at": iso_time(next_attempt)
            if policy["policy"]["frequency"] != "disabled" and next_attempt is not None else None,
        }

    def update(self, body: object) -> dict:
        """Save an edited schedule at the expected settings revision and return the new status.

        Raises:
            InputError: Invalid input.
            DomainError: Stale revision or unavailable settings or status.
            OSError: The settings document cannot be written.
        """
        self.settings.update_backup_policy(body)
        self._next_attempt = None
        return self.read()

    def tick(self) -> asyncio.Future[None]:
        """Start a check, or join the one already running; the result never raises.

        The returned future is shielded, so cancelling a waiter leaves the check running.
        """
        if self._stopped:
            done = asyncio.get_running_loop().create_future()
            done.set_result(None)
            return done
        if self._checking is None:
            checking = self._checking = asyncio.ensure_future(self._check())

            def clear(_task: asyncio.Task) -> None:
                if self._checking is checking:
                    self._checking = None

            checking.add_done_callback(clear)
        return asyncio.shield(self._checking)

    async def stop(self) -> None:
        """Accept no further checks and join the accepted one."""
        self._stopped = True
        if self._checking is not None:
            await asyncio.shield(self._checking)
