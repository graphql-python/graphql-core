from __future__ import annotations

import gc
import weakref
from importlib import import_module
from math import nan
from typing import Any

import pytest

from graphql import graphql_sync
from graphql.error import GraphQLError
from graphql.execution import ExecutionResult, execute_sync
from graphql.execution.values import (
    get_argument_values,
    get_variable_values,
    input_is_nested_too_deeply,
)
from graphql.language import (
    FieldNode,
    NameNode,
    OperationDefinitionNode,
    StringValueNode,
    ValueNode,
    parse,
)
from graphql.language.parser import MAX_NESTING_DEPTH
from graphql.pyutils import Undefined, suggestion_budget
from graphql.type import (
    GraphQLArgument,
    GraphQLDefaultInput,
    GraphQLEnumType,
    GraphQLEnumValue,
    GraphQLField,
    GraphQLFloat,
    GraphQLInputField,
    GraphQLInputObjectType,
    GraphQLInt,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLScalarType,
    GraphQLSchema,
    GraphQLString,
)
from graphql.utilities import build_schema
from graphql.utilities.value_from_ast_untyped import value_from_ast_untyped

faulty_scalar_error = GraphQLError(
    "FaultyScalarErrorMessage", extensions={"code": "FaultyScalarExtensionCode"}
)


def faulty_coerce_input_value(_value: str) -> str:
    raise faulty_scalar_error


def faulty_coerce_input_literal(_ast: ValueNode) -> str:
    raise faulty_scalar_error


TestFaultyScalar = GraphQLScalarType(
    name="FaultyScalar",
    coerce_input_value=faulty_coerce_input_value,
    coerce_input_literal=faulty_coerce_input_literal,
)


def coerce_complex_input_value(value: str) -> str:
    assert value == "ExternalValue"
    return "InternalValue"


def coerce_input_literal_value(ast: ValueNode) -> str:
    assert isinstance(ast, StringValueNode)
    assert ast.value == "ExternalValue"
    return coerce_complex_input_value(ast.value)


TestComplexScalar = GraphQLScalarType(
    name="ComplexScalar",
    coerce_input_value=coerce_complex_input_value,
    coerce_input_literal=coerce_input_literal_value,
)


def coerce_json_input_value(value: Any) -> Any:
    return value


def coerce_json_input_literal(value: ValueNode) -> Any:
    return value_from_ast_untyped(value)


TestJSONScalar = GraphQLScalarType(
    name="JSONScalar",
    coerce_input_value=coerce_json_input_value,
    coerce_input_literal=coerce_json_input_literal,
)


TestInputObject = GraphQLInputObjectType(
    "TestInputObject",
    {
        "a": GraphQLInputField(GraphQLString),
        "b": GraphQLInputField(GraphQLList(GraphQLString)),
        "c": GraphQLInputField(GraphQLNonNull(GraphQLString)),
        "d": GraphQLInputField(TestComplexScalar),
        "e": GraphQLInputField(TestFaultyScalar),
    },
)

TestCustomInputObject = GraphQLInputObjectType(
    "TestCustomInputObject",
    {"x": GraphQLInputField(GraphQLFloat), "y": GraphQLInputField(GraphQLFloat)},
    out_type=lambda value: f"(x|y) = ({value['x']}|{value['y']})",
)


TestOneOfInputObject = GraphQLInputObjectType(
    "TestOneOfInputObject",
    {
        "a": GraphQLInputField(GraphQLString),
        "b": GraphQLInputField(GraphQLString),
    },
    is_one_of=True,
)


TestNestedInputObject = GraphQLInputObjectType(
    "TestNestedInputObject",
    {
        "na": GraphQLInputField(GraphQLNonNull(TestInputObject)),
        "nb": GraphQLInputField(GraphQLNonNull(GraphQLString)),
    },
)


TestEnum = GraphQLEnumType(
    "TestEnum",
    {
        "NULL": None,
        "UNDEFINED": Undefined,
        "NAN": nan,
        "FALSE": False,
        "CUSTOM": "custom value",
        "DEFAULT_VALUE": GraphQLEnumValue(),
    },
)


def field_with_input_arg(input_arg: GraphQLArgument):
    return GraphQLField(
        GraphQLString,
        args={"input": input_arg},
        resolve=lambda _obj, _info, **args: (
            repr(args["input"]) if "input" in args else None
        ),
    )


NestedType = GraphQLObjectType(
    "NestedType",
    {
        "echo": field_with_input_arg(GraphQLArgument(GraphQLString)),
    },
)


TestType = GraphQLObjectType(
    "TestType",
    {
        "fieldWithEnumInput": field_with_input_arg(GraphQLArgument(TestEnum)),
        "fieldWithNonNullableEnumInput": field_with_input_arg(
            GraphQLArgument(GraphQLNonNull(TestEnum))
        ),
        "fieldWithObjectInput": field_with_input_arg(GraphQLArgument(TestInputObject)),
        "fieldWithOneOfObjectInput": field_with_input_arg(
            GraphQLArgument(TestOneOfInputObject)
        ),
        "fieldWithCustomObjectInput": field_with_input_arg(
            GraphQLArgument(TestCustomInputObject)
        ),
        "fieldWithNullableStringInput": field_with_input_arg(
            GraphQLArgument(GraphQLString)
        ),
        "fieldWithNonNullableStringInput": field_with_input_arg(
            GraphQLArgument(GraphQLNonNull(GraphQLString))
        ),
        "fieldWithDefaultArgumentValue": field_with_input_arg(
            GraphQLArgument(
                GraphQLString, default=GraphQLDefaultInput(value="Hello World")
            )
        ),
        "fieldWithNonNullableStringInputAndDefaultArgValue": field_with_input_arg(
            GraphQLArgument(
                GraphQLNonNull(GraphQLString),
                default=GraphQLDefaultInput(value="Hello World"),
            )
        ),
        "fieldWithNestedInputObject": field_with_input_arg(
            GraphQLArgument(TestNestedInputObject)
        ),
        "fieldWithJSONScalarInput": field_with_input_arg(
            GraphQLArgument(TestJSONScalar)
        ),
        "nested": GraphQLField(NestedType, resolve=lambda *_args: {}),
        "list": field_with_input_arg(GraphQLArgument(GraphQLList(GraphQLString))),
        "nnList": field_with_input_arg(
            GraphQLArgument(GraphQLNonNull(GraphQLList(GraphQLString)))
        ),
        "listNN": field_with_input_arg(
            GraphQLArgument(GraphQLList(GraphQLNonNull(GraphQLString)))
        ),
        "nnListNN": field_with_input_arg(
            GraphQLArgument(GraphQLNonNull(GraphQLList(GraphQLNonNull(GraphQLString))))
        ),
    },
)

TestTypeWithInvalidDefaultArgumentValue = GraphQLObjectType(
    "TestTypeWithInvalidDefaultArgumentValue",
    {
        "fieldWithInvalidDefaultArgumentValue": field_with_input_arg(
            GraphQLArgument(GraphQLString, default=GraphQLDefaultInput(value=123))
        ),
    },
)

TestTypeWithInvalidNestedDefaultArgumentValue = GraphQLObjectType(
    "TestTypeWithInvalidNestedDefaultArgumentValue",
    {
        "fieldWithInvalidNestedDefaultArgumentValue": field_with_input_arg(
            GraphQLArgument(
                GraphQLInputObjectType(
                    "InputWithInvalidNestedFieldDefault",
                    {
                        "foo": GraphQLInputField(
                            GraphQLString,
                            default=GraphQLDefaultInput(value=123),
                        )
                    },
                ),
                default=GraphQLDefaultInput(value={}),
            )
        ),
    },
)

schema = GraphQLSchema(TestType)


