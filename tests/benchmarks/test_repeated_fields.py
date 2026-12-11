import pytest

from graphql import (
    GraphQLField,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
    graphql_sync,
    validate_schema,
)

schema = GraphQLSchema(
    query=GraphQLObjectType(
        name="Query",
        fields={
            "hello": GraphQLField(
                GraphQLString,
                resolve=lambda _obj, _info: "world",
            )
        },
    )
)
source = f"{{ {'hello ' * 250}}}"


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_many_repeated_fields(benchmark, warm):
    # Prime shared type caches; each round still gets fresh schema validation.
    validate_schema(schema)

    def setup():
        benchmark_schema = GraphQLSchema(**schema.to_kwargs())
        if warm:
            graphql_sync(benchmark_schema, source)
        return (benchmark_schema, source), {}

    result = benchmark.pedantic(graphql_sync, setup=setup, rounds=100)
    assert result == ({"hello": "world"}, None)
