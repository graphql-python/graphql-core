from __future__ import annotations

from importlib import import_module
from math import nan
from typing import TYPE_CHECKING, Any

from graphql.execution.get_variable_signature import GraphQLVariableSignature
from graphql.execution.values import (
    FragmentVariableValues,
    FragmentVariableValueSource,
    VariableValues,
    get_variable_values,
)
from graphql.language import Node, TokenKind, parse_value
from graphql.language.parser import Parser
from graphql.language.printer import print_for_error
from graphql.pyutils import SuggestionBudget, Undefined, inspect
from graphql.type import (
    GraphQLDefaultInput,
    GraphQLEnumType,
    GraphQLInputField,
    GraphQLInputObjectType,
    GraphQLInputType,
    GraphQLInt,
    GraphQLList,
    GraphQLNonNull,
    GraphQLScalarType,
    GraphQLSchema,
)
from graphql.utilities import validate_input_literal, validate_input_value

if TYPE_CHECKING:
    from graphql.error import GraphQLError


def describe_validate_input_value():
    def _test(
        input_value: Any,
        type_: GraphQLInputType,
        expected: Any,
        hide_suggestions: bool = False,
    ) -> None:
        errors: list[dict[str, Any]] = []

        def on_error(error: GraphQLError, path: list[str | int]) -> None:
            errors.append({"error": error.message, "path": path})

        validate_input_value(input_value, type_, on_error, hide_suggestions)
        assert errors == expected

    def describe_for_graphql_non_null():
        TestNonNull = GraphQLNonNull(GraphQLInt)

        def returns_no_error_for_non_null_value():
            _test(1, TestNonNull, [])

        def returns_an_error_for_undefined_value():
            _test(
                Undefined,
                TestNonNull,
                [
                    {
                        "error": "Expected a value of non-null type 'Int!'"
                        " to be provided.",
                        "path": [],
                    }
                ],
            )

        def returns_an_error_for_null_value():
            _test(
                None,
                TestNonNull,
                [
                    {
                        "error": "Expected value of non-null type 'Int!'"
                        " not to be None.",
                        "path": [],
                    }
                ],
            )

    def describe_for_graphql_scalar():
        def _coerce_input_value(input_value):
            assert isinstance(input_value, dict)
            error = input_value.get("error")
            if error is not None:
                raise ValueError(error)
            return input_value.get("value", Undefined)

        TestScalar = GraphQLScalarType(
            "TestScalar", coerce_input_value=_coerce_input_value
        )

        def returns_no_error_for_valid_input():
            _test({"value": 1}, TestScalar, [])

        def does_not_pass_hide_suggestions_to_coerce_input_value():
            calls: list[tuple] = []

            def coerce_input_value(*args: Any) -> Any:
                calls.append(args)
                return args[0]

            scalar = GraphQLScalarType(
                "CustomScalar", coerce_input_value=coerce_input_value
            )
            _test(1, scalar, [], True)
            assert calls == [(1,)]

        def returns_no_error_for_null_result():
            _test({"value": None}, TestScalar, [])

        Choice = GraphQLInputObjectType(
            "Choice",
            {
                "foo": GraphQLInputField(TestScalar),
                "bar": GraphQLInputField(TestScalar),
            },
            is_one_of=True,
        )
        choice_message = (
            "Within OneOf Input Object type 'Choice', exactly one field must be"
            " specified, and the value for that field must be non-null."
        )

        def rejects_a_null_result_for_a_one_of_field():
            _test(
                {"foo": {"value": None}},
                Choice,
                [{"error": choice_message, "path": ["foo"]}],
            )

        def reports_only_the_field_count_error_when_both_fields_coerce_to_null():
            _test(
                {"foo": {"value": None}, "bar": {"value": None}},
                Choice,
                [{"error": choice_message, "path": []}],
            )

        def returns_no_error_for_nan_result():
            _test({"value": nan}, TestScalar, [])

        def omits_the_error_cause_when_coercion_returns_undefined():
            causes: list[Any] = []
            validate_input_value(
                {}, TestScalar, lambda error, _path: causes.append(error.cause)
            )
            assert causes == [None]

        def returns_an_error_for_undefined_result():
            _test(
                {"value": Undefined},
                TestScalar,
                [
                    {
                        "error": "Expected value of type 'TestScalar',"
                        " found: {'value': Undefined}.",
                        "path": [],
                    }
                ],
            )

        def reports_an_exception_that_cannot_be_converted_to_a_string():
            class FaultyError(Exception):
                def __str__(self) -> str:
                    raise RuntimeError("Cannot format")

            def coerce_input_value(_value: Any) -> Any:
                raise FaultyError

            scalar = GraphQLScalarType(
                "TestScalar", coerce_input_value=coerce_input_value
            )
            _test(
                1,
                scalar,
                [
                    {
                        "error": "Expected value of type 'TestScalar', found: 1.",
                        "path": [],
                    }
                ],
            )

        def reports_an_error_raised_by_a_scalar():
            input_value = {"error": "Some error message."}
            _test(
                input_value,
                TestScalar,
                [
                    {
                        "error": "Expected value of type 'TestScalar',"
                        " but encountered error 'Some error message.';"
                        " found: {'error': 'Some error message.'}.",
                        "path": [],
                    }
                ],
            )

    def describe_for_graphql_enum():
        TestEnum = GraphQLEnumType(
            "TestEnum", {"FOO": "InternalFoo", "BAR": 123_456_789}
        )

        def returns_no_error_for_a_known_enum_name():
            _test("FOO", TestEnum, [])
            _test("BAR", TestEnum, [])

        def returns_an_error_for_unknown_enum_value():
            _test(
                "UNKNOWN",
                TestEnum,
                [
                    {
                        "error": "Value 'UNKNOWN' does not exist in 'TestEnum' enum.",
                        "path": [],
                    }
                ],
            )

        def returns_an_error_for_misspelled_enum_value():
            _test(
                "foo",
                TestEnum,
                [
                    {
                        "error": "Value 'foo' does not exist in 'TestEnum' enum."
                        " Did you mean the enum value 'FOO'?",
                        "path": [],
                    }
                ],
            )

        def returns_an_error_for_misspelled_enum_value_no_suggestions():
            _test(
                "foo",
                TestEnum,
                [
                    {
                        "error": "Value 'foo' does not exist in 'TestEnum' enum.",
                        "path": [],
                    }
                ],
                True,
            )

        def returns_an_error_for_incorrect_value_type():
            _test(
                123,
                TestEnum,
                [
                    {
                        "error": "Enum 'TestEnum' cannot represent"
                        " non-string value: 123.",
                        "path": [],
                    }
                ],
            )

            _test(
                {"field": "value"},
                TestEnum,
                [
                    {
                        "error": "Enum 'TestEnum' cannot represent non-string value:"
                        " {'field': 'value'}.",
                        "path": [],
                    }
                ],
            )

        def reports_thrown_non_graphql_error():
            def _coerce_input_value(_input_value):
                raise RuntimeError("Not an error object.")

            TestThrowScalar = GraphQLScalarType(
                "TestScalar", coerce_input_value=_coerce_input_value
            )

            _test(
                {},
                TestThrowScalar,
                [
                    {
                        "error": "Expected value of type 'TestScalar',"
                        " but encountered error 'Not an error object.';"
                        " found: {}.",
                        "path": [],
                    }
                ],
            )

        def shares_the_suggestion_budget_within_and_across_values():
            budget = SuggestionBudget(50)
            messages: list[str] = []
            for _ in range(3):
                validate_input_value(
                    ["FOOO", "FOOO"],
                    GraphQLList(TestEnum),
                    lambda error, _path: messages.append(error.message),
                    suggestion_budget=budget,
                )
            hints = ["Did you mean" in message for message in messages]
            assert hints == [True] + [False] * 5

    def describe_for_graphql_input_object():
        TestInputObject = GraphQLInputObjectType(
            "TestInputObject",
            lambda: {
                "foo": GraphQLInputField(GraphQLNonNull(GraphQLInt)),
                "bar": GraphQLInputField(GraphQLInt),
                "nested": GraphQLInputField(TestInputObject),
            },
        )

        def returns_no_error_for_a_valid_input():
            _test({"foo": 123}, TestInputObject, [])

        def returns_an_error_for_a_non_object_type():
            _test(
                123,
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " to be an object, found: 123.",
                        "path": [],
                    }
                ],
            )

        def returns_an_error_for_an_invalid_field():
            _test(
                {"foo": nan},
                TestInputObject,
                [
                    {
                        "error": "Int cannot represent non-integer value: nan",
                        "path": ["foo"],
                    }
                ],
            )

        def returns_multiple_errors_for_multiple_invalid_fields():
            _test(
                {"foo": "abc", "bar": "def"},
                TestInputObject,
                [
                    {
                        "error": "Int cannot represent non-integer value: 'abc'",
                        "path": ["foo"],
                    },
                    {
                        "error": "Int cannot represent non-integer value: 'def'",
                        "path": ["bar"],
                    },
                ],
            )

        def returns_error_for_a_missing_required_field():
            _test(
                {"bar": 123},
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " to include required field 'foo', found: {'bar': 123}.",
                        "path": [],
                    }
                ],
            )

        def returns_error_for_an_unknown_field():
            _test(
                {"foo": 123, "unknownField": 123},
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " not to include unknown field 'unknownField',"
                        " found: {'foo': 123, 'unknownField': 123}.",
                        "path": [],
                    }
                ],
            )

        def limits_the_size_of_the_printed_object_in_each_error():
            unknown = {f"field{i}": ["x" * 200] * 10 for i in range(10)}
            messages: list[str] = []
            validate_input_value(
                unknown,
                TestInputObject,
                lambda error, _path: messages.append(error.message),
            )
            assert len(messages) == 11
            preview = inspect(unknown)
            assert len(preview) > 10_000
            for message in messages:
                assert message.endswith(f"found: {preview[:1000]}....")

        def returns_error_for_an_unknown_field_that_is_not_a_string():
            _test(
                {"foo": 1, 2: 3},
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " not to include unknown field '2',"
                        " found: {'foo': 1, 2: 3}.",
                        "path": [],
                    }
                ],
            )

        def ignores_unknown_fields_with_undefined_values():
            _test({"foo": 123, "unknownField": Undefined}, TestInputObject, [])

        def returns_error_when_supplied_with_an_array():
            _test(
                [{"foo": 123}, {"bar": 456}],
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " to be an object,"
                        " found: [{'foo': 123}, {'bar': 456}].",
                        "path": [],
                    }
                ],
            )

        def returns_error_when_a_nested_input_object_is_supplied_with_an_array():
            _test(
                {"foo": 123, "nested": [{"foo": 123}, {"bar": 456}]},
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " to be an object,"
                        " found: [{'foo': 123}, {'bar': 456}].",
                        "path": ["nested"],
                    }
                ],
            )

        def returns_error_for_a_misspelled_field():
            _test(
                {"foo": 123, "bart": 123},
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " not to include unknown field 'bart'."
                        " Did you mean 'bar'?"
                        " Found: {'foo': 123, 'bart': 123}.",
                        "path": [],
                    }
                ],
            )

        def returns_error_for_a_misspelled_field_no_suggestions():
            _test(
                {"foo": 123, "bart": 123},
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " not to include unknown field 'bart',"
                        " found: {'foo': 123, 'bart': 123}.",
                        "path": [],
                    }
                ],
                True,
            )

        def returns_error_for_a_misspelled_field_that_gets_longer_when_lower_cased():
            # "\u0130" lower-cases to two code points, so the lower-cased name is
            # longer than the name itself, and the field "nested" is longer still.
            _test(
                {"foo": 123, "bar\u0130": 123},
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " not to include unknown field 'bar\u0130'."
                        " Did you mean 'bar'?"
                        " Found: {'foo': 123, 'bar\u0130': 123}.",
                        "path": [],
                    }
                ],
            )

    def describe_for_graphql_input_object_with_default_value():
        def _make_test_input_object(default_value):
            return GraphQLInputObjectType(
                "TestInputObject",
                {
                    "foo": GraphQLInputField(
                        GraphQLScalarType("TestScalar"),
                        default=GraphQLDefaultInput(value=default_value),
                    )
                },
            )

        def no_error_for_valid_input_value():
            _test({"foo": 5}, _make_test_input_object(7), [])

        def no_error_for_object_with_default_value():
            _test({}, _make_test_input_object(7), [])

        def no_error_for_null_as_value():
            _test({}, _make_test_input_object(None), [])

        def no_error_for_nan_as_value():
            _test({}, _make_test_input_object(nan), [])

    def describe_for_graphql_input_object_that_is_one_of():
        TestInputObject = GraphQLInputObjectType(
            "TestInputObject",
            {
                "foo": GraphQLInputField(GraphQLInt),
                "bar": GraphQLInputField(GraphQLInt),
            },
            is_one_of=True,
        )

        def no_error_for_a_valid_input():
            _test({"foo": 123}, TestInputObject, [])

        def returns_error_if_more_than_one_field_is_specified():
            _test(
                {"foo": 123, "bar": None},
                TestInputObject,
                [
                    {
                        "error": "Within OneOf Input Object type"
                        " 'TestInputObject', exactly one field must be"
                        " specified, and the value for that field"
                        " must be non-null.",
                        "path": [],
                    }
                ],
            )

        def reports_only_the_field_count_error_when_the_first_field_is_null():
            _test(
                {"foo": None, "bar": 123},
                TestInputObject,
                [
                    {
                        "error": "Within OneOf Input Object type"
                        " 'TestInputObject', exactly one field must be"
                        " specified, and the value for that field"
                        " must be non-null.",
                        "path": [],
                    }
                ],
            )

        def does_not_count_undefined_keys_as_provided():
            _test({"foo": 123, "bar": Undefined}, TestInputObject, [])

        def returns_error_if_the_one_field_is_null():
            _test(
                {"bar": None},
                TestInputObject,
                [
                    {
                        "error": "Within OneOf Input Object type"
                        " 'TestInputObject', exactly one field must be"
                        " specified, and the value for that field"
                        " must be non-null.",
                        "path": ["bar"],
                    }
                ],
            )

        def returns_error_for_an_invalid_field():
            _test(
                {"foo": nan},
                TestInputObject,
                [
                    {
                        "error": "Int cannot represent non-integer value: nan",
                        "path": ["foo"],
                    }
                ],
            )

        def returns_multiple_errors_for_multiple_invalid_fields():
            _test(
                {"foo": "abc", "bar": "def"},
                TestInputObject,
                [
                    {
                        "error": "Int cannot represent non-integer value: 'abc'",
                        "path": ["foo"],
                    },
                    {
                        "error": "Int cannot represent non-integer value: 'def'",
                        "path": ["bar"],
                    },
                    {
                        "error": "Within OneOf Input Object type"
                        " 'TestInputObject', exactly one field must be"
                        " specified, and the value for that field"
                        " must be non-null.",
                        "path": [],
                    },
                ],
            )

        def returns_error_for_an_unknown_field():
            _test(
                {"foo": 123, "unknownField": 123},
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " not to include unknown field 'unknownField',"
                        " found: {'foo': 123, 'unknownField': 123}.",
                        "path": [],
                    },
                ],
            )

        def returns_error_for_a_misspelled_field():
            _test(
                {"bart": 123},
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " not to include unknown field 'bart'."
                        " Did you mean 'bar'? Found: {'bart': 123}.",
                        "path": [],
                    },
                    {
                        "error": "Within OneOf Input Object type"
                        " 'TestInputObject', exactly one field must be"
                        " specified, and the value for that field"
                        " must be non-null.",
                        "path": [],
                    },
                ],
            )

        def returns_error_for_a_misspelled_field_no_suggestions():
            _test(
                {"bart": 123},
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " not to include unknown field 'bart',"
                        " found: {'bart': 123}.",
                        "path": [],
                    },
                    {
                        "error": "Within OneOf Input Object type"
                        " 'TestInputObject', exactly one field must be"
                        " specified, and the value for that field"
                        " must be non-null.",
                        "path": [],
                    },
                ],
                True,
            )

    def describe_for_graphql_list():
        TestList = GraphQLList(GraphQLInt)

        def returns_no_error_for_a_valid_input():
            _test([1, 2, 3], TestList, [])

        def returns_no_error_for_a_valid_iterable_input():
            def list_generator():
                yield 1
                yield 2
                yield 3

            _test(list_generator(), TestList, [])

        def returns_an_error_for_an_invalid_input():
            _test(
                [1, "b", True, 4],
                TestList,
                [
                    {
                        "error": "Int cannot represent non-integer value: 'b'",
                        "path": [1],
                    },
                    {
                        "error": "Int cannot represent non-integer value: True",
                        "path": [2],
                    },
                ],
            )

        def returns_an_error_for_an_invalid_iterable_input():
            def list_generator():
                yield 1
                yield "b"
                yield True
                yield 4

            _test(
                list_generator(),
                TestList,
                [
                    {
                        "error": "Int cannot represent non-integer value: 'b'",
                        "path": [1],
                    },
                    {
                        "error": "Int cannot represent non-integer value: True",
                        "path": [2],
                    },
                ],
            )

        def no_error_for_a_list_for_a_non_list_value():
            _test(42, TestList, [])

        def returns_an_error_for_a_non_list_invalid_value():
            _test(
                "INVALID",
                TestList,
                [
                    {
                        "error": "Int cannot represent non-integer value: 'INVALID'",
                        "path": [],
                    }
                ],
            )

        def no_error_for_null_for_a_null_value():
            _test(None, TestList, [])

    def describe_for_nested_graphql_list():
        TestNestedList = GraphQLList(GraphQLList(GraphQLInt))

        def no_error_for_a_valid_input():
            _test([[1], [2, 3]], TestNestedList, [])

        def no_error_for_a_list_for_a_non_list_value():
            _test(42, TestNestedList, [])

        def no_error_for_null_for_a_null_value():
            _test(None, TestNestedList, [])

        def no_error_for_nested_lists_for_nested_non_list_values():
            _test([1, 2, 3], TestNestedList, [])

        def no_error_for_nested_null_for_nested_null_values():
            _test([42, [None], None], TestNestedList, [])