def execute_query(
    query: str, variable_values: dict[str, Any] | None = None
) -> ExecutionResult:
    document = parse(query)
    return execute_sync(schema, document, variable_values=variable_values)


def execute_query_with_fragment_arguments(
    query: str, variable_values: dict[str, Any] | None = None
) -> ExecutionResult:
    document = parse(query, experimental_fragment_arguments=True)
    return execute_sync(schema, document, variable_values=variable_values)


def describe_execute_handles_inputs():
    def describe_handles_objects_and_nullability():
        def describe_using_inline_struct():
            def executes_with_complex_input():
                result = execute_query(
                    """
                    {
                      fieldWithObjectInput(
                        input: {a: "foo", b: ["bar"], c: "baz"})
                    }
                    """
                )

                assert result == (
                    {"fieldWithObjectInput": "{'a': 'foo', 'b': ['bar'], 'c': 'baz'}"},
                    None,
                )

            def executes_with_custom_input():
                # This is an extension of GraphQL.js.
                result = execute_query(
                    """
                    {
                      fieldWithCustomObjectInput(
                        input: {x: -3.0, y: 4.5})
                    }
                    """
                )

                assert result == (
                    {"fieldWithCustomObjectInput": "'(x|y) = (-3.0|4.5)'"},
                    None,
                )

            def properly_parses_single_value_to_list():
                result = execute_query(
                    """
                    {
                      fieldWithObjectInput(input: {a: "foo", b: "bar", c: "baz"})
                    }
                    """
                )

                assert result == (
                    {"fieldWithObjectInput": "{'a': 'foo', 'b': ['bar'], 'c': 'baz'}"},
                    None,
                )

            def properly_parses_null_value_to_null():
                result = execute_query(
                    """
                    {
                      fieldWithObjectInput(
                        input: {a: null, b: null, c: "C", d: null})
                    }
                    """
                )

                assert result == (
                    {
                        "fieldWithObjectInput": "{'a': None, 'b': None,"
                        " 'c': 'C', 'd': None}"
                    },
                    None,
                )

            def properly_parses_null_value_in_list():
                result = execute_query(
                    """
                    {
                      fieldWithObjectInput(input: {b: ["A",null,"C"], c: "C"})
                    }
                    """
                )

                assert result == (
                    {"fieldWithObjectInput": "{'b': ['A', None, 'C'], 'c': 'C'}"},
                    None,
                )

            def does_not_use_incorrect_value():
                result = execute_query(
                    """
                    {
                      fieldWithObjectInput(input: ["foo", "bar", "baz"])
                    }
                    """
                )

                assert result == (
                    {"fieldWithObjectInput": None},
                    [
                        {
                            "message": "Argument 'input' has invalid value:"
                            " Expected value of type 'TestInputObject'"
                            ' to be an object, found: ["foo", "bar", "baz"].',
                            "path": ["fieldWithObjectInput"],
                            "locations": [(3, 51)],
                        }
                    ],
                )

            def properly_runs_coerce_input_literal_on_complex_scalar_types():
                result = execute_query(
                    """
                    {
                      fieldWithObjectInput(input: {c: "foo", d: "ExternalValue"})
                    }
                    """
                )

                assert result == (
                    {"fieldWithObjectInput": "{'c': 'foo', 'd': 'InternalValue'}"},
                    None,
                )

            def errors_on_faulty_scalar_type_input():
                result = execute_query(
                    """
                    {
                      fieldWithObjectInput(input: {c: "foo", e: "bar"})
                    }
                    """
                )

                assert result == (
                    {"fieldWithObjectInput": None},
                    [
                        {
                            "message": "Argument 'input' has invalid value at .e:"
                            " FaultyScalarErrorMessage",
                            "path": ["fieldWithObjectInput"],
                            "locations": [(3, 23)],
                            "extensions": {"code": "FaultyScalarExtensionCode"},
                        }
                    ],
                )
                assert faulty_scalar_error.message == "FaultyScalarErrorMessage"

        def describe_using_variables():
            doc = """
                query ($input: TestInputObject) {
                  fieldWithObjectInput(input: $input)
                }
                """

            def executes_with_complex_input():
                params = {"input": {"a": "foo", "b": ["bar"], "c": "baz"}}
                result = execute_query(doc, params)

                assert result == (
                    {"fieldWithObjectInput": "{'a': 'foo', 'b': ['bar'], 'c': 'baz'}"},
                    None,
                )

            def uses_undefined_when_variable_not_provided():
                result = execute_query(
                    """
                    query q($input: String) {
                      fieldWithNullableStringInput(input: $input)
                    }
                    """,
                    {},
                )  # Intentionally missing variable values.

                assert result == ({"fieldWithNullableStringInput": None}, None)

            def uses_null_when_variable_provided_explicit_null_value():
                result = execute_query(
                    """
                    query q($input: String) {
                      fieldWithNullableStringInput(input: $input)
                    }
                    """,
                    {"input": None},
                )

                assert result == ({"fieldWithNullableStringInput": "None"}, None)

            def preserves_explicit_null_variables_within_input_object_literals():
                result = execute_query(
                    """
                    query q($input: String) {
                      fieldWithObjectInput(input: { a: $input, c: "baz" })
                    }
                    """,
                    {"input": None},
                )

                assert result == (
                    {"fieldWithObjectInput": "{'a': None, 'c': 'baz'}"},
                    None,
                )

            def uses_default_value_when_not_provided():
                result = execute_query(
                    """
                    query ($input: TestInputObject = {
                      a: "foo", b: ["bar"], c: "baz"}) {
                        fieldWithObjectInput(input: $input)
                    }
                    """
                )

                assert result == (
                    {"fieldWithObjectInput": "{'a': 'foo', 'b': ['bar'], 'c': 'baz'}"},
                    None,
                )

            def reports_invalid_default_values_with_variable_definition_locations():
                result = execute_query(
                    "query ($input: String = 123)"
                    " { fieldWithNullableStringInput(input: $input) }"
                )

                assert result == (
                    None,
                    [
                        {
                            "message": "Variable '$input' has invalid default value:"
                            " String cannot represent a non string value: 123",
                            "locations": [(1, 8)],
                        }
                    ],
                )

            def preserves_scalar_error_extensions_on_a_variable_default():
                result = execute_query(
                    "query ($v: FaultyScalar = 1)"
                    ' { fieldWithObjectInput(input: { c: "ok", e: $v }) }'
                )

                assert result == (
                    None,
                    [
                        {
                            "message": "Variable '$v' has invalid default value:"
                            " FaultyScalarErrorMessage",
                            "locations": [(1, 8)],
                            "extensions": {"code": "FaultyScalarExtensionCode"},
                        }
                    ],
                )

            def includes_suggestions_for_invalid_default_values():
                result = execute_sync(
                    schema,
                    parse(
                        'query ($input: TestInputObject = { c: "ok", aa: "x" })'
                        " { fieldWithObjectInput(input: $input) }"
                    ),
                )

                assert result == (
                    None,
                    [
                        {
                            "message": "Variable '$input' has invalid default value:"
                            " Expected value of type 'TestInputObject' not to include"
                            " unknown field 'aa'. Did you mean 'a'?"
                            ' Found: { c: "ok", aa: "x" }.',
                            "locations": [(1, 8)],
                        }
                    ],
                )

            def hides_suggestions_for_invalid_default_values_when_specified():
                result = execute_sync(
                    schema,
                    parse(
                        'query ($input: TestInputObject = { c: "ok", aa: "x" })'
                        " { fieldWithObjectInput(input: $input) }"
                    ),
                    hide_suggestions=True,
                )

                assert result == (
                    None,
                    [
                        {
                            "message": "Variable '$input' has invalid default value:"
                            " Expected value of type 'TestInputObject' not to include"
                            " unknown field 'aa',"
                            ' found: { c: "ok", aa: "x" }.',
                            "locations": [(1, 8)],
                        }
                    ],
                )

            def does_not_use_default_value_when_provided():
                result = execute_query(
                    """
                    query q($input: String = "Default value") {
                      fieldWithNullableStringInput(input: $input)
                    }
                    """,
                    {"input": "Variable value"},
                )

                assert result == (
                    {"fieldWithNullableStringInput": "'Variable value'"},
                    None,
                )

            def uses_explicit_null_value_instead_of_default_value():
                result = execute_query(
                    """
                    query q($input: String = "Default value") {
                      fieldWithNullableStringInput(input: $input)
                    }
                    """,
                    {"input": None},
                )

                assert result == ({"fieldWithNullableStringInput": "None"}, None)

            def treats_explicitly_undefined_variable_values_as_omitted():
                result = execute_query(
                    """
                    query q($input: String = "Default value") {
                      fieldWithNullableStringInput(input: $input)
                    }
                    """,
                    {"input": Undefined},
                )

                assert result == (
                    {"fieldWithNullableStringInput": "'Default value'"},
                    None,
                )

            def uses_null_default_value_when_not_provided():
                result = execute_query(
                    """
                    query q($input: String = null) {
                      fieldWithNullableStringInput(input: $input)
                    }
                    """,
                    {},
                )  # Intentionally missing variable values.

                assert result == ({"fieldWithNullableStringInput": "None"}, None)

            def properly_parses_single_value_to_list():
                params = {"input": {"a": "foo", "b": "bar", "c": "baz"}}
                result = execute_query(doc, params)

                assert result == (
                    {"fieldWithObjectInput": "{'a': 'foo', 'b': ['bar'], 'c': 'baz'}"},
                    None,
                )

            def executes_with_complex_scalar_input():
                params = {"input": {"c": "foo", "d": "ExternalValue"}}
                result = execute_query(doc, params)

                assert result == (
                    {"fieldWithObjectInput": "{'c': 'foo', 'd': 'InternalValue'}"},
                    None,
                )

            def errors_on_faulty_scalar_type_input():
                params = {"input": {"c": "foo", "e": "ExternalValue"}}
                result = execute_query(doc, params)

                assert result == (
                    None,
                    [
                        {
                            "message": "Variable '$input' has invalid value at .e:"
                            " FaultyScalarErrorMessage",
                            "locations": [(2, 24)],
                            "extensions": {"code": "FaultyScalarExtensionCode"},
                        }
                    ],
                )

            def errors_on_null_for_nested_non_null():
                params = {"input": {"a": "foo", "b": "bar", "c": None}}
                result = execute_query(doc, params)

                assert result == (
                    None,
                    [
                        {
                            "message": "Variable '$input' has invalid value at .c:"
                            " Expected value of non-null type 'String!'"
                            " not to be None.",
                            "locations": [(2, 24)],
                        }
                    ],
                )

            def errors_on_incorrect_type():
                result = execute_query(doc, {"input": "foo bar"})

                assert result == (
                    None,
                    [
                        {
                            "message": "Variable '$input' has invalid value:"
                            " Expected value of type 'TestInputObject'"
                            " to be an object, found: 'foo bar'.",
                            "locations": [(2, 24)],
                            "path": None,
                        }
                    ],
                )

            def errors_on_omission_of_nested_non_null():
                result = execute_query(doc, {"input": {"a": "foo", "b": "bar"}})

                assert result == (
                    None,
                    [
                        {
                            "message": "Variable '$input' has invalid value:"
                            " Expected value of type 'TestInputObject'"
                            " to include required field 'c',"
                            " found: {'a': 'foo', 'b': 'bar'}.",
                            "locations": [(2, 24)],
                        }
                    ],
                )

            def errors_on_deep_nested_errors_and_with_many_errors():
                nested_doc = """
                    query ($input: TestNestedInputObject) {
                      fieldWithNestedObjectInput(input: $input)
                    }
                    """
                result = execute_query(nested_doc, {"input": {"na": {"a": "foo"}}})

                assert result == (
                    None,
                    [
                        {
                            "message": "Variable '$input' has invalid value at .na:"
                            " Expected value of type 'TestInputObject'"
                            " to include required field 'c',"
                            " found: {'a': 'foo'}.",
                            "locations": [(2, 28)],
                        },
                        {
                            "message": "Variable '$input' has invalid value:"
                            " Expected value of type 'TestNestedInputObject'"
                            " to include required field 'nb',"
                            " found: {'na': {'a': 'foo'}}.",
                            "locations": [(2, 28)],
                        },
                    ],
                )

            def errors_on_addition_of_unknown_input_field():
                params = {"input": {"a": "foo", "b": "bar", "c": "baz", "extra": "dog"}}
                result = execute_query(doc, params)

                assert result == (
                    None,
                    [
                        {
                            "message": "Variable '$input' has invalid value:"
                            " Expected value of type 'TestInputObject'"
                            " not to include unknown field 'extra', found:"
                            " {'a': 'foo', 'b': 'bar', 'c': 'baz', 'extra': 'dog'}.",
                            "locations": [(2, 24)],
                        }
                    ],
                )

            def reuses_the_input_preview_for_missing_and_unknown_fields():
                reads = 0

                class Extra:
                    def __inspect__(self):
                        nonlocal reads
                        reads += 1
                        return str(reads)

                result = execute_query(doc, {"input": {"extra": Extra()}})

                assert result.errors
                assert len(result.errors) == 2
                assert reads == 1

            def shortens_the_variable_name_in_a_nested_coercion_error():
                prefix = "v" * 100
                name = prefix + "x"
                result = execute_query(
                    f"query (${name}: TestInputObject)"
                    f" {{ fieldWithObjectInput(input: ${name}) }}",
                    {name: {"a": 1, "c": "ok"}},
                )

                assert result.errors
                assert len(result.errors) == 1
                assert result.errors[0].message == (
                    f"Variable '${prefix}...' has invalid value at .a:"
                    " String cannot represent a non string value: 1"
                )

            def shortens_long_keys_and_values_in_each_input_object_error():
                key_prefix = "k" * 100
                key, value = key_prefix + "y" * 200, "v" * 300
                result = execute_query(doc, {"input": {"a": value, key: 1}})

                # Values are cut in the middle in GraphQL-core.
                printed_key = f"'{key[:117]}...{'y' * 118}'"
                printed_value = f"'{value[:117]}...{value[:118]}'"
                preview = f"{{'a': {printed_value}, {printed_key}: 1}}"
                assert result == (
                    None,
                    [
                        {
                            "message": "Variable '$input' has invalid value: Expected"
                            " value of type 'TestInputObject' to include required"
                            f" field 'c', found: {preview}.",
                            "locations": [(2, 24)],
                        },
                        {
                            "message": "Variable '$input' has invalid value: Expected"
                            " value of type 'TestInputObject' not to include unknown"
                            f" field '{key_prefix}...', found: {preview}.",
                            "locations": [(2, 24)],
                        },
                    ],
                )

    def describe_handles_custom_enum_values():
        def allows_custom_enum_values_as_inputs():
            result = execute_query(
                """
                {
                  null: fieldWithEnumInput(input: NULL)
                  NaN: fieldWithEnumInput(input: NAN)
                  false: fieldWithEnumInput(input: FALSE)
                  customValue: fieldWithEnumInput(input: CUSTOM)
                  defaultValue: fieldWithEnumInput(input: DEFAULT_VALUE)
                }
                """
            )

            assert result == (
                {
                    "null": "None",
                    "NaN": "nan",
                    "false": "False",
                    "customValue": "'custom value'",
                    # different from graphql.js, enum values are always wrapped
                    "defaultValue": "None",
                },
                None,
            )

        def allows_non_nullable_inputs_to_have_null_as_enum_custom_value():
            result = execute_query(
                """
                {
                   fieldWithNonNullableEnumInput(input: NULL)
                }
                """
            )

            assert result == ({"fieldWithNonNullableEnumInput": "None"}, None)

    def describe_handles_nullable_scalars():
        def allows_nullable_inputs_to_be_omitted():
            result = execute_query(
                """
                {
                  fieldWithNullableStringInput
                }
                """
            )

            assert result == ({"fieldWithNullableStringInput": None}, None)

        def allows_nullable_inputs_to_be_omitted_in_a_variable():
            result = execute_query(
                """
                query ($value: String) {
                  fieldWithNullableStringInput(input: $value)
                }
                """
            )

            assert result == ({"fieldWithNullableStringInput": None}, None)

        def allows_nullable_inputs_to_be_omitted_in_an_unlisted_variable():
            result = execute_query(
                """
                query SetsNullable {
                  fieldWithNullableStringInput(input: $value)
                }
                """
            )

            assert result == ({"fieldWithNullableStringInput": None}, None)

        def allows_nullable_inputs_to_be_set_to_null_in_a_variable():
            doc = """
                query SetsNullable($value: String) {
                  fieldWithNullableStringInput(input: $value)
                }
                """
            result = execute_query(doc, {"value": None})

            assert result == ({"fieldWithNullableStringInput": "None"}, None)

        def allows_nullable_inputs_to_be_set_to_a_value_in_a_variable():
            doc = """
                query SetsNullable($value: String) {
                  fieldWithNullableStringInput(input: $value)
                }
                """
            result = execute_query(doc, {"value": "a"})

            assert result == ({"fieldWithNullableStringInput": "'a'"}, None)

        def allows_nullable_inputs_to_be_set_to_a_value_directly():
            result = execute_query(
                """
                {
                  fieldWithNullableStringInput(input: "a")
                }
                """
            )

            assert result == ({"fieldWithNullableStringInput": "'a'"}, None)

    def describe_handles_non_nullable_scalars():
        def allows_non_nullable_variable_to_be_omitted_given_a_default():
            result = execute_query(
                """
                query ($value: String! = "default") {
                  fieldWithNullableStringInput(input: $value)
                }
                """
            )

            assert result == ({"fieldWithNullableStringInput": "'default'"}, None)

        def allows_non_nullable_inputs_to_be_omitted_given_a_default():
            result = execute_query(
                """
                query ($value: String = "default") {
                  fieldWithNonNullableStringInput(input: $value)
                }
                """
            )

            assert result == ({"fieldWithNonNullableStringInput": "'default'"}, None)

        def does_not_allow_non_nullable_inputs_to_be_omitted_in_a_variable():
            result = execute_query(
                """
                query ($value: String!) {
                  fieldWithNonNullableStringInput(input: $value)
                }
                """
            )

            assert result == (
                None,
                [
                    {
                        "message": "Variable '$value' has invalid value:"
                        " Expected a value of non-null type 'String!'"
                        " to be provided.",
                        "locations": [(2, 24)],
                        "path": None,
                    }
                ],
            )

        def does_not_allow_non_nullable_inputs_to_be_set_to_null_in_variable():
            doc = """
                query ($value: String!) {
                  fieldWithNonNullableStringInput(input: $value)
                }
                """
            result = execute_query(doc, {"value": None})

            assert result == (
                None,
                [
                    {
                        "message": "Variable '$value' has invalid value:"
                        " Expected value of non-null type 'String!'"
                        " not to be None.",
                        "locations": [(2, 24)],
                        "path": None,
                    }
                ],
            )

        def allows_non_nullable_inputs_to_be_set_to_a_value_in_a_variable():
            doc = """
                query ($value: String!) {
                  fieldWithNonNullableStringInput(input: $value)
                }
                """
            result = execute_query(doc, {"value": "a"})

            assert result == ({"fieldWithNonNullableStringInput": "'a'"}, None)

        def allows_non_nullable_inputs_to_be_set_to_a_value_directly():
            result = execute_query(
                """
                {
                  fieldWithNonNullableStringInput(input: "a")
                }
                """
            )

            assert result == ({"fieldWithNonNullableStringInput": "'a'"}, None)

        def reports_error_for_missing_non_nullable_inputs():
            result = execute_query("{ fieldWithNonNullableStringInput }")

            assert result == (
                {"fieldWithNonNullableStringInput": None},
                [
                    {
                        "message": "Argument 'input' of required type 'String!'"
                        " was not provided.",
                        "locations": [(1, 3)],
                        "path": ["fieldWithNonNullableStringInput"],
                    }
                ],
            )

        def reports_error_for_array_passed_into_string_input():
            doc = """
                query ($value: String!) {
                  fieldWithNonNullableStringInput(input: $value)
                }
                """
            result = execute_query(doc, {"value": [1, 2, 3]})

            assert result == (
                None,
                [
                    {
                        "message": "Variable '$value' has invalid value:"
                        " String cannot represent a non string value: [1, 2, 3]",
                        "locations": [(2, 24)],
                        "path": None,
                    }
                ],
            )

            errors = result.errors
            assert errors
            assert errors[0].original_error

        def reports_error_for_array_literal_passed_into_string_input():
            result = execute_query(
                """
                {
                  fieldWithNonNullableStringInput(input: [1, 2, 3])
                }
                """
            )

            assert result == (
                {"fieldWithNonNullableStringInput": None},
                [
                    {
                        "message": "Argument 'input' has invalid value:"
                        " String cannot represent a non string value: [1, 2, 3]",
                        "locations": [(3, 58)],
                        "path": ["fieldWithNonNullableStringInput"],
                    }
                ],
            )

        def reports_error_for_non_provided_variables_for_non_nullable_inputs():
            # Note: this test would typically fail validation before
            # encountering this execution error, however for queries which
            # previously validated and are being run against a new schema which
            # have introduced a breaking change to make a formerly non-required
            # argument required, this asserts failure before allowing the
            # underlying code to receive a non-null value.
            result = execute_query(
                """
                {
                  fieldWithNonNullableStringInput(input: $foo)
                }
                """
            )

            assert result == (
                {"fieldWithNonNullableStringInput": None},
                [
                    {
                        "message": "Argument 'input' has invalid value:"
                        " Expected variable '$foo' provided to type 'String!'"
                        " to provide a runtime value.",
                        "locations": [(3, 58)],
                        "path": ["fieldWithNonNullableStringInput"],
                    }
                ],
            )

    # Note: the below is non-specified custom graphql-core behavior.
    def describe_handles_custom_scalars_with_embedded_variables():
        expected = "{'a': 'foo', 'b': ['bar'], 'c': 'baz'}"

        def allows_custom_scalars():
            result = execute_query(
                """
                {
                  fieldWithJSONScalarInput(input: { a: "foo", b: ["bar"], c: "baz" })
                }
                """
            )

            assert result == ({"fieldWithJSONScalarInput": expected}, None)

        def allows_custom_scalars_with_non_embedded_variables():
            result = execute_query(
                """
                query ($input: JSONScalar) {
                  fieldWithJSONScalarInput(input: $input)
                }
                """,
                {"input": {"a": "foo", "b": ["bar"], "c": "baz"}},
            )

            assert result == ({"fieldWithJSONScalarInput": expected}, None)

        def allows_custom_scalars_with_embedded_operation_variables():
            result = execute_query(
                """
                query ($input: String) {
                  fieldWithJSONScalarInput(input: { a: $input, b: ["bar"], c: "baz" })
                }
                """,
                {"input": "foo"},
            )

            assert result == ({"fieldWithJSONScalarInput": expected}, None)

        def rejects_an_invalid_object_key_when_embedding_a_variable_in_a_literal():
            result = execute_query(
                """
                query ($input: JSONScalar) {
                  direct: fieldWithJSONScalarInput(input: $input)
                  embedded: fieldWithJSONScalarInput(input: { headers: $input })
                }
                """,
                {"input": {"content-type": "json"}},
            )

            assert result == (
                {"direct": "{'content-type': 'json'}", "embedded": None},
                [
                    {
                        "message": "Argument 'input' has invalid value: Cannot convert"
                        " variable '$input' to a literal of type 'JSONScalar'.",
                        "locations": [(4, 72)],
                        "path": ["embedded"],
                    }
                ],
            )

        def allows_custom_scalars_with_embedded_fragment_variables():
            result = execute_query_with_fragment_arguments(
                """
                {
                  ...JSONFragment(input: "foo")
                }
                fragment JSONFragment($input: String) on TestType {
                  fieldWithJSONScalarInput(input: { a: $input, b: ["bar"], c: "baz" })
                }
                """
            )

            assert result == ({"fieldWithJSONScalarInput": expected}, None)

        def uses_the_fragment_default_in_a_custom_scalar_when_a_variable_is_omitted():
            result = execute_query_with_fragment_arguments(
                """
                query ($value: String) {
                  ...JSONFragment(input: $value)
                }
                fragment JSONFragment($input: String = "foo") on TestType {
                  fieldWithJSONScalarInput(input: { a: $input })
                }
                """
            )

            assert result == ({"fieldWithJSONScalarInput": "{'a': 'foo'}"}, None)

        def omits_an_embedded_object_field_when_a_forwarded_variable_has_no_value():
            result = execute_query_with_fragment_arguments(
                """
                query ($value: String) {
                  ...JSONFragment(input: $value)
                }
                fragment JSONFragment($input: String) on TestType {
                  fieldWithJSONScalarInput(input: { a: $input, b: [$input] })
                }
                """
            )

            assert result == ({"fieldWithJSONScalarInput": "{'b': [None]}"}, None)

        def allows_custom_scalars_with_embedded_nested_fragment_variables():
            result = execute_query_with_fragment_arguments(
                """
                {
                  ...JSONFragment(input1: "foo")
                }
                fragment JSONFragment($input1: String) on TestType {
                  ...JSONNestedFragment(input2: $input1)
                }
                fragment JSONNestedFragment($input2: String) on TestType {
                  fieldWithJSONScalarInput(input: { a: $input2, b: ["bar"], c: "baz" })
                }
                """
            )

            assert result == ({"fieldWithJSONScalarInput": expected}, None)

    def describe_handles_lists_and_nullability():
        def allows_lists_to_be_null():
            doc = """
                query ($input: [String]) {
                  list(input: $input)
                }
                """
            result = execute_query(doc, {"input": None})

            assert result == ({"list": "None"}, None)

        def allows_lists_to_contain_values():
            doc = """
                query ($input: [String]) {
                  list(input: $input)
                }
                """
            result = execute_query(doc, {"input": ["A"]})

            assert result == ({"list": "['A']"}, None)

        def allows_lists_to_contain_null():
            doc = """
                query ($input: [String]) {
                  list(input: $input)
                }
                """

            result = execute_query(doc, {"input": ["A", None, "B"]})

            assert result == ({"list": "['A', None, 'B']"}, None)

        def does_not_allow_non_null_lists_to_be_null():
            doc = """
                query ($input: [String]!) {
                  nnList(input: $input)
                }
                """

            result = execute_query(doc, {"input": None})

            assert result == (
                None,
                [
                    {
                        "message": "Variable '$input' has invalid value:"
                        " Expected value of non-null type '[String]!'"
                        " not to be None.",
                        "locations": [(2, 24)],
                        "path": None,
                    }
                ],
            )

        def allows_non_null_lists_to_contain_values():
            doc = """
                query ($input: [String]!) {
                  nnList(input: $input)
                }
                """

            result = execute_query(doc, {"input": ["A"]})

            assert result == ({"nnList": "['A']"}, None)

        def allows_non_null_lists_to_contain_null():
            doc = """
                query ($input: [String]!) {
                  nnList(input: $input)
                }
                """

            result = execute_query(doc, {"input": ["A", None, "B"]})

            assert result == ({"nnList": "['A', None, 'B']"}, None)

        def allows_lists_of_non_nulls_to_be_null():
            doc = """
                query ($input: [String!]) {
                  listNN(input: $input)
                }
                """

            result = execute_query(doc, {"input": None})

            assert result == ({"listNN": "None"}, None)

        def allows_lists_of_non_nulls_to_contain_values():
            doc = """
                query ($input: [String!]) {
                  listNN(input: $input)
                }
                """

            result = execute_query(doc, {"input": ["A"]})

            assert result == ({"listNN": "['A']"}, None)

        def does_not_allow_lists_of_non_nulls_to_contain_null():
            doc = """
                query ($input: [String!]) {
                  listNN(input: $input)
                }
                """
            result = execute_query(doc, {"input": ["A", None, "B"]})

            assert result == (
                None,
                [
                    {
                        "message": "Variable '$input' has invalid value at [1]:"
                        " Expected value of non-null type 'String!'"
                        " not to be None.",
                        "locations": [(2, 24)],
                    }
                ],
            )

        def reports_invalid_items_even_when_coercion_exhausts_the_iterator():
            doc = """
                query ($input: [String!]) {
                  listNN(input: $input)
                }
                """
            result = execute_query(doc, {"input": (item for item in ("A", None))})

            assert result == (
                None,
                [
                    {
                        "message": "Variable '$input'"
                        " has invalid value for type '[String!]'.",
                        "locations": [(2, 24)],
                    }
                ],
            )

        def does_not_allow_non_null_lists_of_non_nulls_to_be_null():
            doc = """
                query ($input: [String!]!) {
                  nnListNN(input: $input)
                }
                """
            result = execute_query(doc, {"input": None})

            assert result == (
                None,
                [
                    {
                        "message": "Variable '$input' has invalid value:"
                        " Expected value of non-null type '[String!]!'"
                        " not to be None.",
                        "locations": [(2, 24)],
                    }
                ],
            )

        def allows_non_null_lists_of_non_nulls_to_contain_values():
            doc = """
                query ($input: [String!]!) {
                  nnListNN(input: $input)
                }
                """
            result = execute_query(doc, {"input": ["A"]})

            assert result == ({"nnListNN": "['A']"}, None)

        def does_not_allow_non_null_lists_of_non_nulls_to_contain_null():
            doc = """
                query ($input: [String!]!) {
                  nnListNN(input: $input)
                }
                """
            result = execute_query(doc, {"input": ["A", None, "B"]})

            assert result == (
                None,
                [
                    {
                        "message": "Variable '$input' has invalid value at [1]:"
                        " Expected value of non-null type 'String!'"
                        " not to be None.",
                        "locations": [(2, 24)],
                        "path": None,
                    }
                ],
            )

        def does_not_allow_invalid_types_to_be_used_as_values():
            doc = """
                query ($input: TestType!) {
                  fieldWithObjectInput(input: $input)
                }
                """
            result = execute_query(doc, {"input": {"list": ["A", "B"]}})

            assert result == (
                None,
                [
                    {
                        "message": "Variable '$input' expected value"
                        " of type 'TestType!' which cannot"
                        " be used as an input type.",
                        "locations": [(2, 32)],
                    }
                ],
            )

        def does_not_allow_unknown_types_to_be_used_as_values():
            doc = """
                query ($input: UnknownType!) {
                  fieldWithObjectInput(input: $input)
                }
                """
            result = execute_query(doc, {"input": "whoKnows"})

            assert result == (
                None,
                [
                    {
                        "message": "Variable '$input' expected value"
                        " of type 'UnknownType!' which cannot"
                        " be used as an input type.",
                        "locations": [(2, 32)],
                    }
                ],
            )

    def describe_using_fragment_arguments():
        def when_there_are_no_fragment_arguments():
            result = execute_query_with_fragment_arguments(
                """
                query {
                  ...a
                }
                fragment a on TestType {
                  fieldWithNonNullableStringInput(input: "A")
                }
                """
            )
            assert result == (
                {"fieldWithNonNullableStringInput": "'A'"},
                None,
            )

        def when_a_value_is_required_and_provided():
            result = execute_query_with_fragment_arguments(
                """
                query {
                  ...a(value: "A")
                }
                fragment a($value: String!) on TestType {
                  fieldWithNonNullableStringInput(input: $value)
                }
                """
            )
            assert result == (
                {"fieldWithNonNullableStringInput": "'A'"},
                None,
            )

        def when_a_value_is_required_and_not_provided():
            result = execute_query_with_fragment_arguments(
                """
                query {
                  ...a
                }
                fragment a($value: String!) on TestType {
                  fieldWithNullableStringInput(input: $value)
                }
                """
            )
            assert result == (
                None,
                [
                    {
                        "message": "Variable '$value' defined by fragment 'a'"
                        " of required type 'String!' was not provided.",
                        "locations": [(3, 19)],
                    }
                ],
            )

        def truncates_the_names_of_the_fragment_and_its_required_variable():
            prefix = "F" * 100
            result = execute_query_with_fragment_arguments(
                f"""
                {{ ...{prefix}X }}
                fragment {prefix}X(${prefix}Y: String!) on TestType {{
                  fieldWithNullableStringInput(input: ${prefix}Y)
                }}
                """
            )
            assert result == (
                None,
                [
                    {
                        "message": f"Variable '${prefix}...'"
                        f" defined by fragment '{prefix}...'"
                        " of required type 'String!' was not provided.",
                        "locations": [(2, 19)],
                    }
                ],
            )

        def when_the_definition_has_a_default_and_is_provided():
            result = execute_query_with_fragment_arguments(
                """
                query {
                  ...a(value: "A")
                }
                fragment a($value: String! = "B") on TestType {
                  fieldWithNonNullableStringInput(input: $value)
                }
                """
            )
            assert result == (
                {"fieldWithNonNullableStringInput": "'A'"},
                None,
            )

        def when_the_definition_has_a_default_and_is_not_provided():
            result = execute_query_with_fragment_arguments(
                """
                query {
                  ...a
                }
                fragment a($value: String! = "B") on TestType {
                  fieldWithNonNullableStringInput(input: $value)
                }
                """
            )
            assert result == (
                {"fieldWithNonNullableStringInput": "'B'"},
                None,
            )

        def when_the_definition_has_an_invalid_default_and_is_not_provided():
            result = execute_query_with_fragment_arguments(
                "query { ...a } fragment a($value: String = 123) on TestType"
                " { fieldWithNullableStringInput(input: $value) }"
            )

            assert result == (
                None,
                [
                    {
                        "message": "Variable '$value' defined by fragment 'a'"
                        " has invalid default value:"
                        " String cannot represent a non string value: 123",
                        "locations": [(1, 9)],
                    }
                ],
            )

        def preserves_scalar_error_extensions_on_a_fragment_variable_default():
            result = execute_query_with_fragment_arguments(
                "query { ...F } fragment F($v: FaultyScalar = 1) on TestType"
                ' { fieldWithObjectInput(input: { c: "ok", e: $v }) }'
            )

            assert result == (
                None,
                [
                    {
                        "message": "Variable '$v' defined by fragment 'F'"
                        " has invalid default value: FaultyScalarErrorMessage",
                        "locations": [(1, 9)],
                        "extensions": {"code": "FaultyScalarExtensionCode"},
                    }
                ],
            )

        def does_not_allow_invalid_types_to_be_used_as_fragment_variables():
            result = execute_query_with_fragment_arguments(
                """
                query {
                  ...a
                }
                fragment a($value: TestType!) on TestType {
                  fieldWithNullableStringInput(input: $value)
                }
                """
            )
            assert result == (
                None,
                [
                    {
                        "message": "Variable '$value' expected value of type"
                        " 'TestType!' which cannot be used as an input type.",
                        "locations": [(5, 36)],
                    }
                ],
            )

        def when_a_default_is_not_provided_and_spreads_another_fragment():
            result = execute_query_with_fragment_arguments(
                """
                query {
                  ...a
                }
                fragment a($a: String! = "B") on TestType {
                  ...b(b: $a)
                }
                fragment b($b: String!) on TestType {
                  fieldWithNonNullableStringInput(input: $b)
                }
                """
            )
            assert result == (
                {"fieldWithNonNullableStringInput": "'B'"},
                None,
            )

        def when_the_definition_has_a_non_nullable_default_and_is_provided_null():
            result = execute_query_with_fragment_arguments(
                """
                query {
                  ...a(value: null)
                }
                fragment a($value: String! = "B") on TestType {
                  fieldWithNullableStringInput(input: $value)
                }
                """
            )
            assert result == (
                None,
                [
                    {
                        "message": "Variable '$value' defined by fragment 'a'"
                        " has invalid value: Expected value of non-null type"
                        " 'String!' not to be None.",
                        "locations": [(3, 31)],
                    }
                ],
            )

        def when_the_definition_has_no_default_and_is_not_provided():
            result = execute_query_with_fragment_arguments(
                """
                query {
                  ...a
                }
                fragment a($value: String) on TestType {
                  fieldWithNonNullableStringInputAndDefaultArgValue(input: $value)
                }
                """
            )
            assert result == (
                {"fieldWithNonNullableStringInputAndDefaultArgValue": "'Hello World'"},
                None,
            )

        def when_an_argument_is_shadowed_by_an_operation_variable():
            result = execute_query_with_fragment_arguments(
                """
                query($x: String! = "A") {
                  ...a(x: "B")
                }
                fragment a($x: String) on TestType {
                  fieldWithNullableStringInput(input: $x)
                }
                """
            )
            assert result == (
                {"fieldWithNullableStringInput": "'B'"},
                None,
            )

        def when_a_nullable_argument_without_field_default_is_shadowed():
            result = execute_query_with_fragment_arguments(
                """
                query($x: String = "A") {
                  ...a
                }
                fragment a($x: String) on TestType {
                  fieldWithNullableStringInput(input: $x)
                }
                """
            )
            assert result == (
                {"fieldWithNullableStringInput": None},
                None,
            )

        def when_a_nullable_argument_with_field_default_is_shadowed():
            result = execute_query_with_fragment_arguments(
                """
                query($x: String = "A") {
                  ...a
                }
                fragment a($x: String) on TestType {
                  fieldWithNonNullableStringInputAndDefaultArgValue(input: $x)
                }
                """
            )
            assert result == (
                {"fieldWithNonNullableStringInputAndDefaultArgValue": "'Hello World'"},
                None,
            )

        def when_a_fragment_variable_is_shadowed_but_defined_in_op_variables():
            result = execute_query_with_fragment_arguments(
                """
                query($x: String = "A") {
                  ...a
                }
                fragment a($x: String) on TestType {
                  ...b
                }

                fragment b on TestType {
                  fieldWithNullableStringInput(input: $x)
                }
                """
            )
            assert result == (
                {"fieldWithNullableStringInput": "'A'"},
                None,
            )

        def when_a_fragment_is_used_with_different_args():
            result = execute_query_with_fragment_arguments(
                """
                query($x: String = "Hello") {
                  a: nested {
                    ...a(x: "a")
                  }
                  b: nested {
                    ...a(x: "b", b: true)
                  }
                  hello: nested {
                    ...a(x: $x)
                  }
                }
                fragment a($x: String, $b: Boolean = false) on NestedType {
                  a: echo(input: $x) @skip(if: $b)
                  b: echo(input: $x) @include(if: $b)
                }
                """
            )
            assert result == (
                {
                    "a": {"a": "'a'"},
                    "b": {"b": "'b'"},
                    "hello": {"a": "'Hello'"},
                },
                None,
            )

        def when_the_argument_variable_is_nested_in_a_complex_type():
            result = execute_query_with_fragment_arguments(
                """
                query {
                  ...a(value: "C")
                }
                fragment a($value: String) on TestType {
                  list(input: ["A", "B", $value, "D"])
                }
                """
            )
            assert result == (
                {"list": "['A', 'B', 'C', 'D']"},
                None,
            )

        def when_argument_variables_are_used_recursively():
            result = execute_query_with_fragment_arguments(
                """
                query {
                  ...a(aValue: "C")
                }
                fragment a($aValue: String) on TestType {
                  ...b(bValue: $aValue)
                }
                fragment b($bValue: String) on TestType {
                  list(input: ["A", "B", $bValue, "D"])
                }
                """
            )
            assert result == (
                {"list": "['A', 'B', 'C', 'D']"},
                None,
            )

        def when_same_name_argument_variables_used_directly_and_recursively():
            result = execute_query_with_fragment_arguments(
                """
                query {
                  ...a(value: "A")
                }
                fragment a($value: String!) on TestType {
                  ...b(value: "B")
                  fieldInFragmentA: fieldWithNonNullableStringInput(input: $value)
                }
                fragment b($value: String!) on TestType {
                  fieldInFragmentB: fieldWithNonNullableStringInput(input: $value)
                }
                """
            )
            assert result == (
                {
                    "fieldInFragmentA": "'A'",
                    "fieldInFragmentB": "'B'",
                },
                None,
            )

        def when_argument_passed_in_as_list():
            result = execute_query_with_fragment_arguments(
                """
                query Q($opValue: String = "op") {
                  ...a(aValue: "A")
                }
                fragment a($aValue: String, $bValue: String) on TestType {
                  ...b(aValue: [$aValue, "B"], bValue: [$bValue, $opValue])
                }
                fragment b(
                  $aValue: [String], $bValue: [String], $cValue: String
                ) on TestType {
                  aList: list(input: $aValue)
                  bList: list(input: $bValue)
                  cList: list(input: [$cValue])
                }
                """
            )
            assert result == (
                {
                    "aList": "['A', 'B']",
                    "bList": "[None, 'op']",
                    "cList": "[None]",
                },
                None,
            )

        def when_argument_passed_to_a_directive():
            result = execute_query_with_fragment_arguments(
                """
                query {
                  ...a(value: true)
                }
                fragment a($value: Boolean!) on TestType {
                  fieldWithNonNullableStringInput @skip(if: $value)
                }
                """
            )
            assert result == ({}, None)

        def when_argument_passed_to_a_directive_on_a_nested_field():
            result = execute_query_with_fragment_arguments(
                """
                query {
                  ...a(value: true)
                }
                fragment a($value: Boolean!) on TestType {
                  nested { echo(input: "echo") @skip(if: $value) }
                }
                """
            )
            assert result == ({"nested": {}}, None)

    def describe_execute_uses_argument_default_values():
        def when_no_argument_provided():
            result = execute_query("{ fieldWithDefaultArgumentValue }")

            assert result == ({"fieldWithDefaultArgumentValue": "'Hello World'"}, None)

        def when_the_field_node_has_no_arguments():
            field = TestType.fields["fieldWithDefaultArgumentValue"]
            node = FieldNode(name=NameNode(value="fieldWithDefaultArgumentValue"))
            assert not node.arguments
            assert get_argument_values(field, node) == {"input": "Hello World"}

        def when_omitted_variable_provided():
            result = execute_query(
                """
                query ($optional: String) {
                  fieldWithDefaultArgumentValue(input: $optional)
                }
                """
            )

            assert result == ({"fieldWithDefaultArgumentValue": "'Hello World'"}, None)

        def not_when_argument_cannot_be_coerced():
            result = execute_query(
                """
                {
                  fieldWithDefaultArgumentValue(input: WRONG_TYPE)
                }
                """
            )

            assert result == (
                {"fieldWithDefaultArgumentValue": None},
                [
                    {
                        "message": "Argument 'input' has invalid value:"
                        " String cannot represent a non string value: WRONG_TYPE",
                        "locations": [(3, 56)],
                        "path": ["fieldWithDefaultArgumentValue"],
                    }
                ],
            )

        def when_no_runtime_value_is_provided_to_a_non_null_argument():
            result = execute_query(
                """
                query optionalVariable($optional: String) {
                  fieldWithNonNullableStringInputAndDefaultArgValue(input: $optional)
                }
                """
            )

            assert result == (
                {"fieldWithNonNullableStringInputAndDefaultArgValue": "'Hello World'"},
                None,
            )

        def localizes_invalid_default_value_errors_during_execution():
            schema_with_invalid_default_argument_value = GraphQLSchema(
                TestTypeWithInvalidDefaultArgumentValue, assume_valid=True
            )

            result = execute_sync(
                schema_with_invalid_default_argument_value,
                parse("{ fieldWithInvalidDefaultArgumentValue }"),
            )

            assert result == (
                {"fieldWithInvalidDefaultArgumentValue": None},
                [
                    {
                        "message": "Argument 'input' has invalid default value:"
                        " String cannot represent a non string value: 123",
                        "locations": [(1, 3)],
                        "path": ["fieldWithInvalidDefaultArgumentValue"],
                    }
                ],
            )

        def localizes_nested_invalid_field_default_value_errors_during_execution():
            schema_with_invalid_nested_default_argument_value = GraphQLSchema(
                TestTypeWithInvalidNestedDefaultArgumentValue, assume_valid=True
            )

            result = execute_sync(
                schema_with_invalid_nested_default_argument_value,
                parse("{ fieldWithInvalidNestedDefaultArgumentValue }"),
            )

            assert result == (
                {"fieldWithInvalidNestedDefaultArgumentValue": None},
                [
                    {
                        "message": "Argument 'input' has invalid default value:"
                        " Expected value of type 'String' to be valid, found: 123.",
                        "locations": [(1, 3)],
                        "path": ["fieldWithInvalidNestedDefaultArgumentValue"],
                    }
                ],
            )

    def describe_get_variable_values_limit_maximum_number_of_coercion_errors():
        doc = parse(
            """
            query ($input: [String!]) {
              listNN(input: $input)
            }
            """
        )

        operation = doc.definitions[0]
        assert isinstance(operation, OperationDefinitionNode)
        variable_definitions = operation.variable_definitions
        assert variable_definitions is not None

        input_value = {"input": [0, 1, 2]}

        def _invalid_value_error(value: int, index: int) -> dict[str, Any]:
            return {
                "message": "Variable '$input' has invalid value"
                f" at [{index}]:"
                f" String cannot represent a non string value: {value}",
                "locations": [(2, 20)],
            }

        def return_all_errors_by_default():
            result = get_variable_values(schema, variable_definitions, input_value)

            assert result == [
                _invalid_value_error(0, 0),
                _invalid_value_error(1, 1),
                _invalid_value_error(2, 2),
            ]

        def when_max_errors_is_equal_to_number_of_errors():
            result = get_variable_values(
                schema, variable_definitions, input_value, max_errors=3
            )

            assert result == [
                _invalid_value_error(0, 0),
                _invalid_value_error(1, 1),
                _invalid_value_error(2, 2),
            ]

        def when_max_errors_is_less_than_number_of_errors():
            result = get_variable_values(
                schema, variable_definitions, input_value, max_errors=2
            )

            assert result == [
                _invalid_value_error(0, 0),
                _invalid_value_error(1, 1),
                {
                    "message": "Too many errors processing variables,"
                    " error limit reached. Execution aborted."
                },
            ]

    def describe_get_variable_values_explicit_undefined_values():
        doc = parse(
            """
            query ($input: String) {
              fieldWithNullableStringInput(input: $input)
            }
            """
        )

        operation = doc.definitions[0]
        assert isinstance(operation, OperationDefinitionNode)
        variable_definitions = operation.variable_definitions
        assert variable_definitions is not None

        def treats_explicit_undefined_values_as_omitted():
            result = get_variable_values(
                schema, variable_definitions, {"input": Undefined}
            )
            assert not isinstance(result, list)
            assert "input" not in result.coerced


