from __future__ import annotations

from asyncio import (
    CancelledError,
    Event,
    Future,
    Lock,
    all_tasks,
    ensure_future,
    gather,
    get_running_loop,
    run,
    sleep,
    wait_for,
)
from collections.abc import Awaitable
from contextlib import suppress
from inspect import CORO_CLOSED, getcoroutinestate
from itertools import product
from typing import Any, NamedTuple

import pytest

from graphql import build_schema, graphql_sync
from graphql.error import GraphQLError
from graphql.execution import (
    AbortedGraphQLExecutionError,
    ExecutionHooks,
    ExecutionResult,
    ExperimentalIncrementalExecutionResults,
    IncrementalStreamResult,
    execute,
    execute_sync,
    experimental_execute_incrementally,
)
from graphql.execution.incremental import ItemStream, StreamItemQueue
from graphql.language import DocumentNode, parse
from graphql.pyutils import AbortController, AbortError, Path
from graphql.type import (
    GraphQLField,
    GraphQLID,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
    assert_interface_type,
    assert_object_type,
)

from ...fixtures import cleanup as cleanup_garbage
from ...fixtures import no_leftovers

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.filterwarnings("ignore:coroutine .* was never awaited:RuntimeWarning"),
    pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning"),
]

friend_type = GraphQLObjectType(
    "Friend",
    {
        "id": GraphQLField(GraphQLID),
        "name": GraphQLField(GraphQLString),
        "nonNullName": GraphQLField(GraphQLNonNull(GraphQLString)),
    },
)


class Friend(NamedTuple):
    id: int
    name: str


friends = [Friend(1, "Luke"), Friend(2, "Han"), Friend(3, "Leia")]

query = GraphQLObjectType(
    "Query",
    {
        "scalarList": GraphQLField(GraphQLList(GraphQLString)),
        "scalarListList": GraphQLField(GraphQLList(GraphQLList(GraphQLString))),
        "friendList": GraphQLField(GraphQLList(friend_type)),
        "nonNullFriendList": GraphQLField(GraphQLList(GraphQLNonNull(friend_type))),
        "nestedObject": GraphQLField(
            GraphQLObjectType(
                "NestedObject",
                {
                    "scalarField": GraphQLField(GraphQLString),
                    "nonNullScalarField": GraphQLField(GraphQLNonNull(GraphQLString)),
                    "nestedFriendList": GraphQLField(GraphQLList(friend_type)),
                    "deeperNestedObject": GraphQLField(
                        GraphQLObjectType(
                            "DeeperNestedObject",
                            {
                                "nonNullScalarField": GraphQLField(
                                    GraphQLNonNull(GraphQLString)
                                ),
                                "deeperNestedFriendList": GraphQLField(
                                    GraphQLList(friend_type)
                                ),
                            },
                        )
                    ),
                },
            )
        ),
    },
)

schema = GraphQLSchema(query)


async def complete(
    document: DocumentNode, root_value: Any = None, enable_early_execution: bool = False
) -> Any:
    result = experimental_execute_incrementally(
        schema, document, root_value, enable_early_execution=enable_early_execution
    )
    if isinstance(result, Awaitable):
        result = await result

    if isinstance(result, ExperimentalIncrementalExecutionResults):
        return [result.initial_result.formatted] + [
            patch.formatted async for patch in result.subsequent_results
        ]

    assert isinstance(result, ExecutionResult)
    return result.formatted


async def complete_async(
    document: DocumentNode, num_calls: int, root_value: Any = None
) -> Any:
    result = experimental_execute_incrementally(schema, document, root_value)
    assert isinstance(result, Awaitable)
    result = await result
    assert isinstance(result, ExperimentalIncrementalExecutionResults)

    class IteratorResult:
        """Iterator result with formatted output."""

        def __init__(self, value=None):
            self.value = value

        @property
        def formatted(self):
            if self.value is None:
                return {"done": True, "value": None}
            return {"done": False, "value": self.value.formatted}

    lock = Lock()
    iterator = result.subsequent_results

    async def locked_next():
        """Get next value with lock for concurrent access."""
        async with lock:
            try:
                next_value = await anext(iterator)
            except StopAsyncIteration:
                return None
        return next_value

    next_results = [locked_next() for _i in range(num_calls)]

    results = [result.initial_result]
    results.extend(await gather(*next_results))

    return [IteratorResult(result).formatted for result in results]


def modified_args(args: dict[str, Any], **modifications: Any) -> dict[str, Any]:
    return args | modifications


def must_not_be_called(*_args, **_kwargs):
    pytest.fail("Should not be called")  # pragma: no cover


class NestedStreams:
    """Items with a nested stream, counting how many of these are opened and closed."""

    schema = build_schema(
        """
        type Item { id: Int slow: Int live: [Int] }
        type Query { items: [Item] item: Item slow: Int }
        """
    )

    def __init__(self, rows: int = 1, close_ticks: int = 0) -> None:
        self.rows = rows
        self.close_ticks = close_ticks
        self.opened = self.closed = 0
        self.tasks_before = all_tasks()

    async def live(self, _info):
        self.opened += 1
        try:
            for row in range(self.rows):
                yield row
            await Event().wait()
        finally:
            for _ in range(self.close_ticks):
                await sleep(0)
            self.closed += 1

    async def slow(self, _info):
        await Event().wait()

    def item(self, slow: bool = False) -> dict[str, Any]:
        return {"slow": self.slow if slow else 1, "live": self.live}

    async def execute(
        self, source: str, root_value: Any, early_execution: bool = True
    ) -> Any:
        result = experimental_execute_incrementally(
            self.schema,
            parse(source),
            root_value,
            enable_early_execution=early_execution,
        )
        if isinstance(result, Awaitable):
            result = await wait_for(result, 1)
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        return result.subsequent_results

    async def check_all_closed(self, opened: int | None = None) -> None:
        for _ in range(20 + self.close_ticks):
            await sleep(0)
        if opened is not None:
            assert self.opened == opened
        assert self.opened - self.closed == 0
        assert all_tasks() == self.tasks_before
        cleanup_garbage()  # cancelled items can leave unawaited coroutines behind


async def cancel_stream_during_pull(
    late_outcome: Any, hooks: ExecutionHooks | None = None
) -> None:
    """Close the response stream while an item is pulled that is then yielded late"""
    started = Event()

    class Source:
        def __aiter__(self):
            return self

        async def __anext__(self):
            started.set()
            try:
                await Event().wait()
            except CancelledError:
                if isinstance(late_outcome, Exception):
                    raise late_outcome from None
                return late_outcome

    result = experimental_execute_incrementally(
        schema,
        parse("{ scalarList @stream }"),
        {"scalarList": Source()},
        enable_early_execution=True,
        hooks=hooks,
    )
    assert isinstance(result, Awaitable)
    result = await wait_for(result, 1)
    assert isinstance(result, ExperimentalIncrementalExecutionResults)
    await wait_for(started.wait(), 1)
    await wait_for(result.subsequent_results.aclose(), 1)


