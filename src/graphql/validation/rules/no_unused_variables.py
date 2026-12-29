"""No unused variables rule"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ...error import GraphQLError
from ...pyutils import truncate_string
from . import ValidationRule

if TYPE_CHECKING:
    from ...language import FragmentDefinitionNode, OperationDefinitionNode

__all__ = ["NoUnusedVariablesRule"]


class NoUnusedVariablesRule(ValidationRule):
    """No unused variables

    A GraphQL operation is only valid if all variables defined by an operation are used,
    either directly or within a spread fragment.

    See https://spec.graphql.org/draft/#sec-All-Variables-Used

    :param context: The validation context used while checking the document.

    >>> from graphql import build_schema, parse, validate
    >>> from graphql.validation import NoUnusedVariablesRule
    >>> schema = build_schema('type Query { field(arg: ID): String name: String }')
    >>> document = parse('query ($id: ID) { name }')
    >>> errors = validate(schema, document, [NoUnusedVariablesRule])
    >>> print(errors[0].message)
    Variable '$id' is never used.
    >>> document = parse('query ($id: ID) { field(arg: $id) }')
    >>> validate(schema, document, [NoUnusedVariablesRule])
    []
    """

    def enter_fragment_definition(
        self, fragment: FragmentDefinitionNode, *_args: Any
    ) -> None:
        """Called when entering a fragment definition node.

        :meta private:
        """
        variable_definitions = fragment.variable_definitions
        if not variable_definitions:
            return

        usages = self.context.get_variable_usages(fragment)
        argument_name_used = {usage.node.name.value for usage in usages}
        for var_def in variable_definitions:
            arg_name = var_def.variable.name.value
            if arg_name not in argument_name_used:
                self.report_error(
                    GraphQLError(
                        f"Variable '${truncate_string(arg_name)}' is never used"
                        f" in fragment '{truncate_string(fragment.name.value)}'.",
                        var_def,
                    )
                )

    def enter_operation_definition(
        self, operation: OperationDefinitionNode, *_args: Any
    ) -> None:
        """Called when entering an operation definition node.

        :meta private:
        """
        variable_definitions = operation.variable_definitions
        if not variable_definitions:
            return

        usages = self.context.get_recursive_variable_usages(operation)
        operation_variable_name_used = {
            usage.node.name.value
            for usage in usages
            if not usage.fragment_variable_definition
        }

        for variable_def in variable_definitions:
            variable_name = variable_def.variable.name.value
            if variable_name not in operation_variable_name_used:
                printed_name = truncate_string(variable_name)
                self.report_error(
                    GraphQLError(
                        f"Variable '${printed_name}' is never used"
                        f" in operation '{truncate_string(operation.name.value)}'."
                        if operation.name
                        else f"Variable '${printed_name}' is never used.",
                        variable_def,
                    )
                )
