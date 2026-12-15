"""Structured rotating log: one JSON object per line below ``<root>/logs/``."""

import json
import logging
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FILE = "inventory-server.log"
MAX_BYTES = 1_000_000
ROTATED_FILES = 5
# Record attributes of the logging module; anything else came in through ``extra``.
_STANDARD = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime", "taskName"}


class JsonFormat(logging.Formatter):
    """``{"time", "level", "logger", "message", ...extra, "exception"}`` with UTC millisecond times."""

    def format(self, record: logging.LogRecord) -> str:
        moment = datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")
        entry = {
            "time": moment.replace("+00:00", "Z"), "level": record.levelname, "logger": record.name,
            "message": record.getMessage(),
        }
        entry.update({key: value for key, value in record.__dict__.items() if key not in _STANDARD})
        if record.exc_info and record.exc_info[0] is not None:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


def configure_logging(directory: Path, level: str) -> logging.Handler:
    """Write the ``inventory_server`` loggers to the rotating file from ``level`` on.

    Raises:
        OSError: The directory or file cannot be created.
    """
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    handler = RotatingFileHandler(directory / LOG_FILE, maxBytes=MAX_BYTES, backupCount=ROTATED_FILES, encoding="utf-8")
    handler.setFormatter(JsonFormat())
    logger = logging.getLogger("inventory_server")
    logger.addHandler(handler)
    logger.setLevel(level)
    return handler
