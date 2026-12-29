from contextlib import contextmanager
from dataclasses import replace
from functools import partial

import pytest

from graphql.language import (
    FieldNode,
    FragmentDefinitionNode,
    OperationDefinitionNode,
    parse,
    print_ast,
)
from graphql.utilities import build_schema
from graphql.validation import (
    FieldsOnCorrectTypeRule,
    OverlappingFieldsCanBeMergedRule,
    validate,
)
from graphql.validation.rules import (
    overlapping_fields_can_be_merged as overlapping_module,
)
from graphql.validation.validate import ValidationAbortedError

from .harness import assert_validation_errors

assert_errors = partial(assert_validation_errors, OverlappingFieldsCanBeMergedRule)

assert_valid = partial(assert_errors, errors=[])

budget_schema = build_schema(
    """
    type Query {
      field: Node
      other: Node
    }

    type Node {
      f: Node
      x: String
    }
    """
)


# Fields with subfields are compared in pairs, unlike repeated simple fields.
repeated_fields = " ".join(["... on Node { f { x } }"] * 10)


@contextmanager
def budget_of(limit):
    # Temporarily lower the module-level complexity budget so the budget tests can
    # trigger the guard with small, fast queries.
    saved = overlapping_module.MAX_COMPLEXITY_BUDGET
    overlapping_module.MAX_COMPLEXITY_BUDGET = limit
    try:
        yield
    finally:
        overlapping_module.MAX_COMPLEXITY_BUDGET = saved


@contextmanager
def max_field_comparisons_of(limit):
    saved = overlapping_module.MAX_FIELD_COMPARISONS
    overlapping_module.MAX_FIELD_COMPARISONS = limit
    try:
        yield
    finally:
        overlapping_module.MAX_FIELD_COMPARISONS = saved


