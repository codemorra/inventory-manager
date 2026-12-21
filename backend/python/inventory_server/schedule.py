"""Scheduled full backups run by the server process: settings, due time, run record and retention.

The settings live in the database (``backup_schedule``, one row; none means disabled with defaults), so
the operator changes them with ``backup schedule …`` while the server runs and a restore keeps them.
Daily and weekly slots use the OS local time zone like Local's automatic backups (no tz database is
shipped); ``hours`` repeats every N hours after the last success. A slot is due while no scheduled
backup succeeded since it began; a slot missed while the server was down therefore runs once at the
next start. After a failure the run is retried ``RETRY_DELAY`` later, not at once.

Retention runs only after a successful run and only on scheduled full backups of this server in the
schedule's directory: manual and pre-restore backups, other servers' archives and damaged files are
never pruned, and the newest successful backup always stays.
"""

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta, tzinfo
from pathlib import Path

from sqlalchemy import Connection, Engine, select

from . import backups
from .configuration import ServerConfiguration
from .database import write_connection
from .files import _upsert
from .root import MaintenanceBusy, ServerPaths, hold_maintenance_lock
from .schema import backup_schedule, server_identity

logger = logging.getLogger("inventory_server.schedule")

FREQUENCIES = ("daily", "weekly", "hours")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
RETRY_DELAY = timedelta(minutes=30)
CHECK_INTERVAL_SECONDS = 60
ERROR_LIMIT = 1000


@dataclass(frozen=True, slots=True)
class Schedule:
    """Settings and the record of the last run (times are UTC ISO-8601 text)."""

    enabled: bool = False
    frequency: str = "daily"
    hours: int | None = None
    time_of_day: str = "03:00"
    weekday: int | None = None
    directory: str | None = None
    max_count: int | None = None
    max_age_days: int | None = None
    last_run_at: str | None = None
    last_result: str | None = None
    last_error: str | None = None
    last_success_at: str | None = None
    last_backup: str | None = None


SETTINGS = ("enabled", "frequency", "hours", "time_of_day", "weekday", "directory", "max_count", "max_age_days")


