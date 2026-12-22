"""Unique variable names rule"""

from __future__ import annotations

from operator import attrgetter
from typing import TYPE_CHECKING, Any

from ...error import GraphQLError
from ...pyutils import group_by
from . import ASTValidationRule

if TYPE_CHECKING:
    from collections.abc import Collection

    from ...language import (
        FragmentDefinitionNode,
        OperationDefinitionNode,
        VariableDefinitionNode,
    )

__all__ = ["UniqueVariableNamesRule"]


class UniqueVariableNamesRule(ASTValidationRule):
    """Unique variable names

    A GraphQL operation or fragment is only valid if all its variables are uniquely
    named.

    :param context: The validation context used while checking the document.

    >>> from graphql import build_schema, parse, validate
    >>> from graphql.validation import UniqueVariableNamesRule
    >>> schema = build_schema('type Query { field(arg: ID): String }')
    >>> document = parse('query ($id: ID, $id: ID) { field(arg: $id) }')
    >>> errors = validate(schema, document, [UniqueVariableNamesRule])
    >>> print(errors[0].message)
    There can be only one variable named '$id'.
    >>> document = parse('query ($id: ID) { field(arg: $id) }')
    >>> validate(schema, document, [UniqueVariableNamesRule])
    []
    """

    def enter_operation_definition(
        self, node: OperationDefinitionNode, *_args: Any
    ) -> None:
        """Called when entering an operation definition node.

        :meta private:
        """
        self.check_variable_uniqueness(node.variable_definitions)

    def enter_fragment_definition(
        self, node: FragmentDefinitionNode, *_args: Any
    ) -> None:
        """Called when entering a fragment definition node.

        :meta private:
        """
        self.check_variable_uniqueness(node.variable_definitions)

    def check_variable_uniqueness(
        self, variable_definitions: Collection[VariableDefinitionNode] | None
    ) -> None:
        """Report variables with the same name.

        :meta private:
        """
        seen_variable_definitions = group_by(
            variable_definitions or (), attrgetter("variable.name.value")
        )

        for variable_name, variable_nodes in seen_variable_definitions.items():
            if len(variable_nodes) > 1:
                self.report_error(
                    GraphQLError(
                        f"There can be only one variable named '${variable_name}'.",
                        [node.variable.name for node in variable_nodes],
                    )
                )