def describe_custom_enum_types_with_overridden_methods():
    def supports_methods_without_a_suggestion_budget():
        class CustomEnumType(GraphQLEnumType):
            def coerce_input_value(  # type: ignore[override]
                self, input_value, hide_suggestions=False
            ):
                return super().coerce_input_value(input_value, hide_suggestions)

            def coerce_input_literal(  # type: ignore[override]
                self, value_node, hide_suggestions=False
            ):
                return super().coerce_input_literal(value_node, hide_suggestions)

        color = CustomEnumType("Color", {"RED": 1})
        messages: list[str] = []

        def on_error(error: GraphQLError, _path: list[str | int]) -> None:
            messages.append(error.message)

        for name in ("RED", "REDD"):
            validate_input_value(name, color, on_error)
            validate_input_literal(parse_value(name), color, on_error)
        message = (
            "Value 'REDD' does not exist in 'Color' enum."
            " Did you mean the enum value 'RED'?"
        )
        assert messages == [message] * 2


def describe_validate_input_literal():
    def _test(
        input_value: str,
        type_: GraphQLInputType,
        expected: Any,
        variable_values: VariableValues | None = None,
        hide_suggestions: bool = False,
    ) -> None:
        errors: list[dict[str, Any]] = []

        def on_error(error: GraphQLError, path: list[str | int]) -> None:
            errors.append({"error": error.message, "path": path})

        validate_input_literal(
            parse_value(input_value),
            type_,
            on_error,
            variable_values,
            None,
            hide_suggestions,
        )
        assert errors == expected

    def _test_with_variables(
        variable_defs: str,
        values: dict[str, Any],
        input_value: str,
        type_: GraphQLInputType,
        expected: Any,
    ) -> None:
        parser = Parser(variable_defs)
        parser.expect_token(TokenKind.SOF)
        variable_values = get_variable_values(
            GraphQLSchema(types=[GraphQLInt]),
            parser.parse_variable_definitions() or (),
            values,
        )
        assert not isinstance(variable_values, list)
        _test(input_value, type_, expected, variable_values)

    def ignores_variables_statically():
        TestNonNull = GraphQLNonNull(GraphQLInt)
        _test("$var", TestNonNull, [])

    def uses_fragment_variable_values_when_present():
        # When a variable is provided by fragment variable values, those are
        # scoped in preference to the operation variable values.
        signature = GraphQLVariableSignature("var", GraphQLInt, None)
        fragment_variable_values = FragmentVariableValues(
            sources={"var": FragmentVariableValueSource(signature)},
            coerced={},
        )
        errors: list[dict[str, Any]] = []
        validate_input_literal(
            parse_value("$var"),
            GraphQLNonNull(GraphQLInt),
            lambda error, path: errors.append({"error": error.message, "path": path}),
            None,
            fragment_variable_values,
        )
        assert errors == [
            {
                "error": "Expected variable '$var' provided to type 'Int!'"
                " to provide a runtime value.",
                "path": [],
            }
        ]

    def truncates_variable_names_in_runtime_non_null_errors():
        prefix = "V" * 100
        name = prefix + "X"
        type_ = GraphQLNonNull(GraphQLInt)
        _test_with_variables(
            f"(${name}: Int)",
            {name: None},
            f"${name}",
            type_,
            [
                {
                    "error": f"Expected variable '${prefix}...' provided"
                    " to non-null type 'Int!' not to be None.",
                    "path": [],
                }
            ],
        )
        _test_with_variables(
            f"(${name}: Int)",
            {},
            f"${name}",
            type_,
            [
                {
                    "error": f"Expected variable '${prefix}...' provided"
                    " to type 'Int!' to provide a runtime value.",
                    "path": [],
                }
            ],
        )

    def returns_an_error_for_null_variables_for_non_nullable_types():
        TestNonNull = GraphQLNonNull(GraphQLInt)
        _test_with_variables(
            "($var: Int)",
            {"var": None},
            "$var",
            TestNonNull,
            [
                {
                    "error": "Expected variable '$var' provided to non-null type"
                    " 'Int!' not to be None.",
                    "path": [],
                }
            ],
        )

    def describe_for_graphql_non_null():
        TestNonNull = GraphQLNonNull(GraphQLInt)

        def returns_no_error_for_non_null_value():
            _test("1", TestNonNull, [])

        def returns_an_error_for_null_value():
            _test(
                "null",
                TestNonNull,
                [
                    {
                        "error": "Expected value of non-null type 'Int!'"
                        " not to be None.",
                        "path": [],
                    }
                ],
            )

    def describe_for_graphql_scalar():
        def _coerce_input_value(input_value):
            assert isinstance(input_value, dict)
            error = input_value.get("error")
            if error is not None:
                raise ValueError(error)
            return input_value.get("value", Undefined)

        TestScalar = GraphQLScalarType(
            "TestScalar", coerce_input_value=_coerce_input_value
        )

        def returns_no_error_for_valid_input():
            _test("{ value: 1 }", TestScalar, [])

        def does_not_pass_hide_suggestions_to_coerce_input_literal():
            calls: list[tuple] = []

            def coerce_input_literal(*args: Any) -> Any:
                calls.append(args)
                return args[0]

            scalar = GraphQLScalarType(
                "CustomScalar",
                coerce_input_value=lambda value: value,
                coerce_input_literal=coerce_input_literal,
            )
            _test("1", scalar, [], None, True)
            assert [len(args) for args in calls] == [1]

        def passes_variable_values_to_parse_literal():
            _test_with_variables(
                "($var: Int)", {"var": 1}, "{ value: $var }", TestScalar, []
            )

        def does_not_pass_hide_suggestions_to_parse_literal():
            calls: list[tuple] = []

            def parse_literal(*args: Any) -> Any:
                calls.append(args)
                return args[0]

            scalar = GraphQLScalarType(
                "CustomScalar",
                parse_value=lambda value: value,
                parse_literal=parse_literal,
            )
            _test("1", scalar, [], None, True)
            assert [len(args) for args in calls] == [2]

        def returns_no_error_for_null_result():
            _test("{ value: null }", TestScalar, [])

        Choice = GraphQLInputObjectType(
            "Choice",
            {
                "foo": GraphQLInputField(TestScalar),
                "bar": GraphQLInputField(TestScalar),
            },
            is_one_of=True,
        )
        choice_message = (
            "Within OneOf Input Object type 'Choice', exactly one field must be"
            " specified, and the value for that field must be non-null."
        )

        def rejects_a_null_result_for_a_one_of_field():
            _test(
                "{ foo: { value: null } }",
                Choice,
                [{"error": choice_message, "path": ["foo"]}],
            )

        def reports_only_the_field_count_error_when_both_fields_coerce_to_null():
            _test(
                "{ foo: { value: null }, bar: { value: null } }",
                Choice,
                [{"error": choice_message, "path": []}],
            )

        def waits_for_variables_inside_a_one_of_scalar_literal():
            def parse_value(value: Any) -> Any:
                result = value["value"]
                return None if result is Undefined else result

            scalar = GraphQLScalarType("CustomScalar", parse_value=parse_value)
            type_ = GraphQLInputObjectType(
                "Choice", {"foo": GraphQLInputField(scalar)}, is_one_of=True
            )

            _test("{ foo: { value: $var } }", type_, [])
            _test_with_variables(
                "($var: Int)",
                {"var": None},
                "{ foo: { value: $var } }",
                type_,
                [{"error": choice_message, "path": ["foo"]}],
            )

        def returns_no_error_for_nan_result():
            _test("{ value: NaN }", TestScalar, [])

        def omits_the_error_cause_when_coercion_returns_undefined():
            causes: list[Any] = []
            validate_input_literal(
                parse_value("{}"),
                TestScalar,
                lambda error, _path: causes.append(error.cause),
            )
            assert causes == [None]

        def returns_an_error_for_undefined_result():
            _test(
                "{}",
                TestScalar,
                [
                    {
                        "error": "Expected value of type 'TestScalar', found: {  }.",
                        "path": [],
                    }
                ],
            )

        def reports_an_exception_that_cannot_be_converted_to_a_string():
            class FaultyError(Exception):
                def __str__(self) -> str:
                    raise RuntimeError("Cannot format")

            def parse_value(_value: Any) -> Any:
                raise FaultyError

            scalar = GraphQLScalarType("TestScalar", parse_value=parse_value)
            _test(
                "1",
                scalar,
                [
                    {
                        "error": "Expected value of type 'TestScalar', found: 1.",
                        "path": [],
                    }
                ],
            )

        def reports_an_error_raised_by_a_scalar():
            input_value = '{ error: "Some error message." }'
            _test(
                input_value,
                TestScalar,
                [
                    {
                        "error": "Expected value of type 'TestScalar',"
                        " but encountered error 'Some error message.';"
                        ' found: { error: "Some error message." }.',
                        "path": [],
                    }
                ],
            )

        def reports_thrown_non_graphql_error():
            def _coerce_input_value(_input_value):
                raise RuntimeError("Not an error object.")

            TestThrowScalar = GraphQLScalarType(
                "TestScalar", coerce_input_value=_coerce_input_value
            )

            _test(
                "{}",
                TestThrowScalar,
                [
                    {
                        "error": "Expected value of type 'TestScalar',"
                        " but encountered error 'Not an error object.';"
                        " found: {  }.",
                        "path": [],
                    }
                ],
            )

    def describe_for_graphql_enum():
        TestEnum = GraphQLEnumType(
            "TestEnum", {"FOO": "InternalFoo", "BAR": 123_456_789}
        )

        def returns_no_error_for_a_known_enum_name():
            _test("FOO", TestEnum, [])
            _test("BAR", TestEnum, [])

        def returns_an_error_for_unknown_enum_value():
            _test(
                "UNKNOWN",
                TestEnum,
                [
                    {
                        "error": "Value 'UNKNOWN' does not exist in 'TestEnum' enum.",
                        "path": [],
                    }
                ],
            )

        def returns_an_error_for_misspelled_enum_value():
            _test(
                "foo",
                TestEnum,
                [
                    {
                        "error": "Value 'foo' does not exist in 'TestEnum' enum."
                        " Did you mean the enum value 'FOO'?",
                        "path": [],
                    }
                ],
            )

        def returns_an_error_for_misspelled_enum_value_no_suggestions():
            _test(
                "foo",
                TestEnum,
                [
                    {
                        "error": "Value 'foo' does not exist in 'TestEnum' enum.",
                        "path": [],
                    }
                ],
                None,
                True,
            )

        def returns_an_error_for_incorrect_value_type():
            _test(
                '"FOO"',
                TestEnum,
                [
                    {
                        "error": "Enum 'TestEnum' cannot represent non-enum value:"
                        " \"FOO\". Did you mean the enum value 'FOO'?",
                        "path": [],
                    }
                ],
            )

            _test(
                '"FOO"',
                TestEnum,
                [
                    {
                        "error": "Enum 'TestEnum' cannot represent non-enum value:"
                        ' "FOO".',
                        "path": [],
                    }
                ],
                None,
                True,
            )

            _test(
                '"UNKNOWN"',
                TestEnum,
                [
                    {
                        "error": "Enum 'TestEnum' cannot represent non-enum value:"
                        ' "UNKNOWN".',
                        "path": [],
                    }
                ],
            )

            _test(
                "123",
                TestEnum,
                [
                    {
                        "error": "Enum 'TestEnum' cannot represent non-enum value:"
                        " 123.",
                        "path": [],
                    }
                ],
            )

            _test(
                '{ field: "value" }',
                TestEnum,
                [
                    {
                        "error": "Enum 'TestEnum' cannot represent non-enum value:"
                        ' { field: "value" }.',
                        "path": [],
                    }
                ],
            )

        def shares_the_suggestion_budget_within_and_across_literals():
            budget = SuggestionBudget(50)
            messages: list[str] = []
            for _ in range(3):
                validate_input_literal(
                    parse_value("[FOOO, FOOO]"),
                    GraphQLList(TestEnum),
                    lambda error, _path: messages.append(error.message),
                    suggestion_budget=budget,
                )
            hints = ["Did you mean" in message for message in messages]
            assert hints == [True] + [False] * 5

    def describe_for_graphql_input_object():
        TestInputObject = GraphQLInputObjectType(
            "TestInputObject",
            {
                "foo": GraphQLInputField(GraphQLNonNull(GraphQLInt)),
                "bar": GraphQLInputField(GraphQLInt),
                "optional": GraphQLInputField(
                    GraphQLNonNull(GraphQLInt), default=GraphQLDefaultInput(value=42)
                ),
            },
        )

        def returns_no_error_for_a_valid_input():
            _test("{ foo: 123 }", TestInputObject, [])

        def returns_an_error_for_a_non_object_type():
            _test(
                "123",
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " to be an object, found: 123.",
                        "path": [],
                    }
                ],
            )

        def returns_an_error_for_an_invalid_field():
            _test(
                "{ foo: 1.5 }",
                TestInputObject,
                [
                    {
                        "error": "Int cannot represent non-integer value: 1.5",
                        "path": ["foo"],
                    }
                ],
            )

        def returns_multiple_errors_for_multiple_invalid_fields():
            _test(
                '{ foo: "abc", bar: "def" }',
                TestInputObject,
                [
                    {
                        "error": 'Int cannot represent non-integer value: "abc"',
                        "path": ["foo"],
                    },
                    {
                        "error": 'Int cannot represent non-integer value: "def"',
                        "path": ["bar"],
                    },
                ],
            )

        def returns_error_for_a_missing_required_field():
            _test(
                "{ bar: 123 }",
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " to include required field 'foo', found: { bar: 123 }.",
                        "path": [],
                    }
                ],
            )

        def shortens_the_unknown_field_name_before_the_literal_preview():
            prefix = "f" * 100
            value = parse_value(f"{{ foo: 1, {prefix}X: 2 }}")
            messages: list[str] = []
            validate_input_literal(
                value,
                TestInputObject,
                lambda error, _path: messages.append(error.message),
            )
            assert f"unknown field '{prefix}...'" in messages[0]

        def returns_error_for_an_unknown_field():
            _test(
                "{ foo: 123, unknownField: 123 }",
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " not to include unknown field 'unknownField',"
                        " found: { foo: 123, unknownField: 123 }.",
                        "path": [],
                    }
                ],
            )

        def returns_error_for_a_misspelled_field():
            _test(
                "{ foo: 123, bart: 123 }",
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " not to include unknown field 'bart'."
                        " Did you mean 'bar'? Found: { foo: 123, bart: 123 }.",
                        "path": [],
                    }
                ],
            )

        def prints_an_object_literal_once_for_missing_and_unknown_field_errors(
            monkeypatch,
        ):
            printed: list[Node] = []

            def counting_print(node: Node) -> str:
                printed.append(node)
                return print_for_error(node)

            module = import_module(validate_input_literal.__module__)
            monkeypatch.setattr(module, "print_for_error", counting_print)
            value = parse_value("{ unknownField: 123 }")
            messages: list[str] = []
            validate_input_literal(
                value,
                TestInputObject,
                lambda error, _path: messages.append(error.message),
            )
            prefix = "Expected value of type 'TestInputObject'"
            found = "found: { unknownField: 123 }."
            assert messages == [
                f"{prefix} to include required field 'foo', {found}",
                f"{prefix} not to include unknown field 'unknownField', {found}",
            ]
            assert printed == [value]

        def allows_variables_in_an_object_statically():
            _test("{ foo: $var }", TestInputObject, [])

        def allows_correct_use_of_variables():
            _test_with_variables(
                "($var: Int)",
                {"var": 123},
                "{ foo: $var }",
                TestInputObject,
                [],
            )

        def allows_missing_variables_in_a_nullable_field():
            _test_with_variables("", {}, "{ foo: 123, bar: $var }", TestInputObject, [])
            _test_with_variables(
                "($var: Int)",
                {},
                "{ foo: 123, bar: $var }",
                TestInputObject,
                [],
            )

        def allows_missing_variables_in_an_optional_field():
            _test_with_variables(
                "($var: Int)",
                {},
                "{ foo: 123, optional: $var }",
                TestInputObject,
                [],
            )

        def errors_on_missing_variable_in_a_required_field():
            _test_with_variables(
                "($var: Int)",
                {},
                "{ foo: $var }",
                TestInputObject,
                [
                    {
                        "error": "Expected variable '$var' provided to type"
                        " 'Int!' to provide a runtime value.",
                        "path": ["foo"],
                    }
                ],
            )

        def errors_on_null_variable_in_a_non_null_field():
            _test_with_variables(
                "($var: Int)",
                {"var": None},
                "{ foo: 123, optional: $var }",
                TestInputObject,
                [
                    {
                        "error": "Expected variable '$var' provided to non-null type"
                        " 'Int!' not to be None.",
                        "path": ["optional"],
                    }
                ],
            )

    def describe_for_graphql_input_object_with_default_value():
        def _make_test_input_object(default_value):
            return GraphQLInputObjectType(
                "TestInputObject",
                {
                    "foo": GraphQLInputField(
                        GraphQLScalarType("TestScalar"),
                        default=GraphQLDefaultInput(value=default_value),
                    )
                },
            )

        def no_error_for_valid_input_value():
            _test("{ foo: 5 }", _make_test_input_object(7), [])

        def no_error_for_object_with_default_value():
            _test("{}", _make_test_input_object(7), [])

        def no_error_for_null_as_value():
            _test("{}", _make_test_input_object(None), [])

        def no_error_for_nan_as_value():
            _test("{}", _make_test_input_object(nan), [])

    def describe_for_graphql_input_object_that_is_one_of():
        TestInputObject = GraphQLInputObjectType(
            "TestInputObject",
            {
                "foo": GraphQLInputField(GraphQLInt),
                "bar": GraphQLInputField(GraphQLInt),
            },
            is_one_of=True,
        )

        def returns_no_error_for_a_valid_input():
            _test("{ foo: 123 }", TestInputObject, [])

        def returns_an_error_if_more_than_one_field_is_specified():
            _test(
                "{ foo: 123, bar: null }",
                TestInputObject,
                [
                    {
                        "error": "Within OneOf Input Object type"
                        " 'TestInputObject', exactly one field must be"
                        " specified, and the value for that field"
                        " must be non-null.",
                        "path": [],
                    }
                ],
            )

        def returns_an_error_if_the_one_field_is_null():
            _test(
                "{ bar: null }",
                TestInputObject,
                [
                    {
                        "error": "Within OneOf Input Object type"
                        " 'TestInputObject', exactly one field must be"
                        " specified, and the value for that field"
                        " must be non-null.",
                        "path": ["bar"],
                    }
                ],
            )

        def returns_an_error_for_a_non_object_type():
            _test(
                "123",
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " to be an object, found: 123.",
                        "path": [],
                    }
                ],
            )

        def returns_an_error_for_an_invalid_field():
            _test(
                "{ foo: 1.5 }",
                TestInputObject,
                [
                    {
                        "error": "Int cannot represent non-integer value: 1.5",
                        "path": ["foo"],
                    }
                ],
            )

        def returns_error_for_an_unknown_field():
            _test(
                "{ foo: 123, unknownField: 123 }",
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " not to include unknown field 'unknownField',"
                        " found: { foo: 123, unknownField: 123 }.",
                        "path": [],
                    },
                ],
            )

        def returns_error_for_a_misspelled_field():
            _test(
                "{ foo: 123, bart: 123 }",
                TestInputObject,
                [
                    {
                        "error": "Expected value of type 'TestInputObject'"
                        " not to include unknown field 'bart'."
                        " Did you mean 'bar'? Found: { foo: 123, bart: 123 }.",
                        "path": [],
                    },
                ],
            )

        def allows_variables_in_an_object_statically():
            _test("{ foo: $var }", TestInputObject, [])

        def allows_correct_use_of_variables():
            _test_with_variables(
                "($var: Int)",
                {"var": 123},
                "{ foo: $var }",
                TestInputObject,
                [],
            )

        def truncates_variable_names_in_runtime_one_of_errors():
            prefix = "V" * 100
            name = prefix + "X"
            _test_with_variables(
                f"(${name}: Int)",
                {name: None},
                f"{{ foo: ${name} }}",
                TestInputObject,
                [
                    {
                        "error": f"Expected variable '${prefix}...' provided"
                        " to field 'foo' for OneOf Input Object type"
                        " 'TestInputObject' not to be None.",
                        "path": [],
                    }
                ],
            )
            _test_with_variables(
                f"(${name}: Int)",
                {},
                f"{{ foo: ${name} }}",
                TestInputObject,
                [
                    {
                        "error": f"Expected variable '${prefix}...' provided"
                        " to field 'foo' for OneOf Input Object type"
                        " 'TestInputObject' to provide a runtime value.",
                        "path": [],
                    }
                ],
            )

        def returns_error_with_variable_provided_a_value_of_null():
            _test_with_variables(
                "($var: Int)",
                {"var": None},
                "{ foo: $var }",
                TestInputObject,
                [
                    {
                        "error": "Expected variable '$var' provided to field 'foo'"
                        " for OneOf Input Object type 'TestInputObject'"
                        " not to be None.",
                        "path": [],
                    }
                ],
            )

        def errors_with_missing_variables_as_the_additional_field():
            _test_with_variables(
                "",
                {},
                "{ foo: 123, bar: $var }",
                TestInputObject,
                [
                    {
                        "error": "Expected variable '$var' provided to field 'bar'"
                        " for OneOf Input Object type 'TestInputObject'"
                        " to provide a runtime value.",
                        "path": [],
                    },
                    {
                        "error": "Within OneOf Input Object type"
                        " 'TestInputObject', exactly one field must be"
                        " specified, and the value for that field"
                        " must be non-null.",
                        "path": [],
                    },
                ],
            )
            _test_with_variables(
                "($var: Int)",
                {},
                "{ foo: 123, bar: $var }",
                TestInputObject,
                [
                    {
                        "error": "Expected variable '$var' provided to field 'bar'"
                        " for OneOf Input Object type 'TestInputObject'"
                        " to provide a runtime value.",
                        "path": [],
                    },
                    {
                        "error": "Within OneOf Input Object type"
                        " 'TestInputObject', exactly one field must be"
                        " specified, and the value for that field"
                        " must be non-null.",
                        "path": [],
                    },
                ],
            )

        def errors_with_multiple_variables_when_one_is_missing():
            _test_with_variables(
                "($foo: Int, $bar: Int)",
                {"foo": 123},
                "{ foo: $foo, bar: $bar }",
                TestInputObject,
                [
                    {
                        "error": "Expected variable '$bar' provided to field 'bar'"
                        " for OneOf Input Object type 'TestInputObject'"
                        " to provide a runtime value.",
                        "path": [],
                    },
                    {
                        "error": "Within OneOf Input Object type"
                        " 'TestInputObject', exactly one field must be"
                        " specified, and the value for that field"
                        " must be non-null.",
                        "path": [],
                    },
                ],
            )

    def describe_for_graphql_list():
        TestList = GraphQLList(GraphQLInt)

        def returns_no_error_for_a_valid_input():
            _test("[1, 2, 3]", TestList, [])

        def returns_an_error_for_an_invalid_input():
            _test(
                '[1, "b", true, 4]',
                TestList,
                [
                    {
                        "error": 'Int cannot represent non-integer value: "b"',
                        "path": [1],
                    },
                    {
                        "error": "Int cannot represent non-integer value: true",
                        "path": [2],
                    },
                ],
            )

        def no_error_for_a_list_for_a_non_list_value():
            _test("42", TestList, [])

        def returns_an_error_for_a_non_list_invalid_value():
            _test(
                '"INVALID"',
                TestList,
                [
                    {
                        "error": 'Int cannot represent non-integer value: "INVALID"',
                        "path": [],
                    }
                ],
            )

        def no_error_for_null_for_a_null_value():
            _test("null", TestList, [])

        def allows_variables_in_a_list_statically():
            _test("[1, $var, 3]", TestList, [])

        def allows_missing_variables_in_a_list_which_coerce_to_null():
            _test_with_variables("($var: Int)", {}, "[1, $var, 3]", TestList, [])

        def errors_on_missing_variables_in_a_list_of_non_null():
            TestListNonNull = GraphQLList(GraphQLNonNull(GraphQLInt))
            _test_with_variables(
                "($var: Int)",
                {},
                "[1, $var, 3]",
                TestListNonNull,
                [
                    {
                        "error": "Expected variable '$var' provided to type"
                        " 'Int!' to provide a runtime value.",
                        "path": [1],
                    }
                ],
            )

        def errors_on_null_variables_in_a_list_of_non_null():
            TestListNonNull = GraphQLList(GraphQLNonNull(GraphQLInt))
            _test_with_variables(
                "($var: Int)",
                {"var": None},
                "[1, $var, 3]",
                TestListNonNull,
                [
                    {
                        "error": "Expected variable '$var' provided to non-null type"
                        " 'Int!' not to be None.",
                        "path": [1],
                    }
                ],
            )

    def describe_for_nested_graphql_list():
        TestNestedList = GraphQLList(GraphQLList(GraphQLInt))

        def no_error_for_a_valid_input():
            _test("[[1], [2, 3]]", TestNestedList, [])

        def no_error_for_a_list_for_a_non_list_value():
            _test("42", TestNestedList, [])

        def no_error_for_null_for_a_null_value():
            _test("null", TestNestedList, [])

        def no_error_for_nested_lists_for_nested_non_list_values():
            _test("[1, 2, 3]", TestNestedList, [])

        def no_error_for_nested_null_for_nested_null_values():
            _test("[42, [null], null]", TestNestedList, [])
