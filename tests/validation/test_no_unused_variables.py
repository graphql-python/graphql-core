from functools import partial

from graphql.language import parse
from graphql.utilities import build_schema
from graphql.validation import (
    FieldsOnCorrectTypeRule,
    NoUnusedVariablesRule,
    validate,
)

from .harness import assert_validation_errors

assert_errors = partial(assert_validation_errors, NoUnusedVariablesRule)

assert_valid = partial(assert_errors, errors=[])


def describe_validate_no_unused_variables():
    def fragment_defined_arguments_are_not_unused_variables():
        assert_valid(
            """
            query Foo {
              ...FragA
            }
            fragment FragA($a: String) on Type {
              field1(a: $a)
            }
            """
        )

    def defined_variables_used_as_fragment_arguments_are_not_unused():
        assert_valid(
            """
            query Foo($b: String) {
              ...FragA(a: $b)
            }
            fragment FragA($a: String) on Type {
              field1(a: $a)
            }
            """
        )

    def unused_fragment_variables_are_reported():
        assert_errors(
            """
            query Foo {
              ...FragA(a: "value")
            }
            fragment FragA($a: String) on Type {
              field1
            }
            """,
            [
                {
                    "message": "Variable '$a' is never used in fragment 'FragA'.",
                    "locations": [(5, 28)],
                },
            ],
        )

    def uses_all_variables():
        assert_valid(
            """
            query ($a: String, $b: String, $c: String) {
              field(a: $a, b: $b, c: $c)
            }
            """
        )

    def uses_all_variables_deeply():
        assert_valid(
            """
            query Foo($a: String, $b: String, $c: String) {
              field(a: $a) {
                field(b: $b) {
                  field(c: $c)
                }
              }
            }
            """
        )

    def uses_all_variables_deeply_in_inline_fragments():
        assert_valid(
            """
            query Foo($a: String, $b: String, $c: String) {
              ... on Type {
                field(a: $a) {
                  field(b: $b) {
                    ... on Type {
                      field(c: $c)
                    }
                  }
                }
              }
            }
            """
        )

    def uses_all_variables_in_fragment():
        assert_valid(
            """
            query Foo($a: String, $b: String, $c: String) {
              ...FragA
            }
            fragment FragA on Type {
              field(a: $a) {
                ...FragB
              }
            }
            fragment FragB on Type {
              field(b: $b) {
                ...FragC
              }
            }
            fragment FragC on Type {
              field(c: $c)
            }
            """
        )

    def variable_used_by_fragment_in_multiple_operations():
        assert_valid(
            """
            query Foo($a: String) {
              ...FragA
            }
            query Bar($b: String) {
              ...FragB
            }
            fragment FragA on Type {
              field(a: $a)
            }
            fragment FragB on Type {
              field(b: $b)
            }
            """
        )

    def variable_used_by_recursive_fragment():
        assert_valid(
            """
            query Foo($a: String) {
              ...FragA
            }
            fragment FragA on Type {
              field(a: $a) {
                ...FragA
              }
            }
            """
        )

    def shortens_the_operation_and_variable_names_in_the_error():
        op = "O" * 100
        variable = "v" * 100
        assert_errors(
            f"""
            query {op}X(
              ${variable}Y: String
            ) {{ field }}
            """,
            [
                {
                    "message": f"Variable '${variable}...' is never used"
                    f" in operation '{op}...'.",
                    "locations": [(3, 15)],
                }
            ],
        )

    def variable_not_used():
        assert_errors(
            """
            query ($a: String, $b: String, $c: String) {
              field(a: $a, b: $b)
            }
            """,
            [{"message": "Variable '$c' is never used.", "locations": [(2, 44)]}],
        )

    def multiple_variables_not_used():
        assert_errors(
            """
            query Foo($a: String, $b: String, $c: String) {
              field(b: $b)
            }
            """,
            [
                {
                    "message": "Variable '$a' is never used in operation 'Foo'.",
                    "locations": [(2, 23)],
                },
                {
                    "message": "Variable '$c' is never used in operation 'Foo'.",
                    "locations": [(2, 47)],
                },
            ],
        )

    def variable_not_used_in_fragments():
        assert_errors(
            """
            query Foo($a: String, $b: String, $c: String) {
              ...FragA
            }
            fragment FragA on Type {
              field(a: $a) {
                ...FragB
              }
            }
            fragment FragB on Type {
              field(b: $b) {
                ...FragC
              }
            }
            fragment FragC on Type {
              field
            }
            """,
            [
                {
                    "message": "Variable '$c' is never used in operation 'Foo'.",
                    "locations": [(2, 47)],
                },
            ],
        )

    def multiple_variables_not_used_in_fragments():
        assert_errors(
            """
            query Foo($a: String, $b: String, $c: String) {
              ...FragA
            }
            fragment FragA on Type {
              field {
                ...FragB
              }
            }
            fragment FragB on Type {
              field(b: $b) {
                ...FragC
              }
            }
            fragment FragC on Type {
              field
            }
            """,
            [
                {
                    "message": "Variable '$a' is never used in operation 'Foo'.",
                    "locations": [(2, 23)],
                },
                {
                    "message": "Variable '$c' is never used in operation 'Foo'.",
                    "locations": [(2, 47)],
                },
            ],
        )

    def variable_not_used_by_unreferenced_fragment():
        assert_errors(
            """
            query Foo($b: String) {
              ...FragA
            }
            fragment FragA on Type {
              field(a: $a)
            }
            fragment FragB on Type {
              field(b: $b)
            }
            """,
            [
                {
                    "message": "Variable '$b' is never used in operation 'Foo'.",
                    "locations": [(2, 23)],
                },
            ],
        )

    def variable_not_used_by_fragment_used_by_other_operation():
        assert_errors(
            """
            query Foo($b: String) {
              ...FragA
            }
            query Bar($a: String) {
              ...FragB
            }
            fragment FragA on Type {
              field(a: $a)
            }
            fragment FragB on Type {
              field(b: $b)
            }
            """,
            [
                {
                    "message": "Variable '$b' is never used in operation 'Foo'.",
                    "locations": [(2, 23)],
                },
                {
                    "message": "Variable '$a' is never used in operation 'Bar'.",
                    "locations": [(5, 23)],
                },
            ],
        )

    def shortens_the_fragment_name_in_an_unused_fragment_variable_error():
        prefix = "F" * 100
        assert_errors(
            f"""
            fragment {prefix}X(
              $arg: String
            ) on Type {{ field }}
            """,
            [
                {
                    "message": "Variable '$arg' is never used"
                    f" in fragment '{prefix}...'.",
                    "locations": [(3, 15)],
                }
            ],
        )

    def reports_before_errors_inside_the_definition():
        # A GraphQL-core-only test: like GraphQL.js, the rule reports when entering
        # an operation or fragment, before errors found inside of it.
        schema = build_schema("type Query { a: Int }")
        document = parse(
            """
            query Q($a: String) { unknownField ...F(b: 1) }
            fragment F($b: Int) on Query { otherField }
            """,
            experimental_fragment_arguments=True,
        )
        errors = validate(
            schema, document, [FieldsOnCorrectTypeRule, NoUnusedVariablesRule]
        )
        assert errors == [
            {
                "message": "Variable '$a' is never used in operation 'Q'.",
                "locations": [(2, 21)],
            },
            {
                "message": "Cannot query field 'unknownField' on type 'Query'.",
                "locations": [(2, 35)],
            },
            {
                "message": "Variable '$b' is never used in fragment 'F'.",
                "locations": [(3, 24)],
            },
            {
                "message": "Cannot query field 'otherField' on type 'Query'.",
                "locations": [(3, 44)],
            },
        ]
