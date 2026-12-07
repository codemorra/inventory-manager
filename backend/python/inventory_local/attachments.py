"""Managed originals in the legacy blob layout of the Local data root."""

import os
import re
import stat
from pathlib import Path
from typing import BinaryIO


UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"


def blob_path(directory: Path, file_id: str) -> Path:
    """Resolve an opaque identifier to the legacy blob basename."""
    if not re.fullmatch(UUID, file_id):
        raise ValueError("Invalid managed attachment identifier.")
    if directory.is_symlink() or directory.is_junction():
        raise ValueError("The attachment directory must be a regular directory.")
    return directory / f"{file_id}.blob"


def open_blob(directory: Path, file_id: str, expected_size: int) -> BinaryIO:
    """Open and verify a regular managed file using the returned descriptor."""
    path = blob_path(directory, file_id)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("Invalid managed attachment file.")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    try:
        opened = os.fstat(fd)
        after = path.lstat()
        if (
            not os.path.samestat(opened, before) or not os.path.samestat(opened, after)
            or not stat.S_ISREG(opened.st_mode) or opened.st_size != expected_size
        ):
            raise ValueError("The managed attachment changed while opening.")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
