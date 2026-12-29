"""Tests for custom enum types that override the input coercion methods.

These tests are specific to GraphQL-core. In JavaScript, additional arguments are
ignored by methods that do not support them, while in Python they raise a TypeError.
"""

from __future__ import annotations

from typing import Any

import pytest

from graphql import graphql_sync
from graphql.error import GraphQLError
from graphql.execution import execute_sync
from graphql.language import EnumValueNode, StringValueNode, parse, parse_value
from graphql.pyutils import (
    SuggestionBudget,
    Undefined,
    did_you_mean,
    suggestion_budget,
    suggestion_list,
)
from graphql.pyutils.suggestion_budget import current_suggestion_budget
from graphql.type import (
    GraphQLArgument,
    GraphQLDefaultInput,
    GraphQLEnumType,
    GraphQLField,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
    validate_schema,
)
from graphql.utilities import (
    coerce_input_literal,
    coerce_input_value,
    value_from_ast,
)


class EnumWithReleasedSignature(GraphQLEnumType):
    """Enum type using the signature of GraphQL-core 3.3.0."""

    def coerce_input_value(  # type: ignore[override]
        self, input_value: Any, hide_suggestions: bool = False
    ) -> Any:
        return super().coerce_input_value(input_value, hide_suggestions)

    def coerce_input_literal(  # type: ignore[override]
        self, value_node: Any, hide_suggestions: bool = False
    ) -> Any:
        return super().coerce_input_literal(value_node, hide_suggestions)


class EnumWithOldSignature(GraphQLEnumType):
    """Enum type without support for hiding suggestions."""

    def coerce_input_value(self, input_value: Any) -> Any:  # type: ignore[override]
        return super().coerce_input_value(input_value)

    def coerce_input_literal(self, value_node: Any) -> Any:  # type: ignore[override]
        return super().coerce_input_literal(value_node)


enum_classes = pytest.mark.parametrize(
    "enum_class", [GraphQLEnumType, EnumWithReleasedSignature, EnumWithOldSignature]
)

HINT = " Did you mean the enum value 'RED'?"


def build_enum_schema(enum_class: type[GraphQLEnumType]) -> GraphQLSchema:
    color = enum_class("Color", {"RED": 1, "BLUE": 2})
    args = {
        "color": GraphQLArgument(color),
        "colors": GraphQLArgument(GraphQLList(color)),
    }
    return GraphQLSchema(
        GraphQLObjectType(
            "Query",
            {
                "f": GraphQLField(
                    GraphQLString,
                    args=args,
                    resolve=lambda *_args, **kwargs: repr(kwargs),
                )
            },
        )
    )


@pytest.fixture
def spent(monkeypatch) -> list[int]:
    """Record the spent units, with a default budget that allows one suggestion."""
    units: list[int] = []
    spend = SuggestionBudget.spend

    def recording_spend(self: SuggestionBudget, spent_units: int) -> None:
        spend(self, spent_units)
        units.append(spent_units)

    monkeypatch.setattr(SuggestionBudget, "spend", recording_spend)
    monkeypatch.setattr(suggestion_budget, "DEFAULT_SUGGESTION_BUDGET", 80)
    return units


def hints(errors: Any) -> list[bool]:
    return ["Did you mean" in error.message for error in errors]


