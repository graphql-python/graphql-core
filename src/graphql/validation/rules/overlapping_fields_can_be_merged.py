"""Overlapping fields can be merged rule"""

from __future__ import annotations

import json
import warnings
from operator import attrgetter
from typing import TYPE_CHECKING, Any, NamedTuple, TypeAlias, TypeVar

from ...error import GraphQLError
from ...language import (
    ArgumentNode,
    BooleanValueNode,
    DirectiveNode,
    EnumValueNode,
    FieldNode,
    FloatValueNode,
    FragmentArgumentNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    InlineFragmentNode,
    IntValueNode,
    ListValueNode,
    NameNode,
    NullValueNode,
    ObjectValueNode,
    SelectionSetNode,
    StringValueNode,
    ValueNode,
    VariableNode,
    print_ast,
)
from ...pyutils import RefMap
from ...type import (
    GraphQLField,
    GraphQLNamedType,
    GraphQLOutputType,
    get_named_type,
    is_composite_type,
    is_leaf_type,
    is_list_type,
    is_non_null_type,
    is_object_type,
)
from ...utilities import type_from_ast
from ..get_fragment_graph import get_fragment_graph
from . import ValidationContext, ValidationRule

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from ...utilities.type_info import FragmentSignature

__all__ = [
    "MAX_COMPLEXITY_BUDGET",
    "MAX_FIELD_COMPARISONS",
    "OverlappingFieldsCanBeMergedRule",
]

# Meter work that can grow through repeated comparisons and fragment scopes. Once the
# budget is exhausted, the whole validation is aborted with an error. Collecting a
# selection set's fields is shared across scopes and is not charged. The default is high
# enough that any realistic query stays far below it; it can be raised or lowered by
# assigning to this module attribute, which is read when the validation of the rule
# starts.
MAX_COMPLEXITY_BUDGET = 500_000

# Deprecated, use MAX_COMPLEXITY_BUDGET instead. If this is changed, the budget is two
# times its value, because a comparison of two fields costs two units of the budget.
MAX_FIELD_COMPARISONS = 250_000

# Keep diagnostic detail bounded independently of document size.
MAX_CONFLICT_DETAIL_LENGTH = 1000
MAX_CONFLICT_NODES = 20
MAX_FRAGMENT_ARGUMENT_SIZE = 256


class OverlappingFieldsCanBeMergedRule(ValidationRule):
    """Overlapping fields can be merged

    A selection set is only valid if all fields (including spreading any fragments)
    either correspond to distinct response names or can be merged without ambiguity.

    See https://spec.graphql.org/draft/#sec-Field-Selection-Merging

    :param context: The validation context used while checking the document.

    >>> from graphql import build_schema, parse, validate
    >>> from graphql.validation import OverlappingFieldsCanBeMergedRule
    >>> sdl = 'type Query { dog: Dog } type Dog { name: String barkVolume: Int }'
    >>> schema = build_schema(sdl)
    >>> document = parse('{ dog { value: barkVolume value: name } }')
    >>> errors = validate(schema, document, [OverlappingFieldsCanBeMergedRule])
    >>> print(errors[0].message)
    Fields 'value' conflict because 'barkVolume' and 'name' are different fields.
    Use different aliases on the fields to fetch both if this was intentional.
    >>> document = parse('{ dog { barkVolume name } }')
    >>> validate(schema, document, [OverlappingFieldsCanBeMergedRule])
    []
    """

    def __init__(self, context: ValidationContext) -> None:
        super().__init__(context)
        self.rule_context = RuleContext()
        self.fragment_scope: VariableScope | None = None

    def enter_fragment_definition(
        self, node: FragmentDefinitionNode, *_args: Any
    ) -> None:
        """Called when entering a fragment definition node.

        :meta private:
        """
        fragment_name = node.name.value
        fragment_signature = self.context.get_fragment_signature_by_name()(
            fragment_name
        )
        self.fragment_scope = (
            get_fragment_scope(self.rule_context, fragment_signature)
            if fragment_signature and fragment_signature.variable_definitions
            else None
        )

    def leave_fragment_definition(self, *_args: Any) -> None:
        """Called when leaving a fragment definition node.

        :meta private:
        """
        self.fragment_scope = None

    def enter_selection_set(
        self, selection_set: SelectionSetNode, _key: Any, parent: Any, *_args: Any
    ) -> None:
        """Called when entering a selection set node.

        :meta private:
        """
        # Inline fragments are flattened into their enclosing response level.
        # Their fields' own selection sets are still visited independently.
        if isinstance(parent, InlineFragmentNode):
            return
        selections = selection_set.selections
        if len(selections) <= 1 and not (
            selections and isinstance(selections[0], InlineFragmentNode)
        ):
            return
        conflicts = find_conflicts_within_selection_set(
            self.context,
            self.rule_context,
            self.context.get_parent_type(),
            selection_set,
            self.fragment_scope,
        )
        for response_name, reason, fields1, fields2 in conflicts:
            self.report_error(
                GraphQLError(
                    f"Fields '{maybe_abbreviate(response_name)}'"
                    f" conflict because {reason}."
                    " Use different aliases on the fields to fetch both"
                    " if this was intentional.",
                    fields1 + fields2,
                )
            )


class Conflict(NamedTuple):
    """A conflict with the field nodes on both sides."""

    response_name: str
    reason: str
    fields1: list[FieldNode]
    fields2: list[FieldNode]


class FieldDetails:
    """A field node and its definition in the parent-type context."""

    __slots__ = (
        "definition",
        "info",
        "is_simple_leaf",
        "name",
        "node",
        "parent_type",
        "stream_directive",
    )

    info: FieldInfo | None

    def __init__(
        self,
        parent_type: GraphQLNamedType | None,
        node: FieldNode,
        name: str,
        definition: GraphQLField | None,
        is_simple_leaf: bool,
        stream_directive: DirectiveNode | None,
    ) -> None:
        self.parent_type = parent_type
        self.node = node
        self.name = name
        self.definition = definition
        self.info = None
        self.is_simple_leaf = is_simple_leaf
        self.stream_directive = stream_directive


class FieldInfo:
    """Argument and stream metadata of a field that is compared with other fields."""

    __slots__ = (
        "arguments",
        "comparisons",
        "named_type",
        "stream_arguments",
        "stream_comparisons",
        "type_string",
    )

    def __init__(
        self,
        named_type: GraphQLNamedType | None,
        arguments: ArgumentNodes | None,
        stream_arguments: ArgumentNodes | None,
    ) -> None:
        # The source comparisons with other fields, made when they are needed first.
        self.comparisons: dict[FieldInfo, ArgumentComparison] = {}
        self.stream_comparisons: dict[FieldInfo, ArgumentComparison] = {}
        self.named_type = named_type
        self.arguments = arguments
        self.stream_arguments = stream_arguments
        self.type_string: str | None = None


