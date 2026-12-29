import asyncio
import sys
from asyncio import (
    CancelledError,
    Event,
    current_task,
    ensure_future,
    get_running_loop,
    new_event_loop,
    sleep,
    wait_for,
)
from collections import OrderedDict, deque
from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable
from itertools import repeat
from typing import Any, TypeGuard

import pytest

from graphql.execution import ExecutionResult, Executor, execute, execute_sync
from graphql.language import parse
from graphql.pyutils import is_awaitable
from graphql.type import (
    GraphQLField,
    GraphQLFieldResolver,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLResolveInfo,
    GraphQLSchema,
    GraphQLString,
)
from graphql.utilities import build_schema

from ..fixtures import no_leftovers

pytestmark = pytest.mark.anyio


class Data:
    def __init__(self, value):
        self.listField = value


async def get_async(value):
    return value


def describe_execute_accepts_any_iterable_as_list_value():
    def _complete(list_field):
        return execute_sync(
            build_schema("type Query { listField: [String] }"),
            parse("{ listField }"),
            Data(list_field),
        )

    def accepts_a_list_as_a_list_value():
        result = _complete([])
        assert result == ({"listField": []}, None)
        list_field = ["just an apple"]
        result = _complete(list_field)
        assert result == ({"listField": list_field}, None)
        list_field = ["apple", "banana", "coconut"]
        result = _complete(list_field)
        assert result == ({"listField": list_field}, None)

    def accepts_a_tuple_as_a_list_value():
        list_field = ("apple", "banana", "coconut")
        result = _complete(list_field)
        assert result == ({"listField": list(list_field)}, None)

    def accepts_a_set_as_a_list_value():
        # Note that sets are not ordered in Python.
        list_field = {"apple", "banana", "coconut"}
        result = _complete(list_field)
        assert result.errors is None
        assert isinstance(result.data, dict)
        assert list(result.data) == ["listField"]
        assert isinstance(result.data["listField"], list)
        assert set(result.data["listField"]) == list_field

    def accepts_a_generator_as_a_list_value():
        def list_field():
            yield "one"
            yield 2
            yield True

        assert _complete(list_field()) == (
            {"listField": ["one", "2", "true"]},
            None,
        )

    def accepts_a_custom_iterable_as_a_list_value():
        class ListField:
            def __iter__(self):
                self.last = "hello"
                return self

            def __next__(self):
                last = self.last
                if last == "stop":
                    raise StopIteration
                self.last = "world" if last == "hello" else "stop"
                return last

        assert _complete(ListField()) == (
            {"listField": ["hello", "world"]},
            None,
        )

    def accepts_function_arguments_as_a_list_value():
        def get_args(*args):
            return args  # actually just a tuple, nothing special in Python

        assert _complete(get_args("one", "two")) == (
            {"listField": ["one", "two"]},
            None,
        )

    def does_not_accept_a_dict_as_a_list_value():
        assert _complete({1: "one", 2: "two"}) == (
            {"listField": None},
            [
                {
                    "message": "Expected Iterable,"
                    " but did not find one for field 'Query.listField'.",
                    "locations": [(1, 3)],
                    "path": ["listField"],
                }
            ],
        )

    def does_not_accept_iterable_string_literal_as_a_list_value():
        assert _complete("Singular") == (
            {"listField": None},
            [
                {
                    "message": "Expected Iterable,"
                    " but did not find one for field 'Query.listField'.",
                    "locations": [(1, 3)],
                    "path": ["listField"],
                }
            ],
        )

    def calls_iterator_close_when_iteration_throws():
        next_calls = 0
        close_calls = 0

        class ListField:
            def __iter__(self):
                return self

            def __next__(self):
                nonlocal next_calls
                next_calls += 1
                if next_calls == 1:
                    raise RuntimeError("bad")
                raise StopIteration  # pragma: no cover

            def close(self):
                nonlocal close_calls
                close_calls += 1
                raise RuntimeError("close bad")

        assert _complete(ListField()) == (
            {"listField": None},
            [{"message": "bad", "locations": [(1, 3)], "path": ["listField"]}],
        )
        assert next_calls == 1
        assert close_calls == 1


