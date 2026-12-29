from __future__ import annotations

from math import isnan, nan
from typing import Any

import pytest

from graphql.error import GraphQLError
from graphql.execution.values import (
    VariableValues,
    get_variable_values,
)
from graphql.language import (
    FloatValueNode,
    IntValueNode,
    StringValueNode,
    TokenKind,
    parse_const_value,
    parse_value,
    print_ast,
)
from graphql.language.parser import Parser
from graphql.pyutils import Undefined
from graphql.type import (
    GraphQLBoolean,
    GraphQLDefaultInput,
    GraphQLEnumType,
    GraphQLFloat,
    GraphQLID,
    GraphQLInputField,
    GraphQLInputObjectType,
    GraphQLInputType,
    GraphQLInt,
    GraphQLList,
    GraphQLNonNull,
    GraphQLScalarType,
    GraphQLSchema,
    GraphQLString,
    definition,
)
from graphql.utilities import coerce_input_literal, coerce_input_value
from graphql.utilities.coerce_input_value import coerce_default_value


def describe_coerce_input_value():
    def _test(input_value: Any, type_: GraphQLInputType, expected: Any) -> None:
        result = coerce_input_value(input_value, type_)
        if expected is Undefined:
            assert result is Undefined
        elif isinstance(expected, float) and isnan(expected):
            assert isinstance(result, float)
            assert isnan(result)
        else:
            assert result == expected

    def describe_for_graphql_non_null():
        TestNonNull = GraphQLNonNull(GraphQLInt)

        def returns_for_a_non_null_value():
            _test(1, TestNonNull, 1)

        def invalid_for_undefined_value():
            _test(Undefined, TestNonNull, Undefined)

        def invalid_for_null_value():
            _test(None, TestNonNull, Undefined)

    def describe_for_graphql_scalar():
        def _coerce_input_value(input_value):
            if input_value.get("error") is not None:
                raise ValueError(input_value["error"])
            return input_value.get("value", Undefined)

        TestScalar = GraphQLScalarType(
            "TestScalar", coerce_input_value=_coerce_input_value
        )

        def returns_for_valid_input():
            _test({"value": 1}, TestScalar, 1)

        def returns_for_null_result():
            _test({"value": None}, TestScalar, None)

        def returns_for_nan_result():
            _test({"value": nan}, TestScalar, nan)

        def invalid_for_undefined_result():
            _test({"value": Undefined}, TestScalar, Undefined)

        def invalid_for_raised_error():
            _test({"error": "Some error message"}, TestScalar, Undefined)

    def converts_large_int_values_for_numeric_scalars():
        # Python's int is arbitrary-precision (the bigint analog): a large integer
        # is coerced if it fits exactly, otherwise the coercion error makes the
        # result undefined.
        _test(9007199254740992, GraphQLFloat, 9007199254740992)
        _test(9007199254740993, GraphQLFloat, Undefined)

    def describe_for_graphql_enum():
        TestEnum = GraphQLEnumType(
            "TestEnum", {"FOO": "InternalFoo", "BAR": 123_456_789}
        )

        def returns_no_error_for_a_known_enum_name():
            _test("FOO", TestEnum, "InternalFoo")
            _test("BAR", TestEnum, 123_456_789)

        def invalid_for_misspelled_enum_value():
            _test("foo", TestEnum, Undefined)

        def invalid_for_incorrect_value_type():
            _test(123, TestEnum, Undefined)
            _test({"field": "value"}, TestEnum, Undefined)

        def skips_suggestions_for_an_invalid_enum_value(monkeypatch):
            calls: list[str] = []

            def recording_suggestion_list(name, *_args):
                calls.append(name)
                return []

            monkeypatch.setattr(
                definition, "suggestion_list", recording_suggestion_list
            )
            color = GraphQLEnumType("Color", {"RED": 1})
            _test("RADIO", color, Undefined)
            assert calls == []
            with pytest.raises(GraphQLError):
                color.coerce_input_value("RADIO")
            assert calls == ["RADIO"]

    def describe_for_graphql_input_object():
        TestInputObject = GraphQLInputObjectType(
            "TestInputObject",
            lambda: {
                "foo": GraphQLInputField(GraphQLNonNull(GraphQLInt)),
                "bar": GraphQLInputField(GraphQLInt),
                "nestedObject": GraphQLInputField(TestInputObject),
            },
        )

        def returns_no_error_for_a_valid_input():
            _test({"foo": 123}, TestInputObject, {"foo": 123})

        def invalid_for_a_non_object_type():
            _test(123, TestInputObject, Undefined)

        def invalid_for_an_invalid_field():
            _test({"foo": nan}, TestInputObject, Undefined)

        def invalid_for_multiple_invalid_fields():
            _test({"foo": "abc", "bar": "def"}, TestInputObject, Undefined)

        def invalid_for_a_missing_required_field():
            _test({"bar": 123}, TestInputObject, Undefined)

        def invalid_for_an_unknown_field():
            _test({"foo": 123, "unknownField": 123}, TestInputObject, Undefined)

        def ignores_unknown_fields_with_undefined_values():
            _test(
                {"foo": 123, "unknownField": Undefined},
                TestInputObject,
                {"foo": 123},
            )

        def invalid_when_supplied_with_an_array():
            _test([{"foo": 123}, {"bar": 456}], TestInputObject, Undefined)

        def invalid_when_a_nested_input_object_is_supplied_with_an_array():
            _test(
                {"foo": 123, "nested": [{"foo": 123}, {"bar": 456}]},
                TestInputObject,
                Undefined,
            )

        def transforms_names_using_out_name():
            # This is an extension of GraphQL.js.
            ComplexInputObject = GraphQLInputObjectType(
                "Complex",
                {
                    "realPart": GraphQLInputField(GraphQLFloat, out_name="real_part"),
                    "imagPart": GraphQLInputField(
                        GraphQLFloat, default_value=0, out_name="imag_part"
                    ),
                },
            )
            _test(
                {"realPart": 1},
                ComplexInputObject,
                {"real_part": 1, "imag_part": 0},
            )

        def transforms_values_with_out_type():
            # This is an extension of GraphQL.js.
            ComplexInputObject = GraphQLInputObjectType(
                "Complex",
                {
                    "real": GraphQLInputField(GraphQLFloat),
                    "imag": GraphQLInputField(GraphQLFloat),
                },
                out_type=lambda value: complex(value["real"], value["imag"]),
            )
            _test({"real": 1, "imag": 2}, ComplexInputObject, 1 + 2j)

    def describe_for_graphql_input_object_that_is_one_of():
        TestInputObject = GraphQLInputObjectType(
            "TestInputObject",
            {
                "foo": GraphQLInputField(GraphQLInt),
                "bar": GraphQLInputField(GraphQLInt),
            },
            is_one_of=True,
        )

        TestInvalidOneOfInputObjectWithDefault = GraphQLInputObjectType(
            "TestInvalidOneOfInputObjectWithDefault",
            {
                "foo": GraphQLInputField(
                    GraphQLInt, default=GraphQLDefaultInput(value=123)
                ),
            },
            is_one_of=True,
        )

        def returns_for_valid_input():
            _test({"foo": 123}, TestInputObject, {"foo": 123})

        def invalid_if_more_than_one_field_is_specified():
            _test({"foo": 123, "bar": None}, TestInputObject, Undefined)

        def invalid_if_the_one_field_is_null():
            _test({"bar": None}, TestInputObject, Undefined)

        def invalid_if_an_omitted_field_would_be_filled_by_a_default():
            _test({}, TestInvalidOneOfInputObjectWithDefault, Undefined)

        def invalid_if_an_undefined_field_would_be_filled_by_a_default():
            _test(
                {"foo": Undefined},
                TestInvalidOneOfInputObjectWithDefault,
                Undefined,
            )

        def invalid_for_an_invalid_field():
            _test({"foo": nan}, TestInputObject, Undefined)

        def invalid_for_an_unknown_field():
            _test({"foo": 123, "unknownField": 123}, TestInputObject, Undefined)

    def describe_for_graphql_input_object_with_default_value():
        def _get_test_input_object(default_value):
            return GraphQLInputObjectType(
                "TestInputObject",
                {
                    "foo": GraphQLInputField(
                        GraphQLScalarType("TestScalar"),
                        default=GraphQLDefaultInput(value=default_value),
                    )
                },
            )

        def returns_no_errors_for_valid_input_value():
            _test({"foo": 5}, _get_test_input_object(7), {"foo": 5})

        def returns_object_with_default_value():
            _test({}, _get_test_input_object(7), {"foo": 7})

        def returns_null_as_value():
            _test({}, _get_test_input_object(None), {"foo": None})

        def returns_nan_as_value():
            result = coerce_input_value({}, _get_test_input_object(nan))
            assert "foo" in result
            assert isnan(result["foo"])

        def invalid_when_coercing_an_invalid_field_default_throws():
            # Invalid default values should be caught during validation.
            type_with_invalid_default = GraphQLInputObjectType(
                "TypeWithInvalidDefault",
                {
                    "foo": GraphQLInputField(
                        GraphQLString, default=GraphQLDefaultInput(value=123)
                    )
                },
            )

            with pytest.raises(TypeError) as exc_info:
                coerce_input_value({}, type_with_invalid_default)
            assert str(exc_info.value) == (
                "Expected value of type 'String' to be valid, found: 123."
            )

    def describe_for_graphql_list():
        TestList = GraphQLList(GraphQLInt)

        def returns_no_error_for_a_valid_input():
            _test([1, 2, 3], TestList, [1, 2, 3])

        def returns_no_error_for_a_valid_iterable_input():
            def list_generator():
                yield 1
                yield 2
                yield 3

            _test(list_generator(), TestList, [1, 2, 3])

        def invalid_for_an_invalid_input():
            _test([1, "b", True, 4], TestList, Undefined)

        def returns_a_list_for_a_non_list_value():
            _test(42, TestList, [42])

        def returns_a_list_for_a_non_list_object_value():
            test_list_of_objects = GraphQLList(
                GraphQLInputObjectType(
                    "TestObject", {"length": GraphQLInputField(GraphQLInt)}
                )
            )

            _test({"length": 100500}, test_list_of_objects, [{"length": 100500}])

        def invalid_for_a_non_list_invalid_value():
            _test("INVALID", TestList, Undefined)

        def returns_null_for_a_null_value():
            _test(None, TestList, None)

    def describe_for_nested_graphql_list():
        TestNestedList = GraphQLList(GraphQLList(GraphQLInt))

        def returns_no_error_for_a_valid_input():
            _test([[1], [2, 3]], TestNestedList, [[1], [2, 3]])

        def invalid_for_an_invalid_nested_input():
            _test([[1], [2, "b"], [3]], TestNestedList, Undefined)

        def returns_a_list_for_a_non_list_value():
            _test(42, TestNestedList, [[42]])

        def returns_null_for_a_null_value():
            _test(None, TestNestedList, None)

        def returns_nested_list_for_nested_non_list_values():
            _test([1, 2, 3], TestNestedList, [[1], [2], [3]])

        def returns_nested_null_for_nested_null_values():
            _test([42, [None], None], TestNestedList, [[42], [None], None])


