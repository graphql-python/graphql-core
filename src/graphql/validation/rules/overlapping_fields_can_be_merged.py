"""Overlapping fields can be merged rule"""

import json
import warnings
from itertools import combinations, product
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
    cast,
)

from ...error import GraphQLError
from ...language import (
    ArgumentNode,
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    InlineFragmentNode,
    ListValueNode,
    Node,
    ObjectValueNode,
    SelectionSetNode,
    StringValueNode,
    ValueNode,
    VariableNode,
)
from ...type import (
    GraphQLField,
    GraphQLList,
    GraphQLNamedType,
    GraphQLNonNull,
    GraphQLOutputType,
    get_named_type,
    is_interface_type,
    is_leaf_type,
    is_list_type,
    is_non_null_type,
    is_object_type,
)
from ...utilities import type_from_ast
from . import ValidationContext, ValidationRule

__all__ = [
    "MAX_COMPLEXITY_BUDGET",
    "MAX_FIELD_COMPARISONS",
    "OverlappingFieldsCanBeMergedRule",
]

# Meter work that can grow through repeated comparisons. Once the budget is exhausted,
# the whole validation is aborted with an error. Collecting a selection set's fields is
# cached and is not charged. The default is high enough that any realistic query stays
# far below it; it can be raised or lowered by assigning to this module attribute, which
# is read when the validation of the rule starts.
MAX_COMPLEXITY_BUDGET = 500_000

# Deprecated, use MAX_COMPLEXITY_BUDGET instead. If this is changed, the budget is two
# times its value, because a comparison of two fields costs two units of the budget.
MAX_FIELD_COMPARISONS = 250_000

# Keep diagnostic detail bounded independently of document size.
MAX_CONFLICT_DETAIL_LENGTH = 1000
MAX_CONFLICT_NODES = 20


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

    def __init__(self, context: ValidationContext):
        super().__init__(context)
        self.rule_context = RuleContext()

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
    fields1: List[FieldNode]
    fields2: List[FieldNode]


class FieldDetails:
    """A field node and its definition in the parent-type context."""

    __slots__ = "definition", "info", "is_simple_leaf", "node", "parent_type"

    info: Optional["FieldInfo"]

    def __init__(
        self,
        parent_type: Optional[GraphQLNamedType],
        node: FieldNode,
        definition: Optional[GraphQLField],
        is_simple_leaf: bool,
    ) -> None:
        self.parent_type = parent_type
        self.node = node
        self.definition = definition
        self.info = None
        self.is_simple_leaf = is_simple_leaf


ArgumentNodes = Sequence[ArgumentNode]


class FieldInfo:
    """Argument data of a field that is compared with other fields."""

    __slots__ = "arguments", "comparisons", "named_type", "type_string"

    def __init__(
        self, named_type: Optional[GraphQLNamedType], arguments: Optional[ArgumentNodes]
    ) -> None:
        self.named_type = named_type
        # An empty reason means the field names and arguments match.
        self.comparisons: Dict[FieldInfo, str] = {}
        self.arguments = arguments
        self.type_string: Optional[str] = None


FieldDetailsList = List[FieldDetails]
GroupedFieldSet = Dict[str, FieldDetailsList]


class OverlappingGroup(NamedTuple):
    """The fields of two collections that have the same response name."""

    name: str
    first: FieldDetailsList
    second: FieldDetailsList


class CollectFieldsResult:
    """The fields and fragment definitions collected from a selection set."""

    __slots__ = (
        "compared_fragments",
        "fragments",
        "grouped_field_set",
        "overlapping_fields",
    )

    # Keyed by the ids of the fragment definitions, because AST nodes are compared by
    # value and the document keeps them alive.
    compared_fragments: Optional[Dict[int, bool]]
    overlapping_fields: Optional[Dict["CollectFieldsResult", List[OverlappingGroup]]]

    def __init__(
        self,
        grouped_field_set: GroupedFieldSet,
        fragments: List[FragmentDefinitionNode],
    ) -> None:
        self.grouped_field_set = grouped_field_set
        self.fragments = fragments
        self.compared_fragments = None
        self.overlapping_fields = None


