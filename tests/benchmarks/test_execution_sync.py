import pytest

from graphql import (
    GraphQLField,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
    graphql_sync,
    validate_schema,
)

user = GraphQLObjectType(
    name="User",
    fields={
        "id": GraphQLField(GraphQLString),
        "name": GraphQLField(GraphQLString),
    },
)


def resolve_user(_obj, _info):
    return {
        "id": "1",
        "name": "Sarah",
    }


schema = GraphQLSchema(
    query=GraphQLObjectType(
        name="Query",
        fields={
            "user": GraphQLField(
                user,
                resolve=resolve_user,
            )
        },
    )
)


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_execute_basic_sync(benchmark, warm):
    # Prime shared type caches; each round still gets fresh schema validation.
    validate_schema(schema)
    source = "query { user { id, name }}"

    def setup():
        benchmark_schema = GraphQLSchema(**schema.to_kwargs())
        if warm:
            graphql_sync(benchmark_schema, source)
        return (benchmark_schema, source), {}

    result = benchmark.pedantic(graphql_sync, setup=setup, rounds=100)
    assert not result.errors
    assert result.data == {
        "user": {
            "id": "1",
            "name": "Sarah",
        },
    }
