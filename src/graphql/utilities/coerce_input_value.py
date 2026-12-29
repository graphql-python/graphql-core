"""Input value coercion"""

from contextlib import suppress
from typing import Any, Callable, Dict, List, Optional, Union, cast


from ..error import GraphQLError
from ..pyutils import (
    Path,
    SuggestionBudget,
    inspect,
    is_iterable,
    print_path_list,
    truncate_string,
    Undefined,
)
from ..type import (
    GraphQLEnumType,
    GraphQLInputObjectType,
    GraphQLInputType,
    GraphQLList,
    is_leaf_type,
    is_input_object_type,
    is_list_type,
    is_non_null_type,
    GraphQLNonNull,
)
from ..type.definition import coerce_enum_input
from .suggest_input_field import suggest_input_field

__all__ = ["coerce_input_value"]


OnErrorCB = Callable[[List[Union[str, int]], Any, GraphQLError], None]


def default_on_error(
    path: List[Union[str, int]], invalid_value: Any, error: GraphQLError
) -> None:
    error_prefix = "Invalid value " + inspect(invalid_value)
    if path:
        error_prefix += f" at 'value{print_path_list(path)}'"
    error.message = error_prefix + ": " + error.message
    raise error


def coerce_input_value(
    input_value: Any,
    type_: GraphQLInputType,
    on_error: OnErrorCB = default_on_error,
    path: Optional[Path] = None,
    hide_suggestions: bool = False,
) -> Any:
    """Coerce a Python value given a GraphQL Input Type.

    :param input_value: Python value to coerce.
    :param type_: GraphQL input type to coerce the value against.
    :param on_error: Callback invoked for each coercion error with the path, the
        invalid value and the error. By default, the error is raised.
    :param path: The path of the value inside an enclosing input value, used when
        reporting errors.
    :param hide_suggestions: Omit suggestions from error messages.
    :returns: Coerced value, or ``Undefined`` if coercion failed and errors were
        reported.

    Coerce runtime input values and raise on invalid input by default:

    >>> from graphql import (
    ...     GraphQLInputField, GraphQLInputObjectType, GraphQLInt, GraphQLList,
    ...     GraphQLNonNull, GraphQLString, coerce_input_value)
    >>> ReviewInput = GraphQLInputObjectType('ReviewInput', {
    ...     'stars': GraphQLInputField(GraphQLNonNull(GraphQLInt)),
    ...     'tags': GraphQLInputField(GraphQLList(GraphQLString)),
    ... })
    >>> coerce_input_value({'stars': 5, 'tags': ['featured']}, ReviewInput)
    {'stars': 5, 'tags': ['featured']}
    >>> coerce_input_value({'stars': 'bad'}, ReviewInput)
    Traceback (most recent call last):
    ...
    graphql.error.graphql_error.GraphQLError: Invalid value 'bad' at 'value.stars': ...

    This variant collects coercion errors with a custom ``on_error`` callback:

    >>> errors = []
    >>> def on_error(path, invalid_value, error):
    ...     errors.append((path, invalid_value, error.message))
    >>> coerce_input_value(None, GraphQLNonNull(GraphQLInt), on_error)
    Undefined
    >>> errors
    [([], None, "Expected non-nullable type 'Int!' not to be None.")]
    """
    return coerce_input_value_impl(
        input_value, type_, on_error, path, hide_suggestions, SuggestionBudget()
    )