class RuleContext:
    """The state of the rule that is shared during the validation of a document."""

    __slots__ = (
        "cached_collect_fields_results",
        "compared_fragment_pairs",
        "only_compatible_simple_fields",
        "remaining_complexity_budget",
        "stringified_values",
    )

    def __init__(self) -> None:
        # Reuse comparisons between fragment definitions in either order.
        self.compared_fragment_pairs = PairSet()

        # Reuse the fields and fragment definitions collected for a selection set under
        # a given parent type. The parent type determines the field definitions.
        # Keyed by parent type and by the id of the selection set node, because AST
        # nodes are compared by value and the document keeps them alive.
        self.cached_collect_fields_results: Dict[
            Optional[GraphQLNamedType], Dict[int, CollectFieldsResult]
        ] = {}

        # The comparison keys of value nodes, by the id of the node, because AST nodes
        # are compared by value and the document keeps them alive.
        self.stringified_values: Dict[int, str] = {}

        # Whether groups contain only simple fields that can be merged, by the id of the
        # group. Each group is checked once, even when several groups overlap it. The
        # groups are kept alive by the cached results above.
        self.only_compatible_simple_fields: Dict[int, bool] = {}

        self.remaining_complexity_budget = get_complexity_budget()


# Algorithm:
#
# Conflicts occur when two fields exist in a query which will produce the same
# response name, but represent differing values, thus creating a conflict.
# The algorithm below finds all conflicts via making a series of comparisons
# between fields. In order to compare as few fields as possible, this makes
# a series of comparisons "within" sets of fields and "between" sets of fields.
#
# Given any selection set, a collection produces both a set of fields by
# also including all inline fragments, as well as a list of fragments
# referenced by fragment spreads.
#
# A) Each selection set represented in the document first compares "within" its
# collected set of fields, finding any conflicts between every pair of
# overlapping fields.
# Note: This is the *only time* that the fields "within" a set are compared
# to each other. After this only fields "between" sets are compared.
#
# B) Also, if any fragment is referenced in a selection set, then a
# comparison is made "between" the original set of fields and the
# referenced fragment.
#
# C) Also, if multiple fragments are referenced, then comparisons
# are made "between" each referenced fragment.
#
# D) When comparing "between" a set of fields and a referenced fragment, first
# a comparison is made between each field in the original set of fields and
# each field in the referenced set of fields.
#
# E) Also, if any fragment is referenced in the referenced selection set,
# then a comparison is made "between" the original set of fields and the
# referenced fragment (recursively referring to step D).
#
# F) When comparing "between" two fragments, first a comparison is made between
# each field in the first referenced set of fields and each field in the
# second referenced set of fields.
#
# G) Also, any fragments referenced by the first must be compared to the
# second, and any fragments referenced by the second must be compared to the
# first (recursively referring to step F).
#
# H) When comparing two fields, if both have selection sets, then a comparison
# is made "between" both selection sets, first comparing the set of fields in
# the first selection set with the set of fields in the second.
#
# I) Also, if any fragment is referenced in either selection set, then a
# comparison is made "between" the other set of fields and the
# referenced fragment.
#
# J) Also, if two fragments are referenced in both selection sets, then a
# comparison is made "between" the two fragments.


def find_conflicts_within_selection_set(
    validation_context: ValidationContext,
    rule_context: "RuleContext",
    parent_type: Optional[GraphQLNamedType],
    selection_set: SelectionSetNode,
) -> List[Conflict]:
    """Find conflicts within selection set.

    Find all conflicts found "within" a selection set, including those found via
    spreading in fragments. Inline-fragment selection sets are included in their
    enclosing collection.
    """
    conflicts: List[Conflict] = []

    collect_fields_result = collect_fields(
        validation_context, rule_context, parent_type, selection_set
    )

    # (A) Find all conflicts "within" the fields of this selection set.
    # Note: this is the *only place* `collect_conflicts_within` is called.
    collect_conflicts_within(
        validation_context,
        conflicts,
        rule_context,
        collect_fields_result.grouped_field_set,
    )

    # Compare fragment uses only with fields or another spread.
    fragments = collect_fields_result.fragments
    if fragments and (collect_fields_result.grouped_field_set or len(fragments) > 1):
        # (B) Then collect conflicts between these fields and those represented by each
        # referenced fragment.
        for i, fragment in enumerate(fragments):
            collect_conflicts_between_fields_and_fragment(
                validation_context,
                conflicts,
                rule_context,
                False,
                collect_fields_result,
                fragment,
            )
            # (C) Then compare this fragment with all other fragments found in this
            # selection set to collect conflicts within fragments spread together.
            # This compares each item in the list of fragments to every other
            # item in that same list (except for itself).
            for other_fragment in fragments[i + 1 :]:
                collect_conflicts_between_fragments(
                    validation_context,
                    conflicts,
                    rule_context,
                    False,
                    fragment,
                    other_fragment,
                )

    return conflicts


