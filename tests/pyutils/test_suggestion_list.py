from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

from graphql.pyutils import suggestion_list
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