def _text(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def check(schedule: Schedule) -> Schedule:
    """Validate the settings.

    Raises:
        ValueError: With the violated rule.
    """
    if schedule.frequency not in FREQUENCIES:
        raise ValueError("The interval is daily, weekly or hours.")
    if schedule.frequency == "hours" and not (schedule.hours and 1 <= schedule.hours <= 168):
        raise ValueError("An interval in hours needs --hours from 1 to 168.")
    if schedule.frequency == "weekly" and schedule.weekday is None:
        raise ValueError("A weekly interval needs --weekday.")
    try:
        parsed = time.fromisoformat(schedule.time_of_day)
    except ValueError:
        raise ValueError("The time of day is HH:MM.") from None
    if len(schedule.time_of_day) != 5 or parsed.second or parsed.tzinfo:
        raise ValueError("The time of day is HH:MM.")
    if schedule.weekday is not None and not 0 <= schedule.weekday <= 6:
        raise ValueError("The weekday is mon to sun.")
    if schedule.directory is not None and not Path(schedule.directory).is_absolute():
        raise ValueError("The backup directory must be an absolute path.")
    for name in ("max_count", "max_age_days"):
        if getattr(schedule, name) is not None and getattr(schedule, name) < 1:
            raise ValueError(f"{name} is at least 1 (or not set).")
    return schedule


def read(connection: Connection) -> Schedule:
    row = connection.execute(select(backup_schedule)).one_or_none()
    if row is None:
        return Schedule()
    values = {name: getattr(row, name) for name in Schedule.__slots__}
    return Schedule(**{**values, "enabled": bool(row.enabled)})


def load(engine: Engine) -> Schedule:
    with engine.connect() as connection:
        return read(connection)


def _store(connection: Connection, schedule: Schedule, now: datetime) -> None:
    values = {name: getattr(schedule, name) for name in Schedule.__slots__}
    values.update(singleton=1, enabled=int(schedule.enabled), updated_at=_text(now))
    statement = _upsert(connection, backup_schedule).values(**values)
    connection.execute(statement.on_conflict_do_update(
        index_elements=["singleton"], set_={key: value for key, value in values.items() if key != "singleton"},
    ))


def update_settings(engine: Engine, now: datetime | None = None, **changes: object) -> Schedule:
    """Change settings (``enabled``, ``frequency``, ``hours``, ``time_of_day``, ``weekday``, ``directory``,
    ``max_count``, ``max_age_days``); the record of the last run stays.

    Raises:
        ValueError: The resulting settings are invalid; nothing is stored.
    """
    unknown = set(changes) - set(SETTINGS)
    if unknown:
        raise ValueError(f"Unknown schedule settings: {', '.join(sorted(unknown))}.")
    with write_connection(engine) as connection, connection.begin():
        schedule = check(replace(read(connection), **changes))
        _store(connection, schedule, now or datetime.now(UTC))
    return schedule


def _slots(now: datetime, schedule: Schedule, zone: tzinfo | None) -> tuple[datetime, datetime]:
    """The starts of the daily or weekly slot that contains ``now`` and of the next one.

    Slots start at the local time of day on local dates, so a DST change moves them with the clock.
    """
    at = time.fromisoformat(schedule.time_of_day)
    period = timedelta(days=7 if schedule.frequency == "weekly" else 1)

    def moment(day) -> datetime:
        naive = datetime.combine(day, at)
        return naive.replace(tzinfo=zone) if zone is not None else naive.astimezone()

    local = now.astimezone(zone)
    day = local.date()
    if schedule.frequency == "weekly":
        day -= timedelta(days=(local.weekday() - schedule.weekday) % 7)
    if moment(day) > now:
        day -= period
    return moment(day), moment(day + period)


def next_due(schedule: Schedule, now: datetime, zone: tzinfo | None = None) -> datetime | None:
    """When the next scheduled run is due (``now`` or earlier if it is due already); ``None`` if disabled.

    Args:
        zone: The time zone of daily and weekly slots; ``None`` is the OS local time zone.
    """
    if not schedule.enabled:
        return None
    success, attempt = _parse(schedule.last_success_at), _parse(schedule.last_run_at)
    if schedule.frequency == "hours":
        due = now if success is None else success + timedelta(hours=schedule.hours)
    else:
        slot, following = _slots(now, schedule, zone)
        due = following if success is not None and success >= slot else slot
    if schedule.last_result == "failure" and attempt is not None and attempt + RETRY_DELAY > due:
        due = attempt + RETRY_DELAY
    return due


def _record(engine: Engine, now: datetime, error: str | None, created: Path | None) -> None:
    with write_connection(engine) as connection, connection.begin():
        schedule = read(connection)
        if error is None:
            schedule = replace(schedule, last_run_at=_text(now), last_result="success", last_error=None,
                               last_success_at=_text(now), last_backup=created.name)
        else:
            schedule = replace(schedule, last_run_at=_text(now), last_result="failure", last_error=error[:ERROR_LIMIT])
        _store(connection, schedule, now)


def directory_of(schedule: Schedule, paths: ServerPaths, configuration: ServerConfiguration) -> Path:
    if schedule.directory is not None:
        return Path(schedule.directory)
    return backups.backup_directory(paths, configuration.backup_directory)


def prune(directory: Path, server_id: str, keep: Path, schedule: Schedule, now: datetime) -> list[Path]:
    """Delete scheduled full backups of this server beyond ``max_count`` or older than ``max_age_days``.

    ``keep`` (the backup just created) always stays, so the last successful backup is never removed.

    Returns:
        The removed files.
    """
    if schedule.max_count is None and schedule.max_age_days is None:
        return []
    candidates = sorted(
        (item for item in backups.list_backups(directory)
         if item.manifest is not None and item.manifest["origin"] == "scheduled" and item.manifest["kind"] == "full"
         and item.manifest["server_id"] == server_id and item.path != keep),
        key=lambda item: item.manifest["created_at"], reverse=True,
    )
    removed = []
    cutoff = now - timedelta(days=schedule.max_age_days) if schedule.max_age_days is not None else None
    for index, item in enumerate(candidates):
        # ``keep`` counts as the first of max_count.
        too_many = schedule.max_count is not None and index + 1 >= schedule.max_count
        too_old = cutoff is not None and datetime.fromisoformat(item.manifest["created_at"]) < cutoff
        if too_many or too_old:
            try:
                item.path.unlink()
                removed.append(item.path)
            except OSError:
                logger.exception("Scheduled backup not pruned", extra={"backup": item.path.name})
    if removed:
        logger.info("Scheduled backups pruned", extra={"backups": [path.name for path in removed]})
    return removed


def run_due(
    engine: Engine, paths: ServerPaths, configuration: ServerConfiguration, now: datetime | None = None,
    zone: tzinfo | None = None,
) -> str | None:
    """Run the scheduled full backup if it is due, record its result and prune after a success.

    Returns:
        ``success``, ``failure``, ``busy`` (another backup or a restore holds the maintenance lock;
        retried at the next check) or ``None`` when nothing was due.
    """
    now = now or datetime.now(UTC)
    schedule = load(engine)
    due = next_due(schedule, now, zone)
    if due is None or due > now:
        return None
    directory = directory_of(schedule, paths, configuration)
    try:
        with hold_maintenance_lock(paths, "backup"):
            try:
                created = backups.create_backup(
                    engine, paths, directory, "full", origin="scheduled",
                    free_space_reserve=configuration.free_space_reserve,
                )
            except Exception as error:
                # The first line only: a database error goes on with its statement.
                cause = getattr(error, "orig", None) or error
                message = f"{type(cause).__name__}: {(str(cause).splitlines() or [''])[0]}"
                logger.error("Scheduled backup failed", extra={"error": message})
                _record(engine, now, message, None)
                return "failure"
            _record(engine, now, None, created.path)
            with engine.connect() as connection:
                server_id = connection.execute(select(server_identity.c.id)).scalar_one()
            prune(directory, server_id, created.path, load(engine), now)
            return "success"
    except MaintenanceBusy:
        return "busy"


def maintain(
    engine: Engine, paths: ServerPaths, configuration: ServerConfiguration, stop: threading.Event,
    interval: float = CHECK_INTERVAL_SECONDS, clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Check the schedule at once (a slot missed while the server was down runs now), then every
    ``interval`` seconds until ``stop`` is set; a failed check is logged and retried."""
    while True:
        try:
            run_due(engine, paths, configuration, clock())
        except Exception:
            logger.exception("Backup schedule check failed")
        if stop.wait(interval):
            return