class ArgumentComparison(NamedTuple):
    """The result of comparing the source arguments of a field pair."""

    same_structure: bool
    values_with_variables: Sequence[ValueInfo] = ()


# Most comparisons find no variables, so they can share the same results.
SAME_ARGUMENTS = ArgumentComparison(True)
DIFFERENT_ARGUMENTS = ArgumentComparison(False)


T = TypeVar("T")


class SelectionGroups(dict[str, list[T]]):
    """Selections of the same kind, grouped by name in the order of their occurrence.

    The groups with the same name in other selection groups are cached here by the id of
    the other selection groups, which are kept alive for the duration of the validation.
    If there is only one group here, only the fact that the cost has been charged is
    stored, since looking up the matching group again is cheaper than storing it.
    """

    __slots__ = ("overlaps",)

    overlaps: dict[int, Sequence[OverlappingGroup[T]] | None]

    def __init__(self) -> None:
        super().__init__()
        self.overlaps = {}

    def add(self, name: str, selection: T) -> None:
        """Add a selection to the group with the given name."""
        group = self.get(name)
        if group is None:
            self[name] = [selection]
        else:
            group.append(selection)


# The selections with the same name in two selection groups.
OverlappingGroup: TypeAlias = tuple[str, list[T], list[T]]


class VariableScope:
    """A fragment in the variable scope of its use.

    Equivalent spreads share a scope. The definitions identify declarations;
    object identity distinguishes scopes with different fragment arguments.
    All spreads of a fragment without parameters share the same object.
    """

    __slots__ = "definition", "variable_definitions"

    def __init__(self, signature: FragmentSignature) -> None:
        self.definition, self.variable_definitions = signature


class FragmentSpread:
    """One written spread, with the same argument representation used for a field."""

    __slots__ = "arguments", "comparisons", "info", "node", "signature"

    info: FragmentSpreadInfo | None

    def __init__(
        self,
        node: FragmentSpreadNode,
        signature: FragmentSignature,
        arguments: ArgumentNodes | None,
    ) -> None:
        self.node = node
        self.signature = signature
        self.arguments = arguments
        self.comparisons: dict[FragmentSpread, ArgumentComparison] = {}
        self.info = None


class ScopedSelections:
    """The fields and fragments of a selection set in a variable scope."""

    __slots__ = "fields", "scope", "scoped_fragments", "spreads_by_name"

    def __init__(
        self,
        scope: VariableScope | None,
        fields: SelectionGroups[FieldDetails],
        scoped_fragments: list[VariableScope],
        spreads_by_name: SelectionGroups[FragmentSpread],
    ) -> None:
        self.scope = scope
        self.fields = fields
        self.scoped_fragments = scoped_fragments
        self.spreads_by_name = spreads_by_name


class CollectFieldsResult:
    """The fields and fragment spreads collected from a selection set."""

    __slots__ = "by_scope", "grouped_field_set", "spreads", "spreads_by_name"

    grouped_field_set: SelectionGroups[FieldDetails]
    spreads: list[FragmentSpread]
    spreads_by_name: SelectionGroups[FragmentSpread]
    by_scope: dict[VariableScope | None, ScopedSelections]

    def __init__(self) -> None:
        self.grouped_field_set = SelectionGroups()
        self.spreads = []
        self.spreads_by_name = SelectionGroups()
        self.by_scope = {}


ArgumentNodes: TypeAlias = "Sequence[ArgumentNode | FragmentArgumentNode]"


class FragmentSpreadInfo:
    """The prepared source of equivalent fragment spreads."""

    __slots__ = "by_scope", "values"

    def __init__(self, values: list[ValueInfo]) -> None:
        self.values = values
        # Cache the resulting fragment scope by the arguments' enclosing scope.
        # The None key represents arguments without local references.
        self.by_scope: dict[VariableScope | None, VariableScope] = {}


class RuleContext:
    """The state of the rule that is shared during the validation of a document."""

    __slots__ = (
        "cached_collect_fields_results",
        "compared_fragment_pairs",
        "compared_selections_and_fragment_pairs",
        "fragment_spread_info_by_key",
        "is_group_of_compatible_simple_fields",
        "is_group_of_simple_spreads",
        "names",
        "remaining_complexity_budget",
        "reported_spread_pairs",
        "scope_by_fragment_name",
        "value_info_by_node",
    )

    def __init__(self) -> None:
        # Record which selection sets have been compared with which fragments in their
        # respective scopes.
        self.compared_selections_and_fragment_pairs = OrderedPairSet()
        # Record pairs of scoped fragments already compared, in either order.
        self.compared_fragment_pairs = PairSet()
        # Record pairs of written spreads that have already been reported.
        self.reported_spread_pairs = PairSet()

        # Reuse the fields and spreads collected for a selection set under a given
        # parent type. The parent type determines the field definitions.
        self.cached_collect_fields_results: dict[
            GraphQLNamedType | None,
            RefMap[SelectionSetNode, CollectFieldsResult],
        ] = {}

        # Reuse each value node's structural comparison key and the names of the
        # variables it references across argument comparisons.
        self.value_info_by_node: RefMap[ValueNode, ValueInfo] = RefMap()

        # For spreads of the same fragment, reuse the variable references and scope
        # cache when all supplied arguments match.
        self.fragment_spread_info_by_key: dict[str, FragmentSpreadInfo] = {}

        # Check each group once, even when several groups overlap it.
        self.is_group_of_compatible_simple_fields: RefMap[list[FieldDetails], bool] = (
            RefMap()
        )
        self.is_group_of_simple_spreads: RefMap[list[FragmentSpread], bool] = RefMap()

        # One scope per fragment for the definition of a fragment with parameters,
        # or for all spreads of a fragment without parameters.
        self.scope_by_fragment_name: dict[str, VariableScope] = {}

        # Use the same object for equal names, so that comparing them again and again
        # does not depend on their length.
        self.names: dict[str, str] = {}

        self.remaining_complexity_budget = get_complexity_budget()


