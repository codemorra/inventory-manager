"""Release and rate-limit rules of the manual update check (port of ``updates/service.ts``)."""

import math
import re
from collections.abc import Callable
from datetime import UTC
from email.utils import parsedate_to_datetime

from .validation import js_number

VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
RELEASE_TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
DEFAULT_PAUSE = 60.0


def version_parts(version: str) -> tuple[int, ...]:
    """Parse exactly three numeric version components.

    Raises:
        ValueError: The version is not in X.Y.Z format.
    """
    if not VERSION.fullmatch(version):
        raise ValueError("Unsupported application version.")
    return tuple(int(part) for part in version.split("."))


def is_newer(latest: str, current: str) -> bool:
    """Compare numeric components, so 1.10.0 is newer than 1.9.0.

    Raises:
        ValueError: Either version is not in X.Y.Z format.
    """
    return version_parts(latest) > version_parts(current)


def release_tag(value: object) -> str:
    """Return the tag of a published, final release; other keys are ignored, as in the Zod schema.

    Raises:
        ValueError: The value is no object, the tag is not ``vX.Y.Z`` or the release is a draft
            or prerelease (both must be literally ``false``).
    """
    if not isinstance(value, dict):
        raise ValueError("Invalid release.")
    tag = value.get("tag_name")
    if (
        not isinstance(tag, str) or not RELEASE_TAG.fullmatch(tag)
        or value.get("draft") is not False or value.get("prerelease") is not False
    ):
        raise ValueError("Invalid release.")
    return tag


def _number(text: str) -> float:
    value = js_number(text)
    if not isinstance(value, int | float):
        return math.nan
    try:
        return float(value)
    except OverflowError:
        return math.inf


def _http_date(text: str) -> float:
    """Read an HTTP date; other formats that ``Date.parse`` might accept count as unusable."""
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return math.nan
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    try:
        return moment.timestamp()
    except (OverflowError, ValueError):
        return math.nan


def retry_time(status: int, header: Callable[[str], str | None], now: float) -> float | None:
    """Determine GitHub's required pause after a rate-limit response.

    Args:
        status: The response status.
        header: Returns a header's combined value, or ``None`` when it is absent.
        now: The current time in seconds since the epoch.

    Returns:
        The retry time in seconds since the epoch, at least ``now``, or ``None`` when the
        response is not rate limited. Without a usable header the pause is one minute.
    """
    retry = header("retry-after")
    if status != 429 and not (status == 403 and (header("x-ratelimit-remaining") == "0" or retry is not None)):
        return None
    reset = header("x-ratelimit-reset")
    seconds = _number(retry) if retry is not None else math.nan
    if math.isfinite(seconds):
        retry_at = now + max(0.0, seconds)
    else:
        retry_at = _http_date(retry) if retry is not None else math.nan
    reset_at = _number(reset) if reset is not None else math.nan
    times = [time for time in (retry_at, reset_at) if math.isfinite(time)]
    return max(now, *times) if times else now + DEFAULT_PAUSE
