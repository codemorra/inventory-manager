"""Storage locations of one Local data root, mirroring ``AppConfig`` of the TypeScript backend.

Port of the path parts of ``config.ts``, ``storage-paths.ts`` and
``storage-layout.ts``. One ``LocalPaths`` instance is shared by the runtime's
services; a live storage relocation updates it in place.
"""

import os
from dataclasses import dataclass, fields
from pathlib import Path

from inventory_domain.settings import is_storage_directory


def storage_path(value: str) -> Path:
    """Resolve an absolute storage path, including a leading home-directory shorthand.

    Raises:
        ValueError: The path is relative or contains a NUL character.
    """
    if not is_storage_directory(value):
        raise ValueError("Inventory storage paths must be absolute (or start with ~/).")
    expanded = str(Path.home()) if value == "~" else (
        os.path.join(Path.home(), value[2:]) if value.startswith("~/") else value
    )
    return Path(os.path.abspath(expanded))


def canonical_path(path: Path | str) -> str:
    """Resolve links of the existing ancestors, so aliases participate in overlap checks.

    Only missing path parts are tolerated, like ``realpath`` with ENOENT handling in TypeScript; other
    errors (permissions, link loops, a file used as directory) must not weaken the overlap check.

    Raises:
        OSError: An existing ancestor cannot be resolved.
    """
    return os.path.realpath(path, strict=os.path.ALLOW_MISSING)


def contains(parent: Path | str, child: Path | str) -> bool:
    """Tell whether ``child`` is ``parent`` or lies below it, lexically."""
    try:
        path = os.path.relpath(child, parent)
    except ValueError:
        # Different Windows drives.
        return False
    return path == "." or (path != ".." and not path.startswith(f"..{os.sep}") and not os.path.isabs(path))


@dataclass(slots=True)
class LocalPaths:
    """Absolute locations of the managed resources.

    The database may live outside ``data`` (``INVENTORY_DB_PATH``), so database
    and attachment operations never derive one location from the other.
    ``config``, ``logs`` and ``temp`` never move with stored locations.
    """

    root: Path
    data: Path
    database: Path
    attachments: Path
    backups: Path
    temp: Path
    database_override: bool = False

    @property
    def config_directory(self) -> Path:
        return self.root / "config"

    @property
    def settings(self) -> Path:
        return self.config_directory / "settings.json"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @classmethod
    def for_root(cls, root: Path, database: Path | None = None, temp: Path | None = None) -> "LocalPaths":
        """Use the default layout below ``root`` with optional database and temporary overrides."""
        return cls(
            root=root, data=root / "data", database=database or root / "data" / "inventory.db",
            attachments=root / "data" / "attachments", backups=root / "backups", temp=temp or root / "temp",
            database_override=database is not None,
        )

    def located(self, storage: dict) -> "LocalPaths":
        """Apply stored data and backup directories to these base locations, like ``resolveStorageConfig``.

        Raises:
            ValueError: A stored directory is not a valid storage path.
        """
        data = storage_path(storage["dataDirectory"]) if storage.get("dataDirectory") else self.data
        return LocalPaths(
            root=self.root, data=data,
            database=self.database if self.database_override or not storage.get("dataDirectory")
            else data / "inventory.db",
            attachments=data / "attachments" if storage.get("dataDirectory") else self.attachments,
            backups=storage_path(storage["backupsDirectory"]) if storage.get("backupsDirectory") else self.backups,
            temp=self.temp, database_override=self.database_override,
        )

    def assign(self, other: "LocalPaths") -> None:
        """Switch every holder of this instance to ``other``'s locations."""
        for field in fields(self):
            setattr(self, field.name, getattr(other, field.name))

    def validate(self) -> None:
        """Keep data, backups and application working files separate, like ``validateStorageConfig``.

        Raises:
            ValueError: Two managed locations overlap.
        """
        data, backups, settings, logs, temporary, database, attachments = (
            canonical_path(path) for path in (
                self.data, self.backups, self.config_directory, self.logs, self.temp, self.database, self.attachments,
            )
        )

        def overlaps(first: str, second: str) -> bool:
            return contains(first, second) or contains(second, first)

        if (
            overlaps(data, backups)
            or any(overlaps(data, fixed) or overlaps(backups, fixed) for fixed in (settings, logs, temporary))
            or any(contains(directory, database) for directory in (backups, settings, logs, temporary, attachments))
        ):
            raise ValueError("Data, backups, configuration, logs and temporary storage must use separate directories.")

    def create_directories(self) -> None:
        """Create the managed directories that are missing, like ``initializeStorage``.

        A restore replaces the attachment directory, so it must exist before any upload.
        """
        for directory in (self.data, self.database.parent, self.attachments, self.backups, self.logs, self.temp):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
