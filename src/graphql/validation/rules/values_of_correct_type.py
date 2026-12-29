"""Value literals of correct type rule"""

from typing import cast, Any, Mapping

from ...error import GraphQLError
from ...language import (
    BooleanValueNode,
    EnumValueNode,
    FloatValueNode,
    IntValueNode,
    NullValueNode,
    ListValueNode,
    ObjectFieldNode,
    ObjectValueNode,
    StringValueNode,
    ValueNode,
    VisitorAction,
    SKIP,
)
from ...language.printer import print_for_error
from ...pyutils import Undefined, truncate_string
from ...type import (
    GraphQLEnumType,
    GraphQLInputObjectType,
    GraphQLScalarType,
    get_named_type,
    get_nullable_type,
    is_input_object_type,
    is_leaf_type,
    is_list_type,
    is_non_null_type,
    is_required_input_field,
)
from ...type.definition import coerce_enum_input
from ...utilities.suggest_input_field import suggest_input_field
from . import ValidationContext, ValidationRule

__all__ = ["ValuesOfCorrectTypeRule"]


class ValuesOfCorrectTypeRule(ValidationRule):
    """Value literals of correct type

    A GraphQL document is only valid if all value literals are of the type expected at
    their position.

    See https://spec.graphql.org/draft/#sec-Values-of-Correct-Type

    :param context: The validation context used while checking the document.

    >>> from graphql import build_schema, parse, validate
    >>> from graphql.validation import ValuesOfCorrectTypeRule
    >>> schema = build_schema('type Query { count(limit: Int): Int }')
    >>> document = parse('{ count(limit: "many") }')
    >>> errors = validate(schema, document, [ValuesOfCorrectTypeRule])
    >>> print(errors[0].message)
    Int cannot represent non-integer value: "many"
    >>> document = parse('{ count(limit: 1) }')
    >>> validate(schema, document, [ValuesOfCorrectTypeRule])
    []
    """

    def enter_list_value(self, node: ListValueNode, *_args: Any) -> VisitorAction:
        """Called when entering a list value node.

        :meta private:
        """
        # Note: TypeInfo will traverse into a list's item type, so look to the parent
        # input type to check if it is a list.
        type_ = get_nullable_type(self.context.get_parent_input_type())  # type: ignore
        if not is_list_type(type_):
            self.is_valid_value_node(node)
            return SKIP  # Don't traverse further.
        return None

    def enter_object_value(self, node: ObjectValueNode, *_args: Any) -> VisitorAction:
        """Called when entering an object value node.

        :meta private:
        """
        type_ = get_named_type(self.context.get_input_type())
        if not is_input_object_type(type_):
            self.is_valid_value_node(node)
            return SKIP  # Don't traverse further.
        type_ = cast(GraphQLInputObjectType, type_)
        # Ensure every required field exists.
        field_node_map = {field.name.value: field for field in node.fields}
        for field_name, field_def in type_.fields.items():
            field_node = field_node_map.get(field_name)
            if not field_node and is_required_input_field(field_def):
                field_type = field_def.type
                self.report_error(
                    GraphQLError(
                        f"Field '{type_.name}.{field_name}' of required type"
                        f" '{field_type}' was not provided.",
                        node,
                    )
                )
        if type_.is_one_of:
            validate_one_of_input_object(self.context, node, type_, field_node_map)
        return None

    def enter_object_field(self, node: ObjectFieldNode, *_args: Any) -> None:
        """Called when entering an object field node.

        :meta private:
        """
        parent_type = get_named_type(self.context.get_parent_input_type())
        field_type = self.context.get_input_type()
        if not field_type and is_input_object_type(parent_type):
            parent_type = cast(GraphQLInputObjectType, parent_type)
            suggestion = suggest_input_field(
                parent_type.fields,
                node.name.value,
                self.context.hide_suggestions,
                self.context.suggestion_budget,
            )
            self.report_error(
                GraphQLError(
                    f"Field '{truncate_string(node.name.value)}'"
                    f" is not defined by type '{parent_type.name}'." + suggestion,
                    node,
                )
            )

    def enter_null_value(self, node: NullValueNode, *_args: Any) -> None:
        """Called when entering a null value node.

        :meta private:
        """
        type_ = self.context.get_input_type()
        if is_non_null_type(type_):
            self.report_error(
                GraphQLError(
                    f"Expected value of type '{type_}', found {print_for_error(node)}.",
                    node,
                )
            )

    def enter_enum_value(self, node: EnumValueNode, *_args: Any) -> None:
        """Called when entering an enum value node.

        :meta private:
        """
        self.is_valid_value_node(node)

    def enter_int_value(self, node: IntValueNode, *_args: Any) -> None:
        """Called when entering an int value node.

        :meta private:
        """
        self.is_valid_value_node(node)

    def enter_float_value(self, node: FloatValueNode, *_args: Any) -> None:
        """Called when entering a float value node.

        :meta private:
        """
        self.is_valid_value_node(node)

    # Descriptions are string values that would not validate according
    # to the below logic, but since (per the specification) descriptions must
    # not affect validation, they are ignored entirely when visiting the AST
    # and do not require special handling.
    # See https://spec.graphql.org/draft/#sec-Descriptions
    def enter_string_value(self, node: StringValueNode, *_args: Any) -> None:
        """Called when entering a string value node.

        :meta private:
        """
        self.is_valid_value_node(node)

    def enter_boolean_value(self, node: BooleanValueNode, *_args: Any) -> None:
        """Called when entering a boolean value node.

        :meta private:
        """
        self.is_valid_value_node(node)

    def is_valid_value_node(self, node: ValueNode) -> None:
        """Check whether this is a valid value node.

        Any value literal may be a valid representation of a Scalar, depending on that
        scalar type.

        :param node: the value node to check

        :meta private:
        """
        # Report any error at the full type expected by the location.
        location_type = self.context.get_input_type()
        if not location_type:
            return

        type_ = get_named_type(location_type)

        if not is_leaf_type(type_):
            self.report_error(
                GraphQLError(
                    f"Expected value of type '{location_type}',"
                    f" found {print_for_error(node)}.",
                    node,
                )
            )
            return

        # Scalars determine if a literal value is valid via `parse_literal()` which may
        # throw or return an invalid value to indicate failure.
        type_ = cast(GraphQLScalarType, type_)
        try:
            # The functions of scalars are user-provided with a fixed signature.
            if isinstance(type_, GraphQLEnumType):
                parse_result = coerce_enum_input(
                    type_.parse_literal,
                    node,
                    self.context.hide_suggestions,
                    self.context.suggestion_budget,
                    True,
                )
            else:
                parse_result = type_.parse_literal(node)
            if parse_result is Undefined:
                self.report_error(
                    GraphQLError(
                        f"Expected value of type '{location_type}',"
                        f" found {print_for_error(node)}.",
                        node,
                    )
                )
        except GraphQLError as error:
            self.report_error(error)
        except Exception as error:
            message = (
                f"Expected value of type '{location_type}',"
                f" found {print_for_error(node)}"
            )
            # The exception may be one that cannot be converted to a string.
            try:
                message += f"; {error}"
            except Exception:
                message += "."
            self.report_error(
                GraphQLError(
                    message,
                    node,
                    # Ensure a reference to the original error is maintained.
                    original_error=error,
                )
            )

        return


def validate_one_of_input_object(
    context: ValidationContext,
    node: ObjectValueNode,
    type_: GraphQLInputObjectType,
    field_node_map: Mapping[str, ObjectFieldNode],
) -> None:
    keys = list(field_node_map)
    is_not_exactly_one_filed = len(keys) != 1

    if is_not_exactly_one_filed:
        context.report_error(
            GraphQLError(
                f"OneOf Input Object '{type_.name}' must specify exactly one key.",
                node,
            )
        )
        return

    object_field_node = field_node_map.get(keys[0])
    value = object_field_node.value if object_field_node else None
    is_null_literal = not value or isinstance(value, NullValueNode)

    if is_null_literal:
        context.report_error(
            GraphQLError(
                f"Field '{type_.name}.{truncate_string(keys[0])}' must be non-null.",
                node,
            )
        )