# This rule's "collect_fields" groups fields by response name, including fields from
# inline fragments. The executor's "collect_fields" expands named fragments too. Here we
# record their spreads separately so we can check each fragment for internal conflicts
# just once.
#
# Within one selection set, there are three kinds of pairs to compare.
#
# - Two collected fields ("collect_conflicts_within").
# - A collected field and a named fragment
#   ("collect_conflicts_between_selections_and_fragment").
# - Two named fragments ("collect_conflicts_between_fragments").
#
# Each spread's arguments determine the fragment's variable scope. We also compare the
# arguments of spreads of the same fragment where they occur so we can report each
# conflicting pair.
#
# If two fields with the same response name both have selection sets, "find_conflict"
# calls "find_conflicts_between_sub_selection_sets".


def find_conflicts_within_selection_set(
    validation_context: ValidationContext,
    rule_context: RuleContext,
    parent_type: GraphQLNamedType | None,
    selection_set: SelectionSetNode,
    scope: VariableScope | None,
) -> list[Conflict]:
    """Find all conflicts within one selection set.

    This includes the conflicts found via spreading in fragments.
    """
    conflicts: list[Conflict] = []

    collect_fields_result = collect_fields(
        validation_context, rule_context, parent_type, selection_set
    )

    collect_conflicts_within(
        validation_context,
        rule_context,
        conflicts,
        collect_fields_result,
        scope,
    )

    # Prepare fragment uses only for comparisons with fields or another spread.
    spreads = collect_fields_result.spreads
    if spreads and (collect_fields_result.grouped_field_set or len(spreads) > 1):
        selections = get_scoped_selections(rule_context, collect_fields_result, scope)
        for _name, first, second in pairs_within(
            rule_context, selections.spreads_by_name, has_only_simple_spreads
        ):
            collect_spread_conflict(
                validation_context, rule_context, first, scope, second, scope
            )
        scoped_fragments = selections.scoped_fragments
        for i, fragment in enumerate(scoped_fragments, 1):
            collect_conflicts_between_selections_and_fragment(
                validation_context,
                rule_context,
                conflicts,
                False,
                selections,
                fragment,
            )
            # Each pair of fragments only needs to be compared once.
            for other_fragment in scoped_fragments[i:]:
                collect_conflicts_between_fragments(
                    validation_context,
                    rule_context,
                    conflicts,
                    False,
                    fragment,
                    other_fragment,
                )

    return conflicts


def collect_conflicts_between_selections_and_fragment(
    validation_context: ValidationContext,
    rule_context: RuleContext,
    conflicts: list[Conflict],
    are_mutually_exclusive: bool,
    selections: ScopedSelections,
    fragment: VariableScope,
) -> None:
    """Compare the original selections with those collected from this fragment.

    As we follow nested spreads, keep the original selections fixed.
    """
    # There can be more pairs of selection sets and fragments than document nodes.
    # Count attempts even when an empty collection or the pair cache skips them.
    spend_complexity_budget(rule_context, 1)

    if not selections.fields and (
        are_mutually_exclusive or not selections.spreads_by_name
    ):
        return

    compared_pairs = rule_context.compared_selections_and_fragment_pairs
    if compared_pairs.has(selections, fragment, are_mutually_exclusive):
        return
    compared_pairs.add(selections, fragment, are_mutually_exclusive)

    fragment_selections = collect_fragment_selections(
        validation_context, rule_context, fragment
    )

    # Do not compare a selection set to itself in the same variable scope.
    if selections is fragment_selections:
        return

    collect_conflicts_between(
        validation_context,
        rule_context,
        conflicts,
        are_mutually_exclusive,
        selections,
        fragment_selections,
    )

    for referenced_fragment in fragment_selections.scoped_fragments:
        collect_conflicts_between_selections_and_fragment(
            validation_context,
            rule_context,
            conflicts,
            are_mutually_exclusive,
            selections,
            referenced_fragment,
        )


def collect_conflicts_between_fragments(
    validation_context: ValidationContext,
    rule_context: RuleContext,
    conflicts: list[Conflict],
    are_mutually_exclusive: bool,
    first_fragment: VariableScope,
    second_fragment: VariableScope,
) -> None:
    """Compare the selections collected from two fragments.

    Then follow any nested spreads in either fragment.
    """
    # Count attempted fragment pairs, including identity and cache hits.
    spend_complexity_budget(rule_context, 2)

    # We already compared the arguments where these spreads occur.
    if first_fragment.definition is second_fragment.definition:
        return
    compared_fragment_pairs = rule_context.compared_fragment_pairs
    # Memoize so two fragments are not compared for conflicts more than once.
    if compared_fragment_pairs.has(
        first_fragment, second_fragment, are_mutually_exclusive
    ):
        return
    compared_fragment_pairs.add(first_fragment, second_fragment, are_mutually_exclusive)

    selections1 = collect_fragment_selections(
        validation_context, rule_context, first_fragment
    )
    selections2 = collect_fragment_selections(
        validation_context, rule_context, second_fragment
    )

    collect_conflicts_between(
        validation_context,
        rule_context,
        conflicts,
        are_mutually_exclusive,
        selections1,
        selections2,
    )

    # Follow spreads on both sides, keeping the other fragment fixed.
    for referenced_fragment2 in selections2.scoped_fragments:
        collect_conflicts_between_fragments(
            validation_context,
            rule_context,
            conflicts,
            are_mutually_exclusive,
            first_fragment,
            referenced_fragment2,
        )

    for referenced_fragment1 in selections1.scoped_fragments:
        collect_conflicts_between_fragments(
            validation_context,
            rule_context,
            conflicts,
            are_mutually_exclusive,
            referenced_fragment1,
            second_fragment,
        )


