from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from graphql.type import (
    GraphQLArgument,
    GraphQLField,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
)
from graphql.utilities import build_schema
from graphql.validation import NoDeprecatedCustomRule

from .harness import assert_validation_errors

if TYPE_CHECKING:
    from collections.abc import Callable


def build_assertions(
    sdl_str: str,
) -> tuple[Callable[[str], None], Callable[[str, list], None]]:
    schema = build_schema(sdl_str)
    assert_errors = partial(
        assert_validation_errors, NoDeprecatedCustomRule, schema=schema
    )
    assert_valid = partial(assert_errors, errors=[])
    return (
        assert_valid,
        assert_errors,
    )  # type: ignore


def describe_validate_no_deprecated():
    def describe_no_deprecated_fields():
        _assert_valid, _assert_errors = build_assertions(
            """
            type Query {
              normalField: String
              deprecatedField: String @deprecated(reason: "Some field reason.")
            }
            """
        )

        def ignores_fields_and_enum_values_that_are_not_deprecated():
            _assert_valid(
                """
                {
                  normalField
                }
                """
            )

        def ignores_unknown_fields():
            _assert_valid(
                """
                {
                  unknownField
                }

                fragment UnknownFragment on UnknownType {
                  deprecatedField
                }
                """
            )

        def reports_error_when_a_deprecated_field_is_selected():
            message = (
                "The field Query.deprecatedField is deprecated. Some field reason."
            )
            _assert_errors(
                """
                {
                  deprecatedField
                }

                fragment QueryFragment on Query {
                  deprecatedField
                }
                """,
                [
                    {
                        "message": message,
                        "locations": [(3, 19)],
                    },
                    {
                        "message": message,
                        "locations": [(7, 19)],
                    },
                ],
            )

    def describe_no_deprecated_arguments_on_fields():
        _assert_valid, _assert_errors = build_assertions(
            """
            type Query {
              someField(
                normalArg: String,
                deprecatedArg: String @deprecated(reason: "Some arg reason."),
              ): String
            }
            """
        )

        def ignores_arguments_that_are_not_deprecated():
            _assert_valid(
                """
                {
                  normalField(normalArg: "")
                }
                """
            )

        def ignores_unknown_arguments():
            _assert_valid(
                """
                {
                  someField(unknownArg: "")
                  unknownField(deprecatedArg: "")
                }
                """
            )

        def reports_error_when_a_deprecated_argument_is_used():
            _assert_errors(
                """
                {
                    someField(deprecatedArg: "")
                }
                """,
                [
                    {
                        "message": "The argument 'Query.someField(deprecatedArg:)'"
                        " is deprecated. Some arg reason.",
                        "locations": [(3, 31)],
                    }
                ],
            )

    def describe_no_deprecated_arguments_on_directives():
        _assert_valid, _assert_errors = build_assertions(
            """
            type Query {
              someField: String
            }

            directive @someDirective(
              normalArg: String,
              deprecatedArg: String @deprecated(reason: "Some arg reason."),
            ) on FIELD
            """
        )

        def ignores_arguments_that_are_not_deprecated():
            _assert_valid(
                """
                {
                  someField @someDirective(normalArg: "")
                }
                """
            )

        def ignores_unknown_arguments():
            _assert_valid(
                """
                {
                  someField @someDirective(unknownArg: "")
                  someField @unknownDirective(deprecatedArg: "")
                }
                """
            )

        def reports_error_when_a_deprecated_argument_is_used():
            _assert_errors(
                """
                {
                  someField @someDirective(deprecatedArg: "")
                }
                """,
                [
                    {
                        "message": "The argument '@someDirective(deprecatedArg:)'"
                        " is deprecated. Some arg reason.",
                        "locations": [(3, 44)],
                    }
                ],
            )

    def describe_no_deprecated_input_fields():
        _assert_valid, _assert_errors = build_assertions(
            """
            input InputType {
              normalField: String
              deprecatedField: String @deprecated(reason: "Some input field reason.")
            }

            type Query {
              someField(someArg: InputType): String
            }

            directive @someDirective(someArg: InputType) on FIELD
            """
        )

        def ignores_input_fields_that_are_not_deprecated():
            _assert_valid(
                """
                {
                  someField(
                    someArg: { normalField: "" }
                  ) @someDirective(someArg: { normalField: "" })
                }
                """
            )

        def ignores_unknown_input_fields():
            _assert_valid(
                """
                {
                  someField(
                    someArg: { unknownField: "" }
                  )

                  someField(
                    unknownArg: { unknownField: "" }
                  )

                  unknownField(
                    unknownArg: { unknownField: "" }
                  )
                }
                """
            )

        def reports_error_when_a_deprecated_input_field_is_used():
            message = (
                "The input field InputType.deprecatedField is deprecated."
                " Some input field reason."
            )

            _assert_errors(
                """
                {
                  someField(
                    someArg: { deprecatedField: "" }
                  ) @someDirective(someArg: { deprecatedField: "" })
                }
                """,
                [
                    {"message": message, "locations": [(4, 32)]},
                    {"message": message, "locations": [(5, 47)]},
                ],
            )

    def describe_no_deprecated_enum_values():
        _assert_valid, _assert_errors = build_assertions(
            """
            enum EnumType {
              NORMAL_VALUE
              DEPRECATED_VALUE @deprecated(reason: "Some enum reason.")
            }

            type Query {
              someField(enumArg: EnumType): String
            }
            """
        )

        def ignores_enum_values_that_are_not_deprecated():
            _assert_valid(
                """
                {
                  normalField(enumArg: NORMAL_VALUE)
                }
                """
            )

        def ignores_unknown_enum_values():
            _assert_valid(
                """
                query (
                  $unknownValue: EnumType = UNKNOWN_VALUE
                  $unknownType: UnknownType = UNKNOWN_VALUE
                ) {
                  someField(enumArg: UNKNOWN_VALUE)
                  someField(unknownArg: UNKNOWN_VALUE)
                  unknownField(unknownArg: UNKNOWN_VALUE)
                }

                fragment SomeFragment on Query {
                  someField(enumArg: UNKNOWN_VALUE)
                }
                """
            )

        def reports_error_when_a_deprecated_enum_value_is_used():
            message = (
                "The enum value 'EnumType.DEPRECATED_VALUE' is deprecated."
                " Some enum reason."
            )
            _assert_errors(
                """
                query (
                  $variable: EnumType = DEPRECATED_VALUE
                ) {
                  someField(enumArg: DEPRECATED_VALUE)
                }
                """,
                [
                    {
                        "message": message,
                        "locations": [(3, 41)],
                    },
                    {
                        "message": message,
                        "locations": [(5, 38)],
                    },
                ],
            )


def describe_validate_no_deprecated_with_a_schema_built_in_code():
    def reports_error_when_a_deprecated_argument_is_used():
        arg = GraphQLArgument(GraphQLString, deprecation_reason="Some arg reason.")
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query", {"someField": GraphQLField(GraphQLString, args={"arg": arg})}
            )
        )

        assert_validation_errors(
            NoDeprecatedCustomRule,
            '{ alias: someField(arg: "") }',
            [
                {
                    "message": "The argument 'Query.someField(arg:)'"
                    " is deprecated. Some arg reason.",
                    "locations": [(1, 20)],
                }
            ],
            schema=schema,
        )
