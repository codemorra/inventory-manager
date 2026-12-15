"""The shared ``config/settings.json`` document, ported from ``settings/service.ts``.

Reads never fall back over a damaged document, and every change is checked
against the document revision and written atomically. The format is shared
with the TypeScript backend.
"""

import os
import stat
import threading
import uuid
from pathlib import Path

from inventory_domain import json_values
from inventory_domain.errors import DomainError
from inventory_domain.json_values import MAX_SAFE_INTEGER
from inventory_domain.settings import (
    BackupPolicy, SettingsDocument, default_backup_policy, parse_backup_policy_update, parse_settings_document,
)

from .exchange import create_private, finish

SETTINGS_LIMIT = 64 * 1024
NO_FOLLOW = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
# One lock per document across independently created services, like the TypeScript queue.
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def initialize_settings(path: Path) -> None:
    """Create the configuration directory and a minimal document only when it is absent.

    Raises:
        OSError: The directory or document cannot be created.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        file = create_private(path)
    except FileExistsError:
        return
    with file:
        file.write((json_values.dumps_indented({"version": 1}) + "\n").encode())
        finish(file)


def unavailable() -> DomainError:
    return DomainError(
        "application_settings_unavailable",
        "The application settings file is unavailable, invalid or uses an unsupported version. "
        "Existing contents were preserved.",
    )


class Settings:
    """Revision-checked access to one settings document. Thread-safe."""

    def __init__(self, path: Path):
        if not path.is_absolute():
            raise ValueError("Settings path must be absolute.")
        self.path = Path(os.path.abspath(path))
        with _locks_guard:
            self._lock = _locks.setdefault(str(self.path), threading.Lock())

    def _read(self) -> SettingsDocument:
        try:
            descriptor = os.open(self.path, os.O_RDONLY | NO_FOLLOW)
            with os.fdopen(descriptor, "rb") as file:
                details = os.fstat(file.fileno())
                if not stat.S_ISREG(details.st_mode) or details.st_size > SETTINGS_LIMIT:
                    raise unavailable()
                content = file.read(SETTINGS_LIMIT + 1)
            if len(content) > SETTINGS_LIMIT:
                raise unavailable()
            # ``TextDecoder`` with ``fatal`` rejects invalid UTF-8 and drops one leading BOM.
            return parse_settings_document(json_values.loads(content.decode("utf-8-sig")))
        except DomainError:
            raise
        except (OSError, ValueError) as error:
            raise unavailable() from error

    def _write(self, document: SettingsDocument) -> None:
        temporary = self.path.parent / f".settings-{uuid.uuid4()}.tmp"
        try:
            with create_private(temporary) as file:
                file.write((json_values.dumps_indented(document) + "\n").encode())
                finish(file)
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _next_revision(document: SettingsDocument) -> int:
        if document["revision"] >= MAX_SAFE_INTEGER:
            raise DomainError("application_settings_conflict", "The settings revision is exhausted.")
        return document["revision"] + 1

    def read(self) -> SettingsDocument:
        """Read the validated document with its defaults filled in.

        Raises:
            DomainError: ``application_settings_unavailable``.
        """
        with self._lock:
            return self._read()

    def read_backup_policy(self) -> dict:
        """Return ``{revision, policy}``; an absent policy is the disabled default.

        Raises:
            DomainError: ``application_settings_unavailable``.
        """
        document = self.read()
        return {"revision": document["revision"], "policy": document.get("backups", default_backup_policy())}

    def update_backup_policy(self, body: object) -> dict[str, int | BackupPolicy]:
        """Save a complete policy at the expected revision, keeping preferences and storage locations.

        Raises:
            InputError: Invalid input.
            DomainError: ``application_settings_conflict`` for a stale or exhausted revision,
                ``application_settings_unavailable`` for a damaged document.
            OSError: The document cannot be written.
        """
        data = parse_backup_policy_update(body)
        with self._lock:
            current = self._read()
            if current["revision"] != data["expected_revision"]:
                raise DomainError(
                    "application_settings_conflict", "The settings have changed. Reload before saving again."
                )
            document: SettingsDocument = {**current, "revision": self._next_revision(current), "backups": data["policy"]}
            self._write(document)
            return {"revision": document["revision"], "policy": data["policy"]}
