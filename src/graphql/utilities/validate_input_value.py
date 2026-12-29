"""Input value validation"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from typing import TYPE_CHECKING, Any, NamedTuple

from ..error import GraphQLError
from ..language import (
    ListValueNode,
    Node,
    NullValueNode,
    ObjectFieldNode,
    ObjectValueNode,
    ValueNode,
    VariableNode,
    is_const_value_node,
)
from ..language.printer import MAX_ERROR_LENGTH, print_for_error
from ..pyutils import (
    Path,
    SuggestionBudget,
    Undefined,
    did_you_mean,
    inspect,
    is_iterable,
    suggestion_list,
    truncate_string,
)
from ..type import (
    GraphQLInputType,
    assert_leaf_type,
    is_enum_type,
    is_input_object_type,
    is_list_type,
    is_non_null_type,
    is_required_input_field,
)
from ..type.definition import supports_suggestion_options
from .replace_variables import replace_variables

if TYPE_CHECKING:
    from ..execution.values import FragmentVariableValues, VariableValues
    from ..type import GraphQLInputFieldMap

__all__ = ["validate_input_literal", "validate_input_value"]


OnErrorCB = Callable[[GraphQLError, "list[str | int]"], None]


def validate_input_value(
    input_value: Any,
    type_: GraphQLInputType,
    on_error: OnErrorCB,
    hide_suggestions: bool = False,
    suggestion_budget: SuggestionBudget | None = None,
) -> None:
    """Validate that the provided input value is allowed for this type.

    All errors are collected via a callback function.

    :param input_value: Python value to validate.
    :param type_: GraphQL input type to validate the value against.
    :param on_error: Callback invoked for each validation error and path.
    :param hide_suggestions: Whether suggestion text should be omitted from errors.
    :param suggestion_budget: Shared work allowance for computing error suggestions.

    Collect validation errors with their input paths:

    >>> from graphql import (
    ...     GraphQLInputField,
    ...     GraphQLInputObjectType,
    ...     GraphQLInt,
    ...     GraphQLNonNull,
    ... )
    >>> from graphql.utilities import validate_input_value
    >>> review_input = GraphQLInputObjectType(
    ...     'ReviewInput',
    ...     {'stars': GraphQLInputField(GraphQLNonNull(GraphQLInt))},
    ... )
    >>> errors = []
    >>> validate_input_value(
    ...     {'stars': 'bad'},
    ...     review_input,
    ...     lambda error, path: errors.append(
    ...         {'message': error.message, 'path': path}
    ...     ),
    ... )
    >>> errors
    [{'message': "Int cannot represent non-integer value: 'bad'", 'path': ['stars']}]

    This variant hides suggestion text for unknown input fields:

    >>> from graphql import GraphQLString
    >>> review_input = GraphQLInputObjectType(
    ...     'ReviewInput', {'comment': GraphQLInputField(GraphQLString)}
    ... )
    >>> errors = []
    >>> validate_input_value(
    ...     {'rating': 'extra field'},
    ...     review_input,
    ...     lambda error, _path: errors.append(error.message),
    ...     True,
    ... )
    >>> errors
    ["Expected value of type 'ReviewInput' not to include unknown field 'rating',
     found: {'rating': 'extra field'}."]
    """
    if suggestion_budget is None:
        suggestion_budget = SuggestionBudget()
    validate_input_value_impl(
        input_value, type_, on_error, hide_suggestions, suggestion_budget, None
    )


def validate_input_value_impl(
    input_value: Any,
    type_: GraphQLInputType,
    on_error: OnErrorCB,
    hide_suggestions: bool,
    suggestion_budget: SuggestionBudget,
    path: Path | None,
) -> bool:
    """Validate the input value and return whether it is null or coerces to null.

    A OneOf Input Object checks the result for null after counting the fields.
    """
    if is_non_null_type(type_):
        if input_value is Undefined:
            report_invalid_value(
                on_error,
                f"Expected a value of non-null type '{type_}' to be provided.",
                path,
            )
            return False
        if input_value is None:
            report_invalid_value(
                on_error,
                f"Expected value of non-null type '{type_}' not to be None.",
                path,
            )
            return False
        return validate_input_value_impl(
            input_value,
            type_.of_type,
            on_error,
            hide_suggestions,
            suggestion_budget,
            path,
        )

    if input_value is None or input_value is Undefined:
        return True

    if is_list_type(type_):
        item_type = type_.of_type
        if not is_iterable(input_value):
            # Lists accept a non-list value as a list of one.
            validate_input_value_impl(
                input_value,
                item_type,
                on_error,
                hide_suggestions,
                suggestion_budget,
                path,
            )
        else:
            for index, item_value in enumerate(input_value):
                validate_input_value_impl(
                    item_value,
                    item_type,
                    on_error,
                    hide_suggestions,
                    suggestion_budget,
                    Path(path, index, None),
                )
    elif is_input_object_type(type_):
        if not isinstance(input_value, dict):
            report_invalid_value(
                on_error,
                f"Expected value of type '{type_}' to be an object,"
                f" found: {print_input_value(input_value)}.",
                path,
            )
            return False

        field_defs = type_.fields
        printed_value: str | None = None
        provided_field_count = 0
        null_field: str | None = None

        for field_name, field in field_defs.items():
            field_value = input_value.get(field_name, Undefined)
            if field_value is Undefined:
                if is_required_input_field(field):
                    printed_value = printed_value or print_input_value(input_value)
                    report_invalid_value(
                        on_error,
                        f"Expected value of type '{type_}' to include required"
                        f" field '{field_name}', found: {printed_value}.",
                        path,
                    )
            else:
                provided_field_count += 1
                if validate_input_value_impl(
                    field_value,
                    field.type,
                    on_error,
                    hide_suggestions,
                    suggestion_budget,
                    Path(path, field_name, type_.name),
                ):
                    null_field = field_name

        # Ensure every provided field is defined.
        for field_name, field_value in input_value.items():
            if field_name not in field_defs and field_value is not Undefined:
                # The keys of a Python dict are not necessarily strings.
                is_name = isinstance(field_name, str)
                printed_name = (
                    truncate_string(field_name) if is_name else inspect(field_name)
                )
                suggestion = suggest_input_field(
                    field_defs,
                    field_name,
                    hide_suggestions or not is_name,
                    suggestion_budget,
                )
                printed_value = printed_value or print_input_value(input_value)
                report_invalid_value(
                    on_error,
                    f"Expected value of type '{type_}' not to include unknown"
                    f" field '{printed_name}'"
                    + (f".{suggestion} Found" if suggestion else ", found")
                    + f": {printed_value}.",
                    path,
                )

        if type_.is_one_of:
            if provided_field_count != 1:
                report_invalid_value(
                    on_error,
                    get_one_of_input_object_error_message(type_),
                    path,
                )
            elif null_field is not None:
                report_invalid_value(
                    on_error,
                    get_one_of_input_object_error_message(type_),
                    Path(path, null_field, type_.name),
                )
    else:
        leaf_type = assert_leaf_type(type_)

        result: Any = Undefined
        caught_error: Exception | None = None

        try:
            coerce: Any = leaf_type.coerce_input_value
            # The functions of scalars are user-provided with a fixed signature.
            if not is_enum_type(leaf_type):
                result = coerce(input_value)
            elif supports_suggestion_options(coerce):
                result = coerce(input_value, hide_suggestions, suggestion_budget)
            else:
                result = coerce(input_value, hide_suggestions)
        except GraphQLError as error:
            on_error(error, path.as_list() if path else [])
            return False
        except Exception as error:  # noqa: BLE001
            caught_error = error

        if result is Undefined:
            report_invalid_value(
                on_error,
                get_invalid_scalar_message(
                    type_, print_input_value(input_value), caught_error
                ),
                path,
                caught_error,
            )
        return result is None

    return False


def suggest_input_field(
    fields: GraphQLInputFieldMap,
    field_name: str,
    hide_suggestions: bool,
    budget: SuggestionBudget,
) -> str:
    return (
        ""
        if hide_suggestions or budget.exhausted
        else did_you_mean(suggestion_list(field_name, fields, budget))
    )


def print_input_value(input_value: Any) -> str:
    # The same value can be shown in many errors, so limit its size like for literals.
    return truncate_string(inspect(input_value), MAX_ERROR_LENGTH)


def report_invalid_value(
    on_error: OnErrorCB,
    message: str,
    path: Path | None,
    original_error: Exception | None = None,
) -> None:
    on_error(
        GraphQLError(message, original_error=original_error),
        path.as_list() if path else [],
    )


def validate_input_literal(
    value_node: ValueNode,
    type_: GraphQLInputType,
    on_error: OnErrorCB,
    variables: VariableValues | None = None,
    fragment_variable_values: FragmentVariableValues | None = None,
    hide_suggestions: bool = False,
    suggestion_budget: SuggestionBudget | None = None,
) -> None:
    """Validate that the provided input literal is allowed for this type.

    All errors are collected via a callback function.

    If variable values are not provided, the literal is validated statically (not
    assuming that those variables are missing runtime values).

    :param value_node: GraphQL value AST node to validate.
    :param type_: GraphQL input type to validate the literal against.
    :param on_error: Callback invoked for each validation error and path.
    :param variables: Operation variable values returned by
        :func:`~graphql.execution.get_variable_values`.
    :param fragment_variable_values: Fragment variable values for the current
        fragment scope.
    :param hide_suggestions: Whether suggestion text should be omitted from errors.
    :param suggestion_budget: Shared work allowance for computing error suggestions.

    Validate literal input values and collect literal paths:

    >>> from graphql import (
    ...     GraphQLInputField,
    ...     GraphQLInputObjectType,
    ...     GraphQLInt,
    ...     GraphQLNonNull,
    ...     parse_value,
    ... )
    >>> from graphql.utilities import validate_input_literal
    >>> review_input = GraphQLInputObjectType(
    ...     'ReviewInput',
    ...     {'stars': GraphQLInputField(GraphQLNonNull(GraphQLInt))},
    ... )
    >>> errors = []
    >>> validate_input_literal(
    ...     parse_value('{ stars: "bad" }'),
    ...     review_input,
    ...     lambda error, path: errors.append(
    ...         {'message': error.message, 'path': path}
    ...     ),
    ... )
    >>> errors
    [{'message': 'Int cannot represent non-integer value: "bad"', 'path': ['stars']}]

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
    >>> errors = []
    >>> validate_input_literal(
    ...     parse_value('$stars'),
    ...     GraphQLInt,
    ...     lambda error, _path: errors.append(error.message),
    ...     variable_values,
    ...     None,
    ...     True,
    ... )
    >>> errors
    []
    """
    context = ValidationContext(
        static=not variables and not fragment_variable_values,
        suggestion_budget=(
            SuggestionBudget() if suggestion_budget is None else suggestion_budget
        ),
        on_error=on_error,
        variables=variables,
        fragment_variable_values=fragment_variable_values,
    )
    validate_input_literal_impl(context, value_node, type_, hide_suggestions, None)


class ValidationContext(NamedTuple):
    """Context for validating an input literal."""

    static: bool
    suggestion_budget: SuggestionBudget
    on_error: OnErrorCB
    variables: VariableValues | None
    fragment_variable_values: FragmentVariableValues | None


def validate_input_literal_impl(
    context: ValidationContext,
    value_node: ValueNode,
    type_: GraphQLInputType,
    hide_suggestions: bool,
    path: Path | None,
) -> bool:
    """Validate the input literal and return whether it is null or coerces to null.

    A OneOf Input Object checks the result for null after counting the fields.
    """
    if isinstance(value_node, VariableNode):
        if context.static:
            # If no variable values are provided, this is being validated
            # statically, and cannot yet produce any validation errors for
            # variables.
            return False
        scoped_variable_values = get_scoped_variable_values(context, value_node)
        value = (
            scoped_variable_values.coerced.get(value_node.name.value, Undefined)
            if scoped_variable_values
            else Undefined
        )
        if is_non_null_type(type_):
            if value is Undefined:
                report_invalid_literal(
                    context.on_error,
                    f"Expected variable '${truncate_string(value_node.name.value)}'"
                    f" provided to type '{type_}' to provide a runtime value.",
                    value_node,
                    path,
                )
            elif value is None:
                report_invalid_literal(
                    context.on_error,
                    f"Expected variable '${truncate_string(value_node.name.value)}'"
                    f" provided to non-null type '{type_}' not to be None.",
                    value_node,
                    path,
                )
        # Note: This does no further checking that this variable is correct.
        # This assumes this variable usage has already been validated.
        return False

    if is_non_null_type(type_):
        if isinstance(value_node, NullValueNode):
            report_invalid_literal(
                context.on_error,
                f"Expected value of non-null type '{type_}' not to be None.",
                value_node,
                path,
            )
            return False
        return validate_input_literal_impl(
            context, value_node, type_.of_type, hide_suggestions, path
        )

    if isinstance(value_node, NullValueNode):
        return True

    if is_list_type(type_):
        item_type = type_.of_type
        if not isinstance(value_node, ListValueNode):
            # Lists accept a non-list value as a list of one.
            validate_input_literal_impl(
                context, value_node, item_type, hide_suggestions, path
            )
        else:
            for index, item_node in enumerate(value_node.values):
                validate_input_literal_impl(
                    context,
                    item_node,
                    item_type,
                    hide_suggestions,
                    Path(path, index, None),
                )
    elif is_input_object_type(type_):
        if not isinstance(value_node, ObjectValueNode):
            report_invalid_literal(
                context.on_error,
                f"Expected value of type '{type_}' to be an object,"
                f" found: {print_for_error(value_node)}.",
                value_node,
                path,
            )
            return False

        field_defs = type_.fields
        field_nodes = {field.name.value: field for field in value_node.fields}
        printed_value: str | None = None
        null_field: ObjectFieldNode | None = None

        for field_name, field in field_defs.items():
            field_node = field_nodes.get(field_name)
            if field_node is None:
                if is_required_input_field(field):
                    printed_value = printed_value or print_for_error(value_node)
                    report_invalid_literal(
                        context.on_error,
                        f"Expected value of type '{type_}' to include required"
                        f" field '{field_name}', found: {printed_value}.",
                        value_node,
                        path,
                    )
            else:
                field_value_node = field_node.value
                if isinstance(field_value_node, VariableNode) and not context.static:
                    scoped_variable_values = get_scoped_variable_values(
                        context, field_value_node
                    )
                    variable_name = field_value_node.name.value
                    value = (
                        scoped_variable_values.coerced.get(variable_name, Undefined)
                        if scoped_variable_values
                        else Undefined
                    )
                    if type_.is_one_of:
                        if value is Undefined:
                            report_invalid_literal(
                                context.on_error,
                                f"Expected variable '${truncate_string(variable_name)}'"
                                f" provided to field '{field_name}' for OneOf"
                                f" Input Object type '{type_}'"
                                " to provide a runtime value.",
                                value_node,
                                path,
                            )
                        elif value is None:
                            report_invalid_literal(
                                context.on_error,
                                f"Expected variable '${truncate_string(variable_name)}'"
                                f" provided to field '{field_name}' for OneOf"
                                f" Input Object type '{type_}' not to be None.",
                                value_node,
                                path,
                            )
                    elif value is Undefined and not is_required_input_field(field):
                        continue

                if validate_input_literal_impl(
                    context,
                    field_value_node,
                    field.type,
                    hide_suggestions,
                    Path(path, field_name, type_.name),
                ):
                    null_field = field_node

        provided_field_count = 0
        # Ensure every provided field is defined.
        for field_node in value_node.fields:
            field_name = field_node.name.value
            if field_name not in field_defs:
                suggestion = suggest_input_field(
                    field_defs, field_name, hide_suggestions, context.suggestion_budget
                )
                printed_value = printed_value or print_for_error(value_node)
                report_invalid_literal(
                    context.on_error,
                    f"Expected value of type '{type_}' not to include unknown"
                    f" field '{truncate_string(field_name)}'"
                    + (f".{suggestion} Found" if suggestion else ", found")
                    + f": {printed_value}.",
                    field_node,
                    path,
                )
            else:
                provided_field_count += 1

        if type_.is_one_of:
            if provided_field_count != 1:
                report_invalid_literal(
                    context.on_error,
                    get_one_of_input_object_error_message(type_),
                    value_node,
                    path,
                )
            elif null_field and (
                not context.static or is_const_value_node(null_field.value)
            ):
                null_node = null_field.value
                report_invalid_literal(
                    context.on_error,
                    get_one_of_input_object_error_message(type_),
                    value_node if isinstance(null_node, NullValueNode) else null_node,
                    Path(path, null_field.name.value, type_.name),
                )
    else:
        leaf_type = assert_leaf_type(type_)

        result: Any = Undefined
        caught_error: Exception | None = None
        # Note: unlike GraphQL.js, which always replaces variables statically here
        # (without their runtime values), the available variable values are passed
        # through so that a leaf type coercing a literal that embeds variables sees
        # the same values used by ``coerce_input_literal``. This lets the runtime
        # argument-coercion fallback reproduce variable-dependent coercion errors.
        variables = context.variables
        fragment_variable_values = context.fragment_variable_values
        try:
            coerce: Any = leaf_type.coerce_input_literal
            if coerce is None:
                result = leaf_type.parse_literal(
                    value_node, variables.coerced if variables else None
                )
            else:
                literal = replace_variables(
                    value_node, variables, fragment_variable_values
                )
                # The functions of scalars are user-provided with a fixed signature.
                if not is_enum_type(leaf_type):
                    result = coerce(literal)
                elif supports_suggestion_options(coerce):
                    result = coerce(
                        literal, hide_suggestions, context.suggestion_budget
                    )
                else:
                    result = coerce(literal, hide_suggestions)
        except GraphQLError as error:
            context.on_error(error, path.as_list() if path else [])
            return False
        except Exception as error:  # noqa: BLE001
            caught_error = error

        if result is Undefined:
            report_invalid_literal(
                context.on_error,
                get_invalid_scalar_message(
                    type_, print_for_error(value_node), caught_error
                ),
                value_node,
                path,
                caught_error,
            )
        return result is None

    return False


def get_scoped_variable_values(
    context: ValidationContext, value_node: VariableNode
) -> VariableValues | FragmentVariableValues | None:
    """Select the variable values that provide the given variable node.

    :meta private:
    """
    variable_name = value_node.name.value
    fragment_variable_values = context.fragment_variable_values
    if fragment_variable_values and variable_name in fragment_variable_values.sources:
        return fragment_variable_values
    return context.variables


def report_invalid_literal(
    on_error: OnErrorCB,
    message: str,
    value_node: Node,
    path: Path | None,
    original_error: Exception | None = None,
) -> None:
    on_error(
        GraphQLError(message, value_node, original_error=original_error),
        path.as_list() if path else [],
    )


def get_invalid_scalar_message(
    type_: GraphQLInputType, value: str, caught_error: Exception | None
) -> str:
    message: str | None = None
    if caught_error is not None:
        # A scalar can raise an exception that cannot be converted to a string.
        with suppress(Exception):
            message = str(caught_error)
    return (
        f"Expected value of type '{type_}'"
        + (
            ", found"
            if message is None
            else f", but encountered error '{message}'; found"
        )
        + f": {value}."
    )


def get_one_of_input_object_error_message(type_: GraphQLInputType) -> str:
    return (
        f"Within OneOf Input Object type '{type_}', exactly one field must be"
        " specified, and the value for that field must be non-null."
    )
