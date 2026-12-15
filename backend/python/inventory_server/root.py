"""Server data root: layout, fail-closed checks and the exclusive process lock."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

# Files that only a Local root has (``inventory_local``): its lock, its runtime marker and its database.
LOCAL_MARKERS = (
    Path("config") / ".runtime-lock.sqlite", Path("config") / ".python-local-runtime", Path("data") / "inventory.db",
)
LOCK_FILE = ".server-lock.sqlite"
RECOVERY_MARKER = "recovery-pending"


@dataclass(frozen=True, slots=True)
class ServerPaths:
    """Locations below one server root."""

    root: Path

    @property
    def config(self) -> Path:
        return self.root / "config"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def database(self) -> Path:
        """The SQLite file used when no PostgreSQL URL is configured."""
        return self.data / "server.db"

    @property
    def originals(self) -> Path:
        return self.data / "originals"

    @property
    def recovery_marker(self) -> Path:
        """A file here means an interrupted maintenance operation; the server is not ready until it is gone."""
        return self.config / RECOVERY_MARKER


def check_root(paths: ServerPaths) -> None:
    """Refuse a root that is not a usable server root, without changing anything.

    Raises:
        ValueError: The root is a Local data root, or exists but is not a directory.
    """
    root = paths.root
    if root.exists() and not root.is_dir():
        raise ValueError("The data root is not a directory.")
    if any((root / marker).exists() for marker in LOCAL_MARKERS):
        raise ValueError("The data root belongs to the Local profile; use a separate root for a server.")
    if paths.config.is_symlink() or paths.config.is_junction():
        raise ValueError("The data root must use a regular config directory.")


def create_directories(paths: ServerPaths) -> None:
    """Create the managed directories that are missing.

    Raises:
        OSError: A directory cannot be created.
    """
    for directory in (paths.config, paths.logs, paths.data, paths.originals):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)


@contextmanager
def hold_root_lock(paths: ServerPaths) -> Iterator[None]:
    """Hold the exclusive lock of the root for the process lifetime, so no second server writes it.

    Raises:
        ValueError: Another process holds the root.
        OSError, sqlite3.Error: The lock file cannot be used.
    """
    with closing(sqlite3.connect(paths.config / LOCK_FILE, timeout=0, autocommit=True)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise ValueError("The data root is already in use.") from error
            raise
        yield