def describe_too_deeply_nested_variable_values():
    schema = build_schema("""
        input Nested {
          nested: Nested
          nestedList: [Nested]
          leaf: Int
        }

        type Query {
          field(input: Nested, other: Int): String
        }
        """)

    source = "query ($input: Nested) { field(input: $input) }"
    document = parse(source)
    operation = document.definitions[0]
    assert isinstance(operation, OperationDefinitionNode)
    variable_definitions = operation.variable_definitions
    assert variable_definitions is not None

    message = "Variable values are nested too deeply."

    def _nested(depth: int, key: str = "nested") -> dict[str, Any]:
        value: dict[str, Any] = {"leaf": 1}
        for _ in range(depth):
            value = {key: [value] if key == "nestedList" else value}
        return value

    # Far beyond the recursion limit on all interpreters.
    too_deep = 100_000

    def _assert_nested_too_deeply(error: GraphQLError):
        assert error.message == message
        assert error.__traceback__ is None
        assert error.__context__ is None
        assert error.__cause__ is None

    @pytest.mark.usefixtures("without_nesting_limit")
    def get_variable_values_returns_an_error():
        for key in ("nested", "nestedList"):
            result = get_variable_values(
                schema, variable_definitions, {"input": _nested(too_deep, key)}
            )
            assert isinstance(result, list)
            assert len(result) == 1
            _assert_nested_too_deeply(result[0])

    @pytest.mark.usefixtures("without_nesting_limit")
    def get_variable_values_keeps_previous_errors():
        operation = parse(
            "query ($other: Int, $input: Nested) { field(other: $other) }"
        ).definitions[0]
        assert isinstance(operation, OperationDefinitionNode)
        assert operation.variable_definitions is not None
        result = get_variable_values(
            schema,
            operation.variable_definitions,
            {"other": "bad", "input": _nested(too_deep)},
        )
        assert isinstance(result, list)
        assert len(result) == 2
        assert result[0].message.startswith("Variable '$other' has invalid value")
        _assert_nested_too_deeply(result[1])

    @pytest.mark.usefixtures("without_nesting_limit")
    def execute_sync_returns_a_result_with_the_error():
        result = execute_sync(
            schema, document, variable_values={"input": _nested(too_deep)}
        )
        assert result.data is None
        assert result.errors
        assert len(result.errors) == 1
        _assert_nested_too_deeply(result.errors[0])

    @pytest.mark.usefixtures("without_nesting_limit")
    def graphql_sync_returns_a_result_with_the_error():
        result = graphql_sync(
            schema, source, variable_values={"input": _nested(too_deep)}
        )
        assert result.data is None
        assert result.errors
        assert len(result.errors) == 1
        _assert_nested_too_deeply(result.errors[0])

    def still_accepts_a_depth_that_fits():
        value = _nested(50)
        result = get_variable_values(schema, variable_definitions, {"input": value})
        assert not isinstance(result, list)
        assert result.coerced == {"input": value}

        def resolve_field(_info, input):  # noqa: A002
            return "ok" if input == value else "bad"

        assert execute_sync(
            schema, document, {"field": resolve_field}, variable_values={"input": value}
        ) == ({"field": "ok"}, None)

    def accepts_values_up_to_the_maximum_nesting_depth():
        value = _nested(MAX_NESTING_DEPTH - 1)
        result = get_variable_values(schema, variable_definitions, {"input": value})
        assert not isinstance(result, list)
        assert result.coerced == {"input": value}

    def rejects_values_above_the_maximum_nesting_depth():
        value = _nested(MAX_NESTING_DEPTH + 1)
        result = get_variable_values(schema, variable_definitions, {"input": value})
        assert isinstance(result, list)
        _assert_nested_too_deeply(result[0])

    def checks_list_values_and_single_values_of_list_types():
        list_type = GraphQLList(GraphQLNonNull(GraphQLInt))
        assert not input_is_nested_too_deeply(1, list_type)
        assert not input_is_nested_too_deeply([1, 2], list_type)
        deep_value: Any = 1
        deep_type: Any = GraphQLInt
        for _ in range(MAX_NESTING_DEPTH + 1):
            deep_value = [deep_value]
            deep_type = GraphQLList(deep_type)
        assert input_is_nested_too_deeply(deep_value, deep_type)
        assert input_is_nested_too_deeply(1, deep_type)
        # an empty list ends the nesting, every other value is nested too deeply
        assert not input_is_nested_too_deeply([], list_type)
        assert not input_is_nested_too_deeply([[], [[], []], []], deep_type)
        assert input_is_nested_too_deeply([[], [[], []], 1], deep_type)
        assert input_is_nested_too_deeply([1, [[], []], []], deep_type)
        assert input_is_nested_too_deeply([[], [[], 1, []], []], deep_type)

    def ignores_values_that_are_no_objects_for_input_object_types():
        input_type = GraphQLInputObjectType(
            "NoObject", {"a": GraphQLInputField(GraphQLInt)}
        )
        assert not input_is_nested_too_deeply("no object", input_type)

    def accepts_deep_values_of_custom_scalars():
        deep: Any = 1
        for _ in range(MAX_NESTING_DEPTH * 2):
            deep = {"a": deep}
        assert not input_is_nested_too_deeply(deep, GraphQLScalarType("Json"))

    def does_not_keep_the_frames_of_the_recursion_alive(monkeypatch):
        refs: list[weakref.ref] = []
        monkeypatch.setattr(
            "graphql.execution.values.input_is_nested_too_deeply", lambda *_args: False
        )
        module = import_module("graphql.utilities.coerce_input_value")
        coerce_input_value = module.coerce_input_value

        class Tracked:
            pass

        def tracked_coerce_input_value(*args, **kwargs):
            tracked = Tracked()
            refs.append(weakref.ref(tracked))
            return coerce_input_value(*args, **kwargs)

        monkeypatch.setattr(module, "coerce_input_value", tracked_coerce_input_value)
        result = get_variable_values(
            schema, variable_definitions, {"input": _nested(too_deep)}
        )
        gc.collect()
        assert len(refs) > 10
        assert all(ref() is None for ref in refs)
        assert isinstance(result, list)
        _assert_nested_too_deeply(result[0])


def describe_suggestion_budget_for_variables():
    schema = build_schema(
        "enum Color { RED } type Query { colors(a: Color, b: Color): String }"
    )

    @pytest.mark.parametrize(
        ("query", "variables"),
        [
            ("query ($a: Color, $b: Color) { __typename }", {"a": "REDD", "b": "REDD"}),
            ("query ($a: Color = REDD, $b: Color = REDD) { __typename }", {}),
        ],
    )
    def is_shared_by_all_variables(query, variables, monkeypatch):
        # This is enough for one suggestion only.
        monkeypatch.setattr(suggestion_budget, "DEFAULT_SUGGESTION_BUDGET", 40)
        operation = parse(query).definitions[0]
        assert isinstance(operation, OperationDefinitionNode)
        for _ in range(2):
            errors = get_variable_values(
                schema, operation.variable_definitions or (), variables
            )
            assert isinstance(errors, list)
            hints = ["Did you mean" in error.message for error in errors]
            assert hints == [True, False]
