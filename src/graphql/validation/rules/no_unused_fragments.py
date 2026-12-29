"""No unused fragments rule"""

from __future__ import annotations

from typing import Any

from ...error import GraphQLError
from ...language import SKIP, FragmentDefinitionNode, VisitorAction
from . import ASTValidationContext, ASTValidationRule

__all__ = ["NoUnusedFragmentsRule"]


class NoUnusedFragmentsRule(ASTValidationRule):
    """No unused fragments

    A GraphQL document is only valid if all fragment definitions are spread within
    operations, or spread within other fragments spread within operations.

    See https://spec.graphql.org/draft/#sec-Fragments-Must-Be-Used

    :param context: The validation context used while checking the document.

    >>> from graphql import build_schema, parse, validate
    >>> from graphql.validation import NoUnusedFragmentsRule
    >>> schema = build_schema('type Query { name: String }')
    >>> document = parse('fragment Unused on Query { name } query { name }')
    >>> errors = validate(schema, document, [NoUnusedFragmentsRule])
    >>> print(errors[0].message)
    Fragment 'Unused' is never used.
    >>> document = parse('fragment Used on Query { name } query { ...Used }')
    >>> validate(schema, document, [NoUnusedFragmentsRule])
    []
    """

    def __init__(self, context: ASTValidationContext) -> None:
        super().__init__(context)
        self.fragment_defs: list[FragmentDefinitionNode] = []

    def enter_fragment_definition(
        self, node: FragmentDefinitionNode, *_args: Any
    ) -> VisitorAction:
        """Called when entering a fragment definition node.

        :meta private:
        """
        self.fragment_defs.append(node)
        return SKIP

    def leave_document(self, *_args: Any) -> None:
        """Called when leaving a document node.

        :meta private:
        """
        fragment_defs = self.fragment_defs
        if not fragment_defs:
            return
        context = self.context
        used_fragments = context.get_recursively_referenced_fragments_for_operations()
        # Each reachable definition appears only once.
        if len(used_fragments) == len(fragment_defs):
            return
        used_names = {fragment.name.value for fragment in used_fragments}
        for fragment_def in fragment_defs:
            frag_name = fragment_def.name.value
            if frag_name not in used_names:
                self.report_error(
                    GraphQLError(f"Fragment '{frag_name}' is never used.", fragment_def)
                )
