"""Collect fields"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple, TypeAlias

from ..language import (
    DirectiveNode,
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    InlineFragmentNode,
    OperationDefinitionNode,
    SelectionSetNode,
)
from ..pyutils import RefSet, SuggestionBudget
from ..type import (
    GraphQLDeferDirective,
    GraphQLIncludeDirective,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLSkipDirective,
    is_abstract_type,
)
from ..utilities.type_from_ast import type_from_ast
from .values import (
    FragmentVariableValues,
    VariableValues,
    get_argument_values,
    get_fragment_variable_values,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from .get_variable_signature import GraphQLVariableSignature

__all__ = [
    "CollectFieldsContext",
    "CollectedFields",
    "DeferUsage",
    "FieldDetails",
    "FieldDetailsList",
    "FragmentDetails",
    "GroupedFieldSet",
    "collect_fields",
    "collect_subfields",
    "visit_selection_sets",
]


# The maximum number of delivery groups per response key, including the current payload
# when it selects the key. If this is exceeded, all new defers are executed inline.
MAX_GROUPS_PER_FIELD = 100

# When distinct deferred visits to one named fragment exceed this limit, all new defers
# at this response position are executed inline.
MAX_DEFERRED_VISITS_PER_FRAGMENT = 100


class DeferUsage:
    """An optionally labelled linked list of defer usages.

    Compared and hashed by identity. For internal use only.
    """

    __slots__ = "depth", "directive_node", "jump", "label", "parent_defer_usage"

    directive_node: DirectiveNode
    label: str | None
    parent_defer_usage: DeferUsage | None

    depth: int
    """The number of nested defers including this one.

    Only a shallower defer can be an ancestor of another defer on the same field.
    """

    jump: DeferUsage | None
    """An ancestor used to skip parents when looking up the one at a given depth."""

    def __init__(
        self,
        directive_node: DirectiveNode,
        label: str | None = None,
        parent_defer_usage: DeferUsage | None = None,
    ) -> None:
        self.directive_node = directive_node
        self.label = label
        self.parent_defer_usage = parent = parent_defer_usage
        if parent is None:
            self.depth = 1
            self.jump = None
            return
        self.depth = parent.depth + 1
        # Skew binary gives us binary lifting's logarithmic ancestor lookup with
        # one jump per defer. If the parent's first two jumps have equal length,
        # merge them with the new parent edge. Otherwise use the parent edge alone.
        # Only the shortest length can repeat, so one merge suffices and building
        # all jumps takes linear time.
        # https://en.wikipedia.org/wiki/Skew_binary_number_system
        parent_jump = parent.jump
        next_jump = parent_jump and parent_jump.jump
        self.jump = (
            next_jump
            if parent_jump
            and next_jump
            and parent.depth - parent_jump.depth == parent_jump.depth - next_jump.depth
            else parent
        )

    def __repr__(self) -> str:
        label = "" if self.label is None else f"label={self.label!r}, "
        return f"{self.__class__.__name__}({label}depth={self.depth})"


class FieldDetails(NamedTuple):
    """A field node with its defer usage and fragment variable values."""

    node: FieldNode
    defer_usage: DeferUsage | None
    fragment_variable_values: FragmentVariableValues | None = None
    """Variables in scope for this field's arguments and directives."""


class FragmentDetails(NamedTuple):
    """A fragment definition with the signatures of its variables."""

    definition: FragmentDefinitionNode
    variable_signatures: dict[str, GraphQLVariableSignature] | None = None


FieldDetailsList: TypeAlias = list[FieldDetails]
GroupedFieldSet: TypeAlias = dict[str, FieldDetailsList]

VisitedFragmentNames: TypeAlias = dict[str, RefSet[DirectiveNode | None]]


@dataclass(slots=True)
class CollectFieldsContext:
    """Context for collecting fields."""

    schema: GraphQLSchema
    fragments: dict[str, FragmentDetails]
    variable_values: VariableValues
    operation: OperationDefinitionNode
    runtime_type: GraphQLObjectType
    visited_fragment_names: VisitedFragmentNames
    hide_suggestions: bool
    forbidden_directive_instances: list[DirectiveNode]
    for_subscription_validation: bool
    on_selection_set: Callable[[SelectionSetNode], None] | None = None
    suggestion_budget: SuggestionBudget | None = None
    inline_new_defers: bool = False