def coerce_input_value_impl(
    input_value: Any,
    type_: GraphQLInputType,
    on_error: OnErrorCB,
    path: Optional[Path],
    hide_suggestions: bool,
    suggestion_budget: SuggestionBudget,
) -> Any:
    """Coerce a Python value sharing the given budget for suggestions.

    :meta private:
    """
    if is_non_null_type(type_):
        if input_value is not None and input_value is not Undefined:
            type_ = cast(GraphQLNonNull, type_)
            return coerce_input_value_impl(
                input_value,
                type_.of_type,
                on_error,
                path,
                hide_suggestions,
                suggestion_budget,
            )
        on_error(
            path.as_list() if path else [],
            input_value,
            GraphQLError(
                f"Expected non-nullable type '{inspect(type_)}' not to be None."
            ),
        )
        return Undefined

    if input_value is None or input_value is Undefined:
        # Explicitly return the value null.
        return None

    if is_list_type(type_):
        type_ = cast(GraphQLList, type_)
        item_type = type_.of_type
        if is_iterable(input_value):
            coerced_list: List[Any] = []
            append_item = coerced_list.append
            nullable_type = (
                cast(GraphQLNonNull, item_type).of_type
                if is_non_null_type(item_type)
                else item_type
            )
            # Look up the method for leaf values only once per list.
            parse_item = (
                get_leaf_parser(nullable_type, hide_suggestions, suggestion_budget)
                if is_leaf_type(nullable_type)
                else None
            )
            for index, item_value in enumerate(input_value):
                if parse_item and not (item_value is None or item_value is Undefined):
                    append_item(
                        coerce_leaf_value(
                            item_value,
                            nullable_type,
                            parse_item,
                            on_error,
                            Path(path, index, None),
                        )
                    )
                    continue
                append_item(
                    coerce_input_value_impl(
                        item_value,
                        item_type,
                        on_error,
                        Path(path, index, None),
                        hide_suggestions,
                        suggestion_budget,
                    )
                )
            return coerced_list
        # Lists accept a non-list value as a list of one.
        return [
            coerce_input_value_impl(
                input_value,
                item_type,
                on_error,
                path,
                hide_suggestions,
                suggestion_budget,
            )
        ]

    if is_input_object_type(type_):
        type_ = cast(GraphQLInputObjectType, type_)
        if not isinstance(input_value, dict):
            on_error(
                path.as_list() if path else [],
                input_value,
                GraphQLError(f"Expected type '{type_.name}' to be a mapping."),
            )
            return Undefined

        coerced_dict: Dict[str, Any] = {}
        fields = type_.fields

        for field_name, field in fields.items():
            field_value = input_value.get(field_name, Undefined)

            if field_value is Undefined:
                if field.default_value is not Undefined:
                    # Use out name as name if it exists (extension of GraphQL.js).
                    coerced_dict[field.out_name or field_name] = field.default_value
                elif is_non_null_type(field.type):  # pragma: no cover else
                    type_str = inspect(field.type)
                    on_error(
                        path.as_list() if path else [],
                        input_value,
                        GraphQLError(
                            f"Field '{field_name}' of required type '{type_str}'"
                            " was not provided."
                        ),
                    )
                continue

            coerced_dict[field.out_name or field_name] = coerce_input_value_impl(
                field_value,
                field.type,
                on_error,
                Path(path, field_name, type_.name),
                hide_suggestions,
                suggestion_budget,
            )

        # Ensure every provided field is defined.
        for field_name in input_value:
            if field_name not in fields:
                is_name = isinstance(field_name, str)
                printed_name = (
                    truncate_string(field_name) if is_name else inspect(field_name)
                )
                suggestion = suggest_input_field(
                    fields,
                    field_name,
                    hide_suggestions or not is_name,
                    suggestion_budget,
                )
                on_error(
                    path.as_list() if path else [],
                    input_value,
                    GraphQLError(
                        f"Field '{printed_name}'"
                        f" is not defined by type '{type_.name}'." + suggestion
                    ),
                )

        if type_.is_one_of:
            keys = list(coerced_dict)
            if len(keys) != 1:
                on_error(
                    path.as_list() if path else [],
                    input_value,
                    GraphQLError(
                        "Exactly one key must be specified"
                        f" for OneOf type '{type_.name}'.",
                    ),
                )
            else:
                key = keys[0]
                value = coerced_dict[key]
                if value is None:
                    on_error(
                        (path.as_list() if path else []) + [key],
                        value,
                        GraphQLError(
                            f"Field '{key}' must be non-null.",
                        ),
                    )

        return type_.out_type(coerced_dict)

    if is_leaf_type(type_):
        return coerce_leaf_value(
            input_value,
            type_,
            (
                get_leaf_parser(type_, hide_suggestions, suggestion_budget)
                if isinstance(type_, GraphQLEnumType)
                else type_.parse_value  # type: ignore[union-attr]
            ),
            on_error,
            path,
        )

    # Not reachable. All possible input types have been considered.
    raise TypeError(f"Unexpected input type: {inspect(type_)}.")


def get_leaf_parser(
    type_: Any, hide_suggestions: bool, suggestion_budget: SuggestionBudget
) -> Callable[[Any], Any]:
    """Get the function that parses external values of the given leaf type."""
    parse_value: Callable[..., Any] = type_.parse_value
    # The functions of scalars are user-provided with a fixed signature.
    if not isinstance(type_, GraphQLEnumType):
        return parse_value
    return lambda value: coerce_enum_input(
        parse_value, value, hide_suggestions, suggestion_budget
    )


def coerce_leaf_value(
    input_value: Any,
    type_: Any,
    parse_value: Callable[[Any], Any],
    on_error: OnErrorCB,
    path: Optional[Path],
) -> Any:
    """Coerce a value of a leaf type.

    Scalars determine if a value is valid via `parse_value()`, which can throw to
    indicate failure. If it throws, maintain a reference to the original error.
    """
    try:
        parse_result = parse_value(input_value)
    except GraphQLError as error:
        on_error(path.as_list() if path else [], input_value, error)
        return Undefined
    except Exception as error:
        message = f"Expected type '{type_.name}'."
        # The exception may be one that cannot be converted to a string.
        with suppress(Exception):
            message += f" {error}"
        on_error(
            path.as_list() if path else [],
            input_value,
            GraphQLError(message, original_error=error),
        )
        return Undefined
    if parse_result is Undefined:
        on_error(
            path.as_list() if path else [],
            input_value,
            GraphQLError(f"Expected type '{type_.name}'."),
        )
    return parse_result
