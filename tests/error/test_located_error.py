from typing import Any, cast

from graphql.error import GraphQLError, located_error
from graphql.language import Source, parse


def describe_located_error():
    def throws_without_an_original_error():
        e = located_error([], [], []).original_error  # type: ignore
        assert isinstance(e, TypeError)
        assert str(e) == "Unexpected error value: []"

    def keeps_the_field_path_if_inspecting_a_thrown_value_fails():
        class Unavailable:
            def __inspect__(self):
                raise RuntimeError("Cannot inspect")

        e = located_error(cast("Any", Unavailable()), None, ["field"])
        assert e.message == "Unexpected error value: <unavailable>"
        assert e.path == ["field"]

    def keeps_the_field_path_if_formatting_an_exception_fails():
        class FaultyError(Exception):
            def __str__(self) -> str:
                raise RuntimeError("Cannot format")

        original_error = FaultyError()
        e = located_error(original_error, None, ["field"])
        assert e.message == "Unexpected error value: <exception FaultyError>"
        assert e.path == ["field"]
        assert e.original_error is original_error

    def passes_graphql_error_through():
        path = ["path", 3, "to", "field"]
        e = GraphQLError("msg", None, None, None, cast("Any", path))
        assert located_error(e, [], []) == e

    def passes_graphql_error_ish_through():
        e = GraphQLError("I am a located GraphQL error")
        e.path = []
        assert located_error(e, [], []) is e

    def does_not_pass_through_elasticsearch_like_errors():
        e = Exception("I am from elasticsearch")
        cast("Any", e).path = "/something/feed/_search"
        assert located_error(e, [], []) is not e

    def limits_the_number_of_nodes():
        nodes = parse("{" + " f" * 50 + " }").definitions[0].selection_set.selections  # type: ignore
        columns = [3 + 2 * i for i in range(10)]
        for original_error, given_nodes in (
            (Exception("failed"), nodes),
            (GraphQLError("failed", nodes), None),
            (GraphQLError("failed", nodes), nodes[:1]),
            (GraphQLError("failed"), [*nodes]),
        ):
            e = located_error(original_error, given_nodes, ["f"])
            assert e.nodes == [*nodes[:10]]
            assert e.locations
            assert [location.column for location in e.locations] == columns
            assert e.original_error is original_error

        e = located_error(Exception("failed"), nodes[:10], ["f"])
        assert e.nodes == [*nodes[:10]]
        # Other collections and single nodes are supported as well.
        e = located_error(Exception("failed"), dict(enumerate(nodes)).values(), ["f"])
        assert e.nodes == [*nodes[:10]]
        e = located_error(Exception("failed"), nodes[0], ["f"])
        assert e.nodes == [nodes[0]]
        # An error that is already located is not changed.
        e = GraphQLError("failed", nodes, path=["f"])
        assert located_error(e, None, ["g"]) is e
        assert e.nodes
        assert len(e.nodes) == 50

    def ignores_a_different_positions_attribute_of_an_exception():
        node = parse("{ f }").definitions[0].selection_set.selections[0]  # type: ignore
        for positions in (3, True, object(), iter([1])):

            class CustomError(Exception):
                pass

            original_error: Any = CustomError("failed")
            original_error.positions = positions
            e = located_error(original_error, [node], ["f"])
            assert e.message == "failed"
            assert e.locations == [(1, 3)]

    def supports_source_and_positions_of_other_exceptions():
        node = parse("{ f }").definitions[0].selection_set.selections[0]  # type: ignore

        class CustomError(Exception):
            def __init__(self, source: Any, positions: Any) -> None:
                super().__init__("failed")
                self.source = source
                self.positions = positions

        text = "some text"
        for source in (text, Source(text)):
            for positions in ([5], (5,), iter([5])):
                e = located_error(CustomError(source, positions), [node], ["f"])
                assert e.message == "failed"
                assert e.source
                assert e.source.body == text
                assert e.positions == [5]
                assert e.locations == [(1, 6)]

        # Attributes that have a different meaning are ignored.
        for other in (3, "ab", ["a"], [None], object()):
            e = located_error(CustomError(text, other), [node], ["f"])
            assert e.message == "failed"
            assert e.locations == [(1, 3)]
        e = located_error(CustomError(5, [5]), [node], ["f"])
        assert e.message == "failed"
        assert e.locations == [(1, 3)]

    def handles_lazy_error_messages():
        class LazyString:
            def __str__(self) -> str:
                return "lazy"

        class LazyError(Exception):
            def __init__(self):
                self.message = LazyString()
                super().__init__()

        assert str(located_error(LazyError())) == "lazy"

    def handles_error_with_proper_source():
        class CustomError(Exception):
            source = Source("foo")

        e = located_error(CustomError())

        assert e.source
        assert isinstance(e.source, Source)
        assert e.source.body == "foo"

    def handles_error_with_str_source():
        class CustomError(Exception):
            source = "foo"

        e = located_error(CustomError())

        assert e.source
        assert isinstance(e.source, Source)
        assert e.source.body == "foo"

    def handles_error_with_non_source():
        class CustomError(Exception):
            source = Exception("Not a source")

        e = located_error(CustomError())

        assert e.source is None

    def handles_error_without_source():
        e = located_error(ValueError("No source"))

        assert e.source is None
