"""Getting the AST of a default value"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..pyutils import Undefined
from .ast_from_value import ast_from_value
from .value_to_literal import value_to_literal

if TYPE_CHECKING:
    from ..language import ConstValueNode
    from ..type import GraphQLArgument, GraphQLInputField

__all__ = ["get_default_value_ast"]


def get_default_value_ast(
    arg_or_input_field: GraphQLArgument | GraphQLInputField,
    coordinate: str | None = None,
) -> ConstValueNode | None:
    """Get the AST of the default value of an argument or input field.

    Returns ``None`` if no default value is provided.

    Both external defaults (``default``, given as a runtime value or as a literal)
    and deprecated internal defaults (``default_value``) are supported.

    :param arg_or_input_field: The argument or input field to inspect.
    :param coordinate: The schema coordinate of the argument or input field, used to
        identify it in the error that is raised when its default is not convertible.
    :returns: The default value as a constant value AST node, or ``None``.

    >>> from graphql import (
    ...     GraphQLArgument,
    ...     GraphQLDefaultInput,
    ...     GraphQLInt,
    ...     GraphQLList,
    ...     build_schema,
    ...     print_ast,
    ... )
    >>> from graphql.utilities import get_default_value_ast
    >>> schema = build_schema('''
    ...   type Query {
    ...     greet(name: String = "Ada", times: Int): String
    ...   }
    ... ''')
    >>> args = schema.query_type.fields['greet'].args
    >>> print_ast(get_default_value_ast(args['name']))
    '"Ada"'
    >>> get_default_value_ast(args['times']) is None
    True
    >>> argument = GraphQLArgument(
    ...     GraphQLList(GraphQLInt), default=GraphQLDefaultInput([1, 2])
    ... )
    >>> print_ast(get_default_value_ast(argument))
    '[1, 2]'
    """
    type_ = arg_or_input_field.type
    default_input = arg_or_input_field.default
    default_value = arg_or_input_field.default_value
    if default_input is None and default_value is Undefined:
        return None

    cause: Exception | None = None
    try:
        if default_input is None:
            literal = ast_from_value(default_value, type_)
        else:
            literal = default_input.literal or value_to_literal(
                default_input.value, type_
            )
        if literal is not None:
            return literal
    except Exception as error:  # noqa: BLE001
        cause = error

    msg = (
        "Cannot convert default value"
        + (f" for '{coordinate}'" if coordinate else "")
        + f" to a literal of type '{type_}'."
    )
    raise TypeError(msg) from cause
