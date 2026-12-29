from typing import Any, List

from pytest import mark, raises

from graphql import graphql_sync
from graphql.error import GraphQLError
from graphql.execution import execute_sync
from graphql.language import parse, parse_value
from graphql.pyutils import SuggestionBudget, Undefined, suggestion_list
from graphql.pyutils.suggestion_budget import current_suggestion_budget
from graphql.type import (
    GraphQLArgument,
    GraphQLEnumType,
    GraphQLField,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
)
from graphql.utilities import build_schema, coerce_input_value, value_from_ast
from graphql.utilities.coerce_input_value import coerce_input_value_impl
from graphql.validation import ValuesOfCorrectTypeRule, validate


class CurrentEnumType(GraphQLEnumType):
    """A custom enum type with the released signatures."""

    def parse_value(  # type: ignore[override]
        self, input_value, hide_suggestions=False
    ):
        return super().parse_value(input_value, hide_suggestions)

    def parse_literal(  # type: ignore[override]
        self, value_node, _variables=None, hide_suggestions=False
    ):
        return super().parse_literal(value_node, _variables, hide_suggestions)


class OldEnumType(GraphQLEnumType):
    """A custom enum type with the signatures from before 3.2.14."""

    def parse_value(self, input_value):  # type: ignore[override]
        return super().parse_value(input_value)

    def parse_literal(self, value_node, _variables=None):  # type: ignore[override]
        return super().parse_literal(value_node, _variables)


def _schema(enum_class) -> GraphQLSchema:
    color = enum_class("Color", {"RED": "red", "BLUE": "blue"})
    arg = GraphQLArgument(GraphQLList(color))
    return GraphQLSchema(
        GraphQLObjectType(
            "Query",
            {"f": GraphQLField(GraphQLString, {"c": arg}, lambda *_, c: repr(c))},
        )
    )


VARIABLE_QUERY = "query ($c: [Color]) { f(c: $c) }"


@mark.parametrize("enum_class", [CurrentEnumType, OldEnumType])
def describe_custom_enum_types():
    def accepts_literals_and_variables(enum_class):
        schema = _schema(enum_class)
        expected: Any = ({"f": "['red', 'blue']"}, None)
        assert graphql_sync(schema, "{ f(c: [RED, BLUE]) }") == expected
        variables = {"c": ["RED", "BLUE"]}
        assert (
            graphql_sync(schema, VARIABLE_QUERY, variable_values=variables) == expected
        )

    def shares_one_suggestion_budget_across_literals(enum_class, monkeypatch):
        spent: List[SuggestionBudget] = []
        spend = SuggestionBudget.spend

        def recording_spend(budget, units):
            if budget not in spent:
                spent.append(budget)
            spend(budget, units)

        monkeypatch.setattr(SuggestionBudget, "spend", recording_spend)
        errors = validate(
            _schema(enum_class),
            parse("{ f(c: [REDD, BLUEE, REDDD]) }"),
            [ValuesOfCorrectTypeRule],
        )
        assert len(errors) == 3
        assert all("Did you mean" in error.message for error in errors)
        assert len(spent) == 1

    def shares_one_suggestion_budget_across_values(enum_class):
        messages: List[str] = []
        coerce_input_value_impl(
            ["red", "red"],
            GraphQLList(enum_class("Color", {"RED": None})),
            lambda _path, _value, error: messages.append(error.message),
            None,
            False,
            SuggestionBudget(8),
        )
        message = "Value 'red' does not exist in 'Color' enum."
        assert messages == [
            message + " Did you mean the enum value 'RED'?",
            message,
        ]

    def does_not_search_for_suggestions_when_errors_are_discarded(
        enum_class, monkeypatch
    ):
        def spend(*_args):  # pragma: no cover
            raise RuntimeError("Unexpected work for suggestions")

        monkeypatch.setattr(SuggestionBudget, "spend", spend)
        schema = _schema(enum_class)
        color = schema.type_map["Color"]
        assert value_from_ast(parse_value("RED"), color) == "red"  # type: ignore
        # without validation
        result = execute_sync(schema, parse("{ f(c: REDD) }"))
        assert result.errors
        assert [error.message for error in result.errors] == [
            "Argument 'c' has invalid value REDD."
        ]

    def coerces_values_in_lists_like_single_values(enum_class):
        def coerce(value, type_):
            errors: List[str] = []
            result = coerce_input_value(
                value, type_, lambda _path, _value, error: errors.append(error.message)
            )
            return result, errors

        color = enum_class("Color", {"RED": 1, "NOTHING": None, "BAD": Undefined})
        for item_type in (color, GraphQLNonNull(color)):
            for value in ("RED", "NOTHING", "BAD", "REDD", 1, None, Undefined):
                item, errors = coerce(value, item_type)
                assert coerce([value], GraphQLList(item_type)) == ([item], errors)

    def parses_literals_in_lists_like_single_literals(enum_class):
        color = enum_class("Color", {"RED": 1, "NOTHING": None, "BAD": Undefined})
        variables = {"known": 2, "nothing": None}
        for item_type in (color, GraphQLNonNull(color)):
            for source in ("RED", "NOTHING", "BAD", "REDD", "1", "null", "$known"):
                node = parse_value(source)
                for values in (None, variables):
                    if source == "$known" and not values:
                        continue
                    item = value_from_ast(node, item_type, values)
                    assert value_from_ast(
                        parse_value(f"[{source}]"), GraphQLList(item_type), values
                    ) == (Undefined if item is Undefined else [item])

    def resets_the_current_suggestion_budget_after_errors(enum_class):
        schema = _schema(enum_class)
        assert validate(schema, parse("{ f(c: REDD) }"))
        with raises(GraphQLError):
            coerce_input_value("REDD", schema.type_map["Color"])  # type: ignore
        assert current_suggestion_budget.get() is None