def find_conflicts_between_sub_selection_sets(
    validation_context: ValidationContext,
    rule_context: RuleContext,
    are_mutually_exclusive: bool,
    parent_type1: GraphQLNamedType | None,
    selection_set1: SelectionSetNode,
    scope1: VariableScope | None,
    parent_type2: GraphQLNamedType | None,
    selection_set2: SelectionSetNode,
    scope2: VariableScope | None,
) -> list[Conflict]:
    """Find conflicts between the selection sets of two overlapping fields.

    The visitor checks for conflicts within each selection set::

        user { name ...A }  # Compare name with fields in A.
        user { name ...B }  # Compare name with fields in B.

    To merge the two selections of user, this function checks for conflicts between
    the sets. Each comparison takes one side from each set::

        First set     Second set
        name          name
        name          fields in B
        fields in A   name
        fields in A   fields in B
    """
    conflicts: list[Conflict] = []

    collect_fields_result1 = collect_fields(
        validation_context, rule_context, parent_type1, selection_set1
    )
    selections1 = get_scoped_selections(rule_context, collect_fields_result1, scope1)
    collect_fields_result2 = collect_fields(
        validation_context, rule_context, parent_type2, selection_set2
    )
    selections2 = get_scoped_selections(rule_context, collect_fields_result2, scope2)

    # Compare the selections collected from the two sets.
    collect_conflicts_between(
        validation_context,
        rule_context,
        conflicts,
        are_mutually_exclusive,
        selections1,
        selections2,
    )

    # Compare the first set's selections with the second set's named fragments.
    for fragment2 in selections2.scoped_fragments:
        collect_conflicts_between_selections_and_fragment(
            validation_context,
            rule_context,
            conflicts,
            are_mutually_exclusive,
            selections1,
            fragment2,
        )

    # Compare the second set's selections with the first set's named fragments.
    for fragment1 in selections1.scoped_fragments:
        collect_conflicts_between_selections_and_fragment(
            validation_context,
            rule_context,
            conflicts,
            are_mutually_exclusive,
            selections2,
            fragment1,
        )

    # Compare the named fragments from one set with those from the other.
    for fragment1 in selections1.scoped_fragments:
        for fragment2 in selections2.scoped_fragments:
            collect_conflicts_between_fragments(
                validation_context,
                rule_context,
                conflicts,
                are_mutually_exclusive,
                fragment1,
                fragment2,
            )

    return conflicts


def collect_conflicts_within(
    validation_context: ValidationContext,
    rule_context: RuleContext,
    conflicts: list[Conflict],
    collect_fields_result: CollectFieldsResult,
    scope: VariableScope | None,
) -> None:
    """Compare each pair of fields with the same response name once."""
    for response_name, field1, field2 in pairs_within(
        rule_context,
        collect_fields_result.grouped_field_set,
        has_only_compatible_simple_fields,
    ):
        conflict = find_conflict(
            validation_context,
            rule_context,
            False,
            response_name,
            field1,
            scope,
            field2,
            scope,
        )
        if conflict:
            conflicts.append(conflict)


def pairs_within(
    rule_context: RuleContext,
    groups: SelectionGroups[T],
    can_skip_group: Callable[[RuleContext, list[T]], bool],
) -> Iterator[tuple[str, T, T]]:
    """Iterate over each pair of selections with the same name once.

    This is a generator instead of a function with a callback, because it adds no frames
    to the call stack while the pairs are checked.
    """
    for name, selections in groups.items():
        if len(selections) < 2 or can_skip_group(rule_context, selections):
            continue
        for i, first in enumerate(selections, 1):
            for second in selections[i:]:
                yield name, first, second


def collect_conflicts_between(
    validation_context: ValidationContext,
    rule_context: RuleContext,
    conflicts: list[Conflict],
    parent_fields_are_mutually_exclusive: bool,
    first: ScopedSelections,
    second: ScopedSelections,
) -> None:
    """Compare the fields of two collections.

    For each response name present in both collections, compare each field in the first
    collection with every matching field in the second. Also compare spreads of the
    same fragment unless the parent fields are mutually exclusive.
    """
    # These loops are written out for fields and spreads, since a generator would cost
    # time and callback functions would add frames to the call stack for every level of
    # nested fields.
    scope1 = first.scope
    scope2 = second.scope
    if first.fields and second.fields:
        for response_name, fields1, fields2 in get_overlapping_groups(
            rule_context, first.fields, second.fields
        ):
            if have_only_compatible_simple_fields(rule_context, fields1, fields2):
                # The same overlap can be visited in multiple scopes.
                spend_complexity_budget(rule_context, 1)
                continue
            for field1 in fields1:
                for field2 in fields2:
                    conflict = find_conflict(
                        validation_context,
                        rule_context,
                        parent_fields_are_mutually_exclusive,
                        response_name,
                        field1,
                        scope1,
                        field2,
                        scope2,
                    )
                    if conflict:
                        conflicts.append(conflict)

    if (
        not parent_fields_are_mutually_exclusive
        and first.spreads_by_name
        and second.spreads_by_name
    ):
        for _name, spreads1, spreads2 in get_overlapping_groups(
            rule_context, first.spreads_by_name, second.spreads_by_name
        ):
            if have_only_simple_spreads(rule_context, spreads1, spreads2):
                spend_complexity_budget(rule_context, 1)
                continue
            for spread1 in spreads1:
                for spread2 in spreads2:
                    collect_spread_conflict(
                        validation_context,
                        rule_context,
                        spread1,
                        scope1,
                        spread2,
                        scope2,
                    )


def get_overlapping_groups(
    rule_context: RuleContext, first: SelectionGroups[T], second: SelectionGroups[T]
) -> Sequence[OverlappingGroup[T]]:
    """Get the groups of selections that have the same name.

    The groups belong to this validation. Matching their names is charged only once, so
    different scopes can reuse them while comparing their own arguments.
    """
    cache = first.overlaps
    key = id(second)
    if len(first) == 1:
        if key not in cache:
            spend_complexity_budget(rule_context, 1)
            cache[key] = None
        ((name, selections),) = first.items()
        other = second.get(name)
        return () if other is None else ((name, selections, other),)
    cached = cache.get(key)
    if cached is not None:
        return cached
    overlaps: list[OverlappingGroup[T]] = []
    for name, selections in first.items():
        spend_complexity_budget(rule_context, 1)
        other = second.get(name)
        if other is not None:
            overlaps.append((name, selections, other))
    cache[key] = overlaps
    return overlaps


def has_only_simple_spreads(
    rule_context: RuleContext, spreads: list[FragmentSpread]
) -> bool:
    """Check whether all spreads in a group omit arguments.

    Such spreads cannot disagree on their arguments.
    """
    is_group_of_simple_spreads = rule_context.is_group_of_simple_spreads
    result = is_group_of_simple_spreads.get(spreads)
    if result is None:
        result = is_group_of_simple_spreads[spreads] = all(
            spread.arguments is None for spread in spreads
        )
    return result


def have_only_simple_spreads(
    rule_context: RuleContext,
    first: list[FragmentSpread],
    second: list[FragmentSpread],
) -> bool:
    """Check whether all spreads in two groups omit arguments."""
    return has_only_simple_spreads(rule_context, first) and has_only_simple_spreads(
        rule_context, second
    )


def collect_spread_conflict(
    validation_context: ValidationContext,
    rule_context: RuleContext,
    first: FragmentSpread,
    first_scope: VariableScope | None,
    second: FragmentSpread,
    second_scope: VariableScope | None,
) -> None:
    """Report an error if two spreads of the same fragment have different arguments."""
    spend_complexity_budget(rule_context, 1)
    comparison = compare_spread_arguments(rule_context, first, second)
    if not same_arguments(rule_context, comparison, first_scope, second_scope):
        reason = (
            "reference variables from different scopes"
            if comparison.same_structure
            else "have different fragment arguments"
        )
        report_spread_conflict(
            validation_context, rule_context, first.node, second.node, reason
        )


