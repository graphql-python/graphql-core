import pytest

from graphql import (
    GraphQLArgument,
    GraphQLField,
    GraphQLInt,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    execute_sync,
    parse,
    validate_schema,
)

item = GraphQLObjectType(
    name="Item",
    fields={
        "value": GraphQLField(
            GraphQLNonNull(GraphQLInt),
            args={"multiplier": GraphQLArgument(GraphQLNonNull(GraphQLInt))},
            resolve=lambda obj, _info, multiplier: obj * multiplier,
        ),
    },
)

schema = GraphQLSchema(
    query=GraphQLObjectType(
        name="Query",
        fields={
            "items": GraphQLField(
                GraphQLNonNull(GraphQLList(GraphQLNonNull(item))),
                args={"count": GraphQLArgument(GraphQLNonNull(GraphQLInt))},
                resolve=lambda _obj, _info, count: range(count),
            )
        },
    )
)

document = parse(
    "query ($count: Int!) { items(count: $count) { value(multiplier: 2) } }"
)


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_execute_field_arguments_sync(benchmark, warm):
    # Prime shared type caches; each round still gets fresh schema validation.
    validate_schema(schema)

    def setup():
        benchmark_schema = GraphQLSchema(**schema.to_kwargs())
        kwargs = {"variable_values": {"count": 1000}}
        if warm:
            execute_sync(benchmark_schema, document, variable_values={"count": 1000})
        return (benchmark_schema, document), kwargs

    result = benchmark.pedantic(execute_sync, setup=setup, rounds=100)
    assert not result.errors
    assert result.data == {"items": [{"value": i * 2} for i in range(1000)]}
