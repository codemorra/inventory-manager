"""The versioned settings document and the automatic backup policy.

Port of ``settings/validation.ts`` and ``storage-paths.ts``. Parsed documents
keep the key order of their Zod schemas, so a rewritten document serializes to
the same JSON as the TypeScript backend.
"""

import os
import re
from typing import Literal, NotRequired, TypedDict

from .backups import UUID, InvalidDocument
from .errors import InputError, Issue
from .json_values import MAX_SAFE_INTEGER, JSONValue
from .validation import Issues, Location, enum_value, integer_value, strict_object, type_issue

BACKUP_FREQUENCIES = ("disabled", "daily", "weekly")
PREFERENCE_CHOICES: dict[str, tuple[str, ...]] = {
    "language": ("system", "de", "en"),
    "theme": ("system", "light", "dark"),
    "accent": ("turquoise", "cyan", "blue", "purple", "orange", "green", "slate"),
    "attachmentWarnings": ("show", "hide"),
}
# Read-time normalization of the previous accent name and retired accents.
LEGACY_ACCENTS = {"brand": "turquoise", "rose": "turquoise", "teal": "turquoise"}
WINDOWS_ABSOLUTE = re.compile(r"[\\/]|[a-zA-Z]:[\\/]")

type BackupFrequency = Literal["disabled", "daily", "weekly"]


class BackupPolicy(TypedDict):
    frequency: BackupFrequency
    retention: int


class BackupPolicyUpdate(TypedDict):
    expected_revision: int
    policy: BackupPolicy


class SettingsDocument(TypedDict):
    version: Literal[1]
    revision: int
    preferences: dict[str, str]
    storage: NotRequired[dict[str, JSONValue]]
    backups: NotRequired[BackupPolicy]


class PreferencesUpdate(TypedDict):
    expected_revision: int
    preferences: dict[str, str]


class StorageChange(TypedDict):
    expected_revision: int
    dataDirectory: str
    backupsDirectory: str


def default_backup_policy() -> BackupPolicy:
    return {"frequency": "disabled", "retention": 10}


def default_preferences() -> dict[str, str]:
    return {"language": "system", "theme": "system", "accent": "turquoise", "attachmentWarnings": "show"}


def _revision_input(value: object, location: Location) -> int:
    return integer_value(value, 0, MAX_SAFE_INTEGER, location, coerce=False)


def _preferences(value: object, location: Location) -> dict[str, str]:
    issues = Issues()
    parsed = issues.check(lambda: strict_object(value, {
        key: lambda entry, at, choices=choices: enum_value(entry, choices, at)
        for key, choices in PREFERENCE_CHOICES.items()
    }, location, optional=tuple(PREFERENCE_CHOICES)))
    if not issues.aborted and not parsed:
        issues.items.append(Issue(location, "value_error", "At least one preference is required."))
    issues.raise_any(parsed)
    return parsed  # type: ignore[return-value]


def parse_preferences_update(body: object) -> PreferencesUpdate:
    """Validate a revision-checked appearance change like ``settingsUpdateSchema``.

    Raises:
        InputError: Invalid or unknown members, or no preference at all.
    """
    return strict_object(body, {"expected_revision": _revision_input, "preferences": _preferences})


def _directory_input(value: object, location: Location) -> str:
    """Validate ``directorySchema``; its length and path checks all report, as in Zod."""
    if not isinstance(value, str):
        raise InputError([type_issue(location, "string", value)])
    length = len(value.encode("utf-16-le")) // 2
    issues = []
    if length < 1:
        issues.append(Issue(location, "too_small", "Too small: expected string to have >=1 characters"))
    if length > 4096:
        issues.append(Issue(location, "too_big", "Too big: expected string to have <=4096 characters"))
    if not is_storage_directory(value):
        issues.append(Issue(location, "value_error", "An absolute storage directory is required."))
    if issues:
        raise InputError(issues, value)
    return value


def parse_storage_change(body: object) -> StorageChange:
    """Validate a revision-checked relocation request like the ``storage-relocation.ts`` input schema.

    Raises:
        InputError: Invalid or unknown members.
    """
    return strict_object(body, {
        "expected_revision": _revision_input, "dataDirectory": _directory_input, "backupsDirectory": _directory_input,
    })


def parse_storage_cancel(body: object) -> int:
    """Validate a relocation cancellation and return its expected revision.

    Raises:
        InputError: Invalid or unknown members.
    """
    return strict_object(body, {"expected_revision": _revision_input})["expected_revision"]


