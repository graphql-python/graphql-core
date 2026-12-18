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


def test_execute_basic_sync(benchmark):
    result = benchmark(lambda: graphql_sync(schema, "query { user { id, name }}"))
    assert not result.errors
    assert result.data == {
        "user": {
            "id": "1",
            "name": "Sarah",
        },
    }


@pytest.mark.filterwarnings(
    "ignore:.*ignores rounds and iterations settings in pedantic mode:UserWarning"
)
def test_execute_basic_sync_cold(benchmark):
    # Prime shared type caches; each round still gets fresh schema validation.
    validate_schema(schema)
    source = "query { user { id, name }}"

    def setup():
        return (GraphQLSchema(**schema.to_kwargs()), source), {}

    result = benchmark.pedantic(graphql_sync, setup=setup, rounds=100, warmup_rounds=1)
    assert not result.errors
    assert result.data == {
        "user": {
            "id": "1",
            "name": "Sarah",
        },
    }
