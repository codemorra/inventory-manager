"""Documents of the v1 data backup and its restore journal.

Port of ``backups/manifest.ts``, the receipt and journal schemas of
``restore-storage.ts`` and the backup naming of ``service.ts`` and
``catalog.ts``. Parsed documents keep the key order of their Zod schemas, so
they serialize to the same JSON as the TypeScript backend.
"""

import re
from typing import Literal, TypedDict

from .errors import DomainError
from .json_values import MAX_SAFE_INTEGER


# Zod 4 ``z.uuid()`` and ``z.iso.datetime()``; JavaScript ``\d`` is ASCII only.
UUID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}"
    r"|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff",
    re.ASCII,
)
ISO_DATETIME = re.compile(
    r"(?:(?:\d\d[2468][048]|\d\d[13579][26]|\d\d0[48]|[02468][048]00|[13579][26]00)-02-29"
    r"|\d{4}-(?:(?:0[13578]|1[02])-(?:0[1-9]|[12]\d|3[01])|(?:0[469]|11)-(?:0[1-9]|[12]\d|30)"
    r"|(?:02)-(?:0[1-9]|1\d|2[0-8])))"
    r"T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?Z",
    re.ASCII,
)
FILE_PATH = re.compile(r"inventory\.db|attachments/[0-9a-f-]{36}\.blob", re.ASCII)
DIGEST = re.compile(r"[a-f0-9]{64}", re.ASCII)
BACKUP_FILENAME = re.compile(
    r"backup-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-\d{3}Z-[0-9a-f-]{36}\.zip", re.ASCII
)
BACKUP_KINDS = ("manual", "automatic", "pre-restore")

type BackupKind = Literal["manual", "automatic", "pre-restore"]


class BackupFile(TypedDict):
    path: str
    byte_size: int
    sha256: str


class BackupManifest(TypedDict):
    format: Literal["inventory-manager-backup"]
    version: Literal[1]
    id: str
    created_at: str
    kind: BackupKind
    files: list[BackupFile]


class RestoreReceipt(TypedDict):
    id: str
    backup_id: str
    safety_backup: str
    completed_at: str


class RestoreJournal(TypedDict):
    version: Literal[1]
    phase: Literal["pending", "committed"]
    database: str
    attachments: str
    database_hash: str
    receipt: RestoreReceipt


class InvalidDocument(ValueError):
    """A stored or received document does not match its schema."""


def invalid_backup(message: str) -> DomainError:
    """Report a failed backup check without exposing private file system paths."""
    return DomainError("invalid_backup_archive", message)


def _object(value: object, keys: tuple[str, ...]) -> dict:
    if not isinstance(value, dict) or value.keys() != set(keys):
        raise InvalidDocument("Unexpected or missing document members.")
    return value


def _string(value: object, pattern: re.Pattern[str] | None = None) -> str:
    if not isinstance(value, str) or (pattern is not None and not pattern.fullmatch(value)):
        raise InvalidDocument("Invalid document string.")
    return value


def _size(value: object) -> int:
    # ``z.number().int()`` accepts integral doubles; ``json_values`` already collapses them.
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_SAFE_INTEGER:
        raise InvalidDocument("Invalid document size.")
    return value


def _one(value: object) -> Literal[1]:
    if isinstance(value, bool) or value != 1:
        raise InvalidDocument("Unsupported document version.")
    return 1


def _enum[T: str](value: object, choices: tuple[T, ...]) -> T:
    if value not in choices or not isinstance(value, str):
        raise InvalidDocument("Invalid document value.")
    return value


def parse_backup_manifest(value: object) -> BackupManifest:
    """Validate ``backup.json`` like ``backupManifestSchema``.

    Raises:
        InvalidDocument: Unknown members, invalid values, duplicate paths, a
            missing database or a combined size beyond the safe integer range.
    """
    data = _object(value, ("format", "version", "id", "created_at", "kind", "files"))
    if data["format"] != "inventory-manager-backup":
        raise InvalidDocument("Unsupported backup format.")
    if not isinstance(data["files"], list):
        raise InvalidDocument("Invalid backup file list.")
    files: list[BackupFile] = []
    for entry in data["files"]:
        file = _object(entry, ("path", "byte_size", "sha256"))
        files.append({
            "path": _string(file["path"], FILE_PATH),
            "byte_size": _size(file["byte_size"]),
            "sha256": _string(file["sha256"], DIGEST),
        })
    manifest: BackupManifest = {
        "format": "inventory-manager-backup",
        "version": _one(data["version"]),
        "id": _string(data["id"], UUID),
        "created_at": _string(data["created_at"], ISO_DATETIME),
        "kind": _enum(data["kind"], BACKUP_KINDS),
        "files": files,
    }
    paths = {file["path"] for file in files}
    if len(paths) != len(files) or "inventory.db" not in paths or sum(
        file["byte_size"] for file in files
    ) > MAX_SAFE_INTEGER:
        raise InvalidDocument("Backup files must be unique and include the database within a safe total size.")
    return manifest


def parse_restore_receipt(value: object) -> RestoreReceipt:
    """Validate a restore receipt like ``restoreReceiptSchema``.

    Raises:
        InvalidDocument: The receipt does not match the schema.
    """
    data = _object(value, ("id", "backup_id", "safety_backup", "completed_at"))
    return {
        "id": _string(data["id"], UUID),
        "backup_id": _string(data["backup_id"], UUID),
        "safety_backup": _string(data["safety_backup"]),
        "completed_at": _string(data["completed_at"], ISO_DATETIME),
    }


def parse_restore_journal(value: object) -> RestoreJournal:
    """Validate the restore journal like ``journalSchema``.

    Raises:
        InvalidDocument: The journal does not match the schema.
    """
    data = _object(value, ("version", "phase", "database", "attachments", "database_hash", "receipt"))
    return {
        "version": _one(data["version"]),
        "phase": _enum(data["phase"], ("pending", "committed")),
        "database": _string(data["database"]),
        "attachments": _string(data["attachments"]),
        "database_hash": _string(data["database_hash"], DIGEST),
        "receipt": parse_restore_receipt(data["receipt"]),
    }


def backup_filename(backup_id: str, created_at: str) -> str:
    """Derive the immutable archive name from the backup identity and UTC creation time."""
    return f"backup-{re.sub(r'[:.]', '-', created_at)}-{backup_id}.zip"


def is_backup_filename(filename: str) -> bool:
    """Accept only application-generated archive names, never paths."""
    return BACKUP_FILENAME.fullmatch(filename) is not None
