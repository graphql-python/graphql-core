from typing import Any

import pytest

from graphql.error import GraphQLError
from graphql.execution.get_variable_signature import get_variable_signature
from graphql.execution.values import (
    VariableValues,
    get_fragment_variable_values,
    get_variable_values,
)
from graphql.language import (
    FragmentSpreadNode,
    IntValueNode,
    ListValueNode,
    NameNode,
    ObjectValueNode,
    TokenKind,
    parse_value,
)
from graphql.language.parser import Parser
from graphql.type import GraphQLInt, GraphQLScalarType, GraphQLSchema
from graphql.utilities import replace_variables


def _parse_value(ast: str):
    return parse_value(ast, no_location=True)


def _parse_variable_definitions(variable_defs: str):
    parser = Parser(variable_defs, no_location=True)
    parser.expect_token(TokenKind.SOF)
    return parser.parse_variable_definitions() or ()


def _test_variables(
    variable_defs: str, inputs: dict[str, Any], type_: GraphQLScalarType = GraphQLInt
):
    variable_values = get_variable_values(
        GraphQLSchema(types=[type_]),
        _parse_variable_definitions(variable_defs),
        inputs,
    )
    assert not isinstance(variable_values, list)
    return variable_values


def _parse_fragment_arguments(fragment_arguments: str):
    parser = Parser(fragment_arguments, no_location=True)
    parser.expect_token(TokenKind.SOF)
    return parser.parse_fragment_arguments() or ()


def _test_fragment_variables(variable_defs: str, fragment_args: str):
    schema = GraphQLSchema(types=[GraphQLInt])
    fragment_signatures = {}
    for var_def in _parse_variable_definitions(variable_defs):
        signature = get_variable_signature(schema, var_def)
        assert not isinstance(signature, GraphQLError)
        fragment_signatures[signature.name] = signature
    spread = FragmentSpreadNode(
        name=NameNode(value="TestFragment"),
        arguments=_parse_fragment_arguments(fragment_args),
    )
    return get_fragment_variable_values(
        spread, fragment_signatures, VariableValues({}, {}), None
    )


