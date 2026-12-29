from asyncio import new_event_loop, sleep
from collections import deque
from typing import cast, Any, Awaitable, List

from pytest import mark

from graphql.execution import execute, execute_sync, ExecutionResult
from graphql.language import parse
from graphql.pyutils import is_awaitable
from graphql.utilities import build_schema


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

    @mark.filterwarnings("ignore:.* was never awaited:RuntimeWarning")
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


def describe_execute_discarded_list_items():
    def _execute(list_field: Any, as_type: str = "[Int!]"):
        return execute(
            build_schema(f"type Query {{ listField: {as_type} }}"),
            parse("{ listField }"),
            {"listField": list_field},
        )

    def _expect_list_item_error(list_field: Any, index: int, as_type: str = "[Int!]"):
        result = _execute(list_field, as_type)
        assert not is_awaitable(result)
        assert result == (
            {"listField": None},
            [
                {
                    "message": "Cannot return null"
                    " for non-nullable field Query.listField.",
                    "locations": [(1, 3)],
                    "path": ["listField", index],
                }
            ],
        )

    async def _settle():
        for _ in range(5):
            await sleep(0)

    class Observer:
        """A factory for failing coroutines that records which have been run."""

        def __init__(self) -> None:
            self.observed: List[str] = []

        async def item(self, name: str) -> int:
            self.observed.append(name)
            raise RuntimeError(f"Item {name} failed")

    class ListField:
        """An iterator that yields the given values and then fails."""

        def __init__(self, *values: Any, close_error: bool = False) -> None:
            self.values = iter(values)
            self.close_error = close_error
            self.calls: List[str] = []

        def __iter__(self):
            return self

        def __next__(self):
            self.calls.append("next")
            for value in self.values:
                return value
            raise RuntimeError("Cannot read")

        def close(self):
            self.calls.append("close")
            if self.close_error:
                raise RuntimeError("Cannot close")

    class UnclosableListField:
        def __iter__(self):
            return self

        def __next__(self):
            raise RuntimeError("Cannot read")

    @mark.asyncio
    async def observes_a_pending_item_when_the_next_pull_throws():
        observer = Observer()

        def items():
            yield observer.item("a")
            raise RuntimeError("Cannot read")

        result = _execute(items())
        assert not is_awaitable(result)
        assert result == (
            {"listField": None},
            [{"message": "Cannot read", "locations": [(1, 3)], "path": ["listField"]}],
        )
        await _settle()
        assert observer.observed == ["a"]

    @mark.asyncio
    @mark.parametrize("make_list", [list, tuple, deque, dict.fromkeys])
    async def observes_remaining_items_after_a_non_null_item_fails(make_list):
        observer = Observer()
        items = make_list([observer.item("a"), None, observer.item("b"), 1])
        if isinstance(items, dict):
            items = items.keys()
        _expect_list_item_error(items, 1)
        await _settle()
        assert observer.observed == ["a", "b"]

    def closes_a_generator_after_a_non_null_item_fails():
        calls: List[str] = []

        def items():
            try:
                while True:
                    calls.append("next")
                    yield None
            finally:
                calls.append("finally")

        _expect_list_item_error(items(), 0)
        assert calls == ["next", "finally"]

    def does_not_read_ranges_to_the_end():
        huge = range(10**15)
        _expect_list_item_error([None, huge], 0, "[[Int]!]")
        result = execute_sync(
            build_schema("enum Color { RED } type Query { listField: [Color!] }"),
            parse("{ listField }"),
            {"listField": huge},
        )
        assert result == (
            {"listField": None},
            [
                {
                    "message": "Enum 'Color' cannot represent value: 0",
                    "locations": [(1, 3)],
                    "path": ["listField", 0],
                }
            ],
        )

    def closes_an_iterator_after_a_non_null_item_fails():
        list_field = ListField(None, 1, close_error=True)
        _expect_list_item_error(list_field, 0)
        assert list_field.calls == ["next", "close"]

    def closes_a_list_after_a_failed_pull_and_preserves_the_original_error():
        list_field = ListField(close_error=True)
        assert _execute(list_field) == (
            {"listField": None},
            [{"message": "Cannot read", "locations": [(1, 3)], "path": ["listField"]}],
        )
        assert list_field.calls == ["next", "close"]

    def handles_a_failed_pull_from_an_iterator_that_cannot_be_closed():
        result = _execute(UnclosableListField())
        assert isinstance(result, ExecutionResult)
        assert result.errors == [
            {"message": "Cannot read", "locations": [(1, 3)], "path": ["listField"]}
        ]

    def closes_the_iterator_of_a_collection_when_draining_it_fails():
        class Collection(list):
            def __iter__(self):
                return iterator

        iterator = ListField(None, close_error=True)
        _expect_list_item_error(Collection(), 0)
        assert iterator.calls == ["next", "next", "close"]

    @mark.asyncio
    async def continues_past_a_discarded_list_that_cannot_create_an_iterator():
        observer = Observer()

        class InvalidList(list):
            def __iter__(self):
                raise RuntimeError("Cannot create iterator")

        _expect_list_item_error(
            [None, InvalidList(), [observer.item("a")]], 0, "[[Int]!]"
        )
        await _settle()
        assert observer.observed == ["a"]

    @mark.asyncio
    async def observes_items_inside_discarded_lists_and_awaited_lists():
        observer = Observer()

        def nested_items():  # pragma: no cover
            observer.observed.append("generator")
            yield 1

        async def awaited(items):
            return items

        async def failing_row():
            raise RuntimeError("Cannot get row")

        _expect_list_item_error(
            [
                None,
                [1, observer.item("list")],
                awaited({observer.item("set")}),
                awaited(nested_items()),
                failing_row(),
                "no list",
                1,
            ],
            0,
            "[[Int]!]",
        )
        await _settle()
        assert observer.observed == ["list", "set"]

    def does_not_evaluate_lazy_iterables():
        calls: List[str] = []

        class LazyRow:
            def __init__(self, *items):
                self.items = items

            def __len__(self):  # pragma: no cover
                calls.append("len")
                return len(self.items)

            def __iter__(self):
                calls.append("iter")
                for item in self.items:  # pragma: no branch
                    calls.append("next")
                    yield item

        class LazyAsyncRow:
            def __aiter__(self):
                calls.append("aiter")  # pragma: no cover
                return self  # pragma: no cover

        rows = [None, LazyRow(1), LazyAsyncRow()]
        _expect_list_item_error(rows, 0, "[[Int]!]")
        assert calls == []
        # the iteration of the failed list itself has already been started
        _expect_list_item_error(LazyRow(None, 1), 0)
        assert calls == ["iter", "next"]

    def does_not_read_lazy_sequences_to_the_end():
        indices: List[int] = []

        class LazySequence:
            def __getitem__(self, index):
                indices.append(index)
                return None

        _expect_list_item_error(iter(LazySequence()), 0)
        assert indices == [0]

    def closes_discarded_nested_iterators_without_pulling_from_them():
        nested = ListField(1)
        rows = [None, nested, UnclosableListField(), iter([1])]
        _expect_list_item_error(rows, 0, "[[Int]!]")
        assert nested.calls == ["close"]

    @mark.asyncio
    async def closes_discarded_async_iterables_without_pulling_from_them():
        calls: List[str] = []

        class AsyncRow:
            def __aiter__(self):
                return self  # pragma: no cover

            async def __anext__(self):  # pragma: no cover
                calls.append("anext")
                raise StopAsyncIteration

        class ClosableAsyncRow(AsyncRow):
            async def aclose(self):
                calls.append("aclose")

        rows = [None, AsyncRow(), ClosableAsyncRow()]
        _expect_list_item_error(rows, 0, "[[Int]!]")
        await _settle()
        assert calls == ["aclose"]

    @mark.asyncio
    async def observes_pending_items_when_an_async_iterable_fails():
        observer = Observer()

        async def items():
            yield observer.item("a")
            raise RuntimeError("Cannot read")

        result = _execute(items())
        assert is_awaitable(result)
        assert await cast(Awaitable[Any], result) == (
            {"listField": None},
            [{"message": "Cannot read", "locations": [(1, 3)], "path": ["listField"]}],
        )
        await _settle()
        assert observer.observed == ["a"]

    @mark.asyncio
    @mark.parametrize("nested", [False, True])
    async def keeps_the_item_error_when_a_discarded_item_cannot_be_scheduled(nested):
        class InvalidAwaitable:
            __await__ = None

        observer = Observer()
        loop = new_event_loop()
        try:
            items = [
                None,
                InvalidAwaitable(),
                loop.create_future(),
                observer.item("a"),
            ]
            if nested:

                async def row():
                    return items

                _expect_list_item_error([None, row()], 0, "[[Int]!]")
            else:
                _expect_list_item_error(items, 0)
            await _settle()
        finally:
            loop.close()
        assert observer.observed == ["a"]

    def disposes_of_discarded_items_without_a_running_event_loop():
        class AwaitableItem:
            def __await__(self):  # pragma: no cover
                raise RuntimeError("Must not be awaited")

        observer = Observer()
        _expect_list_item_error([None, observer.item("a"), AwaitableItem()], 0)
        assert observer.observed == []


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

    @mark.asyncio
    async def contains_values():
        list_field = [1, 2]
        assert await _complete(list_field, "[Int]") == ({"listField": [1, 2]}, None)
        assert await _complete(list_field, "[Int]!") == ({"listField": [1, 2]}, None)
        assert await _complete(list_field, "[Int!]") == ({"listField": [1, 2]}, None)
        assert await _complete(list_field, "[Int!]!") == ({"listField": [1, 2]}, None)

    @mark.asyncio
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

    @mark.asyncio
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

    @mark.asyncio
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

    @mark.asyncio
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


def describe_experimental_execute_accepts_async_iterables_as_list_value():
    async def _complete(list_field):
        result = execute(
            build_schema("type Query { listField: [String] }"),
            parse("{ listField }"),
            Data(list_field),
        )
        assert is_awaitable(result)
        result = cast(Awaitable, result)
        return await result

    @mark.asyncio
    async def accepts_an_async_generator_as_a_list_value():
        async def list_field():
            yield "one"
            yield 2
            yield True

        assert await _complete(list_field()) == (
            {"listField": ["one", "2", "true"]},
            None,
        )

    @mark.asyncio
    async def accepts_an_async_generator_yielding_awaitables_as_a_list_value():
        async def item(value):
            return value

        async def list_field():
            yield item("one")
            yield 2
            yield item(None)

        assert await _complete(list_field()) == (
            {"listField": ["one", "2", None]},
            None,
        )

    @mark.asyncio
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
