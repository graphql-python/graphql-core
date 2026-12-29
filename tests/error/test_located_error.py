from typing import cast, Any

from graphql.error import GraphQLError, located_error
from graphql.language import OperationDefinitionNode, parse


def describe_located_error():
    def throws_without_an_original_error():
        e = located_error([], [], []).original_error  # type: ignore
        assert isinstance(e, TypeError)
        assert str(e) == "Unexpected error value: []"

    def passes_graphql_error_through():
        path = ["path", 3, "to", "field"]
        e = GraphQLError("msg", None, None, None, cast(Any, path))
        assert located_error(e, [], []) == e

    def passes_graphql_error_ish_through():
        e = GraphQLError("I am a located GraphQL error")
        e.path = []
        assert located_error(e, [], []) is e

    def does_not_pass_through_elasticsearch_like_errors():
        e = Exception("I am from elasticsearch")
        cast(Any, e).path = "/something/feed/_search"
        assert located_error(e, [], []) is not e

    def handles_lazy_error_messages():
        class LazyString:
            def __str__(self) -> str:
                return "lazy"

        class LazyError(Exception):
            def __init__(self):
                self.message = LazyString()
                super().__init__()

        assert str(located_error(LazyError())) == "lazy"

    def describe_limits_the_number_of_nodes():
        operation = cast(
            OperationDefinitionNode, parse("{ " + "f " * 25 + "}").definitions[0]
        )
        nodes = operation.selection_set.selections

        def limits_the_given_nodes():
            e = located_error(RuntimeError("Oops"), nodes, ["f"])
            assert e.nodes == list(nodes[:10])
            assert e.locations == [(1, 3 + 2 * i) for i in range(10)]
            e = located_error(RuntimeError("Oops"), nodes[:10], ["f"])
            assert e.nodes == list(nodes[:10])

        def limits_the_nodes_of_the_original_error():
            original_error = GraphQLError("Oops", nodes[3:])
            e = located_error(original_error, nodes[:1], ["f"])
            assert e.nodes == list(nodes[3:13])
            assert e.locations == [(1, 9 + 2 * i) for i in range(10)]
            assert len(e.positions or ()) == 10
            assert e.original_error is original_error
            assert len(original_error.nodes or ()) == 22

        def keeps_errors_that_already_have_a_path():
            original_error = GraphQLError("Oops", nodes, path=["f"])
            assert located_error(original_error, nodes, ["g"]) is original_error
            assert len(original_error.nodes or ()) == 25

    def describe_exceptions_that_cannot_be_formatted():
        def handles_a_failing_str_method():
            class FaultyError(Exception):
                def __str__(self) -> str:
                    raise RuntimeError("Cannot format")

            original_error = FaultyError()
            e = located_error(original_error, None, ["f"])
            assert e.message == "Unexpected error value: <exception FaultyError>"
            assert e.path == ["f"]
            assert e.original_error is original_error

        def handles_a_failing_message_property():
            class FaultyError(Exception):
                @property
                def message(self) -> str:
                    raise RuntimeError("Cannot read message")

            e = located_error(FaultyError("Oops"), None, ["f"])
            assert e.message == "Unexpected error value: <exception FaultyError>"
            assert e.path == ["f"]
