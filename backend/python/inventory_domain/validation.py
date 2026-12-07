"""Shared input rules ported from ``backend/src/validation``.

Issue codes and messages follow Zod 4 as used by the 1.1.0 backend so that
API clients receive the same ``loc``/``type``/``msg`` lists.
"""

import math
import re
from collections.abc import Callable
from typing import Final

from pydantic import ValidationError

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
    """Describe a value of the wrong JSON type."""
    return Issue(location, "invalid_type", f"Invalid input: expected {expected}, received {received(value)}")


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
        raise InputError([Issue(location, "value_error", "Name must contain at most 255 characters.")])
    trimmed = NAME_EDGES.sub("", value)
    if not trimmed:
        raise InputError([Issue(location, "value_error", "Name must not be empty.")])
    return trimmed


def integer_value(
    value: object, minimum: int, maximum: int | None = None, location: Location = ()
) -> int:
    """Accept a safe integer, a boolean or an integer string like ``integerSchema``.

    Strings may use ``_`` digit separators and a ``.0`` suffix.

    Raises:
        InputError: The value is not an integer or lies outside the bounds.
    """
    if isinstance(value, bool):
        value = int(value)
    elif isinstance(value, str):
        candidate = JS_TRIM_EDGES.sub("", value)
        if INTEGER_TEXT.fullmatch(candidate):
            # Like ``Number(text)``: overlong literals round or overflow to Infinity.
            value = float(candidate.replace("_", ""))
    if not isinstance(value, (int, float)) or (isinstance(value, float) and not math.isfinite(value)):
        raise InputError([type_issue(location, "number", value)])
    issues = []
    if not float(value).is_integer():
        issues.append(type_issue(location, "int", value))
    elif value > MAX_SAFE_INTEGER:
        issues.append(Issue(location, "too_big", f"Too big: expected int to be <={MAX_SAFE_INTEGER}"))
    elif value < -MAX_SAFE_INTEGER:
        issues.append(Issue(location, "too_small", f"Too small: expected int to be >=-{MAX_SAFE_INTEGER}"))
    if value < minimum:
        issues.append(Issue(location, "too_small", f"Too small: expected number to be >={minimum}"))
    if maximum is not None and value > maximum:
        issues.append(Issue(location, "too_big", f"Too big: expected number to be <={maximum}"))
    if issues:
        raise InputError(issues)
    return int(value)


def pydantic_issues(error: ValidationError) -> InputError:
    """Convert Pydantic model errors to the legacy issue list.

    Used for request models whose exact Zod messages are not yet reproduced;
    the location and the common ``invalid_type`` code are preserved.
    """
    issues = []
    for issue in error.errors(include_url=False, include_context=False, include_input=False):
        kind = issue["type"]
        if kind in {"missing", "int_type", "string_type", "list_type", "model_type"}:
            kind = "invalid_type"
        issues.append(Issue(tuple(issue["loc"]), kind, issue["msg"]))
    return InputError(issues)


class Issues:
    """Collect issues across the members of one object like a Zod object schema."""

    def __init__(self) -> None:
        self.items: list[Issue] = []

    def check[T](self, parse: Callable[[], T]) -> T | None:
        """Run a member parser and keep its issues instead of stopping."""
        try:
            return parse()
        except InputError as error:
            self.items.extend(error.issues)
            return None

    def raise_any(self) -> None:
        """Raise the collected issues, if any."""
        if self.items:
            raise InputError(self.items)


def object_value(value: object, location: Location = ()) -> dict:
    """Require a JSON object; unknown keys are ignored by the callers like Zod's ``strip``."""
    if not isinstance(value, dict):
        raise InputError([type_issue(location, "object", value)])
    return value


def string_value(value: object, location: Location = (), *, min_length: int = 0) -> str:
    """Require a string with at least ``min_length`` UTF-16 code units."""
    if not isinstance(value, str):
        raise InputError([type_issue(location, "string", value)])
    if len(value.encode("utf-16-le")) // 2 < min_length:
        raise InputError([Issue(location, "too_small", f"Too small: expected string to have >={min_length} characters")])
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
        raise InputError([Issue(location, "invalid_value", f"Invalid option: expected one of {expected}")])
    return value


def array_value[T](
    value: object, parse: Callable[[object, Location], T], location: Location = (), *, maximum: int
) -> list[T]:
    """Require an array of at most ``maximum`` elements, then parse each element."""
    if not isinstance(value, list):
        raise InputError([type_issue(location, "array", value)])
    if len(value) > maximum:
        raise InputError([Issue(location, "too_big", f"Too big: expected array to have <={maximum} items")])
    issues = Issues()
    parsed = [issues.check(lambda: parse(entry, (*location, index))) for index, entry in enumerate(value)]
    issues.raise_any()
    return parsed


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
