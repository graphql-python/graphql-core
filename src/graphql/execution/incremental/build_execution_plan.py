"""Build field plan"""

from __future__ import annotations

from typing import NamedTuple, TypeAlias, cast

from ...pyutils import RefSet, SetMap
from ..collect_fields import DeferUsage, FieldDetailsList, GroupedFieldSet

__all__ = [
    "DeferUsageSet",
    "ExecutionPlan",
    "GroupedFieldSet",
    "build_execution_plan",
]


DeferUsageSet: TypeAlias = RefSet[DeferUsage]


class ExecutionPlan(NamedTuple):
    """A plan for executing fields."""

    grouped_field_set: GroupedFieldSet
    new_grouped_field_sets: SetMap[DeferUsageSet, GroupedFieldSet]


def build_execution_plan(
    original_grouped_field_set: GroupedFieldSet,
    parent_defer_usages: DeferUsageSet | None = None,
) -> ExecutionPlan:
    """Build a plan for executing fields."""
    if parent_defer_usages is None:
        parent_defer_usages = RefSet()

    grouped_field_set: GroupedFieldSet = {}
    new_grouped_field_sets: SetMap[DeferUsageSet, GroupedFieldSet] = SetMap()

    for response_key, field_details_list in original_grouped_field_set.items():
        filtered_defer_usage_set = get_filtered_defer_usage_set(field_details_list)

        if filtered_defer_usage_set == parent_defer_usages:
            grouped_field_set[response_key] = field_details_list
            continue

        new_grouped_field_set = new_grouped_field_sets.get_or_insert_computed(
            filtered_defer_usage_set, lambda _members: {}
        )
        new_grouped_field_set[response_key] = field_details_list

    return ExecutionPlan(grouped_field_set, new_grouped_field_sets)


def get_filtered_defer_usage_set(
    field_details_list: FieldDetailsList,
) -> RefSet[DeferUsage]:
    """Get a filtered set of defer usages.

    Each defer has a single chain of enclosing defers. If an ancestor also selected
    this field, it can deliver the field with its own patch. Check only ancestors at
    shallower depths represented in the set. Defers on separate branches can select
    the same field independently.
    """
    # Create the set of defer usages for the field group.
    filtered_defer_usage_set: RefSet[DeferUsage] = RefSet()
    for field_details in field_details_list:
        defer_usage = field_details.defer_usage
        if defer_usage is None:
            filtered_defer_usage_set.clear()
            return filtered_defer_usage_set
        filtered_defer_usage_set.add(defer_usage)

    # A field's only defer cannot be masked by another defer on that field.
    if len(filtered_defer_usage_set) == 1:
        return filtered_defer_usage_set

    depths = {defer_usage.depth for defer_usage in filtered_defer_usage_set}
    if len(depths) > 1:
        # Since we remove in place, we need to iterate over a copy of the set.
        for defer_usage in tuple(filtered_defer_usage_set):
            for depth in depths:
                if (
                    depth < defer_usage.depth
                    and get_ancestor_at_depth(defer_usage, depth)
                    in filtered_defer_usage_set
                ):
                    filtered_defer_usage_set.discard(defer_usage)
                    break

    return filtered_defer_usage_set


def get_ancestor_at_depth(defer_usage: DeferUsage, depth: int) -> DeferUsage:
    """Get the enclosing defer usage at the given depth.

    Take each jump that fits. If it would pass the target, one parent step exposes the
    two equal jumps it combines. This costs constant work per jump size and a number of
    steps for the lookup that is logarithmic in the depth.
    """
    ancestor = defer_usage
    while ancestor.depth > depth:
        jump = cast("DeferUsage", ancestor.jump)
        ancestor = (
            jump
            if jump.depth >= depth
            else cast("DeferUsage", ancestor.parent_defer_usage)
        )
    return ancestor
