"""Storage locations of one Local data root, mirroring ``AppConfig`` of the TypeScript backend."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class LocalPaths:
    """Absolute locations of the managed resources.

    The database may live outside ``data`` (``INVENTORY_DB_PATH`` in TypeScript),
    so database and attachment operations never derive one location from the other.
    """

    config_directory: Path
    database: Path
    attachments: Path
    backups: Path
    temp: Path

    @classmethod
    def for_root(cls, root: Path) -> "LocalPaths":
        """Use the default layout below ``root``."""
        return cls(
            config_directory=root / "config",
            database=root / "data" / "inventory.db",
            attachments=root / "data" / "attachments",
            backups=root / "backups",
            temp=root / "temp",
        )

    def create_directories(self) -> None:
        """Create the managed directories that are missing, like ``initializeStorage``.

        A restore replaces the attachment directory, so it must exist before any upload.
        """
        for directory in (self.database.parent, self.attachments, self.backups, self.temp):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