class CollectedFields(NamedTuple):
    """Collected fields with new defer usages."""

    grouped_field_set: GroupedFieldSet
    new_defer_usages: list[DeferUsage]
    forbidden_directive_instances: list[DirectiveNode]


def collect_fields(
    schema: GraphQLSchema,
    fragments: dict[str, FragmentDetails],
    variable_values: VariableValues,
    runtime_type: GraphQLObjectType,
    operation: OperationDefinitionNode,
    hide_suggestions: bool = False,
    for_subscription_validation: bool = False,
    on_selection_set: Callable[[SelectionSetNode], None] | None = None,
    suggestion_budget: SuggestionBudget | None = None,
) -> CollectedFields:
    """Collect fields.

    Given a selection_set, collects all the fields and returns them.

    collect_fields requires the "runtime type" of an object. For a field that
    returns an Interface or Union type, the "runtime type" will be the actual
    object type returned by that field.

    For internal use only.
    """
    grouped_field_set: dict[str, list[FieldDetails]] = defaultdict(list)
    new_defer_usages: list[DeferUsage] = []
    context = CollectFieldsContext(
        schema,
        fragments,
        variable_values,
        operation,
        runtime_type,
        {},
        hide_suggestions,
        [],
        for_subscription_validation,
        on_selection_set,
        SuggestionBudget() if suggestion_budget is None else suggestion_budget,
    )

    visit_selection_sets(
        context, operation.selection_set, grouped_field_set, new_defer_usages
    )
    return CollectedFields(
        grouped_field_set,
        finish_defer_usages(
            grouped_field_set, new_defer_usages, context.inline_new_defers
        ),
        context.forbidden_directive_instances,
    )


def collect_subfields(
    schema: GraphQLSchema,
    fragments: dict[str, FragmentDetails],
    variable_values: VariableValues,
    operation: OperationDefinitionNode,
    return_type: GraphQLObjectType,
    field_details_list: FieldDetailsList,
    hide_suggestions: bool = False,
    suggestion_budget: SuggestionBudget | None = None,
) -> CollectedFields:
    """Collect subfields.

    Given a list of field nodes, collects all the subfields of the passed in fields,
    and returns them at the end.

    collect_subfields requires the "return type" of an object. For a field that
    returns an Interface or Union type, the "return type" will be the actual
    object type returned by that field.

    For internal use only.
    """
    context = CollectFieldsContext(
        schema,
        fragments,
        variable_values,
        operation,
        return_type,
        {},
        hide_suggestions,
        [],
        False,
        None,
        SuggestionBudget() if suggestion_budget is None else suggestion_budget,
    )
    sub_grouped_field_set: dict[str, list[FieldDetails]] = defaultdict(list)
    new_defer_usages: list[DeferUsage] = []

    for field_detail in field_details_list:
        node = field_detail.node
        if node.selection_set:
            visit_selection_sets(
                context,
                node.selection_set,
                sub_grouped_field_set,
                new_defer_usages,
                field_detail.defer_usage,
                field_detail.fragment_variable_values,
                field_detail.defer_usage,
            )

    return CollectedFields(
        sub_grouped_field_set,
        finish_defer_usages(
            sub_grouped_field_set, new_defer_usages, context.inline_new_defers
        ),
        context.forbidden_directive_instances,
    )