def compare_spread_arguments(
    rule_context: RuleContext, first: FragmentSpread, second: FragmentSpread
) -> ArgumentComparison:
    """Compare the arguments of two written spreads.

    Reuse the structural comparison when the same two spread calls are visited in the
    same order under different caller scopes.
    """
    comparison = first.comparisons.get(second)
    if comparison is None:
        comparison = first.comparisons[second] = compare_arguments(
            rule_context, first.arguments, second.arguments
        )
    return comparison


def report_spread_conflict(
    validation_context: ValidationContext,
    rule_context: RuleContext,
    node1: FragmentSpreadNode,
    node2: FragmentSpreadNode,
    reason: str,
) -> None:
    # Different caller scopes can lead to the same two written spreads.
    reported = rule_context.reported_spread_pairs
    if reported.has(node1, node2):
        return
    reported.add(node1, node2)

    description1 = get_fragment_spread_description(rule_context, node1)
    description2 = get_fragment_spread_description(rule_context, node2)
    validation_context.report_error(
        GraphQLError(
            f"Spreads '{maybe_abbreviate(node1.name.value)}'"
            f" conflict because {description1} and {description2} {reason}.",
            [node1, node2],
        )
    )


def are_compatible_simple_fields(
    rule_context: RuleContext, first: FieldDetails, second: FieldDetails
) -> bool:
    """Check whether two fields can be merged without comparing anything else."""
    if (
        not first.is_simple_leaf
        or not second.is_simple_leaf
        or first.name != second.name
    ):
        return False
    type1 = first.definition.type if first.definition else None
    type2 = second.definition.type if second.definition else None
    if type1 is None or type2 is None:
        return type1 is type2
    return not do_types_conflict(rule_context, type1, type2)


def has_only_compatible_simple_fields(
    rule_context: RuleContext, fields: list[FieldDetails]
) -> bool:
    """Check whether all fields in a group are simple and can be merged."""
    is_group_of_compatible_fields = rule_context.is_group_of_compatible_simple_fields
    result = is_group_of_compatible_fields.get(fields)
    if result is None:
        first = fields[0]
        result = is_group_of_compatible_fields[fields] = all(
            are_compatible_simple_fields(rule_context, first, field) for field in fields
        )
    return result


def have_only_compatible_simple_fields(
    rule_context: RuleContext, first: list[FieldDetails], second: list[FieldDetails]
) -> bool:
    """Check whether all fields in two groups are simple and can be merged."""
    return (
        are_compatible_simple_fields(rule_context, first[0], second[0])
        and (len(first) == 1 or has_only_compatible_simple_fields(rule_context, first))
        and (
            len(second) == 1 or has_only_compatible_simple_fields(rule_context, second)
        )
    )


def find_conflict(
    validation_context: ValidationContext,
    rule_context: RuleContext,
    parent_fields_are_mutually_exclusive: bool,
    response_name: str,
    field_details1: FieldDetails,
    scope1: VariableScope | None,
    field_details2: FieldDetails,
    scope2: VariableScope | None,
) -> Conflict | None:
    """Find conflict.

    Determines if there is a conflict between two particular fields, including comparing
    their sub-fields.
    """
    parent_type1 = field_details1.parent_type
    node1 = field_details1.node
    def1 = field_details1.definition
    stream_directive1 = field_details1.stream_directive
    parent_type2 = field_details2.parent_type
    node2 = field_details2.node
    def2 = field_details2.definition
    stream_directive2 = field_details2.stream_directive

    # If it is known that two fields could not possibly apply at the same time, due to
    # the parent types, then it is safe to permit them to diverge in aliased field or
    # arguments used as they will not present any ambiguity by differing. It is known
    # that two parent types could never overlap if they are different Object types.
    # Interface or Union types might overlap - if not in the current state of the
    # schema, then perhaps in some future version, thus may not safely diverge.
    are_mutually_exclusive = parent_fields_are_mutually_exclusive or (
        parent_type1 != parent_type2
        and is_object_type(parent_type1)
        and is_object_type(parent_type2)
    )

    # The return type for each field.
    type1: GraphQLOutputType | None = def1.type if def1 else None
    type2: GraphQLOutputType | None = def2.type if def2 else None

    # Count attempted field pairs, including pairs skipped by type exclusivity.
    spend_complexity_budget(rule_context, 2)

    if are_compatible_simple_fields(rule_context, field_details1, field_details2):
        return None
    field_info1 = get_field_info(field_details1)
    field_info2 = get_field_info(field_details2)

    if not are_mutually_exclusive:
        # Two aliases must refer to the same field.
        name1 = field_details1.name
        name2 = field_details2.name
        if name1 != name2:
            return Conflict(
                response_name,
                f"'{maybe_abbreviate(name1)}' and '{maybe_abbreviate(name2)}'"
                " are different fields",
                [node1],
                [node2],
            )

        # Two field calls must have the same arguments.
        # If both have none, there is nothing to compare or to remember.
        arguments1 = field_info1.arguments
        arguments2 = field_info2.arguments
        if arguments1 is not None or arguments2 is not None:
            compared_arguments = field_info1.comparisons.get(field_info2)
            if compared_arguments is None:
                compared_arguments = field_info1.comparisons[field_info2] = (
                    compare_arguments(rule_context, arguments1, arguments2)
                )
            if not same_arguments(rule_context, compared_arguments, scope1, scope2):
                reason = "they have differing arguments"
                if compared_arguments.same_structure:
                    reason = (
                        "their arguments use a variable from spreads of"
                        f" '{maybe_abbreviate(scope1.definition.name.value)}'"
                        " with different fragment arguments"
                        if scope1 and scope2 and scope1.definition is scope2.definition
                        else "their arguments reference variables from different scopes"
                    )
                return Conflict(response_name, reason, [node1], [node2])

    if stream_directive1 or stream_directive2:
        reason = "they have overlapping stream directives"
        if stream_directive1 and stream_directive2:
            compared_arguments = field_info1.stream_comparisons.get(field_info2)
            if compared_arguments is None:
                compared_arguments = field_info1.stream_comparisons[field_info2] = (
                    compare_arguments(
                        rule_context,
                        field_info1.stream_arguments,
                        field_info2.stream_arguments,
                    )
                )
            if same_arguments(rule_context, compared_arguments, scope1, scope2):
                # This was allowed in previous alpha versions of GraphQL.js.
                reason += (
                    ". See https://github.com/graphql/defer-stream-wg/discussions/100"
                )
        return Conflict(response_name, reason, [node1], [node2])

    if type1 and type2 and do_types_conflict(rule_context, type1, type2):
        type1_string = field_info1.type_string = field_info1.type_string or str(type1)
        type2_string = field_info2.type_string = field_info2.type_string or str(type2)
        return Conflict(
            response_name,
            f"they return conflicting types '{type1_string}' and '{type2_string}'",
            [node1],
            [node2],
        )

    # Collect and compare sub-fields. If the parent fields are mutually exclusive,
    # then their sub-fields are also mutually exclusive.
    selection_set1 = node1.selection_set
    selection_set2 = node2.selection_set
    if selection_set1 and selection_set2:
        conflicts = find_conflicts_between_sub_selection_sets(
            validation_context,
            rule_context,
            are_mutually_exclusive,
            field_info1.named_type,
            selection_set1,
            scope1,
            field_info2.named_type,
            selection_set2,
            scope2,
        )
        return subfield_conflicts(conflicts, response_name, node1, node2)

    return None  # no conflict