def describe_execute_stream_directive():
    """Execute: stream directive"""

    def can_format_and_print_incremental_stream_result():
        """Can format and print an IncrementalStreamResult"""
        result = IncrementalStreamResult(items=["hello", "world"], id="foo")
        assert result.formatted == {"items": ["hello", "world"], "id": "foo"}
        assert (
            str(result) == "IncrementalStreamResult(items=['hello', 'world'], id='foo')"
        )

        result = IncrementalStreamResult(
            items=["hello", "world"],
            id="foo",
            sub_path=["bar", 1],
            errors=[GraphQLError("oops")],
            extensions={"baz": 2},
        )
        assert result.formatted == {
            "items": ["hello", "world"],
            "id": "foo",
            "subPath": ["bar", 1],
            "errors": [{"message": "oops"}],
            "extensions": {"baz": 2},
        }
        assert (
            str(result) == "IncrementalStreamResult(items=['hello', 'world'],"
            " id='foo', sub_path=['bar', 1], errors=[GraphQLError('oops')],"
            " extensions={'baz': 2})"
        )

    def can_compare_incremental_stream_result():
        """Can compare an IncrementalStreamResult"""
        args: dict[str, Any] = {
            "items": ["hello", "world"],
            "id": "foo",
            "sub_path": ["bar", 1],
            "errors": [GraphQLError("oops")],
            "extensions": {"baz": 2},
        }
        result = IncrementalStreamResult(**args)
        assert result == IncrementalStreamResult(**args)
        assert result != IncrementalStreamResult(
            **modified_args(args, items=["hello", "foo"])
        )
        assert result != IncrementalStreamResult(**modified_args(args, id="bar"))
        assert result != IncrementalStreamResult(
            **modified_args(args, sub_path=["bar", 2])
        )
        assert result != IncrementalStreamResult(**modified_args(args, errors=[]))
        assert result != IncrementalStreamResult(
            **modified_args(args, extensions={"baz": 1})
        )
        assert result == tuple(args.values())
        assert result == tuple(args.values())[:4]
        assert result == tuple(args.values())[:3]
        assert result == tuple(args.values())[:2]
        assert result != tuple(args.values())[:1]
        assert result != (["hello", "world"], "bar")
        args["subPath"] = args.pop("sub_path")
        assert result == args
        assert result != {**args, "items": ["hello", "foo"]}
        assert result != {**args, "id": "bar"}
        assert result != {**args, "subPath": ["bar", 2]}
        assert result != {**args, "errors": []}
        assert result != {**args, "extensions": {"baz": 1}}

    def can_hash_incremental_stream_result():
        """Can hash an IncrementalStreamResult"""
        args: dict[str, Any] = {
            "items": ["hello", "world"],
            "id": "foo",
            "sub_path": ["bar", 1],
            "errors": [GraphQLError("oops")],
            "extensions": {"baz": 2},
        }
        result = IncrementalStreamResult(**args)
        assert hash(result) == hash(IncrementalStreamResult(**args))
        assert hash(result) != hash(
            IncrementalStreamResult(**modified_args(args, items=["hello", "foo"]))
        )
        assert hash(result) != hash(
            IncrementalStreamResult(**modified_args(args, id="bar"))
        )
        assert hash(result) != hash(
            IncrementalStreamResult(**modified_args(args, sub_path=["bar", 2]))
        )
        assert hash(result) != hash(
            IncrementalStreamResult(**modified_args(args, errors=[]))
        )
        assert hash(result) != hash(
            IncrementalStreamResult(**modified_args(args, extensions={"baz": 1}))
        )

    def can_print_item_stream():
        """Can print an ItemStream"""
        path = Path(None, "bar", "Bar")
        queue = StreamItemQueue(None)  # type: ignore[arg-type]
        stream = ItemStream(path, None, queue, 0)
        assert str(stream) == "ItemStream(path=['bar'])"
        stream = ItemStream(path, "foo", queue, 0)
        assert str(stream) == "ItemStream(path=['bar'], label='foo')"

    @pytest.mark.parametrize("early_execution", [False, True])
    async def can_stream_a_list_field(early_execution):
        """Can stream a list field"""
        document = parse("{ scalarList @stream(initialCount: 1) }")
        result = await complete(
            document,
            {"scalarList": ["apple", "banana", "coconut"]},
            enable_early_execution=early_execution,
        )
        assert result == [
            {
                "data": {"scalarList": ["apple"]},
                "pending": [{"id": "0", "path": ["scalarList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"items": ["banana", "coconut"], "id": "0"},
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def does_not_call_return_on_an_exhausted_sync_iterator():
        """Does not call ``return`` on an exhausted sync iterator

        The JavaScript version asserts that return() is not called on the
        exhausted iterator; Python iterators have no equivalent method in the
        iteration protocol, but an analogous close() method must likewise not
        be called by the implementation.
        """
        document = parse("{ scalarList @stream(initialCount: 1) }")

        values = ["apple", "banana", "coconut"]

        class Source:
            def __init__(self):
                self.index = 0
                self.close_calls = 0

            def __iter__(self):
                return self

            def __next__(self):
                try:
                    value = values[self.index]
                except IndexError:
                    raise StopIteration from None
                finally:
                    self.index += 1
                return value

            def close(self):
                self.close_calls += 1  # pragma: no cover

        source = Source()

        result = await complete(document, {"scalarList": source})
        assert result == [
            {
                "data": {"scalarList": ["apple"]},
                "pending": [{"id": "0", "path": ["scalarList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"items": ["banana", "coconut"], "id": "0"},
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]
        assert source.close_calls == 0
        assert source.index == 4

    async def can_use_default_value_of_initial_count():
        """Can use default value of initialCount"""
        document = parse("{ scalarList @stream }")
        result = await complete(
            document, {"scalarList": ["apple", "banana", "coconut"]}
        )
        assert result == [
            {
                "data": {"scalarList": []},
                "pending": [{"id": "0", "path": ["scalarList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"items": ["apple", "banana", "coconut"], "id": "0"},
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def negative_values_of_initial_count_throw_field_errors():
        """Negative values of initialCount throw field errors"""
        document = parse("{ scalarList @stream(initialCount: -2) }")
        result = await complete(
            document, {"scalarList": ["apple", "banana", "coconut"]}
        )
        assert result == {
            "data": {"scalarList": None},
            "errors": [
                {
                    "message": "initialCount must be a positive integer",
                    "locations": [{"line": 1, "column": 3}],
                    "path": ["scalarList"],
                }
            ],
        }

    async def non_integer_values_of_initial_count_throw_field_errors():
        """Non-integer values of initialCount throw field errors"""
        document = parse("{ scalarList @stream(initialCount: 1.5) }")
        result = await complete(document, {"scalarList": ["apple", "half of a banana"]})
        assert result == {
            "data": {"scalarList": None},
            "errors": [
                {
                    "message": "Argument 'initialCount' has invalid value:"
                    " Int cannot represent non-integer value: 1.5",
                    "locations": [{"line": 1, "column": 36}],
                    "path": ["scalarList"],
                }
            ],
        }

    async def uses_fragment_variables_in_the_stream_directive_and_its_items():
        document = parse(
            """
            query { ...F(count: 1, upper: true) }

            fragment F($count: Int!, $upper: Boolean!) on Query {
              items @stream(initialCount: $count) { name(upper: $upper) }
            }
            """,
            experimental_fragment_arguments=True,
        )

        class Item:
            def __init__(self, name):
                self._name = name

            def name(self, _info, upper=False):
                return self._name.upper() if upper else self._name

        result = experimental_execute_incrementally(
            build_schema(
                """
                type Query { items: [Item] count: Int }
                type Item { name(upper: Boolean): String }
                """
            ),
            document,
            {"items": [Item("luke"), Item("leia")]},
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        assert result.initial_result.data == {"items": [{"name": "LUKE"}]}
        assert (await anext(result.subsequent_results)).formatted == {
            "incremental": [{"items": [{"name": "LEIA"}], "id": "0"}],
            "completed": [{"id": "0"}],
            "hasNext": False,
        }

    @pytest.mark.parametrize("early_execution", [False, True])
    async def reports_stored_awaitables_failing_before_delivery_at_their_positions(
        early_execution,
    ):
        loop = get_running_loop()
        row, item = loop.create_future(), loop.create_future()

        async def initial_row():
            row.set_exception(RuntimeError("stored row"))
            item.set_exception(RuntimeError("stored item"))
            await sleep(0)
            return ["first"]

        async def last_row():
            return (item for _ in range(1))

        with no_leftovers():
            result = await complete(
                parse("{ scalarListList @stream(initialCount: 1) }"),
                {
                    "scalarListList": iter(
                        # fill the eager queue before either awaitable row is pulled
                        [initial_row(), *[None] * 100, row, last_row()]
                    )
                },
                early_execution,
            )
        assert result[0] == {
            "data": {"scalarListList": [["first"]]},
            "pending": [{"id": "0", "path": ["scalarListList"]}],
            "hasNext": True,
        }
        incremental = [
            part for payload in result[1:] for part in payload["incremental"]
        ]
        assert [item for part in incremental for item in part["items"]] == [
            *[None] * 101,
            [None],
        ]
        assert [error for part in incremental for error in part.get("errors", ())] == [
            {
                "message": "stored row",
                "locations": [{"line": 1, "column": 3}],
                "path": ["scalarListList", 101],
            },
            {
                "message": "stored item",
                "locations": [{"line": 1, "column": 3}],
                "path": ["scalarListList", 102, 0],
            },
        ]
        assert result[-1]["completed"] == [{"id": "0"}]
        assert result[-1]["hasNext"] is False

    async def closes_rows_when_the_synchronous_stream_source_aborts_execution():
        """Closes rows when the synchronous stream source aborts the execution

        In contrast to GraphQL.js, the source is only read when the items are requested,
        so the execution is not yet aborted when the initial result is delivered.
        """
        controller = AbortController()
        closed: list[str] = []

        class Row:
            def __aiter__(self):
                return self

            async def __anext__(self):  # pragma: no cover
                raise AssertionError("must not be pulled")

            async def aclose(self):
                closed.append("closed")

        def rows(_info):
            yield ["initial"]
            controller.abort()
            yield Row()

        result = experimental_execute_incrementally(
            schema,
            parse("{ scalarListList @stream(initialCount: 1) }"),
            {"scalarListList": rows},
            abort_signal=controller.signal,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        assert result.initial_result.data == {"scalarListList": [["initial"]]}
        with no_leftovers():
            with pytest.raises(AbortError):
                await wait_for(anext(result.subsequent_results), 1)
            await sleep(0)
        assert closed == ["closed"]

    async def reads_a_synchronous_source_only_as_far_as_requested():
        """Reads a synchronous source only as far as requested

        In contrast to GraphQL.js, the source is not read completely in advance, which
        is only needed there to observe stored promises. The rest is also not read
        when the stream is cancelled.
        """
        pulls = 0

        class Source:
            def __iter__(self):
                return self

            def __next__(self):
                nonlocal pulls
                pulls += 1
                return "item"

        result = experimental_execute_incrementally(
            schema,
            parse("{ scalarList @stream(initialCount: 1) }"),
            {"scalarList": Source()},
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        assert pulls == 1
        await result.subsequent_results.aclose()
        assert pulls == 1

    def describe_sync_stream_delivery_boundaries():
        def _row_error(message: str) -> list[Any]:
            return [
                {
                    "data": {"scalarListList": []},
                    "pending": [{"id": "0", "path": ["scalarListList"]}],
                    "hasNext": True,
                },
                {
                    "incremental": [
                        {
                            "id": "0",
                            "items": [None],
                            "errors": [
                                {
                                    "message": message,
                                    "locations": [{"line": 1, "column": 3}],
                                    "path": ["scalarListList", 0],
                                }
                            ],
                        }
                    ],
                    "completed": [{"id": "0"}],
                    "hasNext": False,
                },
            ]

        async def acquires_a_nested_async_iterator_when_its_row_is_discarded():
            acquired: list[str] = []

            class Row(list):
                def __aiter__(self):
                    acquired.append("acquired")
                    return self

                async def __anext__(self):  # pragma: no cover
                    raise AssertionError("must not be pulled")

                async def aclose(self):
                    acquired.append("closed")

            result = experimental_execute_incrementally(
                schema,
                parse("{ scalarListList @stream }"),
                {"scalarListList": [Row([1])]},
            )
            assert isinstance(result, ExperimentalIncrementalExecutionResults)
            assert acquired == []
            await result.subsequent_results.aclose()
            for _ in range(3):
                await sleep(0)
            assert acquired == ["acquired", "closed"]

        async def reports_iterator_acquisition_error_at_its_row_and_delivers_next_row():
            class Row:
                def __iter__(self):
                    raise RuntimeError("cannot read row")

            result = await complete(
                parse("{ scalarListList @stream }"),
                {"scalarListList": [Row(), ["next"]]},
            )
            expected = _row_error("cannot read row")
            expected[1]["incremental"][0]["items"] = [None, ["next"]]
            assert result == expected

        async def starts_completing_each_initial_item_before_reading_the_next():
            events: list[str] = []

            def friend_list(_info):
                for name in ("Luke", "Leia"):
                    events.append(f"read {name}")

                    def resolve_name(_info, name=name):
                        events.append(f"resolve {name}")
                        return name

                    yield {"name": resolve_name}

            result = await complete(
                parse("{ friendList @stream(initialCount: 3) { name } }"),
                {"friendList": friend_list},
            )
            assert result == {
                "data": {"friendList": [{"name": "Luke"}, {"name": "Leia"}]}
            }
            assert events == ["read Luke", "resolve Luke", "read Leia", "resolve Leia"]

        @pytest.mark.parametrize("awaitable", [False, True])
        async def preserves_a_returned_exception_when_completing_a_list_row(awaitable):
            class RowError(Exception):
                def __iter__(self):  # pragma: no cover
                    yield "detail"

            async def row():
                return error

            error = RowError("row unavailable")
            result = await complete(
                parse("{ scalarListList @stream }"),
                {"scalarListList": [row() if awaitable else error]},
            )
            assert result == _row_error("row unavailable")

        async def reports_a_non_iterable_value_at_its_row():
            result = await complete(
                parse("{ scalarListList @stream }"), {"scalarListList": [object()]}
            )
            assert result == _row_error(
                "Expected Iterable, but did not find one"
                " for field 'Query.scalarListList'."
            )

        @pytest.mark.parametrize("early_execution", [False, True])
        @pytest.mark.parametrize("initial_count", [1, 2])
        async def reports_an_error_when_iterating(initial_count, early_execution):
            def scalar_list(_info):
                yield "first"
                raise RuntimeError("iteration failed")

            result = await complete(
                parse(f"{{ scalarList @stream(initialCount: {initial_count}) }}"),
                {"scalarList": scalar_list},
                early_execution,
            )
            errors = [
                {
                    "message": "iteration failed",
                    "locations": [{"line": 1, "column": 3}],
                    "path": ["scalarList"],
                }
            ]
            if initial_count == 2:  # reached in the initial payload
                assert result == {"data": {"scalarList": None}, "errors": errors}
            else:
                assert result == [
                    {
                        "data": {"scalarList": ["first"]},
                        "pending": [{"id": "0", "path": ["scalarList"]}],
                        "hasNext": True,
                    },
                    {"completed": [{"id": "0", "errors": errors}], "hasNext": False},
                ]

    async def preserves_stream_directive_error_if_acquiring_unused_iterator_raises():
        class ScalarList(list):
            def __iter__(self):
                raise RuntimeError("cannot open iterator")

        document = parse("{ scalarList @stream(initialCount: -1) }")
        result = await complete(document, {"scalarList": ScalarList()})
        assert result == {
            "data": {"scalarList": None},
            "errors": [
                {
                    "message": "initialCount must be a positive integer",
                    "locations": [{"line": 1, "column": 3}],
                    "path": ["scalarList"],
                }
            ],
        }

    async def observes_stored_items_when_stream_setup_fails():
        settled = Event()

        async def item():
            try:
                raise RuntimeError("discarded item")
            finally:
                settled.set()

        result = await complete(
            parse("{ scalarList @stream(initialCount: -1) }"),
            {"scalarList": [item()]},
        )
        assert result == {
            "data": {"scalarList": None},
            "errors": [
                {
                    "message": "initialCount must be a positive integer",
                    "locations": [{"line": 1, "column": 3}],
                    "path": ["scalarList"],
                }
            ],
        }
        await wait_for(settled.wait(), 1)

    async def returns_label_from_stream_directive():
        """Returns label from stream directive"""
        document = parse(
            '{ scalarList @stream(initialCount: 1, label: "scalar-stream") }'
        )
        result = await complete(
            document, {"scalarList": ["apple", "banana", "coconut"]}
        )
        assert result == [
            {
                "data": {"scalarList": ["apple"]},
                "pending": [
                    {"id": "0", "path": ["scalarList"], "label": "scalar-stream"}
                ],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"items": ["banana", "coconut"], "id": "0"},
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def treats_null_stream_label_the_same_as_no_label():
        """Treats null stream label the same as no label"""
        document = parse("{ scalarList @stream(initialCount: 1, label: null) }")
        result = await complete(
            document, {"scalarList": ["apple", "banana", "coconut"]}
        )
        assert result == [
            {
                "data": {"scalarList": ["apple"]},
                "pending": [{"id": "0", "path": ["scalarList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"items": ["banana", "coconut"], "id": "0"},
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def throws_an_error_for_stream_directive_with_non_string_label():
        """Throws an error for stream directive with non-string label"""
        document = parse("{ scalarList @stream(initialCount: 1, label: 42) }")
        result = await complete(document, {"scalarList": ["some apples"]})
        assert result == {
            "data": {"scalarList": None},
            "errors": [
                {
                    "locations": [{"line": 1, "column": 46}],
                    "message": "Argument 'label' has invalid value:"
                    " String cannot represent a non string value: 42",
                    "path": ["scalarList"],
                }
            ],
        }

    async def can_disable_stream_using_if_argument():
        """Can disable @stream using if argument"""
        document = parse("{ scalarList @stream(initialCount: 0, if: false) }")
        result = await complete(
            document, {"scalarList": ["apple", "banana", "coconut"]}
        )
        assert result == {"data": {"scalarList": ["apple", "banana", "coconut"]}}

    async def does_not_disable_stream_with_null_if_argument():
        """Does not disable stream with null if argument"""
        document = parse(
            "query ($shouldStream: Boolean)"
            " { scalarList @stream(initialCount: 2, if: $shouldStream) }"
        )
        result = await complete(
            document, {"scalarList": ["apple", "banana", "coconut"]}
        )
        assert result == [
            {
                "data": {"scalarList": ["apple", "banana"]},
                "pending": [{"id": "0", "path": ["scalarList"]}],
                "hasNext": True,
            },
            {
                "incremental": [{"items": ["coconut"], "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def can_stream_multi_dimensional_lists():
        """Can stream multi-dimensional lists"""
        document = parse("{ scalarListList @stream(initialCount: 1) }")
        result = await complete(
            document,
            {
                "scalarListList": lambda _info: [
                    ["apple", "apple", "apple"],
                    ["banana", "banana", "banana"],
                    ["coconut", "coconut", "coconut"],
                ]
            },
        )
        assert result == [
            {
                "data": {"scalarListList": [["apple", "apple", "apple"]]},
                "pending": [{"id": "0", "path": ["scalarListList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "items": [
                            ["banana", "banana", "banana"],
                            ["coconut", "coconut", "coconut"],
                        ],
                        "id": "0",
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def can_stream_a_field_that_returns_a_list_of_awaitables():
        """Can stream a field that returns a list of awaitables"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 2) {
                name
                id
              }
            }
            """
        )

        async def await_friend(f):
            return f

        result = await complete(
            document,
            {"friendList": lambda _info: [await_friend(f) for f in friends]},
        )
        assert result == [
            {
                "data": {
                    "friendList": [
                        {"name": "Luke", "id": "1"},
                        {"name": "Han", "id": "2"},
                    ],
                },
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "incremental": [{"items": [{"name": "Leia", "id": "3"}], "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def can_stream_in_correct_order_with_list_of_awaitables():
        """Can stream in correct order with list of awaitables"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 0) {
                name
                id
              }
            }
            """
        )

        async def await_friend(f):
            return f

        result = await complete(
            document,
            {"friendList": lambda _info: [await_friend(f) for f in friends]},
        )
        assert result == [
            {
                "data": {"friendList": []},
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "items": [
                            {"name": "Luke", "id": "1"},
                            {"name": "Han", "id": "2"},
                            {"name": "Leia", "id": "3"},
                        ],
                        "id": "0",
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def finishes_incremental_execution_once_when_consumer_returns_after_final():
        """Finishes incremental execution once

        Finishes incremental execution once when the consumer returns after the
        final payload.
        """
        finishes = 0

        def async_work_finished(_info):
            nonlocal finishes
            finishes += 1

        result = experimental_execute_incrementally(
            schema,
            parse("{ scalarList @stream }"),
            {"scalarList": ["item"]},
            hooks=ExecutionHooks(async_work_finished=async_work_finished),
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        async for patch in result.subsequent_results:  # pragma: no branch
            if not patch.has_next:  # pragma: no branch
                break
        # unlike in JavaScript, breaking the loop does not close the iterator
        await result.subsequent_results.aclose()
        await sleep(0)
        assert finishes == 1

    async def finishes_incremental_execution_when_closed_before_the_first_pull():
        """Finishes incremental execution when closed before the first pull"""
        finishes = 0
        closed = False

        class FriendList:
            def __aiter__(self):
                return self

            async def __anext__(self):
                return friends[0]  # pragma: no cover

            async def aclose(self):
                nonlocal closed
                closed = True

        def async_work_finished(_info):
            nonlocal finishes
            finishes += 1

        result = await experimental_execute_incrementally(  # type: ignore
            schema,
            parse("{ friendList @stream { name } }"),
            {"friendList": FriendList()},
            hooks=ExecutionHooks(async_work_finished=async_work_finished),
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        await result.subsequent_results.aclose()
        assert finishes == 1
        assert closed
        with pytest.raises(StopAsyncIteration):
            await anext(result.subsequent_results)

    async def raises_errors_thrown_into_a_started_stream_of_results():
        """Raises errors thrown into a started stream of subsequent results"""

        async def friend_list(_info):
            yield friends[0]
            await Future()  # never resolves

        result = await experimental_execute_incrementally(  # type: ignore
            schema,
            parse("{ friendList @stream { name } }"),
            {"friendList": friend_list},
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        subsequent_results = result.subsequent_results
        assert (await anext(subsequent_results)).has_next is True
        with pytest.raises(RuntimeError, match="stop"):
            await subsequent_results.athrow(RuntimeError("stop"))

    async def finishes_incremental_execution_when_caller_aborts_before_publication():
        """Finishes incremental execution when the caller aborts before publication"""
        controller = AbortController()
        finished = Event()

        def blocker(_info):
            controller.abort(RuntimeError("caller stopped"))

        with pytest.raises(AbortedGraphQLExecutionError, match="caller stopped"):
            experimental_execute_incrementally(
                cancellation_schema,
                parse("{ scalarList @stream blocker }"),
                {"scalarList": ["item"], "blocker": blocker},
                abort_signal=controller.signal,
                hooks=ExecutionHooks(async_work_finished=lambda _info: finished.set()),
            )
        await wait_for(finished.wait(), 1)

    async def closes_producer_after_early_non_null_item_fails_while_next_pull_pending():
        """Closes the producer after an early non-null item fails

        Closes the producer after an early non-null item fails while the next pull
        is pending.
        """
        pending: Future[None] = Future()
        second_pull = Event()
        item: Future[Any] = Future()

        class Source:
            def __init__(self):
                self.pulls = 0
                self.aclose_calls = 0

            def __aiter__(self):
                return self

            async def __anext__(self):
                self.pulls += 1
                if self.pulls == 1:
                    return item
                second_pull.set()
                await pending
                raise StopAsyncIteration  # pragma: no cover

            async def aclose(self):
                self.aclose_calls += 1

        source = Source()

        response = await experimental_execute_incrementally(  # type: ignore
            schema,
            parse("{ nonNullFriendList @stream { name } }"),
            {"nonNullFriendList": source},
            enable_early_execution=True,
        )
        assert isinstance(response, ExperimentalIncrementalExecutionResults)
        patch = ensure_future(anext(response.subsequent_results))
        await second_pull.wait()
        item.set_exception(RuntimeError("item failed"))
        assert (await patch).formatted == {
            "completed": [
                {
                    "id": "0",
                    "errors": [
                        {
                            "message": "item failed",
                            "locations": [{"line": 1, "column": 3}],
                            "path": ["nonNullFriendList", 0],
                        },
                    ],
                },
            ],
            "hasNext": False,
        }
        assert source.aclose_calls == 1
        # the pending pull has been cancelled
        assert pending.cancelled()

    async def does_not_execute_early_if_not_specified():
        """Does not execute early if not specified"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 0) {
                id
              }
            }
            """
        )

        order: list[int] = []

        def slow_friend(f, i):
            async def resolve_id(_info):
                slowness = 3 - i
                for _j in range(slowness):
                    await sleep(0)
                order.append(i)
                return f.id

            return {"id": resolve_id}

        result = await complete(
            document,
            {
                "friendList": lambda _info: [
                    slow_friend(f, i) for i, f in enumerate(friends)
                ]
            },
        )
        assert result == [
            {
                "data": {"friendList": []},
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {"incremental": [{"items": [{"id": "1"}], "id": "0"}], "hasNext": True},
            {"incremental": [{"items": [{"id": "2"}], "id": "0"}], "hasNext": True},
            {
                "incremental": [{"items": [{"id": "3"}], "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]
        assert order == [0, 1, 2]

    async def executes_early_if_specified():
        """Executes early if specified"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 0) {
                id
              }
            }
            """
        )

        order: list[int] = []

        def slow_friend(f, i):
            async def resolve_id(_info):
                slowness = 3 - i
                for _j in range(slowness):
                    await sleep(0)
                order.append(i)
                return f.id

            return {"id": resolve_id}

        result = await complete(
            document,
            {
                "friendList": lambda _info: [
                    slow_friend(f, i) for i, f in enumerate(friends)
                ]
            },
            enable_early_execution=True,
        )
        assert result == [
            {
                "data": {"friendList": []},
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"items": [{"id": "1"}, {"id": "2"}, {"id": "3"}], "id": "0"}
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]
        assert order == [2, 1, 0]

    async def can_stream_a_field_that_returns_a_list_with_nested_async_fields():
        """Can stream a field that returns a list with nested async fields"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 2) {
                name
                id
              }
            }
            """
        )

        async def get_name(f):
            return f.name

        async def get_id(f):
            return f.id

        result = await complete(
            document,
            {
                "friendList": lambda _info: [
                    {"name": get_name(f), "id": get_id(f)} for f in friends
                ]
            },
        )
        assert result == [
            {
                "data": {
                    "friendList": [
                        {"name": "Luke", "id": "1"},
                        {"name": "Han", "id": "2"},
                    ]
                },
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "incremental": [{"items": [{"name": "Leia", "id": "3"}], "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def handles_error_in_list_of_awaitables_before_initial_count_reached():
        """Handles error in list of awaitables before initial count reached

        Handles exceptions in a field that returns a list of awaitables before
        initialCount is reached.
        """
        document = parse(
            """
            query {
              friendList @stream(initialCount: 2) {
                name
                id
              }
            }
            """
        )

        async def await_friend(f, i):
            if i == 1:
                raise RuntimeError("bad")
            return f

        result = await complete(
            document,
            {
                "friendList": lambda _info: [
                    await_friend(f, i) for i, f in enumerate(friends)
                ]
            },
        )
        assert result == [
            {
                "data": {"friendList": [{"name": "Luke", "id": "1"}, None]},
                "errors": [
                    {
                        "message": "bad",
                        "locations": [{"line": 3, "column": 15}],
                        "path": ["friendList", 1],
                    }
                ],
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "incremental": [{"items": [{"name": "Leia", "id": "3"}], "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def handles_error_in_list_of_awaitables_after_initial_count_reached():
        """Handles error in list of awaitables after initial count reached

        Handles exceptions in a field that returns a list of awaitables after
        initialCount is reached.
        """
        document = parse(
            """
            query {
              friendList @stream(initialCount: 1) {
                name
                id
              }
            }
            """
        )

        async def await_friend(f, i):
            if i == 1:
                raise RuntimeError("bad")
            return f

        result = await complete(
            document,
            {
                "friendList": lambda _info: [
                    await_friend(f, i) for i, f in enumerate(friends)
                ]
            },
        )
        assert result == [
            {
                "data": {"friendList": [{"name": "Luke", "id": "1"}]},
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "items": [None, {"name": "Leia", "id": "3"}],
                        "id": "0",
                        "errors": [
                            {
                                "message": "bad",
                                "locations": [{"line": 3, "column": 15}],
                                "path": ["friendList", 1],
                            }
                        ],
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def can_stream_a_field_that_returns_an_async_iterable():
        """Can stream a field that returns an async iterable"""
        document = parse(
            """
            query {
              friendList @stream {
                name
                id
              }
            }
            """
        )

        async def friend_list(_info):
            for i in range(3):
                yield friends[i]

        result = await complete(document, {"friendList": friend_list})
        assert result == [
            {
                "data": {"friendList": []},
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "items": [
                            {"name": "Luke", "id": "1"},
                            {"name": "Han", "id": "2"},
                            {"name": "Leia", "id": "3"},
                        ],
                        "id": "0",
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def can_stream_a_field_that_returns_an_async_iterable_with_initial_count():
        """Can stream a field that returns an async iterable, with initialCount

        Can stream a field that returns an async iterable, using a non-zero
        initialCount.
        """
        document = parse(
            """
            query {
              friendList @stream(initialCount: 2) {
                name
                id
              }
            }
            """
        )

        async def friend_list(_info):
            for i in range(3):
                yield friends[i]

        result = await complete(document, {"friendList": friend_list})
        assert result == [
            {
                "data": {
                    "friendList": [
                        {"name": "Luke", "id": "1"},
                        {"name": "Han", "id": "2"},
                    ]
                },
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "incremental": [{"items": [{"name": "Leia", "id": "3"}], "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def negative_initial_count_throw_error_on_field_returning_async_iterable():
        """Negative initialCount throw error on field returning async iterable

        Negative values of initialCount throw field errors on a field that returns an
        async iterable.
        """
        document = parse(
            """
            query {
              friendList @stream(initialCount: -2) {
                name
                id
              }
            }
            """
        )

        async def friend_list(_info):
            yield {}  # pragma: no cover

        result = await complete(document, {"friendList": friend_list})
        assert result == {
            "errors": [
                {
                    "message": "initialCount must be a positive integer",
                    "locations": [{"line": 3, "column": 15}],
                    "path": ["friendList"],
                }
            ],
            "data": {"friendList": None},
        }

    async def closes_an_unused_async_source_when_stream_setup_fails():
        calls = {"anext": 0, "aclose": 0}

        class Source:
            def __aiter__(self):
                return self

            async def __anext__(self):  # pragma: no cover
                calls["anext"] += 1
                return friends[0]

            async def aclose(self):
                calls["aclose"] += 1

        await complete(
            parse("{ friendList @stream(initialCount: -1) { name } }"),
            {"friendList": Source()},
        )
        assert calls == {"anext": 0, "aclose": 1}

    async def waits_for_an_outstanding_stream_pull_and_its_item_after_cancellation():
        release, finished = Event(), Event()
        events: list[str] = []

        async def item():
            await release.wait()
            events.append("settled")

        def async_work_finished(_info):
            events.append("finished")
            finished.set()

        with no_leftovers():
            await cancel_stream_during_pull(
                item(), ExecutionHooks(async_work_finished=async_work_finished)
            )
            for _ in range(5):
                await sleep(0)
            assert events == []
            release.set()
            await wait_for(finished.wait(), 1)
        assert events == ["settled", "finished"]

    async def observes_an_item_yielded_after_stream_cancellation():
        observed = Event()

        async def item():
            observed.set()

        with no_leftovers():
            await cancel_stream_during_pull(item())
            await wait_for(observed.wait(), 1)
            await sleep(0)

    async def aborts_a_stream_item_when_its_own_resolver_cancels_before_returning():
        controller = AbortController()
        started, finished = Event(), Event()

        async def late_child():  # pragma: no cover
            return {"name": must_not_be_called}

        def child(_info):
            controller.abort()
            started.set()
            return late_child()

        async def blocker(_info):  # pragma: no cover
            await finished.wait()

        result = experimental_execute_incrementally(
            build_schema(
                """
                type Query { items: [Item] blocker: String }
                type Item { child: Child }
                type Child { name: String }
                """
            ),
            parse("{ items @stream { child { name } } blocker }"),
            {"items": [{"child": child}], "blocker": blocker},
            enable_early_execution=True,
            abort_signal=controller.signal,
            hooks=ExecutionHooks(async_work_finished=lambda _info: finished.set()),
        )
        assert isinstance(result, Awaitable)
        with no_leftovers():
            with pytest.raises(
                AbortedGraphQLExecutionError, match="This operation was aborted"
            ):
                await wait_for(result, 1)
            await wait_for(finished.wait(), 1)
        assert started.is_set()

    async def delivers_ready_eager_items_together_while_a_later_item_is_pending():
        loop = get_running_loop()
        first, second, last = (loop.create_future() for _ in range(3))
        result = experimental_execute_incrementally(
            schema,
            parse("{ scalarList @stream }"),
            {"scalarList": [first, second, last]},
            enable_early_execution=True,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        assert result.initial_result.formatted == {
            "data": {"scalarList": []},
            "pending": [{"id": "0", "path": ["scalarList"]}],
            "hasNext": True,
        }
        with no_leftovers():
            next_task = ensure_future(anext(result.subsequent_results))
            first.set_result("apple")
            second.set_result("banana")
            assert (await wait_for(next_task, 1)).formatted == {
                "incremental": [{"items": ["apple", "banana"], "id": "0"}],
                "hasNext": True,
            }
            last.set_result("coconut")
            assert (await wait_for(anext(result.subsequent_results), 1)).formatted == {
                "incremental": [{"items": ["coconut"], "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            }

    async def cancels_pending_items_after_early_execution_exhausts_the_stream_source():
        cancelled = Event()

        async def item():
            try:
                await Event().wait()
            except CancelledError:
                cancelled.set()
            return {"name": must_not_be_called}

        result = experimental_execute_incrementally(
            schema,
            parse("{ friendList @stream { name } }"),
            {"friendList": [item()]},
            enable_early_execution=True,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        with no_leftovers():
            for _ in range(3):
                await sleep(0)
            await wait_for(result.subsequent_results.aclose(), 1)
            assert cancelled.is_set()

    @pytest.mark.parametrize("ticks", range(8))
    @pytest.mark.parametrize("requested", [False, True])
    async def closes_nested_streams_of_pending_items_when_the_response_is_closed(
        ticks, requested
    ):
        nested = NestedStreams()
        results = await nested.execute(
            "{ items @stream { slow live @stream } }",
            {"items": [nested.item(slow=True) for _ in range(5)]},
        )
        if requested:
            next_task = ensure_future(anext(results))
        for _ in range(ticks):
            await sleep(0)
        if requested:
            next_task.cancel()
            await gather(next_task, return_exceptions=True)
        await wait_for(results.aclose(), 1)
        await nested.check_all_closed(5 if ticks > 4 else None)

    @pytest.mark.parametrize("ticks", range(8))
    @pytest.mark.parametrize("requested", [False, True])
    @pytest.mark.parametrize("rows", [1, 1000])
    async def closes_nested_streams_of_buffered_items_when_the_response_is_closed(
        ticks, requested, rows
    ):
        nested = NestedStreams(rows)
        results = await nested.execute(
            "{ items @stream { slow live @stream } }",
            {"items": [nested.item(slow=index == 0) for index in range(5)]},
        )
        if requested:
            next_task = ensure_future(anext(results))
        for _ in range(ticks):
            await sleep(0)
        if requested:
            next_task.cancel()
            await gather(next_task, return_exceptions=True)
        await wait_for(results.aclose(), 1)
        await nested.check_all_closed(5 if ticks > 4 else None)

    @pytest.mark.parametrize("requested", [False, True])
    @pytest.mark.parametrize(
        "source",
        [
            "{ ... @defer { item { live @stream } } ... @defer { slow } }",
            """
            {
              ... @defer { item { id ... @defer { live @stream } } }
              ... @defer { slow }
            }
            """,
            "{ ... @defer { item { live @stream } slow } }",
        ],
        ids=["completed", "nested", "pending"],
    )
    async def closes_nested_streams_of_deferred_groups_when_the_response_is_closed(
        source, requested
    ):
        nested = NestedStreams()
        results = await nested.execute(
            source, {"item": nested.item(), "slow": nested.slow}
        )
        if requested:
            next_task = ensure_future(anext(results))
        for _ in range(8):
            await sleep(0)
        if requested:
            next_task.cancel()
            await gather(next_task, return_exceptions=True)
        await wait_for(results.aclose(), 1)
        await nested.check_all_closed(1)

    async def closes_nested_streams_of_delivered_items_when_the_response_is_closed():
        nested = NestedStreams()
        results = await nested.execute(
            "{ items @stream { live @stream } }",
            {"items": [nested.item() for _ in range(5)]},
        )
        await wait_for(anext(results), 1)
        await wait_for(results.aclose(), 1)
        await nested.check_all_closed()

    @pytest.mark.parametrize("late", ["value", "list item", "type", "type check"])
    async def leaves_no_leftovers_when_items_are_discarded_early(late):
        item_schema = build_schema(
            """
            interface Named { name: String }
            type User implements Named { name: String }
            type Item { user: User users: [User] named: Named }
            type Query { items: [Item] }
            """
        )
        user_type = assert_object_type(item_schema.type_map["User"])
        named_type = assert_interface_type(item_schema.type_map["Named"])
        user = {"name": "Luke"}

        async def coroutine():
            await release.wait()

        release = Event()

        class CustomAwaitable:
            def __await__(self):
                yield from sleep(0).__await__()

        kind = ""

        def deliver(*_args):
            if kind == "custom":
                return CustomAwaitable()
            return ensure_future(coroutine()) if kind == "future" else coroutine()

        field = "user"
        item: dict[str, Any] = {"user": user}
        if late == "value":
            item = {"user": deliver}
        elif late == "list item":
            field, item = "users", {"users": lambda _info: [deliver(), deliver()]}
        elif late == "type":
            field, item = "named", {"named": user}
            named_type.resolve_type = deliver
        else:
            user_type.is_type_of = deliver

        selections = f"{field} {{ name }} again: {field} {{ name }}"
        document = parse(f"{{ items @stream {{ {selections} }} }}")
        with no_leftovers():
            kinds = ["coroutine", "future", "custom"]
            for kind, ticks in product(kinds, range(5)):  # noqa: B007
                release = Event()
                result = experimental_execute_incrementally(
                    item_schema,
                    document,
                    {"items": [item, item]},
                    enable_early_execution=True,
                )
                assert isinstance(result, ExperimentalIncrementalExecutionResults)
                for _ in range(ticks):
                    await sleep(0)
                await wait_for(result.subsequent_results.aclose(), 1)
                release.set()  # tasks that have not been awaited are not cancelled
                for _ in range(20):
                    await sleep(0)

    @pytest.mark.parametrize("cleanup", [0, 1, 2, 10, 50, "timer"])
    @pytest.mark.parametrize(
        "query",
        [
            "{ items @stream { rows } }",
            "{ items @stream { rows @stream } }",
            "{ item { ... @defer { rows } } }",
            "{ items @stream { kids { rows } } }",
            "{ items @stream { kids @stream(initialCount: 1) { rows } } }",
            "{ items @stream { failing rows } }",
            "{ items @stream { kids { failing rows } } }",
            "{ items @stream { rows bang } }",
        ],
    )
    async def finishes_the_cleanup_of_sources_however_long_it_takes(query, cleanup):
        source_schema = build_schema(
            """
            type Item { rows: [Int] kids: [Item] failing: [Int!] bang: Int! }
            type Query { items: [Item] item: Item }
            """
        )
        opened = closed = 0

        async def clean_up():
            nonlocal closed
            if cleanup == "timer":
                await sleep(0.001)
            else:
                for _ in range(cleanup):
                    await sleep(0)
            closed += 1

        async def rows(_info):
            nonlocal opened
            opened += 1
            try:
                yield 1
                await Event().wait()
            finally:
                await clean_up()

        class Rows:
            def __init__(self, _info):
                nonlocal opened
                opened += 1

            def __aiter__(self):
                return self

            async def __anext__(self):
                await Event().wait()

            async def aclose(self):
                await clean_up()

        async def fail(ticks=5):
            for _ in range(ticks):
                await sleep(0)
            raise RuntimeError("failed")

        async def failing(_info):
            nonlocal opened
            opened += 1
            try:
                yield fail()
                await Event().wait()
            finally:
                await clean_up()

        async def kids(_info):
            yield item
            await Event().wait()

        item = {"failing": failing, "kids": kids, "bang": lambda _info: fail(6)}
        document = parse(query)
        tasks_before = all_tasks()
        for source, early_execution, requested, ticks in product(
            [rows, Rows], [True, False], [True, False], [0, 2, 3, 4, 5, 6, 7, 9, 14]
        ):
            item["rows"] = source
            opened = closed = 0
            result = experimental_execute_incrementally(
                source_schema,
                document,
                {"items": [item, item], "item": item},
                enable_early_execution=early_execution,
            )
            assert isinstance(result, ExperimentalIncrementalExecutionResults)
            results = result.subsequent_results
            next_task = ensure_future(anext(results)) if requested else None
            for _ in range(ticks):
                await sleep(0)
            if next_task:
                next_task.cancel()
                await gather(next_task, return_exceptions=True)
            await wait_for(results.aclose(), 1)
            assert opened - closed == 0
            assert all_tasks() == tasks_before
        cleanup_garbage()

    @pytest.mark.parametrize("early_execution", [False, True])
    async def does_not_cancel_a_shared_future_that_has_not_been_awaited(
        early_execution,
    ):
        shared = get_running_loop().create_future()  # e.g. from a data loader

        def values(_info):
            return [shared, shared]

        def execute_request():
            result = experimental_execute_incrementally(
                schema,
                parse("{ scalarList @stream }"),
                {"scalarList": values},
                enable_early_execution=early_execution,
            )
            assert isinstance(result, ExperimentalIncrementalExecutionResults)
            return result.subsequent_results

        first, second = execute_request(), execute_request()
        next_task = ensure_future(anext(second))
        await wait_for(first.aclose(), 1)  # closed before the future was awaited
        for _ in range(20):
            await sleep(0)
        shared.set_result("shared")
        assert (await wait_for(next_task, 1)).incremental[0].items == ["shared"] * 2

    @pytest.mark.parametrize("early", [False, True])
    async def awaits_all_fields_when_the_client_leaves_while_an_item_starts(early):
        async def field(_info):
            await sleep(0)
            return 1

        async def items(_info):
            for _ in range(3):
                await sleep(0)
                yield {"a": field, "b": field}

        schema = build_schema(
            "type Query { items: [Item] } type Item { a: Int b: Int }"
        )

        async def leave(ticks):
            result = experimental_execute_incrementally(
                schema,
                parse("{ items @stream { a b } }"),
                {"items": items},
                enable_early_execution=early,
            )
            assert isinstance(result, Awaitable)
            result = await result
            assert isinstance(result, ExperimentalIncrementalExecutionResults)
            stream = result.subsequent_results
            pull = ensure_future(anext(stream))
            for _ in range(ticks):
                await sleep(0)
            pull.cancel()
            await gather(pull, return_exceptions=True)
            await stream.aclose()

        with no_leftovers():
            for ticks in range(12):
                await leave(ticks)

    @pytest.mark.parametrize("ticks", range(4))
    async def cancels_discarded_list_items_when_the_response_is_closed(ticks):
        tasks_before = all_tasks()

        async def slow():
            await Event().wait()

        async def failing(_info):
            yield slow()
            raise RuntimeError("failed")

        def nulled(_info):
            return [slow(), None]

        result = experimental_execute_incrementally(
            build_schema(
                """
                type Query { failing: [Int!] nulled: [Int!] item: Item }
                type Item { id: Int slow: Int }
                """
            ),
            parse("{ nulled item { id ... @defer { slow } } ... @defer { failing } }"),
            {
                "failing": failing,
                "nulled": nulled,
                "item": {"slow": lambda _info: slow()},
            },
            enable_early_execution=True,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        with no_leftovers():
            for _ in range(ticks):
                await sleep(0)
            await wait_for(result.subsequent_results.aclose(), 1)
            await sleep(0)
            assert all_tasks() == tasks_before

    @pytest.mark.parametrize("early_execution", [False, True])
    async def cancels_discarded_fields_when_the_response_is_closed(early_execution):
        cancelled, finished = Event(), Event()

        async def slow(_info):
            try:
                await Event().wait()
            finally:
                cancelled.set()

        def bang(_info):
            raise RuntimeError("bang")

        result = experimental_execute_incrementally(
            build_schema(
                "type Item { slow: Int bang: Int! } type Query { items: [Item] }"
            ),
            parse("{ items @stream { slow bang } }"),
            {"items": [{"slow": slow, "bang": bang}]},
            enable_early_execution=early_execution,
            hooks=ExecutionHooks(async_work_finished=lambda _info: finished.set()),
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        with no_leftovers():
            await wait_for(anext(result.subsequent_results), 1)
            await sleep(0)
            assert not cancelled.is_set()
            await wait_for(result.subsequent_results.aclose(), 1)
            await wait_for(finished.wait(), 1)
        assert cancelled.is_set()

    @pytest.mark.parametrize("early_execution", [False, True])
    @pytest.mark.parametrize("awaitable_item", [False, True])
    async def closes_nested_streams_when_an_item_fails(awaitable_item, early_execution):
        nested = NestedStreams()

        class Live:
            def __aiter__(self):
                nested.opened += 1
                return self

            async def __anext__(self):
                await Event().wait()

            async def aclose(self):
                nested.closed += 1

        async def item():
            return {"id": failing, "live": Live()}

        async def failing(_info):
            await sleep(0)
            await sleep(0)
            raise RuntimeError("item failed")

        nested.schema = build_schema(
            """
            type Item { id: Int! live: [Int] }
            type Query { items: [Item!] }
            """
        )
        results = await nested.execute(
            "{ items @stream { id live @stream } }",
            {"items": [item() if awaitable_item else await item()]},
            early_execution,
        )
        result = await wait_for(anext(results), 1)
        assert result.completed[0].errors[0].message == "item failed"
        assert not result.has_next
        await nested.check_all_closed(1)

    async def closes_nested_streams_when_pending_items_fail():
        nested = NestedStreams()

        async def items(_info):
            yield nested.item(slow=True)
            await sleep(0)
            await sleep(0)
            raise RuntimeError("no more items")

        results = await nested.execute(
            "{ items @stream { slow live @stream } }", {"items": items}
        )
        assert (await wait_for(anext(results), 1)).formatted == {
            "completed": [
                {
                    "id": "0",
                    "errors": [
                        {
                            "message": "no more items",
                            "locations": [{"line": 1, "column": 3}],
                            "path": ["items"],
                        }
                    ],
                }
            ],
            "hasNext": False,
        }
        await nested.check_all_closed()

    @pytest.mark.parametrize("early_execution", [False, True])
    async def closes_nested_streams_when_a_running_item_is_cancelled(early_execution):
        nested = NestedStreams()
        started = Event()

        async def slow(_info):
            started.set()
            await Event().wait()

        class Live:
            def __aiter__(self):
                nested.opened += 1
                return self

            async def aclose(self):
                nested.closed += 1

        results = await nested.execute(
            "{ items @stream { live @stream slow } }",
            {"items": [{"slow": slow, "live": Live()}]},
            early_execution,
        )
        next_task = ensure_future(anext(results))
        await wait_for(started.wait(), 1)
        next_task.cancel()
        await gather(next_task, return_exceptions=True)
        await wait_for(results.aclose(), 1)
        await nested.check_all_closed(1)

    @pytest.mark.parametrize("kind", ["resolver", "wait_for"])
    async def stops_pending_items_that_have_ignored_their_cancellation(kind):
        nested = NestedStreams()
        ready = get_running_loop().create_future()

        async def item(_info=None):
            if kind == "wait_for":
                # can swallow a cancellation in the same tick before Python 3.12
                await wait_for(ready, 1)
            else:
                with suppress(CancelledError):
                    await Event().wait()
            return {"slow": nested.slow}

        results = await nested.execute(
            "{ items @stream { slow } item { id ... @defer { slow } } }",
            {"items": [item()], "item": {"id": 1, "slow": item}},
        )
        for _ in range(5):
            await sleep(0)
        ready.set_result(None)
        await wait_for(results.aclose(), 1)
        await nested.check_all_closed()

    @pytest.mark.parametrize("early_execution", [False, True])
    async def delivers_an_error_when_an_item_is_cancelled(early_execution):
        item = get_running_loop().create_future()
        result = experimental_execute_incrementally(
            schema,
            parse("{ scalarList @stream }"),
            {"scalarList": [item]},
            enable_early_execution=early_execution,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        next_task = ensure_future(anext(result.subsequent_results))
        for _ in range(5):
            await sleep(0)
        item.cancel()
        assert (await wait_for(next_task, 1)).formatted == {
            "completed": [{"id": "0", "errors": [{"message": "CancelledError()"}]}],
            "hasNext": False,
        }

    def does_not_block_the_shutdown_of_the_event_loop():
        nested: Any = None

        async def main():
            nonlocal nested
            nested = NestedStreams(close_ticks=5)

            async def items(_info):
                for _ in range(3):
                    yield nested.item(slow=True)
                await Event().wait()

            await nested.execute(
                "{ items @stream { live @stream slow } }", {"items": items}
            )
            for _ in range(8):
                await sleep(0)

        run(main())
        assert nested.opened == 3

    async def does_not_interrupt_the_cleanup_of_pending_items():
        nested = NestedStreams(close_ticks=5)
        results = await nested.execute(
            "{ items @stream { live } }", {"items": [nested.item()]}
        )
        for _ in range(5):
            await sleep(0)
        await wait_for(results.aclose(), 1)
        await nested.check_all_closed(1)

    async def ignores_how_the_source_ends_after_stream_cancellation():
        with no_leftovers():
            await cancel_stream_during_pull(StopAsyncIteration())
            await cancel_stream_during_pull(RuntimeError("late failure"))

    async def does_not_execute_early_by_default_when_streaming_async_iterable():
        """Does not execute early if unspecified, when streaming from async iterable"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 0) {
                id
              }
            }
            """
        )

        order: list[int] = []

        async def slow_friend(n: int):
            async def resolve_id(_info):
                slowness = (3 - n) * 10
                for _j in range(slowness):
                    await sleep(0)
                order.append(n)
                return friends[n].id

            return {"id": resolve_id}

        async def friend_list(_info):
            for n in range(3):
                yield await slow_friend(n)

        result = await complete(document, {"friendList": friend_list})
        assert result == [
            {
                "data": {"friendList": []},
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {"incremental": [{"items": [{"id": "1"}], "id": "0"}], "hasNext": True},
            {"incremental": [{"items": [{"id": "2"}], "id": "0"}], "hasNext": True},
            {
                "incremental": [{"items": [{"id": "3"}], "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]
        assert order == [0, 1, 2]

    async def executes_early_if_specified_when_streaming_async_iterable():
        """Executes early if specified, when streaming from async iterable"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 0) {
                id
              }
            }
            """
        )

        order: list[int] = []

        async def slow_friend(n: int):
            async def resolve_id(_info):
                slowness = (3 - n) * 10
                for _j in range(slowness):
                    await sleep(0)
                order.append(n)
                return friends[n].id

            return {"id": resolve_id}

        async def friend_list(_info):
            for n in range(3):
                yield await slow_friend(n)

        result = await complete(
            document, {"friendList": friend_list}, enable_early_execution=True
        )

        assert result == [
            {
                "data": {"friendList": []},
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {"items": [{"id": "1"}, {"id": "2"}, {"id": "3"}], "id": "0"}
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]
        assert order == [2, 1, 0]

    async def can_handle_concurrent_calls_to_next_without_waiting():
        """Can handle concurrent calls to next() without waiting"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 2) {
                name
                id
              }
            }
            """
        )

        async def friend_list(_info):
            for i in range(3):
                yield friends[i]

        result = await complete_async(document, 2, {"friendList": friend_list})
        assert result == [
            {
                "done": False,
                "value": {
                    "data": {
                        "friendList": [
                            {"name": "Luke", "id": "1"},
                            {"name": "Han", "id": "2"},
                        ]
                    },
                    "pending": [{"id": "0", "path": ["friendList"]}],
                    "hasNext": True,
                },
            },
            {
                "done": False,
                "value": {
                    "completed": [{"id": "0"}],
                    "incremental": [
                        {"items": [{"name": "Leia", "id": "3"}], "id": "0"}
                    ],
                    "hasNext": False,
                },
            },
            {"done": True, "value": None},
        ]

    async def handles_error_in_async_iterable_before_initial_count_is_reached():
        """Handles error raised in async iterable before initialCount is reached"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 2) {
                name
                id
              }
            }
            """
        )

        async def friend_list(_info):
            yield friends[0]
            raise RuntimeError("bad")

        result = await complete(document, {"friendList": friend_list})
        assert result == {
            "errors": [
                {
                    "message": "bad",
                    "locations": [{"line": 3, "column": 15}],
                    "path": ["friendList"],
                }
            ],
            "data": {"friendList": None},
        }

    async def handles_error_in_async_iterable_after_initial_count_is_reached():
        """Handles error thrown in async iterable after initialCount is reached"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 1) {
                name
                id
              }
            }
            """
        )

        async def friend_list(_info):
            yield friends[0]
            raise RuntimeError("bad")

        result = await complete(document, {"friendList": friend_list})
        assert result == [
            {
                "data": {"friendList": [{"name": "Luke", "id": "1"}]},
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "completed": [
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "bad",
                                "locations": [{"line": 3, "column": 15}],
                                "path": ["friendList"],
                            },
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]

    async def handles_null_for_non_null_list_items_after_initial_count_is_reached():
        """Handles null returned in non-null list items after initialCount is reached"""
        document = parse(
            """
            query {
              nonNullFriendList @stream(initialCount: 1) {
                name
              }
            }
            """
        )

        result = await complete(
            document,
            {"nonNullFriendList": lambda _info: [friends[0], None, friends[1]]},
        )
        assert result == [
            {
                "data": {"nonNullFriendList": [{"name": "Luke"}]},
                "pending": [{"id": "0", "path": ["nonNullFriendList"]}],
                "hasNext": True,
            },
            {
                "completed": [
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "Cannot return null for non-nullable field"
                                " Query.nonNullFriendList.",
                                "locations": [{"line": 3, "column": 15}],
                                "path": ["nonNullFriendList", 1],
                            },
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]

    async def handles_null_for_non_null_async_items_after_initial_count_is_reached():
        """Handles null in non-null async iterable items after initialCount is reached

        Handles null returned in non-null async iterable list items after initialCount
        is reached
        """
        document = parse(
            """
            query {
              nonNullFriendList @stream(initialCount: 1) {
                name
              }
            }
            """
        )

        async def friend_list(_info):
            try:
                yield friends[0]
                yield None
            finally:
                raise RuntimeError("Oops")

        result = await complete(document, {"nonNullFriendList": friend_list})
        assert result == [
            {
                "data": {"nonNullFriendList": [{"name": "Luke"}]},
                "pending": [{"id": "0", "path": ["nonNullFriendList"]}],
                "hasNext": True,
            },
            {
                "completed": [
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "Cannot return null for non-nullable field"
                                " Query.nonNullFriendList.",
                                "locations": [{"line": 3, "column": 15}],
                                "path": ["nonNullFriendList", 1],
                            },
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]

    async def settles_later_promises_of_collections_when_null_bubbles():
        """Drains sync iterators with later promises when null bubbles past the stream

        The JavaScript version asserts that there is no unhandled rejection;
        the asyncio analog is that the pending awaitable that the collection still
        holds is settled in the background, so that its late error is absorbed
        instead of being reported as never retrieved.
        """
        document = parse(
            """
            query {
              nonNullFriendList @stream(initialCount: 1) {
                name
              }
            }
            """
        )

        rejected = False

        async def delayed_reject():
            nonlocal rejected
            await sleep(0)
            rejected = True
            raise RuntimeError("third bad")

        values = [friends[0], None, delayed_reject()]

        result = await complete(document, {"nonNullFriendList": values})
        assert result == [
            {
                "data": {"nonNullFriendList": [{"name": "Luke"}]},
                "pending": [{"id": "0", "path": ["nonNullFriendList"]}],
                "hasNext": True,
            },
            {
                "completed": [
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "Cannot return null for non-nullable field"
                                " Query.nonNullFriendList.",
                                "locations": [{"line": 3, "column": 15}],
                                "path": ["nonNullFriendList", 1],
                            },
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]

        # the pending awaitable of the collection settles in the background
        for _ in range(2):
            await sleep(0)
        assert rejected

    async def does_not_pull_from_a_collection_again_when_reading_it_throws():
        """Does not pull from a collection again when reading it throws"""
        document = parse("{ scalarList @stream(initialCount: 0) }")
        pulls = 0
        closed = False

        class Items(list):
            def __iter__(self):
                return self

            def __next__(self):
                nonlocal pulls
                pulls += 1
                if pulls == 2:
                    raise RuntimeError("bad item")
                return "item"

            def close(self):
                nonlocal closed
                closed = True

        result = await complete(document, {"scalarList": Items()})
        assert isinstance(result, list)
        assert result[-1]["completed"][0]["errors"][0]["message"] == "bad item"
        assert pulls == 2
        assert closed

    async def closes_endless_sync_iterators_when_null_bubbles():
        """Closes sync iterators without draining them when null bubbles

        This differs from GraphQL.js, where the remaining items are pulled in order to
        find promises. No awaitable value exists before it is pulled, and the iterator
        may never end.
        """
        document = parse(
            """
            query {
              nonNullFriendList @stream(initialCount: 1) {
                name
              }
            }
            """
        )
        pulled = 0
        closed = False

        def source():
            nonlocal pulled, closed
            try:
                pulled += 1
                yield friends[0]
                while True:
                    pulled += 1
                    if pulled > 10:  # pragma: no cover
                        raise RuntimeError("Unexpected pull")
                    yield None
            finally:
                closed = True

        result = await complete(document, {"nonNullFriendList": source()})
        assert isinstance(result, list)
        assert result[-1]["completed"][0]["errors"][0]["path"] == [
            "nonNullFriendList",
            1,
        ]
        assert pulled == 2
        assert closed

    async def handles_error_thrown_in_complete_value_after_initial_count_is_reached():
        """Handles errors thrown by completeValue after initialCount is reached"""
        document = parse(
            """
            query {
              scalarList @stream(initialCount: 1)
            }
            """
        )

        async def scalar_list(_info):
            return [friends[0].name, {}]

        result = await complete(document, {"scalarList": scalar_list})
        assert result == [
            {
                "data": {"scalarList": ["Luke"]},
                "pending": [{"id": "0", "path": ["scalarList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "items": [None],
                        "id": "0",
                        "errors": [
                            {
                                "message": "String cannot represent value: {}",
                                "locations": [{"line": 3, "column": 15}],
                                "path": ["scalarList", 1],
                            },
                        ],
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def handles_async_error_in_complete_value_after_initial_count_is_reached():
        """Handles async errors thrown by completeValue after initialCount is reached"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 1) {
                nonNullName
              }
            }
            """
        )

        async def throw():
            raise RuntimeError("Oops")

        async def get_friend(i):
            return {"nonNullName": throw() if i < 0 else friends[i].name}

        def get_friends(_info):
            return [get_friend(i) for i in (0, -1, 1)]

        result = await complete(
            document,
            {
                "friendList": get_friends,
            },
        )
        assert result == [
            {
                "data": {"friendList": [{"nonNullName": "Luke"}]},
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "hasNext": False,
                "incremental": [
                    {
                        "items": [None, {"nonNullName": "Han"}],
                        "id": "0",
                        "errors": [
                            {
                                "message": "Oops",
                                "locations": [{"line": 4, "column": 17}],
                                "path": ["friendList", 1, "nonNullName"],
                            }
                        ],
                    },
                ],
                "completed": [{"id": "0"}],
            },
        ]

    async def handles_nested_async_error_in_complete_value_after_initial_count():
        """Handles nested async error thrown in completeValue after initialCount

        Handles nested async errors thrown by completeValue after initialCount is
        reached.
        """
        document = parse(
            """
            query {
              friendList @stream(initialCount: 1) {
                nonNullName
              }
            }
            """
        )

        async def get_friend_name(i):
            if i < 0:
                raise RuntimeError("Oops")
            return friends[i].name

        def get_friends(_info):
            return [{"nonNullName": get_friend_name(i)} for i in (0, -1, 1)]

        result = await complete(
            document,
            {
                "friendList": get_friends,
            },
        )
        assert result == [
            {
                "data": {"friendList": [{"nonNullName": "Luke"}]},
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "items": [None, {"nonNullName": "Han"}],
                        "id": "0",
                        "errors": [
                            {
                                "message": "Oops",
                                "locations": [{"line": 4, "column": 17}],
                                "path": ["friendList", 1, "nonNullName"],
                            }
                        ],
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def stops_late_stream_item_completion_after_item_null_bubbling():
        """Stops late stream item completion after item null bubbling"""
        late_metadata_type = GraphQLObjectType(
            "LateStreamMetadata", {"value": GraphQLField(GraphQLString)}
        )
        late_friend_type = GraphQLObjectType(
            "LateStreamFriend",
            {
                "metadata": GraphQLField(late_metadata_type),
                "nonNullName": GraphQLField(GraphQLNonNull(GraphQLString)),
            },
        )
        late_schema = GraphQLSchema(
            query=GraphQLObjectType(
                "LateStreamQuery",
                {"friendList": GraphQLField(GraphQLList(late_friend_type))},
            )
        )
        document = parse(
            """
            query {
              friendList @stream(initialCount: 1) {
                metadata {
                  value
                }
                nonNullName
              }
            }
            """
        )
        metadata_event = Event()
        late_metadata_value_calls = 0

        def late_metadata_value(_info):  # pragma: no cover
            nonlocal late_metadata_value_calls
            late_metadata_value_calls += 1
            return "late value"

        async def pending_metadata(_info):
            # never resumed: completion of the pending sibling is cancelled
            # when the non-null error bubbles up
            await metadata_event.wait()
            return {"value": late_metadata_value}  # pragma: no cover

        async def throw(_info):
            raise RuntimeError("Oops")

        async def first_friend():
            return {"metadata": {"value": "ready"}, "nonNullName": friends[0].name}

        async def second_friend():
            return {"metadata": pending_metadata, "nonNullName": throw}

        async def third_friend():
            return {"metadata": {"value": "later"}, "nonNullName": friends[1].name}

        def get_friends(_info):
            return [first_friend(), second_friend(), third_friend()]

        execute_result = experimental_execute_incrementally(
            late_schema, document, {"friendList": get_friends}
        )
        assert isinstance(execute_result, Awaitable)
        result = await execute_result
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        results = [result.initial_result.formatted] + [
            patch.formatted async for patch in result.subsequent_results
        ]

        assert results == [
            {
                "data": {
                    "friendList": [
                        {"metadata": {"value": "ready"}, "nonNullName": "Luke"}
                    ]
                },
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "items": [
                            None,
                            {"metadata": {"value": "later"}, "nonNullName": "Han"},
                        ],
                        "id": "0",
                        "errors": [
                            {
                                "message": "Oops",
                                "locations": [{"line": 7, "column": 17}],
                                "path": ["friendList", 1, "nonNullName"],
                            },
                        ],
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

        metadata_event.set()
        for _ in range(2):
            await sleep(0)
        assert late_metadata_value_calls == 0

    async def handles_async_error_in_complete_value_after_initial_count_non_null():
        """Handles async errors in completeValue after initialCount, non-null list

        Handles async errors thrown by completeValue after initialCount is reached for
        a non-nullable list.
        """
        document = parse(
            """
            query {
              nonNullFriendList @stream(initialCount: 1) {
                nonNullName
              }
            }
            """
        )

        async def throw():
            raise RuntimeError("Oops")

        async def get_friend(i):
            return {"nonNullName": throw() if i < 0 else friends[i].name}

        def get_friends(_info):
            return [get_friend(i) for i in (0, -1, 1)]

        result = await complete(
            document,
            {
                "nonNullFriendList": get_friends,
            },
        )
        assert result == [
            {
                "data": {"nonNullFriendList": [{"nonNullName": "Luke"}]},
                "pending": [{"id": "0", "path": ["nonNullFriendList"]}],
                "hasNext": True,
            },
            {
                "completed": [
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "Oops",
                                "locations": [{"line": 4, "column": 17}],
                                "path": ["nonNullFriendList", 1, "nonNullName"],
                            },
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]

    async def handles_nested_async_error_in_complete_value_after_initial_non_null():
        """Handles nested async error in completeValue after initialCount, non-null list

        Handles nested async errors thrown by completeValue after initialCount is
        reached for a non-nullable list.
        """
        document = parse(
            """
            query {
              nonNullFriendList @stream(initialCount: 1) {
                nonNullName
              }
            }
            """
        )

        async def get_friend_name(i):
            if i < 0:
                raise RuntimeError("Oops")
            return friends[i].name

        def get_friends(_info):
            return [{"nonNullName": get_friend_name(i)} for i in (0, -1, 1)]

        result = await complete(
            document,
            {
                "nonNullFriendList": get_friends,
            },
        )
        assert result == [
            {
                "data": {
                    "nonNullFriendList": [{"nonNullName": "Luke"}],
                },
                "pending": [{"id": "0", "path": ["nonNullFriendList"]}],
                "hasNext": True,
            },
            {
                "completed": [
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "Oops",
                                "locations": [{"line": 4, "column": 17}],
                                "path": ["nonNullFriendList", 1, "nonNullName"],
                            },
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]

    async def handles_async_error_in_complete_value_after_initial_from_async_iterable():
        """Handles async error in completeValue after initialCount from async iterable

        Handles async errors thrown by completeValue after initialCount is reached
        from async iterable.
        """
        document = parse(
            """
            query {
              friendList @stream(initialCount: 1) {
                nonNullName
              }
            }
            """
        )

        async def throw():
            raise RuntimeError("Oops")

        async def get_friend(i):
            return {"nonNullName": throw() if i < 0 else friends[i].name}

        async def get_friends(_info):
            for i in 0, -1, 1:
                yield await get_friend(i)

        result = await complete(
            document,
            {
                "friendList": get_friends,
            },
        )
        assert result == [
            {
                "data": {"friendList": [{"nonNullName": "Luke"}]},
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "items": [None, {"nonNullName": "Han"}],
                        "id": "0",
                        "errors": [
                            {
                                "message": "Oops",
                                "locations": [{"line": 4, "column": 17}],
                                "path": ["friendList", 1, "nonNullName"],
                            }
                        ],
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def handles_async_error_in_complete_value_from_async_generator_non_null():
        """Handles async error in completeValue from async generator, non-null list

        Handles async errors thrown by completeValue after initialCount is reached
        from async generator for a non-nullable list.
        """
        document = parse(
            """
            query {
              nonNullFriendList @stream(initialCount: 1) {
                nonNullName
              }
            }
            """
        )

        async def throw():
            raise RuntimeError("Oops")

        async def get_friend(i):
            return {"nonNullName": throw() if i < 0 else friends[i].name}

        async def get_friends(_info):
            for i in 0, -1, 1:  # pragma: no cover exit
                yield await get_friend(i)

        result = await complete(
            document,
            {"nonNullFriendList": get_friends},
        )
        assert result == [
            {
                "data": {"nonNullFriendList": [{"nonNullName": "Luke"}]},
                "pending": [{"id": "0", "path": ["nonNullFriendList"]}],
                "hasNext": True,
            },
            {
                "completed": [
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "Oops",
                                "locations": [{"line": 4, "column": 17}],
                                "path": ["nonNullFriendList", 1, "nonNullName"],
                            },
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]

    async def handles_async_errors_in_complete_value_after_initial_count_no_aclose():
        """Handles async errors in completeValue after initialCount, without aclose

        Handles async errors thrown by completeValue after initialCount is reached
        from async iterable for a non-nullable list when the async iterable does not
        provide an aclose() method.
        """
        document = parse(
            """
            query {
              nonNullFriendList @stream(initialCount: 1) {
                nonNullName
              }
            }
            """
        )

        async def throw():
            raise RuntimeError("Oops")

        class AsyncIterableWithoutAclose:
            def __init__(self):
                self.count = 0

            def __aiter__(self):
                return self

            async def __anext__(self):
                count = self.count
                self.count += 1
                name: Any
                if count == 1:
                    name = throw()
                else:
                    if count:
                        count -= 1  # pragma: no cover
                    name = friends[count].name
                return {"nonNullName": name}

        async_iterable = AsyncIterableWithoutAclose()
        result = await complete(document, {"nonNullFriendList": async_iterable})
        assert result == [
            {
                "data": {"nonNullFriendList": [{"nonNullName": "Luke"}]},
                "pending": [{"id": "0", "path": ["nonNullFriendList"]}],
                "hasNext": True,
            },
            {
                "completed": [
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "Oops",
                                "locations": [{"line": 4, "column": 17}],
                                "path": ["nonNullFriendList", 1, "nonNullName"],
                            },
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]

    async def handles_async_errors_in_complete_value_after_initial_count_slow_aclose():
        """Handles async errors in completeValue after initialCount, with slow aclose

        Handles async errors thrown by completeValue after initialCount is reached
        from async iterable for a non-nullable list when the async iterable provides
        concurrent next/return methods and has a slow aclose() method.
        """
        document = parse(
            """
            query {
              nonNullFriendList @stream(initialCount: 1) {
                nonNullName
              }
            }
            """
        )

        async def throw():
            raise RuntimeError("Oops")

        class AsyncIterableWithSlowAclose:
            def __init__(self):
                self.count = 0
                self.finished = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.finished:
                    raise StopAsyncIteration  # pragma: no cover
                count = self.count
                self.count += 1
                name: Any
                if count == 1:
                    name = throw()
                else:
                    if count:
                        count -= 1  # pragma: no cover
                    name = friends[count].name
                return {"nonNullName": name}

            async def aclose(self):
                await sleep(0)
                self.finished = True

        async_iterable = AsyncIterableWithSlowAclose()
        result = await complete(document, {"nonNullFriendList": async_iterable})
        assert result == [
            {
                "data": {"nonNullFriendList": [{"nonNullName": "Luke"}]},
                "pending": [{"id": "0", "path": ["nonNullFriendList"]}],
                "hasNext": True,
            },
            {
                "completed": [
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "Oops",
                                "locations": [{"line": 4, "column": 17}],
                                "path": ["nonNullFriendList", 1, "nonNullName"],
                            },
                        ],
                    },
                ],
                "hasNext": False,
            },
        ]
        assert async_iterable.finished

    async def filters_payloads_that_are_nulled():
        """Filters payloads that are nulled"""
        document = parse(
            """
            query {
              nestedObject {
                nonNullScalarField
                nestedFriendList @stream(initialCount: 0) {
                  name
                }
              }
            }
            """
        )

        async def resolve_null(_info):
            return None

        async def friend_list(_info):
            yield friends[0]  # pragma: no cover

        result = await complete(
            document,
            {
                "nestedObject": {
                    "nonNullScalarField": resolve_null,
                    "nestedFriendList": friend_list,
                }
            },
        )

        assert result == {
            "errors": [
                {
                    "message": "Cannot return null for non-nullable field"
                    " NestedObject.nonNullScalarField.",
                    "locations": [{"line": 4, "column": 17}],
                    "path": ["nestedObject", "nonNullScalarField"],
                },
            ],
            "data": {"nestedObject": None},
        }

    async def filters_payloads_that_are_nulled_by_a_later_synchronous_error():
        """Filters payloads that are nulled by a later synchronous error"""
        document = parse(
            """
            query {
              nestedObject {
                nestedFriendList @stream(initialCount: 0) {
                  name
                }
                nonNullScalarField
              }
            }
            """
        )

        async def friend_list(_info):
            yield friends[0]  # pragma: no cover

        result = await complete(
            document,
            {
                "nestedObject": {
                    "nestedFriendList": friend_list,
                    "nonNullScalarField": lambda _info: None,
                }
            },
        )

        assert result == {
            "errors": [
                {
                    "message": "Cannot return null for non-nullable field"
                    " NestedObject.nonNullScalarField.",
                    "locations": [{"line": 7, "column": 17}],
                    "path": ["nestedObject", "nonNullScalarField"],
                },
            ],
            "data": {"nestedObject": None},
        }

    async def does_not_filter_payloads_when_null_error_is_in_a_different_path():
        """Does not filter payloads when null error is in a different path"""
        document = parse(
            """
            query {
              otherNestedObject: nestedObject {
                ... @defer {
                  scalarField
                }
              }
              nestedObject {
                nestedFriendList @stream(initialCount: 0) {
                  name
                }
              }
            }
            """
        )

        async def error_field(_info):
            raise RuntimeError("Oops")

        async def friend_list(_info):
            yield friends[0]

        result = await complete(
            document,
            {
                "nestedObject": {
                    "scalarField": error_field,
                    "nestedFriendList": friend_list,
                }
            },
        )

        assert result == [
            {
                "data": {
                    "otherNestedObject": {},
                    "nestedObject": {"nestedFriendList": []},
                },
                "pending": [
                    {"id": "0", "path": ["otherNestedObject"]},
                    {"id": "1", "path": ["nestedObject", "nestedFriendList"]},
                ],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "data": {"scalarField": None},
                        "id": "0",
                        "errors": [
                            {
                                "message": "Oops",
                                "locations": [{"line": 5, "column": 19}],
                                "path": ["otherNestedObject", "scalarField"],
                            }
                        ],
                    }
                ],
                "completed": [{"id": "0"}],
                "hasNext": True,
            },
            {
                "incremental": [{"items": [{"name": "Luke"}], "id": "1"}],
                "completed": [{"id": "1"}],
                "hasNext": False,
            },
        ]

    async def cancels_async_stream_items_when_null_bubbles_past_the_stream():
        """Cancels async stream items when null bubbles past the stream

        In the asyncio implementation, the pending stream item is cancelled
        when the stream is filtered out by the null bubbling, so that it can
        no longer be resolved late.
        """
        document = parse(
            """
            query {
              nestedObject {
                nestedFriendList @stream(initialCount: 0) {
                  name
                }
                nonNullScalarField
              }
            }
            """
        )

        friends_started = Event()
        non_null_future: Future[Any] = Future()
        name_future: Future[str] = Future()

        def nested_friend_list(_info):
            friends_started.set()
            return [{"name": name_future}]

        result_future = ensure_future(
            experimental_execute_incrementally(  # type: ignore
                schema,
                document,
                {
                    "nestedObject": {
                        "nestedFriendList": nested_friend_list,
                        "nonNullScalarField": lambda _info: non_null_future,
                    }
                },
                enable_early_execution=True,
            )
        )

        await friends_started.wait()
        await sleep(0)
        non_null_future.set_result(None)

        result = await result_future
        assert not isinstance(result, ExperimentalIncrementalExecutionResults)
        assert result.formatted == {
            "data": {"nestedObject": None},
            "errors": [
                {
                    "message": "Cannot return null for non-nullable field"
                    " NestedObject.nonNullScalarField.",
                    "locations": [{"line": 7, "column": 17}],
                    "path": ["nestedObject", "nonNullScalarField"],
                }
            ],
        }

        # the pending stream item was cancelled instead of being resolved late
        for _ in range(2):
            await sleep(0)
        for _ in range(12):  # the item is cancelled soon after the failure
            await sleep(0)
        assert name_future.cancelled()

    async def releases_a_buffered_shared_stream_after_its_other_fragment_fails():
        """Releases a buffered shared stream after its other fragment fails"""
        document = parse(
            """
            {
              nestedObject {
                ... @defer(label: "R") {
                  nonNullScalarField
                  ...Friends
                }
                ... @defer(label: "P") {
                  scalarField
                  ... @defer(label: "C") {
                    ...Friends
                  }
                }
              }
            }
            fragment Friends on NestedObject {
              nestedFriendList @stream(initialCount: 0) {
                name
              }
            }
            """
        )
        scalar_future: Future[str] = Future()

        result = experimental_execute_incrementally(
            schema,
            document,
            {
                "nestedObject": {
                    "nonNullScalarField": None,
                    "scalarField": scalar_future,
                    "nestedFriendList": friends,
                }
            },
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        assert result.initial_result.formatted == {
            "data": {"nestedObject": {}},
            "pending": [
                {"id": "0", "path": ["nestedObject"], "label": "R"},
                {"id": "1", "path": ["nestedObject"], "label": "P"},
            ],
            "hasNext": True,
        }

        iterator = result.subsequent_results

        assert (await anext(iterator)).formatted == {
            "completed": [
                {
                    "id": "0",
                    "errors": [
                        {
                            "message": "Cannot return null for non-nullable field"
                            " NestedObject.nonNullScalarField.",
                            "locations": [{"line": 5, "column": 19}],
                            "path": ["nestedObject", "nonNullScalarField"],
                        },
                    ],
                },
            ],
            "hasNext": True,
        }

        scalar_future.set_result("parent")

        assert (await anext(iterator)).formatted == {
            "pending": [
                {"id": "2", "path": ["nestedObject"], "label": "C"},
                {"id": "3", "path": ["nestedObject", "nestedFriendList"]},
            ],
            "incremental": [
                {"data": {"scalarField": "parent"}, "id": "1"},
                {"data": {"nestedFriendList": []}, "id": "2"},
            ],
            "completed": [{"id": "1"}, {"id": "2"}],
            "hasNext": True,
        }

        assert (await anext(iterator)).formatted == {
            "incremental": [
                {
                    "items": [{"name": "Luke"}, {"name": "Han"}, {"name": "Leia"}],
                    "id": "3",
                },
            ],
            "completed": [{"id": "3"}],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def starts_a_shared_stream_before_another_fragment_finishes_its_field():
        """Starts a shared stream before another fragment finishes its field

        Starts a shared stream before another fragment finishes its separate field.
        """
        document = parse(
            """
            {
              nestedObject {
                ... @defer(label: "R") {
                  nonNullScalarField
                  ...Friends
                }
                ... @defer(label: "P") {
                  scalarField
                  ... @defer(label: "C") {
                    ...Friends
                  }
                }
              }
            }
            fragment Friends on NestedObject {
              nestedFriendList @stream(initialCount: 0) {
                name
              }
            }
            """
        )
        scalar_future: Future[str] = Future()
        non_null_scalar_future: Future[str] = Future()

        result = experimental_execute_incrementally(
            schema,
            document,
            {
                "nestedObject": {
                    "nonNullScalarField": non_null_scalar_future,
                    "scalarField": scalar_future,
                    "nestedFriendList": friends,
                }
            },
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        assert result.initial_result.formatted == {
            "data": {"nestedObject": {}},
            "pending": [
                {"id": "0", "path": ["nestedObject"], "label": "R"},
                {"id": "1", "path": ["nestedObject"], "label": "P"},
            ],
            "hasNext": True,
        }

        iterator = result.subsequent_results

        scalar_future.set_result("parent")

        assert (await anext(iterator)).formatted == {
            "pending": [
                {"id": "2", "path": ["nestedObject"], "label": "C"},
                {"id": "3", "path": ["nestedObject", "nestedFriendList"]},
            ],
            "incremental": [
                {"data": {"scalarField": "parent"}, "id": "1"},
                {"data": {"nestedFriendList": []}, "id": "2"},
            ],
            "completed": [{"id": "1"}, {"id": "2"}],
            "hasNext": True,
        }

        assert (await anext(iterator)).formatted == {
            "incremental": [
                {
                    "items": [{"name": "Luke"}, {"name": "Han"}, {"name": "Leia"}],
                    "id": "3",
                },
            ],
            "completed": [{"id": "3"}],
            "hasNext": True,
        }

        non_null_scalar_future.set_result("root")

        assert (await anext(iterator)).formatted == {
            "incremental": [{"data": {"nonNullScalarField": "root"}, "id": "0"}],
            "completed": [{"id": "0"}],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def does_not_publish_a_shared_stream_when_its_fragment_replays_a_failure():
        """Does not publish a shared stream when its fragment replays a failure

        Does not publish a shared stream when its remaining fragment replays a failure.
        """
        document = parse(
            """
            {
              nestedObject {
                ... @defer(label: "R") {
                  nonNullScalarField
                  ...Friends
                }
                ... @defer(label: "P") {
                  scalarField
                  ... @defer(label: "C") {
                    nonNullScalarField
                    ...Friends
                  }
                }
              }
            }
            fragment Friends on NestedObject {
              nestedFriendList @stream(initialCount: 0) {
                name
              }
            }
            """
        )
        scalar_future: Future[str] = Future()
        friends_future: Future[list[Friend]] = Future()

        result = experimental_execute_incrementally(
            schema,
            document,
            {
                "nestedObject": {
                    "nonNullScalarField": None,
                    "scalarField": scalar_future,
                    "nestedFriendList": friends_future,
                }
            },
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        assert result.initial_result.formatted == {
            "data": {"nestedObject": {}},
            "pending": [
                {"id": "0", "path": ["nestedObject"], "label": "R"},
                {"id": "1", "path": ["nestedObject"], "label": "P"},
            ],
            "hasNext": True,
        }

        iterator = result.subsequent_results

        assert (await anext(iterator)).formatted == {
            "completed": [
                {
                    "id": "0",
                    "errors": [
                        {
                            "message": "Cannot return null for non-nullable field"
                            " NestedObject.nonNullScalarField.",
                            "locations": [
                                {"line": 5, "column": 19},
                                {"line": 11, "column": 21},
                            ],
                            "path": ["nestedObject", "nonNullScalarField"],
                        },
                    ],
                },
            ],
            "hasNext": True,
        }

        friends_future.set_result(friends)
        await sleep(0)
        scalar_future.set_result("parent")

        assert (await anext(iterator)).formatted == {
            "pending": [{"id": "2", "path": ["nestedObject"], "label": "C"}],
            "incremental": [{"data": {"scalarField": "parent"}, "id": "1"}],
            "completed": [
                {"id": "1"},
                {
                    "id": "2",
                    "errors": [
                        {
                            "message": "Cannot return null for non-nullable field"
                            " NestedObject.nonNullScalarField.",
                            "locations": [
                                {"line": 5, "column": 19},
                                {"line": 11, "column": 21},
                            ],
                            "path": ["nestedObject", "nonNullScalarField"],
                        },
                    ],
                },
            ],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def filters_stream_payloads_that_are_nulled_in_a_deferred_payload():
        """Filters stream payloads that are nulled in a deferred payload"""
        document = parse(
            """
            query {
              nestedObject {
                ... @defer {
                  deeperNestedObject {
                    nonNullScalarField
                    deeperNestedFriendList @stream(initialCount: 0) {
                      name
                    }
                  }
                }
              }
            }
            """
        )

        async def resolve_null(_info):
            return None

        async def friend_list(_info):
            yield friends[0]  # pragma: no cover

        result = await complete(
            document,
            {
                "nestedObject": {
                    "deeperNestedObject": {
                        "nonNullScalarField": resolve_null,
                        "deeperNestedFriendList": friend_list,
                    }
                }
            },
        )

        assert result == [
            {
                "data": {"nestedObject": {}},
                "pending": [{"id": "0", "path": ["nestedObject"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "data": {"deeperNestedObject": None},
                        "id": "0",
                        "errors": [
                            {
                                "message": "Cannot return null for non-nullable field"
                                " DeeperNestedObject.nonNullScalarField.",
                                "locations": [{"line": 6, "column": 21}],
                                "path": [
                                    "nestedObject",
                                    "deeperNestedObject",
                                    "nonNullScalarField",
                                ],
                            },
                        ],
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def filters_defer_payloads_that_are_nulled_in_a_stream_response():
        """Filters defer payloads that are nulled in a stream response"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 0) {
                nonNullName
                ... @defer {
                  name
                }
              }
            }
            """
        )

        async def resolve_null(_info):
            return None

        async def friend():
            return {
                "name": friends[0].name,
                "nonNullName": resolve_null,
            }

        async def friend_list(_info):
            yield await friend()

        result = await complete(document, {"friendList": friend_list})

        assert result == [
            {
                "data": {"friendList": []},
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "items": [None],
                        "id": "0",
                        "errors": [
                            {
                                "message": "Cannot return null for non-nullable field"
                                " Friend.nonNullName.",
                                "locations": [{"line": 4, "column": 17}],
                                "path": ["friendList", 0, "nonNullName"],
                            },
                        ],
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    @pytest.mark.timeout(1)
    @pytest.mark.parametrize("early_execution", [False, True])
    async def returns_iterator_and_ignores_error_when_stream_payloads_are_filtered(
        early_execution,
    ):
        """Returns iterator and ignores errors when stream payloads are filtered"""
        document = parse(
            """
            query {
              nestedObject {
                ... @defer {
                  deeperNestedObject {
                    nonNullScalarField
                    deeperNestedFriendList @stream(initialCount: 0) {
                      name
                    }
                  }
                }
              }
            }
            """
        )

        iterated = False

        async def resolve_null(_info):
            return None

        async def iterable(_info):  # pragma: no cover
            nonlocal iterated
            iterated = True
            yield {"name": friends[0].name, "nonNullName": None}

        execute_result = experimental_execute_incrementally(
            schema,
            document,
            {
                "nestedObject": {
                    "deeperNestedObject": {
                        "nonNullScalarField": resolve_null,
                        "deeperNestedFriendList": iterable,
                    }
                }
            },
            enable_early_execution=early_execution,
        )

        assert isinstance(execute_result, ExperimentalIncrementalExecutionResults)
        iterator = execute_result.subsequent_results

        result1 = execute_result.initial_result
        assert result1 == {
            "data": {"nestedObject": {}},
            "pending": [{"id": "0", "path": ["nestedObject"]}],
            "hasNext": True,
        }

        result2 = await anext(iterator)
        assert result2 == {
            "incremental": [
                {
                    "data": {"deeperNestedObject": None},
                    "id": "0",
                    "errors": [
                        {
                            "message": "Cannot return null for non-nullable field"
                            " DeeperNestedObject.nonNullScalarField.",
                            "locations": [{"line": 6, "column": 21}],
                            "path": [
                                "nestedObject",
                                "deeperNestedObject",
                                "nonNullScalarField",
                            ],
                        },
                    ],
                },
            ],
            "completed": [{"id": "0"}],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

        assert iterated == early_execution

    async def handles_awaitables_from_complete_value_after_initial_count_is_reached():
        """Handles awaitables returned by completeValue after initialCount is reached"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 1) {
                id
                name
              }
            }
            """
        )

        async def get_friend_name(i):
            return friends[i].name

        async def get_friend(i):
            if i < 2:
                return friends[i]
            return {"id": friends[2].id, "name": get_friend_name(i)}

        async def get_friends(_info):
            for i in range(3):
                yield await get_friend(i)

        result = await complete(
            document,
            {
                "friendList": get_friends,
            },
        )
        assert result == [
            {
                "data": {"friendList": [{"id": "1", "name": "Luke"}]},
                "pending": [{"id": "0", "path": ["friendList"]}],
                "hasNext": True,
            },
            {
                "incremental": [
                    {
                        "items": [
                            {"id": "2", "name": "Han"},
                            {"id": "3", "name": "Leia"},
                        ],
                        "id": "0",
                    },
                ],
                "completed": [{"id": "0"}],
                "hasNext": False,
            },
        ]

    async def handles_overlapping_deferred_and_non_deferred_streams():
        """Handles overlapping deferred and non-deferred streams"""
        # NOTE: This is an *invalid* query, but it should be an *executable* query.
        # Validation rejects the overlapping @stream selections. See
        # https://github.com/graphql/defer-stream-wg/discussions/100.
        #
        # The query selects the same stream field twice. The non-deferred selection
        # asks for `id`. The deferred stream selection asks for `id`, `name`, and
        # an inner deferred `innerName`.
        #
        # Stream item completion later sees one merged stream. Without rewriting
        # the stream field details to clear inherited defer usage, `name` would be
        # treated as still belonging to the outer @defer instead of to the stream
        # item. The bad stream payload would be `items: [{ id: '1' }]` and then
        # `items: [{ id: '2' }]`; the `name` fields would be dropped even though
        # the `innerName` payloads would still be emitted.
        #
        # `get_stream_usage` avoids that by rewriting the stream field details to
        # clear inherited defer usage before those details are reused to complete
        # stream items.
        #
        # The inner @defer is included only because it forces stream item
        # completion through execution planning. Without it, a fast path executes
        # all collected fields directly and this bug would not be exposed.
        document = parse(
            """
            query {
              nestedObject {
                nestedFriendList @stream(initialCount: 0) {
                  id
                }
              }
              nestedObject {
                ... @defer {
                  nestedFriendList @stream(initialCount: 0) {
                    id
                    name
                    ... @defer {
                      innerName: name
                    }
                  }
                }
              }
            }
            """
        )

        async def get_nested_friend_list(_info):
            for i in range(2):
                await sleep(0)
                yield friends[i]

        result = await complete(
            document,
            {
                "nestedObject": {
                    "nestedFriendList": get_nested_friend_list,
                }
            },
        )

        assert result == [
            {
                "data": {"nestedObject": {"nestedFriendList": []}},
                "pending": [{"id": "0", "path": ["nestedObject", "nestedFriendList"]}],
                "hasNext": True,
            },
            {
                "pending": [
                    {"id": "1", "path": ["nestedObject", "nestedFriendList", 0]}
                ],
                "incremental": [
                    {"items": [{"id": "1", "name": "Luke"}], "id": "0"},
                    {"data": {"innerName": "Luke"}, "id": "1"},
                ],
                "completed": [{"id": "1"}],
                "hasNext": True,
            },
            {
                "pending": [
                    {"id": "2", "path": ["nestedObject", "nestedFriendList", 1]}
                ],
                "incremental": [
                    {"items": [{"id": "2", "name": "Han"}], "id": "0"},
                    {"data": {"innerName": "Han"}, "id": "2"},
                ],
                "completed": [{"id": "0"}, {"id": "2"}],
                "hasNext": False,
            },
        ]

    async def repromotes_completed_stream_when_slower_sibling_defer_resolves_later():
        """Re-promotes a completed stream when a slower sibling defer resolves later

        The JavaScript version delivers the re-promoted stream items and the
        slow deferred field as two separate payloads due to microtask timing;
        the asyncio implementation delivers the same content in the same order
        coalesced into a single payload.
        """
        # NOTE: This is an *invalid* query, but it should be an *executable* query.
        # Validation rejects the overlapping @stream selections. See
        # https://github.com/graphql/defer-stream-wg/discussions/100.
        document = parse(
            """
            query {
              nestedObject {
                ... @defer {
                  nestedFriendList @stream {
                    name
                  }
                }
                ... @defer {
                  scalarField
                  nestedFriendList @stream {
                    name
                  }
                }
              }
            }
            """
        )

        slow_field_future: Future[str] = Future()

        execute_result = experimental_execute_incrementally(
            schema,
            document,
            {
                "nestedObject": {
                    "nestedFriendList": lambda _info: friends,
                    "scalarField": lambda _info: slow_field_future,
                }
            },
        )
        assert isinstance(execute_result, ExperimentalIncrementalExecutionResults)
        iterator = execute_result.subsequent_results

        result1 = execute_result.initial_result
        assert result1 == {
            "data": {"nestedObject": {}},
            "pending": [
                {"id": "0", "path": ["nestedObject"]},
                {"id": "1", "path": ["nestedObject"]},
            ],
            "hasNext": True,
        }

        result2 = await anext(iterator)
        assert result2 == {
            "pending": [{"id": "2", "path": ["nestedObject", "nestedFriendList"]}],
            "incremental": [{"data": {"nestedFriendList": []}, "id": "0"}],
            "completed": [{"id": "0"}],
            "hasNext": True,
        }

        slow_field_future.set_result("slow")

        result3 = await anext(iterator)
        assert result3 == {
            "incremental": [
                {
                    "items": [{"name": "Luke"}, {"name": "Han"}, {"name": "Leia"}],
                    "id": "2",
                },
                {"data": {"scalarField": "slow"}, "id": "1"},
            ],
            "completed": [{"id": "2"}, {"id": "1"}],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def returns_payloads_properly_when_parent_deferred_slower_than_stream():
        """Returns payloads in correct order when parent deferred slower than stream

        Returns payloads in correct order when parent deferred fragment resolves
        slower than stream.
        """
        document = parse(
            """
              query {
                nestedObject {
                  ... DeferFragment @defer
                }
              }
              fragment DeferFragment on NestedObject {
                scalarField
                nestedFriendList @stream(initialCount: 0) {
                  name
                }
              }
            """
        )

        resolve_slow_field = Event()

        async def slow_field(_info):
            await resolve_slow_field.wait()
            return "slow"

        async def get_friends(_info):
            for i in range(2):
                await sleep(0)
                yield friends[i]

        execute_result = experimental_execute_incrementally(
            schema,
            document,
            {
                "nestedObject": {
                    "scalarField": slow_field,
                    "nestedFriendList": get_friends,
                }
            },
        )

        assert isinstance(execute_result, ExperimentalIncrementalExecutionResults)
        iterator = execute_result.subsequent_results

        result1 = execute_result.initial_result
        assert result1 == {
            "data": {"nestedObject": {}},
            "pending": [{"id": "0", "path": ["nestedObject"]}],
            "hasNext": True,
        }

        resolve_slow_field.set()
        result2 = await anext(iterator)
        assert result2 == {
            "pending": [{"id": "1", "path": ["nestedObject", "nestedFriendList"]}],
            "incremental": [
                {"data": {"scalarField": "slow", "nestedFriendList": []}, "id": "0"},
            ],
            "completed": [{"id": "0"}],
            "hasNext": True,
        }

        result3 = await anext(iterator)
        assert result3 == {
            "incremental": [{"items": [{"name": "Luke"}], "id": "1"}],
            "hasNext": True,
        }

        result4 = await anext(iterator)
        assert result4 == {
            "incremental": [{"items": [{"name": "Han"}], "id": "1"}],
            "completed": [{"id": "1"}],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    @pytest.mark.timeout(1)
    async def can_defer_fields_that_are_resolved_after_async_iterable_is_complete():
        """Can @defer fields that are resolved after async iterable is complete"""
        document = parse(
            """
            query {
              friendList @stream(label:"stream-label") {
                ...NameFragment @defer(label: "DeferName")
                id
              }
            }
            fragment NameFragment on Friend {
              name
            }
            """
        )

        resolve_slow_field = Event()
        resolve_iterable = Event()

        async def slow_field(_info):
            await resolve_slow_field.wait()
            return "Han"

        async def get_friends(_info):
            await sleep(0)
            yield friends[0]
            await sleep(0)
            yield {"id": friends[1].id, "name": slow_field}
            await resolve_iterable.wait()

        execute_result = await experimental_execute_incrementally(  # type: ignore
            schema,
            document,
            {
                "friendList": get_friends,
            },
        )

        assert isinstance(execute_result, ExperimentalIncrementalExecutionResults)
        iterator = execute_result.subsequent_results

        result1 = execute_result.initial_result
        assert result1 == {
            "data": {"friendList": []},
            "pending": [
                {"id": "0", "path": ["friendList"], "label": "stream-label"},
            ],
            "hasNext": True,
        }

        result2 = await anext(iterator)
        resolve_iterable.set()
        assert result2 == {
            "pending": [
                {"id": "1", "path": ["friendList", 0], "label": "DeferName"},
            ],
            "incremental": [
                {"items": [{"id": "1"}], "id": "0"},
                {"data": {"name": "Luke"}, "id": "1"},
            ],
            "completed": [{"id": "1"}],
            "hasNext": True,
        }

        result3 = await anext(iterator)
        resolve_slow_field.set()
        assert result3 == {
            "pending": [{"id": "2", "path": ["friendList", 1], "label": "DeferName"}],
            "incremental": [{"items": [{"id": "2"}], "id": "0"}],
            "hasNext": True,
        }

        result4 = await anext(iterator)
        assert result4 == {
            "completed": [{"id": "0"}],
            "hasNext": True,
        }

        result5 = await anext(iterator)
        assert result5 == {
            "incremental": [{"data": {"name": "Han"}, "id": "2"}],
            "completed": [{"id": "2"}],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def can_defer_fields_that_are_resolved_before_async_iterable_is_complete():
        """Can @defer fields that are resolved before async iterable is complete"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 1, label:"stream-label") {
                ...NameFragment @defer(label: "DeferName")
                id
              }
            }
            fragment NameFragment on Friend {
              name
            }
            """
        )

        resolve_slow_field = Event()
        resolve_iterable = Event()

        async def slow_field(_info):
            await resolve_slow_field.wait()
            return "Han"

        async def get_friends(_info):
            yield friends[0]
            yield {"id": friends[1].id, "name": slow_field}
            await resolve_iterable.wait()

        execute_result = await experimental_execute_incrementally(  # type: ignore
            schema,
            document,
            {
                "friendList": get_friends,
            },
        )

        assert isinstance(execute_result, ExperimentalIncrementalExecutionResults)
        iterator = execute_result.subsequent_results

        result1 = execute_result.initial_result
        assert result1 == {
            "data": {"friendList": [{"id": "1"}]},
            "pending": [
                {"id": "0", "path": ["friendList", 0], "label": "DeferName"},
                {"id": "1", "path": ["friendList"], "label": "stream-label"},
            ],
            "hasNext": True,
        }

        result2 = await anext(iterator)
        assert result2 == {
            "incremental": [{"data": {"name": "Luke"}, "id": "0"}],
            "completed": [{"id": "0"}],
            "hasNext": True,
        }

        result3 = await anext(iterator)
        assert result3 == {
            "pending": [{"id": "2", "path": ["friendList", 1], "label": "DeferName"}],
            "incremental": [{"items": [{"id": "2"}], "id": "1"}],
            "hasNext": True,
        }

        resolve_slow_field.set()
        result4 = await anext(iterator)
        assert result4 == {
            "incremental": [{"data": {"name": "Han"}, "id": "2"}],
            "completed": [{"id": "2"}],
            "hasNext": True,
        }

        resolve_iterable.set()
        result5 = await anext(iterator)
        assert result5 == {"hasNext": False, "completed": [{"id": "1"}]}

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def finishes_async_iterable_when_finished_generator_is_closed():
        """Finishes underlying async iterables when returned generator is closed"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 0) {
                id
              }
            }
            """
        )

        finished = False

        async def iterable(_info):
            nonlocal finished
            try:
                yield None
            finally:
                finished = True

        execute_result = await experimental_execute_incrementally(  # type: ignore
            schema, document, {"friendList": iterable}
        )
        assert isinstance(execute_result, ExperimentalIncrementalExecutionResults)
        iterator = execute_result.subsequent_results

        result1 = execute_result.initial_result
        assert result1 == {
            "data": {"friendList": []},
            "pending": [
                {"id": "0", "path": ["friendList"]},
            ],
            "hasNext": True,
        }

        assert not finished

        # we need to run the iterator once before we can close it
        result2 = await anext(iterator)
        assert result2 == {
            "incremental": [{"items": [None], "id": "0"}],
            "completed": [{"id": "0"}],
            "hasNext": False,
        }

        await iterator.aclose()
        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

        assert finished

    async def finishes_async_iterable_when_underlying_iterator_has_no_aclose_method():
        """Finishes async iterable when underlying iterable has not aclose method"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 1) {
                name
                id
              }
            }
            """
        )

        class Iterable:
            def __init__(self):
                self.index = 0

            def __aiter__(self):
                return self

            async def __anext__(self):
                index = self.index
                self.index = index + 1
                try:
                    return friends[index]
                except IndexError:  # pragma: no cover
                    raise StopAsyncIteration

        iterable = Iterable()

        execute_result = await experimental_execute_incrementally(  # type: ignore
            schema, document, {"friendList": iterable}
        )
        assert isinstance(execute_result, ExperimentalIncrementalExecutionResults)
        iterator = execute_result.subsequent_results

        result1 = execute_result.initial_result
        assert result1 == {
            "data": {"friendList": [{"id": "1", "name": "Luke"}]},
            "pending": [{"id": "0", "path": ["friendList"]}],
            "hasNext": True,
        }

        await iterator.aclose()
        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

        await sleep(0)
        assert iterable.index == 1

    async def finishes_async_iterable_when_error_is_raised_in_finished_generator():
        """Finishes underlying async iterables when an error is raised in generator"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 1) {
                ... @defer {
                  name
                }
                id
              }
            }
            """
        )

        finished = False

        async def iterable(_info):
            nonlocal finished
            try:
                for i in range(3):  # pragma: no cover exit
                    yield friends[i]
            finally:
                finished = True

        execute_result = await experimental_execute_incrementally(  # type: ignore
            schema, document, {"friendList": iterable}
        )
        assert isinstance(execute_result, ExperimentalIncrementalExecutionResults)
        iterator = execute_result.subsequent_results

        result1 = execute_result.initial_result
        assert result1 == {
            "data": {"friendList": [{"id": "1"}]},
            "pending": [
                {"id": "0", "path": ["friendList", 0]},
                {"id": "1", "path": ["friendList"]},
            ],
            "hasNext": True,
        }

        with pytest.raises(RuntimeError, match="bad"):
            await iterator.athrow(RuntimeError("bad"))

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

        await sleep(0)
        assert finished

    @pytest.mark.parametrize("started", [False, True])
    async def finishes_the_execution_when_closing_the_response_is_cancelled(started):
        log: list[str] = []
        cleaning_up, release = Event(), Event()

        async def items(_info):
            try:
                yield 1
                await Event().wait()
            finally:
                cleaning_up.set()
                await release.wait()
                log.append("closed")

        result = experimental_execute_incrementally(
            build_schema("type Query { items: [Int] }"),
            parse("{ items @stream }"),
            {"items": items},
            enable_early_execution=True,
            hooks=ExecutionHooks(
                async_work_finished=lambda _info: log.append("finished")
            ),
        )
        assert isinstance(result, Awaitable)
        with no_leftovers():
            result = await wait_for(result, 1)
            assert isinstance(result, ExperimentalIncrementalExecutionResults)
            stream = result.subsequent_results
            if started:
                await wait_for(anext(stream), 1)
            for _ in range(3):
                await sleep(0)
            closing = ensure_future(stream.aclose())
            await wait_for(cleaning_up.wait(), 1)
            closing.cancel()
            with pytest.raises(CancelledError):
                await closing
            # closing the response again waits for the same cleanup
            closing_again = [ensure_future(stream.aclose()) for _ in range(2)]
            for _ in range(5):
                await sleep(0)
            assert not any(task.done() for task in closing_again)
            assert log == []
            release.set()
            await wait_for(gather(*closing_again), 1)
            assert log == ["closed", "finished"]
            await stream.aclose()
        assert log == ["closed", "finished"]

    async def waits_for_a_late_source_below_a_nulled_position_when_closed():
        late = get_running_loop().create_future()

        class Source:
            closed = 0

            def __aiter__(self):
                return self

            async def __anext__(self):  # pragma: no cover
                pytest.fail("Should not be pulled")

            async def aclose(self):
                for _ in range(20):
                    await sleep(0)
                self.closed += 1

        async def other(_info):
            await sleep(0)
            late.set_result(source)
            for _ in range(3):
                await sleep(0)
            return "other"

        source = Source()
        result = experimental_execute_incrementally(
            build_schema(
                """
                type Query { row: Row other: String slow: String }
                type Row { items: [Int] required: String! }
                """
            ),
            parse("{ row { items required } other ... @defer { slow } }"),
            {"row": {"items": late}, "other": other},
        )
        assert isinstance(result, Awaitable)
        with no_leftovers():
            result = await wait_for(result, 1)
            assert isinstance(result, ExperimentalIncrementalExecutionResults)
            assert result.initial_result.data == {"row": None, "other": "other"}
            await wait_for(result.subsequent_results.aclose(), 1)
            assert source.closed == 1

    async def original_execute_function_throws_error_if_streamed_and_all_is_sync():
        """Original execute function throws error if streamed and all is sync

        Original execute function throws error if anything is streamed and everything
        else is sync.
        """
        document = parse(
            """
            query {
              scalarList
              friendList @stream { name }
            }
            """
        )

        root_value = {
            "scalarList": ["apple", "banana", "coconut"],
            "friendList": [{"name": "Alice"}, {"name": "Bob"}],
        }
        with pytest.raises(GraphQLError) as exc_info:
            await execute(schema, document, root_value)  # type: ignore

        assert str(exc_info.value) == (
            "Executing this GraphQL operation would unexpectedly produce"
            " multiple payloads (due to @defer or @stream directive)"
        )

    async def closes_items_discarded_by_the_single_payload_executor():
        async def item():  # pragma: no cover
            pytest.fail("Should not be started")

        coroutine = item()
        document = parse("{ scalarList @stream }")
        with pytest.raises(GraphQLError, match="multiple payloads"):
            execute(schema, document, {"scalarList": [coroutine]})
        assert getcoroutinestate(coroutine) == CORO_CLOSED

    async def closes_stored_items_when_execute_sync_discards_a_stream():
        async def item():  # pragma: no cover
            pytest.fail("Should not be started")

        coroutine = item()
        document = parse("{ scalarList @stream }")
        with (
            no_leftovers(),
            pytest.raises(RuntimeError, match="failed to complete synchronously"),
        ):
            execute_sync(schema, document, {"scalarList": [coroutine]}, check_sync=True)
        assert getcoroutinestate(coroutine) == CORO_CLOSED

    def closes_stored_items_when_execute_sync_discards_a_stream_without_event_loop():
        async def item():  # pragma: no cover
            return "item"

        document = parse("{ scalarList @stream }")
        with (
            no_leftovers(),
            pytest.raises(RuntimeError, match="failed to complete synchronously"),
        ):
            execute_sync(schema, document, {"scalarList": [item()]}, check_sync=True)

    def graphql_sync_raises_if_a_stream_is_not_covered_by_the_schema():
        """Raises like execute if incremental directives are used without validation"""
        plain_schema = build_schema("type Query { items: [String] }")
        with pytest.raises(GraphQLError, match="multiple payloads"):
            graphql_sync(plain_schema, "{ items @stream }", {"items": ["a"]}, rules=[])

    async def closes_items_discarded_by_async_single_payload_execution():
        async def item():  # pragma: no cover
            pytest.fail("Should not be started")

        coroutine = item()

        async def scalar_list(_info):
            return ["apple"]

        document = parse("{ scalarList friendList @stream { name } }")
        result = execute(
            schema, document, {"scalarList": scalar_list, "friendList": [coroutine]}
        )
        assert isinstance(result, Awaitable)
        with pytest.raises(GraphQLError, match="multiple payloads"):
            await result
        assert getcoroutinestate(coroutine) == CORO_CLOSED

    async def closes_an_async_source_discarded_by_single_payload_execution():
        closed = Event()

        async def friend_list(_info):
            try:
                yield friends[0]
                yield friends[1]  # pragma: no cover
            finally:
                closed.set()

        document = parse("{ friendList @stream(initialCount: 1) { name } }")
        result = execute(schema, document, {"friendList": friend_list})
        assert isinstance(result, Awaitable)
        with pytest.raises(GraphQLError, match="multiple payloads"):
            await result
        await wait_for(closed.wait(), 1)

    async def original_execute_function_throws_error_if_streamed_and_not_all_is_sync():
        """Original execute function throws error if streamed and not all is sync

        Original execute function resolves to error if anything is streamed and
        something else is async.
        """
        document = parse(
            """
            query {
              scalarList
              friendList @stream { name }
            }
            """
        )

        async def scalar_list(_info):
            return ["apple", "banana", "coconut"]

        root_value = {
            "scalarList": scalar_list,
            "friendList": [{"name": "Alice"}, {"name": "Bob"}],
        }
        with pytest.raises(GraphQLError) as exc_info:
            await execute(schema, document, root_value)  # type: ignore

        assert str(exc_info.value) == (
            "Executing this GraphQL operation would unexpectedly produce"
            " multiple payloads (due to @defer or @stream directive)"
        )

    async def awaits_stream_source_aclose_when_consumer_cancels():
        """Awaits stream source async iterable return before iterator return settles

        The JavaScript version cancels by calling return() on the iterator while
        next() is still pending; the asyncio analog of such a concurrent consumer
        cancellation is cancelling the task that awaits the pending anext().
        """
        document = parse(
            """
            query {
              friendList @stream(initialCount: 0) {
                id
              }
            }
            """
        )

        class Source:
            def __init__(self):
                self.next_started = Event()
                self.aclose_started = Event()
                self.release_aclose = Event()
                self.aclose_finished = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                self.next_started.set()
                await Future()  # never resolves
                raise StopAsyncIteration  # pragma: no cover

            async def aclose(self):
                self.aclose_started.set()
                await self.release_aclose.wait()
                self.aclose_finished = True

        source = Source()

        execute_result = await experimental_execute_incrementally(  # type: ignore
            schema, document, {"friendList": source}
        )
        assert isinstance(execute_result, ExperimentalIncrementalExecutionResults)
        iterator = execute_result.subsequent_results

        assert execute_result.initial_result == {
            "data": {"friendList": []},
            "pending": [{"id": "0", "path": ["friendList"]}],
            "hasNext": True,
        }

        next_task = ensure_future(anext(iterator))
        await source.next_started.wait()

        next_task.cancel()
        await source.aclose_started.wait()
        # the cancellation must settle only after the source cleanup has settled
        assert not next_task.done()

        source.release_aclose.set()
        with pytest.raises(CancelledError):
            await next_task
        assert source.aclose_finished

    async def does_not_finish_async_iterable_when_closed_after_source_completion():
        """Does not return underlying async iterables when disposed after completion"""
        document = parse(
            """
            query {
              friendList @stream(initialCount: 0) {
                id
              }
            }
            """
        )

        class Source:
            def __init__(self):
                self.index = 0
                self.aclose_calls = 0

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.index:
                    raise StopAsyncIteration
                self.index += 1
                return friends[0]

            async def aclose(self):
                self.aclose_calls += 1  # pragma: no cover

        source = Source()

        execute_result = await experimental_execute_incrementally(  # type: ignore
            schema, document, {"friendList": source}
        )
        assert isinstance(execute_result, ExperimentalIncrementalExecutionResults)
        iterator = execute_result.subsequent_results

        assert execute_result.initial_result == {
            "data": {"friendList": []},
            "pending": [{"id": "0", "path": ["friendList"]}],
            "hasNext": True,
        }

        results = [result.formatted async for result in iterator]
        assert results == [
            {
                "incremental": [{"items": [{"id": "1"}], "id": "0"}],
                "completed": [{"id": "0"}],
                "hasNext": False,
            }
        ]

        await iterator.aclose()
        assert source.aclose_calls == 0

    async def limits_stream_batches_to_the_default_capacity():
        """Limits stream batches to the default capacity (100)"""
        document = parse(
            """
            query {
              friendList @stream {
                id
              }
            }
            """
        )

        filled = Event()

        async def friend_list(_info):
            for i in range(101):
                await sleep(0)
                if i == 100:  # the producer parks when yielding the 101st item
                    filled.set()
                yield friends[i % 3]

        execute_result = await experimental_execute_incrementally(  # type: ignore
            schema,
            document,
            {"friendList": friend_list},
            enable_early_execution=True,
        )
        assert isinstance(execute_result, ExperimentalIncrementalExecutionResults)
        iterator = execute_result.subsequent_results

        result1 = execute_result.initial_result
        assert result1 == {
            "data": {"friendList": []},
            "pending": [{"id": "0", "path": ["friendList"]}],
            "hasNext": True,
        }

        await filled.wait()  # allow the producer to fill the stream queue
        for _ in range(10):
            await sleep(0)

        result2 = await anext(iterator)
        assert result2 == {
            "incremental": [
                {
                    "items": [{"id": str(i % 3 + 1)} for i in range(100)],
                    "id": "0",
                }
            ],
            "hasNext": True,
        }

        for _ in range(10):  # allow the producer to push the remaining item
            await sleep(0)

        result3 = await anext(iterator)
        assert result3 == {
            "incremental": [{"items": [{"id": "2"}], "id": "0"}],
            "completed": [{"id": "0"}],
            "hasNext": False,
        }

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)


user_type = GraphQLObjectType("User", {"id": GraphQLField(GraphQLID)})

todo_type = GraphQLObjectType(
    "Todo",
    {
        "id": GraphQLField(GraphQLID),
        "items": GraphQLField(GraphQLList(GraphQLString)),
        "author": GraphQLField(user_type),
    },
)

cancellation_schema = GraphQLSchema(
    GraphQLObjectType(
        "Query",
        {
            "todo": GraphQLField(todo_type),
            "todos": GraphQLField(GraphQLList(todo_type)),
            "scalarList": GraphQLField(GraphQLList(GraphQLString)),
            "blocker": GraphQLField(GraphQLString),
        },
    )
)


def describe_execute_stream_directive_cancellation():
    async def stops_streamed_execution_when_aborted():
        """Should stop streamed execution when aborted"""
        abort_controller = AbortController()
        document = parse(
            """
            query {
              todo {
                id
                items @stream
              }
            }
            """
        )

        async def item():
            return "item"  # pragma: no cover

        result = experimental_execute_incrementally(
            cancellation_schema,
            document,
            {"todo": {"id": "1", "items": [item()]}},
            abort_signal=abort_controller.signal,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        iterator = result.subsequent_results

        abort_controller.abort()

        with pytest.raises(AbortError, match="This operation was aborted"):
            await anext(iterator)

    async def cancels_streaming_when_aborted_during_async_iterator_next():
        """Cancels streaming when aborted during async iterator next"""
        abort_controller = AbortController()
        document = parse("{ scalarList @stream(initialCount: 0) }")

        class Source:
            def __init__(self):
                self.next_calls = 0
                self.next_started = Event()
                self.aclose_calls = 0

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self.next_calls:
                    self.next_calls += 1
                    return "banana"
                self.next_started.set()
                await Future()  # never resolves
                raise StopAsyncIteration  # pragma: no cover

            async def aclose(self):
                self.aclose_calls += 1

        source = Source()

        result = await experimental_execute_incrementally(  # type: ignore
            cancellation_schema,
            document,
            {"scalarList": source},
            abort_signal=abort_controller.signal,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        iterator = result.subsequent_results

        # streaming works normally as long as the operation is not aborted
        result1 = await anext(iterator)
        assert result1.formatted == {
            "incremental": [{"items": ["banana"], "id": "0"}],
            "hasNext": True,
        }

        next_task = ensure_future(anext(iterator))
        await source.next_started.wait()

        abort_controller.abort()

        with pytest.raises(AbortError, match="This operation was aborted"):
            await next_task
        assert source.aclose_calls == 1

    async def closes_stream_source_with_sync_aclose_method_on_cancellation():
        """Closes a stream source with a synchronous aclose method on cancellation

        A synchronous aclose method must be called on abnormal stop only,
        and must not be awaited.
        """
        document = parse("{ scalarList @stream(initialCount: 0) }")

        class Source:
            def __init__(self):
                self.next_started = Event()
                self.aclose_calls = 0

            def __aiter__(self):
                return self

            async def __anext__(self):
                self.next_started.set()
                await Future()  # never resolves
                raise StopAsyncIteration  # pragma: no cover

            def aclose(self):
                self.aclose_calls += 1

        source = Source()

        result = await experimental_execute_incrementally(  # type: ignore
            cancellation_schema,
            document,
            {"scalarList": source},
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        iterator = result.subsequent_results

        next_task = ensure_future(anext(iterator))
        await source.next_started.wait()

        next_task.cancel()
        with pytest.raises(CancelledError):
            await next_task
        assert source.aclose_calls == 1

    async def waits_for_async_stream_source_cleanup_before_abort_settles():
        """Waits for async stream source return cleanup before cancellation settles"""
        abort_controller = AbortController()
        document = parse("{ scalarList @stream(initialCount: 0) }")

        class Source:
            def __init__(self):
                self.next_started = Event()
                self.aclose_started = Event()
                self.release_aclose = Event()
                self.aclose_finished = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                self.next_started.set()
                await Future()  # never resolves
                raise StopAsyncIteration  # pragma: no cover

            async def aclose(self):
                self.aclose_started.set()
                await self.release_aclose.wait()
                self.aclose_finished = True

        source = Source()

        result = await experimental_execute_incrementally(  # type: ignore
            cancellation_schema,
            document,
            {"scalarList": source},
            abort_signal=abort_controller.signal,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        iterator = result.subsequent_results

        next_task = ensure_future(anext(iterator))
        await source.next_started.wait()

        abort_controller.abort()
        await source.aclose_started.wait()
        # the rejection must settle only after the source cleanup has settled
        assert not next_task.done()

        source.release_aclose.set()
        with pytest.raises(AbortError, match="This operation was aborted"):
            await next_task
        assert source.aclose_finished

    async def waits_for_deferred_nested_stream_cleanup_before_abort_settles():
        """Waits for async deferred nested stream item cleanup before abort settles"""
        abort_controller = AbortController()
        document = parse(
            """
            query {
              todos @stream(initialCount: 0) {
                id
                ... @defer {
                  author {
                    id
                  }
                  items @stream(initialCount: 0)
                }
              }
            }
            """
        )

        class ItemsSource:
            def __init__(self):
                self.next_started = Event()
                self.aclose_started = Event()
                self.release_aclose = Event()
                self.aclose_finished = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                self.next_started.set()
                await Future()  # never resolves
                raise StopAsyncIteration  # pragma: no cover

            async def aclose(self):
                self.aclose_started.set()
                await self.release_aclose.wait()
                self.aclose_finished = True

        items_source = ItemsSource()
        id_started = Event()
        author_started = Event()

        async def todo_id(_info):
            id_started.set()
            await Future()  # never resolves

        async def author(_info):
            author_started.set()
            await Future()  # never resolves

        class TodosSource:
            def __init__(self):
                self.yielded = False
                self.next_started = Event()

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.yielded:
                    await Future()  # never resolves
                    raise StopAsyncIteration  # pragma: no cover
                self.yielded = True
                self.next_started.set()
                return {
                    "id": todo_id,
                    "author": author,
                    "items": lambda _info: items_source,
                }

        todos_source = TodosSource()

        result = await experimental_execute_incrementally(  # type: ignore
            cancellation_schema,
            document,
            {"todos": todos_source},
            abort_signal=abort_controller.signal,
            enable_early_execution=True,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        iterator = result.subsequent_results

        next_task = ensure_future(anext(iterator))

        await todos_source.next_started.wait()
        await id_started.wait()
        await author_started.wait()
        await items_source.next_started.wait()

        abort_controller.abort()
        await items_source.aclose_started.wait()
        # the rejection must settle only after the nested cleanup has settled
        assert not next_task.done()

        items_source.release_aclose.set()
        with pytest.raises(AbortError, match="This operation was aborted"):
            await next_task
        assert items_source.aclose_finished

    async def cancels_streaming_when_aborted_while_item_promise_is_pending():
        """Cancels streaming when aborted while item promise is pending"""
        abort_controller = AbortController()
        document = parse("{ scalarList @stream(initialCount: 0) }")

        item_future: Future[str] = Future()

        class Source:
            def __init__(self):
                self.done = False
                self.next_started = Event()

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.done:
                    raise StopAsyncIteration  # pragma: no cover
                self.done = True
                self.next_started.set()
                return item_future

        source = Source()

        result = await experimental_execute_incrementally(  # type: ignore
            cancellation_schema,
            document,
            {"scalarList": source},
            abort_signal=abort_controller.signal,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        iterator = result.subsequent_results

        next_task = ensure_future(anext(iterator))
        await source.next_started.wait()

        abort_controller.abort()

        with pytest.raises(AbortError, match="This operation was aborted"):
            await next_task

        # a late resolution of the pending item has no effect any more
        # (the item may have already been cancelled together with its executor)
        if not item_future.cancelled():  # pragma: no branch
            item_future.set_result("value")  # pragma: no cover
        await sleep(0)
        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def cancels_tasks_and_streams_when_aborted_before_initial_execution():
        """Cancels tasks and streams when aborted before initial execution finishes"""
        abort_controller = AbortController()
        document = parse(
            """
            query {
              todo {
                id
                items @stream(initialCount: 0)
                ... @defer {
                  author {
                    id
                  }
                }
              }
              blocker
            }
            """
        )

        blocker_started = Event()
        items_started = Event()

        async def blocker(_info):
            blocker_started.set()
            await Future()  # never resolves

        def items(_info):
            items_started.set()
            return ["a", "b"]

        result_task = ensure_future(
            experimental_execute_incrementally(  # type: ignore
                cancellation_schema,
                document,
                {
                    "blocker": blocker,
                    "todo": {
                        "id": "todo",
                        "items": items,
                        "author": {"id": "author"},
                    },
                },
                abort_signal=abort_controller.signal,
            )
        )

        await items_started.wait()
        await blocker_started.wait()

        abort_controller.abort()

        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ):
            await result_task

    async def cancels_async_stream_source_cleanup_when_aborted_before_initial():
        """Cancels async stream source cleanup when aborted before initial execution

        The operation rejects immediately with an aborted execution error that
        exposes the partial result; consuming the subsequent results of that
        partial result runs the async cleanup and rejects with the abort reason
        only after the cleanup has settled, so that no cleanup coroutine is left
        behind unawaited.
        """
        abort_controller = AbortController()
        document = parse(
            """
            query {
              todo {
                id
                items @stream(initialCount: 0)
              }
              blocker
            }
            """
        )

        class Source:
            def __init__(self):
                self.aclose_started = Event()
                self.release_aclose = Event()
                self.aclose_calls = 0
                self.aclose_finished = False

            def __aiter__(self):
                return self

            async def __anext__(self):  # pragma: no cover
                await Future()  # never resolves
                raise StopAsyncIteration

            async def aclose(self):
                self.aclose_calls += 1
                self.aclose_started.set()
                await self.release_aclose.wait()
                self.aclose_finished = True

        source = Source()
        blocker_started = Event()
        items_started = Event()

        async def blocker(_info):
            blocker_started.set()
            await Future()  # never resolves

        def items(_info):
            items_started.set()
            return source

        result_task = ensure_future(
            experimental_execute_incrementally(  # type: ignore
                cancellation_schema,
                document,
                {"blocker": blocker, "todo": {"id": "todo", "items": items}},
                abort_signal=abort_controller.signal,
            )
        )

        await items_started.wait()
        await blocker_started.wait()

        abort_controller.abort()
        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ) as exc_info:
            await result_task

        # the cleanup runs even if the exposed partial result is not consumed
        await source.aclose_started.wait()
        assert source.aclose_calls == 1
        source.release_aclose.set()
        result = await exc_info.value.aborted_result
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        while not source.aclose_finished:  # noqa: ASYNC110
            await sleep(0)

    async def cancels_pending_stream_item_executors_when_consumer_cancels():
        """Cancels pending stream item executors with deferred work on cancel

        The JavaScript version cancels by calling return() on the iterator while
        next() is still pending; the asyncio analog of such a concurrent consumer
        cancellation is cancelling the task that awaits the pending anext().
        """
        document = parse(
            """
            query {
              todos @stream(initialCount: 0) {
                id
                ... @defer {
                  author {
                    id
                  }
                }
              }
            }
            """
        )

        author_calls = 0

        def author(_info):
            nonlocal author_calls
            author_calls += 1  # pragma: no cover
            return {"id": "author"}  # pragma: no cover

        item_future: Future[Any] = Future()

        class Source:
            def __init__(self):
                self.next_calls = 0
                self.second_next_started = Event()
                self.aclose_calls = 0

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self.next_calls:
                    self.next_calls += 1
                    return item_future
                self.second_next_started.set()
                await Future()  # never resolves
                raise StopAsyncIteration  # pragma: no cover

            async def aclose(self):
                self.aclose_calls += 1

        source = Source()

        result = await experimental_execute_incrementally(  # type: ignore
            cancellation_schema,
            document,
            {"todos": source},
            enable_early_execution=True,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        iterator = result.subsequent_results

        next_task = ensure_future(anext(iterator))
        await source.second_next_started.wait()

        next_task.cancel()
        with pytest.raises(CancelledError):
            await next_task
        assert source.aclose_calls == 1

        # the pending stream item executor was cancelled with its deferred work
        assert item_future.cancelled()
        await sleep(0)
        await sleep(0)
        assert author_calls == 0

    @pytest.mark.timeout(1)
    async def stops_completing_items_when_back_pressured_and_the_consumer_cancels():
        """Stops completing items when the stream queue is back-pressured

        In contrast to GraphQL.js, the next item is already completed when its result
        has to wait for free capacity in the queue.
        """
        completed = 0
        reached_capacity = Event()

        def name(_info):
            nonlocal completed
            completed += 1
            if completed == 101:
                reached_capacity.set()
            return "friend"

        result = experimental_execute_incrementally(
            schema,
            parse("{ friendList @stream { name } }"),
            {"friendList": [{"name": name}] * 110},
            enable_early_execution=True,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        with no_leftovers():
            await wait_for(reached_capacity.wait(), 1)
            for _ in range(5):
                await sleep(0)
            await wait_for(result.subsequent_results.aclose(), 1)
        assert completed == 101

    async def stops_streaming_when_pending_stream_item_is_cancelled():
        """Stops streaming when a pending stream item resolves after cancellation

        In the asyncio implementation, cancelling the consumer also cancels the
        pending stream item of a synchronous source, so that it can no longer
        resolve after the cancellation.
        """
        document = parse("{ scalarList @stream(initialCount: 0) }")

        item_future: Future[str] = Future()

        class Source:
            def __init__(self):
                self.done = False

            def __iter__(self):
                return self

            def __next__(self):
                if self.done:
                    raise StopIteration  # pragma: no cover
                self.done = True
                return item_future

        result = experimental_execute_incrementally(
            cancellation_schema,
            document,
            {"scalarList": lambda _info: Source()},
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        iterator = result.subsequent_results

        next_task = ensure_future(anext(iterator))
        await sleep(0)
        await sleep(0)

        next_task.cancel()
        with pytest.raises(CancelledError):
            await next_task

        # the pending item was cancelled instead of being resolved late
        assert item_future.cancelled()
        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def ignores_repeated_cancellation_attempts_during_incremental_execution():
        """Should ignore repeated cancellation attempts during incremental execution"""
        abort_controller = AbortController()
        document = parse(
            """
            query {
              todo {
                id
                items @stream(initialCount: 0)
                ... @defer {
                  author {
                    id
                  }
                }
              }
            }
            """
        )

        class Source:
            def __init__(self):
                self.next_started = Event()
                self.aclose_calls = 0

            def __aiter__(self):
                return self

            async def __anext__(self):
                self.next_started.set()
                await Future()  # never resolves
                raise StopAsyncIteration  # pragma: no cover

            async def aclose(self):
                self.aclose_calls += 1

        source = Source()
        author_started = Event()

        async def author(_info):
            author_started.set()
            await Future()  # never resolves

        result = await experimental_execute_incrementally(  # type: ignore
            cancellation_schema,
            document,
            {"todo": {"id": "todo", "items": lambda _info: source, "author": author}},
            abort_signal=abort_controller.signal,
            enable_early_execution=True,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        iterator = result.subsequent_results

        next_task = ensure_future(anext(iterator))
        await author_started.wait()
        await source.next_started.wait()

        abort_controller.abort()

        with pytest.raises(AbortError, match="This operation was aborted"):
            await next_task

        # follow-up requests just finish the iteration
        with pytest.raises(StopAsyncIteration):
            await anext(iterator)
        assert source.aclose_calls == 1

        # repeated cancellation attempts have no further effect
        abort_controller.abort()
        await sleep(0)
        assert source.aclose_calls == 1