def describe_execute_handles_abrupt_completion_in_synchronous_iterables():
    async def _complete(list_field, as_: str = "[String]"):
        result = execute(
            build_schema(f"type Query {{ listField: {as_} }}"),
            parse("{ listField }"),
            Data(list_field),
        )
        # bubbling sync errors do not become async
        assert not is_awaitable(result)
        return result

    async def closes_the_iterator_when_next_throws():
        next_calls = 0
        returned = False

        class ListField:
            def __iter__(self):
                return self

            def __next__(self):
                nonlocal next_calls
                next_calls += 1
                if next_calls == 1:
                    return "ok"
                if next_calls == 2:
                    raise RuntimeError("bad")
                raise StopIteration  # pragma: no cover

            def close(self):
                nonlocal returned
                returned = True

        assert await _complete(ListField()) == (
            {"listField": None},
            [
                {
                    "message": "bad",
                    "locations": [(1, 3)],
                    "path": ["listField"],
                }
            ],
        )
        assert next_calls == 2
        assert returned is True

    # Unlike in GraphQL.js, the iterator is not drained, since there cannot be any
    # awaitable values that have not been pulled, and since it could be endless.
    async def closes_the_iterator_when_a_null_bubbles_up_from_a_non_null_item():
        values = (1, None, 2)
        index = 0
        returned = False

        class ListField:
            def __iter__(self):
                return self

            def __next__(self):
                nonlocal index
                value = values[index]
                index += 1
                return value

            def close(self):
                nonlocal returned
                returned = True

        assert await _complete(ListField(), "[Int!]") == (
            {"listField": None},
            [
                {
                    "message": "Cannot return null"
                    " for non-nullable field Query.listField.",
                    "locations": [(1, 3)],
                    "path": ["listField", 1],
                }
            ],
        )
        assert index == 2
        assert returned is True

    async def closes_the_iterator_when_reading_a_collection_throws():
        next_calls = 0
        returned = False

        class ListField(list):
            def __iter__(self):
                nonlocal next_calls, returned
                try:
                    next_calls += 1
                    yield None
                    next_calls += 1
                    raise RuntimeError("bad item")
                finally:
                    returned = True

        assert await _complete(ListField(), "[Int!]") == (
            {"listField": None},
            [
                {
                    "message": "Cannot return null"
                    " for non-nullable field Query.listField.",
                    "locations": [(1, 3)],
                    "path": ["listField", 0],
                }
            ],
        )
        assert next_calls == 2
        assert returned is True

    async def handles_iterators_without_close_when_next_throws():
        class ListField:
            def __iter__(self):
                return self

            def __next__(self):
                raise RuntimeError("bad")

        assert await _complete(ListField()) == (
            {"listField": None},
            [{"message": "bad", "locations": [(1, 3)], "path": ["listField"]}],
        )

    async def observes_a_yielded_awaitable_when_the_next_pull_throws():
        awaited: list[str] = []
        returned = False
        next_calls = 0

        async def reject(message: str) -> None:
            awaited.append(message)
            raise RuntimeError(message)

        class ListField:
            def __iter__(self):
                return self

            def __next__(self):
                nonlocal next_calls
                next_calls += 1
                if next_calls == 1:
                    return reject("later bad")
                if next_calls == 2:
                    raise RuntimeError("bad")
                raise StopIteration  # pragma: no cover

            def close(self):
                nonlocal returned
                returned = True
                raise RuntimeError("ignored return error")

        assert await _complete(ListField(), "[Int]") == (
            {"listField": None},
            [
                {
                    "message": "bad",
                    "locations": [(1, 3)],
                    "path": ["listField"],
                }
            ],
        )
        assert next_calls == 2
        assert returned is True
        # the yielded awaitable is settled in the background
        # instead of being orphaned
        assert awaited == []
        await sleep(0)
        await sleep(0)
        assert awaited == ["later bad"]

    def _null_row_error() -> list[dict[str, Any]]:
        return [
            {
                "message": "Cannot return null for non-nullable field Query.listField.",
                "locations": [(1, 3)],
                "path": ["listField", 0],
            }
        ]

    async def settles_awaitables_in_nested_awaitable_lists_of_discarded_rows():
        settled = Event()

        async def item():
            try:
                await sleep(0)
                raise RuntimeError("late")
            finally:
                settled.set()

        async def row():
            return {item()}

        async def plain_row():
            return ["plain"]

        assert await _complete([None, plain_row(), row()], "[[String]!]") == (
            {"listField": None},
            _null_row_error(),
        )
        await wait_for(settled.wait(), 1)

    @pytest.mark.parametrize("nested", [False, True], ids=["direct", "nested"])
    async def keeps_the_error_when_a_discarded_awaitable_cannot_be_scheduled(nested):
        settled = Event()

        async def item():
            settled.set()

        async def row(*items):
            return items

        other_loop = new_event_loop()
        try:
            foreign = other_loop.create_future()
            list_field = (
                [None, row(foreign, item())] if nested else [None, foreign, item()]
            )
            with no_leftovers():
                result = await _complete(
                    list_field, "[[String]!]" if nested else "[String!]"
                )
                await wait_for(settled.wait(), 1)
                await sleep(0)
            assert result == ({"listField": None}, _null_row_error())
        finally:
            other_loop.close()

    async def closes_the_cursor_of_a_discarded_row_without_pulling_it():
        closed = False

        class Row:
            def __iter__(self):  # pragma: no cover
                return self

            def __next__(self):  # pragma: no cover
                raise RuntimeError("Unexpected pull")

            def close(self):
                nonlocal closed
                closed = True

        assert await _complete([None, Row(), None], "[[String]!]") == (
            {"listField": None},
            _null_row_error(),
        )
        assert closed is True

    async def closes_a_discarded_async_row_without_pulling_it():
        calls = {"anext": 0, "aclose": 0}
        closed = Event()

        class Row:
            def __aiter__(self):
                return self

            async def __anext__(self):
                calls["anext"] += 1  # pragma: no cover
                raise StopAsyncIteration  # pragma: no cover

            async def aclose(self):
                calls["aclose"] += 1
                closed.set()

        assert await _complete([None, Row()], "[[String]!]") == (
            {"listField": None},
            _null_row_error(),
        )
        await wait_for(closed.wait(), 1)
        assert calls == {"anext": 0, "aclose": 1}

    async def continues_past_a_discarded_row_whose_iterator_cannot_be_acquired():
        settled = Event()

        class InvalidRow(list):
            def __iter__(self):
                raise RuntimeError("invalid")

        async def item():
            settled.set()
            return "ok"

        assert await _complete([None, InvalidRow(), [item()]], "[[String]!]") == (
            {"listField": None},
            _null_row_error(),
        )
        await wait_for(settled.wait(), 1)

    async def handles_sync_errors_with_pending_awaitables_of_an_iterator():
        awaited: list[str] = []
        returned = False
        next_calls = 0

        async def reject(message: str) -> str:
            awaited.append(message)
            raise RuntimeError(message)

        class ListField:
            def __iter__(self):
                return self

            def __next__(self):
                nonlocal next_calls
                next_calls += 1
                return reject("first bad") if next_calls == 1 else None

            def close(self):
                nonlocal returned
                returned = True
                raise RuntimeError("ignored return error")

        assert await _complete(ListField(), "[String!]!") == (
            None,
            [
                {
                    "message": "Cannot return null"
                    " for non-nullable field Query.listField.",
                    "locations": [(1, 3)],
                    "path": ["listField", 1],
                }
            ],
        )
        assert next_calls == 2
        assert returned is True
        # the pending awaitable was settled in the background
        # instead of being orphaned
        await sleep(0)
        await sleep(0)
        assert awaited == ["first bad"]

    @pytest.mark.parametrize(
        "collection",
        [
            list,
            tuple,
            deque,
            lambda items: dict(enumerate(items)).values(),
            lambda items: OrderedDict(enumerate(items)).values(),
        ],
    )
    async def handles_sync_errors_with_later_pending_awaitables_of_a_collection(
        collection,
    ):
        awaited: list[str] = []

        async def reject(message: str) -> str:
            awaited.append(message)
            raise RuntimeError(message)

        with no_leftovers():
            items = collection([reject("first bad"), None, reject("third bad")])
            assert await _complete(items, "[String!]!") == (
                None,
                [
                    {
                        "message": "Cannot return null"
                        " for non-nullable field Query.listField.",
                        "locations": [(1, 3)],
                        "path": ["listField", 1],
                    }
                ],
            )
            await sleep(0)
            await sleep(0)
        # both awaitables were settled in the background instead of being orphaned
        assert sorted(awaited) == ["first bad", "third bad"]

    async def does_not_evaluate_discarded_lists_that_can_be_lazy():
        calls: list[str] = []

        class LazyRow:
            def __init__(self, name: str) -> None:
                self.name = name

            def __len__(self) -> int:  # pragma: no cover
                calls.append(f"len {self.name}")
                return 2

            def __iter__(self):
                calls.append(f"iter {self.name}")
                return iter([None, 1])

        rows = [LazyRow("first"), LazyRow("second"), LazyRow("third")]
        result = await _complete(rows, "[[Int!]!]")
        assert result == (
            {"listField": None},
            [
                {
                    "message": "Cannot return null"
                    " for non-nullable field Query.listField.",
                    "locations": [(1, 3)],
                    "path": ["listField", 0, 0],
                }
            ],
        )
        # Only the row that has been completed is evaluated.
        assert calls == ["iter first"]

    async def does_not_pull_from_endless_iterators_after_an_error():
        pulled = 0
        closed: list[str] = []

        def endless(name: str):
            nonlocal pulled
            try:
                while True:
                    pulled += 1
                    if pulled > 10:  # pragma: no cover
                        raise RuntimeError("Unexpected pull")
                    yield None
            finally:
                closed.append(name)

        class Endless:
            def __iter__(self):
                return endless("iterable")

        for list_field in (
            endless("generator"),
            Endless(),
            repeat(None),
            filter(lambda item: item is None, repeat(None)),
        ):
            assert await _complete(list_field, "[Int!]") == (
                {"listField": None},
                [
                    {
                        "message": "Cannot return null"
                        " for non-nullable field Query.listField.",
                        "locations": [(1, 3)],
                        "path": ["listField", 0],
                    }
                ],
            )
        assert pulled == 2
        assert closed == ["generator", "iterable"]

        # The remaining rows and numbers are not pulled either.
        for row in (repeat(1), range(10**15), Endless()):
            assert await _complete([None, row], "[[Int]!]") == (
                {"listField": None},
                _null_row_error(),
            )
        assert pulled == 2