def describe_coerce_input_literal():
    def _test(
        value_text: str,
        type_: GraphQLInputType,
        expected: Any,
        variable_values: VariableValues | None = None,
    ):
        ast = parse_value(value_text)
        value = coerce_input_literal(ast, type_, variable_values, None)
        if expected is Undefined:
            assert value is Undefined
        elif isinstance(expected, float) and isnan(expected):
            assert isnan(value)
        else:
            assert value == expected

    def _test_with_variables(
        variable_defs: str,
        inputs: dict[str, Any],
        value_text: str,
        type_: GraphQLInputType,
        expected: Any,
    ):
        parser = Parser(variable_defs)
        parser.expect_token(TokenKind.SOF)
        variable_values = get_variable_values(
            GraphQLSchema(), parser.parse_variable_definitions() or (), inputs
        )
        assert not isinstance(variable_values, list)
        _test(value_text, type_, expected, variable_values)

    def converts_according_to_input_coercion_rules():
        _test("true", GraphQLBoolean, True)
        _test("false", GraphQLBoolean, False)
        _test("123", GraphQLInt, 123)
        _test("123", GraphQLFloat, 123)
        _test("123.456", GraphQLFloat, 123.456)
        _test('"abc123"', GraphQLString, "abc123")
        _test("123456", GraphQLID, "123456")
        _test('"123456"', GraphQLID, "123456")

    def does_not_convert_when_input_coercion_rules_reject_a_value():
        _test("123", GraphQLBoolean, Undefined)
        _test("123.456", GraphQLInt, Undefined)
        _test("true", GraphQLInt, Undefined)
        _test('"123"', GraphQLInt, Undefined)
        _test('"123"', GraphQLFloat, Undefined)
        _test("123", GraphQLString, Undefined)
        _test("true", GraphQLString, Undefined)
        _test("123.456", GraphQLString, Undefined)
        _test("123.456", GraphQLID, Undefined)

    def convert_using_coerce_input_literal_from_a_custom_scalar_type():
        def pass_through_coerce_input_literal(node):
            assert node.kind == "string_value"
            return node.value

        pass_through_scalar = GraphQLScalarType(
            "PassThroughScalar",
            coerce_input_literal=pass_through_coerce_input_literal,
            coerce_input_value=lambda value: value,  # pragma: no cover
        )

        _test('"value"', pass_through_scalar, "value")

        def print_coerce_input_literal(node):
            return f"~~~{print_ast(node)}~~~"

        print_scalar = GraphQLScalarType(
            "PrintScalar",
            coerce_input_literal=print_coerce_input_literal,
            coerce_input_value=lambda value: value,  # pragma: no cover
        )

        _test('"value"', print_scalar, '~~~"value"~~~')
        _test_with_variables(
            "($var: String)",
            {"var": "value"},
            "{ field: $var }",
            print_scalar,
            '~~~{ field: "value" }~~~',
        )

        def throw_coerce_input_literal(_node):
            raise RuntimeError("Test")

        throw_scalar = GraphQLScalarType(
            "ThrowScalar",
            coerce_input_literal=throw_coerce_input_literal,
            coerce_input_value=lambda value: value,  # pragma: no cover
        )

        _test("value", throw_scalar, Undefined)

        def undefined_coerce_input_literal(_node):
            return Undefined

        return_undefined_scalar = GraphQLScalarType(
            "ReturnUndefinedScalar",
            coerce_input_literal=undefined_coerce_input_literal,
            coerce_input_value=lambda value: value,  # pragma: no cover
        )

        _test("value", return_undefined_scalar, Undefined)

    def skips_suggestions_for_an_invalid_enum_literal(monkeypatch):
        calls: list[str] = []

        def recording_suggestion_list(name, *_args):
            calls.append(name)
            return []

        monkeypatch.setattr(definition, "suggestion_list", recording_suggestion_list)
        color = GraphQLEnumType("Color", {"RED": 1})
        _test("RADIO", color, Undefined)
        assert calls == []
        with pytest.raises(GraphQLError):
            color.coerce_input_literal(parse_const_value("RADIO"))
        assert calls == ["RADIO"]

    def supports_custom_enum_types_without_options_for_suggestions():
        class CustomEnumType(GraphQLEnumType):
            def coerce_input_value(self, input_value):  # type: ignore[override]
                return super().coerce_input_value(input_value) + 1

            def coerce_input_literal(self, value_node):  # type: ignore[override]
                return super().coerce_input_literal(value_node) + 2

        color = CustomEnumType("Color", {"RED": 1})
        assert coerce_input_value("RED", color) == 2
        assert coerce_input_literal(parse_value("RED"), color) == 3
        assert coerce_input_value("BLUE", color) is Undefined
        assert coerce_input_literal(parse_value("BLUE"), color) is Undefined

    def converts_enum_values_according_to_input_coercion_rules():
        test_enum = GraphQLEnumType(
            "TestColor",
            {
                "RED": 1,
                "GREEN": 2,
                "BLUE": 3,
                "NULL": None,
                "NAN": nan,
                "NO_CUSTOM_VALUE": Undefined,
            },
        )

        _test("RED", test_enum, 1)
        _test("BLUE", test_enum, 3)
        _test("3", test_enum, Undefined)
        _test('"BLUE"', test_enum, Undefined)
        _test("null", test_enum, None)
        _test("NULL", test_enum, None)
        _test("NULL", GraphQLNonNull(test_enum), None)
        _test("NAN", test_enum, nan)
        # Note: differs from GraphQL.js, which returns the value name here.
        _test("NO_CUSTOM_VALUE", test_enum, Undefined)

    # make a Boolean!
    non_null_bool = GraphQLNonNull(GraphQLBoolean)
    # make a [Boolean]
    list_of_bool = GraphQLList(GraphQLBoolean)
    # make a [Boolean!]
    list_of_non_null_bool = GraphQLList(non_null_bool)
    # make a [Boolean]!
    non_null_list_of_bool = GraphQLNonNull(list_of_bool)
    # make a [Boolean!]!
    non_null_list_of_non_null_bool = GraphQLNonNull(list_of_non_null_bool)

    def coerces_to_null_unless_non_null():
        _test("null", GraphQLBoolean, None)
        _test("null", non_null_bool, Undefined)

    def coerces_lists_of_values():
        _test("true", list_of_bool, [True])
        _test("123", list_of_bool, Undefined)
        _test("null", list_of_bool, None)
        _test("[true, false]", list_of_bool, [True, False])
        _test("[true, 123]", list_of_bool, Undefined)
        _test("[true, null]", list_of_bool, [True, None])
        _test("{ true: true }", list_of_bool, Undefined)

    def coerces_non_null_lists_of_values():
        _test("true", non_null_list_of_bool, [True])
        _test("123", non_null_list_of_bool, Undefined)
        _test("null", non_null_list_of_bool, Undefined)
        _test("[true, false]", non_null_list_of_bool, [True, False])
        _test("[true, 123]", non_null_list_of_bool, Undefined)
        _test("[true, null]", non_null_list_of_bool, [True, None])

    def coerces_lists_of_non_null_values():
        _test("true", list_of_non_null_bool, [True])
        _test("123", list_of_non_null_bool, Undefined)
        _test("null", list_of_non_null_bool, None)
        _test("[true, false]", list_of_non_null_bool, [True, False])
        _test("[true, 123]", list_of_non_null_bool, Undefined)
        _test("[true, null]", list_of_non_null_bool, Undefined)

    def coerces_non_null_lists_of_non_null_values():
        _test("true", non_null_list_of_non_null_bool, [True])
        _test("123", non_null_list_of_non_null_bool, Undefined)
        _test("null", non_null_list_of_non_null_bool, Undefined)
        _test("[true, false]", non_null_list_of_non_null_bool, [True, False])
        _test("[true, 123]", non_null_list_of_non_null_bool, Undefined)
        _test("[true, null]", non_null_list_of_non_null_bool, Undefined)

    def uses_default_values_for_unprovided_fields():
        type_ = GraphQLInputObjectType(
            "TestInput",
            {
                "int": GraphQLInputField(
                    GraphQLInt, default=GraphQLDefaultInput(value=42)
                ),
                "float": GraphQLInputField(
                    GraphQLFloat,
                    default=GraphQLDefaultInput(literal=FloatValueNode(value="3.14")),
                ),
            },
        )

        _test("{}", type_, {"int": 42, "float": 3.14})

    def invalid_when_coercing_an_invalid_literal_default_throws():
        # Invalid default values should be caught during validation.
        type_with_invalid_default = GraphQLInputObjectType(
            "TypeWithInvalidLiteralDefault",
            {
                "foo": GraphQLInputField(
                    GraphQLString,
                    default=GraphQLDefaultInput(literal=IntValueNode(value="123")),
                )
            },
        )

        with pytest.raises(TypeError) as exc_info:
            coerce_input_literal(parse_value("{}"), type_with_invalid_default)
        assert str(exc_info.value) == (
            "Expected value of type 'String' to be valid, found: 123."
        )

    test_input_obj = GraphQLInputObjectType(
        "TestInput",
        {
            "int": GraphQLInputField(GraphQLInt, default=GraphQLDefaultInput(value=42)),
            "bool": GraphQLInputField(GraphQLBoolean),
            "requiredBool": GraphQLInputField(non_null_bool),
        },
    )

    test_one_of_input_obj = GraphQLInputObjectType(
        "TestOneOfInput",
        {
            "a": GraphQLInputField(GraphQLString),
            "b": GraphQLInputField(GraphQLString),
        },
        is_one_of=True,
    )

    def coerces_input_objects_according_to_input_coercion_rules():
        _test("null", test_input_obj, None)
        _test("123", test_input_obj, Undefined)
        _test("[]", test_input_obj, Undefined)
        _test(
            "{ requiredBool: true }",
            test_input_obj,
            {"int": 42, "requiredBool": True},
        )
        _test(
            "{ int: null, requiredBool: true }",
            test_input_obj,
            {"int": None, "requiredBool": True},
        )
        _test(
            "{ int: 123, requiredBool: false }",
            test_input_obj,
            {"int": 123, "requiredBool": False},
        )
        _test(
            "{ bool: true, requiredBool: false }",
            test_input_obj,
            {"int": 42, "bool": True, "requiredBool": False},
        )
        _test("{ int: true, requiredBool: true }", test_input_obj, Undefined)
        _test("{ requiredBool: null }", test_input_obj, Undefined)
        _test("{ bool: true }", test_input_obj, Undefined)
        _test("{ requiredBool: true, unknown: 123 }", test_input_obj, Undefined)
        _test('{ a: "abc" }', test_one_of_input_obj, {"a": "abc"})
        _test('{ b: "def" }', test_one_of_input_obj, {"b": "def"})
        _test('{ a: "abc", b: null }', test_one_of_input_obj, Undefined)
        _test("{ a: null }", test_one_of_input_obj, Undefined)
        _test("{ a: 1 }", test_one_of_input_obj, Undefined)
        _test('{ a: "abc", b: "def" }', test_one_of_input_obj, Undefined)
        _test('{ a: "abc", c: "def" }', test_one_of_input_obj, Undefined)
        _test("{}", test_one_of_input_obj, Undefined)
        _test('{ c: "abc" }', test_one_of_input_obj, Undefined)

    def accepts_variable_values_assuming_already_coerced():
        _test("$var", GraphQLBoolean, Undefined)
        _test_with_variables(
            "($var: Boolean)", {"var": True}, "$var", GraphQLBoolean, True
        )
        _test_with_variables(
            "($var: Boolean)", {"var": None}, "$var", GraphQLBoolean, None
        )
        _test_with_variables(
            "($var: Boolean)", {"var": None}, "$var", non_null_bool, Undefined
        )

    def asserts_variables_are_provided_as_items_in_lists():
        _test("[ $foo ]", list_of_bool, [None])
        _test("[ $foo ]", list_of_non_null_bool, Undefined)
        _test_with_variables(
            "($foo: Boolean)", {"foo": True}, "[ $foo ]", list_of_non_null_bool, [True]
        )
        # Note: variables are expected to have already been coerced, so we
        # do not expect the singleton wrapping behavior for variables.
        _test_with_variables(
            "($foo: Boolean)", {"foo": True}, "$foo", list_of_non_null_bool, True
        )
        _test_with_variables(
            "($foo: [Boolean])", {"foo": [True]}, "$foo", list_of_non_null_bool, [True]
        )

    def omits_input_object_fields_for_unprovided_variables():
        _test(
            "{ int: $foo, bool: $foo, requiredBool: true }",
            test_input_obj,
            {"int": 42, "requiredBool": True},
        )
        _test("{ requiredBool: $foo }", test_input_obj, Undefined)
        _test_with_variables(
            "", {}, "{ requiredBool: $foo }", test_input_obj, Undefined
        )
        _test_with_variables(
            "($foo: Boolean)",
            {"foo": True},
            "{ requiredBool: $foo }",
            test_input_obj,
            {"int": 42, "requiredBool": True},
        )

    def rejects_multiple_one_of_fields_when_one_variable_is_unprovided():
        _test_with_variables(
            "($a: String, $b: String)",
            {"a": "abc"},
            "{ a: $a, b: $b }",
            test_one_of_input_obj,
            Undefined,
        )

    def rejects_one_of_field_when_variable_is_null():
        _test_with_variables(
            "($a: String)",
            {"a": None},
            "{ a: $a }",
            test_one_of_input_obj,
            Undefined,
        )

    def preserves_explicit_null_variables_in_input_object_fields():
        _test_with_variables(
            "($foo: Boolean)",
            {"foo": None},
            "{ int: $foo, requiredBool: true }",
            test_input_obj,
            {"int": None, "requiredBool": True},
        )

    def transforms_names_using_out_name():
        # This is an extension of GraphQL.js.
        complex_input_obj = GraphQLInputObjectType(
            "Complex",
            {
                "realPart": GraphQLInputField(GraphQLFloat, out_name="real_part"),
                "imagPart": GraphQLInputField(
                    GraphQLFloat, default_value=0, out_name="imag_part"
                ),
            },
        )
        _test(
            "{ realPart: 1 }",
            complex_input_obj,
            {"real_part": 1, "imag_part": 0},
        )

    def transforms_values_with_out_type():
        # This is an extension of GraphQL.js.
        complex_input_obj = GraphQLInputObjectType(
            "Complex",
            {
                "real": GraphQLInputField(GraphQLFloat),
                "imag": GraphQLInputField(GraphQLFloat),
            },
            out_type=lambda value: complex(value["real"], value["imag"]),
        )
        _test("{ real: 1, imag: 2 }", complex_input_obj, 1 + 2j)


