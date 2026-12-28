from functools import partial

from graphql.validation import UniqueVariableNamesRule

from .harness import assert_validation_errors

assert_errors = partial(assert_validation_errors, UniqueVariableNamesRule)

assert_valid = partial(assert_errors, errors=[])


def describe_validate_unique_variable_names():
    def unique_variable_names():
        assert_valid(
            """
            query A($x: Int, $y: String) { __typename }
            query B($x: String, $y: Int) { __typename }
            """
        )

    def duplicate_variable_names():
        assert_errors(
            """
            query A($x: Int, $x: Int, $x: String) { __typename }
            query B($x: String, $x: Int) { __typename }
            query C($x: Int, $x: Int) { __typename }
            """,
            [
                {
                    "message": "There can be only one variable named '$x'.",
                    "locations": [(2, 22), (2, 31), (2, 40)],
                },
                {
                    "message": "There can be only one variable named '$x'.",
                    "locations": [(3, 22), (3, 34)],
                },
                {
                    "message": "There can be only one variable named '$x'.",
                    "locations": [(4, 22), (4, 31)],
                },
            ],
        )

    def unique_fragment_variable_names():
        assert_valid(
            """
            query A($x: Int) { __typename }
            fragment B($x: Int, $y: String) on Query { __typename }
            fragment C($x: String, $y: Int) on Query { __typename }
            """
        )

    def duplicate_fragment_variable_names():
        assert_errors(
            """
            fragment A($x: Int, $x: Int, $x: String) on Query { __typename }
            fragment B($x: String, $x: Int) on Query { __typename }
            """,
            [
                {
                    "message": "There can be only one variable named '$x'.",
                    "locations": [(2, 25), (2, 34), (2, 43)],
                },
                {
                    "message": "There can be only one variable named '$x'.",
                    "locations": [(3, 25), (3, 37)],
                },
            ],
        )
