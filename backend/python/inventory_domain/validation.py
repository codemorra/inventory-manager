"""Shared input rules ported from ``backend/src/validation``.

Issue codes and messages follow Zod 4 as used by the 1.1.0 backend so that
API clients receive the same ``loc``/``type``/``msg`` lists.
"""

import math
import re
from collections.abc import Callable, Iterable
from typing import Final

from .errors import InputError, Issue
from .json_values import MAX_SAFE_INTEGER


class _Undefined:
    """Mark an absent JSON value, which JavaScript distinguishes from ``null``."""

    def __repr__(self) -> str:
        return "UNDEFINED"


UNDEFINED: Final = _Undefined()

type Location = tuple[str | int, ...]

# Characters removed around names, matching the TypeScript ``nameWhitespace`` pattern.
NAME_WHITESPACE = (
    "\u0009-\u000d\u001c- \u0085   - "
    "    　"
)
NAME_EDGES = re.compile(f"^[{NAME_WHITESPACE}]+|[{NAME_WHITESPACE}]+\\Z")
# ``String.prototype.trim`` whitespace, which differs from Python's ``str.strip``.
JS_TRIM = "\u0009-\u000d    -     　﻿"
JS_TRIM_EDGES = re.compile(f"^[{JS_TRIM}]+|[{JS_TRIM}]+\\Z")
INTEGER_TEXT = re.compile(r"[+-]?[0-9](?:_?[0-9])*(?:\.0+)?")


def case_fold(value: str) -> str:
    """Fold case for name comparisons.

    The exception table in ``validation/case-folding.ts`` was generated from
    ``str.casefold()`` for Unicode 16.0, the version of CPython 3.14; other code
    points use the JavaScript runtime's ``toLowerCase``. Both agree for every
    code point assigned in Unicode 16.0. Letters added later (Node.js 24 already
    lowercases 28 Unicode 17 letters) may compare differently until CPython
    adopts the newer Unicode version.
    """
    return value.casefold()


def received(value: object) -> str:
    """Name a value's type the way Zod 4 reports it in ``invalid_type`` messages."""
    if value is UNDEFINED:
        return "undefined"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def type_issue(location: Location, expected: str, value: object) -> Issue:
    """Describe a value of the wrong JSON type; Zod skips enclosing refinements after it."""
    return Issue(
        location, "invalid_type", f"Invalid input: expected {expected}, received {received(value)}", aborts=True
    )


def aborted(issues: Iterable[Issue]) -> bool:
    """Tell whether Zod would skip enclosing refinements after these issues."""
    return any(issue.aborts for issue in issues)


def name_value(value: object, location: Location = ()) -> str:
    """Validate a user-entered name and remove surrounding whitespace.

    Returns:
        The trimmed name.

    Raises:
        InputError: The value is not a string, longer than 255 code points, or blank.
    """
    if not isinstance(value, str):
        raise InputError([type_issue(location, "string", value)])
    if len(value) > 255:
        raise InputError([Issue(location, "value_error", "Name must contain at most 255 characters.")], value)
    trimmed = NAME_EDGES.sub("", value)
    if not trimmed:
        raise InputError([Issue(location, "value_error", "Name must not be empty.")], trimmed)
    return trimmed


def integer_value(
    value: object, minimum: int, maximum: int | None = None, location: Location = (),
    *, coerce: bool = True, exclusive_minimum: bool = False,
) -> int:
    """Accept a safe integer like ``integerSchema`` or a strict ``z.number().int()``.

    With ``coerce``, booleans and integer strings (with ``_`` digit separators
    and a ``.0`` suffix) are accepted as well. ``exclusive_minimum`` reproduces
    ``.positive()``-style bounds.

    Raises:
        InputError: The value is not an integer or lies outside the bounds.
    """
    if coerce and isinstance(value, bool):
        value = int(value)
    elif coerce and isinstance(value, str):
        candidate = JS_TRIM_EDGES.sub("", value)
        if INTEGER_TEXT.fullmatch(candidate):
            # Like ``Number(text)``: overlong literals round or overflow to Infinity.
            value = float(candidate.replace("_", ""))
    if (
        isinstance(value, bool) or not isinstance(value, (int, float))
        or (isinstance(value, float) and not math.isfinite(value))
    ):
        raise InputError([type_issue(location, "number", value)])
    if not float(value).is_integer():
        # Zod stops the remaining checks of the number after this issue.
        raise InputError([type_issue(location, "int", value)])
    issues = []
    if value > MAX_SAFE_INTEGER:
        issues.append(Issue(location, "too_big", f"Too big: expected int to be <={MAX_SAFE_INTEGER}"))
    elif value < -MAX_SAFE_INTEGER:
        issues.append(Issue(location, "too_small", f"Too small: expected int to be >=-{MAX_SAFE_INTEGER}"))
    if exclusive_minimum and value <= minimum:
        issues.append(Issue(location, "too_small", f"Too small: expected number to be >{minimum}"))
    elif not exclusive_minimum and value < minimum:
        issues.append(Issue(location, "too_small", f"Too small: expected number to be >={minimum}"))
    if maximum is not None and value > maximum:
        issues.append(Issue(location, "too_big", f"Too big: expected number to be <={maximum}"))
    if issues:
        raise InputError(issues, int(value))
    return int(value)