def collect_conflicts_between_fields_and_fragment(
    validation_context: ValidationContext,
    conflicts: List[Conflict],
    rule_context: "RuleContext",
    are_mutually_exclusive: bool,
    collect_fields_result: CollectFieldsResult,
    fragment: FragmentDefinitionNode,
) -> None:
    """Collect conflicts between fields and fragment.

    Collect all conflicts found between a set of fields and a fragment reference
    including via spreading in any nested fragments.
    """
    # Callers can enumerate more field-map/fragment pairs than document nodes.
    # Count attempts even when an empty collection or the pair cache skips them.
    spend_complexity_budget(rule_context, 1)

    if not collect_fields_result.grouped_field_set:
        return

    compared_fragments = collect_fields_result.compared_fragments
    if compared_fragments is None:
        compared_fragments = collect_fields_result.compared_fragments = {}
    # Memoize so the fields and fragments are not compared for conflicts more
    # than once.
    compared = compared_fragments.get(id(fragment))
    # Only a non-exclusive comparison can be reused for overlapping parents.
    if compared is False or (are_mutually_exclusive and compared is True):
        return
    compared_fragments[id(fragment)] = are_mutually_exclusive

    collect_fields_result2 = collect_fragment_fields(
        validation_context, rule_context, fragment
    )

    # Do not compare a fragment's collect_fields_result to itself.
    if collect_fields_result is collect_fields_result2:
        return

    # (D) First collect any conflicts between the provided collection of fields and the
    # collection of fields represented by the given fragment.
    collect_conflicts_between(
        validation_context,
        conflicts,
        rule_context,
        are_mutually_exclusive,
        collect_fields_result,
        collect_fields_result2,
    )

    # (E) Then collect any conflicts between the provided collection of fields and any
    # fragments found in the given fragment.
    for referenced_fragment in collect_fields_result2.fragments:
        collect_conflicts_between_fields_and_fragment(
            validation_context,
            conflicts,
            rule_context,
            are_mutually_exclusive,
            collect_fields_result,
            referenced_fragment,
        )


def collect_conflicts_between_fragments(
    validation_context: ValidationContext,
    conflicts: List[Conflict],
    rule_context: "RuleContext",
    are_mutually_exclusive: bool,
    fragment1: FragmentDefinitionNode,
    fragment2: FragmentDefinitionNode,
) -> None:
    """Collect conflicts between fragments.

    Collect all conflicts found between two fragments, including via spreading in any
    nested fragments.
    """
    # Count attempted fragment pairs, including identity and cache hits.
    spend_complexity_budget(rule_context, 2)

    compared_fragment_pairs = rule_context.compared_fragment_pairs
    # No need to compare a fragment to itself.
    if fragment1 is fragment2:
        return

    # Memoize so two fragments are not compared for conflicts more than once.
    if compared_fragment_pairs.has(fragment1, fragment2, are_mutually_exclusive):
        return
    compared_fragment_pairs.add(fragment1, fragment2, are_mutually_exclusive)

    collect_fields_result1 = collect_fragment_fields(
        validation_context, rule_context, fragment1
    )
    collect_fields_result2 = collect_fragment_fields(
        validation_context, rule_context, fragment2
    )

    # (F) First, collect all conflicts between these two collections of fields
    # (not including any nested fragments)
    collect_conflicts_between(
        validation_context,
        conflicts,
        rule_context,
        are_mutually_exclusive,
        collect_fields_result1,
        collect_fields_result2,
    )

    # (G) Then collect conflicts between the first fragment and any nested fragments
    # spread in the second fragment.
    for referenced_fragment2 in collect_fields_result2.fragments:
        collect_conflicts_between_fragments(
            validation_context,
            conflicts,
            rule_context,
            are_mutually_exclusive,
            fragment1,
            referenced_fragment2,
        )

    # (G) Then collect conflicts between the second fragment and any nested fragments
    # spread in the first fragment.
    for referenced_fragment1 in collect_fields_result1.fragments:
        collect_conflicts_between_fragments(
            validation_context,
            conflicts,
            rule_context,
            are_mutually_exclusive,
            referenced_fragment1,
            fragment2,
        )


