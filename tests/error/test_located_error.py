from typing import cast, Any

from graphql import build_schema, graphql_sync
from graphql.error import GraphQLError, located_error
from graphql.language import OperationDefinitionNode, Source, parse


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

    def supports_nodes_of_other_exceptions():
        nodes = parse("{ f g }").definitions[0].selection_set.selections  # type: ignore

        class CustomError(Exception):
            def __init__(self, nodes: Any) -> None:
                super().__init__("failed")
                self.nodes = nodes

        node, other_node = nodes
        for own_nodes in (node, [node], (node,), {node}, {node: 1}.keys()):
            e = located_error(CustomError(own_nodes), [other_node], ["g"])
            assert e.message == "failed"
            assert e.nodes == [node]
            assert e.locations == [(1, 3)]
            assert e.path == ["g"]
        e = located_error(CustomError([node] * 11), [other_node], ["g"])
        assert e.nodes == [node] * 10

    def ignores_a_different_nodes_attribute_of_an_exception():
        nodes = parse("{ f g }").definitions[0].selection_set.selections  # type: ignore
        node, other_node = nodes

        class CustomError(Exception):
            def __init__(self, nodes: Any) -> None:
                super().__init__("failed")
                self.nodes = nodes

        class WithLoc:
            def __init__(self, loc: Any) -> None:
                self.loc = loc

        class Unreadable(list):
            def __iter__(self) -> Any:
                raise RuntimeError("Cannot iterate")

        for nodes in (
            None,
            0,
            3,
            "ab",
            [],
            ["a"],
            [None],
            [node, "a"],
            {"x": 1},
            object(),
            WithLoc("somewhere"),
            [WithLoc("somewhere")],
            # Only AST nodes are used, even if other objects have a proper location.
            [WithLoc(other_node.loc)],
            Unreadable([other_node]),
        ):
            original_error = CustomError(nodes)
            e = located_error(original_error, [node], ["f"])
            assert e.message == "failed"
            assert e.nodes == [node]
            assert e.locations == [(1, 3)]
            assert e.path == ["f"]
            assert e.original_error is original_error

        # Iterators are ignored as well, and they are not consumed.
        for iterator in (iter([other_node]), (n for n in [other_node])):
            e = located_error(CustomError(iterator), [node], ["f"])
            assert e.nodes == [node]
            assert e.locations == [(1, 3)]
            assert next(iterator) is other_node

    def ignores_attributes_of_an_exception_that_cannot_be_read():
        node = parse("{ f }").definitions[0].selection_set.selections[0]  # type: ignore

        def cannot_read(_self: Any) -> Any:
            raise RuntimeError("Cannot read")

        for name in ("nodes", "source", "positions"):
            custom_error = type(
                "CustomError", (Exception,), {name: property(cannot_read)}
            )
            e = located_error(custom_error("failed"), [node], ["f"])
            assert e.message == "failed"
            assert e.nodes == [node]
            assert e.locations == [(1, 3)]
            assert e.path == ["f"]

    def ignores_positions_of_an_exception_that_cannot_be_iterated():
        node = parse("{ f }").definitions[0].selection_set.selections[0]  # type: ignore

        class CustomError(Exception):
            source = "some text"

            def __init__(self, positions: Any) -> None:
                super().__init__("failed")
                self.positions = positions

        def cannot_iterate() -> Any:
            yield 5
            raise RuntimeError("Cannot iterate")

        e = located_error(CustomError(cannot_iterate()), [node], ["f"])
        assert e.message == "failed"
        assert e.nodes == [node]
        assert e.locations == [(1, 3)]

    def reports_a_field_error_if_an_exception_has_a_different_nodes_attribute():
        class CustomError(Exception):
            nodes = 3

        def resolve(_info: Any) -> None:
            raise CustomError("failed")

        schema = build_schema("type Query { f: String }")
        result = graphql_sync(schema, "{ f }", root_value={"f": resolve})
        assert result == (
            {"f": None},
            [{"message": "failed", "locations": [(1, 3)], "path": ["f"]}],
        )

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
