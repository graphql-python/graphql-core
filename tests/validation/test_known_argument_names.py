from functools import partial

from graphql.utilities import build_schema
from graphql.validation import KnownArgumentNamesRule
from graphql.validation.rules.known_argument_names import (
    KnownArgumentNamesOnDirectivesRule,
)

from .harness import assert_sdl_validation_errors, assert_validation_errors

assert_errors = partial(assert_validation_errors, KnownArgumentNamesRule)

assert_valid = partial(assert_errors, errors=[])

assert_sdl_errors = partial(
    assert_sdl_validation_errors, KnownArgumentNamesOnDirectivesRule
)

assert_sdl_valid = partial(assert_sdl_errors, errors=[])


def describe_validate_known_argument_names():
    def fragment_args_are_known():
        assert_valid(
            """
            {
              dog {
                ...withArg(dogCommand: SIT)
              }
            }
            fragment withArg($dogCommand: DogCommand) on Dog {
              doesKnowCommand(dogCommand: $dogCommand)
            }
            """
        )

    def fragment_args_on_unknown_fragment_are_ignored():
        assert_valid(
            """
            {
              dog {
                ...unknown(dogCommand: SIT)
              }
            }
            """
        )

    def truncates_fragment_and_unknown_argument_names():
        prefix = "F" * 100
        assert_errors(
            f"""
            {{ ...{prefix}X(
              {prefix}Y: 1
            ) }}
            fragment {prefix}X on Query {{ dog }}
            """,
            [
                {
                    "message": f"Unknown argument '{prefix}...'"
                    f" on fragment '{prefix}...'.",
                    "locations": [(3, 15)],
                }
            ],
        )

    def arg_passed_to_fragment_without_arg_is_reported():
        assert_errors(
            """
            {
              dog {
                ...withoutArg(unknown: true)
              }
            }
            fragment withoutArg on Dog {
              doesKnowCommand
            }
            """,
            [
                {
                    "message": "Unknown argument 'unknown' on fragment 'withoutArg'.",
                    "locations": [(4, 31)],
                },
            ],
        )

    def misspelled_fragment_args_are_reported():
        assert_errors(
            """
            {
              dog {
                ...withArg(command: SIT)
              }
            }
            fragment withArg($dogCommand: DogCommand) on Dog {
              doesKnowCommand(dogCommand: $dogCommand)
            }
            """,
            [
                {
                    "message": "Unknown argument 'command' on fragment 'withArg'."
                    " Did you mean 'dogCommand'?",
                    "locations": [(4, 28)],
                },
            ],
        )

    def misspelled_fragment_args_are_reported_no_suggestions():
        assert_errors(
            """
            {
              dog {
                ...withArg(command: SIT)
              }
            }
            fragment withArg($dogCommand: DogCommand) on Dog {
              doesKnowCommand(dogCommand: $dogCommand)
            }
            """,
            [
                {
                    "message": "Unknown argument 'command' on fragment 'withArg'.",
                    "locations": [(4, 28)],
                },
            ],
            hide_suggestions=True,
        )

    def single_arg_is_known():
        assert_valid(
            """
            fragment argOnRequiredArg on Dog {
              doesKnowCommand(dogCommand: SIT)
            }
            """
        )

    def multiple_args_are_known():
        assert_valid(
            """
            fragment multipleArgs on ComplicatedArgs {
              multipleReqs(req1: 1, req2: 2)
            }
            """
        )

    def ignore_args_of_unknown_fields():
        assert_valid(
            """
            fragment argOnUnknownField on Dog {
              unknownField(unknownArg: SIT)
            }
            """
        )

    def multiple_args_in_reverse_order_are_known():
        assert_valid(
            """
            fragment multipleArgsReverseOrder on ComplicatedArgs {
              multipleReqs(req2: 2, req1: 1)
            }
            """
        )

    def no_args_on_optional_arg():
        assert_valid(
            """
            fragment noArgOnOptionalArg on Dog {
              isHouseTrained
            }
            """
        )

    def args_are_known_deeply():
        assert_valid(
            """
            {
              dog {
                doesKnowCommand(dogCommand: SIT)
              }
              human {
                pet {
                  ... on Dog {
                      doesKnowCommand(dogCommand: SIT)
                  }
                }
              }
            }
            """
        )

    def directive_args_are_known():
        assert_valid(
            """
            {
              dog @skip(if: true)
            }
            """
        )

    def directive_args_are_invalid():
        assert_errors(
            """
            {
              dog @skip(unless: true)
            }
            """,
            [
                {
                    "message": "Unknown argument 'unless' on directive '@skip'.",
                    "locations": [(3, 25)],
                }
            ],
        )

    def directive_without_args_is_valid():
        assert_valid(
            """
            {
                dog @onField
            }
            """
        )

    def arg_passed_to_directive_without_args_is_reported():
        assert_errors(
            """
            {
                dog @onField(if: true)
            }
            """,
            [
                {
                    "message": "Unknown argument 'if' on directive '@onField'.",
                    "locations": [(3, 30)],
                }
            ],
        )

    def misspelled_directive_args_are_reported():
        assert_errors(
            """
            {
              dog @skip(iff: true)
            }
            """,
            [
                {
                    "message": "Unknown argument 'iff' on directive '@skip'."
                    " Did you mean 'if'?",
                    "locations": [(3, 25)],
                }
            ],
        )

    def misspelled_directive_args_are_reported_no_suggestions():
        assert_errors(
            """
            {
              dog @skip(iff: true)
            }
            """,
            [
                {
                    "message": "Unknown argument 'iff' on directive '@skip'.",
                    "locations": [(3, 25)],
                }
            ],
            hide_suggestions=True,
        )

    def invalid_arg_name():
        assert_errors(
            """
            fragment invalidArgName on Dog {
              doesKnowCommand(unknown: true)
            }
            """,
            [
                {
                    "message": "Unknown argument 'unknown'"
                    " on field 'Dog.doesKnowCommand'.",
                    "locations": [(3, 31)],
                },
            ],
        )

    def shortens_an_unknown_field_argument_name():
        prefix = "a" * 100
        assert_errors(
            f"{{ dog {{ doesKnowCommand({prefix}x: SIT) }} }}",
            [
                {
                    "message": f"Unknown argument '{prefix}...'"
                    " on field 'Dog.doesKnowCommand'.",
                    "locations": [(1, 25)],
                }
            ],
        )

    def misspelled_arg_name_is_reported():
        assert_errors(
            """
            fragment invalidArgName on Dog {
              doesKnowCommand(DogCommand: true)
            }
            """,
            [
                {
                    "message": "Unknown argument 'DogCommand'"
                    " on field 'Dog.doesKnowCommand'."
                    " Did you mean 'dogCommand'?",
                    "locations": [(3, 31)],
                }
            ],
        )

    def misspelled_arg_name_is_reported_no_suggestions():
        assert_errors(
            """
            fragment invalidArgName on Dog {
              doesKnowCommand(DogCommand: true)
            }
            """,
            [
                {
                    "message": "Unknown argument 'DogCommand'"
                    " on field 'Dog.doesKnowCommand'.",
                    "locations": [(3, 31)],
                }
            ],
            hide_suggestions=True,
        )

    def unknown_args_amongst_known_args():
        assert_errors(
            """
            fragment oneGoodArgOneInvalidArg on Dog {
              doesKnowCommand(whoKnows: 1, dogCommand: SIT, unknown: true)
            }
            """,
            [
                {
                    "message": "Unknown argument 'whoKnows'"
                    " on field 'Dog.doesKnowCommand'.",
                    "locations": [(3, 31)],
                },
                {
                    "message": "Unknown argument 'unknown'"
                    " on field 'Dog.doesKnowCommand'.",
                    "locations": [(3, 61)],
                },
            ],
        )

    def unknown_args_deeply():
        assert_errors(
            """
            {
              dog {
                doesKnowCommand(unknown: true)
              }
              human {
                pet {
                  ... on Dog {
                    doesKnowCommand(unknown: true)
                  }
                }
              }
            }
            """,
            [
                {
                    "message": "Unknown argument 'unknown'"
                    " on field 'Dog.doesKnowCommand'.",
                    "locations": [(4, 33)],
                },
                {
                    "message": "Unknown argument 'unknown'"
                    " on field 'Dog.doesKnowCommand'.",
                    "locations": [(9, 37)],
                },
            ],
        )

    def describe_within_sdl():
        def known_arg_on_directive_inside_sdl():
            assert_sdl_valid(
                """
                type Query {
                  foo: String @test(arg: "")
                }

                directive @test(arg: String) on FIELD_DEFINITION
                """
            )

        def unknown_arg_on_directive_defined_inside_sdl():
            assert_sdl_errors(
                """
                type Query {
                  foo: String @test(unknown: "")
                }

                directive @test(arg: String) on FIELD_DEFINITION
                """,
                [
                    {
                        "message": "Unknown argument 'unknown' on directive '@test'.",
                        "locations": [(3, 37)],
                    },
                ],
            )

        def shortens_the_names_in_each_unknown_directive_argument_error():
            directive = "d" * 100
            arg = "a" * 100
            assert_sdl_errors(
                f"""
                type Query {{
                  foo: String @{directive}X(
                    {arg}Y: 1
                    agr: 2
                  )
                }}
                directive @{directive}X(arg: Int) on FIELD_DEFINITION
                """,
                [
                    {
                        "message": f"Unknown argument '{arg}...'"
                        f" on directive '@{directive}...'.",
                        "locations": [(4, 21)],
                    },
                    {
                        "message": "Unknown argument 'agr'"
                        f" on directive '@{directive}...'. Did you mean 'arg'?",
                        "locations": [(5, 21)],
                    },
                ],
            )

        def misspelled_arg_name_is_reported_on_directive_defined_inside_sdl():
            assert_sdl_errors(
                """
                type Query {
                  foo: String @test(agr: "")
                }

                directive @test(arg: String) on FIELD_DEFINITION
                """,
                [
                    {
                        "message": "Unknown argument 'agr' on directive '@test'."
                        " Did you mean 'arg'?",
                        "locations": [(3, 37)],
                    },
                ],
            )

        def misspelled_arg_name_is_reported_on_sdl_directive_no_suggestions():
            assert_sdl_errors(
                """
                type Query {
                  foo: String @test(agr: "")
                }

                directive @test(arg: String) on FIELD_DEFINITION
                """,
                [
                    {
                        "message": "Unknown argument 'agr' on directive '@test'.",
                        "locations": [(3, 37)],
                    },
                ],
                hide_suggestions=True,
            )

        def unknown_arg_on_standard_directive():
            assert_sdl_errors(
                """
                type Query {
                  foo: String @deprecated(unknown: "")
                }
                """,
                [
                    {
                        "message": "Unknown argument 'unknown'"
                        " on directive '@deprecated'.",
                        "locations": [(3, 43)],
                    },
                ],
            )

        def unknown_arg_on_overridden_standard_directive():
            assert_sdl_errors(
                """
                type Query {
                  foo: String @deprecated(reason: "")
                }
                directive @deprecated(arg: String) on FIELD
                """,
                [
                    {
                        "message": "Unknown argument 'reason'"
                        " on directive '@deprecated'.",
                        "locations": [(3, 43)],
                    },
                ],
            )

        def unknown_arg_on_directive_defined_in_schema_extension():
            schema = build_schema(
                """
                type Query {
                  foo: String
                }
                """
            )
            assert_sdl_errors(
                """
                directive @test(arg: String) on OBJECT

                extend type Query  @test(unknown: "")
                """,
                [
                    {
                        "message": "Unknown argument 'unknown' on directive '@test'.",
                        "locations": [(4, 42)],
                    },
                ],
                schema,
            )

        def unknown_arg_on_directive_used_in_schema_extension():
            schema = build_schema(
                """
                directive @test(arg: String) on OBJECT

                type Query {
                  foo: String
                }
                """
            )
            assert_sdl_errors(
                """
                extend type Query @test(unknown: "")
                """,
                [
                    {
                        "message": "Unknown argument 'unknown' on directive '@test'.",
                        "locations": [(2, 41)],
                    },
                ],
                schema,
            )