def find_conflicts_between_sub_selection_sets(
    validation_context: ValidationContext,
    rule_context: "RuleContext",
    are_mutually_exclusive: bool,
    parent_type1: Optional[GraphQLNamedType],
    selection_set1: SelectionSetNode,
    parent_type2: Optional[GraphQLNamedType],
    selection_set2: SelectionSetNode,
) -> List[Conflict]:
    """Find conflicts between sub selection sets.

    Find all conflicts found between two selection sets, including those found via
    spreading in fragments. Called when determining if conflicts exist between the
    sub-fields of two overlapping fields.
    """
    conflicts: List[Conflict] = []

    collect_fields_result1 = collect_fields(
        validation_context, rule_context, parent_type1, selection_set1
    )
    collect_fields_result2 = collect_fields(
        validation_context, rule_context, parent_type2, selection_set2
    )
    fragments1 = collect_fields_result1.fragments
    fragments2 = collect_fields_result2.fragments

    # (H) First, collect all conflicts between these two collections of field.
    collect_conflicts_between(
        validation_context,
        conflicts,
        rule_context,
        are_mutually_exclusive,
        collect_fields_result1,
        collect_fields_result2,
    )

    # (I) Then collect conflicts between the first collection of fields and those
    # referenced by each fragment name associated with the second.
    if fragments2:
        for fragment2 in fragments2:
            collect_conflicts_between_fields_and_fragment(
                validation_context,
                conflicts,
                rule_context,
                are_mutually_exclusive,
                collect_fields_result1,
                fragment2,
            )

    # (I) Then collect conflicts between the second collection of fields and those
    # referenced by each fragment name associated with the first.
    if fragments1:
        for fragment1 in fragments1:
            collect_conflicts_between_fields_and_fragment(
                validation_context,
                conflicts,
                rule_context,
                are_mutually_exclusive,
                collect_fields_result2,
                fragment1,
            )

    # (J) Also collect conflicts between any fragments by the first and fragments by
    # the second. This compares each item in the first set of fragments to each item in
    # the second set of fragments.
    for fragment1 in fragments1:
        for fragment2 in fragments2:
            collect_conflicts_between_fragments(
                validation_context,
                conflicts,
                rule_context,
                are_mutually_exclusive,
                fragment1,
                fragment2,
            )

    return conflicts


def collect_conflicts_within(
    validation_context: ValidationContext,
    conflicts: List[Conflict],
    rule_context: "RuleContext",
    grouped_field_set: GroupedFieldSet,
) -> None:
    """Collect all Conflicts "within" one collection of fields."""
    for response_name, field_details1, field_details2 in pairs_within(
        grouped_field_set,
        lambda fields: has_only_compatible_simple_fields(rule_context, fields),
    ):
        conflict = find_conflict(
            validation_context,
            rule_context,
            # within one collection is never mutually exclusive
            False,
            response_name,
            field_details1,
            field_details2,
        )
        if conflict:
            conflicts.append(conflict)


def pairs_within(
    grouped_field_set: GroupedFieldSet,
    can_skip_group: Callable[[FieldDetailsList], bool],
) -> Iterator[Tuple[str, FieldDetails, FieldDetails]]:
    """Get each unordered pair of fields with the same response name."""
    for name, fields in grouped_field_set.items():
        if len(fields) > 1 and not can_skip_group(fields):
            for first, second in combinations(fields, 2):
                yield name, first, second


def collect_conflicts_between(
    validation_context: ValidationContext,
    conflicts: List[Conflict],
    rule_context: "RuleContext",
    parent_fields_are_mutually_exclusive: bool,
    collect_fields_result1: CollectFieldsResult,
    collect_fields_result2: CollectFieldsResult,
) -> None:
    """Collect all Conflicts between two collections of fields.

    This is similar to, but different from the :func:`~.collect_conflicts_within`
    function above. This check assumes that :func:`~.collect_conflicts_within` has
    already been called on each provided collection of fields. This is true because
    this validator traverses each individual selection set.
    """
    if (
        not collect_fields_result1.grouped_field_set
        or not collect_fields_result2.grouped_field_set
    ):
        return

    for response_name, field_details1, field_details2 in pairs_between(
        get_overlapping_fields(
            rule_context, collect_fields_result1, collect_fields_result2
        )
    ):
        conflict = find_conflict(
            validation_context,
            rule_context,
            parent_fields_are_mutually_exclusive,
            response_name,
            field_details1,
            field_details2,
        )
        if conflict:
            conflicts.append(conflict)


