import pytest

from graphql import build_schema, execute_sync, parse
from graphql.utilities import get_introspection_query

from ..fixtures import big_schema_sdl  # noqa: F401


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_execute_introspection_query(benchmark, big_schema_sdl, warm):  # noqa: F811
    schema = build_schema(big_schema_sdl, assume_valid=True)
    document = parse(get_introspection_query())
    # Keep the shared introspection types warm in both cases.
    execute_sync(schema, document)

    def setup():
        # Fresh types also start with empty enum-value caches.
        benchmark_schema = build_schema(big_schema_sdl, assume_valid=True)
        if warm:
            execute_sync(benchmark_schema, document)
        return (benchmark_schema, document), {}

    result = benchmark.pedantic(execute_sync, setup=setup, rounds=100)
    assert result.errors is None
