"""No deprecated rule"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ....error import GraphQLError
from ....type import get_named_type, is_input_object_type
from .. import ValidationRule

if TYPE_CHECKING:
    from ....language import ArgumentNode, EnumValueNode, FieldNode, ObjectFieldNode

__all__ = ["NoDeprecatedCustomRule"]


class NoDeprecatedCustomRule(ValidationRule):
    """No deprecated

    A GraphQL document is only valid if all selected fields and all used enum values
    have not been deprecated.

    Note: This rule is optional and is not part of the Validation section of the GraphQL
    Specification. The main purpose of this rule is detection of deprecated usages and
    not necessarily to forbid their use when querying a service.

    :param context: The validation context used while checking the document.

    >>> from graphql import (
    ...     GraphQLField, GraphQLObjectType, GraphQLSchema, GraphQLString,
    ...     parse, validate)
    >>> from graphql.validation import NoDeprecatedCustomRule
    >>> schema = GraphQLSchema(
    ...     query=GraphQLObjectType('Query', {
    ...         'name': GraphQLField(GraphQLString),
    ...         'oldName': GraphQLField(
    ...             GraphQLString, deprecation_reason='Use name instead.'),
    ...     }))
    >>> document = parse('{ oldName }')
    >>> errors = validate(schema, document, [NoDeprecatedCustomRule])
    >>> print(errors[0].message)
    The field Query.oldName is deprecated. Use name instead.
    >>> document = parse('{ name }')
    >>> validate(schema, document, [NoDeprecatedCustomRule])
    []
    """

    def enter_field(self, node: FieldNode, *_args: Any) -> None:
        """Called when entering a field node.

        :meta private:
        """
        context = self.context
        field_def = context.get_field_def()
        if field_def:
            deprecation_reason = field_def.deprecation_reason
            if deprecation_reason is not None:
                parent_type = context.get_parent_type()
                self.report_error(
                    GraphQLError(
                        f"The field {parent_type}.{node.name.value}"
                        f" is deprecated. {deprecation_reason}",
                        node,
                    )
                )

    def enter_argument(
        self,
        node: ArgumentNode,
        _key: Any,
        _parent: Any,
        _path: Any,
        ancestors: list[Any],
    ) -> None:
        """Called when entering an argument node.

        :meta private:
        """
        context = self.context
        arg_def = context.get_argument()
        if arg_def:
            deprecation_reason = arg_def.deprecation_reason
            if deprecation_reason is not None:
                directive_def = context.get_directive()
                arg_name = node.name.value
                if directive_def is None:
                    parent_type = context.get_parent_type()
                    # a schema built in code has no AST nodes to take the name from
                    field_name = ancestors[-1].name.value
                    self.report_error(
                        GraphQLError(
                            f"The argument '{parent_type}.{field_name}({arg_name}:)'"
                            f" is deprecated. {deprecation_reason}",
                            node,
                        )
                    )
                else:
                    self.report_error(
                        GraphQLError(
                            f"The argument '@{directive_def.name}({arg_name}:)'"
                            f" is deprecated. {deprecation_reason}",
                            node,
                        )
                    )

    def enter_object_field(self, node: ObjectFieldNode, *_args: Any) -> None:
        """Called when entering an object field node.

        :meta private:
        """
        context = self.context
        input_object_def = get_named_type(context.get_parent_input_type())
        if is_input_object_type(input_object_def):
            input_field_def = input_object_def.fields.get(node.name.value)
            if input_field_def:
                deprecation_reason = input_field_def.deprecation_reason
                if deprecation_reason is not None:
                    field_name = node.name.value
                    input_object_name = input_object_def.name
                    self.report_error(
                        GraphQLError(
                            f"The input field {input_object_name}.{field_name}"
                            f" is deprecated. {deprecation_reason}",
                            node,
                        )
                    )

    def enter_enum_value(self, node: EnumValueNode, *_args: Any) -> None:
        """Called when entering an enum value node.

        :meta private:
        """
        context = self.context
        enum_value_def = context.get_enum_value()
        if enum_value_def:
            deprecation_reason = enum_value_def.deprecation_reason
            if deprecation_reason is not None:  # pragma: no branch
                enum_type_def = get_named_type(context.get_input_type())
                enum_type_name = enum_type_def.name  # type: ignore
                self.report_error(
                    GraphQLError(
                        f"The enum value '{enum_type_name}.{node.value}'"
                        f" is deprecated. {deprecation_reason}",
                        node,
                    )
                )
