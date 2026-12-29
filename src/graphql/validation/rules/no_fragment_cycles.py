"""No fragment cycles rule"""

from __future__ import annotations

from typing import Any

from ...error import GraphQLError
from ...language import SKIP, FragmentDefinitionNode, FragmentSpreadNode, VisitorAction
from . import ASTValidationContext, ASTValidationRule

__all__ = ["NoFragmentCyclesRule"]

MAX_CYCLE_NODES = 10


class NoFragmentCyclesRule(ASTValidationRule):
    """No fragment cycles

    The graph of fragment spreads must not form any cycles including spreading itself.
    Otherwise an operation could infinitely spread or infinitely execute on cycles in
    the underlying data.

    See https://spec.graphql.org/draft/#sec-Fragment-spreads-must-not-form-cycles

    :param context: The validation context used while checking the document.

    >>> from graphql import build_schema, parse, validate
    >>> from graphql.validation import NoFragmentCyclesRule
    >>> schema = build_schema('type Query { name: String }')
    >>> document = parse(
    ...     'fragment A on Query { ...B } fragment B on Query { ...A } query { ...A }'
    ... )
    >>> errors = validate(schema, document, [NoFragmentCyclesRule])
    >>> print(errors[0].message)
    Cannot spread fragment 'A' within itself via 'B'.
    >>> document = parse('fragment A on Query { name } query { ...A }')
    >>> validate(schema, document, [NoFragmentCyclesRule])
    []
    """

    def __init__(self, context: ASTValidationContext) -> None:
        super().__init__(context)
        # Tracks already visited fragments to maintain O(N) and to ensure that
        # cycles are not redundantly reported.
        self.visited_frags: set[str] = set()
        # List of AST nodes used to produce meaningful errors
        self.spread_path: list[FragmentSpreadNode] = []
        # Position in the spread path
        self.spread_path_index_by_name: dict[str, int] = {}

    @staticmethod
    def enter_operation_definition(*_args: Any) -> VisitorAction:
        return SKIP

    def enter_fragment_definition(
        self, node: FragmentDefinitionNode, *_args: Any
    ) -> VisitorAction:
        """Called when entering a fragment definition node.

        :meta private:
        """
        self.detect_cycle_recursive(node)
        return SKIP

    def detect_cycle_recursive(self, fragment: FragmentDefinitionNode) -> None:
        # This does a straight-forward DFS to find cycles.
        # It does not terminate when a cycle was found but continues to explore
        # the graph to find all possible cycles.
        """Detect fragment spread cycles starting at the given fragment.

        :meta private:
        """
        if fragment.name.value in self.visited_frags:
            return

        fragment_name = fragment.name.value
        visited_frags = self.visited_frags
        visited_frags.add(fragment_name)

        spread_nodes = self.context.get_fragment_spreads(fragment.selection_set)
        if not spread_nodes:
            return

        spread_path = self.spread_path
        spread_path_index = self.spread_path_index_by_name
        spread_path_index[fragment_name] = len(spread_path)
        get_fragment = self.context.get_fragment

        for spread_node in spread_nodes:
            spread_name = spread_node.name.value
            cycle_index = spread_path_index.get(spread_name)

            if cycle_index is None:
                spread_fragment = get_fragment(spread_name)
                if spread_fragment:
                    spread_path.append(spread_node)
                    self.detect_cycle_recursive(spread_fragment)
                    spread_path.pop()
            else:
                # Reserve the last location for the spread that closes the cycle.
                end = cycle_index + MAX_CYCLE_NODES - 1
                via = spread_path[cycle_index:end]
                truncated = len(spread_path) > end
                via_path = ", ".join(f"'{s.name.value}'" for s in via)
                self.report_error(
                    GraphQLError(
                        f"Cannot spread fragment '{spread_name}' within itself"
                        + (f" via {via_path}" if via_path else "")
                        + (", ..." if truncated else "."),
                        [*via, spread_node],
                    )
                )

        del spread_path_index[fragment_name]