def describe_custom_enum_types_with_support_for_hiding_suggestions():
    def passes_hide_suggestions():
        schema = _schema(CurrentEnumType)
        message = "Value 'REDD' does not exist in 'Color' enum."
        result = graphql_sync(schema, "{ f(c: REDD) }", hide_suggestions=True)
        assert result.errors
        assert [error.message for error in result.errors] == [message]
        result = graphql_sync(
            schema,
            VARIABLE_QUERY,
            variable_values={"c": "REDD"},
            hide_suggestions=True,
        )
        assert result.errors
        assert [error.message for error in result.errors] == [
            f"Variable '$c' got invalid value 'REDD'; {message}"
        ]

    def uses_the_budget_when_searching_for_suggestions_without_one():
        class SearchingEnumType(GraphQLEnumType):
            def parse_value(self, input_value):  # type: ignore[override]
                names = suggestion_list(input_value, self.values)
                raise GraphQLError(f"Suggestions: {names}.")

        color = SearchingEnumType("Color", {"RED": None})
        messages: List[str] = []
        coerce_input_value_impl(
            ["red", "red"],
            GraphQLList(color),
            lambda _path, _value, error: messages.append(error.message),
            None,
            False,
            SuggestionBudget(8),
        )
        assert messages == ["Suggestions: ['RED'].", "Suggestions: []."]
        # outside of a coercion, every search has its own budget
        for _ in range(2):
            with raises(GraphQLError, match="Suggestions: \\['RED'\\]."):
                color.parse_value("red")

    def prefers_an_explicitly_passed_budget():
        class NestedEnumType(GraphQLEnumType):
            def parse_value(self, input_value):  # type: ignore[override]
                return super().parse_value(input_value, False, SuggestionBudget(0))

        with raises(GraphQLError) as exc_info:
            coerce_input_value("RED_", NestedEnumType("Color", {"RED": None}))
        assert exc_info.value.message.endswith("does not exist in 'Color' enum.")

    def uses_separate_budgets_for_nested_validations():
        inner_schema = build_schema("enum E { RED } type Query { f(e: E): Int }")
        inner_messages: List[str] = []

        class NestingEnumType(GraphQLEnumType):
            def parse_value(self, input_value):  # type: ignore[override]
                errors = validate(inner_schema, parse("{ f(e: REDD) }"))
                inner_messages.extend(error.message for error in errors)
                return super().parse_value(input_value)

        coerce_input_value_impl(
            "RED",
            NestingEnumType("Color", {"RED": None}),
            lambda *_args: None,  # pragma: no cover
            None,
            False,
            SuggestionBudget(0),
        )
        assert inner_messages == [
            "Value 'REDD' does not exist in 'E' enum."
            " Did you mean the enum value 'RED'?"
        ]

    def supports_methods_replaced_on_an_instance():
        color = GraphQLEnumType("Color", {"RED": 1})
        color.parse_value = lambda value: value.lower()  # type: ignore
        color.parse_literal = lambda node: node.value.lower()  # type: ignore
        assert coerce_input_value("RED", color) == "red"
        assert value_from_ast(parse_value("RED"), color) == "red"
        assert coerce_input_value(["RED"], GraphQLList(color)) == ["red"]
