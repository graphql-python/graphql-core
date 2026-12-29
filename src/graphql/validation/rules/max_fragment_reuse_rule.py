"""Max fragment reuse rule"""

from __future__ import annotations

from math import inf
from typing import TYPE_CHECKING, Any, TypeAlias

from ...error import GraphQLError
from ...language import (
    DirectiveNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    InlineFragmentNode,
    ListValueNode,
    ObjectValueNode,
    OperationDefinitionNode,
    SelectionSetNode,
    ValueNode,
)
from ...pyutils import RefMap
from ...type import (
    GraphQLDeferDirective,
    GraphQLIncludeDirective,
    GraphQLSkipDirective,
)
from ..get_fragment_graph import get_fragment_graph
from . import ValidationContext, ValidationRule

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

__all__ = ["MaxFragmentReuseRule"]


class MaxFragmentReuseRule(ValidationRule):
    """Max fragment reuse

    Limits the work of expanding named fragments in one operation. The first use of
    each fragment is free. Reusing a fragment repeats its nested spreads, even when
    the fields merge.

    Each selection and directive counts as one unit. Add one unit for each argument
    to ``@skip``, ``@include`` or ``@defer`` and for each value node in field and
    fragment arguments.

    The limit is set with the ``max_fragment_reuse_work`` option. Its default can be
    changed by assigning to
    ``graphql.validation.validation_context.MAX_FRAGMENT_REUSE_WORK``.

    :param context: The validation context used while checking the document.

    >>> from graphql import build_schema, parse, validate
    >>> from graphql.validation import MaxFragmentReuseRule
    >>> schema = build_schema('type Query { name: String }')
    >>> document = parse('{ ...Name ...Name } fragment Name on Query { name }')
    >>> errors = validate(
    ...     schema, document, [MaxFragmentReuseRule], max_fragment_reuse_work=0)
    >>> print(errors[0].message)
    Maximum fragment reuse exceeded
    >>> validate(schema, document, [MaxFragmentReuseRule], max_fragment_reuse_work=1)
    []
    """

    _weights: RefMap[FragmentDefinitionNode, int]
    _first_use_weights: RefMap[list[FragmentDefinitionNode], int]
    # The expanded weights can grow exponentially. They must be floats, because very
    # large integers would need a lot of memory. They become infinite on overflow.
    _expanded_weights: RefMap[FragmentDefinitionNode, float] | None

    def __init__(self, context: ValidationContext) -> None:
        super().__init__(context)
        self._limit = context.max_fragment_reuse_work
        self._weights = RefMap()
        self._first_use_weights = RefMap()
        self._expanded_weights = None

    def enter_operation_definition(
        self, operation: OperationDefinitionNode, *_args: Any
    ) -> None:
        """Called when entering an operation definition node.

        :meta private:
        """
        limit = self._limit
        if limit == inf:
            return
        context = self.context
        spreads = context.get_fragment_spreads(operation.selection_set)
        if not spreads:
            return
        expanded_weights = self._expanded_weights
        if expanded_weights is None:
            expanded_weights = self._expanded_weights = self._get_expanded_weights()
        expanded = self._sum_spread_weights(spreads, expanded_weights)
        if expanded is None or expanded <= limit:
            return

        # Subtract each reachable fragment body once, regardless of spread count.
        fragments = context.get_recursively_referenced_fragments(operation)
        if expanded - self._get_first_use_weight(fragments) > limit:
            self.report_error(
                GraphQLError("Maximum fragment reuse exceeded", operation)
            )

    def _get_weight(self, fragment: FragmentDefinitionNode) -> int:
        """Get the weight of the body of a fragment without expanding its spreads."""
        weight = self._weights.get(fragment)
        if weight is None:
            weight = measure_selection_set(fragment.selection_set)
            self._weights[fragment] = weight
        return weight

    def _get_first_use_weight(self, fragments: list[FragmentDefinitionNode]) -> int:
        """Get the total weight of the given fragments when each is used only once."""
        weight = self._first_use_weights.get(fragments)
        if weight is None:
            self.context.spend_fragment_work(fragments)
            weight = sum(map(self._get_weight, fragments))
            self._first_use_weights[fragments] = weight
        return weight

    def _get_expanded_weights(self) -> RefMap[FragmentDefinitionNode, float]:
        """Get the weights of all acyclic fragments including their nested spreads."""
        context = self.context
        weights: RefMap[FragmentDefinitionNode, float] = RefMap()
        for fragment in get_fragment_graph(context).dependency_order:
            spreads = context.get_fragment_spreads(fragment.selection_set)
            nested = self._sum_spread_weights(spreads, weights)
            if nested is not None:
                weights[fragment] = self._get_weight(fragment) + nested
        return weights

    def _sum_spread_weights(
        self,
        spreads: list[FragmentSpreadNode],
        weights: RefMap[FragmentDefinitionNode, float],
    ) -> float | None:
        """Get the total weight of the given spreads, or None if they reach a cycle."""
        get_fragment = self.context.get_fragment
        total = 0.0
        for spread in spreads:
            fragment = get_fragment(spread.name.value)
            if fragment:
                weight = weights.get(fragment)
                # A known dependency without a weight reaches a cycle.
                # NoFragmentCyclesRule reports it.
                if weight is None:
                    return None
                total += weight
        return total


PendingNode: TypeAlias = SelectionSetNode | ListValueNode | ObjectValueNode


def measure_selection_set(selection_set: SelectionSetNode) -> int:
    """Measure the weight of a selection set without expanding its spreads."""
    weight = 0
    pending: list[PendingNode] = [selection_set]

    def measure_values(values: Sequence[ValueNode]) -> int:
        pending.extend(
            value
            for value in values
            if isinstance(value, (ListValueNode, ObjectValueNode))
        )
        return len(values)

    while pending:
        node = pending.pop()
        if isinstance(node, SelectionSetNode):
            weight += len(node.selections)
            for selection in node.selections:
                if selection.directives:
                    weight += measure_directives(selection.directives)
                if not isinstance(selection, FragmentSpreadNode):
                    nested = selection.selection_set  # type: ignore[attr-defined]
                    if nested:
                        pending.append(nested)
                if not isinstance(selection, InlineFragmentNode):
                    arguments = selection.arguments  # type: ignore[attr-defined]
                    if arguments:
                        weight += measure_values([arg.value for arg in arguments])
        elif isinstance(node, ListValueNode):
            weight += measure_values(node.values)
        else:
            weight += measure_values([field.value for field in node.fields])
    return weight


directives_with_counted_arguments = frozenset(
    directive.name
    for directive in (
        GraphQLSkipDirective,
        GraphQLIncludeDirective,
        GraphQLDeferDirective,
    )
)


def measure_directives(directives: Iterable[DirectiveNode]) -> int:
    """Measure the weight of the given directives."""
    weight = 0
    for directive in directives:
        weight += 1
        if (
            directive.arguments
            and directive.name.value in directives_with_counted_arguments
        ):
            weight += len(directive.arguments)
    return weight
