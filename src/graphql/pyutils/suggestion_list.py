"""List with suggestions"""

from collections import Counter
from functools import cmp_to_key
from typing import Counter as CounterType, Dict, Iterable, List, Optional

from .natural_compare import natural_comparison_key
from .suggestion_budget import (
    SuggestionBudget,
    current_suggestion_budget,
    with_suggestion_budget,
)

__all__ = ["suggestion_list"]

# GraphQL.js counts characters in this number of buckets. Python counts them exactly,
# but the work is measured in the same way.
CHARACTER_BUCKETS = 32


def suggestion_list(
    input_: str, options: Iterable[str], budget: Optional[SuggestionBudget] = None
) -> List[str]:
    """Get list with suggestions for a given input.

    Given an invalid input string and list of valid options, returns a filtered list
    of valid options sorted based on their similarity with the input.

    If no budget is given, the one of the running coercion is used, if there is one.
    The list is empty if the budget runs out before it is complete.
    """
    if budget is None:
        # Custom enum types can search for suggestions without passing a budget.
        budget = current_suggestion_budget.get()
    if budget is None:
        budget = SuggestionBudget()
    return with_suggestion_budget(
        budget, lambda: ranked_suggestions(input_, options, budget)
    )


def ranked_suggestions(
    input_: str, options: Iterable[str], budget: SuggestionBudget
) -> List[str]:
    """Get the suggestions for a given input, spending from the given budget."""
    budget.spend(1)
    options_by_distance: Dict[str, int] = {}
    lexical_distance = LexicalDistance(input_)

    threshold = int(len(input_) * 0.4) + 1
    for option in options:
        budget.spend(1 + len(option))
        distance = lexical_distance.measure(option, threshold, budget)
        if distance is not None:
            options_by_distance[option] = distance

    def compare(a: str, b: str) -> int:
        distance_diff = options_by_distance[a] - options_by_distance[b]
        budget.spend(1 if distance_diff else 1 + len(a) + len(b))
        if distance_diff:
            return distance_diff
        key_a, key_b = natural_comparison_key(a), natural_comparison_key(b)
        return (key_a > key_b) - (key_a < key_b)

    return sorted(options_by_distance, key=cmp_to_key(compare))


class LexicalDistance:
    """Computes the lexical distance between strings A and B.

    The "distance" between two strings is given by counting the minimum number of edits
    needed to transform string A into string B. An edit can be an insertion, deletion,
    or substitution of a single character, or a swap of two adjacent characters.

    This distance can be useful for detecting typos in input or sorting.
    """

    _input: str
    _input_lower_case: Optional[str]
    _input_list: Optional[List[int]]
    _input_counts: Optional[CounterType[str]]
    _rows: List[List[int]]

    def __init__(self, input_: str) -> None:
        self._input = input_
        self._input_lower_case = None
        self._input_list = None
        self._input_counts = None
        self._rows = [[], [], []]

    def measure(
        self, option: str, threshold: int, budget: SuggestionBudget
    ) -> Optional[int]:
        input_ = self._input
        if input_ == option:
            return 0

        option_lower_case = option.lower()

        # Skip lowering an input that is already too long. It cannot get shorter.
        if len(input_) - len(option_lower_case) > threshold:
            return None

        input_lower_case = self._input_lower_case
        if input_lower_case is None:
            budget.spend(len(input_))
            input_lower_case = self._input_lower_case = input_.lower()
        # Any case change counts as a single edit
        if input_lower_case == option_lower_case:
            return 1

        # Now check both directions. Lowering can make the input longer
        # (e.g. "\u0130" becomes "i\u0307").
        if abs(len(input_lower_case) - len(option_lower_case)) > threshold:
            return None

        # For small matrices, skip the character count check. Counting the characters
        # can cost more than computing the edit distance directly.
        if len(input_lower_case) * len(
            option_lower_case
        ) > CHARACTER_BUCKETS and not self.has_enough_matching_characters(
            input_lower_case, option_lower_case, threshold, budget
        ):
            return None

        budget.spend(min(len(input_lower_case), len(option_lower_case)) + 1)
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
            budget.spend(b_len + 1)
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

                if current_cell < smallest_cell:
                    smallest_cell = current_cell

                current_row[j] = current_cell

            # Early exit, since distance can't go smaller than smallest element
            # of the previous row.
            if smallest_cell > threshold:
                return None

        distance = rows[a_len % 3][b_len]
        return distance if distance <= threshold else None

    def has_enough_matching_characters(
        self, input_: str, option: str, threshold: int, budget: SuggestionBudget
    ) -> bool:
        """Check whether the number of unmatched characters is within the threshold."""
        input_counts = self._input_counts
        if input_counts is None:
            budget.spend(2 * CHARACTER_BUCKETS + len(input_))
            input_counts = self._input_counts = Counter(input_)

        budget.spend(CHARACTER_BUCKETS + len(option))
        # The excess input length requires deletions. Each unmatched option
        # character requires another edit, and transpositions preserve counts.
        unmatched = Counter(option) - input_counts
        min_edits = max(0, len(input_) - len(option)) + sum(unmatched.values())
        return min_edits <= threshold