def pairs_between(
    groups: List[OverlappingGroup],
) -> Iterator[Tuple[str, FieldDetails, FieldDetails]]:
    """Get each pair of fields from the first and the second side of the groups."""
    for name, fields1, fields2 in groups:
        for first, second in product(fields1, fields2):
            yield name, first, second


def get_overlapping_fields(
    rule_context: "RuleContext",
    collect_fields_result1: CollectFieldsResult,
    collect_fields_result2: CollectFieldsResult,
) -> List[OverlappingGroup]:
    """Get the fields of two collections that have the same response name.

    Reuse matching response groups when these collections are compared again.
    """
    by_collect_fields_result = collect_fields_result1.overlapping_fields
    if by_collect_fields_result is None:
        by_collect_fields_result = collect_fields_result1.overlapping_fields = {}
    cached = by_collect_fields_result.get(collect_fields_result2)
    if cached is not None:
        return cached
    overlapping_fields: List[OverlappingGroup] = []
    grouped_field_set2 = collect_fields_result2.grouped_field_set
    for response_name, fields1 in collect_fields_result1.grouped_field_set.items():
        # A field map can participate in many distinct comparisons.
        spend_complexity_budget(rule_context, 1)
        fields2 = grouped_field_set2.get(response_name)
        if fields2:
            if (
                are_compatible_simple_fields(rule_context, fields1[0], fields2[0])
                and has_only_compatible_simple_fields(rule_context, fields1)
                and has_only_compatible_simple_fields(rule_context, fields2)
            ):
                continue
            overlapping_fields.append(OverlappingGroup(response_name, fields1, fields2))
    by_collect_fields_result[collect_fields_result2] = overlapping_fields
    return overlapping_fields


def has_only_compatible_simple_fields(
    rule_context: RuleContext, fields: FieldDetailsList
) -> bool:
    """Check whether a group contains only simple fields that can be merged."""
    if len(fields) == 1:
        return True
    results = rule_context.only_compatible_simple_fields
    result = results.get(id(fields))
    if result is None:
        first = fields[0]
        result = results[id(fields)] = all(
            are_compatible_simple_fields(rule_context, first, field) for field in fields
        )
    return result


def are_compatible_simple_fields(
    rule_context: RuleContext, first: FieldDetails, second: FieldDetails
) -> bool:
    """Check whether two fields without arguments and sub-fields can be merged."""
    if (
        not first.is_simple_leaf
        or not second.is_simple_leaf
        or first.node.name.value != second.node.name.value
    ):
        return False
    if not first.definition or not second.definition:
        return first.definition is second.definition
    return not do_types_conflict(
        rule_context,
        first.definition.type,
        second.definition.type,
    )


def find_conflict(
    validation_context: ValidationContext,
    rule_context: "RuleContext",
    parent_fields_are_mutually_exclusive: bool,
    response_name: str,
    field_details1: FieldDetails,
    field_details2: FieldDetails,
) -> Optional[Conflict]:
    """Find conflict.

    Determines if there is a conflict between two particular fields, including comparing
    their sub-fields.
    """
    parent_type1 = field_details1.parent_type
    node1 = field_details1.node
    def1 = field_details1.definition
    parent_type2 = field_details2.parent_type
    node2 = field_details2.node
    def2 = field_details2.definition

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
    type1 = cast(Optional[GraphQLOutputType], def1 and def1.type)
    type2 = cast(Optional[GraphQLOutputType], def2 and def2.type)

    # Count attempted field pairs, including pairs skipped by type exclusivity.
    spend_complexity_budget(rule_context, 2)
    if are_compatible_simple_fields(rule_context, field_details1, field_details2):
        return None

    if not are_mutually_exclusive:
        field_info1 = get_field_info(field_details1)
        field_info2 = get_field_info(field_details2)
        reason = field_info1.comparisons.get(field_info2)
        if reason is None:
            # Two aliases must refer to the same field with the same arguments.
            name1 = node1.name.value
            name2 = node2.name.value
            if name1 != name2:
                reason = (
                    f"'{maybe_abbreviate(name1)}' and '{maybe_abbreviate(name2)}'"
                    " are different fields"
                )
            elif same_arguments(
                rule_context, field_info1.arguments, field_info2.arguments
            ):
                reason = ""
            else:
                reason = "they have differing arguments"
            field_info1.comparisons[field_info2] = reason
        if reason:
            return Conflict(response_name, reason, [node1], [node2])

    if type1 and type2 and do_types_conflict(rule_context, type1, type2):
        field_info1 = get_field_info(field_details1)
        field_info2 = get_field_info(field_details2)
        type1_string = field_info1.type_string = field_info1.type_string or str(type1)
        type2_string = field_info2.type_string = field_info2.type_string or str(type2)
        return Conflict(
            response_name,
            f"they return conflicting types '{type1_string}' and '{type2_string}'",
            [node1],
            [node2],
        )

    # Collect and compare sub-fields. Use the same "visited fragment names" list for
    # both collections so fields in a fragment reference are never compared to
    # themselves.
    selection_set1 = node1.selection_set
    selection_set2 = node2.selection_set
    if selection_set1 and selection_set2:
        conflicts = find_conflicts_between_sub_selection_sets(
            validation_context,
            rule_context,
            are_mutually_exclusive,
            get_field_info(field_details1).named_type,
            selection_set1,
            get_field_info(field_details2).named_type,
            selection_set2,
        )
        return subfield_conflicts(conflicts, response_name, node1, node2)

    return None  # no conflict


