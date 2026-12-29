"""Replacing variables in an AST value with their literal values"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from ..error import GraphQLError
from ..language import (
    ConstValueNode,
    ListValueNode,
    NullValueNode,
    ObjectFieldNode,
    ObjectValueNode,
    ValueNode,
    VariableNode,
)
from ..pyutils import Undefined, truncate_string
from .value_to_literal import value_to_literal

if TYPE_CHECKING:
    from ..execution.values import (
        FragmentVariableValues,
        FragmentVariableValueSource,
        VariableValues,
        VariableValueSource,
    )

__all__ = ["replace_variables"]


def replace_variables(
    value_node: ValueNode,
    variable_values: VariableValues | None = None,
    fragment_variable_values: FragmentVariableValues | None = None,
) -> ConstValueNode:
    """Replace any variables in an AST value with literal values.

    Replaces any variables found within an AST value literal with literals
    supplied from a map of variable values, or removes them if no variable
    replacement exists, returning a constant value.

    Used primarily to ensure only complete constant values are used during input
    coercion of custom scalars which accept complex literals.

    :param value_node: Value AST node in which variables should be replaced.
    :param variable_values: Operation variable values returned by
        :func:`~graphql.execution.get_variable_values`.
    :param fragment_variable_values: Fragment variable values for the current
        fragment scope.
    :returns: A constant value AST with variables replaced.

    >>> from graphql import build_schema, parse, parse_value, print_ast
    >>> from graphql.execution import get_variable_values
    >>> from graphql.utilities import replace_variables
    >>> schema = build_schema('''
    ...   type Query {
    ...     review(stars: Int = 5): String
    ...   }
    ... ''')
    >>> document = parse('query ($stars: Int = 5) { review(stars: $stars) }')
    >>> operation = document.definitions[0]
    >>> variable_values = get_variable_values(
    ...     schema, operation.variable_definitions, {'stars': 4}
    ... )
    >>> literal = replace_variables(
    ...     parse_value('{ stars: $stars, comment: $missing }'), variable_values
    ... )
    >>> print_ast(literal)
    '{ stars: 4 }'
    """
    if isinstance(value_node, VariableNode):
        var_name = value_node.name.value
        fragment_variable_value_source = (
            fragment_variable_values.sources.get(var_name)
            if fragment_variable_values
            else None
        )

        if fragment_variable_value_source is not None:
            value = fragment_variable_value_source.value
            if value is Undefined:
                default = fragment_variable_value_source.signature.default
                if default is not None:
                    return cast("ConstValueNode", default.literal)
                return NullValueNode()
            return replace_variables(
                value,
                variable_values,
                fragment_variable_value_source.fragment_variable_values,
            )

        variable_value_source = (
            variable_values.sources.get(var_name) if variable_values else None
        )
        if variable_value_source is None:
            return NullValueNode()

        if variable_value_source.value is Undefined:
            default = variable_value_source.signature.default
            if default is not None:
                return cast("ConstValueNode", default.literal)

        type_ = variable_value_source.signature.type
        literal = value_to_literal(variable_value_source.value, type_)
        if literal is None:
            msg = (
                f"Cannot convert variable '${truncate_string(var_name)}'"
                f" to a literal of type '{type_}'."
            )
            raise GraphQLError(msg, value_node)
        return literal

    if isinstance(value_node, ObjectValueNode):
        new_fields: list[ObjectFieldNode] = []
        for field in value_node.fields:
            if isinstance(field.value, VariableNode):
                field_var_name = field.value.name.value
                field_variable_source: (
                    VariableValueSource | FragmentVariableValueSource | None
                ) = None
                if (
                    fragment_variable_values
                    and field_var_name in fragment_variable_values.sources
                ):
                    field_variable_source = fragment_variable_values.sources[
                        field_var_name
                    ]
                elif variable_values and field_var_name in variable_values.sources:
                    field_variable_source = variable_values.sources[field_var_name]

                if field_variable_source is None or (
                    field_variable_source.value is Undefined
                    and field_variable_source.signature.default is None
                ):
                    continue
            new_field_node_value = replace_variables(
                field.value, variable_values, fragment_variable_values
            )
            new_fields.append(
                ObjectFieldNode(
                    name=field.name, value=new_field_node_value, loc=field.loc
                )
            )
        return cast(
            "ConstValueNode",
            ObjectValueNode(fields=tuple(new_fields), loc=value_node.loc),
        )

    if isinstance(value_node, ListValueNode):
        new_values: list[ConstValueNode] = []
        for value in value_node.values:
            new_item_node_value = replace_variables(
                value, variable_values, fragment_variable_values
            )
            new_values.append(new_item_node_value)
        return cast(
            "ConstValueNode",
            ListValueNode(values=tuple(new_values), loc=value_node.loc),
        )

    return value_node  # type: ignore[return-value]
