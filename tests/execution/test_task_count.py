from __future__ import annotations

import asyncio
from typing import Any

import pytest

from graphql.execution import execute
from graphql.language import parse
from graphql.type import (
    GraphQLField,
    GraphQLInt,
    GraphQLList,
    GraphQLObjectType,
    GraphQLSchema,
)

pytestmark = pytest.mark.anyio

# Counts asyncio tasks where GraphQL.js counts promises, since the executor
# awaits a single awaitable directly and creates tasks only to gather several.

list_size = 100


async def execute_and_count_tasks(sync_field_count: int, async_field_count: int) -> int:
    item_fields: dict[str, GraphQLField] = {}
    item: dict[str, int] = {}
    field_names: list[str] = []
    for i in range(sync_field_count):
        item_fields[f"sync{i}"] = GraphQLField(GraphQLInt)
        item[f"sync{i}"] = i
        field_names.append(f"sync{i}")
    for i in range(async_field_count):

        async def resolve(_source: Any, _info: Any, value: int = i) -> int:
            return value

        item_fields[f"async{i}"] = GraphQLField(GraphQLInt, resolve=resolve)
        field_names.append(f"async{i}")

    schema = GraphQLSchema(
        GraphQLObjectType(
            "Query",
            {
                "items": GraphQLField(
                    GraphQLList(GraphQLObjectType("Item", item_fields))
                )
            },
        )
    )
    document = parse(f"{{ items {{ {' '.join(field_names)} }} }}")
    root_value = {"items": [item] * list_size}

    task_count = 0

    def counting_task_factory(
        loop: asyncio.AbstractEventLoop, coro: Any, **kwargs: Any
    ) -> asyncio.Task:
        nonlocal task_count
        task_count += 1
        return asyncio.Task(coro, loop=loop, **kwargs)

    loop = asyncio.get_running_loop()
    task_factory = loop.get_task_factory()
    loop.set_task_factory(counting_task_factory)
    try:
        result = await execute(schema, document, root_value)  # type: ignore
    finally:
        loop.set_task_factory(task_factory)

    assert result.errors is None
    items = result.data["items"]
    assert len(items) == list_size
    assert list(items[0]) == field_names
    assert items[0][f"sync{sync_field_count - 1}"] == sync_field_count - 1
    assert items[0][f"async{async_field_count - 1}"] == async_field_count - 1

    return task_count


def describe_execute_task_creation():
    async def does_not_wrap_synchronous_fields_of_objects_with_async_fields():
        task_count = await execute_and_count_tasks(100, 1)

        # Wrapping each synchronous field value in a task would cost at least
        # one task per field, i.e. more than list_size * 100 in total.
        assert task_count < list_size * 20

    async def creates_tasks_in_proportion_to_async_fields_not_total_fields():
        few_sync_fields = await execute_and_count_tasks(10, 1)
        many_sync_fields = await execute_and_count_tasks(100, 1)
        more_async_fields = await execute_and_count_tasks(10, 5)

        # 10x more synchronous fields must not create more tasks.
        assert many_sync_fields == few_sync_fields
        assert more_async_fields > few_sync_fields