def get_field_info(field_details: FieldDetails) -> FieldInfo:
    """Prepare arguments only when a field overlaps."""
    info = field_details.info
    if info is None:
        definition = field_details.definition
        info = field_details.info = FieldInfo(
            get_named_type(definition.type if definition else None),
            get_sorted_arguments(field_details.node.arguments),
        )
    return info


def get_sorted_arguments(args: Optional[ArgumentNodes]) -> Optional[ArgumentNodes]:
    """Sort arguments by name.

    Repeated arguments stay in source order so that each occurrence is compared.
    """
    return sorted(args, key=lambda arg: arg.name.value) if args else None


def same_arguments(
    rule_context: RuleContext,
    args1: Optional[ArgumentNodes],
    args2: Optional[ArgumentNodes],
) -> bool:
    if args1 is None or args2 is None:
        return args1 is args2
    if len(args1) != len(args2):
        return False

    for arg1, arg2 in zip(args1, args2):
        # A prepared argument list can participate in many field-pair comparisons.
        spend_complexity_budget(rule_context, 1)
        if arg1.name.value != arg2.name.value or stringify_value(
            rule_context, arg1.value
        ) != stringify_value(rule_context, arg2.value):
            return False

    return True


def stringify_value(rule_context: RuleContext, value: ValueNode) -> str:
    stringified_values = rule_context.stringified_values
    result = stringified_values.get(id(value))
    if result is None:
        result = stringified_values[id(value)] = json.dumps(
            get_value_structure(value), separators=(",", ":"), ensure_ascii=False
        )
    return result


def get_value_structure(node: ValueNode) -> List[Any]:
    """Get a structure of nested lists with object fields ordered by name."""
    if isinstance(node, VariableNode):
        return [node.kind, node.name.value]
    if isinstance(node, ObjectValueNode):
        fields = sorted(node.fields, key=lambda field: field.name.value)
        return [
            node.kind,
            [[field.name.value, get_value_structure(field.value)] for field in fields],
        ]
    if isinstance(node, ListValueNode):
        return [node.kind, [get_value_structure(value) for value in node.values]]
    if isinstance(node, StringValueNode):
        return [node.kind, node.value, node.block is True]
    return [node.kind, getattr(node, "value", None)]