def _policy(value: object, location: Location) -> BackupPolicy:
    return strict_object(value, {
        "frequency": lambda entry, at: enum_value(entry, BACKUP_FREQUENCIES, at),
        "retention": lambda entry, at: integer_value(entry, 1, 1000, at, coerce=False),
    }, location)


def parse_backup_policy_update(body: object) -> BackupPolicyUpdate:
    """Validate a revision-checked schedule change like ``backupPolicyUpdateSchema``.

    Raises:
        InputError: Invalid or unknown members.
    """
    return strict_object(body, {
        "expected_revision": _revision_input,
        "policy": _policy,
    })


def is_storage_directory(value: str, windows: bool = os.name == "nt") -> bool:
    """Accept an absolute directory, or ``~``/``~/...`` below the home directory, like ``storagePath``."""
    if value == "~" or value.startswith("~/"):
        return "\0" not in value
    absolute = WINDOWS_ABSOLUTE.match(value) is not None if windows else value.startswith("/")
    return absolute and "\0" not in value


def _members(value: object, required: tuple[str, ...], optional: tuple[str, ...] = ()) -> dict:
    if not isinstance(value, dict) or not set(required) <= value.keys() <= {*required, *optional}:
        raise InvalidDocument("Unexpected or missing document members.")
    return value


def _choice(value: object, choices: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in choices:
        raise InvalidDocument("Invalid document value.")
    return value


def _directory(value: object) -> str:
    # ``z.string().min(1).max(4096)`` counts UTF-16 code units.
    if not isinstance(value, str) or not 1 <= len(value.encode("utf-16-le")) // 2 <= 4096 or not (
        is_storage_directory(value)
    ):
        raise InvalidDocument("Invalid storage directory.")
    return value


def _location_pair(value: object) -> dict[str, str]:
    data = _members(value, ("dataDirectory", "backupsDirectory"))
    return {"dataDirectory": _directory(data["dataDirectory"]), "backupsDirectory": _directory(data["backupsDirectory"])}


def _storage(value: object) -> dict[str, JSONValue]:
    data = _members(value, (), ("dataDirectory", "backupsDirectory", "relocation", "moveFailed"))
    storage: dict[str, JSONValue] = {}
    for key in ("dataDirectory", "backupsDirectory"):
        if key in data:
            storage[key] = _directory(data[key])
    if "relocation" in data:
        relocation = _members(data["relocation"], ("id", "phase", "source", "target"))
        if not isinstance(relocation["id"], str) or not UUID.fullmatch(relocation["id"]):
            raise InvalidDocument("Invalid relocation identity.")
        storage["relocation"] = {
            "id": relocation["id"],
            "phase": _choice(relocation["phase"], ("pending", "cleanup")),
            "source": _location_pair(relocation["source"]),
            "target": _location_pair(relocation["target"]),
        }
    if "moveFailed" in data:
        if not isinstance(data["moveFailed"], bool):
            raise InvalidDocument("Invalid relocation failure marker.")
        storage["moveFailed"] = data["moveFailed"]
    return storage


def _revision(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_SAFE_INTEGER:
        raise InvalidDocument("Invalid settings revision.")
    return value


def parse_settings_document(value: object) -> SettingsDocument:
    """Validate ``config/settings.json`` like ``settingsDocumentSchema``, filling its defaults.

    Raises:
        InvalidDocument: Unknown members, invalid values or an unsupported version.
    """
    data = _members(value, ("version",), ("revision", "preferences", "storage", "backups"))
    if isinstance(data["version"], bool) or data["version"] != 1:
        raise InvalidDocument("Unsupported settings version.")
    stored = _members(data.get("preferences", {}), (), tuple(PREFERENCE_CHOICES))
    preferences = {}
    for key, choices in PREFERENCE_CHOICES.items():
        if key in stored:
            entry = stored[key]
            if key == "accent" and isinstance(entry, str):
                entry = LEGACY_ACCENTS.get(entry, entry)
            preferences[key] = _choice(entry, choices)
    document: SettingsDocument = {
        "version": 1, "revision": _revision(data.get("revision", 0)), "preferences": preferences,
    }
    if "storage" in data:
        document["storage"] = _storage(data["storage"])
    if "backups" in data:
        backups = _members(data["backups"], ("frequency", "retention"))
        retention = backups["retention"]
        if isinstance(retention, bool) or not isinstance(retention, int) or not 1 <= retention <= 1000:
            raise InvalidDocument("Invalid backup retention.")
        document["backups"] = {
            "frequency": _choice(backups["frequency"], BACKUP_FREQUENCIES),  # type: ignore[typeddict-item]
            "retention": retention,
        }
    return document
