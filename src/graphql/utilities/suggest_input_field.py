"""Suggest input fields"""

from typing import Iterable

from ..pyutils import SuggestionBudget, did_you_mean, suggestion_list

__all__ = ["suggest_input_field"]


def suggest_input_field(
    fields: Iterable[str],
    field_name: str,
    hide_suggestions: bool,
    budget: SuggestionBudget,
) -> str:
    """Get the suggestion text for an unknown input field.

    For internal use only.
    """
    return (
        ""
        if hide_suggestions
        else did_you_mean(suggestion_list(field_name, fields, budget))
    )
