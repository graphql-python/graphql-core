import asyncio

import pytest

from graphql import (
    ExecutionResult,
    GraphQLSchema,
    build_schema,
    execute,
    parse,
    validate_schema,
)
from graphql.pyutils import is_awaitable

schema = build_schema("type Query { listField: [String] }")
document = parse("{ listField }")


class Data:
    @staticmethod
    async def listField(_info):
        for index in range(1000):
            yield index


async def execute_async(benchmark_schema: GraphQLSchema) -> ExecutionResult:
    result = execute(benchmark_schema, document, Data())
    assert is_awaitable(result)
    return await result


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_execute_async_iterable_list_field(benchmark, warm):
    # Prime shared type caches; each round still gets fresh schema validation.
    validate_schema(schema)
    # Note: we are creating the async loop outside of the benchmark code so that
    # the setup is not included in the benchmark timings
    loop = asyncio.events.new_event_loop()
    asyncio.events.set_event_loop(loop)

    def execute_query(benchmark_schema):
        return loop.run_until_complete(execute_async(benchmark_schema))

    def setup():
        benchmark_schema = GraphQLSchema(**schema.to_kwargs())
        if warm:
            execute_query(benchmark_schema)
        return (benchmark_schema,), {}

    try:
        result = benchmark.pedantic(execute_query, setup=setup, rounds=100)
    finally:
        asyncio.events.set_event_loop(None)
        loop.close()
    assert not result.errors
    assert result.data == {"listField": [str(index) for index in range(1000)]}
