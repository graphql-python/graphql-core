"""Natural sort order"""

from __future__ import annotations

import re

__all__ = ["natural_comparison_key"]

_re_number = re.compile("[1-9][0-9]*")

# The length of a number is encoded as a single character.
MAX_CODE_POINT = 0x10FFFF


def natural_comparison_key(key: str) -> str:
    """Comparison key function for sorting strings by natural sort order.

    See: https://en.wikipedia.org/wiki/Natural_sort_order

    Leading zeros are compared one at a time. For the remaining digits of a number,
    the longer number sorts last. If the lengths match, the first difference wins.
    The numbers are not converted to integers, since they can have so many digits
    that this is slow or forbidden by the Python interpreter.
    """
    if key.isalpha():
        return key  # this is the common case, check it cheaply first
    return _re_number.sub(_number_key, key)


def _number_key(match: re.Match[str]) -> str:
    """Get a key that sorts like a digit first, then by length, then by digits."""
    digits = match[0]
    return f"1{chr(min(len(digits), MAX_CODE_POINT))}{digits}"
