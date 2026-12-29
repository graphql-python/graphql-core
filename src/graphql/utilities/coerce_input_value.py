"""Input value coercion"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from ..language import (
    ListValueNode,
    NullValueNode,
    ObjectValueNode,
    ValueNode,
    VariableNode,
    print_ast,
)
from ..pyutils import (
    Undefined,
    inspect,
    is_iterable,
)
from ..pyutils.suggestion_budget import NO_SUGGESTIONS
from ..type import (
    GraphQLArgument,
    GraphQLEnumType,
    GraphQLInputField,
    GraphQLInputType,
    assert_leaf_type,
    is_input_object_type,
    is_leaf_type,
    is_list_type,
    is_non_null_type,
    is_required_input_field,
)
from ..type.definition import coerce_enum_input
from .replace_variables import replace_variables

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..execution.get_variable_signature import GraphQLVariableSignature
    from ..execution.values import FragmentVariableValues, VariableValues
    from ..language import ConstValueNode
    from ..type import GraphQLDefaultInput, GraphQLLeafType

__all__ = ["coerce_default_value", "coerce_input_literal", "coerce_input_value"]


def coerce_input_value(input_value: Any, type_: GraphQLInputType) -> Any:
    """Coerce a Python value given a GraphQL Input Type.

    Returns ``Undefined`` when the value could not be validly coerced according
    to the provided type. Use :func:`~graphql.utilities.validate_input_value` when
    coercion diagnostics are needed.

    :param input_value: Python value to coerce.
    :param type_: GraphQL input type to coerce the value against.
    :returns: Coerced value, or ``Undefined`` if coercion fails.

    Coerce runtime input values, returning ``Undefined`` when coercion fails:

    >>> from graphql import (
    ...     GraphQLInputField,
    ...     GraphQLInputObjectType,
    ...     GraphQLInt,
    ...     GraphQLList,
    ...     GraphQLNonNull,
    ...     GraphQLString,
    ... )
    >>> from graphql.utilities import coerce_input_value
    >>> review_input = GraphQLInputObjectType(
    ...     'ReviewInput',
    ...     {
    ...         'stars': GraphQLInputField(GraphQLNonNull(GraphQLInt)),
    ...         'tags': GraphQLInputField(GraphQLList(GraphQLString)),
    ...     },
    ... )
    >>> coerce_input_value({'stars': 5, 'tags': ['featured']}, review_input)
    {'stars': 5, 'tags': ['featured']}
    >>> coerce_input_value({'stars': 'bad'}, review_input)
    Undefined
    """
    if is_non_null_type(type_):
        if input_value is None or input_value is Undefined:
            return Undefined  # Invalid: intentionally return no value.
        return coerce_input_value(input_value, type_.of_type)

    if input_value is None or input_value is Undefined:
        return None  # Explicitly return the value null.

    if is_list_type(type_):
        item_type = type_.of_type
        if not is_iterable(input_value):
            # Lists accept a non-list value as a list of one.
            coerced_item = coerce_input_value(input_value, item_type)
            if coerced_item is Undefined:
                return Undefined  # Invalid: intentionally return no value.
            return [coerced_item]
        coerced_list: list[Any] = []
        append_item = coerced_list.append
        nullable_type = item_type.of_type if is_non_null_type(item_type) else item_type
        if is_leaf_type(nullable_type):
            # Look up the method for leaf values only once per list.
            coerce_item = get_leaf_coercer(nullable_type)
            null_item = None if nullable_type is item_type else Undefined
            for item_value in input_value:
                if item_value is None or item_value is Undefined:
                    coerced_item = null_item
                else:
                    try:
                        coerced_item = coerce_item(item_value)
                    except Exception:  # noqa: BLE001
                        return Undefined  # Invalid: intentionally return no value.
                if coerced_item is Undefined:
                    return Undefined  # Invalid: intentionally return no value.
                append_item(coerced_item)
            return coerced_list
        for item_value in input_value:
            coerced_item = coerce_input_value(item_value, item_type)
            if coerced_item is Undefined:
                return Undefined  # Invalid: intentionally return no value.
            append_item(coerced_item)
        return coerced_list

    if is_input_object_type(type_):
        if not isinstance(input_value, dict):
            return Undefined  # Invalid: intentionally return no value.

        coerced_dict: dict[str, Any] = {}
        fields = type_.fields
        provided_field_count = 0
        for field_name, field_value in input_value.items():
            if field_name not in fields and field_value is not Undefined:
                return Undefined  # Invalid: intentionally return no value.
        for field_name, field in fields.items():
            field_value = input_value.get(field_name, Undefined)
            if field_value is Undefined:
                if is_required_input_field(field):
                    return Undefined  # Invalid: intentionally return no value.
                coerced_default_value = coerce_default_value(field)
                if coerced_default_value is not Undefined:
                    # Use out name as name if it exists (extension of GraphQL.js).
                    coerced_dict[field.out_name or field_name] = coerced_default_value
            else:
                provided_field_count += 1
                coerced_field = coerce_input_value(field_value, field.type)
                if coerced_field is Undefined:
                    return Undefined  # Invalid: intentionally return no value.
                coerced_dict[field.out_name or field_name] = coerced_field

        if type_.is_one_of:
            keys = list(coerced_dict)
            if provided_field_count != 1 or len(keys) != 1:
                # Invalid: intentionally return no value.
                return Undefined
            if coerced_dict[keys[0]] is None:
                # Invalid: value not non-null, intentionally return no value.
                return Undefined

        return type_.out_type(coerced_dict)

    leaf_type = assert_leaf_type(type_)
    try:
        # This helper discards coercion errors, so skip their enum suggestions.
        if isinstance(leaf_type, GraphQLEnumType):
            return coerce_enum_input(
                leaf_type.coerce_input_value, input_value, False, NO_SUGGESTIONS
            )
        return leaf_type.coerce_input_value(input_value)
    except Exception:  # noqa: BLE001
        # Invalid: ignore error and intentionally return no value.
        return Undefined


def get_leaf_coercer(leaf_type: GraphQLLeafType) -> Callable[[Any], Any]:
    """Get a function coercing values of a leaf type when errors are discarded."""
    coercer: Callable[..., Any] = leaf_type.coerce_input_value
    if not isinstance(leaf_type, GraphQLEnumType):
        return coercer
    if getattr(coercer, "__func__", None) is GraphQLEnumType.coerce_input_value:
        return lambda value: coercer(value, True)
    return lambda value: coerce_enum_input(coercer, value, False, NO_SUGGESTIONS)


def coerce_input_literal(
    value_node: ValueNode,
    type_: GraphQLInputType,
    variable_values: VariableValues | None = None,
    fragment_variable_values: FragmentVariableValues | None = None,
) -> Any:
    """Produce a coerced Python value given a GraphQL Value AST.

    Returns ``Undefined`` when the value could not be validly coerced according
    to the provided type.

    Unlike :func:`~graphql.utilities.value_from_ast`, this properly supports
    fragment variables in addition to operation variables.

    :param value_node: GraphQL value AST node to coerce.
    :param type_: GraphQL input type to coerce the literal against.
    :param variable_values: Operation variable values returned by
        :func:`~graphql.execution.get_variable_values`.
    :param fragment_variable_values: Fragment variable values for the current
        fragment scope.
    :returns: Coerced value, or ``Undefined`` if coercion fails.

    Coerce literal input values without variables:

    >>> from graphql import (
    ...     GraphQLInputField,
    ...     GraphQLInputObjectType,
    ...     GraphQLInt,
    ...     GraphQLNonNull,
    ...     GraphQLString,
    ...     parse_value,
    ... )
    >>> from graphql.utilities import coerce_input_literal
    >>> review_input = GraphQLInputObjectType(
    ...     'ReviewInput',
    ...     {
    ...         'stars': GraphQLInputField(GraphQLNonNull(GraphQLInt)),
    ...         'comment': GraphQLInputField(GraphQLString),
    ...     },
    ... )
    >>> coerce_input_literal(
    ...     parse_value('{ stars: 5, comment: "Loved it" }'), review_input
    ... )
    {'stars': 5, 'comment': 'Loved it'}
    >>> coerce_input_literal(parse_value('{ comment: "Missing" }'), review_input)
    Undefined

    This variant resolves variable references using the variable values returned by
    :func:`~graphql.execution.get_variable_values`:

    >>> from graphql import build_schema, parse
    >>> from graphql.execution import get_variable_values
    >>> schema = build_schema('''
    ...   type Query {
    ...     review(stars: Int): String
    ...   }
    ... ''')
    >>> document = parse('query ($stars: Int = 5) { review(stars: $stars) }')
    >>> operation = document.definitions[0]
    >>> variable_values = get_variable_values(
    ...     schema, operation.variable_definitions, {'stars': 4}
    ... )
    >>> coerce_input_literal(parse_value('$stars'), GraphQLInt, variable_values)
    4
    """
    if isinstance(value_node, VariableNode):
        variable_value = get_coerced_variable_value(
            value_node, variable_values, fragment_variable_values
        )
        if (variable_value is None or variable_value is Undefined) and is_non_null_type(
            type_
        ):
            return Undefined  # Invalid: intentionally return no value.
        # Note: This does no further checking that this variable is correct.
        # This assumes validation has checked this variable is of the correct type.
        return variable_value

    if is_non_null_type(type_):
        if isinstance(value_node, NullValueNode):
            return Undefined  # Invalid: intentionally return no value.
        # Unlike GraphQL.js, we unwrap the type in place instead of recursing,
        # because function calls are costly in Python.
        type_ = type_.of_type
    elif isinstance(value_node, NullValueNode):
        return None  # Explicitly return the value null.

    if is_list_type(type_):
        item_type = type_.of_type
        if not isinstance(value_node, ListValueNode):
            # Lists accept a non-list value as a list of one.
            item_value = coerce_input_literal(
                value_node,
                item_type,
                variable_values,
                fragment_variable_values,
            )
            if item_value is Undefined:
                return Undefined  # Invalid: intentionally return no value.
            return [item_value]
        coerced_list: list[Any] = []
        for item_node in value_node.values:
            item_value = coerce_input_literal(
                item_node,
                item_type,
                variable_values,
                fragment_variable_values,
            )
            if item_value is Undefined:
                if (
                    isinstance(item_node, VariableNode)
                    and not is_non_null_type(item_type)
                    and _variable_value_is_null(
                        item_node, variable_values, fragment_variable_values
                    )
                ):
                    # A missing variable within a list is coerced to null.
                    coerced_list.append(None)
                    continue
                return Undefined  # Invalid: intentionally return no value.
            coerced_list.append(item_value)
        return coerced_list

    if is_input_object_type(type_):
        if not isinstance(value_node, ObjectValueNode):
            return Undefined  # Invalid: intentionally return no value.

        coerced_dict: dict[str, Any] = {}
        field_defs = type_.fields
        field_nodes = {field.name.value: field for field in value_node.fields}
        # Ensure every provided field is defined.
        if any(field_name not in field_defs for field_name in field_nodes):
            return Undefined  # Invalid: intentionally return no value.
        for field_name, field in field_defs.items():
            field_node = field_nodes.get(field_name)
            if field_node is None or (
                isinstance(field_node.value, VariableNode)
                and _is_missing_variable(
                    field_node.value, variable_values, fragment_variable_values
                )
            ):
                if is_required_input_field(field):
                    return Undefined  # Invalid: intentionally return no value.
                coerced_default_value = coerce_default_value(field)
                if coerced_default_value is not Undefined:
                    # Use out name as name if it exists (extension of GraphQL.js).
                    coerced_dict[field.out_name or field_name] = coerced_default_value
            else:
                field_value = coerce_input_literal(
                    field_node.value,
                    field.type,
                    variable_values,
                    fragment_variable_values,
                )
                if field_value is Undefined:
                    return Undefined  # Invalid: intentionally return no value.
                coerced_dict[field.out_name or field_name] = field_value

        if type_.is_one_of:
            if len(field_nodes) != 1 or len(coerced_dict) != 1:
                # Invalid: not exactly one key, intentionally return no value.
                return Undefined
            for field_name, field_node in field_nodes.items():
                out_name = field_defs[field_name].out_name or field_name
                if (
                    isinstance(field_node.value, NullValueNode)
                    or coerced_dict.get(out_name, Undefined) is None
                ):
                    # Invalid: value not non-null, intentionally return no value.
                    return Undefined

        return type_.out_type(coerced_dict)

    leaf_type = assert_leaf_type(type_)
    coerce: Any = leaf_type.coerce_input_literal
    try:
        if coerce is not None:
            # A bare variable was handled above, so only list and object literals
            # can still contain variables; other literals are already constant.
            const_node = (
                replace_variables(value_node, variable_values, fragment_variable_values)
                if isinstance(value_node, (ListValueNode, ObjectValueNode))
                else cast("ConstValueNode", value_node)
            )
            if isinstance(leaf_type, GraphQLEnumType):
                return coerce_enum_input(coerce, const_node, False, NO_SUGGESTIONS)
            return coerce(const_node)
        return leaf_type.parse_literal(
            value_node, variable_values.coerced if variable_values else None
        )
    except Exception:  # noqa: BLE001
        # Invalid: ignore error and intentionally return no value.
        return Undefined


def coerce_default_value(
    input_value: GraphQLArgument | GraphQLInputField | GraphQLVariableSignature,
) -> Any:
    """Coerce the default value of an argument or input field to a Python value.

    Returns ``Undefined`` when neither an external ``default`` nor a deprecated
    internal ``default_value`` is provided.

    If the default value is invalid, this will raise an error. Invalid default
    values should be caught during validation, however, so this function assumes
    that the default value is valid.

    :meta private:
    """
    # The external default value is coerced; like in GraphQL.js, the result is
    # memoized in a hidden field on the input value itself, since the same default
    # can be used with different types, e.g. after extend_schema() replaced the
    # type. The immutable variable signatures that reuse this function for fragment
    # arguments memoize it on their default instead, which is not shared.
    default_input = input_value.default
    if default_input is not None:
        memo: GraphQLArgument | GraphQLInputField | GraphQLDefaultInput = (
            input_value
            if isinstance(input_value, (GraphQLArgument, GraphQLInputField))
            else default_input
        )
        coerced_value = memo._memoized_coerced_value  # noqa: SLF001
        if coerced_value is Undefined:
            coerced_value = (
                coerce_input_literal(default_input.literal, input_value.type)
                if default_input.literal is not None
                else coerce_input_value(default_input.value, input_value.type)
            )
            if coerced_value is Undefined:
                found = (
                    print_ast(default_input.literal)
                    if default_input.literal is not None
                    else inspect(default_input.value)
                )
                msg = (
                    f"Expected value of type '{input_value.type}'"
                    f" to be valid, found: {found}."
                )
                raise TypeError(msg)
            memo._memoized_coerced_value = coerced_value  # noqa: SLF001
        return coerced_value

    # The deprecated internal default value is used as is.
    return input_value.default_value


def get_coerced_variable_value(
    variable_node: VariableNode,
    variable_values: VariableValues | None,
    fragment_variable_values: FragmentVariableValues | None,
) -> Any:
    """Retrieve the coerced variable value for the given variable node.

    :meta private:
    """
    var_name = variable_node.name.value
    if fragment_variable_values and var_name in fragment_variable_values.sources:
        return fragment_variable_values.coerced.get(var_name, Undefined)
    if variable_values:
        return variable_values.coerced.get(var_name, Undefined)
    return Undefined


def _is_missing_variable(
    variable_node: VariableNode,
    variable_values: VariableValues | None,
    fragment_variable_values: FragmentVariableValues | None,
) -> bool:
    """Check whether the given variable node has no runtime value."""
    variable_value = get_coerced_variable_value(
        variable_node, variable_values, fragment_variable_values
    )
    return variable_value is Undefined


def _variable_value_is_null(
    variable_node: VariableNode,
    variable_values: VariableValues | None,
    fragment_variable_values: FragmentVariableValues | None,
) -> bool:
    """Check whether the given variable node resolves to null or undefined."""
    variable_value = get_coerced_variable_value(
        variable_node, variable_values, fragment_variable_values
    )
    return variable_value is None or variable_value is Undefined
