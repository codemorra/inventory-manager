"""JSON with JavaScript number and string semantics.

The 1.1.0 backend parses and writes JSON with ``JSON.parse`` and
``JSON.stringify``. Every number is an IEEE double there, so ``1.0`` and ``1``
are the same value and stored values must be written in the same text form.
"""

import json
import re
from json.encoder import encode_basestring
from math import isfinite


MAX_SAFE_INTEGER = 2**53 - 1
SURROGATES = re.compile("([\ud800-\udbff][\udc00-\udfff])|[\ud800-\udfff]")

type JSONValue = None | bool | int | float | str | list[JSONValue] | dict[str, JSONValue]


def _integer(text: str) -> int | float:
    """Keep exact safe integers and round larger literals like a JavaScript double."""
    rounded = float(text)
    return int(text) if abs(rounded) <= MAX_SAFE_INTEGER else rounded


def _fraction(text: str) -> int | float:
    """Collapse integral doubles such as ``1.0`` or ``-0`` to the safe integer JavaScript sees."""
    value = float(text)
    return int(value) if value.is_integer() and abs(value) <= MAX_SAFE_INTEGER else value


def _reject_constant(name: str) -> None:
    """Reject the non-standard literals that Python accepts but ``JSON.parse`` does not."""
    raise ValueError(f"Invalid JSON literal {name}.")


def loads(text: str | bytes) -> JSONValue:
    """Parse JSON like ``JSON.parse``.

    Integral numbers within the safe range become ``int``; all others are
    ``float``, including large integer literals rounded to a double.

    Raises:
        ValueError: The text is not standard JSON (including ``NaN``/``Infinity``)
            or nests too deeply.
    """
    try:
        return json.loads(
            text, parse_int=_integer, parse_float=_fraction, parse_constant=_reject_constant
        )
    except RecursionError as error:
        raise ValueError("JSON nesting is too deep.") from error


def number_text(value: int | float) -> str:
    """Format a number like JavaScript ``Number.prototype.toString`` inside JSON.

    Non-finite values become ``null`` as in ``JSON.stringify``. Python's shortest
    round-trip digits equal JavaScript's; only exponent and padding rules differ.
    """
    if isinstance(value, int):
        if abs(value) <= MAX_SAFE_INTEGER:
            return str(value)
        value = float(value)
    if not isfinite(value):
        return "null"
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    mantissa, _, exponent = repr(abs(value)).partition("e")
    whole, _, fraction = mantissa.partition(".")
    combined = whole + fraction
    digits = combined.lstrip("0")
    # Position of the decimal point relative to the significant digits (ECMA-262 "n").
    point = len(whole) + int(exponent or 0) - (len(combined) - len(digits))
    digits = digits.rstrip("0")
    count = len(digits)
    if count <= point <= 21:
        text = digits + "0" * (point - count)
    elif 0 < point <= 21:
        text = f"{digits[:point]}.{digits[point:]}"
    elif -6 < point <= 0:
        text = "0." + "0" * -point + digits
    else:
        power = point - 1
        text = digits[0] + (f".{digits[1:]}" if count > 1 else "") + f"e{'+' if power >= 0 else '-'}{abs(power)}"
    return sign + text


def _surrogate(match: re.Match[str]) -> str:
    """Join raw pairs as JavaScript does and escape unpaired surrogates."""
    pair = match.group(1)
    if pair:
        return pair.encode("utf-16", "surrogatepass").decode("utf-16")
    return f"\\u{ord(match.group()):04x}"


def string_text(value: str) -> str:
    """Quote a string like well-formed ``JSON.stringify`` (raw non-ASCII, escaped lone surrogates)."""
    return SURROGATES.sub(_surrogate, encode_basestring(value))


def dumps(value: object) -> str:
    """Serialize like ``JSON.stringify`` without whitespace.

    Raises:
        TypeError: The value contains a type JSON cannot represent.
    """
    parts: list[str] = []

    def write(item: object) -> None:
        if item is None:
            parts.append("null")
        elif item is True:
            parts.append("true")
        elif item is False:
            parts.append("false")
        elif isinstance(item, str):
            parts.append(string_text(item))
        elif isinstance(item, (int, float)):
            parts.append(number_text(item))
        elif isinstance(item, dict):
            parts.append("{")
            for index, (key, entry) in enumerate(item.items()):
                if not isinstance(key, str):
                    raise TypeError("JSON object keys must be strings.")
                if index:
                    parts.append(",")
                parts.append(string_text(key))
                parts.append(":")
                write(entry)
            parts.append("}")
        elif isinstance(item, (list, tuple)):
            parts.append("[")
            for index, entry in enumerate(item):
                if index:
                    parts.append(",")
                write(entry)
            parts.append("]")
        else:
            raise TypeError(f"{type(item).__name__} is not JSON serializable.")

    write(value)
    return "".join(parts)


def dumps_indented(value: JSONValue, indent: str = "  ", depth: int = 0) -> str:
    """Serialize like ``JSON.stringify(value, null, 2)``; empty containers stay on one line."""
    inner, outer = indent * (depth + 1), indent * depth
    if isinstance(value, dict) and value:
        members = (f"{inner}{string_text(key)}: {dumps_indented(entry, indent, depth + 1)}" for key, entry in value.items())
        return "{\n" + ",\n".join(members) + f"\n{outer}}}"
    if isinstance(value, list) and value:
        return "[\n" + ",\n".join(inner + dumps_indented(entry, indent, depth + 1) for entry in value) + f"\n{outer}]"
    return dumps(value)
