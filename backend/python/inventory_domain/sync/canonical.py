"""Canonical bytes, content hashes and strict message parsing of sync contract 1.

Normative text: ``contracts/sync/spec.md`` sections 6 and 7. Canonical bytes
follow RFC 8785 except that unpaired surrogates are escaped like
``JSON.stringify`` instead of being rejected.
"""

import hashlib
import json
import math
from collections import Counter

from ..json_values import JSONValue, _fraction, _integer, number_text, string_text


MAX_DEPTH = 64


class ContractError(ValueError):
    """A value or message that sync contract 1 cannot represent.

    ``code`` is the stable name used by the contract vectors.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _utf16(key: str) -> bytes:
    # Big-endian UTF-16 bytes sort like the code units; lone surrogates are allowed in names.
    return key.encode("utf-16-be", "surrogatepass")


def canonical_text(value: object) -> str:
    """Return the canonical JSON text of a value.

    Raises:
        ContractError: ``non-finite`` for NaN, infinities or integers beyond the
            double range, ``too-deep`` beyond 64 nested containers,
            ``unsupported-type`` for anything that is not JSON.
    """
    parts: list[str] = []

    def write(item: object, depth: int) -> None:
        if item is None:
            parts.append("null")
        elif item is True:
            parts.append("true")
        elif item is False:
            parts.append("false")
        elif isinstance(item, str):
            parts.append(string_text(item))
        elif isinstance(item, (int, float)):
            try:
                finite = math.isfinite(item)
            except OverflowError:
                finite = False
            if not finite:
                raise ContractError("non-finite", "Numbers must be finite doubles.")
            parts.append(number_text(item))
        elif isinstance(item, (dict, list, tuple)):
            if depth >= MAX_DEPTH:
                raise ContractError("too-deep", f"Values may nest at most {MAX_DEPTH} containers.")
            if isinstance(item, dict):
                if not all(isinstance(key, str) for key in item):
                    raise ContractError("unsupported-type", "Object member names must be strings.")
                parts.append("{")
                for index, key in enumerate(sorted(item, key=_utf16)):
                    if index:
                        parts.append(",")
                    parts.append(string_text(key))
                    parts.append(":")
                    write(item[key], depth + 1)
                parts.append("}")
            else:
                parts.append("[")
                for index, entry in enumerate(item):
                    if index:
                        parts.append(",")
                    write(entry, depth + 1)
                parts.append("]")
        else:
            raise ContractError("unsupported-type", f"{type(item).__name__} is not a JSON value.")

    write(value, 0)
    return "".join(parts)


def canonical_bytes(value: object) -> bytes:
    """Return the canonical UTF-8 bytes of a value (see :func:`canonical_text`)."""
    # Lone surrogates are already escaped, so strict UTF-8 cannot fail.
    return canonical_text(value).encode("utf-8")


def content_hash(value: object) -> str:
    """Return the lowercase hexadecimal SHA-256 of the canonical bytes."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def values_equal(left: object, right: object, field_type: str | None = None) -> bool:
    """Compare two values as the contract does: by canonical bytes.

    Multiselect values (two arrays of a ``multiselect`` field) compare as
    multisets, ignoring order but not multiplicity. Native equality is never
    used, so ``False`` and ``0`` differ.
    """
    if field_type == "multiselect" and isinstance(left, list) and isinstance(right, list):
        return Counter(map(canonical_text, left)) == Counter(map(canonical_text, right))
    return canonical_text(left) == canonical_text(right)


def _unique_members(pairs: list[tuple[str, JSONValue]]) -> dict[str, JSONValue]:
    members: dict[str, JSONValue] = {}
    for key, value in pairs:
        if key in members:
            raise ContractError("duplicate-member", f"Duplicate member name {key!r}.")
        members[key] = value
    return members


def _reject_literal(name: str) -> None:
    raise ContractError("non-standard-literal", f"Invalid JSON literal {name}.")


def parse_message(text: str | bytes) -> JSONValue:
    """Parse sync message JSON with JavaScript number semantics and the contract limits.

    Raises:
        ContractError: ``invalid-json``, ``duplicate-member``,
            ``non-standard-literal``, ``non-finite`` (for example ``1e400``) or
            ``too-deep``.
    """
    try:
        value = json.loads(
            text, parse_int=_integer, parse_float=_fraction,
            parse_constant=_reject_literal, object_pairs_hook=_unique_members,
        )
    except ContractError:
        raise
    except RecursionError as error:
        raise ContractError("too-deep", f"Values may nest at most {MAX_DEPTH} containers.") from error
    except ValueError as error:
        raise ContractError("invalid-json", str(error)) from error
    canonical_text(value)  # Enforces finiteness and depth with the same rules as encoding.
    return value
