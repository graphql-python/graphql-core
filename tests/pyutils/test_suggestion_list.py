from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

import pytest

from graphql.pyutils import SuggestionBudget, suggestion_budget, suggestion_list
from graphql.pyutils.suggestion_list import LexicalDistance

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator


def expect_suggestions(
    input_: str, options: Iterable[str], expected: list[str]
) -> None:
    assert suggestion_list(input_, options) == expected


def describe_suggestion_list():
    def returns_results_when_input_is_empty():
        expect_suggestions("", ["a"], ["a"])

    def returns_empty_array_when_there_are_no_options():
        expect_suggestions("input", [], [])

    def reads_each_candidate_name_before_requesting_the_next_candidate():
        requested: list[str] = []

        def candidates() -> Iterator[str]:
            for name in ("grey", "gray"):
                requested.append(name)
                yield name

        expect_suggestions("gray", candidates(), ["gray", "grey"])
        assert requested == ["grey", "gray"]

    def accepts_an_iterable_of_names():
        expect_suggestions("grey", {"grey": 1, "gray": 2}, ["grey", "gray"])
        expect_suggestions("grey", {"grey", "gray"}, ["grey", "gray"])

    def returns_options_with_small_lexical_distance():
        expect_suggestions("greenish", ["green"], ["green"])
        expect_suggestions("green", ["greenish"], ["greenish"])

    def rejects_options_with_distance_that_exceeds_threshold():
        expect_suggestions("aaaa", ["aaab"], ["aaab"])
        expect_suggestions("aaaa", ["aabb"], ["aabb"])
        expect_suggestions("aaaa", ["abbb"], [])

        expect_suggestions("ab", ["ca"], [])

    def skips_preparing_the_input_when_every_option_fails_the_length_check(
        monkeypatch,
    ):
        prepared: list[LexicalDistance] = []

        class RecordingLexicalDistance(LexicalDistance):
            def __init__(self, input_: str) -> None:
                super().__init__(input_)
                prepared.append(self)

        module = import_module("graphql.pyutils.suggestion_list")
        monkeypatch.setattr(module, "LexicalDistance", RecordingLexicalDistance)

        expect_suggestions("watermelon", ["a", "bc"], [])
        assert prepared[-1]._input_lower_case is None  # noqa: SLF001
        expect_suggestions("green", ["a", "watermelon"], [])
        assert prepared[-1]._input_list is None  # noqa: SLF001

    def uses_lowercase_lengths_when_a_character_expands():
        uppercase = "\u0130\u0130\u0130"
        lowercase_with_suffix = "i\u0307i\u0307i\u0307s"
        expect_suggestions(uppercase, [lowercase_with_suffix], [lowercase_with_suffix])
        expect_suggestions(lowercase_with_suffix, [uppercase], [uppercase])

    def returns_options_with_different_case():
        expect_suggestions("verylongstring", ["VERYLONGSTRING"], ["VERYLONGSTRING"])

        expect_suggestions("VERYLONGSTRING", ["verylongstring"], ["verylongstring"])

        expect_suggestions("VERYLONGSTRING", ["VeryLongString"], ["VeryLongString"])

    def handles_input_that_gets_longer_when_lower_cased():
        # "\u0130" (capital I with dot above) lower-cases to two code points
        expect_suggestions("\u0130nput", ["input", "output"], ["input", "output"])
        expect_suggestions("RED\u0130", ["GREEN"], [])

    def returns_options_with_transpositions():
        expect_suggestions("agr", ["arg"], ["arg"])

        expect_suggestions("214365879", ["123456789"], ["123456789"])

    def returns_options_sorted_based_on_lexical_distance():
        expect_suggestions("abc", ["a", "ab", "abc"], ["abc", "ab", "a"])

        expect_suggestions(
            "GraphQl",
            ["graphics", "SQL", "GraphQL", "quarks", "mark"],
            ["GraphQL", "graphics"],
        )

    def returns_options_with_the_same_lexical_distance_sorted_naturally():
        expect_suggestions("a", ["az", "ax", "ay"], ["ax", "ay", "az"])

        expect_suggestions("boo", ["moo", "foo", "zoo"], ["foo", "moo", "zoo"])

        expect_suggestions("abc", ["a1", "a12", "a2"], ["a1", "a2", "a12"])

    def returns_options_sorted_first_by_lexical_distance_then_naturally():
        expect_suggestions(
            "csutomer",
            ["store", "customer", "stomer", "some", "more"],
            ["customer", "stomer", "some", "store"],
        )

    def describe_with_a_suggestion_budget():
        def returns_a_complete_ranking_that_uses_the_exact_budget():
            budget = SuggestionBudget(3)

            assert suggestion_list("a", ["a"], budget) == ["a"]
            assert budget.exhausted

        def discards_partial_rankings_until_the_complete_list_fits_the_budget():
            # Ranking "ab" and "ac" costs 18 units and comparing their distances 1.
            for limit in range(19):
                budget = SuggestionBudget(limit)
                assert suggestion_list("ab", ["ab", "ac"], budget) == []

            budget = SuggestionBudget(19)
            assert suggestion_list("ab", ["ab", "ac"], budget) == ["ab", "ac"]
            assert budget.exhausted

        def propagates_an_error_from_the_candidate_iterator():
            error = RuntimeError("Suggestion budget exceeded")

            def options() -> Iterator[str]:
                yield "a"
                raise error

            with pytest.raises(RuntimeError) as exc_info:
                suggestion_list("a", options())
            assert exc_info.value is error

        def propagates_an_error_from_another_budget():
            other_budget = SuggestionBudget(0)

            def options() -> Iterator[str]:
                other_budget.spend(1)
                yield "a"  # pragma: no cover

            with pytest.raises(Exception, match="Suggestion budget exceeded"):
                suggestion_list("a", options())

        def stops_requesting_candidates_when_the_budget_runs_out():
            def options() -> Iterator[str]:
                yield "a"
                yield "b"
                raise RuntimeError("Unexpected request")  # pragma: no cover

            assert suggestion_list("a", options(), SuggestionBudget(4)) == []

        def skips_later_lookups_that_share_an_exhausted_budget():
            budget = SuggestionBudget(3)
            suggestion_list("a", ["a"], budget)

            assert suggestion_list("a", ["a"], budget) == []
            expect_suggestions("a", ["a"], ["a"])

        def skips_the_cost_of_lowercasing_an_input_that_is_too_long_to_match():
            budget = SuggestionBudget(8)

            assert suggestion_list("watermelon", ["a"], budget) == []
            assert suggestion_list("a", ["a"], budget) == ["a"]

        def skips_a_distant_name_before_computing_edit_distance():
            suggestions = suggestion_list(
                "MergeRequestConnections",
                ["DependencyVulnerability", "MergeRequestConnection"],
                SuggestionBudget(900),
            )

            assert suggestions == ["MergeRequestConnection"]

        def uses_the_default_budget_that_can_be_assigned(monkeypatch):
            assert suggestion_budget.DEFAULT_SUGGESTION_BUDGET == 1_000_000
            monkeypatch.setattr(suggestion_budget, "DEFAULT_SUGGESTION_BUDGET", 2)
            expect_suggestions("a", ["a"], [])
            monkeypatch.setattr(suggestion_budget, "DEFAULT_SUGGESTION_BUDGET", 3)
            expect_suggestions("a", ["a"], ["a"])
