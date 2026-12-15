"""Automatic backup ledger and calendar eligibility.

Port of the schemas of ``backups/automatic-state.ts`` and of
``automaticBackupPeriod``/``automaticBackupDue`` in ``automatic.ts``. Periods
are local calendar days or Monday-based local weeks of the operating system
time zone, never elapsed hours.
"""

import re
from datetime import UTC, datetime, timedelta
from typing import Literal, TypedDict

from .backups import ISO_DATETIME, UUID, InvalidDocument, backup_filename
from .settings import BackupPolicy

STATE_ARCHIVE_LIMIT = 50_000
# ``new Date(value).toISOString() === value``: exactly millisecond precision.
CANONICAL_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", re.ASCII)


class AutomaticIdentity(TypedDict):
    id: str
    created_at: str


class AutomaticRecord(TypedDict):
    id: str
    created_at: str
    filename: str
    completed_at: str


class AutomaticFailure(TypedDict):
    at: str
    stage: Literal["backup", "retention"]


class AutomaticState(TypedDict):
    version: Literal[1]
    pending: AutomaticIdentity | None
    last_success: AutomaticRecord | None
    archives: list[AutomaticRecord]
    retention_pending: bool
    last_failure: AutomaticFailure | None


def empty_automatic_state() -> AutomaticState:
    """Return a fresh ledger with no successful or pending automatic backups."""
    return {
        "version": 1, "pending": None, "last_success": None, "archives": [],
        "retention_pending": False, "last_failure": None,
    }


def iso_time(instant: datetime) -> str:
    """Format an aware instant like ``Date.toISOString``."""
    return instant.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _object(value: object, keys: tuple[str, ...]) -> dict:
    if not isinstance(value, dict) or value.keys() != set(keys):
        raise InvalidDocument("Unexpected or missing document members.")
    return value


def _time(value: object, canonical: bool = False) -> str:
    if not isinstance(value, str) or not ISO_DATETIME.fullmatch(value) or (
        canonical and not CANONICAL_TIME.fullmatch(value)
    ):
        raise InvalidDocument("Invalid document time.")
    return value


def _identity_values(data: dict) -> AutomaticIdentity:
    if not isinstance(data["id"], str) or not UUID.fullmatch(data["id"]):
        raise InvalidDocument("Invalid automatic backup identity.")
    return {"id": data["id"], "created_at": _time(data["created_at"], canonical=True)}


def _record(value: object) -> AutomaticRecord:
    data = _object(value, ("id", "created_at", "filename", "completed_at"))
    identity = _identity_values(data)
    if data["filename"] != backup_filename(identity["id"], identity["created_at"]):
        raise InvalidDocument("Automatic backup filename does not match its identity.")
    return {**identity, "filename": data["filename"], "completed_at": _time(data["completed_at"])}


def parse_automatic_state(value: object) -> AutomaticState:
    """Validate ``config/.automatic-backups.json`` like ``stateSchema``.

    Raises:
        InvalidDocument: The ledger does not match the schema or repeats an archive identity.
    """
    data = _object(value, ("version", "pending", "last_success", "archives", "retention_pending", "last_failure"))
    if isinstance(data["version"], bool) or data["version"] != 1:
        raise InvalidDocument("Unsupported automatic backup state version.")
    archives = data["archives"]
    if not isinstance(archives, list) or len(archives) > STATE_ARCHIVE_LIMIT:
        raise InvalidDocument("Invalid automatic backup archive list.")
    failure = data["last_failure"]
    if failure is not None:
        failure = _object(failure, ("at", "stage"))
        if failure["stage"] not in ("backup", "retention"):
            raise InvalidDocument("Invalid automatic backup failure stage.")
        failure = {"at": _time(failure["at"]), "stage": failure["stage"]}
    if not isinstance(data["retention_pending"], bool):
        raise InvalidDocument("Invalid retention marker.")
    state: AutomaticState = {
        "version": 1,
        "pending": None if data["pending"] is None else _identity_values(
            _object(data["pending"], ("id", "created_at"))
        ),
        "last_success": None if data["last_success"] is None else _record(data["last_success"]),
        "archives": [_record(entry) for entry in archives],
        "retention_pending": data["retention_pending"],
        "last_failure": failure,
    }
    if len({entry["id"] for entry in state["archives"]}) != len(state["archives"]):
        raise InvalidDocument("Automatic backup identities must be unique.")
    return state


def automatic_backup_period(instant: datetime, frequency: Literal["daily", "weekly"]) -> str:
    """Return the local day, or the Monday starting the local week, of an aware instant as YYYY-MM-DD.

    The operating system time zone applies, as for JavaScript ``Date`` getters.
    """
    day = instant.astimezone().date()
    if frequency == "weekly":
        day -= timedelta(days=day.weekday())
    return f"{day.year:04d}-{day.month:02d}-{day.day:02d}"


def automatic_backup_due(policy: BackupPolicy, state: AutomaticState, now: datetime) -> bool:
    """Tell whether the current period still lacks a successful automatic backup.

    Only successful automatic creations recorded in the ledger count; manual
    and pre-restore backups never satisfy a period.
    """
    if policy["frequency"] == "disabled":
        return False
    frequency = policy["frequency"]
    current = automatic_backup_period(now, frequency)
    records = [*([state["last_success"]] if state["last_success"] else []), *state["archives"]]
    return not any(
        automatic_backup_period(datetime.fromisoformat(record["created_at"]), frequency) == current
        for record in records
    )
