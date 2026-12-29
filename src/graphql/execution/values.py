"""Helpers for handling values"""

from typing import Any, Callable, Collection, Dict, List, Optional, Tuple, Union, cast

from ..error import GraphQLError
from ..language import (
    DirectiveDefinitionNode,
    DirectiveExtensionNode,
    DirectiveNode,
    EnumValueDefinitionNode,
    ExecutableDefinitionNode,
    FieldDefinitionNode,
    FieldNode,
    InputValueDefinitionNode,
    NullValueNode,
    SchemaDefinitionNode,
    SelectionNode,
    TypeDefinitionNode,
    TypeExtensionNode,
    VariableDefinitionNode,
    VariableNode,
)
from ..language.parser import MAX_NESTING_DEPTH
from ..language.printer import MAX_ERROR_LENGTH, print_for_error
from ..pyutils import (
    SuggestionBudget,
    Undefined,
    inspect,
    print_path_list,
    truncate_string,
)
from ..type import (
    GraphQLDirective,
    GraphQLField,
    GraphQLInputType,
    GraphQLSchema,
    is_input_object_type,
    is_input_type,
    is_list_type,
    is_non_null_type,
)
from ..utilities.coerce_input_value import coerce_input_value, coerce_input_value_impl
from ..utilities.type_from_ast import type_from_ast
from ..utilities.value_from_ast import value_from_ast

__all__ = ["get_argument_values", "get_directive_values", "get_variable_values"]


CoercedVariableValues = Union[List[GraphQLError], Dict[str, Any]]


def get_variable_values(
    schema: GraphQLSchema,
    var_def_nodes: Collection[VariableDefinitionNode],
    inputs: Dict[str, Any],
    max_errors: Optional[int] = None,
    hide_suggestions: bool = False,
) -> CoercedVariableValues:
    """Get coerced variable values based on provided definitions.

    Prepares a dict of variable values of the correct type based on the provided
    variable definitions and arbitrary input. If the input cannot be parsed to match
    the variable definitions, a list of GraphQLErrors will be returned instead. This
    also applies to input nested too deeply for the recursion limit of the interpreter.

    :param schema: GraphQL schema to use.
    :param var_def_nodes: The variable definition AST nodes to coerce.
    :param inputs: The runtime variable values keyed by variable name.
    :param max_errors: The maximum number of coercion errors to report (unlimited by
        default). When the limit is exceeded, an additional error is added and
        coercion is aborted.
    :param hide_suggestions: Omit suggestions from input coercion errors.
    :returns: Coerced variable values, or a list of request errors.

    Coerce provided variables and apply operation defaults:

    >>> from graphql import build_schema, get_variable_values, parse
    >>> schema = build_schema('''
    ...     type Query {
    ...       reviews(stars: Int!, limit: Int = 10): [String]
    ...     }
    ... ''')
    >>> document = parse('''
    ...     query ($stars: Int!, $limit: Int = 10) {
    ...       reviews(stars: $stars, limit: $limit)
    ...     }
    ... ''')
    >>> operation = document.definitions[0]
    >>> get_variable_values(schema, operation.variable_definitions, {'stars': 5})
    {'stars': 5, 'limit': 10}

    This variant uses ``max_errors`` to cap reported coercion errors:

    >>> schema = build_schema('''
    ...     input ReviewInput {
    ...       stars: Int!
    ...     }
    ...
    ...     type Query {
    ...       review(input: ReviewInput!): String
    ...     }
    ... ''')
    >>> document = parse('''
    ...     query ($first: ReviewInput!, $second: ReviewInput!) {
    ...       first: review(input: $first)
    ...       second: review(input: $second)
    ...     }
    ... ''')
    >>> operation = document.definitions[0]
    >>> errors = get_variable_values(
    ...     schema,
    ...     operation.variable_definitions,
    ...     {'first': {'stars': 'bad'}, 'second': {'stars': 'also bad'}},
    ...     max_errors=1,
    ... )
    >>> len(errors)
    2
    >>> errors[1].message
    'Too many errors processing variables, error limit reached. Execution aborted.'
    """
    errors: List[GraphQLError] = []

    def on_error(error: GraphQLError) -> None:
        if max_errors is not None and len(errors) >= max_errors:
            raise GraphQLError(
                "Too many errors processing variables,"
                " error limit reached. Execution aborted."
            )
        errors.append(error)

    try:
        coerced = coerce_variable_values(
            schema, var_def_nodes, inputs, on_error, hide_suggestions
        )
        if not errors:
            return coerced
    except GraphQLError as e:
        errors.append(e)
    except RecursionError:
        # This error is never raised, so it has no traceback or context
        # that would keep all the frames of the recursion alive.
        errors.append(GraphQLError("Variable values are nested too deeply."))

    return errors