def get_field_info(field_details: FieldDetails) -> FieldInfo:
    """Prepare field and directive arguments only when a field overlaps."""
    info = field_details.info
    if info is None:
        definition = field_details.definition
        stream_directive = field_details.stream_directive
        info = field_details.info = FieldInfo(
            get_named_type(definition.type if definition else None),
            get_sorted_arguments(field_details.node.arguments),
            get_sorted_arguments(stream_directive.arguments)
            if stream_directive
            else None,
        )
    return info


get_name = attrgetter("name.value")


def get_sorted_arguments(args: ArgumentNodes | None) -> ArgumentNodes | None:
    """Sort arguments by name.

    Keep repeated arguments in source order so each occurrence is compared.
    """
    if not args:
        return None
    return args if len(args) == 1 else sorted(args, key=get_name)


def compare_arguments(
    rule_context: RuleContext,
    args1: ArgumentNodes | None,
    args2: ArgumentNodes | None,
) -> ArgumentComparison:
    """Compare argument names and source values.

    Retain only values containing variables, whose meaning can differ between fragment
    scopes.
    """
    if args1 is None:
        return SAME_ARGUMENTS if args2 is None else DIFFERENT_ARGUMENTS
    if args2 is None or len(args1) != len(args2):
        return DIFFERENT_ARGUMENTS
    values_with_variables: list[ValueInfo] = []
    for arg1, arg2 in zip(args1, args2, strict=True):
        # A prepared argument list can participate in many selection-pair comparisons.
        spend_complexity_budget(rule_context, 1)
        if arg1.name.value != arg2.name.value:
            return DIFFERENT_ARGUMENTS
        value_info1 = get_value_info(rule_context, arg1.value)
        if (
            value_info1.comparison_key
            != get_value_info(rule_context, arg2.value).comparison_key
        ):
            return DIFFERENT_ARGUMENTS
        if value_info1.variables:
            values_with_variables.append(value_info1)
    if values_with_variables:
        return ArgumentComparison(True, values_with_variables)
    return SAME_ARGUMENTS


def same_arguments(
    rule_context: RuleContext,
    comparison: ArgumentComparison,
    scope1: VariableScope | None,
    scope2: VariableScope | None,
) -> bool:
    if not comparison.same_structure:
        return False
    # Equal expressions refer to the same variables within a scope. Across scopes,
    # they agree only when every reference is an operation variable.
    if scope1 is not scope2:
        for value in comparison.values_with_variables:
            # Different scope pairs can revisit the same prepared values.
            spend_complexity_budget(rule_context, 1)
            if uses_local_variables(
                rule_context, value, scope1
            ) or uses_local_variables(rule_context, value, scope2):
                return False
    return True


class ValueInfo:
    """The comparison key and the variable names of a value node."""

    __slots__ = "comparison_key", "scope_dependencies", "variables"

    scope_dependencies: RefMap[FragmentDefinitionNode, bool] | None

    def __init__(self, comparison_key: str, variables: list[str]) -> None:
        self.comparison_key = comparison_key
        self.variables = variables
        self.scope_dependencies = None


def uses_local_variables(
    rule_context: RuleContext, value: ValueInfo, scope: VariableScope | None
) -> bool:
    if scope is None:
        return False
    # Declaration membership does not depend on the fragment arguments.
    dependencies = value.scope_dependencies
    if dependencies is None:
        dependencies = value.scope_dependencies = RefMap()
    cached = dependencies.get(scope.definition)
    if cached is not None:
        return cached
    variable_definitions = scope.variable_definitions
    depends_on_scope = False
    for variable in value.variables:
        # A source value can be checked in several declaration contexts.
        spend_complexity_budget(rule_context, 1)
        if variable in variable_definitions:
            depends_on_scope = True
            break
    dependencies[scope.definition] = depends_on_scope
    return depends_on_scope


def get_value_info(rule_context: RuleContext, value: ValueNode) -> ValueInfo:
    """Keep variable names in the representation and compare their scopes separately."""
    cached = rule_context.value_info_by_node.get(value)
    if cached is not None:
        return cached
    variables: list[str] = []
    comparison_key = json.dumps(
        get_value_structure(value, variables),
        separators=(",", ":"),
        ensure_ascii=False,
    )
    value_info = ValueInfo(comparison_key, variables)
    rule_context.value_info_by_node[value] = value_info
    return value_info


VALUE_KIND_NAMES: dict[type[ValueNode], str] = {
    BooleanValueNode: "BooleanValue",
    EnumValueNode: "EnumValue",
    FloatValueNode: "FloatValue",
    IntValueNode: "IntValue",
}


def get_value_structure(node: ValueNode, variables: list[str]) -> list[Any]:
    """Get a structure of nested lists that serializes like in GraphQL.js.

    The kind names are the ones of GraphQL.js, and object fields are ordered by name.
    The names of the variables are added to the given list.
    """
    if isinstance(node, VariableNode):
        variables.append(node.name.value)
        return ["Variable", node.name.value]
    if isinstance(node, ObjectValueNode):
        fields = sorted(node.fields, key=get_name)
        return [
            "ObjectValue",
            [
                [field.name.value, get_value_structure(field.value, variables)]
                for field in fields
            ],
        ]
    if isinstance(node, ListValueNode):
        return [
            "ListValue",
            [get_value_structure(value, variables) for value in node.values],
        ]
    if isinstance(node, StringValueNode):
        return ["StringValue", node.value, node.block is True]
    if isinstance(node, NullValueNode):
        return ["NullValue", None]
    return [VALUE_KIND_NAMES[type(node)], node.value]  # type: ignore


