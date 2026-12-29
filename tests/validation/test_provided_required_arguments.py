from functools import partial

from graphql.utilities import build_schema
from graphql.validation import ProvidedRequiredArgumentsRule
from graphql.validation.rules.provided_required_arguments import (
    ProvidedRequiredArgumentsOnDirectivesRule,
)

from .harness import assert_sdl_validation_errors, assert_validation_errors

assert_errors = partial(assert_validation_errors, ProvidedRequiredArgumentsRule)

assert_valid = partial(assert_errors, errors=[])

assert_sdl_errors = partial(
    assert_sdl_validation_errors, ProvidedRequiredArgumentsOnDirectivesRule
)

assert_sdl_valid = partial(assert_sdl_errors, errors=[])


def describe_validate_provided_required_arguments():
    def ignores_unknown_arguments():
        assert_valid(
            """
            {
              dog {
                isHouseTrained(unknownArgument: true)
              }
            }"""
        )

    def describe_fragment_required_arguments():
        def ignores_unknown_arguments():
            assert_valid(
                """
                {
                  ...Foo(unknownArgument: true)
                }
                fragment Foo on Query {
                  dog
                }
                """
            )

        def truncates_fragment_and_missing_argument_names():
            prefix = "F" * 100
            assert_errors(
                f"""
                {{ ...{prefix}X }}
                fragment {prefix}X(${prefix}Y: Int!) on Query {{ dog }}
                """,
                [
                    {
                        "message": f"Fragment '{prefix}...' argument '{prefix}...'"
                        " of type 'Int!' is required, but it was not provided.",
                        "locations": [(2, 19)],
                    }
                ],
            )

        def missing_nullable_argument_with_default_is_allowed():
            assert_valid(
                """
                {
                  ...F
                }
                fragment F($x: Int = 3) on Query {
                  foo
                }
                """
            )

        def missing_nullable_argument_is_allowed():
            assert_valid(
                """
                {
                  ...F
                }
                fragment F($x: Int) on Query {
                  foo
                }
                """
            )

        def missing_non_nullable_argument_with_default_is_allowed():
            assert_valid(
                """
                {
                  ...F
                }
                fragment F($x: Int! = 3) on Query {
                  foo
                }
                """
            )

        def missing_non_nullable_argument_is_not_allowed():
            assert_errors(
                """
                {
                  ...F
                }
                fragment F($x: Int!) on Query {
                  foo
                }
                """,
                [
                    {
                        "message": "Fragment 'F' argument 'x' of type 'Int!'"
                        " is required, but it was not provided.",
                        "locations": [(3, 19)],
                    },
                ],
            )

        def reports_the_declared_type_even_when_it_is_unknown():
            assert_errors(
                """
                {
                  ...F
                }
                fragment F($items: [Missing!]!) on Query {
                  foo
                }
                """,
                [
                    {
                        "message": "Fragment 'F' argument 'items'"
                        " of type '[Missing!]!' is required,"
                        " but it was not provided.",
                        "locations": [(3, 19)],
                    }
                ],
            )

        def supplies_required_variables():
            assert_valid(
                """
                {
                  ...F(x: 3)
                }
                fragment F($x: Int!) on Query {
                  foo
                }
                """
            )

        def checks_required_arguments_on_each_spread():
            assert_errors(
                """
                {
                  ...F(x: 3)
                  ...F
                }
                fragment F($x: Int!, $y: Int = 3) on Query {
                  foo
                }
                """,
                [
                    {
                        "message": "Fragment 'F' argument 'x' of type 'Int!'"
                        " is required, but it was not provided.",
                        "locations": [(4, 19)],
                    },
                ],
            )

        def skips_missing_fragments():
            assert_valid(
                """
                {
                  ...Missing(x: 3)
                }
                """
            )

    def describe_valid_non_nullable_value():
        def arg_on_optional_arg():
            assert_valid(
                """
                {
                  dog {
                    isHouseTrained(atOtherHomes: true)
                  }
                }"""
            )

        def no_arg_on_optional_arg():
            assert_valid(
                """
                {
                  dog {
                    isHouseTrained
                  }
                }"""
            )

        def no_arg_on_non_null_field_with_default():
            assert_valid(
                """
                {
                  complicatedArgs {
                    nonNullFieldWithDefault
                  }
                }"""
            )

        def multiple_args():
            assert_valid(
                """
                {
                  complicatedArgs {
                    multipleReqs(req1: 1, req2: 2)
                  }
                }
                """
            )

        def multiple_args_reverse_order():
            assert_valid(
                """
                {
                  complicatedArgs {
                    multipleReqs(req2: 2, req1: 1)
                  }
                }
                """
            )

        def no_args_on_multiple_optional():
            assert_valid(
                """
                {
                  complicatedArgs {
                    multipleOpts
                  }
                }
                """
            )

        def one_arg_on_multiple_optional():
            assert_valid(
                """
                {
                  complicatedArgs {
                    multipleOpts(opt1: 1)
                  }
                }
                """
            )

        def second_arg_on_multiple_optional():
            assert_valid(
                """
                {
                    complicatedArgs {
                        multipleOpts(opt2: 1)
                    }
                }
                """
            )

        def multiple_required_args_on_mixed_list():
            assert_valid(
                """
                {
                  complicatedArgs {
                    multipleOptAndReq(req1: 3, req2: 4)
                  }
                }
                """
            )

        def multiple_required_and_one_optional_arg_on_mixed_list():
            assert_valid(
                """
                {
                  complicatedArgs {
                    multipleOptAndReq(req1: 3, req2: 4, opt1: 5)
                  }
                }
                """
            )

        def all_required_and_optional_args_on_mixed_list():
            assert_valid(
                """
                {
                  complicatedArgs {
                    multipleOptAndReq(req1: 3, req2: 4, opt1: 5, opt2: 6)
                  }
                }
                """
            )

    def describe_invalid_non_nullable_value():
        def missing_one_non_nullable_argument():
            assert_errors(
                """
                {
                  complicatedArgs {
                    multipleReqs(req2: 2)
                  }
                }
                """,
                [
                    {
                        "message": "Argument"
                        " 'ComplicatedArgs.multipleReqs(req1:)'"
                        " of type 'Int!' is required, but it was not provided.",
                        "locations": [(4, 21)],
                    },
                ],
            )

        def missing_multiple_non_nullable_arguments():
            assert_errors(
                """
                {
                  complicatedArgs {
                    multipleReqs
                  }
                }
                """,
                [
                    {
                        "message": "Argument"
                        " 'ComplicatedArgs.multipleReqs(req1:)'"
                        " of type 'Int!' is required, but it was not provided.",
                        "locations": [(4, 21)],
                    },
                    {
                        "message": "Argument"
                        " 'ComplicatedArgs.multipleReqs(req2:)'"
                        " of type 'Int!' is required, but it was not provided.",
                        "locations": [(4, 21)],
                    },
                ],
            )

        def incorrect_value_and_missing_argument():
            assert_errors(
                """
                {
                  complicatedArgs {
                    multipleReqs(req1: "one")
                  }
                }
                """,
                [
                    {
                        "message": "Argument"
                        " 'ComplicatedArgs.multipleReqs(req2:)'"
                        " of type 'Int!' is required, but it was not provided.",
                        "locations": [(4, 21)],
                    },
                ],
            )

    def describe_directive_arguments():
        def ignores_unknown_directives():
            assert_valid(
                """
                {
                  dog @unknown
                }
                """
            )

        def with_directives_of_valid_type():
            assert_valid(
                """
                {
                  dog @include(if: true) {
                    name
                  }
                  human @skip(if: false) {
                    name
                  }
                }
                """
            )

        def with_directive_with_missing_types():
            assert_errors(
                """
                {
                  dog @include {
                    name @skip
                  }
                }
                """,
                [
                    {
                        "message": "Argument '@include(if:)' of type"
                        " 'Boolean!' is required, but it was not provided.",
                        "locations": [(3, 23)],
                    },
                    {
                        "message": "Argument '@skip(if:)' of type"
                        " 'Boolean!' is required, but it was not provided.",
                        "locations": [(4, 26)],
                    },
                ],
            )

    def describe_within_sdl():
        def missing_optional_args_on_directive_defined_inside_sdl():
            assert_sdl_valid(
                """
                type Query {
                foo: String @test
                }

                directive @test(arg1: String, arg2: String! = "") on FIELD_DEFINITION
                """
            )

        def missing_arg_on_directive_defined_inside_sdl():
            assert_sdl_errors(
                """
                type Query {
                  foo: String @test
                }

                directive @test(arg: String!) on FIELD_DEFINITION
                """,
                [
                    {
                        "message": "Argument '@test(arg:)' of type"
                        " 'String!' is required, but it was not provided.",
                        "locations": [(3, 31)],
                    },
                ],
            )

        def shortens_names_and_the_type_in_a_missing_directive_argument_error():
            name = "a" * 100
            type_ = "T" * 1000
            assert_sdl_errors(
                f"""
                type Query {{
                  foo: String @{name}X
                }}
                directive @{name}X({name}Y: {type_}Z!) on FIELD_DEFINITION
                """,
                [
                    {
                        "message": f"Argument '@{name}...({name}...:)'"
                        f" of type '{type_}...' is required,"
                        " but it was not provided.",
                        "locations": [(3, 31)],
                    }
                ],
            )

        def missing_arg_on_standard_directive():
            assert_sdl_errors(
                """
                type Query {
                  foo: String @include
                }
                """,
                [
                    {
                        "message": "Argument '@include(if:)' of type"
                        " 'Boolean!' is required, but it was not provided.",
                        "locations": [(3, 31)],
                    },
                ],
            )

        def missing_arg_on_overridden_standard_directive():
            assert_sdl_errors(
                """
                type Query {
                  foo: String @deprecated
                }
                directive @deprecated(reason: String!) on FIELD
                """,
                [
                    {
                        "message": "Argument '@deprecated(reason:)' of type"
                        " 'String!' is required, but it was not provided.",
                        "locations": [(3, 31)],
                    },
                ],
            )

        def missing_arg_on_directive_defined_in_schema_extension():
            schema = build_schema(
                """
                type Query {
                  foo: String
                }
                """
            )
            assert_sdl_errors(
                """
                directive @test(arg: String!) on OBJECT

                extend type Query  @test
                """,
                [
                    {
                        "message": "Argument '@test(arg:)' of type"
                        " 'String!' is required, but it was not provided.",
                        "locations": [(4, 36)],
                    },
                ],
                schema,
            )

        def missing_arg_on_directive_used_in_schema_extension():
            schema = build_schema(
                """
                directive @test(arg: String!) on OBJECT

                type Query {
                  foo: String
                }
                """
            )
            assert_sdl_errors(
                """
                extend type Query  @test
                """,
                [
                    {
                        "message": "Argument '@test(arg:)' of type"
                        " 'String!' is required, but it was not provided.",
                        "locations": [(2, 36)],
                    },
                ],
                schema,
            )