def visit_selection_sets(
    context: CollectFieldsContext,
    selection_set: SelectionSetNode,
    grouped_field_set: dict[str, list[FieldDetails]],
    new_defer_usages: list[DeferUsage],
    defer_usage: DeferUsage | None = None,
    fragment_variable_values: FragmentVariableValues | None = None,
    inherited_defer_usage: DeferUsage | None = None,
) -> None:
    """Collect the fields of a selection set and the selection sets it contains.

    The inherited defer usage is the one with which the parent field was selected.

    For internal use only.
    """
    schema = context.schema
    variable_values = context.variable_values
    runtime_type = context.runtime_type

    if context.on_selection_set:
        context.on_selection_set(selection_set)

    for selection in selection_set.selections:
        if isinstance(selection, FieldNode):
            if not should_include_node(
                context, selection, variable_values, fragment_variable_values
            ):
                continue
            key = get_field_entry_key(selection)
            grouped_field_set[key].append(
                FieldDetails(selection, defer_usage, fragment_variable_values)
            )
        elif isinstance(selection, InlineFragmentNode):
            if not should_include_node(
                context, selection, variable_values, fragment_variable_values
            ) or not does_fragment_condition_match(schema, selection, runtime_type):
                continue

            new_defer_usage = get_defer_usage(
                context,
                fragment_variable_values,
                selection,
                defer_usage,
            )

            if new_defer_usage is not None:
                new_defer_usages.append(new_defer_usage)
            visit_selection_sets(
                context,
                selection.selection_set,
                grouped_field_set,
                new_defer_usages,
                defer_usage if new_defer_usage is None else new_defer_usage,
                fragment_variable_values,
                inherited_defer_usage,
            )
        elif isinstance(selection, FragmentSpreadNode):  # pragma: no branch
            frag_name = selection.name.value

            if not should_include_node(
                context, selection, variable_values, fragment_variable_values
            ):
                continue

            fragment = context.fragments.get(frag_name)
            if fragment is None or not does_fragment_condition_match(
                schema, fragment.definition, runtime_type
            ):
                continue

            new_defer_usage = get_defer_usage(
                context,
                fragment_variable_values,
                selection,
                defer_usage,
            )

            fragment_defer_usage = (
                defer_usage if new_defer_usage is None else new_defer_usage
            )
            visited_fragment_names = context.visited_fragment_names
            visited_defer_set = visited_fragment_names.get(frag_name)
            if visited_defer_set is None:
                visited_defer_set = visited_fragment_names[frag_name] = RefSet()

            if None in visited_defer_set:
                continue
            if (
                fragment_defer_usage is not None
                and len(visited_defer_set) >= MAX_DEFERRED_VISITS_PER_FRAGMENT
                and fragment_defer_usage.directive_node not in visited_defer_set
            ):
                context.inline_new_defers = True
            if context.inline_new_defers:
                fragment_defer_usage = inherited_defer_usage
            if (
                fragment_defer_usage is not None
                and fragment_defer_usage.directive_node in visited_defer_set
            ):
                continue
            if new_defer_usage is not None and fragment_defer_usage is new_defer_usage:
                new_defer_usages.append(new_defer_usage)

            visited_defer_set.add(
                None
                if fragment_defer_usage is None
                else fragment_defer_usage.directive_node
            )

            fragment_variable_signatures = fragment.variable_signatures
            new_fragment_variable_values: FragmentVariableValues | None = None
            if fragment_variable_signatures:
                new_fragment_variable_values = get_fragment_variable_values(
                    selection,
                    fragment_variable_signatures,
                    variable_values,
                    fragment_variable_values,
                    context.hide_suggestions,
                    context.suggestion_budget,
                )

            visit_selection_sets(
                context,
                fragment.definition.selection_set,
                grouped_field_set,
                new_defer_usages,
                fragment_defer_usage,
                new_fragment_variable_values,
                inherited_defer_usage,
            )


def finish_defer_usages(
    grouped_field_set: GroupedFieldSet,
    new_defer_usages: list[DeferUsage],
    inline_new_defers: bool = False,
) -> list[DeferUsage]:
    """Get the defer usages for which delivery groups shall be created.

    New groups have not been announced yet. If a field exceeds its group limit or a
    fragment exceeds its visit limit, deliver all selections at this position under
    their inherited defers. Collections for child objects make their own decisions.
    """
    if not new_defer_usages or not (
        inline_new_defers or has_excess_groups(grouped_field_set)
    ):
        return new_defer_usages

    # A defer and its parent can both be new at this object. Inlining both moves their
    # fields to the nearest ancestor from before this collection, if any. Parents come
    # first, so we find that ancestor once per defer instead of walking the same chain
    # for every field.
    old_parents: dict[DeferUsage | None, DeferUsage | None] = {}
    for defer_usage in new_defer_usages:
        parent = defer_usage.parent_defer_usage
        old_parents[defer_usage] = old_parents.get(parent, parent)
    for field_details_list in grouped_field_set.values():
        for index, field_details in enumerate(field_details_list):
            old_usage = field_details.defer_usage
            if old_usage in old_parents:
                field_details_list[index] = field_details._replace(
                    defer_usage=old_parents[old_usage]
                )
    return []


