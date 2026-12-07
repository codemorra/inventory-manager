"""ISO 8601 date, time and datetime checks, ported from ``items/temporal.ts``.

Only fixed UTC offsets are accepted, so no time zone database is needed.
Patterns use ``[0-9]`` and ``\\Z`` because Python's ``\\d`` and ``$`` are
broader than their JavaScript counterparts.
"""

import re
from datetime import date
from typing import Literal

CALENDAR_DATE = re.compile(r"([0-9]{4})(-?)([0-9]{2})\2([0-9]{2})\Z")
WEEK_DATE = re.compile(r"([0-9]{4})(-?)W([0-9]{2})(?:\2([1-7]))?\Z")
CLOCK = re.compile(r"([0-9]{2})(?:(:?)([0-9]{2})(?:\2([0-9]{2})(?:[.,]([0-9]+))?)?)?\Z")
TIMEZONE_START = re.compile(r"[+\-Z]")
SECONDS_PER_DAY = 86400


def _parsed_date(value: str) -> date | None:
    """Return the calendar or ISO week date, or ``None`` if it is invalid."""
    if match := CALENDAR_DATE.match(value):
        try:
            # ``date`` rejects year 0, months outside 1–12 and days past the month's end.
            return date(int(match[1]), int(match[3]), int(match[4]))
        except ValueError:
            return None
    match = WEEK_DATE.match(value)
    if not match:
        return None
    year, week, day = int(match[1]), int(match[3]), int(match[4] or 1)
    if year < 1 or not 1 <= week <= 53:
        return None
    january = date(year, 1, 1)
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    if week == 53 and january.isoweekday() != 4 and not (january.isoweekday() == 3 and leap):
        return None
    fourth = date(year, 1, 4)
    ordinal = fourth.toordinal() - (fourth.isoweekday() - 1) + (week - 1) * 7 + day - 1
    if not 1 <= ordinal <= date.max.toordinal():
        return None
    return date.fromordinal(ordinal)


def _clock_parts(value: str) -> tuple[int, int, int, float] | None:
    """Split ``hh[[:]mm[[:]ss[.fraction]]]``; fractions keep at most six digits."""
    match = CLOCK.match(value)
    if not match:
        return None
    return (
        int(match[1]), int(match[3] or 0), int(match[4] or 0),
        float(f"0.{(match[5] or '0')[:6]}"),
    )


def _valid_time(value: str) -> bool:
    zone = TIMEZONE_START.search(value)
    clock = _clock_parts(value if zone is None else value[:zone.start()])
    if clock is None or clock[0] > 24 or clock[1] > 59 or clock[2] > 59:
        return False
    if clock[0] == 24 and any(clock[1:]):
        return False
    if zone is None:
        return True
    offset_text = value[zone.start():]
    if offset_text == "Z":
        return True
    if offset_text[0] not in "+-":
        return False
    offset = _clock_parts(offset_text[1:])
    # Like the reference, components are normalized: +00:90 passes, a full day does not.
    return offset is not None and offset[0] * 3600 + offset[1] * 60 + offset[2] + offset[3] < SECONDS_PER_DAY


def _is_digit(character: str | None) -> bool:
    return character is not None and "0" <= character <= "9"


def _date_separator(characters: list[str]) -> int:
    """Locate the character between the date and the time of a datetime."""
    def at(index: int) -> str | None:
        return characters[index] if index < len(characters) else None

    if at(4) == "-":
        if at(5) != "W":
            return 10
        if at(8) != "-":
            return 8
        return 8 if _is_digit(at(10)) else 10
    if at(4) != "W":
        return 8
    end = 7
    while _is_digit(at(end)):
        end += 1
    return end if end < 9 else (7 if end % 2 == 0 else 8)


def valid_temporal(field_type: Literal["date", "time", "datetime"], value: str) -> bool:
    """Tell whether a string is a valid value of a date, time or datetime field.

    Dates use calendar (``2024-01-31``) or week (``2024-W05-3``) form, with or
    without separators. Times allow ``24:00`` and fixed offsets. A datetime may
    also be a plain date; the separator character itself is not checked, as in
    the reference implementation.
    """
    if field_type == "date":
        return _parsed_date(value) is not None
    if field_type == "time":
        return _valid_time(value[1:] if value.startswith("T") else value)
    if _parsed_date(value) is not None:
        return True
    characters = list(value)
    separator = _date_separator(characters)
    day = _parsed_date("".join(characters[:separator]))
    time = "".join(characters[separator + 1:])
    if day is None or not _valid_time(time):
        return False
    if time.startswith("24"):
        # Midnight at the end of the day must still fall within year 9999.
        return day < date.max
    return True