class Issues:
    """Collect issues across the members of one object like a Zod object schema."""

    def __init__(self) -> None:
        self.items: list[Issue] = []

    def check[T](self, parse: Callable[[], T]) -> T | None:
        """Run a member parser and keep its issues instead of stopping.

        Returns:
            The parsed value, the partial value of a failure that does not
            abort, or ``None``.
        """
        try:
            return parse()
        except InputError as error:
            self.items.extend(error.issues)
            return error.value

    @property
    def aborted(self) -> bool:
        """Whether enclosing refinements must be skipped, as in Zod."""
        return aborted(self.items)

    def reject_unknown(self, data: dict, known: Iterable[str], location: Location = ()) -> None:
        """Report members outside ``known`` like a Zod ``strictObject``."""
        unknown = [key for key in data if key not in known]
        if unknown:
            label = "key" if len(unknown) == 1 else "keys"
            names = ", ".join(f'"{key}"' for key in unknown)
            self.items.append(Issue(location, "unrecognized_keys", f"Unrecognized {label}: {names}"))

    def raise_any(self, value: object = None) -> None:
        """Raise the collected issues, if any, with ``value`` as the partial result."""
        if self.items:
            raise InputError(self.items, None if self.aborted else value)


def object_value(value: object, location: Location = ()) -> dict:
    """Require a JSON object; callers ignore unknown keys like Zod's ``strip`` or reject them."""
    if not isinstance(value, dict):
        raise InputError([type_issue(location, "object", value)])
    return value


def string_value(value: object, location: Location = (), *, min_length: int = 0) -> str:
    """Require a string with at least ``min_length`` UTF-16 code units."""
    if not isinstance(value, str):
        raise InputError([type_issue(location, "string", value)])
    if len(value.encode("utf-16-le")) // 2 < min_length:
        raise InputError(
            [Issue(location, "too_small", f"Too small: expected string to have >={min_length} characters")], value
        )
    return value


def boolean_value(value: object, location: Location = ()) -> bool:
    """Require a JSON boolean."""
    if not isinstance(value, bool):
        raise InputError([type_issue(location, "boolean", value)])
    return value


def enum_value[T: str](value: object, choices: tuple[T, ...], location: Location = ()) -> T:
    """Require one of the given strings."""
    if not isinstance(value, str) or value not in choices:
        expected = "|".join(f'"{choice}"' for choice in choices)
        raise InputError([Issue(location, "invalid_value", f"Invalid option: expected one of {expected}", aborts=True)])
    return value


def array_value[T](
    value: object, parse: Callable[[object, Location], T], location: Location = (),
    *, maximum: int = MAX_SAFE_INTEGER, minimum: int = 0,
) -> list[T]:
    """Require an array of ``minimum`` to ``maximum`` elements and parse each element.

    As in Zod, an oversized array is reported alone and aborts enclosing
    refinements, while a too short array does not.
    """
    if not isinstance(value, list):
        raise InputError([type_issue(location, "array", value)])
    if len(value) > maximum:
        raise InputError([Issue(location, "too_big", f"Too big: expected array to have <={maximum} items", aborts=True)])
    issues = Issues()
    parsed = [issues.check(lambda: parse(entry, (*location, index))) for index, entry in enumerate(value)]
    if len(value) < minimum:
        issues.items.append(Issue(location, "too_small", f"Too small: expected array to have >={minimum} items"))
    issues.raise_any(parsed)
    return parsed


