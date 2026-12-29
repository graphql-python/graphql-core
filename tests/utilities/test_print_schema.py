from __future__ import annotations

from typing import Any, cast

import pytest

from graphql import graphql_sync
from graphql.language import DirectiveLocation
from graphql.type import (
    GraphQLArgument,
    GraphQLBoolean,
    GraphQLDefaultInput,
    GraphQLDirective,
    GraphQLEnumType,
    GraphQLEnumValue,
    GraphQLField,
    GraphQLFloat,
    GraphQLInputField,
    GraphQLInputObjectType,
    GraphQLInt,
    GraphQLInterfaceType,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLScalarType,
    GraphQLSchema,
    GraphQLString,
    GraphQLUnionType,
)
from graphql.utilities import (
    build_schema,
    get_default_value_ast,
    print_directive,
    print_introspection_schema,
    print_schema,
    print_value,
)

from ..utils import dedent, viral_schema, viral_sdl


def expect_printed_schema(schema: GraphQLSchema) -> str:
    schema_text = print_schema(schema)
    # keep print_schema and build_schema in sync
    assert print_schema(build_schema(schema_text)) == schema_text
    return schema_text


def build_single_field_schema(field: GraphQLField):
    query = GraphQLObjectType(name="Query", fields={"singleField": field})
    return GraphQLSchema(query=query)


