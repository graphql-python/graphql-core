"""Variables in allowed position rule"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ...error import GraphQLError
from ...language import (
    FragmentDefinitionNode,
    NullValueNode,
    OperationDefinitionNode,
    ValueNode,
)
from ...pyutils import Undefined, truncate_string
from ...type import (
    GraphQLSchema,
    GraphQLType,
    get_named_type,
    is_input_object_type,
    is_non_null_type,
    is_nullable_type,
)
from ...utilities import is_type_sub_type_of, type_from_ast
from . import ValidationContext, ValidationRule

if TYPE_CHECKING:
    from ..validation_context import VariableUsage

__all__ = ["VariablesInAllowedPositionRule"]


class VariablesInAllowedPositionRule(ValidationRule):
    """Variables in allowed position

    Variable usages must be compatible with the arguments they are passed to.

    See https://spec.graphql.org/draft/#sec-All-Variable-Usages-are-Allowed

    :param context: The validation context used while checking the document.

    >>> from graphql import build_schema, parse, validate
    >>> from graphql.validation import VariablesInAllowedPositionRule
    >>> schema = build_schema('type Query { field(arg: ID!): String }')
    >>> document = parse('query ($id: String) { field(arg: $id) }')
    >>> errors = validate(schema, document, [VariablesInAllowedPositionRule])
    >>> print(errors[0].message)
    Variable '$id' of type 'String' used in position expecting type 'ID!'.
    >>> document = parse('query ($id: ID!) { field(arg: $id) }')
    >>> validate(schema, document, [VariablesInAllowedPositionRule])
    []
    """

    def __init__(self, context: ValidationContext) -> None:
        super().__init__(context)
        # Determined once per document, but only if it is needed.
        self._has_fragment_variables: bool | None = None

    def has_fragment_variables(self) -> bool:
        """Check whether any fragment in the document declares variables.

        :meta private:
        """
        result = self._has_fragment_variables
        if result is None:
            result = self._has_fragment_variables = any(
                isinstance(definition, FragmentDefinitionNode)
                and definition.variable_definitions
                for definition in self.context.document.definitions
            )
        return result

    def leave_operation_definition(
        self, operation: OperationDefinitionNode, *_args: Any
    ) -> None:
        """Called when leaving an operation definition node.

        :meta private:
        """
        variable_definitions = operation.variable_definitions or ()
        if not variable_definitions and not self.has_fragment_variables():
            return

        var_def_map = {
            var_def.variable.name.value: var_def for var_def in variable_definitions
        }
        usages = self.context.get_recursive_variable_usages(operation)

        for usage in usages:
            node, type_ = usage.node, usage.type
            var_name = node.name.value
            var_def = usage.fragment_variable_definition or var_def_map.get(var_name)
            if var_def and type_:
                # A var type is allowed if it is the same or more strict (e.g. is a
                # subtype of) than the expected type. It can be more strict if the
                # variable type is non-null when the expected type is nullable. If both
                # are list types, the variable item type can be more strict than the
                # expected item type (contravariant).
                schema = self.context.schema
                var_type = type_from_ast(schema, var_def.type)
                if var_type and not allowed_variable_usage(
                    schema, var_type, var_def.default_value, type_, usage.default_value
                ):
                    self.report_error(
                        GraphQLError(
                            f"Variable '${truncate_string(var_name)}'"
                            f" of type '{var_type}' used in position"
                            f" expecting type '{type_}'.",
                            [var_def, node],
                        )
                    )

                if is_one_of_field_position(usage) and is_nullable_type(var_type):
                    self.report_error(
                        GraphQLError(
                            f"Variable '${truncate_string(var_name)}'"
                            f" is of type '{var_type}'"
                            " but must be non-nullable to be used for OneOf"
                            f" Input Object '{get_named_type(usage.parent_type)}'.",
                            [var_def, node],
                        )
                    )


def allowed_variable_usage(
    schema: GraphQLSchema,
    var_type: GraphQLType,
    var_default_value: ValueNode | None,
    location_type: GraphQLType,
    location_default_value: Any,
) -> bool:
    """Check for allowed variable usage.

    Returns True if the variable is allowed in the location it was found, including
    considering if default values exist for either the variable or the location at which
    it is located.

    OneOf Input Object Type fields are considered separately above to provide a more
    descriptive error message.
    """
    if is_non_null_type(location_type) and not is_non_null_type(var_type):
        has_non_null_variable_default_value = (
            var_default_value is not None
            and not isinstance(var_default_value, NullValueNode)
        )
        has_location_default_value = location_default_value is not Undefined
        if not has_non_null_variable_default_value and not has_location_default_value:
            return False
        nullable_location_type = location_type.of_type
        return is_type_sub_type_of(schema, var_type, nullable_location_type)
    return is_type_sub_type_of(schema, var_type, location_type)


def is_one_of_field_position(usage: VariableUsage) -> bool:
    """Check whether the variable is used directly as a field of a OneOf input."""
    parent_named_type = get_named_type(usage.parent_type)
    return (
        usage.is_object_field
        and is_input_object_type(parent_named_type)
        and parent_named_type.is_one_of
    )
