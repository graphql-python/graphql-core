import asyncio

import pytest

from graphql import (
    GraphQLField,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
    graphql,
    validate_schema,
)

user = GraphQLObjectType(
    name="User",
    fields={
        "id": GraphQLField(GraphQLString),
        "name": GraphQLField(GraphQLString),
    },
)


async def resolve_user(_obj, _info):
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


def test_execute_basic_async(benchmark):
    # Note: we are creating the async loop outside of the benchmark code so that
    # the setup is not included in the benchmark timings
    loop = asyncio.events.new_event_loop()
    asyncio.events.set_event_loop(loop)
    try:
        result = benchmark(
            lambda: loop.run_until_complete(
                graphql(schema, "query { user { id, name }}")
            )
        )
    finally:
        asyncio.events.set_event_loop(None)
        loop.close()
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
def test_execute_basic_async_cold(benchmark):
    # Prime shared type caches; each round still gets fresh schema validation.
    validate_schema(schema)
    # Note: we are creating the async loop outside of the benchmark code so that
    # the setup is not included in the benchmark timings
    loop = asyncio.events.new_event_loop()
    asyncio.events.set_event_loop(loop)
    source = "query { user { id, name }}"

    def execute_query(benchmark_schema):
        return loop.run_until_complete(graphql(benchmark_schema, source))

    def setup():
        return (GraphQLSchema(**schema.to_kwargs()),), {}

    try:
        result = benchmark.pedantic(
            execute_query, setup=setup, rounds=100, warmup_rounds=1
        )
    finally:
        asyncio.events.set_event_loop(None)
        loop.close()
    assert not result.errors
    assert result.data == {
        "user": {
            "id": "1",
            "name": "Sarah",
        },
    }