def describe_execute_accepts_async_iterables_as_list_value():
    async def _complete(list_field, as_: str = "[String]"):
        result = execute(
            build_schema(f"type Query {{ listField: {as_} }}"),
            parse("{ listField }"),
            Data(list_field),
        )
        assert is_awaitable(result)
        return await result

    class _IndexData:
        def __init__(self, index: int):
            self.index = index

    async def _complete_object_lists(
        resolve: GraphQLFieldResolver, count=3, non_nullable=False
    ) -> ExecutionResult:
        async def _list_field(
            _obj: Any, _info: GraphQLResolveInfo
        ) -> AsyncGenerator[_IndexData, None]:
            for index in range(count):
                yield _IndexData(index)

        object_wrapper = GraphQLObjectType(
            "ObjectWrapper",
            {"index": GraphQLField(GraphQLNonNull(GraphQLString), resolve=resolve)},
        )
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {
                    "listField": GraphQLField(
                        GraphQLList(
                            GraphQLNonNull(object_wrapper)
                            if non_nullable
                            else object_wrapper
                        ),
                        resolve=_list_field,
                    )
                },
            )
        )
        result = execute(schema, document=parse("{ listField { index } }"))
        assert is_awaitable(result)
        return await result

    async def accepts_an_async_generator_as_a_list_value():
        async def list_field():
            yield "two"
            yield 4
            yield False

        assert await _complete(list_field()) == (
            {"listField": ["two", "4", "false"]},
            None,
        )

    async def accepts_a_custom_async_iterable_as_a_list_value():
        class ListField:
            def __aiter__(self):
                self.last = "hello"
                return self

            async def __anext__(self):
                last = self.last
                if last == "stop":
                    raise StopAsyncIteration
                self.last = "world" if last == "hello" else "stop"
                return last

        assert await _complete(ListField()) == (
            {"listField": ["hello", "world"]},
            None,
        )

    @pytest.mark.filterwarnings("ignore:coroutine .* was never awaited:RuntimeWarning")
    async def can_customize_detection_of_async_iterables():
        class CustomIterable:
            """An object that is both an iterable and an async iterable."""

            stop = False

            def __iter__(self):
                return self

            def __next__(self):
                if self.stop:
                    raise StopIteration
                self.stop = True
                return "hello"

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.stop:
                    raise StopAsyncIteration
                self.stop = True
                return "world"

        assert await _complete(CustomIterable()) == (
            {"listField": ["world"]},
            None,
        )

        async def _complete_custom(
            is_async_iterable: Callable[[Any], TypeGuard[AsyncIterable]] | None = None,
        ):
            return execute(
                build_schema("type Query { listField: [String] }"),
                parse("{ listField }"),
                Data(CustomIterable()),
                is_async_iterable=is_async_iterable,
            )

        def use_async(result: Any) -> TypeGuard[AsyncIterable]:
            return isinstance(result, AsyncIterable)

        result = await _complete_custom(use_async)

        assert is_awaitable(result)
        assert await result == ({"listField": ["world"]}, None)

        def use_sync(result: Any) -> TypeGuard[AsyncIterable]:
            return isinstance(result, AsyncIterable) and not hasattr(result, "__iter__")

        result = await _complete_custom(use_sync)

        assert not is_awaitable(result)
        assert result == ({"listField": ["hello"]}, None)

    async def handles_an_async_generator_that_throws():
        async def list_field():
            yield "two"
            yield 4
            raise RuntimeError("bad")

        assert await _complete(list_field()) == (
            {"listField": None},
            [{"message": "bad", "locations": [(1, 3)], "path": ["listField"]}],
        )

    async def handles_an_async_generator_where_intermediate_value_triggers_an_error():
        async def list_field():
            yield "two"
            yield {}
            yield 4

        assert await _complete(list_field()) == (
            {"listField": ["two", None, "4"]},
            [
                {
                    "message": "String cannot represent value: {}",
                    "locations": [(1, 3)],
                    "path": ["listField", 1],
                }
            ],
        )

    @pytest.mark.filterwarnings("ignore:coroutine .* was never awaited:RuntimeWarning")
    async def handles_errors_from_complete_value_in_async_iterables():
        async def list_field():
            yield "two"
            yield {}

        assert await _complete(list_field()) == (
            {"listField": ["two", None]},
            [
                {
                    "message": "String cannot represent value: {}",
                    "locations": [(1, 3)],
                    "path": ["listField", 1],
                }
            ],
        )

    async def handles_async_functions_from_complete_value_in_async_iterables():
        async def resolve(data: _IndexData, _info: GraphQLResolveInfo) -> int:
            return data.index

        assert await _complete_object_lists(resolve) == (
            {"listField": [{"index": "0"}, {"index": "1"}, {"index": "2"}]},
            None,
        )

    async def handles_single_async_functions_from_complete_value_in_async_iterables():
        async def resolve(data: _IndexData, _info: GraphQLResolveInfo) -> int:
            return data.index

        assert await _complete_object_lists(resolve, 1) == (
            {"listField": [{"index": "0"}]},
            None,
        )

    async def handles_async_errors_from_complete_value_in_async_iterables():
        async def resolve(data: _IndexData, _info: GraphQLResolveInfo) -> int:
            index = data.index
            if index == 2:
                raise RuntimeError("bad")
            return index

        assert await _complete_object_lists(resolve) == (
            {"listField": [{"index": "0"}, {"index": "1"}, None]},
            [
                {
                    "message": "bad",
                    "locations": [(1, 15)],
                    "path": ["listField", 2, "index"],
                }
            ],
        )

    async def handles_mixture_of_sync_and_async_errors_in_async_iterables():
        awaited: list[str] = []

        async def reject(message: str) -> int:
            awaited.append(message)
            raise RuntimeError(message)

        def resolve(data: _IndexData, _info: GraphQLResolveInfo) -> Any:
            if data.index == 0:
                return reject("bad")
            raise RuntimeError("also bad")

        assert await _complete_object_lists(resolve, non_nullable=True) == (
            {"listField": None},
            [
                {
                    "message": "also bad",
                    "locations": [(1, 15)],
                    "path": ["listField", 1, "index"],
                }
            ],
        )
        # the earlier pending awaitable was settled in the background
        # instead of being orphaned
        await sleep(0)
        await sleep(0)
        assert awaited == ["bad"]

    def describe_failing_items():
        def _errors(message: str, index: int = 0) -> list[dict[str, Any]]:
            return [
                {
                    "message": message,
                    "locations": [(1, 3)],
                    "path": ["listField", index],
                }
            ]

        async def closes_the_list_when_a_non_null_item_fails_during_the_next_pull():
            class ListField:
                pulls = closed = 0

                def __aiter__(self):
                    return self

                async def __anext__(self):
                    self.pulls += 1
                    if self.pulls == 1:
                        return item()
                    second_pull.set()
                    return await Event().wait()

                async def aclose(self):
                    self.closed += 1

            async def item():
                await second_pull.wait()
                raise RuntimeError("item failed")

            second_pull = Event()
            list_field = ListField()
            with no_leftovers():
                result = await wait_for(_complete(list_field, "[String!]"), 1)
            assert result == ({"listField": None}, _errors("item failed"))
            assert result.errors
            assert isinstance(result.errors[0].original_error, RuntimeError)
            assert (list_field.pulls, list_field.closed) == (2, 1)

        async def closes_a_generator_when_an_item_fails_during_the_next_pull():
            closed: list[str] = []

            async def list_field():
                try:
                    yield item()
                    second_pull.set()
                    await Event().wait()
                finally:
                    closed.append("closed")

            async def item():
                await second_pull.wait()
                raise RuntimeError("item failed")

            second_pull = Event()
            with no_leftovers():
                result = await wait_for(_complete(list_field(), "[String!]"), 1)
            assert result == ({"listField": None}, _errors("item failed"))
            assert closed == ["closed"]

        async def reports_the_first_of_two_failing_items():
            async def list_field():
                yield item(1)
                yield item(0)
                second_pull.set()
                await Event().wait()

            async def item(ticks):
                await second_pull.wait()
                for _ in range(ticks):
                    await sleep(0)
                raise RuntimeError(f"failed after {ticks}")

            second_pull = Event()
            with no_leftovers():
                result = await wait_for(_complete(list_field(), "[String!]"), 1)
            assert result == ({"listField": None}, _errors("failed after 0", 1))

        async def observes_items_failing_at_the_same_time():
            async def list_field():
                yield item(0)
                yield item(1)
                second_pull.set()
                await Event().wait()

            async def item(index):
                await second_pull.wait()
                raise RuntimeError(f"failed {index}")

            second_pull = Event()
            with no_leftovers():
                result = await wait_for(_complete(list_field(), "[String!]"), 1)
            assert result == ({"listField": None}, _errors("failed 0"))

        async def cancels_other_items_when_an_item_fails_after_the_last_pull():
            events: list[str] = []

            async def list_field():
                yield pending()
                yield failing()

            async def pending():
                try:
                    await Event().wait()
                finally:
                    events.append("cancelled")

            async def failing():
                await sleep(0)
                raise RuntimeError("item failed")

            with no_leftovers():
                result = await wait_for(_complete(list_field(), "[String!]"), 1)
                assert events == ["cancelled"]
            assert result == ({"listField": None}, _errors("item failed", 1))

        async def raises_when_an_item_is_cancelled():
            async def list_field():
                yield item

            item = get_running_loop().create_future()
            get_running_loop().call_soon(item.cancel)
            with no_leftovers(), pytest.raises(CancelledError):
                await wait_for(_complete(list_field(), "[String!]"), 1)

        @pytest.mark.parametrize("other_item", ["pending", "failing"])
        async def does_not_wait_for_other_items_when_the_source_ends_on_cancel(
            other_item,
        ):
            async def list_field():
                try:
                    yield failing()
                    yield other()
                    second_pull.set()
                    await Event().wait()
                except CancelledError:
                    return

            async def failing():
                await second_pull.wait()
                raise RuntimeError("item failed")

            async def other():
                await (Event().wait() if other_item == "pending" else sleep(0.001))
                raise RuntimeError("other failed")  # pragma: no cover

            second_pull = Event()
            with no_leftovers():
                result = await wait_for(_complete(list_field(), "[String!]"), 1)
            assert result == ({"listField": None}, _errors("item failed"))

        async def closes_the_source_when_cancelled_while_items_are_cleaned_up():
            class ListField:
                pulls = closed = 0

                def __aiter__(self):
                    return self

                async def __anext__(self):
                    self.pulls += 1
                    if self.pulls == 1:
                        return item()
                    await started.wait()
                    raise RuntimeError("source failed")

                async def aclose(self):
                    self.closed += 1

            async def item():
                started.set()
                try:
                    await Event().wait()
                finally:
                    cleaning_up.set()
                    await release.wait()

            started, cleaning_up, release = Event(), Event(), Event()
            list_field = ListField()
            with no_leftovers():
                task = ensure_future(_complete(list_field, "[String]"))
                await wait_for(cleaning_up.wait(), 1)
                task.cancel()
                with pytest.raises(CancelledError):
                    await wait_for(task, 1)
                release.set()  # the cleanup of the item has not been interrupted
                await sleep(0)
                await sleep(0)
            assert (list_field.pulls, list_field.closed) == (2, 1)

        async def completes_items_during_the_next_pull():
            async def list_field():
                yield item()
                await completed.wait()
                await sleep(0)
                yield "last"

            async def item():
                completed.set()
                return "first"

            completed = Event()
            with no_leftovers():
                result = await wait_for(_complete(list_field(), "[String!]"), 1)
            assert result == ({"listField": ["first", "last"]}, None)

        @pytest.mark.parametrize("item_state", ["pending", "completed"])
        async def stops_waiting_for_items_when_the_executor_is_aborted(item_state):
            async def list_field():
                yield item()

            async def item():
                if item_state == "completed":
                    # abort when the item is completed, but not yet the list
                    task = current_task()
                    assert task is not None
                    task.add_done_callback(lambda _task: executor.abort())
                    await sleep(0)
                    return "item"
                get_running_loop().call_later(0.001, executor.abort)
                get_running_loop().call_later(0.001, executor.abort)
                return await Event().wait()

            executor: Any = Executor.build(
                build_schema("type Query { listField: [String] }"),
                parse("{ listField }"),
                {"listField": list_field()},
            )
            with no_leftovers():
                result = await wait_for(executor.execute_operation(), 1)
            assert result == (
                {"listField": None},
                [
                    {
                        "message": "Aborted!",
                        "locations": [(1, 3)],
                        "path": ["listField"],
                    }
                ],
            )

        @pytest.mark.skipif(
            sys.version_info < (3, 12), reason="needs an eager task factory"
        )
        @pytest.mark.parametrize("outcome", ["value", "failure", "cancellation"])
        async def handles_items_completed_by_an_eager_task_factory(outcome):
            async def list_field():
                yield item(None)
                yield item(outcome)
                yield "last"

            async def item(outcome):
                if outcome == "failure":
                    raise RuntimeError("item failed")
                if outcome == "cancellation":
                    raise CancelledError
                return "done"

            loop = get_running_loop()
            loop.set_task_factory(getattr(asyncio, "eager_task_factory"))  # noqa: B009
            try:
                with no_leftovers():
                    task = ensure_future(_complete(list_field(), "[String!]"))
                    if outcome == "cancellation":
                        with pytest.raises(CancelledError):
                            await wait_for(task, 1)
                        return
                    result = await wait_for(task, 1)
            finally:
                loop.set_task_factory(None)
            assert result == (
                ({"listField": ["done", "done", "last"]}, None)
                if outcome == "value"
                else ({"listField": None}, _errors("item failed", 1))
            )

    async def handles_nulls_yielded_by_async_generator():
        async def list_field():
            yield 1
            yield None
            yield 2

        data = {"listField": [1, None, 2]}
        message = "Cannot return null for non-nullable field Query.listField."
        errors = [{"message": message, "locations": [(1, 3)], "path": ["listField", 1]}]

        assert await _complete(list_field(), "[Int]") == (data, None)
        assert await _complete(list_field(), "[Int]!") == (data, None)
        assert await _complete(list_field(), "[Int!]") == ({"listField": None}, errors)
        assert await _complete(list_field(), "[Int!]!") == (None, errors)

    async def calls_aclose_when_non_null_list_item_errors():
        values = (1, None, 2)

        class ListField:
            def __init__(self) -> None:
                self.index = 0
                self.closed = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                value = values[self.index]
                self.index += 1
                return value

            async def aclose(self) -> None:
                self.closed = True

        list_field = ListField()
        errors = [
            {
                "message": "Cannot return null for non-nullable field Query.listField.",
                "locations": [(1, 3)],
                "path": ["listField", 1],
            }
        ]

        assert await _complete(list_field, "[Int!]") == ({"listField": None}, errors)
        assert list_field.closed