def strict_object(
    value: object, members: dict[str, Callable[[object, Location], object]], location: Location = (),
    *, optional: tuple[str, ...] = (),
) -> dict:
    """Parse a Zod ``strictObject`` whose members are required unless listed in ``optional``.

    Absent optional members are omitted from the result.
    """
    data = object_value(value, location)
    issues = Issues()
    parsed = {
        key: issues.check(lambda: member(data, key, parse, location, optional=key in optional))
        for key, parse in members.items()
    }
    issues.reject_unknown(data, members, location)
    parsed = {key: entry for key, entry in parsed.items() if entry is not UNDEFINED}
    issues.raise_any(parsed)
    return parsed


def _array_index(key: str) -> bool:
    """Tell whether JavaScript orders the property key as an array index."""
    return key.isascii() and key.isdigit() and (key == "0" or key[0] != "0") and int(key) < 2**32 - 1


def record_value[T](
    value: object, parse_key: Callable[[str, Location], str], parse: Callable[[object, Location], T],
    location: Location = (),
) -> dict[str, T]:
    """Parse a Zod ``record``; entries are visited in JavaScript property order."""
    if not isinstance(value, dict):
        raise InputError([type_issue(location, "record", value)])
    keys = sorted((key for key in value if _array_index(key)), key=int)
    keys += [key for key in value if not _array_index(key)]
    issues = Issues()
    parsed = {}
    for key in keys:
        try:
            parse_key(key, (*location, key))
        except InputError:
            issues.items.append(Issue((*location, key), "invalid_key", "Invalid key in record"))
            continue
        parsed[key] = issues.check(lambda: parse(value[key], (*location, key)))
    issues.raise_any(parsed)
    return parsed


def union_value[T](value: object, parsers: Iterable[Callable[[object, Location], T]], location: Location = ()) -> T:
    """Return the first successful alternative like ``z.union``.

    If exactly one alternative failed without aborting, its issues are reported;
    otherwise a single ``invalid_union`` issue replaces the alternatives' issues.
    """
    failures = []
    for parse in parsers:
        try:
            return parse(value, location)
        except InputError as error:
            failures.append(error)
    viable = [error for error in failures if not aborted(error.issues)]
    if len(viable) == 1:
        raise viable[0]
    raise InputError([Issue(location, "invalid_union", "Invalid input", aborts=True)])


def tagged_value[T](
    value: object, key: str, branches: dict[str, Callable[[dict, Location], T]], location: Location = ()
) -> T:
    """Select an object parser by the string in ``key`` like ``z.discriminatedUnion``."""
    data = object_value(value, location)
    tag = data.get(key)
    parse = branches.get(tag) if isinstance(tag, str) else None
    if parse is None:
        choices = " | ".join(f"'{choice}'" for choice in branches)
        raise InputError([Issue(
            (*location, key), "invalid_union", f"Invalid discriminator value. Expected {choices}", aborts=True
        )])
    return parse(data, location)


def member[T](
    data: dict, key: str, parse: Callable[[object, Location], T], location: Location = (),
    *, nullable: bool = False, optional: bool = False, default: object = UNDEFINED,
) -> T | None | _Undefined:
    """Read one object member with Zod's ``nullable``/``optional``/``default`` modifiers.

    Returns:
        The parsed value, ``None`` for an accepted ``null``, the default for an absent
        member, or ``UNDEFINED`` for an absent optional member.
    """
    value = data.get(key, UNDEFINED)
    if value is UNDEFINED and default is not UNDEFINED:
        return default
    if value is UNDEFINED and optional:
        return UNDEFINED
    if value is None and nullable:
        return None
    return parse(value, (*location, key))


JS_NUMBER = re.compile(
    r"[+-]?(?:Infinity|(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)|0[xX][0-9a-fA-F]+|0[oO][0-7]+|0[bB][01]+"
)


def js_number(value: object) -> object:
    """Convert like ``Number(value)`` for the strings and string arrays of a query.

    Other values are returned unchanged for the following number checks.
    """
    if isinstance(value, list) and all(isinstance(entry, str) for entry in value):
        value = ",".join(value)
    if not isinstance(value, str):
        return value
    text = JS_TRIM_EDGES.sub("", value)
    if not text:
        return 0
    if not JS_NUMBER.fullmatch(text):
        return math.nan
    if text[:2].lower() in {"0x", "0o", "0b"}:
        return int(text[2:], {"x": 16, "o": 8, "b": 2}[text[1].lower()])
    return float(text.replace("Infinity", "inf"))
