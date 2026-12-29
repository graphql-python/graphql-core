"""Work limit for suggestions"""

from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "DEFAULT_SUGGESTION_BUDGET",
    "NO_SUGGESTIONS",
    "SuggestionBudget",
    "current_suggestion_budget",
    "with_suggestion_budget",
]

# The default amount of work spent on finding suggestions for error messages, shared
# by all errors of a validation, a coercion of variables or an execution. Once it is
# used up, the remaining errors do not contain suggestions. The value is lower than
# in GraphQL.js, since the same work takes more time in Python. It can be raised or
# lowered by assigning to
# ``graphql.pyutils.suggestion_budget.DEFAULT_SUGGESTION_BUDGET``.
DEFAULT_SUGGESTION_BUDGET = 1_000_000


class SuggestionBudgetExceededError(Exception):
    """Internal error raised when a suggestion budget has been exceeded."""

    budget: SuggestionBudget

    def __init__(self, budget: SuggestionBudget) -> None:
        super().__init__("Suggestion budget exceeded")
        self.budget = budget


class SuggestionBudget:
    """Shared work allowance for computing error suggestions.

    Limits the work spent scanning names, computing edit distances, and sorting
    candidates across error suggestions.

    For internal use only.
    """

    __slots__ = ("_remaining",)

    _remaining: int

    def __init__(self, limit: int | None = None) -> None:
        self._remaining = DEFAULT_SUGGESTION_BUDGET if limit is None else limit

    @property
    def exhausted(self) -> bool:
        """Whether no work is allowed any more."""
        return self._remaining <= 0

    def spend(self, units: int) -> None:
        """Spend the given units, raise an error if they are not available."""
        if units > self._remaining:
            self._remaining = 0
            raise SuggestionBudgetExceededError(self)
        self._remaining -= units


# A budget that allows no work, for errors that are discarded anyway.
NO_SUGGESTIONS = SuggestionBudget(0)

# The budget of the running coercion. It is only set while an overridden coercion method
# of a custom enum type is called, which may not support the budget as a parameter. It
# is used by the original methods and by ``suggestion_list()`` when they are called
# without a budget from there.
current_suggestion_budget: ContextVar[SuggestionBudget | None] = ContextVar(
    "current_suggestion_budget", default=None
)


def with_suggestion_budget(
    budget: SuggestionBudget, get_suggestions: Callable[[], list[str]]
) -> list[str]:
    """Return no suggestions if the budget runs out before the list is complete.

    For internal use only.
    """
    if budget.exhausted:
        return []
    try:
        return get_suggestions()
    except SuggestionBudgetExceededError as error:
        if error.budget is not budget:
            raise
        return []
