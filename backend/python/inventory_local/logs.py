"""Rotating application log under ``logs/``, in the file layout and line format of ``logging.ts``."""

import logging
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FILE = "inventory-manager.log"
MAX_BYTES = 1_000_000
ROTATED_FILES = 5


class LogFormat(logging.Formatter):
    """``<ISO time> <LEVEL> inventory_manager <message>[ <traceback>]``, like the Express backend."""

    def format(self, record: logging.LogRecord) -> str:
        moment = datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")
        details = f" {self.formatException(record.exc_info)}" if record.exc_info and record.exc_info[0] else ""
        return f"{moment.replace('+00:00', 'Z')} {record.levelname} inventory_manager {record.getMessage()}{details}"


class LogFile(RotatingFileHandler):
    """Rotate to ``.1`` … ``.5`` once the file has reached the limit.

    rotating-file-stream rotates after the write that reaches the limit, and on opening a
    full file; checking the size before each write rotates at the same points.
    """

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        if self.stream is None:
            self.stream = self._open()
        self.stream.seek(0, 2)
        return self.stream.tell() >= self.maxBytes


def configure_logging(directory: Path, level: str) -> logging.Handler:
    """Write the ``inventory_local`` loggers to the rotating file only, from ``level`` on.

    Raises:
        OSError: The directory or file cannot be created.
    """
    directory.mkdir(parents=True, exist_ok=True)
    handler = LogFile(directory / LOG_FILE, maxBytes=MAX_BYTES, backupCount=ROTATED_FILES, encoding="utf-8")
    handler.setFormatter(LogFormat())
    logger = logging.getLogger("inventory_local")
    logger.addHandler(handler)
    logger.setLevel(level)
    return handler
