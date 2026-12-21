"""Business order keys of sync contract 1 (``contracts/sync/spec.md`` section 5.8).

A key is a base-62 fraction in (0, 1): digits ``0-9A-Za-z`` in their ASCII (and UTF-16) order, without
a trailing ``0``, so plain string comparison is numeric comparison and a key strictly between any two
distinct keys, and before any key, always exists.
"""

from bisect import bisect_left
from collections.abc import Sequence

from .projection import valid_order_key

DIGITS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
BASE = len(DIGITS)
MAX_LENGTH = 128


def key_between(low: str | None, high: str | None) -> str:
    """The shortest-ish key strictly between ``low`` and ``high`` (``None``: open end).

    Raises:
        ValueError: ``low`` is not below ``high``.
    """
    if low is not None and high is not None and low >= high:
        raise ValueError("The lower key must be below the upper key.")
    return _midpoint(low or "", high)


def _midpoint(low: str, high: str | None) -> str:
    if high is not None:
        # Copy the common prefix (``low`` padded with zeros).
        common = 0
        while common < len(high) and (low[common] if common < len(low) else "0") == high[common]:
            common += 1
        if common:
            return high[:common] + _midpoint(low[common:], high[common:])
    low_digit = DIGITS.index(low[0]) if low else 0
    high_digit = DIGITS.index(high[0]) if high is not None else BASE
    if high_digit - low_digit > 1:
        return DIGITS[(low_digit + high_digit) // 2]
    if high is not None and len(high) > 1:
        # ``high``'s first digit alone is below ``high`` and above ``low``.
        return high[0]
    return DIGITS[low_digit] + _midpoint(low[1:], None)


def keys_between(low: str | None, high: str | None, count: int) -> list[str]:
    """``count`` increasing keys strictly between ``low`` and ``high``, balanced by bisection."""
    if count <= 0:
        return []
    middle = key_between(low, high)
    before = (count - 1) // 2
    return [*keys_between(low, middle, before), middle, *keys_between(middle, high, count - 1 - before)]


def _increasing_run(keys: Sequence[str | None]) -> set[int]:
    """Indices of a longest strictly increasing subsequence of the valid keys (first such in index order)."""
    tails: list[str] = []
    tail_index: list[int] = []
    previous: list[int] = [-1] * len(keys)
    for index, key in enumerate(keys):
        if not valid_order_key(key):
            continue
        slot = bisect_left(tails, key)
        previous[index] = tail_index[slot - 1] if slot else -1
        if slot == len(tails):
            tails.append(key)
            tail_index.append(index)
        else:
            tails[slot] = key
            tail_index[slot] = index
    kept: set[int] = set()
    index = tail_index[-1] if tail_index else -1
    while index >= 0:
        kept.add(index)
        index = previous[index]
    return kept


def rekey(keys: Sequence[str | None]) -> list[str]:
    """Keys for objects in their wanted order, changing as few current keys as possible.

    Args:
        keys: The current key of each object in the wanted order; ``None`` (or an invalid key) for
            an object without one.

    Returns:
        Strictly increasing valid keys. The objects of a longest increasing run keep their keys;
        the others get keys between their kept neighbours. Should a key exceed 128 characters, all
        objects get new evenly spread keys (each such change is a move).
    """
    kept = _increasing_run(keys)
    result: list[str] = []
    gap: list[int] = []
    low: str | None = None
    for index, key in enumerate([*keys, None]):
        if index < len(keys) and index not in kept:
            gap.append(index)
            continue
        high = key if index < len(keys) else None
        result.extend(keys_between(low, high, len(gap)))
        gap = []
        if index < len(keys):
            result.append(key)
            low = key
    if any(len(key) > MAX_LENGTH for key in result):
        return keys_between(None, None, len(keys))
    return result
