"""Possible type extension rule"""

from __future__ import annotations

import re
from functools import partial
from itertools import chain
from typing import Any

from ...error import GraphQLError
from ...language import (
    InputObjectTypeExtensionNode,
    TypeDefinitionNode,
    TypeExtensionNode,
)
from ...pyutils import did_you_mean, inspect, suggestion_list
from ...type import (
    GraphQLOneOfDirective,
    is_enum_type,
    is_input_object_type,
    is_interface_type,
    is_object_type,
    is_scalar_type,
    is_union_type,
)
from . import SDLValidationContext, SDLValidationRule

__all__ = ["PossibleTypeExtensionsRule"]


class PossibleTypeExtensionsRule(SDLValidationRule):
    """Possible type extension

    A type extension is only valid if the type is defined and has the same kind.
    Input object extensions cannot apply the ``@oneOf`` directive.

    :param context: The validation context used while checking the document.

    >>> from graphql import build_schema
    >>> from graphql.validation import PossibleTypeExtensionsRule
    >>> from graphql.validation.specified_rules import specified_sdl_rules
    >>> PossibleTypeExtensionsRule in specified_sdl_rules
    True
    >>> sdl = 'extend type Missing { name: String } type Query { name: String }'
    >>> build_schema(sdl)
    Traceback (most recent call last):
    ...
    TypeError: Cannot extend type 'Missing' because it is not defined.
    >>> sdl = 'type Query { name: String } extend type Query { other: String }'
    >>> schema = build_schema(sdl)
    """

    def __init__(self, context: SDLValidationContext) -> None:
        super().__init__(context)
        self.schema = context.schema
        self.defined_types = {
            def_.name.value: def_
            for def_ in context.document.definitions
            if isinstance(def_, TypeDefinitionNode)
        }

    def check_extension(self, node: TypeExtensionNode, *_args: Any) -> None:
        """Check that a type extension extends a defined type of the same kind.

        :meta private:
        """
        schema = self.schema
        type_name = node.name.value
        def_node = self.defined_types.get(type_name)
        existing_type = schema.get_type(type_name) if schema else None

        expected_kind: str | None
        if def_node:
            expected_kind = def_kind_to_ext_kind(def_node.kind)
        elif existing_type:
            expected_kind = type_to_ext_kind(existing_type)
        else:
            expected_kind = None

        if expected_kind:
            if expected_kind != node.kind:
                kind_str = extension_kind_to_type_name(node.kind)
                self.report_error(
                    GraphQLError(
                        f"Cannot extend non-{kind_str} type '{type_name}'.",
                        [def_node, node] if def_node else node,
                    )
                )
        else:
            suggestion = ""
            if not self.context.hide_suggestions:
                suggestion = did_you_mean(
                    suggestion_list(
                        type_name,
                        chain(self.defined_types, schema.type_map if schema else ()),
                        self.context.suggestion_budget,
                    )
                )
            self.report_error(
                GraphQLError(
                    f"Cannot extend type '{type_name}' because it is not defined."
                    + suggestion,
                    node.name,
                )
            )

    enter_scalar_type_extension = enter_object_type_extension = check_extension
    enter_interface_type_extension = enter_union_type_extension = check_extension
    enter_enum_type_extension = check_extension

    def enter_input_object_type_extension(
        self, node: InputObjectTypeExtensionNode, *_args: Any
    ) -> None:
        """Called when entering an input object type extension node.

        :meta private:
        """
        self.check_extension(node)
        for directive in node.directives or ():
            if directive.name.value == GraphQLOneOfDirective.name:
                self.report_error(
                    GraphQLError(
                        "Directive '@oneOf' cannot be used"
                        " on an input object type extension.",
                        directive,
                    )
                )
                break


def_kind_to_ext_kind = partial(re.compile("(?<=_type_)definition$").sub, "extension")


def type_to_ext_kind(type_: Any) -> str:
    if is_scalar_type(type_):
        return "scalar_type_extension"
    if is_object_type(type_):
        return "object_type_extension"
    if is_interface_type(type_):
        return "interface_type_extension"
    if is_union_type(type_):
        return "union_type_extension"
    if is_enum_type(type_):
        return "enum_type_extension"
    if is_input_object_type(type_):
        return "input_object_type_extension"

    # Not reachable. All possible types have been considered.
    msg = f"Unexpected type: {inspect(type_)}."  # pragma: no cover
    raise TypeError(msg)  # pragma: no cover


_type_names_for_extension_kinds = {
    "scalar_type_extension": "scalar",
    "object_type_extension": "object",
    "interface_type_extension": "interface",
    "union_type_extension": "union",
    "enum_type_extension": "enum",
    "input_object_type_extension": "input object",
}


def extension_kind_to_type_name(kind: str) -> str:
    return _type_names_for_extension_kinds.get(kind, "unknown type")
