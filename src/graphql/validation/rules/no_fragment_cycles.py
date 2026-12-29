"""No fragment cycles rule"""

from __future__ import annotations

from typing import Any

from ...error import GraphQLError
from ...language import SKIP, FragmentDefinitionNode, VisitorAction
from ...pyutils import truncate_string
from ..get_fragment_graph import get_fragment_graph
from . import ASTValidationRule

__all__ = ["NoFragmentCyclesRule"]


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

    @staticmethod
    def enter_operation_definition(*_args: Any) -> VisitorAction:
        return SKIP

    def enter_fragment_definition(
        self, node: FragmentDefinitionNode, *_args: Any
    ) -> VisitorAction:
        """Called when entering a fragment definition node.

        :meta private:
        """
        cycles = get_fragment_graph(self.context).cycles_by_root.get(node, ())
        for spread, via, truncated in cycles:
            spread_name = truncate_string(spread.name.value)
            via_path = ", ".join(f"'{truncate_string(s.name.value)}'" for s in via)
            self.report_error(
                GraphQLError(
                    f"Cannot spread fragment '{spread_name}' within itself"
                    + (f" via {via_path}" if via_path else "")
                    + (", ..." if truncated else "."),
                    [*via, spread],
                )
            )
        return SKIP
