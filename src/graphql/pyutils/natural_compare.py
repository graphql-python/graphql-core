"""Natural sort order"""

import re
from typing import Tuple

from itertools import cycle

__all__ = ["natural_comparison_key"]

_re_digits = re.compile(r"([0-9]+)")


def natural_comparison_key(key: str) -> Tuple:
    """Comparison key function for sorting strings by natural sort order.

    See: https://en.wikipedia.org/wiki/Natural_sort_order
    """
    return tuple(
        number_comparison_key(part) if is_digit else part
        for part, is_digit in zip(_re_digits.split(key), cycle((False, True)))
    )


def number_comparison_key(digits: str) -> Tuple[int, str, str]:
    """Comparison key function for sorting strings of digits by their numeric value.

    The digits are not converted to an integer, since this can be slow or forbidden
    by the Python interpreter if there are very many of them.
    """
    significant_digits = digits.lstrip("0")
    return len(significant_digits), significant_digits, digits