def describe_type_system_printer():
    def prints_string_field():
        schema = build_single_field_schema(GraphQLField(GraphQLString))
        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              singleField: String
            }
            """
        )

    def prints_list_of_string_field():
        schema = build_single_field_schema(GraphQLField(GraphQLList(GraphQLString)))
        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              singleField: [String]
            }
            """
        )

    def prints_non_null_string_field():
        schema = build_single_field_schema(GraphQLField(GraphQLNonNull(GraphQLString)))
        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              singleField: String!
            }
            """
        )

    def prints_non_null_list_of_string_field():
        schema = build_single_field_schema(
            GraphQLField(GraphQLNonNull(GraphQLList(GraphQLString)))
        )
        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              singleField: [String]!
            }
            """
        )

    def prints_list_of_non_null_string_field():
        schema = build_single_field_schema(
            GraphQLField(GraphQLList(GraphQLNonNull(GraphQLString)))
        )
        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              singleField: [String!]
            }
            """
        )

    def prints_non_null_list_of_non_null_string_field():
        schema = build_single_field_schema(
            GraphQLField(GraphQLNonNull(GraphQLList(GraphQLNonNull(GraphQLString))))
        )
        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              singleField: [String!]!
            }
            """
        )

    def prints_object_field():
        foo_type = GraphQLObjectType(
            name="Foo", fields={"str": GraphQLField(GraphQLString)}
        )
        schema = GraphQLSchema(types=[foo_type])

        assert expect_printed_schema(schema) == dedent(
            """
            type Foo {
              str: String
            }
            """
        )

    def prints_string_field_with_int_arg():
        schema = build_single_field_schema(
            GraphQLField(
                type_=GraphQLString, args={"argOne": GraphQLArgument(GraphQLInt)}
            )
        )

        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              singleField(argOne: Int): String
            }
            """
        )

    def prints_string_field_with_int_arg_with_default():
        schema = build_single_field_schema(
            GraphQLField(
                type_=GraphQLString,
                args={
                    "argOne": GraphQLArgument(
                        GraphQLInt, default=GraphQLDefaultInput(value=2)
                    )
                },
            )
        )

        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              singleField(argOne: Int = 2): String
            }
            """
        )

    def prints_string_field_with_string_arg_with_default():
        schema = build_single_field_schema(
            GraphQLField(
                type_=GraphQLString,
                args={
                    "argOne": GraphQLArgument(
                        GraphQLString,
                        default=GraphQLDefaultInput(value="tes\t de\fault"),
                    )
                },
            )
        )

        assert expect_printed_schema(schema) == dedent(
            r"""
            type Query {
              singleField(argOne: String = "tes\t de\fault"): String
            }
            """
        )

    def prints_string_field_with_int_arg_with_default_null():
        schema = build_single_field_schema(
            GraphQLField(
                type_=GraphQLString,
                args={
                    "argOne": GraphQLArgument(
                        GraphQLInt, default=GraphQLDefaultInput(value=None)
                    )
                },
            )
        )

        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              singleField(argOne: Int = null): String
            }
            """
        )

    def prints_string_field_with_non_null_int_arg():
        schema = build_single_field_schema(
            GraphQLField(
                type_=GraphQLString,
                args={"argOne": GraphQLArgument(GraphQLNonNull(GraphQLInt))},
            )
        )

        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              singleField(argOne: Int!): String
            }
            """
        )

    def identifies_an_argument_whose_default_cannot_be_printed():
        custom = GraphQLScalarType("Custom")
        schema = build_single_field_schema(
            GraphQLField(
                GraphQLString,
                args={
                    "filter": GraphQLArgument(
                        custom, default=GraphQLDefaultInput(object())
                    )
                },
            )
        )

        with pytest.raises(TypeError) as exc_info:
            print_schema(schema)
        assert str(exc_info.value) == (
            "Cannot convert default value for 'Query.singleField(filter:)'"
            " to a literal of type 'Custom'."
        )
        assert exc_info.value.__cause__ is None

    def does_not_print_custom_scalar_defaults_with_keys_that_are_not_names():
        json_scalar = GraphQLScalarType("JSON")
        default = GraphQLDefaultInput({"content-type": "json"})
        schema = build_single_field_schema(
            GraphQLField(
                GraphQLString,
                args={"argOne": GraphQLArgument(json_scalar, default=default)},
            )
        )

        with pytest.raises(TypeError) as exc_info:
            print_schema(schema)
        assert str(exc_info.value) == (
            "Cannot convert default value for 'Query.singleField(argOne:)'"
            " to a literal of type 'JSON'."
        )

    def identifies_an_argument_when_serializing_its_legacy_default_fails():
        error = RuntimeError("Cannot serialize")

        def coerce_output_value(_value: Any) -> Any:
            raise error

        custom = GraphQLScalarType("Custom", coerce_output_value=coerce_output_value)
        schema = build_single_field_schema(
            GraphQLField(
                GraphQLString,
                args={"filter": GraphQLArgument(custom, default_value=1)},
            )
        )

        with pytest.raises(TypeError) as exc_info:
            print_schema(schema)
        assert str(exc_info.value) == (
            "Cannot convert default value for 'Query.singleField(filter:)'"
            " to a literal of type 'Custom'."
        )
        assert exc_info.value.__cause__ is error

    def prints_string_field_with_multiple_args():
        schema = build_single_field_schema(
            GraphQLField(
                type_=GraphQLString,
                args={
                    "argOne": GraphQLArgument(GraphQLInt),
                    "argTwo": GraphQLArgument(GraphQLString),
                },
            )
        )

        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              singleField(argOne: Int, argTwo: String): String
            }
            """
        )

    def prints_string_field_with_multiple_args_first_is_default():
        schema = build_single_field_schema(
            GraphQLField(
                type_=GraphQLString,
                args={
                    "argOne": GraphQLArgument(
                        GraphQLInt, default=GraphQLDefaultInput(value=1)
                    ),
                    "argTwo": GraphQLArgument(GraphQLString),
                    "argThree": GraphQLArgument(GraphQLBoolean),
                },
            )
        )

        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              singleField(argOne: Int = 1, argTwo: String, argThree: Boolean): String
            }
            """
        )

    def prints_string_field_with_multiple_args_second_is_default():
        schema = build_single_field_schema(
            GraphQLField(
                type_=GraphQLString,
                args={
                    "argOne": GraphQLArgument(GraphQLInt),
                    "argTwo": GraphQLArgument(
                        GraphQLString, default=GraphQLDefaultInput(value="foo")
                    ),
                    "argThree": GraphQLArgument(GraphQLBoolean),
                },
            )
        )

        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              singleField(argOne: Int, argTwo: String = "foo", argThree: Boolean): String
            }
            """  # noqa: E501
        )

    def prints_string_field_with_multiple_args_last_is_default():
        schema = build_single_field_schema(
            GraphQLField(
                type_=GraphQLString,
                args={
                    "argOne": GraphQLArgument(GraphQLInt),
                    "argTwo": GraphQLArgument(GraphQLString),
                    "argThree": GraphQLArgument(
                        GraphQLBoolean, default=GraphQLDefaultInput(value=False)
                    ),
                },
            )
        )

        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              singleField(argOne: Int, argTwo: String, argThree: Boolean = false): String
            }
            """  # noqa: E501
        )

    def prints_schema_with_description():
        schema = GraphQLSchema(
            description="Schema description.", query=GraphQLObjectType("Query", {})
        )

        assert expect_printed_schema(schema) == dedent(
            '''
            """Schema description."""
            schema {
              query: Query
            }

            type Query
            '''
        )

    def omits_schema_of_common_names():
        schema = GraphQLSchema(
            query=GraphQLObjectType("Query", {}),
            mutation=GraphQLObjectType("Mutation", {}),
            subscription=GraphQLObjectType("Subscription", {}),
        )

        assert expect_printed_schema(schema) == dedent(
            """
            type Query

            type Mutation

            type Subscription
            """
        )

    def prints_custom_query_root_types():
        schema = GraphQLSchema(query=GraphQLObjectType("CustomType", {}))

        assert expect_printed_schema(schema) == dedent(
            """
            schema {
              query: CustomType
            }

            type CustomType
            """
        )

    def prints_custom_mutation_root_types():
        schema = GraphQLSchema(mutation=GraphQLObjectType("CustomType", {}))

        assert expect_printed_schema(schema) == dedent(
            """
            schema {
              mutation: CustomType
            }

            type CustomType
            """
        )

    def prints_custom_subscription_root_types():
        schema = GraphQLSchema(subscription=GraphQLObjectType("CustomType", {}))

        assert expect_printed_schema(schema) == dedent(
            """
            schema {
              subscription: CustomType
            }

            type CustomType
            """
        )

    def prints_interface():
        foo_type = GraphQLInterfaceType(
            name="Foo", fields={"str": GraphQLField(GraphQLString)}
        )

        bar_type = GraphQLObjectType(
            name="Bar",
            fields={"str": GraphQLField(GraphQLString)},
            interfaces=[foo_type],
        )

        schema = GraphQLSchema(types=[bar_type])
        assert expect_printed_schema(schema) == dedent(
            """
            type Bar implements Foo {
              str: String
            }

            interface Foo {
              str: String
            }
            """
        )

    def prints_multiple_interfaces():
        foo_type = GraphQLInterfaceType(
            name="Foo", fields={"str": GraphQLField(GraphQLString)}
        )

        baz_type = GraphQLInterfaceType(
            name="Baz", fields={"int": GraphQLField(GraphQLInt)}
        )

        bar_type = GraphQLObjectType(
            name="Bar",
            fields={
                "str": GraphQLField(GraphQLString),
                "int": GraphQLField(GraphQLInt),
            },
            interfaces=[foo_type, baz_type],
        )

        schema = GraphQLSchema(types=[bar_type])
        assert expect_printed_schema(schema) == dedent(
            """
            type Bar implements Foo & Baz {
              str: String
              int: Int
            }

            interface Foo {
              str: String
            }

            interface Baz {
              int: Int
            }
            """
        )

    def prints_hierarchical_interface():
        foo_type = GraphQLInterfaceType(
            name="Foo", fields={"str": GraphQLField(GraphQLString)}
        )

        baz_type = GraphQLInterfaceType(
            name="Baz",
            interfaces=[foo_type],
            fields={
                "int": GraphQLField(GraphQLInt),
                "str": GraphQLField(GraphQLString),
            },
        )

        bar_type = GraphQLObjectType(
            name="Bar",
            fields={
                "str": GraphQLField(GraphQLString),
                "int": GraphQLField(GraphQLInt),
            },
            interfaces=[foo_type, baz_type],
        )

        query = GraphQLObjectType(name="Query", fields={"bar": GraphQLField(bar_type)})

        schema = GraphQLSchema(query, types=[bar_type])
        assert expect_printed_schema(schema) == dedent(
            """
            type Bar implements Foo & Baz {
              str: String
              int: Int
            }

            interface Foo {
              str: String
            }

            interface Baz implements Foo {
              int: Int
              str: String
            }

            type Query {
              bar: Bar
            }
            """
        )

    def prints_unions():
        foo_type = GraphQLObjectType(
            name="Foo", fields={"bool": GraphQLField(GraphQLBoolean)}
        )

        bar_type = GraphQLObjectType(
            name="Bar", fields={"str": GraphQLField(GraphQLString)}
        )

        single_union = GraphQLUnionType(name="SingleUnion", types=[foo_type])

        multiple_union = GraphQLUnionType(
            name="MultipleUnion", types=[foo_type, bar_type]
        )

        schema = GraphQLSchema(types=[single_union, multiple_union])
        assert expect_printed_schema(schema) == dedent(
            """
            union SingleUnion = Foo

            type Foo {
              bool: Boolean
            }

            union MultipleUnion = Foo | Bar

            type Bar {
              str: String
            }
            """
        )

    def prints_input_type():
        input_type = GraphQLInputObjectType(
            name="InputType", fields={"int": GraphQLInputField(GraphQLInt)}
        )

        schema = GraphQLSchema(types=[input_type])
        assert expect_printed_schema(schema) == dedent(
            """
            input InputType {
              int: Int
            }
            """
        )

    def prints_input_type_with_one_of_directive():
        input_type = GraphQLInputObjectType(
            name="InputType",
            fields={"int": GraphQLInputField(GraphQLInt)},
            is_one_of=True,
        )

        schema = GraphQLSchema(types=[input_type])
        assert expect_printed_schema(schema) == dedent(
            """
            input InputType @oneOf {
              int: Int
            }
            """
        )

    def identifies_an_input_field_whose_legacy_default_cannot_be_printed():
        input_type = GraphQLInputObjectType(
            "Filter",
            {
                "limit": GraphQLInputField(
                    GraphQLNonNull(GraphQLInt), default_value=None
                )
            },
        )
        schema = GraphQLSchema(types=[input_type])

        with pytest.raises(TypeError) as exc_info:
            print_schema(schema)
        assert str(exc_info.value) == (
            "Cannot convert default value for 'Filter.limit'"
            " to a literal of type 'Int!'."
        )

    def identifies_a_directive_argument_whose_default_cannot_be_printed():
        directive = GraphQLDirective(
            "custom",
            [DirectiveLocation.FIELD],
            {
                "first": GraphQLArgument(
                    GraphQLScalarType("Custom"),
                    default=GraphQLDefaultInput(object()),
                    description="With description",
                )
            },
        )

        with pytest.raises(TypeError) as exc_info:
            print_directive(directive)
        assert str(exc_info.value) == (
            "Cannot convert default value for '@custom(first:)'"
            " to a literal of type 'Custom'."
        )

    def identifies_the_argument_by_name_in_the_introspection():
        argument = GraphQLArgument(
            GraphQLScalarType("Custom"), default=GraphQLDefaultInput(object())
        )
        schema = build_single_field_schema(
            GraphQLField(GraphQLString, args={"filter": argument})
        )

        with pytest.raises(TypeError) as exc_info:
            get_default_value_ast(argument)
        assert str(exc_info.value) == (
            "Cannot convert default value to a literal of type 'Custom'."
        )
        result = graphql_sync(
            schema,
            '{ __type(name: "Query") { fields { args { name defaultValue } } } }',
        )
        assert [error.message for error in result.errors or []] == [
            "Cannot convert default value for 'filter' to a literal of type 'Custom'."
        ]

    def prints_custom_scalar():
        odd_type = GraphQLScalarType(name="Odd")

        schema = GraphQLSchema(types=[odd_type])
        assert expect_printed_schema(schema) == dedent(
            """
            scalar Odd
            """
        )

    def prints_custom_scalar_with_specified_by_url():
        foo_type = GraphQLScalarType(
            name="Foo", specified_by_url="https://example.com/foo_spec"
        )

        schema = GraphQLSchema(types=[foo_type])
        assert expect_printed_schema(schema) == dedent(
            """
            scalar Foo @specifiedBy(url: "https://example.com/foo_spec")
            """
        )

    def prints_enum():
        rgb_type = GraphQLEnumType(
            name="RGB", values=dict.fromkeys(("RED", "GREEN", "BLUE"))
        )

        schema = GraphQLSchema(types=[rgb_type])
        assert expect_printed_schema(schema) == dedent(
            """
            enum RGB {
              RED
              GREEN
              BLUE
            }
            """
        )

    def prints_empty_types():
        schema = GraphQLSchema(
            types=[
                GraphQLEnumType("SomeEnum", cast("dict[str, Any]", {})),
                GraphQLInputObjectType("SomeInputObject", {}),
                GraphQLInterfaceType("SomeInterface", {}),
                GraphQLObjectType("SomeObject", {}),
                GraphQLUnionType("SomeUnion", []),
            ]
        )

        assert expect_printed_schema(schema) == dedent(
            """
            enum SomeEnum

            input SomeInputObject

            interface SomeInterface

            type SomeObject

            union SomeUnion
            """
        )

    def prints_custom_directives():
        simple_directive = GraphQLDirective(
            "simpleDirective", [DirectiveLocation.FIELD]
        )
        complex_directive = GraphQLDirective(
            "complexDirective",
            [DirectiveLocation.FIELD, DirectiveLocation.QUERY],
            description="Complex Directive",
            args={
                "stringArg": GraphQLArgument(GraphQLString),
                "intArg": GraphQLArgument(
                    GraphQLInt, default=GraphQLDefaultInput(value=-1)
                ),
            },
            is_repeatable=True,
        )

        schema = GraphQLSchema(directives=[simple_directive, complex_directive])
        assert expect_printed_schema(schema) == dedent(
            '''
            directive @simpleDirective on FIELD

            """Complex Directive"""
            directive @complexDirective(stringArg: String, intArg: Int = -1) repeatable on FIELD | QUERY
            '''  # noqa: E501
        )

    def prints_deprecated_directives():
        schema = GraphQLSchema(
            directives=[
                GraphQLDirective(
                    name="deprecatedDirective",
                    locations=[DirectiveLocation.FIELD],
                    deprecation_reason="Use another directive",
                ),
            ],
        )

        assert print_schema(schema) == dedent("""
            directive @deprecatedDirective @deprecated(reason: "Use another directive") on FIELD
            """)  # noqa: E501

    def prints_an_empty_description():
        args = {
            "someArg": GraphQLArgument(GraphQLString, description=""),
            "anotherArg": GraphQLArgument(GraphQLString, description=""),
        }
        fields = {
            "someField": GraphQLField(GraphQLString, args, description=""),
            "anotherField": GraphQLField(GraphQLString, args, description=""),
        }
        query_type = GraphQLObjectType("Query", fields, description="")
        scalar_type = GraphQLScalarType("SomeScalar", description="")
        interface_type = GraphQLInterfaceType("SomeInterface", fields, description="")
        union_type = GraphQLUnionType("SomeUnion", [query_type], description="")
        enum_type = GraphQLEnumType(
            "SomeEnum",
            {
                "SOME_VALUE": GraphQLEnumValue("Some Value", description=""),
                "ANOTHER_VALUE": GraphQLEnumValue("Another Value", description=""),
            },
            description="",
        )
        some_directive = GraphQLDirective(
            "someDirective", [DirectiveLocation.QUERY], args, description=""
        )

        schema = GraphQLSchema(
            query_type,
            types=[scalar_type, interface_type, union_type, enum_type],
            directives=[some_directive],
            description="",
        )

        assert expect_printed_schema(schema) == dedent(
            '''
            """"""
            schema {
              query: Query
            }

            """"""
            directive @someDirective(
              """"""
              someArg: String

              """"""
              anotherArg: String
            ) on QUERY

            """"""
            scalar SomeScalar

            """"""
            interface SomeInterface {
              """"""
              someField(
                """"""
                someArg: String

                """"""
                anotherArg: String
              ): String

              """"""
              anotherField(
                """"""
                someArg: String

                """"""
                anotherArg: String
              ): String
            }

            """"""
            union SomeUnion = Query

            """"""
            type Query {
              """"""
              someField(
                """"""
                someArg: String

                """"""
                anotherArg: String
              ): String

              """"""
              anotherField(
                """"""
                someArg: String

                """"""
                anotherArg: String
              ): String
            }

            """"""
            enum SomeEnum {
              """"""
              SOME_VALUE

              """"""
              ANOTHER_VALUE
            }
            '''
        )

    def prints_a_description_with_only_whitespace():
        schema = build_single_field_schema(GraphQLField(GraphQLString, description=" "))

        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              " "
              singleField: String
            }
            """
        )

    def prints_a_multi_line_description_with_a_non_printable_character():
        schema = build_single_field_schema(
            GraphQLField(GraphQLString, description="First line\nSecond\x7fline")
        )

        assert expect_printed_schema(schema) == dedent(
            """
            type Query {
              "First line\\nSecond\\u007Fline"
              singleField: String
            }
            """
        )

    def one_line_prints_a_short_description():
        schema = build_single_field_schema(
            GraphQLField(GraphQLString, description="This field is awesome")
        )

        assert expect_printed_schema(schema) == dedent(
            '''
            type Query {
              """This field is awesome"""
              singleField: String
            }
            '''
        )

    def prints_introspection_schema():
        schema = GraphQLSchema()
        output = print_introspection_schema(schema)

        assert output == dedent(
            '''
            """
            Directs the executor to include this field or fragment only when the `if` argument is true.
            """
            directive @include(
              """Included when true."""
              if: Boolean!
            ) on FIELD | FRAGMENT_SPREAD | INLINE_FRAGMENT

            """
            Directs the executor to skip this field or fragment when the `if` argument is true.
            """
            directive @skip(
              """Skipped when true."""
              if: Boolean!
            ) on FIELD | FRAGMENT_SPREAD | INLINE_FRAGMENT

            """Marks an element of a GraphQL schema as no longer supported."""
            directive @deprecated(
              """
              Explains why this element was deprecated, usually also including a suggestion for how to access supported similar data. Formatted using the Markdown syntax, as specified by [CommonMark](https://commonmark.org/).
              """
              reason: String! = "No longer supported"
            ) on FIELD_DEFINITION | ARGUMENT_DEFINITION | INPUT_FIELD_DEFINITION | ENUM_VALUE | DIRECTIVE_DEFINITION

            """Exposes a URL that specifies the behavior of this scalar."""
            directive @specifiedBy(
              """The URL that specifies the behavior of this scalar."""
              url: String!
            ) on SCALAR

            """
            Indicates exactly one field must be supplied and this field must not be `null`.
            """
            directive @oneOf on INPUT_OBJECT

            """
            A GraphQL Schema defines the capabilities of a GraphQL server. It exposes all available types and directives on the server, as well as the entry points for query, mutation, and subscription operations.
            """
            type __Schema {
              description: String

              """A list of all types supported by this server."""
              types: [__Type!]!

              """The type that query operations will be rooted at."""
              queryType: __Type!

              """
              If this server supports mutation, the type that mutation operations will be rooted at.
              """
              mutationType: __Type

              """
              If this server supports subscription, the type that subscription operations will be rooted at.
              """
              subscriptionType: __Type

              """A list of all directives supported by this server."""
              directives(includeDeprecated: Boolean! = false): [__Directive!]!
            }

            """
            The fundamental unit of any GraphQL Schema is the type. There are many kinds of types in GraphQL as represented by the `__TypeKind` enum.

            Depending on the kind of a type, certain fields describe information about that type. Scalar types provide no information beyond a name, description and optional `specifiedByURL`, while Enum types provide their values. Object and Interface types provide the fields they describe. Abstract types, Union and Interface, provide the Object types possible at runtime. List and NonNull types compose other types.
            """
            type __Type {
              kind: __TypeKind!
              name: String
              description: String
              specifiedByURL: String
              fields(includeDeprecated: Boolean! = false): [__Field!]
              interfaces: [__Type!]
              possibleTypes: [__Type!]
              enumValues(includeDeprecated: Boolean! = false): [__EnumValue!]
              inputFields(includeDeprecated: Boolean! = false): [__InputValue!]
              ofType: __Type
              isOneOf: Boolean
            }

            """An enum describing what kind of type a given `__Type` is."""
            enum __TypeKind {
              """Indicates this type is a scalar."""
              SCALAR

              """
              Indicates this type is an object. `fields` and `interfaces` are valid fields.
              """
              OBJECT

              """
              Indicates this type is an interface. `fields`, `interfaces`, and `possibleTypes` are valid fields.
              """
              INTERFACE

              """Indicates this type is a union. `possibleTypes` is a valid field."""
              UNION

              """Indicates this type is an enum. `enumValues` is a valid field."""
              ENUM

              """
              Indicates this type is an input object. `inputFields` is a valid field.
              """
              INPUT_OBJECT

              """Indicates this type is a list. `ofType` is a valid field."""
              LIST

              """Indicates this type is a non-null. `ofType` is a valid field."""
              NON_NULL
            }

            """
            Object and Interface types are described by a list of Fields, each of which has a name, potentially a list of arguments, and a return type.
            """
            type __Field {
              name: String!
              description: String
              args(includeDeprecated: Boolean! = false): [__InputValue!]!
              type: __Type!
              isDeprecated: Boolean!
              deprecationReason: String
            }

            """
            Arguments provided to Fields or Directives and the input fields of an InputObject are represented as Input Values which describe their type and optionally a default value.
            """
            type __InputValue {
              name: String!
              description: String
              type: __Type!

              """
              A GraphQL-formatted string representing the default value for this input value.
              """
              defaultValue: String
              isDeprecated: Boolean!
              deprecationReason: String
            }

            """
            One possible value for a given Enum. Enum values are unique values, not a placeholder for a string or numeric value. However an Enum value is returned in a JSON response as a string.
            """
            type __EnumValue {
              name: String!
              description: String
              isDeprecated: Boolean!
              deprecationReason: String
            }

            """
            A Directive provides a way to describe alternate runtime execution and type validation behavior in a GraphQL document.

            In some cases, you need to provide options to alter GraphQL's execution behavior in ways field arguments will not suffice, such as conditionally including or skipping a field. Directives provide this by describing additional information to the executor.
            """
            type __Directive {
              name: String!
              description: String
              isRepeatable: Boolean!
              locations: [__DirectiveLocation!]!
              args(includeDeprecated: Boolean! = false): [__InputValue!]!
              isDeprecated: Boolean!
              deprecationReason: String
            }

            """
            A Directive can be adjacent to many parts of the GraphQL language, a __DirectiveLocation describes one such possible adjacencies.
            """
            enum __DirectiveLocation {
              """Location adjacent to a query operation."""
              QUERY

              """Location adjacent to a mutation operation."""
              MUTATION

              """Location adjacent to a subscription operation."""
              SUBSCRIPTION

              """Location adjacent to a field."""
              FIELD

              """Location adjacent to a fragment definition."""
              FRAGMENT_DEFINITION

              """Location adjacent to a fragment spread."""
              FRAGMENT_SPREAD

              """Location adjacent to an inline fragment."""
              INLINE_FRAGMENT

              """Location adjacent to an operation variable definition."""
              VARIABLE_DEFINITION

              """Location adjacent to a fragment variable definition."""
              FRAGMENT_VARIABLE_DEFINITION

              """Location adjacent to a schema definition."""
              SCHEMA

              """Location adjacent to a scalar definition."""
              SCALAR

              """Location adjacent to an object type definition."""
              OBJECT

              """Location adjacent to a field definition."""
              FIELD_DEFINITION

              """Location adjacent to an argument definition."""
              ARGUMENT_DEFINITION

              """Location adjacent to an interface definition."""
              INTERFACE

              """Location adjacent to a union definition."""
              UNION

              """Location adjacent to an enum definition."""
              ENUM

              """Location adjacent to an enum value definition."""
              ENUM_VALUE

              """Location adjacent to an input object type definition."""
              INPUT_OBJECT

              """Location adjacent to an input object field definition."""
              INPUT_FIELD_DEFINITION

              """Location adjacent to a directive definition."""
              DIRECTIVE_DEFINITION
            }
            '''  # noqa: E501
        )

    def prints_viral_schema_correctly():
        printed = print_schema(viral_schema)
        assert printed == viral_sdl

    def prints_schema_with_description_and_default_root_operation_types():
        query = GraphQLObjectType(name="Query", fields={"a": GraphQLField(GraphQLInt)})
        schema = GraphQLSchema(query=query, description="Test")
        printed = print_schema(schema)
        assert printed == dedent(
            '''
            """Test"""
            schema {
              query: Query
            }

            type Query {
              a: Int
            }
            '''
        )


def describe_print_value():
    def print_value_convenience_function():
        assert print_value(1.5, GraphQLFloat) == "1.5"
        assert print_value("foo", GraphQLString) == '"foo"'
