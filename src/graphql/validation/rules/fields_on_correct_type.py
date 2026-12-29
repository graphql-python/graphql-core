"""Fields on correct type rule"""

from collections import defaultdict
from functools import cmp_to_key
from typing import Any, Dict, List, Union, cast

from ...type import (
    GraphQLAbstractType,
    GraphQLInterfaceType,
    GraphQLObjectType,
    GraphQLOutputType,
    GraphQLSchema,
    is_abstract_type,
    is_interface_type,
    is_object_type,
)
from ...error import GraphQLError
from ...language import FieldNode
from ...pyutils import (
    SuggestionBudget,
    did_you_mean,
    natural_comparison_key,
    suggestion_list,
    with_suggestion_budget,
)
from . import ValidationRule

__all__ = ["FieldsOnCorrectTypeRule"]


class FieldsOnCorrectTypeRule(ValidationRule):
    """Fields on correct type

    A GraphQL document is only valid if all fields selected are defined by the parent
    type, or are an allowed meta field such as ``__typename``.

    See https://spec.graphql.org/draft/#sec-Field-Selections

    :param context: The validation context used while checking the document.

    >>> from graphql import build_schema, parse, validate
    >>> from graphql.validation import FieldsOnCorrectTypeRule
    >>> schema = build_schema('type Query { name: String }')
    >>> document = parse('{ missing }')
    >>> errors = validate(schema, document, [FieldsOnCorrectTypeRule])
    >>> print(errors[0].message)
    Cannot query field 'missing' on type 'Query'.
    >>> document = parse('{ name }')
    >>> validate(schema, document, [FieldsOnCorrectTypeRule])
    []
    """

    def enter_field(self, node: FieldNode, *_args: Any) -> None:
        """Called when entering a field node.

        :meta private:
        """
        type_ = self.context.get_parent_type()
        if not type_:
            return
        field_def = self.context.get_field_def()
        if field_def:
            return
        # This field doesn't exist, lets look for suggestions.
        schema = self.context.schema
        field_name = node.name.value

        suggestion = (
            ""
            if self.context.hide_suggestions
            else get_field_suggestion(
                schema, type_, field_name, self.context.suggestion_budget
            )
        )

        # Report an error, including helpful suggestions.
        self.report_error(
            GraphQLError(
                f"Cannot query field '{field_name}' on type '{type_}'." + suggestion,
                node,
            )
        )


def get_field_suggestion(
    schema: GraphQLSchema,
    type_: GraphQLOutputType,
    field_name: str,
    budget: SuggestionBudget,
) -> str:
    """Get the suggestion text for an unknown field."""
    # First determine if there are any suggested types to condition on.
    suggested_types = with_suggestion_budget(
        budget, lambda: get_suggested_type_names(schema, type_, field_name, budget)
    )
    if suggested_types:
        return did_you_mean(suggested_types, "to use an inline fragment on")

    # If there are no suggested types, then perhaps this was a typo?
    if budget.exhausted:
        return ""
    return did_you_mean(get_suggested_field_names(type_, field_name, budget))


def get_suggested_type_names(
    schema: GraphQLSchema,
    type_: GraphQLOutputType,
    field_name: str,
    budget: SuggestionBudget,
) -> List[str]:
    """Get a list of suggested type names.

    Go through all of the implementations of type, as well as the interfaces
    that they implement. If any of those types include the provided field,
    suggest them, sorted by how often the type is referenced.
    """
    if not is_abstract_type(type_):
        # Must be an Object type, which does not have possible fields.
        return []

    type_ = cast(GraphQLAbstractType, type_)
    # Use a dict instead of a set for stable sorting when usage counts are the same
    suggested_types: Dict[Union[GraphQLObjectType, GraphQLInterfaceType], None] = {}
    usage_count: Dict[str, int] = defaultdict(int)
    budget.spend(1 + len(field_name))
    for possible_type in schema.get_possible_types(type_):
        budget.spend(1 + len(possible_type.name))
        if field_name not in possible_type.fields:
            continue

        # This object type defines this field.
        suggested_types[possible_type] = None
        usage_count[possible_type.name] = 1

        for possible_interface in possible_type.interfaces:
            budget.spend(1 + len(possible_interface.name))
            if field_name not in possible_interface.fields:
                continue

            # This interface type defines this field.
            suggested_types[possible_interface] = None
            usage_count[possible_interface.name] += 1

    def cmp(
        type_a: Union[GraphQLObjectType, GraphQLInterfaceType],
        type_b: Union[GraphQLObjectType, GraphQLInterfaceType],
    ) -> int:  # pragma: no cover
        budget.spend(1 + len(type_a.name) + len(type_b.name))
        # Suggest both interface and object types based on how common they are.
        usage_count_diff = usage_count[type_b.name] - usage_count[type_a.name]
        if usage_count_diff:
            return usage_count_diff

        # Suggest super types first followed by subtypes
        if is_interface_type(type_a) and schema.is_sub_type(
            cast(GraphQLInterfaceType, type_a), type_b
        ):
            return -1
        if is_interface_type(type_b) and schema.is_sub_type(
            cast(GraphQLInterfaceType, type_b), type_a
        ):
            return 1

        name_a = natural_comparison_key(type_a.name)
        name_b = natural_comparison_key(type_b.name)
        if name_a > name_b:
            return 1
        if name_a < name_b:
            return -1
        return 0

    return [type_.name for type_ in sorted(suggested_types, key=cmp_to_key(cmp))]


def get_suggested_field_names(
    type_: GraphQLOutputType, field_name: str, budget: SuggestionBudget
) -> List[str]:
    """Get a list of suggested field names.

    For the field name provided, determine if there are any similar field names that may
    be the result of a typo.
    """
    if is_object_type(type_) or is_interface_type(type_):
        return suggestion_list(field_name, type_.fields, budget)  # type: ignore
    # Otherwise, must be a Union type, which does not define fields.
    return []
