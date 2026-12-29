from math import inf
from typing import List

from graphql import graphql_sync
from graphql.error import GraphQLError
from graphql.language import DocumentNode, parse
from graphql.type import GraphQLSchema
from graphql.utilities import TypeInfo, build_schema
from graphql.validation import (
    MaxFragmentReuseRule,
    NoUndefinedVariablesRule,
    ValidationContext,
    specified_rules,
    validate,
    validation_context,
)

from .harness import test_schema, with_remaining_fragment_work


def describe_validate_max_fragment_reuse():
    # The first use is free. The other 50 uses cost 1,000 units each.
    spreads = " ".join(f"p{i}: human {{ ...Fields }}" for i in range(51))
    fragment = f"fragment Fields on Human {{ {'__typename ' * 1000} }}"
    operation_at_limit = parse(f"{{ {spreads} }} {fragment}")
    large_operation = parse(
        f"{{ {spreads} left: human {{ ...One }} right: human {{ ...One }} }}"
        f" {fragment} fragment One on Human {{ __typename }}"
    )

    def _expect_reuse_work(
        schema: GraphQLSchema, document: DocumentNode, work: int, rules=None
    ):
        at_limit = validate(schema, document, rules, max_fragment_reuse_work=work)
        below_limit = validate(
            schema, document, rules, max_fragment_reuse_work=work - 1
        )
        assert at_limit == []
        assert [error.message for error in below_limit] == [
            "Maximum fragment reuse exceeded"
        ]

    def _expect_document_work(document: DocumentNode, work: int, rules):
        def check(units: int):
            return validate(
                test_schema,
                document,
                [with_remaining_fragment_work(units), *rules],
                max_fragment_reuse_work=0,
            )

        assert check(work) == []
        assert check(work - 1) == [{"message": "Validation aborted."}]

    def allows_each_operation_its_own_fragment_reuse_budget():
        schema = build_schema("""
            type Query { a: Person b: Person }
            type Person { first: String last: String }
            """)
        doc = parse("""
            query Both { a { ...Name } b { ...Name } }
            fragment Name on Person { first ...Last }
            fragment Last on Person { last }
            query Another { b { ...Name } }
            """)
        # The extra Name expands to first, the Last spread, and last.
        _expect_reuse_work(schema, doc, 3)

    def counts_skip_and_include_arguments_in_reused_fragments():
        doc = parse("""
            { left: human { ...Name } right: human { ...Name } }
            fragment Name on Human { __typename @skip(if: false) @include(if: true) }
            """)
        _expect_reuse_work(test_schema, doc, 5, [MaxFragmentReuseRule])

    def does_not_count_arguments_of_other_directives_in_reused_fragments():
        doc = parse("""
            { ...Name ...Name }
            fragment Name on QueryRoot { ... @custom(arg: [1, 2]) { __typename } }
            """)
        # One inline fragment, one directive, and one field.
        _expect_reuse_work(test_schema, doc, 3, [MaxFragmentReuseRule])

    def counts_field_argument_value_nodes_in_reused_fragments():
        schema = build_schema("""
            input Filter { ids: [Int] }
            type Query { nested: Query name(filter: Filter): String }
            """)
        doc = parse("""
            query Names($id: Int) {
              left: nested { ...Names } right: nested { ...Names }
            }
            fragment Names on Query { ...Label }
            fragment Label on Query { name(filter: { ids: [1, $id] }) }
            """)
        # Reusing Names repeats two selections and four argument value nodes.
        _expect_reuse_work(schema, doc, 6)

    def counts_empty_lists_and_objects_in_reused_arguments():
        schema = build_schema("""
            input Filter { ids: [Int] }
            type Query { name(filters: [Filter]): String }
            """)
        doc = parse("""
            { ...Names ...Names }
            fragment Names on Query { name(filters: [{}, { ids: [] }]) }
            """)
        # One field, two lists, and two objects.
        _expect_reuse_work(schema, doc, 5)

    def allows_50_000_units_of_fragment_reuse_and_rejects_50_001_by_default():
        assert validate(test_schema, operation_at_limit, [MaxFragmentReuseRule]) == []
        assert validate(test_schema, large_operation) == [
            {"message": "Maximum fragment reuse exceeded", "locations": [(1, 1)]}
        ]

    def continues_validating_after_reporting_excessive_fragment_reuse():
        doc = parse("""
            query First { ...Name ...Name }
            query Second { ...Name ...Name }
            query Third { ...Missing }
            fragment Name on QueryRoot { __typename }
            """)
        errors = validate(test_schema, doc, max_fragment_reuse_work=0)
        assert [error.message for error in errors] == [
            "Maximum fragment reuse exceeded",
            "Maximum fragment reuse exceeded",
            "Unknown fragment 'Missing'.",
        ]

    def uses_the_default_limit_when_max_fragment_reuse_work_is_none():
        doc = parse("{ ...Name ...Name } fragment Name on QueryRoot { __typename }")

        def check(document: DocumentNode):
            return validate(test_schema, document, max_fragment_reuse_work=None)

        assert check(doc) == []
        assert check(operation_at_limit) == []
        assert [error.message for error in check(large_operation)] == [
            "Maximum fragment reuse exceeded"
        ]

    def uses_an_assigned_default_limit_unless_a_limit_is_passed(monkeypatch):
        source = "{ ...Name ...Name } fragment Name on QueryRoot { __typename }"
        doc = parse(source)
        assert validation_context.MAX_FRAGMENT_REUSE_WORK == 50_000
        exceeded = [
            {"message": "Maximum fragment reuse exceeded", "locations": [(1, 1)]}
        ]

        monkeypatch.setattr(validation_context, "MAX_FRAGMENT_REUSE_WORK", 0)
        assert validate(test_schema, doc) == exceeded
        assert graphql_sync(test_schema, source) == (None, exceeded)
        assert validate(test_schema, doc, max_fragment_reuse_work=1) == []
        monkeypatch.setattr(validation_context, "MAX_FRAGMENT_REUSE_WORK", inf)
        assert validate(test_schema, large_operation) == []
        assert validate(test_schema, doc, max_fragment_reuse_work=0) == exceeded

    def skips_the_limit_when_custom_rules_omit_max_fragment_reuse_rule():
        assert MaxFragmentReuseRule in specified_rules
        assert validate(test_schema, large_operation, []) == []

    def allows_written_selections_and_single_use_fragments_at_zero():
        doc = parse("""
            query Flat { __typename }
            query Nested {
              first: human { ...Person } second: human { __typename }
            }
            fragment Person on Human { ...Name }
            fragment Name on Human { name }
            """)
        assert (
            validate(
                test_schema, doc, [MaxFragmentReuseRule], max_fragment_reuse_work=0
            )
            == []
        )

    def counts_a_shared_descendant_through_both_parents():
        doc = parse("""
            query Alone { ...Left }
            query Together { ...Left ...Right }
            fragment Left on QueryRoot { ...Shared }
            fragment Right on QueryRoot { ...Shared }
            fragment Shared on QueryRoot { __typename }
            """)
        _expect_reuse_work(test_schema, doc, 1)

    def counts_repeated_spreads_even_when_their_fields_merge():
        doc = parse("""
            { human { ...Name ...Name } ... on QueryRoot { human { ...Name } } }
            fragment Name on Human { name }
            """)
        _expect_reuse_work(test_schema, doc, 2)

    def charges_for_rereading_nested_names_across_fragment_groups():
        doc = parse("""
            query First { ...Card }
            query Second { ...Card ...Other }
            fragment Card on QueryRoot { ...Name }
            fragment Other on QueryRoot { __typename }
            fragment Name on QueryRoot { __typename }
            """)
        # Only the second group pays for reading Card's fragment names.
        _expect_document_work(doc, 1, [MaxFragmentReuseRule])

    def charges_for_scanning_the_same_fragment_list_across_rules():
        doc = parse("""
            { ...Card }
            fragment Card on QueryRoot { ...Name }
            fragment Name on QueryRoot { __typename }
            """)
        # The reuse rule and the variable rule both read [Card, Name].
        _expect_document_work(doc, 2, [MaxFragmentReuseRule, NoUndefinedVariablesRule])

    def skips_first_use_deductions_when_all_expansions_fit_the_limit():
        doc = parse("""
            query First { human { ...Card } }
            query Second { human { ...Card ...Unknown } }
            fragment Card on Human { name ...Detail }
            fragment Detail on Human { __typename }
            """)
        rules = [with_remaining_fragment_work(0), MaxFragmentReuseRule]
        assert validate(test_schema, doc, rules, max_fragment_reuse_work=3) == []

    def skips_cyclic_operations_and_still_checks_independent_operations():
        cyclic = """
            query Cyclic { ...Paired ...Loop }
            fragment Paired on QueryRoot {
              human { ...Card } other: human { ...Card }
            }
            fragment Card on Human { name }
            fragment Loop on QueryRoot { ...Loop }
            """
        rules = [MaxFragmentReuseRule]
        doc = parse(cyclic)
        assert validate(test_schema, doc, rules, max_fragment_reuse_work=0) == []
        doc = parse(
            cyclic + "query Acyclic { human { ...Card } other: human { ...Card } }"
        )
        assert validate(test_schema, doc, rules, max_fragment_reuse_work=0) == [
            {"message": "Maximum fragment reuse exceeded", "locations": [(8, 13)]}
        ]

    def shares_first_use_weights_for_identical_root_fragment_names():
        doc = parse("""
            query First { ...Card ...Unknown }
            query Second { ...Unknown ...Card }
            fragment Card on QueryRoot { ...Name }
            fragment Name on QueryRoot { __typename }
            """)
        rules = [with_remaining_fragment_work(0), MaxFragmentReuseRule]
        assert validate(test_schema, doc, rules, max_fragment_reuse_work=0) == []

    def counts_each_operation_independently_of_operation_order():
        once = "query Once { human { ...Card } }"
        twice = "query Twice { a: human { ...Card } b: human { ...Card } }"
        fragments = """
            fragment Card on Human { name ...Detail }
            fragment Detail on Human { __typename }
            """
        for operations in ([once, twice], [twice, once]):
            doc = parse(" ".join([*operations, fragments]))
            rules = [with_remaining_fragment_work(0), MaxFragmentReuseRule]
            assert validate(test_schema, doc, rules, max_fragment_reuse_work=3) == []

    def disables_the_limit_when_max_fragment_reuse_work_is_infinite():
        assert (
            validate(
                test_schema,
                large_operation,
                [MaxFragmentReuseRule],
                max_fragment_reuse_work=inf,
            )
            == []
        )

    def ignores_missing_targets_but_counts_the_repeated_wrapper():
        doc = parse("""
            { ...Missing ...Missing ...Wrapper ...Wrapper }
            fragment Wrapper on QueryRoot { ...NestedMissing }
            """)
        _expect_reuse_work(test_schema, doc, 1, [MaxFragmentReuseRule])

    def charges_the_written_spread_when_its_target_is_unknown():
        doc = parse("""
            { left: human { ...Wrapper } right: human { ...Wrapper } }
            fragment Wrapper on Human { ...NestedMissing }
            """)
        _expect_reuse_work(test_schema, doc, 1, [MaxFragmentReuseRule])

    def reports_a_cycle_even_when_other_spreads_exceed_the_reuse_limit():
        schema = build_schema("type Query { a: Query b: Query x: Int }")
        doc = parse("""
            { a { ...Fields } b { ...Fields } ...Loop }
            fragment Fields on Query { x }
            fragment Loop on Query { ...Loop }
            """)
        errors = validate(schema, doc, max_fragment_reuse_work=0)
        assert [error.message for error in errors] == [
            "Cannot spread fragment 'Loop' within itself."
        ]

    def reports_a_reachable_fragment_cycle_with_its_spread_locations():
        schema = build_schema("type Query { name: String }")
        doc = parse(
            "{ ...A }\nfragment A on Query { ...B }\nfragment B on Query { ...A }"
        )
        assert validate(schema, doc) == [
            {
                "message": "Cannot spread fragment 'A' within itself via 'B'.",
                "locations": [(2, 23), (3, 23)],
            }
        ]

    def limits_the_size_of_the_expanded_weights():
        # Every fragment doubles the weight, so exact integers would get very large.
        n = 1100
        doc = parse(
            "{ ...F0 }"
            + "".join(
                f" fragment F{i} on QueryRoot {{ ...F{i + 1} ...F{i + 1} }}"
                for i in range(n)
            )
            + f" fragment F{n} on QueryRoot {{ __typename }}"
        )
        errors: List[GraphQLError] = []
        context = ValidationContext(
            test_schema, doc, TypeInfo(test_schema), errors.append
        )
        rule = MaxFragmentReuseRule(context)
        assert set(map(type, rule._get_expanded_weights().values())) == {float}
        rule.enter_operation_definition(doc.definitions[0])  # type: ignore
        assert [error.message for error in errors] == [
            "Maximum fragment reuse exceeded"
        ]