def do_types_conflict(
    rule_context: "RuleContext", type1: GraphQLOutputType, type2: GraphQLOutputType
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
            do_types_conflict(
                rule_context,
                cast(GraphQLList, type1).of_type,
                cast(GraphQLList, type2).of_type,
            )
            if is_list_type(type2)
            else True
        )
    if is_list_type(type2):
        return True
    if is_non_null_type(type1):
        return (
            do_types_conflict(
                rule_context,
                cast(GraphQLNonNull, type1).of_type,
                cast(GraphQLNonNull, type2).of_type,
            )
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
    rule_context: "RuleContext",
    parent_type: Optional[GraphQLNamedType],
    selection_set: SelectionSetNode,
) -> CollectFieldsResult:
    """Get fields and referenced fragments

    Given a selection set, return the collection of fields (a mapping of response name
    to field nodes and definitions) as well as a list of fragments referenced via
    fragment spreads.
    """
    cached_collect_fields_results = rule_context.cached_collect_fields_results
    # A programmatically built document can share a selection-set object between
    # different parent types; their field definitions must not share a cache entry.
    by_selection_set = cached_collect_fields_results.get(parent_type)
    if by_selection_set is None:
        by_selection_set = cached_collect_fields_results[parent_type] = {}
    cached = by_selection_set.get(id(selection_set))
    if cached is None:
        grouped_field_set: GroupedFieldSet = {}
        fragments: Dict[int, FragmentDefinitionNode] = {}
        collect_fields_impl(
            validation_context,
            parent_type,
            selection_set,
            grouped_field_set,
            fragments,
        )
        cached = CollectFieldsResult(grouped_field_set, list(fragments.values()))
        by_selection_set[id(selection_set)] = cached
    return cached


def collect_fragment_fields(
    validation_context: ValidationContext,
    rule_context: "RuleContext",
    fragment: FragmentDefinitionNode,
) -> CollectFieldsResult:
    """Get referenced fields and nested fragments

    Given a reference to a fragment, return the represented collection of fields as well
    as a list of nested fragments referenced via fragment spreads.
    """
    fragment_type = type_from_ast(validation_context.schema, fragment.type_condition)
    return collect_fields(
        validation_context, rule_context, fragment_type, fragment.selection_set
    )


def collect_fields_impl(
    validation_context: ValidationContext,
    parent_type: Optional[GraphQLNamedType],
    selection_set: SelectionSetNode,
    grouped_field_set: GroupedFieldSet,
    fragments: Dict[int, FragmentDefinitionNode],
) -> None:
    for selection in selection_set.selections:
        if isinstance(selection, FieldNode):
            field_name = selection.name.value
            field_def = (
                parent_type.fields.get(field_name)  # type: ignore
                if is_object_type(parent_type) or is_interface_type(parent_type)
                else None
            )
            response_name = selection.alias.value if selection.alias else field_name
            grouped_field_set.setdefault(response_name, []).append(
                FieldDetails(
                    parent_type,
                    selection,
                    field_def,
                    not selection.arguments and not selection.selection_set,
                )
            )
        elif isinstance(selection, FragmentSpreadNode):
            fragment = validation_context.get_fragment(selection.name.value)
            if fragment:
                fragments[id(fragment)] = fragment
        elif isinstance(selection, InlineFragmentNode):  # pragma: no cover else
            type_condition = selection.type_condition
            inline_fragment_type = (
                type_from_ast(validation_context.schema, type_condition)
                if type_condition
                else parent_type
            )
            collect_fields_impl(
                validation_context,
                inline_fragment_type,
                selection.selection_set,
                grouped_field_set,
                fragments,
            )


def subfield_conflicts(
    conflicts: List[Conflict], response_name: str, node1: FieldNode, node2: FieldNode
) -> Optional[Conflict]:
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
    node: FieldNode, conflict_fields: List[List[FieldNode]]
) -> List[FieldNode]:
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


def spend_complexity_budget(rule_context: "RuleContext", cost: int) -> None:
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


class PairSet:
    """Pair set

    A way to keep track of pairs of AST nodes when the ordering of the pair doesn't
    matter. The nodes are compared by identity and must be kept alive elsewhere.
    """

    __slots__ = ("_data",)

    _data: Dict[int, Dict[int, bool]]

    def __init__(self) -> None:
        self._data = {}

    def has(self, a: Node, b: Node, are_mutually_exclusive: bool) -> bool:
        id_a, id_b = id(a), id(b)
        return self._has_ordered(
            id_a, id_b, are_mutually_exclusive
        ) or self._has_ordered(id_b, id_a, are_mutually_exclusive)

    def _has_ordered(self, a: int, b: int, are_mutually_exclusive: bool) -> bool:
        map_ = self._data.get(a)
        if map_ is None:
            return False
        result = map_.get(b)
        if result is None:
            return False

        # are_mutually_exclusive being False is a superset of being True,
        # hence if we want to know if this PairSet "has" these two with no exclusivity,
        # we have to ensure it was added as such.
        return True if are_mutually_exclusive else are_mutually_exclusive == result

    def add(self, a: Node, b: Node, are_mutually_exclusive: bool) -> None:
        self._data.setdefault(id(a), {})[id(b)] = are_mutually_exclusive