def has_excess_groups(grouped_field_set: GroupedFieldSet) -> bool:
    """Check whether a field belongs to more delivery groups than allowed."""
    return any(
        len(field_details_list) > MAX_GROUPS_PER_FIELD
        and len({field_details.defer_usage for field_details in field_details_list})
        > MAX_GROUPS_PER_FIELD
        for field_details_list in grouped_field_set.values()
    )


def get_defer_usage(
    context: CollectFieldsContext,
    fragment_variable_values: FragmentVariableValues | None,
    node: FragmentSpreadNode | InlineFragmentNode,
    parent_defer_usage: DeferUsage | None,
) -> DeferUsage | None:
    """Get values of defer directive if active.

    Returns an object containing the `@defer` arguments if a field should be
    deferred based on the experimental flag, defer directive present and
    not disabled by the "if" argument.
    """
    # Subscription validation only needs the root fields. Other rules validate
    # directive arguments, which may not be valid for execution yet.
    if context.for_subscription_validation:
        return None

    defer_name = GraphQLDeferDirective.name
    directive_node = next(
        (
            directive
            for directive in node.directives or ()
            if directive.name.value == defer_name
        ),
        None,
    )

    if directive_node is None:
        return None

    defer = get_argument_values(
        GraphQLDeferDirective,
        directive_node,
        context.variable_values,
        fragment_variable_values,
    )

    if defer.get("if") is False or context.inline_new_defers:
        return None

    return DeferUsage(directive_node, defer.get("label"), parent_defer_usage)


def should_include_node(
    context: CollectFieldsContext,
    node: FragmentSpreadNode | FieldNode | InlineFragmentNode,
    variable_values: VariableValues,
    fragment_variable_values: FragmentVariableValues | None = None,
) -> bool:
    """Check if node should be included

    Determines if a field should be included based on the @include and @skip
    directives, where @skip has higher precedence than @include.
    """
    skip_directive_node = (
        next(
            (
                directive
                for directive in node.directives
                if directive.name.value == GraphQLSkipDirective.name
            ),
            None,
        )
        if node.directives
        else None
    )
    if skip_directive_node and context.for_subscription_validation:
        context.forbidden_directive_instances.append(skip_directive_node)
        return False
    skip = (
        get_argument_values(
            GraphQLSkipDirective,
            skip_directive_node,
            variable_values,
            fragment_variable_values,
            context.hide_suggestions,
        )
        if skip_directive_node
        else None
    )
    if skip and skip["if"]:
        return False

    include_directive_node = (
        next(
            (
                directive
                for directive in node.directives
                if directive.name.value == GraphQLIncludeDirective.name
            ),
            None,
        )
        if node.directives
        else None
    )
    if include_directive_node and context.for_subscription_validation:
        context.forbidden_directive_instances.append(include_directive_node)
        return False
    include = (
        get_argument_values(
            GraphQLIncludeDirective,
            include_directive_node,
            variable_values,
            fragment_variable_values,
            context.hide_suggestions,
        )
        if include_directive_node
        else None
    )
    return not (include and not include["if"])


def does_fragment_condition_match(
    schema: GraphQLSchema,
    fragment: FragmentDefinitionNode | InlineFragmentNode,
    type_: GraphQLObjectType,
) -> bool:
    """Determine if a fragment is applicable to the given type.

    :meta private:
    """
    type_condition_node = fragment.type_condition
    if not type_condition_node:
        return True
    conditional_type = type_from_ast(schema, type_condition_node)
    if conditional_type is type_:
        return True
    if is_abstract_type(conditional_type):
        return schema.is_sub_type(conditional_type, type_)
    return False


def get_field_entry_key(node: FieldNode) -> str:
    """Implement the logic to compute the key of a given field's entry.

    :meta private:
    """
    return node.alias.value if node.alias else node.name.value
