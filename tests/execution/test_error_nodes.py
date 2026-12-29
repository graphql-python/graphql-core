from importlib import import_module
from typing import Any, List

from pytest import mark

from graphql.error import GraphQLError
from graphql.execution import ExecutionResult, execute, execute_sync, subscribe
from graphql.execution.collect_fields import collect_sub_fields
from graphql.language import parse
from graphql.type import (
    GraphQLField,
    GraphQLInt,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLUnionType,
)

COUNT = 25


def _error_nodes(result: Any) -> List[int]:
    assert isinstance(result, ExecutionResult)
    assert result.errors
    for error in result.errors:
        assert error.nodes and error.locations
        assert len(error.nodes) == len(error.locations)
        # these are the first nodes in the document
        starts = [node.loc.start for node in error.nodes if node.loc]
        assert starts == sorted(starts) and starts[0] < 10
    return [len(error.nodes or ()) for error in result.errors]


def _fail(*_args):
    raise RuntimeError("Oops")


async def _fail_async(*_args):
    raise RuntimeError("Oops")


def _schema(field: GraphQLField) -> GraphQLSchema:
    return GraphQLSchema(GraphQLObjectType("Query", {"f": field}))


def _document(selection: str = ""):
    return parse("{ " + f"f{selection} " * COUNT + "}")


Item = GraphQLObjectType(
    "Item", {"x": GraphQLField(GraphQLInt)}, is_type_of=lambda *_: False
)
Other = GraphQLObjectType("Other", {"x": GraphQLField(GraphQLInt)})


def describe_nodes_of_execution_errors_for_repeated_fields():
    @mark.parametrize("resolve", [_fail, lambda *_: "bad"])
    def limits_nodes_of_field_errors(resolve):
        schema = _schema(GraphQLField(GraphQLInt, resolve=resolve))
        assert _error_nodes(execute_sync(schema, _document())) == [10]

    def limits_nodes_of_errors_raised_by_resolvers():
        def resolve(_root, info):
            raise GraphQLError("Oops", info.field_nodes)

        schema = _schema(GraphQLField(GraphQLInt, resolve=resolve))
        assert _error_nodes(execute_sync(schema, _document())) == [10]

    @mark.parametrize("path,count", [(None, 10), (["f"], 100)])
    def limits_locations_of_errors_raised_by_resolvers(path, count):
        def resolve(_root, info):
            assert len(info.field_nodes) == 150
            raise GraphQLError("Oops", info.field_nodes, path=path)

        schema = _schema(GraphQLField(GraphQLInt, resolve=resolve))
        result = execute_sync(schema, parse("{ " + "f " * 150 + "}"))
        assert result.errors
        assert len(result.errors[0].locations or ()) == count
        assert len(result.errors[0].formatted["locations"]) == count

    def limits_nodes_of_non_null_errors():
        schema = _schema(GraphQLField(GraphQLNonNull(GraphQLInt)))
        assert _error_nodes(execute_sync(schema, _document())) == [10]

    def limits_nodes_of_list_errors():
        schema = _schema(GraphQLField(GraphQLList(GraphQLInt)))
        assert _error_nodes(execute_sync(schema, _document(), {"f": 1})) == [10]
        root = {"f": ["bad", 1, "bad"]}
        assert _error_nodes(execute_sync(schema, _document(), root)) == [10, 10]

    @mark.asyncio
    async def limits_nodes_of_errors_in_async_fields_and_list_items():
        async def items(*_args):
            return [_fail_async()]

        async def list_of_rows(*_args):
            return [[_fail_async()]]

        for type_, resolve in (
            (GraphQLInt, _fail_async),
            (GraphQLList(GraphQLInt), items),
            (GraphQLList(GraphQLNonNull(GraphQLInt)), items),
            (GraphQLList(GraphQLList(GraphQLNonNull(GraphQLInt))), list_of_rows),
        ):
            schema = _schema(GraphQLField(type_, resolve=resolve))
            result: Any = execute(schema, _document())
            assert _error_nodes(await result) == [10]

    def limits_nodes_of_object_and_abstract_type_errors():
        schema = _schema(GraphQLField(Item))
        document = _document(" { x }")
        assert _error_nodes(execute_sync(schema, document, {"f": {}})) == [10]

        for type_name in (None, 1, "Missing", "Int", "Other"):
            union = GraphQLUnionType(
                "Union", [Item], resolve_type=lambda *_, name=type_name: name
            )
            schema = GraphQLSchema(
                GraphQLObjectType(
                    "Query", {"f": GraphQLField(union), "o": GraphQLField(Other)}
                )
            )
            document = _document(" { ... on Item { x } }")
            assert _error_nodes(execute_sync(schema, document, {"f": {}})) == [10]

    def collects_sub_fields_only_once_if_this_fails(monkeypatch):
        calls: List[Any] = []

        def recording_collect_sub_fields(*args):
            calls.append(args)
            return collect_sub_fields(*args)

        module = import_module("graphql.execution.execute")
        monkeypatch.setattr(module, "collect_sub_fields", recording_collect_sub_fields)
        schema = _schema(GraphQLField(GraphQLList(Other)))
        document = parse("query ($v: Boolean = true) { f { x @include(if: $v) } }")
        result = execute_sync(schema, document, {"f": [{}] * 3}, None, {"v": None})
        message = "Argument 'if' of non-null type 'Boolean!' must not be null."
        assert result == (
            {"f": [None] * 3},
            [
                {"message": message, "locations": [(1, 49)], "path": ["f", index]}
                for index in range(3)
            ],
        )
        assert len(calls) == 1

    def passes_all_nodes_to_resolvers():
        def resolve(_root, info):
            return len(info.field_nodes)

        schema = _schema(GraphQLField(GraphQLInt, resolve=resolve))
        assert execute_sync(schema, _document()) == ({"f": COUNT}, None)

    @mark.asyncio
    async def limits_nodes_of_subscription_errors():
        query = GraphQLObjectType("Query", {"f": GraphQLField(GraphQLInt)})
        subscription = GraphQLObjectType(
            "Subscription", {"f": GraphQLField(GraphQLInt, subscribe=_fail)}
        )
        schema = GraphQLSchema(query, subscription=subscription)
        for name in ("f", "g"):
            document = parse("subscription { " + f"{name} " * COUNT + "}")
            result = await subscribe(schema, document)
            assert isinstance(result, ExecutionResult)
            assert result.errors
            assert len(result.errors[0].nodes or ()) == 10