def describe_custom_enum_types():
    @enum_classes
    def coerce_literals_and_variables(enum_class):
        schema = build_enum_schema(enum_class)
        expected = {"f": "{'color': 1, 'colors': [1, 2]}"}

        result = graphql_sync(schema, "{ f(color: RED, colors: [RED, BLUE]) }")
        assert result == (expected, None)

        result = graphql_sync(
            schema,
            "query ($c: Color, $cs: [Color]) { f(color: $c, colors: $cs) }",
            variable_values={"c": "RED", "cs": ["RED", "BLUE"]},
        )
        assert result == (expected, None)

    @enum_classes
    def suggest_values_in_errors(enum_class):
        schema = build_enum_schema(enum_class)
        message = "Value 'REDD' does not exist in 'Color' enum." + HINT

        result = graphql_sync(schema, "{ f(color: REDD) }")
        assert result.errors == [{"message": message, "locations": [(1, 12)]}]
        result = graphql_sync(
            schema,
            "query ($c: Color) { f(color: $c) }",
            variable_values={"c": "REDD"},
        )
        assert result.errors
        assert result.errors[0].message == (
            "Variable '$c' has invalid value: " + message
        )

    @pytest.mark.parametrize("enum_class", [GraphQLEnumType, EnumWithReleasedSignature])
    def pass_hide_suggestions_when_supported(enum_class, spent):
        schema = build_enum_schema(enum_class)

        result = graphql_sync(schema, "{ f(color: REDD) }", hide_suggestions=True)
        assert hints(result.errors) == [False]
        result = graphql_sync(
            schema,
            "query ($c: Color) { f(color: $c) }",
            variable_values={"c": "REDD"},
            hide_suggestions=True,
        )
        assert hints(result.errors) == [False]

        color = enum_class("Color", {"RED": 1})
        with pytest.raises(GraphQLError) as exc_info:
            color.parse_value("REDD", True)
        assert hints([exc_info.value]) == [False]
        with pytest.raises(GraphQLError) as exc_info:
            color.parse_literal(parse_value("REDD"), None, True)
        assert hints([exc_info.value]) == [False]
        assert spent == []

    @enum_classes
    def support_the_legacy_parse_methods(enum_class):
        color = enum_class("Color", {"RED": 1})

        assert color.parse_value("RED") == 1
        assert color.parse_literal(parse_value("RED")) == 1
        assert value_from_ast(parse_value("RED"), color) == 1
        for parse_name in (
            lambda: color.parse_value("REDD"),
            lambda: color.parse_literal(parse_value("REDD")),
        ):
            with pytest.raises(Exception, match="Did you mean the enum value 'RED'"):
                parse_name()

    @enum_classes
    def share_the_budget_across_literals(enum_class, spent):
        schema = build_enum_schema(enum_class)

        result = graphql_sync(schema, "{ f(colors: [REDD, REDD, REDD, REDD]) }")
        assert hints(result.errors) == [True, False, False, False]
        assert 0 < sum(spent) <= 80

    @enum_classes
    def share_the_budget_across_variables(enum_class, spent):
        schema = build_enum_schema(enum_class)

        result = graphql_sync(
            schema,
            "query ($a: [Color], $b: Color) { f(colors: $a, color: $b) }",
            variable_values={"a": ["REDD", "REDD", "REDD"], "b": "REDD"},
        )
        assert hints(result.errors) == [True, False, False, False]
        assert 0 < sum(spent) <= 80

    @enum_classes
    def share_the_budget_when_executing_without_validation(enum_class, spent):
        schema = build_enum_schema(enum_class)

        fields = " ".join(f"f{i}: f(color: REDD)" for i in range(4))
        result = execute_sync(schema, parse(f"{{ {fields} }}"))
        assert hints(result.errors) == [True, False, False, False]
        assert 0 < sum(spent) <= 80

    @enum_classes
    def share_the_budget_across_schema_defaults(enum_class, spent):
        color = enum_class("Color", {"RED": 1, "BLUE": 2})
        red = StringValueNode(value="RED")
        defaults = [GraphQLDefaultInput("REDD")] * 2 + [
            GraphQLDefaultInput(literal=node)
            for node in (EnumValueNode(value="REDD"), red)
        ]
        args = {
            f"arg{i}": GraphQLArgument(color, default=default)
            for i, default in enumerate(defaults)
        }
        field = GraphQLField(GraphQLString, args=args)
        errors = validate_schema(
            GraphQLSchema(GraphQLObjectType("Query", {"f": field}))
        )
        assert hints(errors) == [True, False, False, False]
        assert 0 < sum(spent) <= 80

    @enum_classes
    def do_not_compute_suggestions_for_discarded_errors(enum_class, spent):
        color = enum_class("Color", {"RED": 1})

        assert coerce_input_value("REDD", color) is Undefined
        assert coerce_input_literal(parse_value("REDD"), color) is Undefined
        assert value_from_ast(parse_value("REDD"), color) is Undefined
        assert spent == []

    @enum_classes
    def coerce_lists_like_single_values(enum_class):
        color = enum_class("Color", {"RED": 1, "NOTHING": None, "BAD": Undefined})
        for item_type in (color, GraphQLNonNull(color)):
            for value in ("RED", "NOTHING", "BAD", "REDD", 1, None, Undefined):
                item = coerce_input_value(value, item_type)
                assert coerce_input_value(["RED", value], GraphQLList(item_type)) == (
                    Undefined if item is Undefined else [1, item]
                )

    def share_the_budget_when_computing_their_own_suggestions(spent):
        class EnumWithOwnSuggestions(GraphQLEnumType):
            def coerce_input_value(self, input_value):  # type: ignore[override]
                if input_value not in self.values:
                    names = suggestion_list(input_value, self.values)
                    raise GraphQLError(f"Unknown {input_value}.{did_you_mean(names)}")
                return self.values[input_value].value

        schema = build_enum_schema(EnumWithOwnSuggestions)
        result = graphql_sync(
            schema,
            "query ($a: [Color]) { f(colors: $a) }",
            variable_values={"a": ["REDD", "RED", "REDD", "REDD"]},
        )
        assert hints(result.errors) == [True, False, False]
        assert 0 < sum(spent) <= 80

        # Every call has its own budget when no coercion is running.
        for _ in range(2):
            assert suggestion_list("REDD", ["RED", "BLUE"]) == ["RED"]

    def support_methods_replaced_on_an_instance():
        color = GraphQLEnumType("Color", {"RED": 1})
        color.coerce_input_value = lambda value: value.lower()  # type: ignore
        assert coerce_input_value("RED", color) == "red"
        assert coerce_input_value(["RED"], GraphQLList(color)) == ["red"]

    def provide_the_budget_only_during_the_call_and_prefer_an_explicit_budget():
        budgets: list[Any] = []

        class RecordingEnum(GraphQLEnumType):
            def coerce_input_value(self, input_value):  # type: ignore[override]
                budgets.append(current_suggestion_budget.get())
                if input_value == "FAIL":
                    raise RuntimeError("Cannot coerce")
                budget = SuggestionBudget(0) if input_value == "REDD" else None
                return super().coerce_input_value(input_value, False, budget)

        schema = build_enum_schema(RecordingEnum)
        result = graphql_sync(
            schema,
            "query ($c: [Color]) { f(colors: $c) }",
            variable_values={"c": ["FAIL", "REDD", "BLUEE"]},
        )
        assert hints(result.errors) == [False, False, True]
        assert all(isinstance(budget, SuggestionBudget) for budget in budgets)
        assert current_suggestion_budget.get() is None

        color = RecordingEnum("Color", {"RED": 1})
        with pytest.raises(Exception, match="Did you mean the enum value 'RED'"):
            color.coerce_input_value("REDDD")
        assert budgets[-1] is None
