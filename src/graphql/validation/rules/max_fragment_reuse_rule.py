"""Max fragment reuse rule"""

from math import inf
from typing import Any, Collection, Dict, List, Optional, Union

from ...error import GraphQLError
from ...language import (
    DirectiveNode,
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    ListValueNode,
    ObjectValueNode,
    OperationDefinitionNode,
    SelectionSetNode,
    ValueNode,
)
from ...type import GraphQLIncludeDirective, GraphQLSkipDirective
from ..get_fragment_graph import get_fragment_graph
from . import ValidationContext, ValidationRule

__all__ = ["MaxFragmentReuseRule"]


class MaxFragmentReuseRule(ValidationRule):
    """Limit the work of expanding named fragments in one operation.

    The first use of each fragment is free. Reusing a fragment repeats its nested
    spreads, even when the fields merge.

    Each selection and directive counts as one unit. Add one unit for each argument
    to ``@skip`` or ``@include`` and for each value node in field arguments.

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

    # All of these are keyed by the ids of nodes and lists kept alive by the context.
    _weights: Dict[int, int]
    _first_use_weights: Dict[int, int]
    # The expanded weights can grow exponentially, so they must be floats, since very
    # large integers would need a lot of memory. They become infinite on overflow.
    _expanded_weights: Optional[Dict[int, float]]

    def __init__(self, context: ValidationContext) -> None:
        super().__init__(context)
        self._limit = context.max_fragment_reuse_work
        self._weights = {}
        self._first_use_weights = {}
        self._expanded_weights = None

    def enter_operation_definition(
        self, node: OperationDefinitionNode, *_args: Any
    ) -> None:
        """Called when entering an operation definition node.

        :meta private:
        """
        limit = self._limit
        if limit == inf:
            return
        context = self.context
        spreads = context.get_fragment_spreads(node.selection_set)
        if not spreads:
            return
        expanded_weights = self._expanded_weights
        if expanded_weights is None:
            expanded_weights = self._expanded_weights = self._get_expanded_weights()
        expanded = self._sum_spread_weights(spreads, expanded_weights)
        if expanded is None or expanded <= limit:
            return

        # Subtract each reachable fragment body once, regardless of spread count.
        fragments = context.get_recursively_referenced_fragments(node)
        if expanded - self._get_first_use_weight(fragments) > limit:
            self.report_error(GraphQLError("Maximum fragment reuse exceeded", node))

    def _get_weight(self, fragment: FragmentDefinitionNode) -> int:
        """Get the weight of the body of the given fragment."""
        weight = self._weights.get(id(fragment))
        if weight is None:
            weight = measure_selection_set(fragment.selection_set)
            self._weights[id(fragment)] = weight
        return weight

    def _get_first_use_weight(self, fragments: List[FragmentDefinitionNode]) -> int:
        """Get the total weight of the given fragments when each is used only once."""
        weight = self._first_use_weights.get(id(fragments))
        if weight is None:
            self.context.spend_fragment_work(fragments)
            weight = sum(map(self._get_weight, fragments))
            self._first_use_weights[id(fragments)] = weight
        return weight

    def _get_expanded_weights(self) -> Dict[int, float]:
        """Get the weights of all acyclic fragments including their nested spreads."""
        context = self.context
        weights: Dict[int, float] = {}
        for fragment in get_fragment_graph(context).dependency_order:
            spreads = context.get_fragment_spreads(fragment.selection_set)
            nested = self._sum_spread_weights(spreads, weights)
            if nested is not None:
                weights[id(fragment)] = self._get_weight(fragment) + nested
        return weights

    def _sum_spread_weights(
        self, spreads: List[FragmentSpreadNode], weights: Dict[int, float]
    ) -> Optional[float]:
        """Get the total weight of the given spreads, or None if they reach a cycle."""
        get_fragment = self.context.get_fragment
        total = 0.0
        for spread in spreads:
            fragment = get_fragment(spread.name.value)
            if fragment:
                weight = weights.get(id(fragment))
                # A known dependency without a weight reaches a cycle.
                # NoFragmentCyclesRule reports it.
                if weight is None:
                    return None
                total += weight
        return total


PendingNode = Union[SelectionSetNode, ListValueNode, ObjectValueNode]


def measure_selection_set(selection_set: SelectionSetNode) -> int:
    """Measure the weight of a selection set without expanding its spreads."""
    weight = 0
    pending: List[PendingNode] = [selection_set]
    while pending:
        node = pending.pop()
        values: Collection[ValueNode]
        if isinstance(node, SelectionSetNode):
            weight += len(node.selections)
            for selection in node.selections:
                if selection.directives:
                    weight += measure_directives(selection.directives)
                if isinstance(selection, FragmentSpreadNode):
                    continue
                nested = selection.selection_set  # type: ignore[attr-defined]
                if nested:
                    pending.append(nested)
                if isinstance(selection, FieldNode) and selection.arguments:
                    weight += len(selection.arguments)
                    values = [argument.value for argument in selection.arguments]
                    pending.extend(filter(is_container, values))  # type: ignore
            continue
        if isinstance(node, ListValueNode):
            values = node.values
        else:
            values = [field.value for field in node.fields]
        weight += len(values)
        pending.extend(filter(is_container, values))  # type: ignore
    return weight


def is_container(value: ValueNode) -> bool:
    """Check whether the given value node can contain other value nodes."""
    return isinstance(value, (ListValueNode, ObjectValueNode))


def measure_directives(directives: Collection[DirectiveNode]) -> int:
    """Measure the weight of the given directives."""
    weight = len(directives)
    for directive in directives:
        if directive.name.value in (
            GraphQLSkipDirective.name,
            GraphQLIncludeDirective.name,
        ):
            weight += len(directive.arguments or ())
    return weight
