"""List with suggestions"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .natural_compare import natural_comparison_key

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ["suggestion_list"]


def suggestion_list(input_: str, options: Iterable[str]) -> list[str]:
    """Get list with suggestions for a given input.

    Given an invalid input string and list of valid options, returns a filtered list
    of valid options sorted based on their similarity with the input.
    """
    options_by_distance = {}
    lexical_distance = LexicalDistance(input_)

    threshold = int(len(input_) * 0.4) + 1
    for option in options:
        distance = lexical_distance.measure(option, threshold)
        if distance is not None:
            options_by_distance[option] = distance

    return sorted(
        options_by_distance,
        key=lambda option: (
            options_by_distance.get(option, 0),
            natural_comparison_key(option),
        ),
    )


class LexicalDistance:
    """Computes the lexical distance between strings A and B.

    The "distance" between two strings is given by counting the minimum number of edits
    needed to transform string A into string B. An edit can be an insertion, deletion,
    or substitution of a single character, or a swap of two adjacent characters.

    This distance can be useful for detecting typos in input or sorting.
    """

    _input: str
    _input_lower_case: str | None
    _input_list: list[int] | None
    _rows: list[list[int]]

    def __init__(self, input_: str) -> None:
        self._input = input_
        self._input_lower_case = None
        self._input_list = None
        self._rows = [[], [], []]

    def measure(self, option: str, threshold: int) -> int | None:
        input_ = self._input
        if input_ == option:
            return 0

        option_lower_case = option.lower()

        # Skip lowering an input that is already too long. It cannot get shorter.
        if len(input_) - len(option_lower_case) > threshold:
            return None

        input_lower_case = self._input_lower_case
        if input_lower_case is None:
            input_lower_case = self._input_lower_case = input_.lower()
        # Any case change counts as a single edit
        if input_lower_case == option_lower_case:
            return 1

        # Now check both directions. Lowering can make the input longer
        # (e.g. "\u0130" becomes "i\u0307").
        if abs(len(input_lower_case) - len(option_lower_case)) > threshold:
            return None

        input_list = self._input_list
        if input_list is None:
            input_list = self._input_list = list(map(ord, input_lower_case))
        a, b = list(map(ord, option_lower_case)), input_list
        a_len, b_len = len(a), len(b)
        if a_len < b_len:
            a, b = b, a
            a_len, b_len = b_len, a_len

        rows = self._rows
        missing_cells = b_len + 1 - len(rows[0])
        if missing_cells > 0:
            for row in rows:
                row.extend([0] * missing_cells)
        for j in range(b_len + 1):
            rows[0][j] = j

        for i in range(1, a_len + 1):
            up_row = rows[(i - 1) % 3]
            current_row = rows[i % 3]

            smallest_cell = current_row[0] = i
            for j in range(1, b_len + 1):
                cost = 0 if a[i - 1] == b[j - 1] else 1

                current_cell = min(
                    up_row[j] + 1,  # delete
                    current_row[j - 1] + 1,  # insert
                    up_row[j - 1] + cost,  # substitute
                )

                if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                    # transposition
                    double_diagonal_cell = rows[(i - 2) % 3][j - 2]
                    current_cell = min(current_cell, double_diagonal_cell + 1)

                if current_cell < smallest_cell:  # noqa: PLR1730 (faster than min)
                    smallest_cell = current_cell

                current_row[j] = current_cell

            # Early exit, since distance can't go smaller than smallest element
            # of the previous row.
            if smallest_cell > threshold:
                return None

        distance = rows[a_len % 3][b_len]
        return distance if distance <= threshold else None
