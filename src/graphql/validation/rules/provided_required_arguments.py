"""Provided required arguments on directives rule"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from ...error import GraphQLError
from ...language import (
    SKIP,
    DirectiveDefinitionNode,
    DirectiveNode,
    FieldNode,
    FragmentSpreadNode,
    InputValueDefinitionNode,
    NonNullTypeNode,
    TypeNode,
    VariableDefinitionNode,
    VisitorAction,
)
from ...language.printer import print_for_error
from ...pyutils import RefMap, truncate_string
from ...type import (
    GraphQLArgument,
    get_named_type,
    is_introspection_type,
    is_required_argument,
    is_type,
    specified_directives,
)
from . import ASTValidationRule, SDLValidationContext, ValidationContext

if TYPE_CHECKING:
    from ...utilities.type_info import FragmentSignature

__all__ = ["ProvidedRequiredArgumentsOnDirectivesRule", "ProvidedRequiredArgumentsRule"]


class ProvidedRequiredArgumentsOnDirectivesRule(ASTValidationRule):
    """Provided required arguments on directives

    A directive is only valid if all required (non-null without a default value)
    arguments have been provided.

    For internal use only.
    """

    context: ValidationContext | SDLValidationContext
    """The validation context used while checking the document."""

    def __init__(self, context: ValidationContext | SDLValidationContext) -> None:
        super().__init__(context)
        required_args_map: dict[
            str, dict[str, GraphQLArgument | InputValueDefinitionNode]
        ] = {}

        schema = context.schema
        defined_directives = schema.directives if schema else specified_directives
        for directive in cast("list", defined_directives):
            required_args_map[directive.name] = {
                name: arg
                for name, arg in directive.args.items()
                if is_required_argument(arg)
            }

        ast_definitions = context.document.definitions
        for def_ in ast_definitions:
            if isinstance(def_, DirectiveDefinitionNode):
                required_args_map[def_.name.value] = {
                    arg.name.value: arg
                    for arg in filter(is_required_argument_node, def_.arguments or ())
                }

        self.required_args_map = required_args_map

    def leave_directive(self, directive_node: DirectiveNode, *_args: Any) -> None:
        # Validate on leave to allow for deeper errors to appear first.
        directive_name = directive_node.name.value
        required_args = self.required_args_map.get(directive_name)
        if required_args:
            arg_nodes = directive_node.arguments or ()
            arg_node_set = {arg.name.value for arg in arg_nodes}
            for arg_name in required_args:
                if arg_name not in arg_node_set:
                    arg_type = required_args[arg_name].type
                    arg_type_str = (
                        str(arg_type)
                        if is_type(arg_type)
                        else print_for_error(cast("TypeNode", arg_type))
                    )
                    self.report_error(
                        GraphQLError(
                            f"Argument '@{truncate_string(directive_name)}"
                            f"({truncate_string(arg_name)}:)'"
                            f" of type '{arg_type_str}' is required,"
                            " but it was not provided.",
                            directive_node,
                        )
                    )


class ProvidedRequiredArgumentsRule(ProvidedRequiredArgumentsOnDirectivesRule):
    """Provided required arguments

    A field or directive is only valid if all required (non-null without a default
    value) field arguments have been provided.

    :param context: The validation context used while checking the document.

    >>> from graphql import build_schema, parse, validate
    >>> from graphql.validation import ProvidedRequiredArgumentsRule
    >>> schema = build_schema('type Query { field(required: String!): String }')
    >>> document = parse('{ field }')
    >>> errors = validate(schema, document, [ProvidedRequiredArgumentsRule])
    >>> print(errors[0].message)
    Argument 'Query.field(required:)' of type 'String!' is required, but it was not
    provided.
    >>> document = parse('{ field(required: "x") }')
    >>> validate(schema, document, [ProvidedRequiredArgumentsRule])
    []
    """

    context: ValidationContext
    """The validation context used while checking the document."""

    def __init__(self, context: ValidationContext) -> None:
        super().__init__(context)
        self.required_args_by_fragment: RefMap[
            FragmentSignature, list[tuple[str, VariableDefinitionNode]]
        ] = RefMap()

    def leave_field(self, field_node: FieldNode, *_args: Any) -> VisitorAction:
        # Validate on leave to allow for deeper errors to appear first.
        """Called when leaving a field node.

        :meta private:
        """
        field_def = self.context.get_field_def()
        if not field_def or not field_def.args:
            return SKIP
        arg_nodes = field_node.arguments or ()

        arg_node_map = {arg.name.value: arg for arg in arg_nodes}
        for arg_name, arg_def in field_def.args.items():
            arg_node = arg_node_map.get(arg_name)
            if not arg_node and is_required_argument(arg_def):
                field_type = get_named_type(self.context.get_type())
                if field_type and is_introspection_type(field_type):
                    parent_type_str = "<meta>."
                else:
                    parent_type = self.context.get_parent_type()
                    parent_type_str = f"{parent_type}." if parent_type else ""
                self.report_error(
                    GraphQLError(
                        f"Argument '{parent_type_str}{field_node.name.value}"
                        f"({arg_name}:)' of type '{arg_def.type}' is required,"
                        " but it was not provided.",
                        field_node,
                    )
                )

        return None

    def leave_fragment_spread(
        self, spread_node: FragmentSpreadNode, *_args: Any
    ) -> VisitorAction:
        """Called when leaving a fragment spread node.

        :meta private:
        """
        # Validate on leave to allow for deeper errors to appear first.
        fragment_signature = self.context.get_fragment_signature()
        if not fragment_signature:
            return SKIP

        required_args = self.required_args_by_fragment.get(fragment_signature)
        if required_args is None:
            required_args = [
                (var_name, variable_definition)
                for var_name, variable_definition in (
                    fragment_signature.variable_definitions.items()
                )
                if is_required_argument_node(variable_definition)
            ]
            self.required_args_by_fragment[fragment_signature] = required_args

        provided_args = {arg.name.value for arg in spread_node.arguments or ()}
        for var_name, variable_definition in required_args:
            if var_name not in provided_args:
                arg_type_str = print_for_error(variable_definition.type)
                self.report_error(
                    GraphQLError(
                        f"Fragment '{truncate_string(spread_node.name.value)}' argument"
                        f" '{truncate_string(var_name)}' of type '{arg_type_str}'"
                        " is required, but it was not provided.",
                        spread_node,
                    )
                )

        return None


def is_required_argument_node(
    arg: InputValueDefinitionNode | VariableDefinitionNode,
) -> bool:
    return isinstance(arg.type, NonNullTypeNode) and arg.default_value is None
