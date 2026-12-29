"""Known directives rule"""

from __future__ import annotations

from typing import Any, cast

from ...error import GraphQLError
from ...language import (
    DirectiveDefinitionNode,
    DirectiveExtensionNode,
    DirectiveLocation,
    DirectiveNode,
    Node,
    OperationDefinitionNode,
)
from ...type import specified_directives
from . import ASTValidationRule, SDLValidationContext, ValidationContext

__all__ = ["KnownDirectivesRule"]


class KnownDirectivesRule(ASTValidationRule):
    """Known directives

    A GraphQL document is only valid if all ``@directives`` are known by the schema and
    legally positioned.

    See https://spec.graphql.org/draft/#sec-Directives-Are-Defined

    :param context: The validation context used while checking the document.

    >>> from graphql import build_schema, parse, validate
    >>> from graphql.validation import KnownDirectivesRule
    >>> schema = build_schema('type Query { name: String }')
    >>> document = parse('{ name @unknown }')
    >>> errors = validate(schema, document, [KnownDirectivesRule])
    >>> print(errors[0].message)
    Unknown directive '@unknown'.
    >>> document = parse('{ name @include(if: true) }')
    >>> validate(schema, document, [KnownDirectivesRule])
    []
    """

    context: ValidationContext | SDLValidationContext
    """The validation context used while checking the document."""

    def __init__(self, context: ValidationContext | SDLValidationContext) -> None:
        super().__init__(context)
        locations_map: dict[str, set[DirectiveLocation]] = {}

        schema = context.schema
        defined_directives = (
            schema.directives if schema else cast("list", specified_directives)
        )
        for directive in defined_directives:
            locations_map[directive.name] = set(directive.locations)
        ast_definitions = context.document.definitions
        for def_ in ast_definitions:
            if isinstance(def_, DirectiveDefinitionNode):
                locations_map[def_.name.value] = {
                    DirectiveLocation[name.value] for name in def_.locations
                }
        self.locations_map = locations_map

    def enter_directive_extension(
        self, node: DirectiveExtensionNode, *_args: Any
    ) -> None:
        """Called when entering a directive extension node.

        :meta private:
        """
        name = node.name.value
        if name not in self.locations_map:
            self.report_error(
                GraphQLError(
                    f"Cannot extend directive '@{name}' because it is not defined.",
                    node.name,
                )
            )

    def enter_directive(
        self,
        node: DirectiveNode,
        _key: Any,
        _parent: Any,
        _path: Any,
        ancestors: list[Node],
    ) -> None:
        """Called when entering a directive node.

        :meta private:
        """
        name = node.name.value
        locations = self.locations_map.get(name)
        if locations:
            candidate_location = get_directive_location_for_ast_path(ancestors)
            if candidate_location and candidate_location not in locations:
                self.report_error(
                    GraphQLError(
                        f"Directive '@{name}'"
                        f" may not be used on {candidate_location.value}.",
                        node,
                    )
                )
        else:
            self.report_error(GraphQLError(f"Unknown directive '@{name}'.", node))


_operation_location = {
    "query": DirectiveLocation.QUERY,
    "mutation": DirectiveLocation.MUTATION,
    "subscription": DirectiveLocation.SUBSCRIPTION,
}

_directive_location = {
    "field": DirectiveLocation.FIELD,
    "fragment_spread": DirectiveLocation.FRAGMENT_SPREAD,
    "inline_fragment": DirectiveLocation.INLINE_FRAGMENT,
    "fragment_definition": DirectiveLocation.FRAGMENT_DEFINITION,
    "schema_definition": DirectiveLocation.SCHEMA,
    "schema_extension": DirectiveLocation.SCHEMA,
    "scalar_type_definition": DirectiveLocation.SCALAR,
    "scalar_type_extension": DirectiveLocation.SCALAR,
    "object_type_definition": DirectiveLocation.OBJECT,
    "object_type_extension": DirectiveLocation.OBJECT,
    "field_definition": DirectiveLocation.FIELD_DEFINITION,
    "interface_type_definition": DirectiveLocation.INTERFACE,
    "interface_type_extension": DirectiveLocation.INTERFACE,
    "union_type_definition": DirectiveLocation.UNION,
    "union_type_extension": DirectiveLocation.UNION,
    "enum_type_definition": DirectiveLocation.ENUM,
    "enum_type_extension": DirectiveLocation.ENUM,
    "enum_value_definition": DirectiveLocation.ENUM_VALUE,
    "input_object_type_definition": DirectiveLocation.INPUT_OBJECT,
    "input_object_type_extension": DirectiveLocation.INPUT_OBJECT,
    "directive_definition": DirectiveLocation.DIRECTIVE_DEFINITION,
    "directive_extension": DirectiveLocation.DIRECTIVE_DEFINITION,
}


def get_directive_location_for_ast_path(
    ancestors: list[Node],
) -> DirectiveLocation | None:
    applied_to = ancestors[-1]
    if not isinstance(applied_to, Node):  # pragma: no cover
        msg = "Unexpected error in directive."
        raise TypeError(msg)
    kind = applied_to.kind
    if kind == "operation_definition":
        applied_to = cast("OperationDefinitionNode", applied_to)
        return _operation_location[applied_to.operation.value]
    if kind == "input_value_definition":
        parent_node = ancestors[-3]
        return (
            DirectiveLocation.INPUT_FIELD_DEFINITION
            if parent_node.kind
            in ("input_object_type_definition", "input_object_type_extension")
            else DirectiveLocation.ARGUMENT_DEFINITION
        )
    if kind == "variable_definition":
        parent_node = ancestors[-3]
        return (
            DirectiveLocation.VARIABLE_DEFINITION
            if parent_node.kind == "operation_definition"
            else DirectiveLocation.FRAGMENT_VARIABLE_DEFINITION
        )
    return _directive_location.get(kind)