def describe_coerce_default_value():
    def memoizes_coercion():
        coerce_input_value_calls: list[Any] = []

        def coerce_input_value(value):
            coerce_input_value_calls.append(value)
            return value

        spy_scalar = GraphQLScalarType(
            "SpyScalar", coerce_input_value=coerce_input_value
        )

        input_default = GraphQLDefaultInput(literal=StringValueNode(value="hello"))

        input_value = GraphQLInputField(spy_scalar, default=input_default)

        assert coerce_default_value(input_value) == "hello"

        # Call a second time
        assert coerce_default_value(input_value) == "hello"
        assert coerce_input_value_calls == ["hello"]

    def coerces_shared_default_per_type():
        color_enum = GraphQLEnumType("Color", {"RED": 0, "BLUE": 1})
        shared_default = GraphQLDefaultInput("RED")

        color_value = GraphQLInputField(color_enum, default=shared_default)
        string_value = GraphQLInputField(GraphQLString, default=shared_default)

        assert coerce_default_value(color_value) == 0
        assert coerce_default_value(string_value) == "RED"
        assert coerce_default_value(color_value) == 0

    def memoizes_coercion_of_shared_default_per_input_value():
        coerce_input_value_calls: list[Any] = []

        def coerce_input_value(value):
            coerce_input_value_calls.append(value)
            return value

        spy_scalar = GraphQLScalarType(
            "SpyScalar", coerce_input_value=coerce_input_value
        )
        other_spy_scalar = GraphQLScalarType(
            "SpyScalar", coerce_input_value=coerce_input_value
        )

        shared_default = GraphQLDefaultInput(literal=StringValueNode(value="hello"))

        input_value = GraphQLInputField(spy_scalar, default=shared_default)
        other_input_value = GraphQLInputField(other_spy_scalar, default=shared_default)

        assert coerce_default_value(input_value) == "hello"
        assert coerce_default_value(other_input_value) == "hello"

        # Call a second time
        assert coerce_default_value(input_value) == "hello"
        assert coerce_default_value(other_input_value) == "hello"
        assert coerce_input_value_calls == ["hello", "hello"]