def describe_replace_variables():
    def describe_operation_variables():
        def does_not_change_simple_ast():
            ast = _parse_value("null")
            assert replace_variables(ast, None) is ast

        def replaces_simple_variables():
            ast = _parse_value("$var")
            vars_ = _test_variables("($var: Int)", {"var": 123})
            assert replace_variables(ast, vars_) == _parse_value("123")

        def replaces_variables_with_default_values():
            ast = _parse_value("$var")
            vars_ = _test_variables("($var: Int = 123)", {})
            assert replace_variables(ast, vars_) == _parse_value("123")

        def replaces_nested_variables():
            ast = _parse_value("{ foo: [ $var ], bar: $var }")
            vars_ = _test_variables("($var: Int)", {"var": 123})
            assert replace_variables(ast, vars_) == _parse_value(
                "{ foo: [ 123 ], bar: 123 }"
            )

        def rejects_a_variable_whose_scalar_cannot_produce_a_literal():
            scalar = GraphQLScalarType("Custom", value_to_literal=lambda _value: None)
            vars_ = _test_variables("($var: Custom)", {"var": 123}, scalar)

            with pytest.raises(GraphQLError) as exc_info:
                replace_variables(parse_value("{ foo: $var }"), vars_)
            assert exc_info.value == {
                "message": "Cannot convert variable '$var'"
                " to a literal of type 'Custom'.",
                "locations": [(1, 8)],
            }

        def shortens_the_variable_name_when_conversion_fails():
            prefix = "v" * 100
            name = prefix + "x"
            scalar = GraphQLScalarType("Custom", value_to_literal=lambda _value: None)
            vars_ = _test_variables(f"(${name}: Custom)", {name: 1}, scalar)

            with pytest.raises(GraphQLError) as exc_info:
                replace_variables(parse_value(f"${name}"), vars_)
            assert exc_info.value == {
                "message": f"Cannot convert variable '${prefix}...'"
                " to a literal of type 'Custom'.",
                "locations": [(1, 1)],
            }

        def replaces_missing_variables_with_null():
            ast = _parse_value("$var")
            assert replace_variables(ast, None) == _parse_value("null")

        def replaces_missing_variable_declaration_with_null():
            ast = _parse_value("$var")
            vars_ = _test_variables("", {})
            assert replace_variables(ast, vars_) == _parse_value("null")

        def replaces_misspelled_variable_declaration_with_null():
            ast = _parse_value("$var1")
            vars_ = _test_variables("($var2: Int)", {"var2": 123})
            assert replace_variables(ast, vars_) == _parse_value("null")

        def replaces_declared_but_unprovided_variables_with_null():
            ast = _parse_value("$var")
            vars_ = _test_variables("($var: Int)", {})
            assert replace_variables(ast, vars_) == _parse_value("null")

        def replaces_missing_variables_in_lists_with_null():
            ast = _parse_value("[1, $var]")
            assert replace_variables(ast, None) == _parse_value("[1, null]")

        def omits_missing_variables_from_objects():
            ast = _parse_value("{ foo: 1, bar: $var }")
            vars_ = _test_variables("($wrongVar: Int)", {"var": 123})
            assert replace_variables(ast, vars_) == _parse_value("{ foo: 1 }")

    def describe_fragment_variables():
        def replaces_simple_fragment_variables():
            ast = _parse_value("$var")
            fragment_vars = _test_fragment_variables("($var: Int)", "(var: 123)")
            assert replace_variables(ast, None, fragment_vars) == _parse_value("123")

        def replaces_simple_fragment_variables_overlapping_with_operation_variables():
            ast = _parse_value("$var")
            operation_vars = _test_variables("($var: Int)", {"var": 123})
            fragment_vars = _test_fragment_variables("($var: Int)", "(var: 456)")
            assert replace_variables(
                ast, operation_vars, fragment_vars
            ) == _parse_value("456")

        def replaces_fragment_variables_with_default_values():
            ast = _parse_value("$var")
            fragment_vars = _test_fragment_variables("($var: Int = 123)", "")
            assert replace_variables(ast, None, fragment_vars) == _parse_value("123")

        def replaces_fragment_var_default_values_overlapping_with_operation_variables():
            ast = _parse_value("$var")
            operation_vars = _test_variables("($var: Int = 123)", {})
            fragment_vars = _test_fragment_variables("($var: Int = 456)", "")
            assert replace_variables(
                ast, operation_vars, fragment_vars
            ) == _parse_value("456")

        def replaces_nested_fragment_variables():
            ast = _parse_value("{ foo: [ $var ], bar: $var }")
            fragment_vars = _test_fragment_variables("($var: Int)", "(var: 123)")
            assert replace_variables(ast, None, fragment_vars) == _parse_value(
                "{ foo: [ 123 ], bar: 123 }"
            )

        def replaces_nested_fragment_variables_overlapping_with_operation_variables():
            ast = _parse_value("{ foo: [ $var ], bar: $var }")
            operation_vars = _test_variables("($var: Int)", {"var": 123})
            fragment_vars = _test_fragment_variables("($var: Int)", "(var: 456)")
            assert replace_variables(
                ast, operation_vars, fragment_vars
            ) == _parse_value("{ foo: [ 456 ], bar: 456 }")

        def replaces_missing_fragment_variables_with_null():
            ast = _parse_value("$var")
            assert replace_variables(ast, None, None) == _parse_value("null")

        def replaces_missing_fragment_variables_with_null_overlapping_with_operation():
            ast = _parse_value("$var")
            operation_vars = _test_variables("($var: Int)", {"var": 123})
            fragment_vars = _test_fragment_variables("($var: Int)", "")
            assert replace_variables(
                ast, operation_vars, fragment_vars
            ) == _parse_value("null")

        def replaces_missing_fragment_variables_in_lists_with_null():
            ast = _parse_value("[1, $var]")
            assert replace_variables(ast, None, None) == _parse_value("[1, null]")

        def replaces_missing_fragment_vars_in_lists_with_null_overlapping_operation():
            ast = _parse_value("[1, $var]")
            operation_vars = _test_variables("($var: Int)", {"var": 123})
            fragment_vars = _test_fragment_variables("($var: Int)", "")
            assert replace_variables(
                ast, operation_vars, fragment_vars
            ) == _parse_value("[1, null]")

        def omits_missing_fragment_variables_from_objects():
            ast = _parse_value("{ foo: 1, bar: $var }")
            assert replace_variables(ast, None, None) == _parse_value("{ foo: 1 }")

        def omits_missing_fragment_variables_from_objects_overlapping_with_operation():
            ast = _parse_value("{ foo: 1, bar: $var }")
            operation_vars = _test_variables("($var: Int)", {"var": 123})
            fragment_vars = _test_fragment_variables("($var: Int)", "")
            assert replace_variables(
                ast, operation_vars, fragment_vars
            ) == _parse_value("{ foo: 1 }")

    def describe_locations():
        def keeps_locations_when_there_are_no_variables():
            ast = parse_value("{ foo: [1, { bar: 2 }] }")
            assert replace_variables(ast, None) == ast

        def keeps_locations_of_nodes_around_replaced_variables():
            ast = parse_value("{ foo: [ $var ], bar: $missing }")
            vars_ = _test_variables("($var: Int)", {"var": 123})
            replaced = replace_variables(ast, vars_)
            assert isinstance(replaced, ObjectValueNode)
            assert replaced.loc == (0, 32)
            (field,) = replaced.fields
            assert field.loc == (2, 15)
            assert isinstance(field.value, ListValueNode)
            assert field.value.loc == (7, 15)
            # The value of the variable has no location in the document.
            assert field.value.values == (IntValueNode(value="123"),)