def input_is_nested_too_deeply(value: Any, type_: GraphQLInputType) -> bool:
    """Check whether coercing the given value would recurse too deeply.

    See ``MAX_NESTING_DEPTH`` for why this is needed in addition to handling a stack
    overflow. Only the nesting that the type follows counts, so a deep value of a
    custom scalar is fine.

    :meta private:
    """
    stack: List[Tuple[Any, Any, int]] = [(value, type_, 0)]
    while stack:
        current, current_type, depth = stack.pop()
        if depth > MAX_NESTING_DEPTH:
            return True
        if is_non_null_type(current_type):
            current_type = current_type.of_type
        if is_list_type(current_type):
            items = current if isinstance(current, (list, tuple)) else [current]
            stack.extend((item, current_type.of_type, depth + 1) for item in items)
        elif is_input_object_type(current_type) and isinstance(current, dict):
            stack.extend(
                (current[name], field.type, depth + 1)
                for name, field in current_type.fields.items()
                if name in current
            )
    return False


def coerce_variable_values(
    schema: GraphQLSchema,
    var_def_nodes: Collection[VariableDefinitionNode],
    inputs: Dict[str, Any],
    on_error: Callable[[GraphQLError], None],
    hide_suggestions: bool = False,
) -> Dict[str, Any]:
    """Coerce the variable values, reporting errors via the given callback.

    :meta private:
    """
    coerced_values: Dict[str, Any] = {}
    suggestion_budget = SuggestionBudget()
    for var_def_node in var_def_nodes:
        var_name = var_def_node.variable.name.value
        printed_name = truncate_string(var_name)
        var_type = type_from_ast(schema, var_def_node.type)
        if not is_input_type(var_type):
            # Must use input types for variables. This should be caught during
            # validation, however is checked again here for safety.
            var_type_str = print_for_error(var_def_node.type)
            on_error(
                GraphQLError(
                    f"Variable '${printed_name}'"
                    f" expected value of type '{var_type_str}'"
                    " which cannot be used as an input type.",
                    var_def_node.type,
                )
            )
            continue

        var_type = cast(GraphQLInputType, var_type)
        if var_name not in inputs:
            if var_def_node.default_value:
                coerced_values[var_name] = value_from_ast(
                    var_def_node.default_value, var_type
                )
            elif is_non_null_type(var_type):  # pragma: no cover else
                var_type_str = inspect(var_type)
                on_error(
                    GraphQLError(
                        f"Variable '${printed_name}' of required type '{var_type_str}'"
                        " was not provided.",
                        var_def_node,
                    )
                )
            continue

        value = inputs[var_name]
        if value is None and is_non_null_type(var_type):
            var_type_str = inspect(var_type)
            on_error(
                GraphQLError(
                    f"Variable '${printed_name}' of non-null type '{var_type_str}'"
                    " must not be null.",
                    var_def_node,
                )
            )
            continue

        # Missing and unknown fields can produce several errors at one input path.
        previous_path: Optional[List[Union[str, int]]] = None
        prefix = ""

        def on_input_value_error(
            path: List[Union[str, int]],
            invalid_value: Any,
            error: GraphQLError,
            printed_name: str = printed_name,
            var_def_node: VariableDefinitionNode = var_def_node,
        ) -> None:
            nonlocal previous_path, prefix
            if path != previous_path:
                # The same value can be shown in many errors, so limit its size.
                invalid_str = truncate_string(inspect(invalid_value), MAX_ERROR_LENGTH)
                prefix = f"Variable '${printed_name}' got invalid value {invalid_str}"
                if path:
                    prefix += f" at '{printed_name}{print_path_list(path)}'"
                previous_path = path
            on_error(
                GraphQLError(
                    prefix + "; " + error.message,
                    var_def_node,
                    original_error=error,
                )
            )

        if input_is_nested_too_deeply(value, var_type):
            raise RecursionError
        coerced_values[var_name] = coerce_input_value_impl(
            value,
            var_type,
            on_input_value_error,
            None,
            hide_suggestions,
            suggestion_budget,
        )

    return coerced_values


