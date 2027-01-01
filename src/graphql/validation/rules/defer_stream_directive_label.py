"""Defer stream directive label rule"""

from typing import Any

from ...error import GraphQLError
from ...language import (
    BooleanValueNode,
    DirectiveNode,
    FieldNode,
    FragmentSpreadNode,
    InlineFragmentNode,
    Node,
    NullValueNode,
    OperationDefinitionNode,
    SelectionSetNode,
    StringValueNode,
)
from ...type import (
    GraphQLDeferDirective,
    GraphQLIncludeDirective,
    GraphQLSkipDirective,
    GraphQLStreamDirective,
)
from . import ASTValidationRule, ValidationContext

__all__ = ["DeferStreamDirectiveLabel"]


def _get_argument_value(node: DirectiveNode, name: str) -> Any:
    for argument in node.arguments or ():
        if argument.name.value == name:
            return argument.value
    return None


def _is_statically_disabled(node: DirectiveNode) -> bool:
    """Check whether a @defer/@stream directive is disabled with ``if: false``."""
    if_value = _get_argument_value(node, "if")
    return isinstance(if_value, BooleanValueNode) and not if_value.value


def _selection_is_statically_skipped(directives: Any) -> bool:
    """Check whether @skip/@include statically skip a selection."""
    for directive in directives or ():
        if_value = _get_argument_value(directive, "if")
        if not isinstance(if_value, BooleanValueNode):
            continue
        if directive.name.value == GraphQLSkipDirective.name and if_value.value:
            return True
        if directive.name.value == GraphQLIncludeDirective.name and not if_value.value:
            return True
    return False


class DeferStreamDirectiveLabel(ASTValidationRule):
    """Defer and stream directive labels are unique

    A GraphQL document is only valid if defer and stream directives' label argument
    is static and unique within each operation. Labels of directives that are
    statically disabled or skipped do not count, and a label inside a fragment
    counts once for every time the fragment is spread in the operation.

    :param context: The validation context used while checking the document.

    >>> from graphql import build_schema, parse, validate
    >>> from graphql.validation import DeferStreamDirectiveLabel
    >>> schema = build_schema('type Query { friends: [String] }')
    >>> document = parse(
    ...     '{ friends @stream(label: "friends")'
    ...     ' other: friends @stream(label: "friends") }'
    ... )
    >>> errors = validate(schema, document, [DeferStreamDirectiveLabel])
    >>> print(errors[0].message)
    Defer/Stream directive label argument must be unique.
    >>> document = parse(
    ...     '{ friends @stream(label: "friends")'
    ...     ' other: friends @stream(label: "otherFriends") }'
    ... )
    >>> validate(schema, document, [DeferStreamDirectiveLabel])
    []
    """

    def __init__(self, context: ValidationContext) -> None:
        super().__init__(context)

    def enter_operation_definition(
        self, operation: OperationDefinitionNode, *_args: Any
    ) -> None:
        """Called when entering an operation definition node.

        :meta private:
        """
        known_labels: dict[str, DirectiveNode] = {}
        self._collect_labels(operation.selection_set, known_labels, frozenset())

    def _collect_labels(
        self,
        selection_set: SelectionSetNode,
        known_labels: dict[str, DirectiveNode],
        visited_fragments: frozenset[str],
    ) -> None:
        for selection in selection_set.selections:
            if _selection_is_statically_skipped(selection.directives):
                continue
            for directive in selection.directives or ():
                if directive.name.value not in (
                    GraphQLDeferDirective.name,
                    GraphQLStreamDirective.name,
                ) or _is_statically_disabled(directive):
                    continue
                label_value = _get_argument_value(directive, "label")
                if not isinstance(label_value, StringValueNode):
                    continue
                label_name = label_value.value
                if label_name in known_labels:
                    self.report_error(
                        GraphQLError(
                            "Defer/Stream directive label argument must be unique.",
                            [known_labels[label_name], directive],
                        ),
                    )
                else:
                    known_labels[label_name] = directive
            if isinstance(selection, FragmentSpreadNode):
                fragment_name = selection.name.value
                if fragment_name in visited_fragments:
                    continue
                fragment = self.context.get_fragment(fragment_name)
                if fragment:
                    self._collect_labels(
                        fragment.selection_set,
                        known_labels,
                        visited_fragments | {fragment_name},
                    )
            elif isinstance(selection, (FieldNode, InlineFragmentNode)) and (
                selection.selection_set
            ):
                self._collect_labels(
                    selection.selection_set, known_labels, visited_fragments
                )

    def enter_directive(
        self,
        node: DirectiveNode,
        _key: Any,
        _parent: Any,
        _path: Any,
        _ancestors: list[Node],
    ) -> None:
        """Called when entering a directive node.

        :meta private:
        """
        if node.name.value not in (
            GraphQLDeferDirective.name,
            GraphQLStreamDirective.name,
        ):
            return
        label_value = _get_argument_value(node, "label")
        if label_value is None or isinstance(
            label_value, (NullValueNode, StringValueNode)
        ):
            return
        self.report_error(
            GraphQLError(
                f"{node.name.value.capitalize()} directive label argument"
                " must be a static string.",
                node,
            ),
        )