def do_types_conflict(
    rule_context: RuleContext, type1: GraphQLOutputType, type2: GraphQLOutputType
) -> bool:
    """Check whether two types conflict

    Two types conflict if both types could not apply to a value simultaneously.
    Composite types are ignored as their individual field types will be compared later
    recursively. However List and Non-Null types must match.
    """
    if type1 is type2:
        return False
    spend_complexity_budget(rule_context, 1)
    if is_list_type(type1):
        return (
            do_types_conflict(rule_context, type1.of_type, type2.of_type)
            if is_list_type(type2)
            else True
        )
    if is_list_type(type2):
        return True
    if is_non_null_type(type1):
        return (
            do_types_conflict(rule_context, type1.of_type, type2.of_type)
            if is_non_null_type(type2)
            else True
        )
    if is_non_null_type(type2):
        return True
    if is_leaf_type(type1) or is_leaf_type(type2):
        return type1 is not type2
    return False


def collect_fields(
    validation_context: ValidationContext,
    rule_context: RuleContext,
    parent_type: GraphQLNamedType | None,
    selection_set: SelectionSetNode,
) -> CollectFieldsResult:
    """Get fields and referenced fragment spreads

    Given a selection set, return the collection of fields (a mapping of response name
    to field nodes and definitions) as well as a list of fragment spreads referenced
    via fragment spreads. Share source fields across scopes; only resolving spreads
    depends on the scope.
    """
    cached_collect_fields_results = rule_context.cached_collect_fields_results
    # A programmatically built document can share a selection-set object between
    # different parent types; their field definitions must not share a cache entry.
    # Selection sets are compared by identity, because AST nodes are compared by value
    # and equal selection sets can occur in different fragments of one document.
    by_selection_set = cached_collect_fields_results.get(parent_type)
    if by_selection_set is None:
        by_selection_set = cached_collect_fields_results[parent_type] = RefMap()
    collect_fields_result = by_selection_set.get(selection_set)
    if collect_fields_result is None:
        collect_fields_result = CollectFieldsResult()
        collect_fields_impl(
            validation_context,
            rule_context,
            parent_type,
            selection_set,
            collect_fields_result,
        )
        by_selection_set[selection_set] = collect_fields_result
    return collect_fields_result


def collect_fragment_selections(
    validation_context: ValidationContext,
    rule_context: RuleContext,
    scoped_fragment: VariableScope,
) -> ScopedSelections:
    """Get the selections of a fragment in its variable scope."""
    fragment = scoped_fragment.definition
    fragment_type = type_from_ast(validation_context.schema, fragment.type_condition)
    fields = collect_fields(
        validation_context, rule_context, fragment_type, fragment.selection_set
    )
    return get_scoped_selections(
        rule_context,
        fields,
        scoped_fragment if scoped_fragment.variable_definitions else None,
    )


def collect_fields_impl(
    validation_context: ValidationContext,
    rule_context: RuleContext,
    parent_type: GraphQLNamedType | None,
    selection_set: SelectionSetNode,
    result: CollectFieldsResult,
) -> None:
    names = rule_context.names
    for selection in selection_set.selections:
        if isinstance(selection, FieldNode):
            field_name = selection.name.value
            field_name = names.setdefault(field_name, field_name)
            field_def = (
                validation_context.schema.get_field(parent_type, field_name)
                if is_composite_type(parent_type)
                else None
            )
            response_name = field_name
            if selection.alias:
                response_name = selection.alias.value
                response_name = names.setdefault(response_name, response_name)
            directives = selection.directives
            stream_directive = (
                next(
                    (
                        directive
                        for directive in directives
                        if directive.name.value == "stream"
                    ),
                    None,
                )
                if directives
                else None
            )
            result.grouped_field_set.add(
                response_name,
                FieldDetails(
                    parent_type,
                    selection,
                    field_name,
                    field_def,
                    not selection.arguments
                    and not selection.selection_set
                    and stream_directive is None,
                    stream_directive,
                ),
            )
        elif isinstance(selection, FragmentSpreadNode):
            # Leave cycles with fragment arguments to NoFragmentCyclesRule.
            if (
                selection.arguments
                and selection in get_fragment_graph(validation_context).closing_spreads
            ):
                continue
            name = selection.name.value
            name = names.setdefault(name, name)
            signature = validation_context.get_fragment_signature_by_name()(name)
            if signature:
                spread = FragmentSpread(
                    selection, signature, get_sorted_arguments(selection.arguments)
                )
                result.spreads.append(spread)
                result.spreads_by_name.add(name, spread)
        elif isinstance(selection, InlineFragmentNode):  # pragma: no branch
            type_condition = selection.type_condition
            inline_fragment_type = (
                type_from_ast(validation_context.schema, type_condition)
                if type_condition
                else parent_type
            )
            collect_fields_impl(
                validation_context,
                rule_context,
                inline_fragment_type,
                selection.selection_set,
                result,
            )


def get_scoped_selections(
    rule_context: RuleContext,
    collect_fields_result: CollectFieldsResult,
    scope: VariableScope | None,
) -> ScopedSelections:
    """Resolve the spreads of a source collection in the enclosing variable scope."""
    by_scope = collect_fields_result.by_scope
    cached = by_scope.get(scope)
    if cached is not None:
        return cached

    # The order in which the fragments are encountered first is preserved.
    distinct_fragments: dict[VariableScope, None] = {}
    for spread in collect_fields_result.spreads:
        # New enclosing scopes can repeat spread resolution, including cache hits.
        spend_complexity_budget(rule_context, 1)
        distinct_fragments[get_scoped_fragment(rule_context, spread, scope)] = None
    result = ScopedSelections(
        scope,
        collect_fields_result.grouped_field_set,
        list(distinct_fragments),
        collect_fields_result.spreads_by_name,
    )
    by_scope[scope] = result
    return result