def describe_validate_overlapping_fields_can_be_merged():
    def compares_the_type_of_typename_across_mutually_exclusive_fragments():
        schema = build_schema(
            """
            type Query { result: Result }
            union Result = A | B
            type A { id: ID! }
            type B { id: ID! }
            """
        )
        assert_errors(
            """
            {
              result {
                ... on A { value: __typename }
                ... on B { value: id }
              }
            }
            """,
            [
                {
                    "message": "Fields 'value' conflict"
                    " because they return conflicting types 'String!' and 'ID!'."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(4, 28), (5, 28)],
                }
            ],
            schema,
        )

    def compares_wrapped_return_types_across_object_types():
        schema = build_schema(
            """
            type Query { result: Result }
            union Result = A | B
            type A { value: [Int!]! }
            type B { value: [String!]! }
            """
        )
        errors = validate(
            schema,
            parse(
                """
                {
                  result {
                    ... on A { value value }
                    ... on B { value value }
                  }
                }
                """
            ),
            [OverlappingFieldsCanBeMergedRule],
        )
        message = (
            "Fields 'value' conflict because they return conflicting types"
            " '[Int!]!' and '[String!]!'."
            " Use different aliases on the fields to fetch both if this was"
            " intentional."
        )
        assert [error.message for error in errors] == [message] * 4

    def retains_the_first_described_conflict_when_abbreviating_locations():
        schema = build_schema("type Query { child: Query, left: Int, right: Int }")

        def fields(name):
            return (
                f"early: child {{ cause: {name} }}\n"
                f"middle: {'child { ' * 10} leaf: {name} {' }' * 10}\n"
                f"late: {'child { ' * 10} leaf: {name} {' }' * 10}\n"
            )

        errors = validate(
            schema,
            parse(f"{{ child {{ {fields('left')} }} child {{ {fields('right')} }} }}"),
            [OverlappingFieldsCanBeMergedRule],
        )
        assert len(errors) == 1
        assert "subfields 'early' conflict" in errors[0].message
        assert errors[0].locations
        assert len(errors[0].locations) == 40
        assert errors[0].nodes
        aliases = [
            node.alias.value
            for node in errors[0].nodes
            if isinstance(node, FieldNode) and node.alias
        ]
        assert aliases.count("cause") == 2

    def omits_large_fragment_arguments_only_in_descriptions():
        schema = build_schema("scalar Input type Query { field(value: Input): String }")
        words = "small words " * 24
        document = parse(
            f"""
            {{ ...Local(x: "{words}") ...Local(x: 2) }}
            fragment Local($x: Input) on Query {{ field(value: $x) }}
            """,
            experimental_fragment_arguments=True,
        )
        errors = validate(schema, document, [OverlappingFieldsCanBeMergedRule])
        assert [error.message for error in errors] == [
            (
                "Spreads 'Local' conflict because Local(...) and Local(x: 2)"
                " have different fragment arguments."
            )
        ]
        assert words in print_ast(document)

    def prints_structured_fragment_arguments_in_conflict_descriptions():
        schema = build_schema("scalar Input type Query { field(value: Input): String }")
        document = parse(
            """
            query ($outside: Int) {
              ...Local(x: { list: [null, true, false, 1, 1.5, "text", $outside] })
              ...Local(x: 0)
            }
            fragment Local($x: Input) on Query { field(value: $x) }
            """,
            experimental_fragment_arguments=True,
        )
        errors = validate(schema, document, [OverlappingFieldsCanBeMergedRule])
        assert [error.message for error in errors] == [
            (
                "Spreads 'Local' conflict because Local(x:"
                ' { list: [null, true, false, 1, 1.5, "text", $outside] })'
                " and Local(x: 0) have different fragment arguments."
            )
        ]

    def retains_leaf_locations_when_abbreviating_a_long_conflict_path():
        schema = build_schema("type Query { child: Query, left: Int, right: Int }")
        first = "child { " * 21 + "same: left" + " }" * 21
        second = "child { " * 21 + "same: right" + " }" * 21
        errors = validate(
            schema, parse(f"{{ {first} {second} }}"), [OverlappingFieldsCanBeMergedRule]
        )
        assert len(errors) == 1
        assert errors[0].locations
        assert len(errors[0].locations) == 40
        assert errors[0].nodes
        aliases = [
            node.alias.value
            for node in errors[0].nodes
            if isinstance(node, FieldNode) and node.alias
        ]
        assert aliases.count("same") == 2

    def retains_small_nested_descriptions_and_conflict_locations():
        schema = build_schema("type Query { child: Query, left: Int, right: Int }")
        first = "child { " * 7 + "same: left" + " }" * 7
        second = "child { " * 7 + "same: right" + " }" * 7
        errors = validate(
            schema, parse(f"{{ {first} {second} }}"), [OverlappingFieldsCanBeMergedRule]
        )
        assert len(errors) == 1
        assert "'left' and 'right' are different fields" in errors[0].message
        assert errors[0].locations
        assert len(errors[0].locations) == 16
        assert errors[0].nodes
        aliases = [
            node.alias.value
            for node in errors[0].nodes
            if isinstance(node, FieldNode) and node.alias
        ]
        assert aliases.count("same") == 2

    def abbreviates_long_names_in_conflict_messages():
        schema = build_schema("type Query { field(value: Int): String }")
        name = "name" * 260
        document = parse(f"{{ {name}: {name} {name}: field }}")
        errors = validate(schema, document, [OverlappingFieldsCanBeMergedRule])
        assert len(errors) == 1
        assert name[:1000] + "..." in errors[0].message
        assert name not in errors[0].message
        assert errors[0].locations
        assert len(errors[0].locations) == 2

    def abbreviates_long_lists_of_nested_reasons():
        schema = build_schema("type Query { child: Query, left: Int, right: Int }")
        names = [f"field{i}_{'detail' * 40}" for i in range(5)]
        first = " ".join(f"{name}: left" for name in names)
        second = " ".join(f"{name}: right" for name in names)
        errors = validate(
            schema,
            parse(f"{{ child {{ {first} }} child {{ {second} }} }}"),
            [OverlappingFieldsCanBeMergedRule],
        )
        assert len(errors) == 1
        assert "..." in errors[0].message
        assert len(errors[0].message) < 1200
        assert errors[0].locations
        assert len(errors[0].locations) == 12

    def reports_conflicts_without_source_locations():
        schema = build_schema("type Query { field(value: Int): String }")
        document = parse("{ field(value: 1) field(value: 2) }", no_location=True)
        errors = validate(schema, document)
        assert [error.message for error in errors] == [
            (
                "Fields 'field' conflict because they have differing arguments."
                " Use different aliases on the fields"
                " to fetch both if this was intentional."
            )
        ]
        assert errors[0].locations is None

    def reports_fragment_argument_conflicts_when_one_spread_omits_arguments():
        schema = build_schema("type Query { field(value: Int): String }")
        document = parse(
            """
            { ...Local ...Local(x: 1) }
            fragment Local($x: Int) on Query { field(value: $x) }
            """,
            experimental_fragment_arguments=True,
        )
        assert [error.message for error in validate(schema, document)] == [
            (
                "Spreads 'Local' conflict because Local and Local(x: 1)"
                " have different fragment arguments."
            )
        ]

    def compares_spreads_that_supply_only_some_declared_arguments():
        schema = build_schema("type Query { field(value: Int): String }")
        document = parse(
            """
            { ...Local(x: 1) ...Local(x: 1, y: 2) ...Local(x: 1) }
            fragment Local($x: Int, $y: Int) on Query { field(value: $x) }
            """,
            experimental_fragment_arguments=True,
        )
        errors = validate(schema, document, [OverlappingFieldsCanBeMergedRule])
        assert [error.message for error in errors] == [
            (
                "Spreads 'Local' conflict because Local(x: 1) and Local(x: 1, y: 2)"
                " have different fragment arguments."
            ),
            (
                "Spreads 'Local' conflict because Local(x: 1, y: 2) and Local(x: 1)"
                " have different fragment arguments."
            ),
        ]

    def keeps_similarly_named_variables_from_different_scopes_distinct():
        schema = build_schema("type Query { field(value: Int): String }")
        document = parse(
            """
            query ($__1_x: Int) {
              ...Local(x: 1)
              field(value: $__1_x)
            }
            fragment Local($x: Int) on Query { field(value: $x) }
            """,
            experimental_fragment_arguments=True,
        )
        assert [error.message for error in validate(schema, document)] == [
            (
                "Fields 'field' conflict because they have differing arguments."
                " Use different aliases on the fields"
                " to fetch both if this was intentional."
            )
        ]

    def describe_fragment_arguments_must_produce_fields_that_can_be_merged():
        def compares_undeclared_spread_arguments():
            assert_errors(
                """
                query Query($x: Int, $y: Int) {
                  ...WithArgs(y: $y, x: $x, ignored: true)
                  ...WithArgs(x: $x, y: $y)
                }
                fragment WithArgs($y: Int, $x: Int) on Type {
                  a(x: $x)
                  b(y: $y)
                }
                """,
                [
                    {
                        "message": "Spreads 'WithArgs' conflict because"
                        " WithArgs(y: $y, x: $x, ignored: true)"
                        " and WithArgs(x: $x, y: $y)"
                        " have different fragment arguments.",
                        "locations": [(3, 19), (4, 19)],
                    }
                ],
            )

        def compares_repeated_argument_names_on_written_spread_calls():
            assert_errors(
                """
                {
                  ...F(x: 1, x: 1)
                  ...F(x: 1)
                }
                fragment F($x: Int) on Type { a(x: $x) }
                """,
                [
                    {
                        "message": "Spreads 'F' conflict because"
                        " F(x: 1, x: 1) and F(x: 1)"
                        " have different fragment arguments.",
                        "locations": [(3, 19), (4, 19)],
                    }
                ],
            )

        def does_not_report_a_conflict_for_identical_repeated_arguments():
            assert_valid(
                """
                { ...F(x: 1, x: 2) ...F(x: 1, x: 2) }
                fragment F($x: Int) on Type { a(x: $x) }
                """
            )

        def ignores_supplied_argument_order_including_undeclared_arguments():
            assert_valid(
                """
                { ...F(extra: true, n: 1) ...F(n: 1, extra: true) }
                fragment F($n: Int) on Type { a(x: $n) }
                """
            )

        def compares_a_bare_spread_with_arguments_for_a_fragment_without_parameters():
            # compares a bare spread with arguments supplied to a fragment without
            # parameters
            schema = build_schema("type Query { value: Int }")
            document = parse(
                """
                query { ...F ...Wrapper }
                fragment F on Query { value }
                fragment Wrapper on Query { ...F(extra: 1) }
                """,
                experimental_fragment_arguments=True,
            )
            assert validate(schema, document) == [
                {
                    "message": "Spreads 'F' conflict because F and F(extra: 1)"
                    " have different fragment arguments.",
                    "locations": [(2, 25), (4, 45)],
                },
                {
                    "message": "Unknown argument 'extra' on fragment 'F'.",
                    "locations": [(4, 50)],
                },
            ]

        def allows_conflicting_spreads_at_different_depths():
            assert_valid(
                """
                query ValidDifferingFragmentArgs(
                  $command1: DogCommand, $command2: DogCommand
                ) {
                  dog {
                    ...DoesKnowCommand(command: $command1)
                    mother {
                      ...DoesKnowCommand(command: $command2)
                    }
                  }
                }
                fragment DoesKnowCommand($command: DogCommand) on Dog {
                  doesKnowCommand(dogCommand: $command)
                }
                """
            )

        def allows_spreads_without_provided_arguments():
            assert_valid(
                """
                {
                  ...WithArgs
                  ...WithArgs
                }
                fragment WithArgs($x: Int) on Type {
                  a(x: $x)
                }
                """
            )

        def leaves_a_cycle_with_fragment_arguments_to_no_fragment_cycles_rule():
            schema = build_schema("type Query { name(id: Int): String }")
            document = parse(
                """
                {
                  name
                  ...A(x: 1)
                }
                fragment A($x: Int) on Query {
                  name
                  ...A(x: $x)
                }
                """,
                experimental_fragment_arguments=True,
            )
            assert validate(schema, document, [OverlappingFieldsCanBeMergedRule]) == []
            assert validate(schema, document) == [
                {
                    "message": "Cannot spread fragment 'A' within itself.",
                    "locations": [(8, 19)],
                }
            ]

        def only_ignores_the_spread_closing_a_cycle_and_not_an_equal_one():
            # AST nodes without locations are equal if they have the same content.
            schema = build_schema("type Query { a: Int b: Int }")
            document = parse(
                """
                { k: b ...A(x: 1) }
                fragment A($x: Int) on Query { k: a ...A(x: 1) }
                """,
                no_location=True,
                experimental_fragment_arguments=True,
            )
            errors = validate(schema, document, [OverlappingFieldsCanBeMergedRule])
            assert len(errors) == 1
            assert "'b' and 'a' are different fields" in errors[0].message

        def terminates_when_two_fragments_forward_variables_to_each_other():
            assert_valid(
                """
                {
                  name
                  ...A(x: 1)
                }
                fragment A($x: Int) on T {
                  name
                  ...B(y: $x)
                }
                fragment B($y: Int) on T {
                  name
                  ...A(x: $y)
                }
                """
            )

        def encounters_conflict_in_fragments():
            assert_errors(
                """
                {
                  ...WithArgs(x: 3)
                  ...WithArgs(x: 4)
                }
                fragment WithArgs($x: Int) on Type {
                  a(x: $x)
                }
                """,
                [
                    {
                        "message": "Spreads 'WithArgs' conflict because"
                        " WithArgs(x: 3) and WithArgs(x: 4)"
                        " have different fragment arguments.",
                        "locations": [(3, 19), (4, 19)],
                    },
                ],
            )

        def describe_mutually_exclusive_parent_types():
            schema = build_schema(
                """
                interface Pet { owner: Human }
                type Dog implements Pet { owner: Human }
                type Cat implements Pet { owner: Human }
                type Human { name(surname: Boolean): String }
                type Query { pet: Pet }
                """
            )
            fragment = """
                fragment Name($surname: Boolean) on Human {
                  name(surname: $surname)
                }
                """

            def allows_differing_arguments_below_mutually_exclusive_fields():
                assert_valid(
                    """
                    {
                      pet {
                        ... on Dog { owner { ...Name(surname: true) } }
                        ... on Cat { owner { ...Name(surname: false) } }
                      }
                    }
                    """
                    + fragment,
                    schema=schema,
                )

            def rejects_differing_arguments_below_overlapping_parent_fields():
                assert_errors(
                    """
                    {
                      pet {
                        owner { ...Name(surname: true) }
                        ... on Cat { owner { ...Name(surname: false) } }
                      }
                    }
                    """
                    + fragment,
                    [
                        {
                            "message": "Spreads 'Name' conflict"
                            " because Name(surname: true) and Name(surname: false)"
                            " have different fragment arguments.",
                            "locations": [(4, 33), (5, 46)],
                        }
                    ],
                    schema,
                )

            def rejects_differing_arguments_within_one_selection_set():
                assert_errors(
                    """
                    {
                      pet {
                        ... on Dog { ...OwnerName(surname: true) }
                        ... on Cat { ...OwnerName(surname: false) }
                      }
                    }
                    fragment OwnerName($surname: Boolean) on Pet {
                      owner { name(surname: $surname) }
                    }
                    """,
                    [
                        {
                            "message": "Spreads 'OwnerName' conflict because"
                            " OwnerName(surname: true) and OwnerName(surname: false)"
                            " have different fragment arguments.",
                            "locations": [(4, 38), (5, 38)],
                        }
                    ],
                    schema,
                )

        def reports_the_written_spread_pair_in_each_operation_even_when_reversed():
            assert_errors(
                """
                query First {
                  ...WithArgs(x: 3)
                  ...WithArgs(x: 4)
                }
                query Second {
                  ...WithArgs(x: 4)
                  ...WithArgs(x: 3)
                }
                fragment WithArgs($x: Int) on Type {
                  a(x: $x)
                }
                """,
                [
                    {
                        "message": "Spreads 'WithArgs' conflict because"
                        " WithArgs(x: 3) and WithArgs(x: 4)"
                        " have different fragment arguments.",
                        "locations": [(3, 19), (4, 19)],
                    },
                    {
                        "message": "Spreads 'WithArgs' conflict because"
                        " WithArgs(x: 4) and WithArgs(x: 3)"
                        " have different fragment arguments.",
                        "locations": [(7, 19), (8, 19)],
                    },
                ],
            )

        def reports_every_conflicting_pair_of_repeated_spreads_within_its_operation():
            # reports every conflicting pair of repeated spreads within its own
            # operation
            schema = build_schema("type Query { value(x: Int): Int }")
            document = parse(
                """
                query First {
                  ...F(x: 1)
                  ...F(x: 2)
                  ...F(x: 1)
                  ...F(x: 2)
                }
                query EqualOnly { ...F(x: 1) ...F(x: 1) }
                query Second {
                  ...F(x: 2)
                  ...F(x: 1)
                  ...F(x: 2)
                  ...F(x: 1)
                }
                fragment F($x: Int) on Query { value(x: $x) }
                """,
                experimental_fragment_arguments=True,
            )
            errors = validate(schema, document)
            assert [
                [location.line for location in error.locations or []]
                for error in errors
            ] == [
                [3, 4],
                [3, 6],
                [4, 5],
                [5, 6],
                [10, 11],
                [10, 13],
                [11, 12],
                [12, 13],
            ]

        def reports_the_same_written_pair_only_once_across_variable_scopes():
            assert_errors(
                """
                query First { ...A(x: 1) ...B }
                query Second { ...B ...A(x: 2) }
                fragment A($x: Int) on Type { ...F(x: $x) }
                fragment B on Type { ...F(x: 3) }
                fragment F($x: Int) on Type { a(x: $x) }
                """,
                [
                    {
                        "message": "Spreads 'F' conflict because F(x: $x) and F(x: 3)"
                        " have different fragment arguments.",
                        "locations": [(4, 47), (5, 38)],
                    }
                ],
            )

        def reports_each_written_spread_that_conflicts_with_one_in_a_shared_fragment():
            # reports each written spread that conflicts with a spread in a shared
            # fragment
            schema = build_schema("type Query { value(x: Int): Int }")
            document = parse(
                """
                query First {
                  ...WithArgs(x: 1)
                  ...Wrapper
                }
                query Second {
                  ...Wrapper
                  ...WithArgs(x: 1)
                }
                fragment Wrapper on Query { ...Inner }
                fragment Inner on Query { ...WithArgs(x: 2) }
                fragment WithArgs($x: Int) on Query { value(x: $x) }
                """,
                experimental_fragment_arguments=True,
            )
            errors = validate(schema, document)
            assert [error.locations for error in errors] == [
                [(3, 19), (11, 43)],
                [(8, 19), (11, 43)],
            ]

        def reports_each_conflicting_spread_even_when_another_has_identical_arguments():
            # reports each conflicting spread even when another occurrence has
            # identical arguments
            schema = build_schema(
                """
                interface Pet { name(x: Int): String }
                type Dog implements Pet { name(x: Int): String }
                type Cat implements Pet { name(x: Int): String }
                type Query { pet: Pet }
                """
            )
            document = parse(
                """
                {
                  pet {
                    ... on Dog { ...Name(x: 1) }
                    ... on Dog { ...Name(x: 2) }
                    ... on Cat { ...Name(x: 1) }
                  }
                }
                fragment Name($x: Int) on Pet { name(x: $x) }
                """,
                experimental_fragment_arguments=True,
            )
            errors = validate(schema, document)
            assert [error.locations for error in errors] == [
                [(4, 34), (5, 34)],
                [(5, 34), (6, 34)],
            ]
            limited_errors = validate(schema, document, max_errors=1)
            assert [error.message for error in limited_errors] == [
                errors[0].message,
                "Too many validation errors, error limit reached. Validation aborted.",
            ]

        def prints_the_arguments_from_each_reported_spread_site():
            assert_errors(
                """
                {
                  ...F(x: 1, y: 2)
                  ...F(y: 2, x: 1)
                  ...F(x: 3)
                }
                fragment F($x: Int, $y: Int) on Type { a(x: $x) }
                """,
                [
                    {
                        "message": "Spreads 'F' conflict because"
                        " F(x: 1, y: 2) and F(x: 3)"
                        " have different fragment arguments.",
                        "locations": [(3, 19), (5, 19)],
                    },
                    {
                        "message": "Spreads 'F' conflict because"
                        " F(y: 2, x: 1) and F(x: 3)"
                        " have different fragment arguments.",
                        "locations": [(4, 19), (5, 19)],
                    },
                ],
            )

        def checks_fragment_arguments_in_each_variable_scope():
            assert_errors(
                """
                fragment Outer($x: Int, $y: Int) on Type {
                  ...WithArgs(x: $x)
                  ...WithArgs(x: $y)
                }
                fragment WithArgs($x: Int) on Type {
                  a(x: $x)
                }
                query Example($x: Int, $y: Int) {
                  ...WithArgs(x: $x)
                  ...WithArgs(x: $y)
                }
                """,
                [
                    {
                        "message": "Spreads 'WithArgs' conflict because"
                        " WithArgs(x: $x) and WithArgs(x: $y)"
                        " have different fragment arguments.",
                        "locations": [(3, 19), (4, 19)],
                    },
                    {
                        "message": "Spreads 'WithArgs' conflict because"
                        " WithArgs(x: $x) and WithArgs(x: $y)"
                        " have different fragment arguments.",
                        "locations": [(10, 19), (11, 19)],
                    },
                ],
            )

        def allows_overlapping_fields_with_identical_operation_variables():
            assert_valid(
                """
                query ($y: Int = 1) {
                  a(x: $y)
                  ...WithArgs(x: 1)
                }
                fragment WithArgs($x: Int = 1) on Type {
                  a(x: $y)
                }
                """
            )

        def rejects_overlapping_fields_whose_variables_have_different_definitions():
            assert_errors(
                """
                query ($y: Int = 1) {
                  a(x: $y)
                  ...WithArgs(x: $y)
                }
                fragment WithArgs($x: Int) on Type {
                  a(x: $x)
                }
                """,
                [
                    {
                        "message": "Fields 'a' conflict because they have"
                        " differing arguments. Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [(3, 19), (7, 19)],
                    },
                ],
            )

        def rejects_overlapping_fields_with_different_nested_variable_definitions():
            assert_errors(
                """
                query ($z: Int = 1) {
                  a(x: $z)
                  ...WithArgs(y: $z)
                }
                fragment WithArgs($y: Int) on Type {
                  ...NestedWithArgs(x: $y)
                }
                fragment NestedWithArgs($x: Int) on Type {
                  a(x: $x)
                }
                """,
                [
                    {
                        "message": "Fields 'a' conflict because they have"
                        " differing arguments. Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [(3, 19), (10, 19)],
                    },
                ],
            )

        def rejects_a_fragment_variable_even_when_its_default_matches_a_literal():
            assert_errors(
                """
                query {
                  a(x: 1)
                  ...WithArgs
                }
                fragment WithArgs($x: Int = 1) on Type {
                  a(x: $x)
                }
                """,
                [
                    {
                        "message": "Fields 'a' conflict because they have"
                        " differing arguments. Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [(3, 19), (7, 19)],
                    },
                ],
            )

        def keeps_omitted_fragment_variable_distinct_from_shadowed_operation_variable():
            assert_errors(
                """
                query ($x: Int) {
                  a(x: $x)
                  ...WithArgs
                }
                fragment WithArgs($x: Int) on Type {
                  a(x: $x)
                }
                """,
                [
                    {
                        "message": "Fields 'a' conflict because their arguments"
                        " reference variables from different scopes. Use different"
                        " aliases on the fields to fetch both if this was intentional.",
                        "locations": [(3, 19), (7, 19)],
                    },
                ],
            )

        def raises_errors_with_conflicting_args_via_operation_variables():
            assert_errors(
                """
                query ($y: Int = 1) {
                  a(x: $y)
                  ...WithArgs
                }
                fragment WithArgs($x: Int = 1) on Type {
                  a(x: $x)
                }
                """,
                [
                    {
                        "message": "Fields 'a' conflict because they have"
                        " differing arguments. Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [(3, 19), (7, 19)],
                    },
                ],
            )

        def rejects_fields_using_list_variables_with_different_definitions():
            assert_errors(
                """
                query Query($stringListVarY: [String]) {
                  complicatedArgs {
                    stringListArgField(stringListArg: $stringListVarY)
                    ...WithArgs(stringListVarX: $stringListVarY)
                  }
                }
                fragment WithArgs($stringListVarX: [String]) on Type {
                  stringListArgField(stringListArg: $stringListVarX)
                }
                """,
                [
                    {
                        "message": "Fields 'stringListArgField' conflict because"
                        " they have differing arguments. Use different aliases"
                        " on the fields to fetch both if this was intentional.",
                        "locations": [(4, 21), (9, 19)],
                    },
                ],
            )

        def rejects_nested_list_values_with_different_variable_definitions():
            assert_errors(
                """
                query Query($stringListVarY: [String]) {
                  complicatedArgs {
                    stringListArgField(stringListArg: [$stringListVarY, "fixed"])
                    ...WithArgs(stringListVarX: $stringListVarY)
                  }
                }
                fragment WithArgs($stringListVarX: [String]) on Type {
                  stringListArgField(stringListArg: [$stringListVarX, "fixed"])
                }
                """,
                [
                    {
                        "message": "Fields 'stringListArgField' conflict because"
                        " they have differing arguments. Use different aliases"
                        " on the fields to fetch both if this was intentional.",
                        "locations": [(4, 21), (9, 19)],
                    },
                ],
            )

        def rejects_fields_using_input_object_variables_with_different_definitions():
            assert_errors(
                """
                query Query($complexVarY: ComplexInput) {
                  complicatedArgs {
                    complexArgField(complexArg: $complexVarY)
                    ...WithArgs(complexVarX: $complexVarY)
                  }
                }
                fragment WithArgs($complexVarX: ComplexInput) on Type {
                  complexArgField(complexArg: $complexVarX)
                }
                """,
                [
                    {
                        "message": "Fields 'complexArgField' conflict because they have"
                        " differing arguments. Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [(4, 21), (9, 19)],
                    },
                ],
            )

        def rejects_nested_input_values_with_different_variable_definitions():
            assert_errors(
                """
                query Query($boolVarY: Boolean) {
                  complicatedArgs {
                    complexArgField(complexArg: {requiredArg: $boolVarY})
                    ...WithArgs(boolVarX: $boolVarY)
                  }
                }
                fragment WithArgs($boolVarX: Boolean) on Type {
                  complexArgField(complexArg: {requiredArg: $boolVarX})
                }
                """,
                [
                    {
                        "message": "Fields 'complexArgField' conflict because they have"
                        " differing arguments. Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [(4, 21), (9, 19)],
                    },
                ],
            )

        def rejects_fragment_spreads_whose_variables_have_different_definitions():
            assert_errors(
                """
                query Query($value: Int) {
                  ...A(value: $value)
                  ...B(value: $value)
                }
                fragment A($value: Int) on Type {
                  ...Shared(size: $value)
                }
                fragment B($value: Int) on Type {
                  ...Shared(size: $value)
                }
                fragment Shared($size: Int) on Type {
                  a(x: $size)
                }
                """,
                [
                    {
                        "message": "Spreads 'Shared' conflict because"
                        " Shared(size: $value) and Shared(size: $value)"
                        " reference variables from different scopes.",
                        "locations": [(7, 19), (10, 19)],
                    },
                ],
            )

        def allows_repeated_spreads_with_the_same_local_variable_definitions():
            assert_valid(
                """
                query Query($size: Int) {
                  ...Wrapper(size: $size)
                  ...Wrapper(size: $size)
                }
                fragment Wrapper($size: Int) on Type {
                  a(x: $size)
                }
                """
            )

        def compares_every_fragment_argument_when_fields_use_a_fragment_variable():
            # compares every supplied fragment argument when merging fields that use
            # a fragment variable
            schema = build_schema(
                "type Query { child: Query, value(arg: Int): Int, f(arg: Int): Int }"
            )

            def query(inner_y):
                return f"""
                    {{
                      ...F(x: 1, y: 1)
                      child {{ ...F(x: 1, y: {inner_y}) }}
                    }}
                    fragment F($x: Int, $y: Int) on Query {{
                      value(arg: $x)
                      child {{ value(arg: $x) }}
                      f(arg: $y)
                    }}
                    """

            # The commandAndOwnerPets example in graphql-spec#1081 changes the
            # argument the field uses. Here both value fields still receive $x.
            # SameVariableScope calls SameArguments on the two spreads of F, so
            # changing only y makes the fields at child.value conflict.
            assert_valid(query(1), schema=schema)
            errors = validate(
                schema, parse(query(2), experimental_fragment_arguments=True)
            )
            assert len(errors) == 1
            assert errors[0].message == (
                "Fields 'child' conflict because subfields 'value' conflict"
                " because their arguments use a variable from spreads of 'F'"
                " with different fragment arguments. Use different aliases"
                " on the fields to fetch both if this was intentional."
            )

        def compares_a_shared_selection_set_in_distinct_variable_scopes():
            schema = build_schema("type Query { child: Query, value(arg: Int): Int }")
            document = parse(
                """
                query ($x: Int) {
                  child { value(arg: $x) }
                  child { ...Local(x: 1) }
                }
                fragment Local($x: Int) on Query { value(arg: $x) }
                """,
                experimental_fragment_arguments=True,
            )
            operation = next(
                definition
                for definition in document.definitions
                if isinstance(definition, OperationDefinitionNode)
            )
            field = next(
                selection
                for selection in operation.selection_set.selections
                if isinstance(selection, FieldNode)
            )
            selection_set = field.selection_set
            assert selection_set
            shared_document = replace(
                document,
                definitions=tuple(
                    replace(definition, selection_set=selection_set)
                    if isinstance(definition, FragmentDefinitionNode)
                    else definition
                    for definition in document.definitions
                ),
            )
            for ast in (document, shared_document):
                assert [error.message for error in validate(schema, ast)] == [
                    (
                        "Fields 'child' conflict because subfields 'value' conflict"
                        " because their arguments reference variables"
                        " from different scopes. Use different aliases"
                        " on the fields to fetch both if this was intentional."
                    )
                ]

        def encounters_nested_field_conflict_in_fragments_that_could_merge():
            assert_errors(
                """
                query ValidDifferingFragmentArgs(
                  $command1: DogCommand, $command2: DogCommand
                ) {
                  dog {
                    ...DoesKnowCommandNested(command: $command1)
                    mother {
                      ...DoesKnowCommandNested(command: $command2)
                    }
                  }
                }
                fragment DoesKnowCommandNested($command: DogCommand) on Dog {
                  doesKnowCommand(dogCommand: $command)
                  mother {
                    doesKnowCommand(dogCommand: $command)
                  }
                }
                """,
                [
                    {
                        "message": "Fields 'mother' conflict because subfields"
                        " 'doesKnowCommand' conflict because their arguments use a"
                        " variable from spreads of 'DoesKnowCommandNested' with"
                        " different fragment arguments. Use different aliases on"
                        " the fields to fetch both if this was intentional.",
                        "locations": [(7, 21), (15, 21), (14, 19), (13, 19)],
                    },
                ],
            )

        def encounters_nested_conflict_in_fragments():
            assert_errors(
                """
                {
                  connection {
                    edges {
                      ...WithArgs(x: 3)
                    }
                  }
                  ...Connection
                }
                fragment Connection on Type {
                  connection {
                    edges {
                      ...WithArgs(x: 4)
                    }
                  }
                }
                fragment WithArgs($x: Int) on Type {
                  a(x: $x)
                }
                """,
                [
                    {
                        "message": "Spreads 'WithArgs' conflict because"
                        " WithArgs(x: 3) and WithArgs(x: 4)"
                        " have different fragment arguments.",
                        "locations": [(5, 23), (13, 23)],
                    },
                ],
            )

    def merges_repeated_bare_spreads_within_and_across_selection_sets():
        spreads = "...Name " * 1000
        assert_valid(
            f"""
            fragment Both on Dog {{ {spreads} ...Other }}
            fragment Other on Dog {{ {spreads} }}
            fragment Name on Dog {{ name }}
            """
        )

    def merges_repeated_simple_fields_within_and_across_selection_sets():
        fields = "name " * 1000
        assert_valid(
            f"""
            fragment Both on Dog {{ {fields} ...Other }}
            fragment Other on Dog {{ {fields} }}
            """
        )

    def merges_repeated_fields_with_equivalent_list_and_non_null_types():
        schema = build_schema(
            """
            type Query { result: Result }
            union Result = A | B
            type A { ids: [ID!]! }
            type B { ids: [ID!]! }
            """
        )
        fields = "ids " * 500
        assert_valid(
            f"""
            {{
              result {{
                ... on A {{ {fields} }}
                ... on B {{ {fields} }}
              }}
              result {{
                ... on B {{ {fields} }}
              }}
            }}
            """,
            schema=schema,
        )

    def counts_each_wrapper_when_checking_a_group_of_simple_fields():
        # 100 wrappers per comparison, with a budget of 500,000.
        type_ = "[" * 50 + "ID" + "]!" * 50
        schema = build_schema(
            f"""
            type Query {{ result: Result }}
            union Result = A | B
            type A {{ ids: {type_} }}
            type B {{ ids: {type_} }}
            """
        )
        assert_errors(
            f"""
            {{
              result {{
                ... on A {{ ids }}
                ... on B {{ {"ids " * 5001} }}
              }}
            }}
            """,
            [{"message": "Validation aborted."}],
            schema=schema,
        )

    def unique_fields():
        assert_valid(
            """
            fragment uniqueFields on Dog {
              name
              nickname
            }
            """
        )

    def identical_fields():
        assert_valid(
            """
            fragment mergeIdenticalFields on Dog {
              name
              name
            }
            """
        )

    def identical_fields_with_identical_args():
        assert_valid(
            """
            fragment mergeIdenticalFieldsWithIdenticalArgs on Dog {
              doesKnowCommand(dogCommand: SIT)
              doesKnowCommand(dogCommand: SIT)
            }
            """
        )

    def identical_fields_with_identical_directives():
        assert_valid(
            """
            fragment mergeSameFieldsWithSameDirectives on Dog {
              name @include(if: true)
              name @include(if: true)
            }
            """
        )

    def different_args_with_different_aliases():
        assert_valid(
            """
            fragment differentArgsWithDifferentAliases on Dog {
              knowsSit: doesKnowCommand(dogCommand: SIT)
              knowsDown: doesKnowCommand(dogCommand: DOWN)
            }
            """
        )

    def different_directives_with_different_aliases():
        assert_valid(
            """
            fragment differentDirectivesWithDifferentAliases on Dog {
              nameIfTrue: name @include(if: true)
              nameIfFalse: name @include(if: false)
            }
            """
        )

    def different_skip_or_include_directives_accepted():
        # Note: Differing skip/include directives don't create an ambiguous
        # return value and are acceptable in conditions where differing runtime
        # values may have the same desired effect of including/skipping a field
        assert_valid(
            """
            fragment differentDirectivesWithDifferentAliases on Dog {
              name
              name @include(if: true)
              name @include(if: false)
            }
            """
        )

    def stream_directive_used_on_different_instances_of_the_same_field():
        assert_errors(
            """
            fragment differentDirectivesWithDifferentAliases on Dog {
              name @stream(label: "streamLabel", initialCount: 1)
              name @stream(label: "streamLabel", initialCount: 1)
            }
            """,
            [
                {
                    "message": "Fields 'name' conflict because they have overlapping"
                    " stream directives."
                    " See https://github.com/graphql/defer-stream-wg/discussions/100."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def different_stream_directive_label():
        assert_errors(
            """
            fragment conflictingArgs on Dog {
              name @stream(label: "streamLabel", initialCount: 1)
              name @stream(label: "anotherLabel", initialCount: 1)
            }
            """,
            [
                {
                    "message": "Fields 'name' conflict because they have overlapping"
                    " stream directives. Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def different_stream_directive_initial_count():
        assert_errors(
            """
            fragment conflictingArgs on Dog {
              name @stream(label: "streamLabel", initialCount: 1)
              name @stream(label: "streamLabel", initialCount: 2)
            }
            """,
            [
                {
                    "message": "Fields 'name' conflict because they have overlapping"
                    " stream directives. Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def different_stream_directive_first_missing_args():
        assert_errors(
            """
            fragment conflictingArgs on Dog {
              name @stream
              name @stream(label: "streamLabel", initialCount: 1)
            }
            """,
            [
                {
                    "message": "Fields 'name' conflict because they have overlapping"
                    " stream directives. Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def different_stream_directive_second_missing_args():
        assert_errors(
            """
            fragment conflictingArgs on Dog {
              name @stream(label: "streamLabel", initialCount: 1)
              name @stream
            }
            """,
            [
                {
                    "message": "Fields 'name' conflict because they have overlapping"
                    " stream directives. Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def different_stream_directive_extra_argument():
        assert_errors(
            """
            fragment conflictingArgs on Dog {
              name @stream(label: "streamLabel", initialCount: 1)
              name @stream(label: "streamLabel", initialCount: 1, extraArg: true)
            }""",
            [
                {
                    "message": "Fields 'name' conflict because they have overlapping"
                    " stream directives. Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def mix_of_stream_and_no_stream():
        assert_errors(
            """
            fragment conflictingArgs on Dog {
              name @stream
              name
            }
            """,
            [
                {
                    "message": "Fields 'name' conflict because they have overlapping"
                    " stream directives. Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def different_stream_directive_both_missing_args():
        assert_errors(
            """
            fragment conflictingArgs on Dog {
              name @stream
              name @stream
            }
            """,
            [
                {
                    "message": "Fields 'name' conflict because they have overlapping"
                    " stream directives."
                    " See https://github.com/graphql/defer-stream-wg/discussions/100."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def same_aliases_with_different_field_targets():
        assert_errors(
            """
            fragment sameAliasesWithDifferentFieldTargets on Dog {
              fido: name
              fido: nickname
            }
            """,
            [
                {
                    "message": "Fields 'fido' conflict"
                    " because 'name' and 'nickname' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                    "path": None,
                }
            ],
        )

    def same_aliases_allowed_on_non_overlapping_fields():
        assert_valid(
            """
            fragment sameAliasesWithDifferentFieldTargets on Pet {
              ... on Dog {
                name
              }
              ... on Cat {
                name: nickname
              }
            }
            """
        )

    def alias_masking_direct_field_access():
        assert_errors(
            """
            fragment aliasMaskingDirectFieldAccess on Dog {
              name: nickname
              name
            }
            """,
            [
                {
                    "message": "Fields 'name' conflict"
                    " because 'nickname' and 'name' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def different_args_second_adds_an_argument():
        assert_errors(
            """
            fragment conflictingArgs on Dog {
              doesKnowCommand
              doesKnowCommand(dogCommand: HEEL)
            }
            """,
            [
                {
                    "message": "Fields 'doesKnowCommand' conflict"
                    " because they have differing arguments."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def different_args_second_missing_an_argument():
        assert_errors(
            """
            fragment conflictingArgs on Dog {
              doesKnowCommand(dogCommand: SIT)
              doesKnowCommand
            }
            """,
            [
                {
                    "message": "Fields 'doesKnowCommand' conflict"
                    " because they have differing arguments."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def different_args_first_has_two_second_missing_one():
        assert_errors(
            """
            fragment conflictingArgs on Dog {
              doesKnowCommand(dogCommand: SIT, atExpertLevel: true)
              doesKnowCommand(dogCommand: SIT)
            }
            """,
            [
                {
                    "message": "Fields 'doesKnowCommand' conflict"
                    " because they have differing arguments."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def conflicting_arg_values():
        assert_errors(
            """
            fragment conflictingArgs on Dog {
              doesKnowCommand(dogCommand: SIT)
              doesKnowCommand(dogCommand: HEEL)
            }
            """,
            [
                {
                    "message": "Fields 'doesKnowCommand' conflict"
                    " because they have differing arguments."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def conflicting_arg_names():
        assert_errors(
            """
            fragment conflictingArgs on Dog {
              isAtLocation(x: 0)
              isAtLocation(y: 0)
            }
            """,
            [
                {
                    "message": "Fields 'isAtLocation' conflict"
                    " because they have differing arguments."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def allows_different_args_where_no_conflict_is_possible():
        # This is valid since no object can be both a "Dog" and a "Cat", thus
        # these fields can never overlap.
        assert_valid(
            """
            fragment conflictingArgs on Pet {
              ... on Dog {
                name(surname: true)
              }
              ... on Cat {
                name
              }
            }
            """
        )

    def rejects_different_fields_on_an_interface_and_an_object_type():
        # A "Dog" is also a "Pet", thus these fields can overlap in both orders.
        assert_errors(
            """
            fragment interfaceFirst on Pet {
              ... on Pet {
                x: name
              }
              ... on Dog {
                x: nickname
              }
            }
            """,
            [
                {
                    "message": "Fields 'x' conflict"
                    " because 'name' and 'nickname' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(4, 17), (7, 17)],
                }
            ],
        )
        assert_errors(
            """
            fragment objectFirst on Pet {
              ... on Dog {
                x: nickname
              }
              ... on Pet {
                x: name
              }
            }
            """,
            [
                {
                    "message": "Fields 'x' conflict"
                    " because 'nickname' and 'name' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(4, 17), (7, 17)],
                }
            ],
        )

    def compares_each_occurrence_of_a_repeated_argument():
        assert_errors(
            """
            fragment conflictingArgs on Dog {
              doesKnowCommand(dogCommand: SIT, dogCommand: SIT)
              doesKnowCommand(dogCommand: HEEL, dogCommand: SIT)
            }
            """,
            [
                {
                    "message": "Fields 'doesKnowCommand' conflict"
                    " because they have differing arguments."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def allows_different_order_of_args():
        schema = build_schema(
            """
            type Query {
              someField(a: String, b: String): String
            }
            """
        )
        # This is valid since arguments are unordered, see:
        # https://spec.graphql.org/draft/#
        # sec-Language.Arguments.Arguments-are-unordered
        assert_valid(
            """
            {
              someField(a: null, b: null)
              someField(b: null, a: null)
            }
            """,
            schema=schema,
        )

    def allows_different_order_of_input_object_fields_in_arg_values():
        schema = build_schema(
            """
            input SomeInput {
              a: String
              b: String
            }

            type Query {
              someField(arg: SomeInput): String
            }
            """
        )
        # This is valid since input object fields are unordered, see:
        # https://spec.graphql.org/draft/#
        # sec-Input-Object-Values.Input-object-fields-are-unordered
        assert_valid(
            """
            {
              someField(arg: { a: null, b: null })
              someField(arg: { b: null, a: null })
            }
            """,
            schema=schema,
        )

    def compares_nested_input_values_with_empty_collections_and_block_strings():
        schema = build_schema(
            """
            input SomeInput {
              text: String
              children: [SomeInput]
            }
            type Query {
              someField(arg: SomeInput): String
            }
            """
        )
        assert_valid(
            """
            {
              someField(arg: {
                text: \"\"\"first line
second line\"\"\"
                children: [{ text: "value", children: [] }, {}]
              })
              someField(arg: {
                children: [{ children: [], text: "value" }, {}]
                text: \"\"\"first line
second line\"\"\"
              })
            }
            """,
            schema=schema,
        )

    def distinguishes_value_kinds_string_forms_and_collection_order():
        schema = build_schema("scalar Input type Query { field(value: Input): String }")
        values = [
            "1",
            "1.0",
            '"1"',
            '"""1"""',
            "true",
            "false",
            "null",
            "VALUE",
            "$value",
            "[]",
            "{}",
            "[1, 2]",
            "[2, 1]",
            "{ a: 1 }",
            "{ b: 1 }",
            "{ a: 2 }",
            "{ a: 1, a: 2 }",
            "{ a: 2, a: 1 }",
        ]
        for first in values:
            for second in values:
                document = parse(f"{{ field(value: {first}) field(value: {second}) }}")
                errors = validate(schema, document, [OverlappingFieldsCanBeMergedRule])
                assert len(errors) == (0 if first == second else 1)

    def compares_object_fields_without_changing_the_source_ast():
        schema = build_schema("scalar Input type Query { field(value: Input): String }")
        document = parse(
            """{
            field(value: { z: [{ b: 2, a: 1 }], a: true, a: false })
            field(value: { a: true, z: [{ a: 1, b: 2 }], a: false })
            }"""
        )
        before = print_ast(document)
        assert validate(schema, document, [OverlappingFieldsCanBeMergedRule]) == []
        assert print_ast(document) == before

    def accepts_several_overlapping_fields_with_identical_values():
        schema = build_schema("type Query { field(value: Int): String }")
        assert_valid(
            "{ field(value: 1) field(value: 1) field(value: 1) }", schema=schema
        )

    def distinguishes_local_references_after_operation_references():
        schema = build_schema("scalar Input type Query { field(value: Input): String }")
        for value, error_count in (
            ("[$outside, $outside]", 0),
            ("[$outside, $x]", 1),
        ):
            document = parse(
                f"""
                query ($outside: Input) {{ ...Left(x: 1) ...Right(x: 1) }}
                fragment Left($x: Input) on Query {{ ...Shared(value: {value}) }}
                fragment Right($x: Input) on Query {{ ...Shared(value: {value}) }}
                fragment Shared($value: Input) on Query {{ field(value: $value) }}
                """,
                experimental_fragment_arguments=True,
            )
            errors = validate(schema, document, [OverlappingFieldsCanBeMergedRule])
            assert len(errors) == error_count
            if error_count:
                assert "reference variables from different scopes" in errors[0].message

    def compares_nested_fragment_arguments_in_their_enclosing_variable_scope():
        schema = build_schema("scalar Input type Query { field(value: Input): String }")
        assert_valid(
            """
            query First($outside: Input) { ...Outer(x: 1) }
            query Second($outside: Input) { ...Outer(x: 2) }
            fragment Outer($x: Input) on Query {
              ...Inner(value: { values: [$x, $outside, 1], other: true })
              ...Inner(value: { other: true, values: [$x, $outside, 1] })
            }
            fragment Inner($value: Input) on Query { field(value: $value) }
            """,
            schema=schema,
        )

    def reuses_value_comparisons_while_checking_each_variable_scope():
        schema = build_schema("type Query { child: Query, value(arg: Int): Int }")
        document = parse(
            """
            {
              same: child { ...F(x: 1) child { ...F(x: 1) } }
              different: child { ...F(x: 1) child { ...F(x: 2) } }
            }
            fragment F($x: Int) on Query {
              value(arg: $x)
              child { value(arg: $x) }
            }
            """,
            experimental_fragment_arguments=True,
        )
        errors = validate(schema, document, [OverlappingFieldsCanBeMergedRule])
        assert len(errors) == 1
        assert "spreads of 'F' with different fragment arguments" in errors[0].message
        locations = errors[0].locations
        assert locations
        assert locations[0].line == 4

    def reuses_prepared_spreads_in_different_variable_scopes():
        schema = build_schema("type Query { child: Query, value(arg: Int): Int }")
        document = parse(
            """
            {
              a: child { ...Outer(x: 1) value(arg: 1) }
              b: child { ...Outer(x: 2) value(arg: 1) }
            }
            fragment Outer($x: Int) on Query { ...Inner }
            fragment Inner on Query { value(arg: 2) }
            """,
            experimental_fragment_arguments=True,
        )
        errors = validate(schema, document, [OverlappingFieldsCanBeMergedRule])
        assert len(errors) == 2
        for error in errors:
            assert "they have differing arguments" in error.message

    def reuses_spread_comparisons_in_different_variable_scopes():
        assert_errors(
            """
            query First { ...A(x: 1) ...B }
            query Second { ...A(x: 2) ...B }
            fragment A($x: Int) on Type { ...F(x: $x) }
            fragment B on Type { ...F(x: 3) }
            fragment F($x: Int) on Type { a(x: $x) }
            """,
            [
                {
                    "message": "Spreads 'F' conflict because F(x: $x) and F(x: 3)"
                    " have different fragment arguments.",
                    "locations": [(4, 43), (5, 34)],
                }
            ],
        )

    def reuses_stream_argument_comparisons_across_fragment_uses():
        schema = build_schema("type Query { child: Query, list: [Int] }")
        document = parse(
            """
            {
              a: child { ...A(x: 1) ...B(x: 1) }
              b: child { ...A(x: 2) ...B(x: 2) }
            }
            fragment A($x: Int) on Query { list @stream }
            fragment B($x: Int) on Query { list @stream }
            """,
            experimental_fragment_arguments=True,
        )
        errors = validate(schema, document, [OverlappingFieldsCanBeMergedRule])
        assert len(errors) == 2
        for error in errors:
            assert "they have overlapping stream directives. See" in error.message

    def compares_forwarded_variables_through_distinct_written_callers():
        schema = build_schema("type Query { child: Query value(arg: Int): Int }")
        document = parse(
            """
            {
              equal: child { ...Outer(x: 1) child { ...Outer(x: 1) } }
              different: child { ...Outer(x: 1) child { ...Outer(x: 2) } }
            }
            fragment Outer($x: Int) on Query { ...Middle(x: $x) }
            fragment Middle($x: Int) on Query { ...Inner(x: $x) }
            fragment Inner($x: Int) on Query {
              value(arg: $x)
              child { value(arg: $x) }
            }
            """,
            experimental_fragment_arguments=True,
        )
        errors = validate(schema, document, [OverlappingFieldsCanBeMergedRule])
        assert [error.locations for error in errors] == [
            [(4, 49), (10, 23), (10, 15), (9, 15)]
        ]

    def reports_conflicts_once_when_a_fragment_with_arguments_is_defined_twice():
        schema = build_schema("type Query { a: Int b: Int value(arg: Int): Int }")
        definition = "fragment F($x: Int) on Query { ...G(x: $x) ...H }"
        assert_errors(
            f"""
            {{ a }}
            {definition}
            {definition}
            fragment G($x: Int) on Query {{ value(arg: $x) k: a }}
            fragment H on Query {{ k: b }}
            """,
            [
                {
                    "message": "Fields 'k' conflict because 'a' and 'b'"
                    " are different fields. Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(5, 59), (6, 35)],
                }
            ],
            schema=schema,
        )

    def keeps_variable_scopes_separate_when_fields_share_their_argument_nodes():
        schema = build_schema("type Query { value(arg: Int): Int }")
        document = parse(
            """
            { ...First(x: 1) ...Second(x: 1) }
            fragment First($x: Int) on Query { value(arg: $x) }
            fragment Second($x: Int) on Query { value(arg: $x) }
            """,
            experimental_fragment_arguments=True,
        )
        first, second = (
            definition
            for definition in document.definitions
            if isinstance(definition, FragmentDefinitionNode)
        )
        shared_document = replace(
            document,
            definitions=tuple(
                replace(
                    second,
                    selection_set=replace(
                        second.selection_set,
                        selections=tuple(
                            replace(node) for node in first.selection_set.selections
                        ),
                    ),
                )
                if definition is second
                else definition
                for definition in document.definitions
            ),
        )
        errors = validate(schema, shared_document, [OverlappingFieldsCanBeMergedRule])
        assert len(errors) == 1
        assert (
            "their arguments reference variables from different scopes"
            in errors[0].message
        )

    def compares_unknown_field_names_consistently_across_fragment_uses():
        schema = build_schema("type Query { child: Query }")
        document = parse(
            """
            {
              a: child { ...A(x: 1) ...B(x: 1) }
              b: child { ...A(x: 2) ...B(x: 2) }
              c: child { ...A(x: 1) ...C(x: 1) }
              d: child { ...A(x: 2) ...C(x: 2) }
            }
            fragment A($x: Int) on Query { alias: missing }
            fragment B($x: Int) on Query { alias: missing }
            fragment C($x: Int) on Query { alias: other }
            """,
            experimental_fragment_arguments=True,
        )
        errors = validate(schema, document, [OverlappingFieldsCanBeMergedRule])
        assert len(errors) == 2
        for error in errors:
            assert "'missing' and 'other' are different fields" in error.message

    def keeps_field_definitions_separate_when_selection_set_shared_between_types():
        schema = build_schema(
            """
            type Query { node: Union }
            union Union = First | Second
            type First { value: Int }
            type Second { value: String }
            """
        )
        document = parse(
            """
            { node { ...First ...Second } }
            fragment First on First { value }
            fragment Second on Second { value }
            """
        )
        first, second = (
            definition
            for definition in document.definitions
            if isinstance(definition, FragmentDefinitionNode)
        )
        shared_document = replace(
            document,
            definitions=tuple(
                replace(second, selection_set=first.selection_set)
                if definition is second
                else definition
                for definition in document.definitions
            ),
        )
        assert [error.message for error in validate(schema, shared_document)] == [
            (
                "Fields 'value' conflict because they return conflicting types"
                " 'Int' and 'String'. Use different aliases on the fields"
                " to fetch both if this was intentional."
            )
        ]

    def keeps_field_definitions_separate_for_equal_selection_sets_without_locations():
        # Unlike in GraphQL.js, AST nodes are compared by value, and without locations
        # the selection sets of these two fragments are equal.
        schema = build_schema(
            """
            type Query { node: Union }
            union Union = First | Second
            type First { value: Int }
            type Second { value: String }
            """
        )
        document = parse(
            """
            { node { ...First ...Second } }
            fragment First on First { value }
            fragment Second on Second { value }
            """,
            no_location=True,
        )
        assert [error.message for error in validate(schema, document)] == [
            (
                "Fields 'value' conflict because they return conflicting types"
                " 'Int' and 'String'. Use different aliases on the fields"
                " to fetch both if this was intentional."
            )
        ]

    def encounters_conflict_in_fragments():
        assert_errors(
            """
            {
              ...A
              ...B
            }
            fragment A on Type {
              x: a
            }
            fragment B on Type {
              x: b
            }
            """,
            [
                {
                    "message": "Fields 'x' conflict"
                    " because 'a' and 'b' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(7, 15), (10, 15)],
                }
            ],
        )

    def reports_each_conflict_once():
        assert_errors(
            """
            {
              f1 {
                ...A
                ...B
              }
              f2 {
                ...B
                ...A
              }
              f3 {
                ...A
                ...B
                x: c
              }
            }
            fragment A on Type {
              x: a
            }
            fragment B on Type {
              x: b
            }
            """,
            [
                {
                    "message": "Fields 'x' conflict"
                    " because 'a' and 'b' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(18, 15), (21, 15)],
                },
                {
                    "message": "Fields 'x' conflict"
                    " because 'c' and 'a' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(14, 17), (18, 15)],
                },
                {
                    "message": "Fields 'x' conflict"
                    " because 'c' and 'b' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(14, 17), (21, 15)],
                },
            ],
        )

    def deep_conflict():
        assert_errors(
            """
            {
              field {
                x: a
              },
              field {
                x: b
              }
            }
            """,
            [
                {
                    "message": "Fields 'field' conflict"
                    " because subfields 'x' conflict"
                    " because 'a' and 'b' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 17), (6, 15), (7, 17)],
                }
            ],
        )

    def deep_conflict_with_multiple_issues():
        assert_errors(
            """
            {
              field {
                x: a
                y: c
              },
              field {
                x: b
                y: d
              }
            }
            """,
            [
                {
                    "message": "Fields 'field' conflict"
                    " because subfields 'x' conflict"
                    " because 'a' and 'b' are different fields"
                    " and subfields 'y' conflict"
                    " because 'c' and 'd' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 17), (5, 17), (7, 15), (8, 17), (9, 17)],
                    "path": None,
                }
            ],
        )

    def does_not_compare_subfields_of_incompatible_parent_calls():
        assert_errors(
            """
            fragment incompatibleParents on Dog {
              parent: mother {
                value: name
              }
              parent: father {
                value: mother { name }
              }
            }
            """,
            [
                {
                    "message": "Fields 'parent' conflict because"
                    " 'mother' and 'father' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (6, 15)],
                }
            ],
        )

    def still_compares_subfields_of_each_compatible_parent_call_group():
        assert_errors(
            """
            fragment mixedParents on Dog {
              parent: mother {
                value: name
              }
              parent: mother {
                value: mother { name }
              }
              parent: father { name }
            }
            """,
            [
                {
                    "message": "Fields 'parent' conflict because"
                    " subfields 'value' conflict because"
                    " 'name' and 'mother' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 17), (6, 15), (7, 17)],
                },
                {
                    "message": "Fields 'parent' conflict because"
                    " 'mother' and 'father' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (9, 15)],
                },
                {
                    "message": "Fields 'parent' conflict because"
                    " 'mother' and 'father' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(6, 15), (9, 15)],
                },
            ],
        )

    def does_not_compare_subfields_after_a_stream_conflict():
        assert_errors(
            """
            fragment streamBarrier on Dog {
              parent: mother @stream { value: name }
              parent: mother { value: father }
            }
            """,
            [
                {
                    "message": "Fields 'parent' conflict because"
                    " they have overlapping stream directives."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (4, 15)],
                }
            ],
        )

    def very_deep_conflict():
        assert_errors(
            """
            {
              field {
                deepField {
                  x: a
                }
              },
              field {
                deepField {
                  x: b
                }
              }
            }
            """,
            [
                {
                    "message": "Fields 'field' conflict"
                    " because subfields 'deepField' conflict"
                    " because subfields 'x' conflict"
                    " because 'a' and 'b' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [
                        (3, 15),
                        (4, 17),
                        (5, 19),
                        (8, 15),
                        (9, 17),
                        (10, 19),
                    ],
                    "path": None,
                }
            ],
        )

    def reports_deep_conflict_to_nearest_common_ancestor():
        assert_errors(
            """
            {
              field {
                deepField {
                  x: a
                }
                deepField {
                  x: b
                }
              },
              field {
                deepField {
                  y
                }
              }
            }
            """,
            [
                {
                    "message": "Fields 'deepField' conflict"
                    " because subfields 'x' conflict"
                    " because 'a' and 'b' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(4, 17), (5, 19), (7, 17), (8, 19)],
                }
            ],
        )

    def reports_deep_conflict_to_nearest_common_ancestor_in_fragments():
        assert_errors(
            """
            {
              field {
                ...F
              }
              field {
                ...F
              }
            }
            fragment F on T {
              deepField {
                deeperField {
                  x: a
                }
                deeperField {
                  x: b
                }
              },
              deepField {
                deeperField {
                  y
                }
              }
            }
            """,
            [
                {
                    "message": "Fields 'deeperField' conflict"
                    " because subfields 'x' conflict"
                    " because 'a' and 'b' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(12, 17), (13, 19), (15, 17), (16, 19)],
                }
            ],
        )

    def reports_deep_conflict_in_nested_fragments():
        assert_errors(
            """
            {
              field {
                ...I
              },
              field {
                ...F
              }
            }
            fragment F on T {
              x: a
              ...G
            }
            fragment G on T {
              y: c
            }
            fragment I on T {
              y: d
              ...J
            }
            fragment J on T {
              x: b
            }
            """,
            [
                {
                    "message": "Fields 'field' conflict"
                    " because subfields 'y' conflict"
                    " because 'd' and 'c' are different fields"
                    " and subfields 'x' conflict"
                    " because 'b' and 'a' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [
                        (3, 15),
                        (18, 15),
                        (22, 15),
                        (6, 15),
                        (15, 15),
                        (11, 15),
                    ],
                    "path": None,
                }
            ],
        )

    def reports_deep_conflict_after_nested_fragments():
        assert_errors(
            """
            fragment F on T {
              ...G
            }
            fragment G on T {
              ...H
            }
            fragment H on T {
              x: a
            }
            {
              x: b
              ...F
            }
            """,
            [
                {
                    "message": "Fields 'x' conflict"
                    " because 'b' and 'a' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(12, 15), (9, 15)],
                    "path": None,
                }
            ],
        )

    def ignores_unknown_fragments():
        assert_valid(
            """
            {
              field
              ...Unknown
              ...Known
            }

            fragment Known on T {
              field
              ...OtherUnknown
            }
            """
        )

    def describe_return_types_must_be_unambiguous():
        schema = build_schema(
            """
            interface SomeBox {
              deepBox: SomeBox
              unrelatedField: String
            }

            type StringBox implements SomeBox {
              scalar: String
              deepBox: StringBox
              unrelatedField: String
              listNode: [Node]
              listStringBox: [StringBox]
              stringBox: StringBox
              intBox: IntBox
            }

            type IntBox implements SomeBox {
              scalar: Int
              deepBox: IntBox
              unrelatedField: String
              node: Node
              listStringBox: [StringBox]
              stringBox: StringBox
              intBox: IntBox
            }

            interface NonNullStringBox1 {
              scalar: String!
            }

            type NonNullStringBox1Impl implements SomeBox & NonNullStringBox1 {
              scalar: String!
              unrelatedField: String
              deepBox: SomeBox
            }

            interface NonNullStringBox2 {
              scalar: String!
            }

            type NonNullStringBox2Impl implements SomeBox & NonNullStringBox2 {
              scalar: String!
              unrelatedField: String
              deepBox: SomeBox
            }

            type Connection {
              edges: [Edge]
            }

            type Edge {
              node: Node
            }

            type Node {
              id: ID
              name: String
            }

            type Query {
              someBox: SomeBox
              connection: Connection
            }
            """
        )

        def conflicting_return_types_which_potentially_overlap():
            # This is invalid since an object could potentially be both the
            # Object type IntBox and the interface type NonNullStringBox1.
            # While that condition does not exist in the current schema, the
            # schema could expand in the future to allow this.
            assert_errors(
                """
                {
                  someBox {
                    ...on IntBox {
                      scalar
                    }
                    ...on NonNullStringBox1 {
                      scalar
                    }
                  }
                }
                """,
                [
                    {
                        "message": "Fields 'scalar' conflict because"
                        " they return conflicting types 'Int' and 'String!'."
                        " Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [(5, 23), (8, 23)],
                    }
                ],
                schema,
            )

        def compatible_return_shapes_on_different_return_types():
            # In this case `deepBox` returns `SomeBox` in the first usage, and
            # `StringBox` in the second usage. These types are not the same!
            # However this is valid because the return *shapes* are compatible.
            assert_valid(
                """
                {
                  someBox {
                      ... on SomeBox {
                      deepBox {
                        unrelatedField
                      }
                    }
                    ... on StringBox {
                      deepBox {
                        unrelatedField
                      }
                    }
                  }
                }
                """,
                schema=schema,
            )

        def disallows_differing_return_types_despite_no_overlap():
            assert_errors(
                """
                {
                  someBox {
                    ... on IntBox {
                      scalar
                    }
                    ... on StringBox {
                      scalar
                    }
                  }
                }
                """,
                [
                    {
                        "message": "Fields 'scalar' conflict because"
                        " they return conflicting types 'Int' and 'String'."
                        " Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [(5, 23), (8, 23)],
                    }
                ],
                schema,
            )

        def does_not_compare_subfields_after_a_response_type_conflict():
            assert_errors(
                """
                {
                  someBox {
                    ... on StringBox {
                      parent: listNode { value: name }
                    }
                    ... on IntBox {
                      parent: node { value: id }
                    }
                  }
                }
                """,
                [
                    {
                        "message": "Fields 'parent' conflict because"
                        " they return conflicting types '[Node]' and 'Node'."
                        " Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [(5, 23), (8, 23)],
                    }
                ],
                schema,
            )

        def reports_correctly_when_a_non_exclusive_follows_an_exclusive():
            assert_errors(
                """
                {
                  someBox {
                    ... on IntBox {
                      deepBox {
                        ...X
                      }
                    }
                  }
                  someBox {
                    ... on StringBox {
                      deepBox {
                        ...Y
                      }
                    }
                  }
                  memoed: someBox {
                    ... on IntBox {
                      deepBox {
                        ...X
                      }
                    }
                  }
                  memoed: someBox {
                    ... on StringBox {
                      deepBox {
                        ...Y
                      }
                    }
                  }
                  other: someBox {
                    ...X
                  }
                  other: someBox {
                    ...Y
                  }
                }
                fragment X on SomeBox {
                  scalar
                }
                fragment Y on SomeBox {
                  scalar: unrelatedField
                }
                """,
                [
                    {
                        "message": "Fields 'other' conflict because"
                        " subfields 'scalar' conflict because"
                        " 'scalar' and 'unrelatedField' are different fields."
                        " Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [(31, 19), (39, 19), (34, 19), (42, 19)],
                        "path": None,
                    }
                ],
                schema,
            )

        def disallows_differing_return_type_nullability_despite_no_overlap():
            assert_errors(
                """
                {
                  someBox {
                    ... on NonNullStringBox1 {
                      scalar
                    }
                    ... on StringBox {
                      scalar
                    }
                  }
                }
                """,
                [
                    {
                        "message": "Fields 'scalar' conflict because"
                        " they return conflicting types 'String!' and 'String'."
                        " Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [(5, 23), (8, 23)],
                    }
                ],
                schema,
            )

        def disallows_differing_return_type_list_despite_no_overlap_1():
            assert_errors(
                """
                {
                  someBox {
                    ... on IntBox {
                      box: listStringBox {
                        scalar
                      }
                    }
                    ... on StringBox {
                      box: stringBox {
                        scalar
                      }
                    }
                  }
                }
                """,
                [
                    {
                        "message": "Fields 'box' conflict because they return"
                        " conflicting types '[StringBox]' and 'StringBox'."
                        " Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [(5, 23), (10, 23)],
                    }
                ],
                schema,
            )

            assert_errors(
                """
                {
                  someBox {
                    ... on IntBox {
                      box: stringBox {
                        scalar
                      }
                    }
                    ... on StringBox {
                      box: listStringBox {
                        scalar
                      }
                    }
                  }
                }
                """,
                [
                    {
                        "message": "Fields 'box' conflict because they return"
                        " conflicting types 'StringBox' and '[StringBox]'."
                        " Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [(5, 23), (10, 23)],
                    }
                ],
                schema,
            )

        def disallows_differing_subfields():
            assert_errors(
                """
                {
                  someBox {
                    ... on IntBox {
                      box: stringBox {
                        val: scalar
                        val: unrelatedField
                      }
                    }
                    ... on StringBox {
                      box: stringBox {
                        val: scalar
                      }
                    }
                  }
                }
                """,
                [
                    {
                        "message": "Fields 'val' conflict because"
                        " 'scalar' and 'unrelatedField' are different fields."
                        " Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [(6, 25), (7, 25)],
                    }
                ],
                schema,
            )

        def disallows_differing_deep_return_types_despite_no_overlap():
            assert_errors(
                """
                {
                  someBox {
                    ... on IntBox {
                      box: stringBox {
                        scalar
                      }
                    }
                    ... on StringBox {
                      box: intBox {
                        scalar
                      }
                    }
                  }
                }
                """,
                [
                    {
                        "message": "Fields 'box' conflict"
                        " because subfields 'scalar' conflict"
                        " because they return conflicting types 'String' and 'Int'."
                        " Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [(5, 23), (6, 25), (10, 23), (11, 25)],
                        "path": None,
                    }
                ],
                schema,
            )

        def allows_non_conflicting_overlapping_types():
            assert_valid(
                """
                {
                  someBox {
                    ... on IntBox {
                      scalar: unrelatedField
                    }
                    ... on StringBox {
                      scalar
                    }
                  }
                }
                """,
                schema=schema,
            )

        def same_wrapped_scalar_return_types():
            assert_valid(
                """
                {
                  someBox {
                    ...on NonNullStringBox1 {
                      scalar
                    }
                    ...on NonNullStringBox2 {
                      scalar
                    }
                  }
                }
                """,
                schema=schema,
            )

        def allows_inline_fragments_without_type_condition():
            assert_valid(
                """
                {
                  a
                  ... {
                    a
                  }
                }
                """,
                schema=schema,
            )

        def compares_deep_types_including_list():
            assert_errors(
                """
                {
                  connection {
                    ...edgeID
                    edges {
                      node {
                        id: name
                      }
                    }
                  }
                }

                fragment edgeID on Connection {
                  edges {
                    node {
                      id
                    }
                  }
                }
                """,
                [
                    {
                        "message": "Fields 'edges' conflict"
                        " because subfields 'node' conflict"
                        " because subfields 'id' conflict"
                        " because 'name' and 'id' are different fields."
                        " Use different aliases on the fields"
                        " to fetch both if this was intentional.",
                        "locations": [
                            (5, 21),
                            (6, 23),
                            (7, 25),
                            (14, 19),
                            (15, 21),
                            (16, 23),
                        ],
                        "path": None,
                    }
                ],
                schema,
            )

        def ignores_unknown_types():
            assert_valid(
                """
                {
                  someBox {
                    ...on UnknownType {
                      scalar
                    }
                    ...on NonNullStringBox2 {
                      scalar
                    }
                  }
                }
                """,
                schema=schema,
            )

        def works_for_field_names_that_are_js_keywords():
            schema_with_keywords = build_schema(
                """
                type Foo {
                  constructor: String
                }

                type Query {
                  foo: Foo
                }
                """
            )

            assert_valid(
                """
                {
                  foo {
                    constructor
                  }
                }
                """,
                schema=schema_with_keywords,
            )

        def works_for_field_names_that_are_python_keywords():
            schema_with_keywords = build_schema(
                """
                type Foo {
                  class: String
                }

                type Query {
                  foo: Foo
                }
                """
            )

            assert_valid(
                """
                {
                  foo {
                    class
                  }
                }
                """,
                schema=schema_with_keywords,
            )

    def does_not_infinite_loop_on_recursive_fragments():
        assert_valid(
            """
            {
              ...fragA
            }

            fragment fragA on Human { name, relatives { name, ...fragA } }
            """
        )

    def does_not_infinite_loop_on_immediately_recursive_fragments():
        assert_valid(
            """
            {
              ...fragA
            }

            fragment fragA on Human { name, ...fragA }
            """
        )

    def does_not_infinite_loop_on_recursive_fragment_with_field_named_after_fragment():
        assert_valid(
            """
            {
              ...fragA
              fragA
            }

            fragment fragA on Query { ...fragA }
            """
        )

    def finds_invalid_cases_even_with_field_named_after_fragment():
        assert_errors(
            """
            {
              fragA
              ...fragA
            }

            fragment fragA on Type {
              fragA: b
            }
            """,
            [
                {
                    "message": "Fields 'fragA' conflict"
                    " because 'fragA' and 'b' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(3, 15), (8, 15)],
                }
            ],
        )

    def does_not_infinite_loop_on_transitively_recursive_fragments():
        assert_valid(
            """
            {
              ...fragA
              fragB
            }

            fragment fragA on Human { name, ...fragB }
            fragment fragB on Human { name, ...fragC }
            fragment fragC on Human { name, ...fragA }
            """
        )

    def finds_invalid_case_even_with_immediately_recursive_fragment():
        assert_errors(
            """
            fragment sameAliasesWithDifferentFieldTargets on Dog {
              ...sameAliasesWithDifferentFieldTargets
              fido: name
              fido: nickname
            }
            """,
            [
                {
                    "message": "Fields 'fido' conflict"
                    " because 'name' and 'nickname' are different fields."
                    " Use different aliases on the fields"
                    " to fetch both if this was intentional.",
                    "locations": [(4, 15), (5, 15)],
                }
            ],
        )

    def does_not_infinite_loop_on_recursive_fragments_separated_by_fields():
        assert_valid(
            """
            {
              ...fragA
              ...fragB
            }

            fragment fragA on T {
              x {
                ...fragA
                x {
                  ...fragA
                }
              }
            }

            fragment fragB on T {
              x {
                ...fragB
                x {
                  ...fragB
                }
              }
            }
            """
        )

    def compares_deeply_nested_fields_within_the_default_recursion_limit():
        # The comparison may only use a few stack frames per level of nesting.
        depth = 198
        schema = build_schema("type Query { child: Query name: String }")
        fields = "child { " * depth + "name" + " }" * depth
        assert_valid(f"{{ {fields} {fields} }}", schema=schema)

    def describe_complexity_budget():
        def aborts_validation_when_the_complexity_budget_is_exceeded():
            # Repeated inline fragments select the same response name, forcing O(n^2)
            # pairwise comparisons. Once the budget is exhausted the rule aborts the
            # whole validation instead of running the comparison to completion. The
            # trailing `other` selection set is never visited, so exactly one error
            # is reported for the whole document.
            query = f"{{ field {{ {repeated_fields} }} other {{ x }} }}"
            with budget_of(10):
                assert_errors(
                    query,
                    [{"message": "Validation aborted."}],
                    schema=budget_schema,
                )

        def error_does_not_keep_the_exceeded_budget_alive():
            # The error is raised from deep inside the conflict search,
            # but must not keep its traceback, which keeps the comparison alive.
            query = f"{{ field {{ {repeated_fields} }} }}"
            with budget_of(10):
                errors = validate(
                    budget_schema,
                    parse(query, no_location=True),
                    [OverlappingFieldsCanBeMergedRule],
                )
            assert len(errors) == 1
            error = errors[0]
            assert error.message == "Validation aborted."
            assert error.__traceback__ is None
            assert error.__context__ is None

        def aborted_error_does_not_keep_the_exceeded_budget_alive():
            # The unknown field reaches the error limit, and the exceeded budget then
            # aborts the validation, without discarding the earlier error and without
            # anything staying attached to the aborted error.
            query = f"{{ unknown field {{ {repeated_fields} }} }}"
            with budget_of(10):
                errors = validate(
                    budget_schema,
                    parse(query, no_location=True),
                    [FieldsOnCorrectTypeRule, OverlappingFieldsCanBeMergedRule],
                    max_errors=1,
                )
            assert errors == [
                {"message": "Cannot query field 'unknown' on type 'Query'."},
                {"message": "Validation aborted."},
            ]
            error = errors[-1]
            assert isinstance(error, ValidationAbortedError)
            assert error.__traceback__ is None
            assert error.__context__ is None

        def creates_a_new_error_for_every_abort():
            # A shared error would add the frames of every validation to its traceback.
            query = parse(f"{{ field {{ {repeated_fields} }} }}")
            with budget_of(10):
                errors1 = validate(
                    budget_schema, query, [OverlappingFieldsCanBeMergedRule]
                )
                errors2 = validate(
                    budget_schema, query, [OverlappingFieldsCanBeMergedRule]
                )
            assert errors1 == errors2 == [{"message": "Validation aborted."}]
            assert errors1[0] is not errors2[0]

        def deduplication_alone_would_not_bound_this_query():
            # Each `f` selection shares the response name `f` but wraps a distinct
            # sub-selection (`a0: x`, `a1: x`, ...), so every field has a distinct
            # structural fingerprint and none conflicts with another (differing
            # aliases merge cleanly). A fix based purely on deduplicating structurally
            # identical fields cannot remove any of these, so it would still perform
            # O(n^2) comparisons; the complexity budget bounds the work regardless.
            query = (
                "{ field { "
                + " ".join(f"... on Node {{ f {{ a{i}: x }} }}" for i in range(20))
                + " } }"
            )
            # With a generous budget the query is valid, proving the fields do not
            # conflict and that no deduplication pass could collapse them.
            with budget_of(1_000_000):
                assert_valid(query, schema=budget_schema)
            # With a small budget the same query is aborted rather than validated in
            # quadratic time.
            with budget_of(20):
                assert_errors(
                    query,
                    [{"message": "Validation aborted."}],
                    schema=budget_schema,
                )

        def does_not_abort_queries_that_stay_within_the_budget():
            # A valid overlapping query well under the budget validates normally, with
            # no spurious abort error.
            with budget_of(100):
                assert_valid(
                    "{ field { ... on Node { f { x } } ... on Node { f { x } } } }",
                    schema=budget_schema,
                )

        def reads_the_budget_when_the_validation_of_the_rule_starts():
            document = parse(f"{{ field {{ {repeated_fields} }} }}")
            # Each of the 45 pairs costs two units, and two more for its subfields.
            with budget_of(180):
                errors = validate(
                    budget_schema, document, [OverlappingFieldsCanBeMergedRule]
                )
            assert errors == []
            with budget_of(179):
                errors = validate(
                    budget_schema, document, [OverlappingFieldsCanBeMergedRule]
                )
            assert errors == [{"message": "Validation aborted."}]

        def aborts_for_many_fragments_with_disjoint_response_names():
            schema = build_schema("type Query { name: String }")

            def document(count):
                spreads = " ".join(f"...G{i}" for i in range(count))
                fragments = "\n".join(
                    f"fragment G{i} on Query {{ a{i}: name }}" for i in range(count)
                )
                return parse(f"{{ {spreads} }}\n{fragments}")

            rules = [OverlappingFieldsCanBeMergedRule]
            assert validate(schema, document(400), rules) == []
            errors = validate(schema, document(800), rules)
            assert errors == [{"message": "Validation aborted."}]
            assert errors[0].locations is None

        def spends_nothing_for_spreads_of_undefined_fragments():
            schema = build_schema("type Query { name: String }")
            spreads = " ".join(f"...missing{i}" for i in range(8192))
            document = parse(f"{{ node {{ {spreads} }} }}")
            with budget_of(0):
                assert (
                    validate(schema, document, [OverlappingFieldsCanBeMergedRule]) == []
                )

        def spends_one_unit_per_wrapper_level_of_compared_return_types():
            rules = [OverlappingFieldsCanBeMergedRule]
            query = parse("{ result { ... on A { value } ... on B { value } } }")

            for depth in (1, 2, 8):
                wrapped = "Int!"
                for _ in range(depth):
                    wrapped = f"[{wrapped}]!"
                schema = build_schema(
                    f"""
                    type Query {{ result: Result }}
                    union Result = A | B
                    type A {{ value: {wrapped} }}
                    type B {{ value: {wrapped} }}
                    """
                )
                # one unit per list and non-null type
                cost = 1 + 2 * depth
                with budget_of(cost):
                    assert validate(schema, query, rules) == []
                with budget_of(cost - 1):
                    assert validate(schema, query, rules) == [
                        {"message": "Validation aborted."}
                    ]

        def matches_the_names_of_two_selection_sets_only_once_across_scopes():
            schema = build_schema("type Query { a: Int b: Int c: Int }")
            rules = [OverlappingFieldsCanBeMergedRule]
            for names in ("a", "a b", "a b c"):
                # F has a different variable scope in each query.
                document = parse(
                    f"""
                    query First {{ ...F(x: 1) ...G }}
                    query Second {{ ...F(x: 2) ...G }}
                    fragment F($x: Int) on Query {{ {names} }}
                    fragment G on Query {{ {names} }}
                    """,
                    experimental_fragment_arguments=True,
                )
                # one unit for matching each name, and one per scope for skipping it
                cost = 12 + 3 * len(names.split())
                with budget_of(cost):
                    assert validate(schema, document, rules) == []
                with budget_of(cost - 1):
                    assert validate(schema, document, rules) == [
                        {"message": "Validation aborted."}
                    ]

        def spends_nothing_for_identical_return_types():
            schema = build_schema("type Query { wrapped: [[Int!]!]!, named: Int }")
            rules = [OverlappingFieldsCanBeMergedRule]
            for query in ("{ wrapped wrapped }", "{ named named }"):
                document = parse(query)
                with budget_of(0):
                    assert validate(schema, document, rules) == []

        def aborts_when_comparing_return_types_like_everywhere_else():
            schema = build_schema(
                """
                type Query { conflict: Node, result: Result }
                type Node { a: Int, b: Int }
                union Result = A | B
                type A { value: [Int] }
                type B { value: [Int] }
                """
            )
            document = parse(
                """
                {
                  conflict { x: a x: b }
                  result { ... on A { value } ... on B { value } }
                }
                """
            )
            rules = [OverlappingFieldsCanBeMergedRule]
            conflict = (
                "Fields 'x' conflict because 'a' and 'b' are different fields."
                " Use different aliases on the fields to fetch both if this was"
                " intentional."
            )
            # two units for the pair of fields, and the last one for the list type
            with budget_of(3):
                errors = validate(schema, document, rules)
            assert [error.message for error in errors] == [conflict]
            with budget_of(2):
                errors = validate(schema, document, rules)
            assert [error.message for error in errors] == [
                conflict,
                "Validation aborted.",
            ]
            aborted = errors[-1]
            assert aborted.locations is None
            assert aborted.__traceback__ is None
            assert aborted.__context__ is None

        def describe_deprecated_max_field_comparisons():
            def has_the_default_of_half_the_complexity_budget():
                assert (
                    2 * overlapping_module.MAX_FIELD_COMPARISONS
                    == overlapping_module.MAX_COMPLEXITY_BUDGET
                )

            def is_used_with_a_warning_if_it_was_changed():
                document = parse(f"{{ field {{ {repeated_fields} }} }}")
                rules = [OverlappingFieldsCanBeMergedRule]
                with (
                    max_field_comparisons_of(90),
                    pytest.warns(DeprecationWarning, match="MAX_FIELD_COMPARISONS"),
                ):
                    assert validate(budget_schema, document, rules) == []
                with (
                    max_field_comparisons_of(89),
                    pytest.warns(DeprecationWarning, match="MAX_COMPLEXITY_BUDGET"),
                ):
                    assert validate(budget_schema, document, rules) == [
                        {"message": "Validation aborted."}
                    ]