def describe_execute_handles_nested_awaitables_in_lists():
    async def completes_awaitable_items_with_awaitable_fields():
        async def name(_info):
            return "Luke"

        async def item():
            return {"name": name}

        result = execute(
            build_schema("type Query { items: [Item] } type Item { name: String }"),
            parse("{ items { name } }"),
            {"items": [item(), {"name": "Han"}, item()]},
        )
        assert isinstance(result, Awaitable)
        assert await result == (
            {"items": [{"name": "Luke"}, {"name": "Han"}, {"name": "Luke"}]},
            None,
        )


def describe_execute_handles_list_nullability():
    async def _complete(list_field: Any, as_type: str) -> ExecutionResult:
        schema = build_schema(f"type Query {{ listField: {as_type} }}")
        document = parse("{ listField }")

        def execute_query(list_value: Any) -> Any:
            return execute(schema, document, Data(list_value))

        result = execute_query(list_field)
        assert isinstance(result, ExecutionResult)
        assert await execute_query(get_async(list_field)) == result
        if isinstance(list_field, list):
            assert await execute_query(list(map(get_async, list_field))) == result
            assert await execute_query(get_async(list_field)) == result

        return result

    async def contains_values():
        list_field = [1, 2]
        assert await _complete(list_field, "[Int]") == ({"listField": [1, 2]}, None)
        assert await _complete(list_field, "[Int]!") == ({"listField": [1, 2]}, None)
        assert await _complete(list_field, "[Int!]") == ({"listField": [1, 2]}, None)
        assert await _complete(list_field, "[Int!]!") == ({"listField": [1, 2]}, None)

    async def contains_null():
        list_field = [1, None, 2]
        errors = [
            {
                "message": "Cannot return null for non-nullable field Query.listField.",
                "locations": [(1, 3)],
                "path": ["listField", 1],
            }
        ]
        assert await _complete(list_field, "[Int]") == (
            {"listField": [1, None, 2]},
            None,
        )
        assert await _complete(list_field, "[Int]!") == (
            {"listField": [1, None, 2]},
            None,
        )
        assert await _complete(list_field, "[Int!]") == ({"listField": None}, errors)
        assert await _complete(list_field, "[Int!]!") == (None, errors)

    async def returns_null():
        list_field = None
        errors = [
            {
                "message": "Cannot return null for non-nullable field Query.listField.",
                "locations": [(1, 3)],
                "path": ["listField"],
            }
        ]
        assert await _complete(list_field, "[Int]") == ({"listField": None}, None)
        assert await _complete(list_field, "[Int]!") == (None, errors)
        assert await _complete(list_field, "[Int!]") == ({"listField": None}, None)
        assert await _complete(list_field, "[Int!]!") == (None, errors)

    async def contains_error():
        list_field = [1, RuntimeError("bad"), 2]
        errors = [
            {
                "message": "bad",
                "locations": [(1, 3)],
                "path": ["listField", 1],
            }
        ]
        assert await _complete(list_field, "[Int]") == (
            {"listField": [1, None, 2]},
            errors,
        )
        assert await _complete(list_field, "[Int]!") == (
            {"listField": [1, None, 2]},
            errors,
        )
        assert await _complete(list_field, "[Int!]") == (
            {"listField": None},
            errors,
        )
        assert await _complete(list_field, "[Int!]!") == (
            None,
            errors,
        )

    async def results_in_errors():
        list_field = RuntimeError("bad")
        errors = [
            {
                "message": "bad",
                "locations": [(1, 3)],
                "path": ["listField"],
            }
        ]
        assert await _complete(list_field, "[Int]") == (
            {"listField": None},
            errors,
        )
        assert await _complete(list_field, "[Int]!") == (
            None,
            errors,
        )
        assert await _complete(list_field, "[Int!]") == (
            {"listField": None},
            errors,
        )
        assert await _complete(list_field, "[Int!]!") == (
            None,
            errors,
        )