def get_scoped_fragment(
    rule_context: RuleContext, spread: FragmentSpread, scope: VariableScope | None
) -> VariableScope:
    """Resolve the fragment of a spread in the enclosing variable scope."""
    signature = spread.signature
    # All spreads of a fragment without parameters share one scope.
    if not signature.variable_definitions:
        return get_fragment_scope(rule_context, signature)
    fragment_spread_info = spread.info
    if fragment_spread_info is None:
        parts: list[str] = []
        values: list[ValueInfo] = []
        if spread.arguments is not None:
            for arg in spread.arguments:
                argument = get_value_info(rule_context, arg.value)
                parts += (arg.name.value, argument.comparison_key)
                if argument.variables:
                    values.append(argument)
        fragment_spread_info_key = json.dumps(
            [spread.node.name.value, parts],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        fragment_spread_info = rule_context.fragment_spread_info_by_key.get(
            fragment_spread_info_key
        )
        if fragment_spread_info is None:
            fragment_spread_info = FragmentSpreadInfo(values)
            rule_context.fragment_spread_info_by_key[fragment_spread_info_key] = (
                fragment_spread_info
            )
        spread.info = fragment_spread_info

    # The source key fixes the variable names. Any local reference identifies
    # the enclosing scope; otherwise all references are operation variables.
    variable_scope = None
    for value in fragment_spread_info.values:
        # Enclosing scopes can revisit these prepared argument values.
        spend_complexity_budget(rule_context, 1)
        if uses_local_variables(rule_context, value, scope):
            variable_scope = scope
            break
    by_scope = fragment_spread_info.by_scope
    fragment_scope = by_scope.get(variable_scope)
    if fragment_scope is None:
        fragment_scope = by_scope[variable_scope] = VariableScope(signature)
    return fragment_scope


def get_fragment_scope(
    rule_context: RuleContext, signature: FragmentSignature
) -> VariableScope:
    """Get the scope of a fragment that does not depend on a particular spread."""
    scopes = rule_context.scope_by_fragment_name
    fragment_name = signature.definition.name.value
    scope = scopes.get(fragment_name)
    if scope is None:
        scope = scopes[fragment_name] = VariableScope(signature)
    return scope


def get_fragment_spread_description(
    rule_context: RuleContext, node: FragmentSpreadNode
) -> str:
    """Print the fragment spread without its directives and the leading dots."""
    name = maybe_abbreviate(node.name.value)
    # Use the cached representation's length to print only small arguments.
    size = 1
    for argument in node.arguments or ():
        size += (
            2
            + len(argument.name.value)
            + len(get_value_info(rule_context, argument.value).comparison_key)
        )
        if size > MAX_FRAGMENT_ARGUMENT_SIZE:
            return name + "(...)"
    return print_ast(
        FragmentSpreadNode(name=NameNode(value=name), arguments=node.arguments)
    )[3:]


def subfield_conflicts(
    conflicts: list[Conflict], response_name: str, node1: FieldNode, node2: FieldNode
) -> Conflict | None:
    """Check whether there are conflicts between sub-fields.

    Given a series of Conflicts which occurred between two sub-fields, generate a single
    Conflict.
    """
    if conflicts:
        # Abbreviate while combining child reasons, not after expanding a whole
        # tree of conflicts.
        message = ""
        for name, reason, _fields1, _fields2 in conflicts:
            message += (
                f"{' and ' if message else ''}"
                f"subfields '{maybe_abbreviate(name)}' conflict because {reason}"
            )
            if len(message) > MAX_CONFLICT_DETAIL_LENGTH:
                break
        return Conflict(
            response_name,
            maybe_abbreviate(message),
            collect_conflict_nodes(node1, [conflict.fields1 for conflict in conflicts]),
            collect_conflict_nodes(node2, [conflict.fields2 for conflict in conflicts]),
        )
    return None  # no conflict


def collect_conflict_nodes(
    node: FieldNode, conflict_fields: list[list[FieldNode]]
) -> list[FieldNode]:
    nodes = [node]
    for fields in conflict_fields:
        remaining = MAX_CONFLICT_NODES - len(nodes)
        # Locations start with the enclosing field. Take from the end so that
        # truncation favors the deeper fields involved in the conflict.
        nodes += fields[-remaining:]
        if len(nodes) == MAX_CONFLICT_NODES:
            break
    return nodes


def get_complexity_budget() -> int:
    """Get the initial complexity budget for the validation of a document."""
    if MAX_FIELD_COMPARISONS != 250_000:
        warnings.warn(
            "MAX_FIELD_COMPARISONS is deprecated, use MAX_COMPLEXITY_BUDGET instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return 2 * MAX_FIELD_COMPARISONS
    return MAX_COMPLEXITY_BUDGET


def spend_complexity_budget(rule_context: RuleContext, cost: int) -> None:
    rule_context.remaining_complexity_budget -= cost
    if rule_context.remaining_complexity_budget < 0:
        from ..validate import ValidationAbortedError

        msg = "Validation aborted."
        raise ValidationAbortedError(msg)


def maybe_abbreviate(text: str) -> str:
    return (
        text[:MAX_CONFLICT_DETAIL_LENGTH] + "..."
        if len(text) > MAX_CONFLICT_DETAIL_LENGTH
        else text
    )


class OrderedPairSet:
    """Ordered pair set

    A way to keep track of pairs of things where the ordering of the pair matters.

    Provides a third argument for has/add to allow flagging the pair as weakly or
    strongly present within the collection.

    The elements are matched by object identity (their ``id``), because AST nodes are
    compared by value. They are kept alive for the duration of the validation.
    """

    __slots__ = ("_data",)

    _data: dict[int, dict[int, bool]]

    def __init__(self) -> None:
        self._data = {}

    def has(self, a: object, b: object, weakly_present: bool) -> bool:
        map_ = self._data.get(id(a))
        if map_ is None:
            return False
        result = map_.get(id(b))
        if result is None:
            return False

        return True if weakly_present else weakly_present == result

    def add(self, a: object, b: object, weakly_present: bool) -> None:
        map_ = self._data.get(id(a))
        if map_ is None:
            self._data[id(a)] = {id(b): weakly_present}
        else:
            map_[id(b)] = weakly_present


class PairSet:
    """Pair set

    A way to keep track of pairs of things when the ordering of the pair doesn't matter.
    """

    __slots__ = ("_ordered_pair_set",)

    def __init__(self) -> None:
        self._ordered_pair_set = OrderedPairSet()

    def has(self, a: object, b: object, weakly_present: bool = False) -> bool:
        # weakly_present being False is a superset of being True, hence if we want to
        # know if this PairSet "has" these two with no exclusivity, we have to ensure
        # it was added as such.
        return self._ordered_pair_set.has(
            a, b, weakly_present
        ) or self._ordered_pair_set.has(b, a, weakly_present)

    def add(self, a: object, b: object, weakly_present: bool = False) -> None:
        self._ordered_pair_set.add(a, b, weakly_present)