def get_argument_values(
    type_def: Union[GraphQLField, GraphQLDirective],
    node: Union[FieldNode, DirectiveNode],
    variable_values: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Get coerced argument values based on provided definitions and nodes.

    Prepares a dict of argument values given a list of argument definitions and list
    of argument AST nodes.

    :param type_def: The field or directive definition whose arguments should be
        coerced.
    :param node: The AST node to inspect.
    :param variable_values: The runtime variable values keyed by variable name.
    :returns: Coerced argument values keyed by argument name.

    Read literal argument values and defaults:

    >>> from graphql import build_schema, get_argument_values, parse
    >>> schema = build_schema('''
    ...     type Query {
    ...       reviews(stars: Int!, limit: Int = 10): [String]
    ...     }
    ... ''')
    >>> field_def = schema.query_type.fields['reviews']
    >>> document = parse('{ reviews(stars: 5) }')
    >>> field_node = document.definitions[0].selection_set.selections[0]
    >>> get_argument_values(field_def, field_node)
    {'stars': 5, 'limit': 10}

    This variant resolves argument values from operation variables:

    >>> schema = build_schema('''
    ...     type Query {
    ...       reviews(stars: Int!): [String]
    ...     }
    ... ''')
    >>> field_def = schema.query_type.fields['reviews']
    >>> document = parse('query ($stars: Int!) { reviews(stars: $stars) }')
    >>> field_node = document.definitions[0].selection_set.selections[0]
    >>> get_argument_values(field_def, field_node, {'stars': 5})
    {'stars': 5}
    >>> get_argument_values(field_def, field_node, {})
    Traceback (most recent call last):
    ...
    graphql.error.graphql_error.GraphQLError: Argument 'stars' of required type 'Int!'
    was provided the variable '$stars' which was not provided a runtime value.
    ...
    """
    coerced_values: Dict[str, Any] = {}
    arg_node_map = {arg.name.value: arg for arg in node.arguments or []}

    for name, arg_def in type_def.args.items():
        arg_type = arg_def.type
        argument_node = arg_node_map.get(name)

        if argument_node is None:
            value = arg_def.default_value
            if value is not Undefined:
                if is_input_object_type(arg_def.type):
                    # coerce input value so that out_names are used
                    value = coerce_input_value(value, arg_def.type)

                coerced_values[arg_def.out_name or name] = value
            elif is_non_null_type(arg_type):  # pragma: no cover else
                raise GraphQLError(
                    f"Argument '{name}' of required type '{arg_type}'"
                    " was not provided.",
                    node,
                )
            continue  # pragma: no cover

        value_node = argument_node.value
        is_null = isinstance(argument_node.value, NullValueNode)

        if isinstance(value_node, VariableNode):
            variable_name = value_node.name.value
            if variable_values is None or variable_name not in variable_values:
                value = arg_def.default_value
                if value is not Undefined:
                    if is_input_object_type(arg_def.type):
                        # coerce input value so that out_names are used
                        value = coerce_input_value(value, arg_def.type)
                    coerced_values[arg_def.out_name or name] = value
                elif is_non_null_type(arg_type):  # pragma: no cover else
                    raise GraphQLError(
                        f"Argument '{name}' of required type '{arg_type}'"
                        " was provided the variable"
                        f" '${truncate_string(variable_name)}'"
                        " which was not provided a runtime value.",
                        value_node,
                    )
                continue  # pragma: no cover
            variable_value = variable_values[variable_name]
            is_null = variable_value is None or variable_value is Undefined

        if is_null and is_non_null_type(arg_type):
            raise GraphQLError(
                f"Argument '{name}' of non-null type '{arg_type}' must not be null.",
                value_node,
            )

        coerced_value = value_from_ast(value_node, arg_type, variable_values)
        if coerced_value is Undefined:
            # Note: `values_of_correct_type` validation should catch this before
            # execution. This is a runtime check to ensure execution does not
            # continue with an invalid argument value.
            raise GraphQLError(
                f"Argument '{name}' has invalid value {print_for_error(value_node)}.",
                value_node,
            )
        coerced_values[arg_def.out_name or name] = coerced_value

    return coerced_values


NodeWithDirective = Union[
    DirectiveDefinitionNode,
    DirectiveExtensionNode,
    EnumValueDefinitionNode,
    ExecutableDefinitionNode,
    FieldDefinitionNode,
    InputValueDefinitionNode,
    SelectionNode,
    SchemaDefinitionNode,
    TypeDefinitionNode,
    TypeExtensionNode,
]


def get_directive_values(
    directive_def: GraphQLDirective,
    node: NodeWithDirective,
    variable_values: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Get coerced argument values based on provided nodes.

    Prepares a dict of argument values given a directive definition and an AST node
    which may contain directives. Optionally also accepts a dict of variable values.

    If the directive does not exist on the node, returns None.

    :param directive_def: The directive definition whose arguments should be coerced.
    :param node: The AST node to inspect.
    :param variable_values: The runtime variable values keyed by variable name.
    :returns: Coerced directive argument values keyed by argument name.

    Read literal directive arguments from a node:

    >>> from graphql import GraphQLSkipDirective, get_directive_values, parse
    >>> document = parse('{ name @skip(if: true) }')
    >>> field_node = document.definitions[0].selection_set.selections[0]
    >>> get_directive_values(GraphQLSkipDirective, field_node)
    {'if': True}

    This variant resolves directive arguments from variables and handles absent
    directives:

    >>> from graphql import FieldNode, GraphQLIncludeDirective
    >>> document = parse(
    ...     'query ($includeName: Boolean!) { name @include(if: $includeName) }'
    ... )
    >>> field_node = document.definitions[0].selection_set.selections[0]
    >>> get_directive_values(
    ...     GraphQLIncludeDirective, field_node, {'includeName': False}
    ... )
    {'if': False}
    >>> get_directive_values(GraphQLIncludeDirective, FieldNode(directives=[])) is None
    True
    """
    directives = node.directives
    if directives:
        directive_name = directive_def.name
        for directive in directives:
            if directive.name.value == directive_name:
                return get_argument_values(directive_def, directive, variable_values)
    return None
