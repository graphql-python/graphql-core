"""Tests for cancelling execution via an abort signal."""

from __future__ import annotations

import asyncio
import sys
from asyncio import (
    CancelledError,
    Event,
    Future,
    current_task,
    ensure_future,
    gather,
    get_running_loop,
    sleep,
    wait_for,
)
from collections.abc import AsyncIterator, Awaitable
from contextlib import suppress
from inspect import CORO_CLOSED, getcoroutinestate
from typing import TYPE_CHECKING, Any

import anyio
import pytest

from graphql import (
    GraphQLField,
    GraphQLInterfaceType,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
    assert_interface_type,
    assert_object_type,
    build_schema,
)
from graphql.execution import (
    AbortedGraphQLExecutionError,
    ExecutionHooks,
    ExecutionResult,
    Executor,
    ExperimentalIncrementalExecutionResults,
    execute,
    execute_sync,
    experimental_execute_incrementally,
    subscribe,
)
from graphql.language import parse
from graphql.pyutils import AbortController, AbortError, is_awaitable

from ..fixtures import no_leftovers

if TYPE_CHECKING:
    from types import TracebackType

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.filterwarnings("ignore:coroutine .* was never awaited:RuntimeWarning"),
    pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning"),
]


schema = build_schema(
    """
    type Todo {
      id: ID
      items: [String]
      author: User
    }

    type User {
      id: ID
      name: String
    }

    type Query {
      todo: Todo
      nonNullableTodo: Todo!
      blocker: String
      aborter: String
    }

    type Mutation {
      foo: String
      bar: String
    }

    type Subscription {
      foo: String
    }
    """
)


def traceback_entries(error: BaseException) -> list[TracebackType]:
    entries = []
    traceback = error.__traceback__
    while traceback:
        entries.append(traceback)
        traceback = traceback.tb_next
    return entries


def must_not_be_called(*_args, **_kwargs):
    pytest.fail("Should not be called")  # pragma: no cover


def subscribe_to_foo(foo, abort_signal=None):
    return subscribe(
        schema,
        parse("subscription { foo }"),
        root_value={"foo": foo},
        abort_signal=abort_signal,
    )


class PendingSource:
    """An async iterator that yields the given items and then stays pending."""

    def __init__(self, *items: Any) -> None:
        self.items = list(items)
        self.pulls = self.closed = 0
        self.pulling = Event()
        self.pending: Future[Any] = get_running_loop().create_future()

    def __aiter__(self) -> PendingSource:
        return self

    async def __anext__(self) -> Any:
        self.pulls += 1
        if self.items:
            return self.items.pop(0)
        self.pulling.set()
        return await self.pending

    async def aclose(self) -> None:
        self.closed += 1

    def exhaust(self) -> None:
        self.pending.set_exception(StopAsyncIteration())


class LateSource(PendingSource):
    """An async iterator that yields a late item when its pending pull is cancelled."""

    def __init__(self, late_item: Any) -> None:
        super().__init__()
        self.late_item = late_item

    async def __anext__(self) -> Any:
        if self.pulls:
            raise StopAsyncIteration
        try:
            return await super().__anext__()
        except CancelledError:
            return self.late_item


async def expect_pending_list_cleanup(cause: str) -> None:
    observed = Event()

    async def late_item() -> str:
        observed.set()
        raise RuntimeError("late item")

    controller = AbortController()
    coroutine = late_item()
    items = LateSource(coroutine)

    async def required(_info) -> str:
        await items.pulling.wait()
        if cause == "sibling failure":
            raise RuntimeError("required")
        controller.abort()
        return "ok"

    with no_leftovers():
        result = execute(
            build_schema("type Query { items: [String!] required: String! }"),
            parse("{ items required }"),
            {"items": items, "required": required},
            abort_signal=controller.signal if cause != "sibling failure" else None,
        )
        assert isinstance(result, Awaitable)
        if cause == "sibling failure":
            result = await wait_for(result, 1)
            assert isinstance(result, ExecutionResult)
            assert result.data is None
            assert result.errors
            # The list goes on, since it is not noticed that it has been cancelled.
            assert [error.path for error in result.errors] == [
                ["items", 0],
                ["required"],
            ]
        else:
            with pytest.raises(
                AbortedGraphQLExecutionError, match="This operation was aborted"
            ):
                await wait_for(result, 1)
        for _ in range(5):
            await sleep(0)
    # after an external abort, the late item is closed without being started
    assert observed.is_set() is (cause == "sibling failure")
    assert getcoroutinestate(coroutine) == CORO_CLOSED
    assert items.pulls == 1
    assert items.closed == (0 if cause == "sibling failure" else 1)


async def expect_unpublished_work_closed(source: str) -> None:
    async def author(_info) -> Any:
        started.set()
        try:
            await Event().wait()
        finally:
            events.append("author")

    items = PendingSource()
    started = Event()
    events: list[str] = []
    row = {"items": items, "author": author}
    result = experimental_execute_incrementally(
        build_schema(
            """
            type Query { row: Row rows: [Row] }
            type Row { items: [String] author: Author }
            type Author { name: String }
            """
        ),
        parse(source),
        {"row": row, "rows": [row]},
        enable_early_execution=True,
        hooks=ExecutionHooks(async_work_finished=lambda _info: events.append("hook")),
    )
    assert isinstance(result, ExperimentalIncrementalExecutionResults)
    with no_leftovers():
        # let the eager parent finish while the nested stream is waiting
        await wait_for(gather(items.pulling.wait(), started.wait()), 1)
        await sleep(0)
        assert items.pulls == 1
        await wait_for(result.subsequent_results.aclose(), 1)
        assert (items.pulls, items.closed) == (1, 1)
        assert events == ["author", "hook"]


async def expect_nulled_rows_closed(selection: str) -> None:
    loop = get_running_loop()

    class Row:
        def __init__(self) -> None:
            self.items = PendingSource()
            self.required = loop.create_future()

        async def fail(self) -> None:
            await wait_for(self.items.pulling.wait(), 1)
            self.required.set_result(None)
            for _ in range(20):
                await sleep(0)

    first, second = Row(), Row()
    later, blocker = loop.create_future(), loop.create_future()
    finished: list[int] = []

    result = experimental_execute_incrementally(
        build_schema(
            """
            type Query { rows: [Row] blocker: String }
            type Row { items: [String] required: String! }
            """
        ),
        parse(f"{{ rows {{ required {selection} }} blocker }}"),
        {"rows": [first, later], "blocker": blocker},
        enable_early_execution=True,
        hooks=ExecutionHooks(
            async_work_finished=lambda _info: finished.append(
                first.items.closed + second.items.closed
            )
        ),
    )
    assert isinstance(result, Awaitable)
    with no_leftovers():
        task = ensure_future(result)
        await first.fail()
        assert (first.items.pulls, first.items.closed) == (1, 1)
        later.set_result(second)
        await second.fail()
        assert (second.items.pulls, second.items.closed) == (1, 1)
        blocker.set_result("ok")
        assert await wait_for(task, 1) == (
            {"rows": [None, None], "blocker": "ok"},
            [
                {
                    "message": "Cannot return null"
                    " for non-nullable field Row.required.",
                    "locations": [(1, 10)],
                    "path": ["rows", index, "required"],
                }
                for index in range(2)
            ],
        )
        await sleep(0)
        assert finished == [2]
    assert (first.items.closed, second.items.closed) == (1, 1)


async def expect_deferred_resolver_stopped(source: str) -> None:
    controller = AbortController()
    started, finished = Event(), Event()

    async def late_author() -> Any:  # pragma: no cover
        return {"name": must_not_be_called}

    def author(_info) -> Any:
        controller.abort()
        started.set()
        return late_author()

    async def blocker(_info) -> None:  # pragma: no cover
        await finished.wait()

    result = experimental_execute_incrementally(
        schema,
        parse(source),
        {"blocker": blocker, "todo": {"id": "1", "author": author}},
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


async def expect_late_list_tracked(source: str) -> None:
    loop = get_running_loop()
    late: Future[Any] = loop.create_future()
    item: Future[str] = loop.create_future()
    finished = Event()
    list_type = "[[String]]" if source == "list item" else "[String]"
    result = execute(
        build_schema(f"type Query {{ late: {list_type} required: String! }}"),
        parse("{ late required }"),
        {"late": [late] if source == "list item" else late, "required": None},
        hooks=ExecutionHooks(async_work_finished=lambda _info: finished.set()),
    )
    late.set_result([item])
    await sleep(0)
    await sleep(0)
    assert not finished.is_set()
    item.set_result("done")
    await wait_for(finished.wait(), 1)
    assert result == (
        None,
        [
            {
                "message": "Cannot return null for non-nullable field Query.required.",
                "locations": [(1, 8)],
                "path": ["required"],
            }
        ],
    )


async def expect_list_discarded_on_abort(source: str) -> None:
    loop = get_running_loop()
    late: Future[Any] = loop.create_future()

    async def item() -> str:  # pragma: no cover
        pytest.fail("Should not be started")

    coroutine = item()

    controller = AbortController()
    list_type = "[[String]]" if source == "list item" else "[String]"
    result = execute(
        build_schema(f"type Query {{ late: {list_type} }}"),
        parse("{ late }"),
        {"late": [late] if source == "list item" else late},
        abort_signal=controller.signal,
    )
    assert isinstance(result, Awaitable)
    task = ensure_future(result)
    await sleep(0)
    late.set_result([coroutine])
    controller.abort()
    with pytest.raises(AbortedGraphQLExecutionError):
        await task
    await sleep(0)
    assert getcoroutinestate(coroutine) == CORO_CLOSED


def describe_abort_controller():
    def signal_is_not_aborted_initially():
        signal = AbortController().signal
        assert signal.aborted is False
        assert signal.reason is None

    def abort_sets_aborted_and_reason():
        controller = AbortController()
        controller.abort("Aborted")
        assert controller.signal.aborted is True
        assert controller.signal.reason == "Aborted"

    def abort_uses_a_default_reason_when_none_is_given():
        controller = AbortController()
        controller.abort()
        assert controller.signal.aborted is True
        assert isinstance(controller.signal.reason, AbortError)
        assert str(controller.signal.reason) == "This operation was aborted"

    def aborting_more_than_once_keeps_the_first_reason():
        controller = AbortController()
        controller.abort("first")
        controller.abort("second")
        assert controller.signal.reason == "first"

    async def signal_can_be_awaited_until_aborted():
        controller = AbortController()
        task = ensure_future(controller.signal.wait())
        await sleep(0)
        assert not task.done()
        controller.abort("Aborted")
        assert await task == "Aborted"


def describe_execute_cancellation():
    def describe_cancelling_unpublished_nested_work():
        async def closes_nested_work_in_a_buffered_stream_item():
            await expect_unpublished_work_closed(
                "{ rows @stream { items @stream ... @defer { author { name } } } }"
            )

        async def closes_nested_work_in_a_deferred_fragment():
            await expect_unpublished_work_closed(
                "{ ... @defer { row {"
                " items @stream ... @defer { author { name } } } } }"
            )

    async def keeps_a_published_nested_stream_running_when_the_outer_stream_fails():
        loop = get_running_loop()
        fail_rows, item = loop.create_future(), loop.create_future()

        async def rows(_info):
            yield {"items": [item]}
            await fail_rows

        result = experimental_execute_incrementally(
            build_schema("type Query { rows: [Row] } type Row { items: [String] }"),
            parse("{ rows @stream { items @stream } }"),
            {"rows": rows},
            enable_early_execution=True,
        )
        assert isinstance(result, Awaitable)
        result = await wait_for(result, 1)
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        results = result.subsequent_results
        with no_leftovers():
            # publish the row and its nested stream
            await wait_for(anext(results), 1)
            fail_rows.set_exception(RuntimeError("outer stream failed"))
            # deliver the outer stream error
            failed = await wait_for(anext(results), 1)
            assert failed.completed
            assert failed.completed[0].errors
            item.set_result("item")
            assert (await wait_for(anext(results), 1)).formatted == {
                "incremental": [{"id": "1", "items": ["item"]}],
                "completed": [{"id": "1"}],
                "hasNext": False,
            }

    async def closes_the_nested_stream_of_a_buffered_row_when_an_earlier_row_fails():
        loop = get_running_loop()
        first_item, second_row = loop.create_future(), loop.create_future()
        items = PendingSource()
        result = experimental_execute_incrementally(
            build_schema("type Query { rows: [Row!] } type Row { items: [String] }"),
            parse("{ rows @stream { items @stream } }"),
            {"rows": [{"items": [first_item]}, second_row, {"items": items}]},
            enable_early_execution=True,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        results = result.subsequent_results
        with no_leftovers():
            await wait_for(items.pulling.wait(), 1)
            # only the first row can be delivered
            await wait_for(anext(results), 1)

            second_row.set_exception(RuntimeError("second row failed"))
            failed = await wait_for(anext(results), 1)
            assert failed.completed
            assert items.closed == 1

            first_item.set_result("item")
            assert (await wait_for(anext(results), 1)).formatted == {
                "incremental": [{"id": "1", "items": ["item"]}],
                "completed": [{"id": "1"}],
                "hasNext": False,
            }

    async def stops_a_pending_stream_item_when_its_source_iterator_throws():
        async def row() -> Any:
            started.set()
            with suppress(CancelledError):
                await Event().wait()
            return {"name": must_not_be_called}

        async def rows(_info):
            yield row()
            await started.wait()
            raise RuntimeError("source failed")

        started = Event()

        result = experimental_execute_incrementally(
            build_schema("type Query { rows: [Row] } type Row { name: String }"),
            parse("{ rows @stream { name } }"),
            {"rows": rows},
            enable_early_execution=True,
        )
        assert isinstance(result, Awaitable)
        result = await wait_for(result, 1)
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        with no_leftovers():
            for _ in range(5):
                await sleep(0)
            assert (await wait_for(anext(result.subsequent_results), 1)).formatted == {
                "completed": [
                    {
                        "id": "0",
                        "errors": [
                            {
                                "message": "source failed",
                                "locations": [{"line": 1, "column": 3}],
                                "path": ["rows"],
                            }
                        ],
                    }
                ],
                "hasNext": False,
            }

    def describe_cancellation_during_deferred_resolver_startup():
        async def stops_a_resolver_deferred_inside_an_object():
            await expect_deferred_resolver_stopped(
                "{ blocker todo { ... @defer { author { name } } ... @defer { id } } }"
            )

        async def stops_a_resolver_deferred_at_the_root():
            await expect_deferred_resolver_stopped(
                "{ blocker ... @defer { todo { author { name } } }"
                " ... @defer { todo { id } } }"
            )

    async def skips_remaining_deferred_groups_after_a_resolver_cancels_execution():
        controller = AbortController()
        finished = Event()

        def author(_info) -> None:
            controller.abort()

        async def blocker(_info) -> None:  # pragma: no cover
            await finished.wait()

        result = experimental_execute_incrementally(
            schema,
            parse(
                """
                {
                  blocker
                  ... @defer { todo { author { name } } }
                  ... @defer { todo { id } }
                }
                """
            ),
            {"blocker": blocker, "todo": {"author": author, "id": must_not_be_called}},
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

    def skips_remaining_sibling_resolvers_after_a_field_cancels_execution():
        controller = AbortController()

        def aborter(_info) -> str:
            controller.abort()
            return "done"

        with pytest.raises(AbortedGraphQLExecutionError) as exc_info:
            execute(
                schema,
                parse("{ aborter blocker unknownField }"),
                {"aborter": aborter, "blocker": must_not_be_called},
                abort_signal=controller.signal,
            )
        assert exc_info.value.aborted_result == (
            {"aborter": "done", "blocker": None},
            [{"message": "Aborted!", "locations": [(1, 11)], "path": ["blocker"]}],
        )

    def nulls_the_parent_when_a_non_null_field_is_skipped_after_cancellation():
        controller = AbortController()

        def aborter(_info) -> str:
            controller.abort()
            return "done"

        with pytest.raises(AbortedGraphQLExecutionError) as exc_info:
            execute(
                schema,
                parse("{ aborter nonNullableTodo { id } }"),
                {"aborter": aborter, "nonNullableTodo": must_not_be_called},
                abort_signal=controller.signal,
            )
        assert exc_info.value.aborted_result == (
            None,
            [
                {
                    "message": "Aborted!",
                    "locations": [(1, 11)],
                    "path": ["nonNullableTodo"],
                }
            ],
        )

    @pytest.mark.parametrize("kind", ["synchronous", "asynchronous"])
    async def preserves_completed_mutation_fields_on_the_abort_error(kind):
        controller = AbortController()
        reason = RuntimeError("cancelled")

        async def foo(_info) -> str:
            return "saved"

        def bar(_info) -> str:
            controller.abort(reason)
            return "done"

        async def execute_mutation() -> Any:
            result = execute(
                schema,
                parse("mutation { foo bar skipped: foo }"),
                {"foo": "saved" if kind == "synchronous" else foo, "bar": bar},
                abort_signal=controller.signal,
            )
            assert kind == "asynchronous"
            assert isinstance(result, Awaitable)
            return await wait_for(result, 1)

        with pytest.raises(AbortedGraphQLExecutionError, match="cancelled") as exc_info:
            await execute_mutation()
        assert exc_info.value.__cause__ is reason
        aborted_result = exc_info.value.aborted_result
        if is_awaitable(aborted_result):
            aborted_result = await wait_for(aborted_result, 1)
        assert aborted_result == (
            {"foo": "saved", "bar": "done", "skipped": None},
            [{"message": "Aborted!", "locations": [(1, 20)], "path": ["skipped"]}],
        )

    def skips_the_subscription_source_resolver_when_setup_starts_after_abort():
        controller = AbortController()
        controller.abort(RuntimeError("cancelled before setup"))
        result = subscribe(
            schema,
            parse("subscription { foo }"),
            {"foo": must_not_be_called},
            abort_signal=controller.signal,
        )
        assert result == (
            None,
            [
                {
                    "message": "cancelled before setup",
                    "locations": [(1, 16)],
                    "path": ["foo"],
                }
            ],
        )

    async def completes_the_execution_normally_when_never_aborted():
        abort_controller = AbortController()
        document = parse("{ todo { id } }")

        async def todo(_info):
            return {"id": "1"}

        awaitable_result = execute(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"todo": todo},
        )
        assert isinstance(awaitable_result, Awaitable)

        result = await awaitable_result
        assert result == ({"todo": {"id": "1"}}, None)

    async def stops_the_execution_when_aborted_during_object_field_completion():
        abort_controller = AbortController()
        document = parse(
            """
      query {
        todo {
          id
          author {
            id
          }
        }
      }
    """
        )

        async def todo(_info):
            # never reached: a triggered abort signal cancels this resolver
            # before its body runs (unlike the eager resolvers in graphql-js)
            return {  # pragma: no cover
                "id": "1",
                "author": must_not_be_called,
            }

        awaitable_result = execute(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"todo": todo},
        )
        assert isinstance(awaitable_result, Awaitable)

        abort_controller.abort()

        # Unlike graphql-js, which resolves to a partial response with a located
        # error, an aborted operation is rejected with an aborted execution error
        # that exposes the partial response.
        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ):
            await awaitable_result

    async def provides_access_to_the_abort_signal_within_resolvers():
        abort_controller = AbortController()
        document = parse(
            """
      query {
        todo {
          id
        }
      }
    """
        )

        started = Event()
        seen_signal = None

        async def hanging_async_fn():
            await Future()  # will never resolve  # pragma: no cover

        # Contrary to JavaScript, where the abort signal is passed as an additional
        # argument to the resolvers, in GraphQL-core it is available via the resolve
        # info, just like the context value.
        def resolve_id(info):
            nonlocal seen_signal
            seen_signal = info.abort_signal
            started.set()
            return hanging_async_fn()

        awaitable_result = execute(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"todo": {"id": resolve_id}},
        )
        assert isinstance(awaitable_result, Awaitable)

        # Abort only once the resolver is in flight, so that it has had a chance to
        # access the abort signal via the resolve info.
        task = ensure_future(awaitable_result)
        await started.wait()
        abort_controller.abort()

        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ):
            await task

        assert seen_signal is abort_controller.signal

    async def stops_the_execution_when_aborted_during_completion_with_custom_error():
        abort_controller = AbortController()
        document = parse(
            """
      query {
        todo {
          id
          author {
            id
          }
        }
      }
    """
        )

        async def todo(_info):
            # never reached: a triggered abort signal cancels this resolver
            # before its body runs (unlike the eager resolvers in graphql-js)
            return {  # pragma: no cover
                "id": "1",
                "author": must_not_be_called,
            }

        awaitable_result = execute(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"todo": todo},
        )
        assert isinstance(awaitable_result, Awaitable)

        custom_error = RuntimeError("Custom abort error")
        abort_controller.abort(custom_error)

        with pytest.raises(
            AbortedGraphQLExecutionError, match="Custom abort error"
        ) as exc_info:
            await awaitable_result
        assert exc_info.value.__cause__ is custom_error

    async def stops_the_execution_when_aborted_before_cancellation_is_wired():
        abort_controller = AbortController()
        document = parse(
            """
      query {
        blocker
      }
    """
        )

        custom_error = RuntimeError("Custom abort error")

        def blocker(_info):
            abort_controller.abort(custom_error)
            return Future()  # will never be resolved

        awaitable_result = execute(
            build_schema("type Query { blocker: String }"),
            document,
            abort_signal=abort_controller.signal,
            root_value={"blocker": blocker},
        )
        assert isinstance(awaitable_result, Awaitable)

        with pytest.raises(
            AbortedGraphQLExecutionError, match="Custom abort error"
        ) as exc_info:
            await awaitable_result
        assert exc_info.value.__cause__ is custom_error

    async def stops_the_execution_when_aborted_with_a_custom_string_reason():
        # GraphQL-core-specific: unlike graphql-js (which can reject with any
        # value), a non-exception abort reason is surfaced as an
        # "unexpected error value".
        abort_controller = AbortController()
        document = parse("{ todo { id } }")
        abort_controller.abort("Custom abort error message")

        with pytest.raises(
            TypeError, match="Unexpected error value: 'Custom abort error message'"
        ):
            execute(
                schema,
                document,
                abort_signal=abort_controller.signal,
                root_value={"todo": must_not_be_called},
            )

    async def rejects_with_aborted_execution_error_while_initial_result_is_pending():
        abort_controller = AbortController()
        abort_reason = RuntimeError("Custom abort error")
        field_value: Future[str] = Future()
        field_started = Event()
        document = parse(
            """
      query {
        blocker
      }
    """
        )

        def blocker(_info):
            field_started.set()
            return field_value

        awaitable_result = execute(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"blocker": blocker},
        )
        assert isinstance(awaitable_result, Awaitable)

        task = ensure_future(awaitable_result)
        await field_started.wait()
        abort_controller.abort(abort_reason)

        with pytest.raises(
            AbortedGraphQLExecutionError, match="Custom abort error"
        ) as exc_info:
            await task
        caught_error = exc_info.value
        assert caught_error.__cause__ is abort_reason

        aborted_result = caught_error.aborted_result
        assert is_awaitable(aborted_result)

        # Unlike graphql-js, where the partial result only settles once the pending
        # resolver does, the pending resolver is cancelled on abort, so the partial
        # result settles right away, with the abort reason as located field error
        # instead of a generic "Aborted!" error.
        result = await aborted_result
        assert result == (
            {"blocker": None},
            [
                {
                    "message": "Custom abort error",
                    "locations": [(3, 9)],
                    "path": ["blocker"],
                }
            ],
        )

    async def raises_with_a_completed_result_in_the_atypical_internal_abort_case():
        abort_controller = AbortController()
        abort_reason = RuntimeError("Custom abort error")
        document = parse(
            """
      query {
        aborter
      }
    """
        )

        def aborter(_info):
            abort_controller.abort(abort_reason)
            return "done"

        # The abort happens during otherwise synchronous execution, so the aborted
        # execution error is raised synchronously and exposes the already completed
        # result as a plain value.
        with pytest.raises(
            AbortedGraphQLExecutionError, match="Custom abort error"
        ) as exc_info:
            execute(
                schema,
                document,
                abort_signal=abort_controller.signal,
                root_value={"aborter": aborter},
            )
        caught_error = exc_info.value
        assert caught_error.__cause__ is abort_reason
        aborted_result = caught_error.aborted_result
        assert not is_awaitable(aborted_result)
        assert aborted_result == ({"aborter": "done"}, None)

    async def raises_the_aborted_execution_error_while_incremental_result_is_pending():
        abort_controller = AbortController()
        abort_reason = RuntimeError("Custom abort error")
        delayed_aborter: Future[str] = Future()
        field_started = Event()
        document = parse(
            """
      query {
        todo {
          id
          ... @defer {
            items
          }
        }
        aborter
      }
    """
        )

        def aborter(_info):
            field_started.set()
            return delayed_aborter

        execution_result = experimental_execute_incrementally(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={
                "aborter": aborter,
                "todo": {"id": "1", "items": ["a"]},
            },
        )
        assert isinstance(execution_result, Awaitable)

        task = ensure_future(execution_result)
        await field_started.wait()
        abort_controller.abort(abort_reason)

        with pytest.raises(
            AbortedGraphQLExecutionError, match="Custom abort error"
        ) as exc_info:
            await task
        caught_error = exc_info.value
        assert caught_error.__cause__ is abort_reason

        aborted_result = caught_error.aborted_result
        assert is_awaitable(aborted_result)
        result = await aborted_result
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        assert result.initial_result.data == {"todo": {"id": "1"}, "aborter": None}

        # closing the exposed subsequent results stream cleans up incremental work
        with pytest.raises(RuntimeError, match="Custom abort error"):
            await anext(result.subsequent_results)

    async def finishes_a_stream_discarded_with_pending_initial_result_of_execute_sync():
        async def item() -> str:  # pragma: no cover
            pytest.fail("Should not be started")

        async def blocker(_info) -> str:
            return "done"  # pragma: no cover

        coroutine = item()
        finished = Event()
        with no_leftovers():
            with pytest.raises(RuntimeError, match="failed to complete synchronously"):
                execute_sync(
                    schema,
                    parse("{ todo { items @stream } blocker }"),
                    {"todo": {"items": [coroutine]}, "blocker": blocker},
                    hooks=ExecutionHooks(
                        async_work_finished=lambda _info: finished.set()
                    ),
                    check_sync=True,
                )
            await wait_for(finished.wait(), 1)
        assert getcoroutinestate(coroutine) == CORO_CLOSED

    async def preserves_a_caller_abort_and_partial_incremental_result_in_execute_sync():
        controller = AbortController()
        reason = RuntimeError("caller stopped")

        def aborter(_info) -> str:
            controller.abort(reason)
            return "done"

        with pytest.raises(AbortedGraphQLExecutionError) as exc_info:
            execute_sync(
                schema,
                parse("{ todo { items @stream } aborter }"),
                {"todo": {"items": ["item"]}, "aborter": aborter},
                abort_signal=controller.signal,
            )
        assert exc_info.value.__cause__ is reason
        aborted_result = exc_info.value.aborted_result
        assert isinstance(aborted_result, ExperimentalIncrementalExecutionResults)
        assert aborted_result.initial_result.formatted == {
            "data": {"todo": {"items": []}, "aborter": "done"},
            "pending": [{"id": "0", "path": ["todo", "items"]}],
            "hasNext": True,
        }
        await aborted_result.subsequent_results.aclose()

    async def does_not_wrap_aborts_after_the_initial_result():
        abort_controller = AbortController()
        deferred_items: Future[list[str]] = Future()
        document = parse(
            """
      query {
        todo {
          id
          ... @defer {
            items
          }
        }
      }
    """
        )

        result = experimental_execute_incrementally(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"todo": {"id": "1", "items": lambda _info: deferred_items}},
            enable_early_execution=True,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        iterator = result.subsequent_results
        abort_controller.abort()

        with pytest.raises(AbortError, match="This operation was aborted") as exc_info:
            await anext(iterator)
        assert not isinstance(exc_info.value, AbortedGraphQLExecutionError)

    async def stops_the_execution_when_aborted_during_nested_object_completion():
        abort_controller = AbortController()
        document = parse(
            """
      query {
        todo {
          id
          author {
            id
          }
        }
      }
    """
        )

        async def author(_info):
            # never reached: the resolver is cancelled before its body runs
            return must_not_be_called  # pragma: no cover

        awaitable_result = execute(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={
                "todo": {
                    "id": "1",
                    "author": author,
                }
            },
        )
        assert isinstance(awaitable_result, Awaitable)

        abort_controller.abort()

        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ):
            await awaitable_result

    async def stops_the_execution_when_aborted_despite_a_hanging_resolver():
        abort_controller = AbortController()
        document = parse(
            """
      query {
        todo {
          id
          author {
            id
          }
        }
      }
    """
        )

        started = Event()

        async def todo(_info):
            started.set()
            await Future()  # will never resolve

        awaitable_result = execute(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"todo": todo},
        )
        assert isinstance(awaitable_result, Awaitable)

        # Abort only once the resolver is actually in flight, so that cancellation
        # must interrupt the hanging resolver instead of being caught up front.
        task = ensure_future(awaitable_result)
        await started.wait()
        abort_controller.abort()

        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ):
            await task

    async def stops_the_execution_when_aborted_despite_a_hanging_item():
        abort_controller = AbortController()
        document = parse(
            """
      query {
        todo {
          id
          items
        }
      }
    """
        )

        def todo(_info):
            return {
                "id": "1",
                "items": [Future()],  # will never resolve
            }

        awaitable_result = execute(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"todo": todo},
        )
        assert isinstance(awaitable_result, Awaitable)

        abort_controller.abort()

        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ):
            await awaitable_result

    async def stops_the_execution_when_aborted_during_promised_list_item_completion():
        abort_controller = AbortController()
        document = parse(
            """
      query {
        todo {
          items
        }
      }
    """
        )

        item_future: Future[str] = Future()
        started = Event()

        def items(_info):
            started.set()
            return [item_future]

        awaitable_result = execute(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"todo": {"items": items}},
        )
        assert isinstance(awaitable_result, Awaitable)

        task = ensure_future(awaitable_result)
        await started.wait()
        await sleep(0)
        abort_controller.abort()
        item_future.set_result("value")

        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ):
            await task

    async def stops_the_execution_when_aborted_despite_a_hanging_async_item():
        abort_controller = AbortController()
        document = parse(
            """
      query {
        todo {
          id
          items
        }
      }
    """
        )

        async def items(_info):
            # never reached: the iterator is cancelled before its body runs
            yield await Future()  # will never resolve  # pragma: no cover

        def todo(_info):
            return {"id": "1", "items": items}

        awaitable_result = execute(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"todo": todo},
        )
        assert isinstance(awaitable_result, Awaitable)

        abort_controller.abort()

        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ):
            await awaitable_result

    async def stops_resolving_abstract_types_after_aborting():
        abort_controller = AbortController()

        resolve_type_future: Future[str] = Future()
        resolve_type_started = Event()

        def resolve_type(_value, _info, _type):
            resolve_type_started.set()
            return resolve_type_future

        node_interface = GraphQLInterfaceType(
            "Node",
            {"id": GraphQLField(GraphQLString)},
            resolve_type=resolve_type,
        )
        user_type = GraphQLObjectType(
            "User",
            {"id": GraphQLField(GraphQLString)},
            interfaces=[node_interface],
        )
        interface_schema = GraphQLSchema(
            query=GraphQLObjectType(
                "Query",
                {
                    "node": GraphQLField(
                        node_interface, resolve=lambda *_args: {"id": "1"}
                    )
                },
            ),
            types=[user_type],
        )

        document = parse("{ node { id } }")

        awaitable_result = execute(
            interface_schema, document, abort_signal=abort_controller.signal
        )
        assert isinstance(awaitable_result, Awaitable)

        task = ensure_future(awaitable_result)
        await resolve_type_started.wait()
        abort_controller.abort()
        resolve_type_future.set_result("User")

        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ):
            await task

    async def stops_resolving_is_type_of_after_aborting():
        abort_controller = AbortController()

        is_type_of_future: Future[bool] = Future()
        is_type_of_started = Event()

        def is_type_of(_value, _info):
            is_type_of_started.set()
            return is_type_of_future

        todo_type = GraphQLObjectType(
            "Todo",
            {"id": GraphQLField(GraphQLString)},
            is_type_of=is_type_of,
        )
        is_type_of_schema = GraphQLSchema(
            query=GraphQLObjectType(
                "Query",
                {"todo": GraphQLField(todo_type, resolve=lambda *_args: {"id": "1"})},
            )
        )

        document = parse("{ todo { id } }")

        awaitable_result = execute(
            is_type_of_schema, document, abort_signal=abort_controller.signal
        )
        assert isinstance(awaitable_result, Awaitable)

        task = ensure_future(awaitable_result)
        await is_type_of_started.wait()
        abort_controller.abort()
        is_type_of_future.set_result(True)

        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ):
            await task

    async def stops_the_execution_when_aborted_despite_a_hanging_iterator_no_close():
        # Like the hanging async item test, but the async iterator has no aclose()
        # method, so the cancellable wrapper has nothing to forward the close to.
        abort_controller = AbortController()
        document = parse(
            """
      query {
        todo {
          id
          items
        }
      }
    """
        )

        started = Event()
        hanging: Future[str] = Future()

        class Items:
            def __aiter__(self):
                return self

            def __anext__(self):
                started.set()
                return hanging  # will never resolve; the iterator has no aclose()

        def todo(_info):
            return {"id": "1", "items": Items()}

        awaitable_result = execute(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"todo": todo},
        )
        assert isinstance(awaitable_result, Awaitable)

        # Abort only once the iterator is actually in flight, so the cancellable
        # wrapper closes a source that has no aclose() method.
        task = ensure_future(awaitable_result)
        await started.wait()
        abort_controller.abort()

        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ):
            await task

    async def stops_the_execution_when_aborted_with_proper_null_bubbling():
        abort_controller = AbortController()
        document = parse(
            """
      query {
        nonNullableTodo {
          id
          author {
            id
          }
        }
      }
    """
        )

        async def non_nullable_todo(_info):
            # never reached: a triggered abort signal cancels this resolver
            # before its body runs (unlike the eager resolvers in graphql-js)
            return {  # pragma: no cover
                "id": "1",
                "author": must_not_be_called,
            }

        awaitable_result = execute(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"nonNullableTodo": non_nullable_todo},
        )
        assert isinstance(awaitable_result, Awaitable)

        abort_controller.abort()

        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ):
            await awaitable_result

    async def suppresses_sibling_errors_after_a_non_null_error_bubbles():
        boom_future: Future[str] = Future()
        side_future: Future[str] = Future()

        parent_type = GraphQLObjectType(
            "Parent",
            {
                "boom": GraphQLField(
                    GraphQLNonNull(GraphQLString), resolve=lambda *_args: boom_future
                ),
                "side": GraphQLField(GraphQLString, resolve=lambda *_args: side_future),
            },
        )
        bubble_schema = GraphQLSchema(
            query=GraphQLObjectType(
                "Query",
                {
                    "parent": GraphQLField(parent_type, resolve=lambda *_args: {}),
                    "other": GraphQLField(GraphQLString, resolve=lambda *_args: "ok"),
                },
            )
        )

        document = parse("{ parent { boom side } other }")
        awaitable_result = execute(bubble_schema, document)
        assert isinstance(awaitable_result, Awaitable)
        task = ensure_future(awaitable_result)

        boom_future.set_exception(RuntimeError("boom"))
        # wait for boom to bubble up
        for _ in range(3):
            await sleep(0)
        side_future.set_exception(RuntimeError("side"))

        result = await task
        assert result == (
            {"parent": None, "other": "ok"},
            [
                {
                    "message": "boom",
                    "locations": [(1, 12)],
                    "path": ["parent", "boom"],
                }
            ],
        )

    async def closes_a_late_list_below_a_nulled_parent_while_a_field_is_pending():
        """Closes a late list below a nulled parent while another field is pending"""
        loop = get_running_loop()
        late, blocker = loop.create_future(), loop.create_future()
        items = PendingSource()
        result = execute(
            build_schema(
                "type Query { branch: Branch blocker: String }"
                " type Branch { items: [String] required: String! }"
            ),
            parse("{ branch { items required } blocker }"),
            {"branch": {"items": late}, "blocker": blocker},
        )
        assert isinstance(result, Awaitable)
        with no_leftovers():
            task = ensure_future(result)
            late.set_result(items)
            for _ in range(5):
                await sleep(0)
            assert (items.pulls, items.closed) == (0, 1)
            blocker.set_result("ok")
            assert await wait_for(task, 1) == (
                {"branch": None, "blocker": "ok"},
                [
                    {
                        "message": "Cannot return null"
                        " for non-nullable field Branch.required.",
                        "locations": [(1, 18)],
                        "path": ["branch", "required"],
                    }
                ],
            )
        assert (items.pulls, items.closed) == (0, 1)

    async def skips_late_object_completion_when_its_parent_is_nulled():
        """Skips late object completion when parent is nulled during type resolution"""
        schema_with_choice = build_schema(
            """
            type Query { branch: Branch blocker: String }
            type Branch { choice: Choice object: Item required: String! }
            union Choice = Item
            type Item { value: String }
            """
        )
        item_type = assert_object_type(schema_with_choice.get_type("Item"))
        loop = get_running_loop()
        type_name, matches, blocker = (loop.create_future() for _ in range(3))
        calls: list[str] = []

        def is_type_of(_value, _info):
            calls.append("is_type_of")
            return matches

        item_type.is_type_of = is_type_of
        item = {"value": must_not_be_called}
        result = execute(
            schema_with_choice,
            parse(
                "{ branch { choice { __typename } object { value } required } blocker }"
            ),
            type_resolver=lambda _value, _info, _type: type_name,
            root_value={"branch": {"choice": item, "object": item}, "blocker": blocker},
        )
        assert isinstance(result, Awaitable)
        with no_leftovers():
            task = ensure_future(result)
            type_name.set_result("Item")
            matches.set_result(True)
            for _ in range(5):
                await sleep(0)
            blocker.set_result("ok")
            assert await wait_for(task, 1) == (
                {"branch": None, "blocker": "ok"},
                [
                    {
                        "message": "Cannot return null"
                        " for non-nullable field Branch.required.",
                        "locations": [(1, 51)],
                        "path": ["branch", "required"],
                    }
                ],
            )
        assert calls == ["is_type_of"]

    def describe_null_propagation_before_the_initial_response():
        async def closes_eager_streams_as_their_rows_are_nulled():
            await expect_nulled_rows_closed("items @stream")

        async def closes_eager_deferred_lists_as_their_rows_are_nulled():
            await expect_nulled_rows_closed("... @defer { items }")

        async def runs_the_finished_hook_after_a_deferred_resolver_has_cleaned_up():
            required = get_running_loop().create_future()
            started, finished = Event(), Event()
            log: list[str] = []

            async def slow(_info):
                started.set()
                try:
                    await Event().wait()
                finally:
                    for _ in range(20):
                        await sleep(0)
                    log.append("cleaned up")

            result = experimental_execute_incrementally(
                build_schema(
                    "type Query { row: Row }"
                    " type Row { slow: String required: String! }"
                ),
                parse("{ row { required ... @defer { slow } } }"),
                {"row": {"slow": slow, "required": required}},
                enable_early_execution=True,
                hooks=ExecutionHooks(async_work_finished=lambda _info: finished.set()),
            )
            assert isinstance(result, Awaitable)
            with no_leftovers():
                task = ensure_future(result)
                await wait_for(started.wait(), 1)
                required.set_result(None)
                result = await wait_for(task, 1)
                assert isinstance(result, ExecutionResult)
                assert result.data == {"row": None}
                assert log == []
                await wait_for(finished.wait(), 1)
            assert log == ["cleaned up"]

    async def finishes_an_execution_that_is_cancelled_again_while_cleaning_up():
        cleaning_up, release = Event(), Event()
        log: list[str] = []

        async def items(_info):
            try:
                yield 1
                await Event().wait()  # pragma: no cover
            finally:
                cleaning_up.set()
                await release.wait()
                log.append("closed")

        async def blocker(_info):
            await Event().wait()

        result = experimental_execute_incrementally(
            build_schema("type Query { items: [Int] blocker: String }"),
            parse("{ items @stream blocker }"),
            {"items": items, "blocker": blocker},
            enable_early_execution=True,
            hooks=ExecutionHooks(
                async_work_finished=lambda _info: log.append("finished")
            ),
        )
        assert isinstance(result, Awaitable)
        with no_leftovers():
            task = ensure_future(result)
            for _ in range(5):
                await sleep(0)
            task.cancel()
            await wait_for(cleaning_up.wait(), 1)
            task.cancel()
            with pytest.raises(CancelledError):
                await task
            assert log == []
            release.set()
            for _ in range(10):
                await sleep(0)
        assert log == ["closed", "finished"]

    async def closes_active_lists_below_nulled_parents_and_leaves_sibling_lists_open():
        keep = PendingSource()
        sources = [PendingSource(), PendingSource()]
        result = execute(
            build_schema(
                "type Query { keep: [String] branches: [Branch] }"
                " type Branch { items: [String] required: String! }"
            ),
            parse("{ keep branches { items required } }"),
            {"keep": keep, "branches": [{"items": source} for source in sources]},
        )
        assert isinstance(result, Awaitable)
        with no_leftovers():
            task = ensure_future(result)
            await wait_for(keep.pulling.wait(), 1)
            await sleep(0)
            assert [(source.pulls, source.closed) for source in sources] == [(0, 1)] * 2
            assert keep.closed == 0
            keep.exhaust()
            assert await wait_for(task, 1) == (
                {"keep": [], "branches": [None, None]},
                [
                    {
                        "message": "Cannot return null"
                        " for non-nullable field Branch.required.",
                        "locations": [(1, 25)],
                        "path": ["branches", index, "required"],
                    }
                    for index in range(2)
                ],
            )
        assert [(source.pulls, source.closed) for source in sources] == [(0, 1)] * 2
        assert (keep.pulls, keep.closed) == (1, 0)

    async def closes_a_list_that_is_already_pulling_when_its_grandparent_is_nulled():
        keep, items = PendingSource(), PendingSource()
        late_item = PendingSource()
        items.items.append(late_item)

        async def inner(_info):
            return {"items": items, "required": None}

        async def other(_info):
            try:
                await Event().wait()
            finally:
                # the parent is not nulled before this has been cleaned up
                await wait_for(late_item.pulling.wait(), 1)
                assert (items.closed, late_item.closed) == (0, 0)

        result = execute(
            build_schema(
                """
                type Query { keep: [String] outer: Outer }
                type Outer { inner: Inner! other: String }
                type Inner { items: [[String]] required: String! }
                """
            ),
            parse("{ keep outer { inner { items required } other } }"),
            {"keep": keep, "outer": {"inner": inner, "other": other}},
        )
        assert isinstance(result, Awaitable)
        with no_leftovers():
            task = ensure_future(result)
            await wait_for(late_item.pulling.wait(), 1)
            for _ in range(10):
                await sleep(0)
            assert (items.closed, late_item.closed) == (1, 1)
            assert keep.closed == 0
            keep.exhaust()
            assert await wait_for(task, 1) == (
                {"keep": [], "outer": None},
                [
                    {
                        "message": "Cannot return null"
                        " for non-nullable field Inner.required.",
                        "locations": [(1, 30)],
                        "path": ["outer", "inner", "required"],
                    }
                ],
            )
        assert (items.closed, late_item.closed, keep.closed) == (1, 1, 0)

    @pytest.mark.parametrize("cause", ["abort", "cancel"])
    async def finishes_an_incremental_response_that_is_ready_but_not_returned(cause):
        for ticks in range(1, 12):
            controller = AbortController()
            log: list[str] = []

            def items(_info, log=log):
                try:
                    yield sleep(0, "item")
                    yield "item"  # pragma: no cover
                finally:
                    log.append("closed")

            def async_work_finished(_info, log=log) -> None:
                log.append("finished")

            result = experimental_execute_incrementally(
                build_schema("type Query { items: [String] }"),
                parse("{ items @stream(initialCount: 1) }"),
                {"items": items},
                abort_signal=controller.signal,
                hooks=ExecutionHooks(async_work_finished=async_work_finished),
            )
            assert isinstance(result, Awaitable)
            with no_leftovers():
                task = ensure_future(result)
                for _ in range(ticks):
                    await sleep(0)
                returned = task.done()
                if cause == "abort":
                    controller.abort()
                else:
                    task.cancel()
                outcome = (await gather(task, return_exceptions=True))[0]
                if returned:
                    assert isinstance(outcome, ExperimentalIncrementalExecutionResults)
                    await outcome.subsequent_results.aclose()
                else:
                    assert isinstance(
                        outcome, (AbortedGraphQLExecutionError, CancelledError)
                    )
                for _ in range(20):
                    await sleep(0)
                assert log in (["closed", "finished"], ["finished"]), ticks
                del outcome, result, task
        assert returned  # all moments have been covered

    async def does_not_cancel_shared_futures_with_discarded_lists():
        loop = get_running_loop()
        futures = [loop.create_future() for _ in range(2)]
        source = PendingSource()

        def lists(_info):
            return [[1], *futures]

        result = experimental_execute_incrementally(
            build_schema("type Query { lists: [[Int]] }"),
            parse("{ lists @stream(initialCount: 1) }"),
            {"lists": lists},
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        with no_leftovers():
            await wait_for(result.subsequent_results.aclose(), 1)
            assert not any(future.done() for future in futures)
            # a source that arrives later is still closed
            futures[0].set_result(source)
            futures[1].set_result([1])
            for _ in range(10):
                await sleep(0)
        assert (source.pulls, source.closed) == (0, 1)

    async def stops_late_sibling_object_completion_after_non_null_bubbling():
        boom_future: Future[str] = Future()
        side_event = Event()
        late_value_calls = 0

        def late_value(_info):  # pragma: no cover
            nonlocal late_value_calls
            late_value_calls += 1
            return "late value"

        async def side(*_args):
            # never resumed: completion of the pending sibling is cancelled
            # when the non-null error bubbles up
            await side_event.wait()
            return {"value": late_value}  # pragma: no cover

        side_type = GraphQLObjectType(
            "LateSide", {"value": GraphQLField(GraphQLString)}
        )
        parent_type = GraphQLObjectType(
            "LateParent",
            {
                "boom": GraphQLField(
                    GraphQLNonNull(GraphQLString), resolve=lambda *_args: boom_future
                ),
                "side": GraphQLField(side_type, resolve=side),
            },
        )
        bubble_schema = GraphQLSchema(
            query=GraphQLObjectType(
                "LateQuery",
                {
                    "parent": GraphQLField(parent_type, resolve=lambda *_args: {}),
                    "other": GraphQLField(GraphQLString, resolve=lambda *_args: "ok"),
                },
            )
        )

        document = parse("{ parent { boom side { value } } other }")
        awaitable_result = execute(bubble_schema, document)
        assert isinstance(awaitable_result, Awaitable)
        task = ensure_future(awaitable_result)

        boom_future.set_exception(RuntimeError("boom"))
        # wait for boom to bubble up
        for _ in range(3):
            await sleep(0)
        result = await task

        side_event.set()
        for _ in range(2):
            await sleep(0)
        assert late_value_calls == 0

        assert result == (
            {"parent": None, "other": "ok"},
            [
                {
                    "message": "boom",
                    "locations": [(1, 12)],
                    "path": ["parent", "boom"],
                }
            ],
        )

    async def stops_the_execution_when_aborted_mid_mutation():
        abort_controller = AbortController()
        document = parse(
            """
      mutation {
        foo
        bar
      }
    """
        )

        async def foo(_info):
            return "baz"

        awaitable_result = execute(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"foo": foo, "bar": must_not_be_called},
        )
        assert isinstance(awaitable_result, Awaitable)

        # Let the first field resolve before aborting, so that the abort is only
        # observed when serially moving on to the second field (mirrors the
        # ``resolveOnNextTick`` calls in the GraphQL.js test).
        task = ensure_future(awaitable_result)
        for _ in range(3):
            await sleep(0)

        abort_controller.abort()

        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ):
            await task

    async def stops_the_execution_when_aborted_pre_execute():
        abort_controller = AbortController()
        document = parse(
            """
      query {
        todo {
          id
          author {
            id
          }
        }
      }
    """
        )
        abort_controller.abort()

        # The operation is rejected synchronously, before any resolver runs.
        with pytest.raises(AbortError, match="This operation was aborted"):
            execute(
                schema,
                document,
                abort_signal=abort_controller.signal,
                root_value={"todo": must_not_be_called},
            )

    async def exposes_the_external_abort_signal_to_the_subscription_source_resolver():
        controller = AbortController()
        signals = []

        class Source:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

        def foo(info):
            signals.append(info.abort_signal)
            return Source()

        subscription = subscribe_to_foo(foo, controller.signal)
        assert isinstance(subscription, AsyncIterator)
        with pytest.raises(StopAsyncIteration):
            await anext(subscription)
        assert signals == [controller.signal]

    async def stops_the_execution_when_aborted_prior_to_return_of_subscription():
        abort_controller = AbortController()
        document = parse(
            """
      subscription {
        foo
      }
    """
        )

        def foo(_info):
            return Future()  # will never resolve

        subscription_promise = subscribe(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"foo": foo},
        )
        assert isinstance(subscription_promise, Awaitable)

        abort_controller.abort()

        result = await subscription_promise

        assert result == (
            None,
            [
                {
                    "message": "This operation was aborted",
                    "locations": [(3, 9)],
                    "path": ["foo"],
                }
            ],
        )

    async def closes_a_subscription_source_delivered_after_setup_was_aborted():
        controller = AbortController()
        started = Event()
        closed = Event()

        class Source:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise RuntimeError("unexpected next")  # pragma: no cover

            async def aclose(self):
                closed.set()
                raise RuntimeError("return failed")

        async def foo(_info):
            started.set()
            # a resolver ignoring the cancellation delivers its source late
            with suppress(CancelledError):
                await Future()
            return Source()

        result = ensure_future(subscribe_to_foo(foo, controller.signal))
        await started.wait()
        controller.abort()
        assert await result == (
            None,
            [
                {
                    "message": "This operation was aborted",
                    "locations": [(1, 16)],
                    "path": ["foo"],
                }
            ],
        )
        await wait_for(closed.wait(), 1)

    async def cancels_a_pending_subscription_pull_on_abort():
        controller = AbortController()
        pending: Future[Any] = Future()
        pulling = Event()
        calls = {"aiter": 0, "anext": 0, "aclose": 0}

        class Cursor:
            def __aiter__(self):
                return self  # pragma: no cover

            async def __anext__(self):
                calls["anext"] += 1
                pulling.set()
                return await pending

            async def aclose(self):
                calls["aclose"] += 1

        class Source:
            def __aiter__(self):
                calls["aiter"] += 1
                return Cursor()

        subscription = subscribe_to_foo(Source(), controller.signal)
        assert isinstance(subscription, AsyncIterator)
        first = ensure_future(anext(subscription))
        await pulling.wait()
        controller.abort()
        with pytest.raises(AbortError, match="This operation was aborted"):
            await first
        with pytest.raises(StopAsyncIteration):
            await anext(subscription)
        assert calls == {"aiter": 1, "anext": 1, "aclose": 1}
        # the pending pull has been cancelled, so no late event can be delivered
        assert pending.cancelled()

    async def skips_formatting_a_discarded_subscription_resolver_result():
        controller = AbortController()
        started = Event()
        repr_calls: list[None] = []

        class Value:
            def __repr__(self):
                repr_calls.append(None)  # pragma: no cover
                return "unused"  # pragma: no cover

        async def foo(_info):
            started.set()
            with suppress(CancelledError):
                await Future()
            return Value()

        result = ensure_future(subscribe_to_foo(foo, controller.signal))
        await started.wait()
        controller.abort()
        await result
        await sleep(0)
        assert not repr_calls

    async def handles_a_subscription_source_that_fails_after_setup_was_cancelled():
        controller = AbortController()
        started = Event()

        async def foo(_info):
            started.set()
            with suppress(CancelledError):
                await Future()
            raise RuntimeError("late source failure")

        result = ensure_future(subscribe_to_foo(foo, controller.signal))
        await started.wait()
        controller.abort()
        assert await result == (
            None,
            [
                {
                    "message": "This operation was aborted",
                    "locations": [(1, 16)],
                    "path": ["foo"],
                }
            ],
        )
        await sleep(0)

    async def closes_an_already_aborted_subscription_source_without_pulling_it():
        controller = AbortController()
        calls = {"anext": 0, "aclose": 0}

        class Source:
            def __aiter__(self):
                return self

            async def __anext__(self):
                calls["anext"] += 1  # pragma: no cover
                raise RuntimeError("unexpected next")  # pragma: no cover

            async def aclose(self):
                calls["aclose"] += 1

        def foo(_info):
            controller.abort()
            return Source()

        subscription = subscribe_to_foo(foo, controller.signal)
        assert isinstance(subscription, AsyncIterator)
        with pytest.raises(AbortError, match="This operation was aborted"):
            await anext(subscription)
        assert calls == {"anext": 0, "aclose": 1}

    async def successfully_wraps_the_subscription():
        abort_controller = AbortController()
        document = parse(
            """
      subscription {
        foo
      }
    """
        )

        async def foo():
            yield {"foo": "foo"}

        async def resolve_foo(_info):
            return foo()

        subscription_promise = subscribe(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"foo": resolve_foo},
        )
        assert isinstance(subscription_promise, Awaitable)
        subscription = await subscription_promise

        assert isinstance(subscription, AsyncIterator)

        assert await anext(subscription) == ({"foo": "foo"}, None)

        with pytest.raises(StopAsyncIteration):
            await anext(subscription)

    async def stops_the_execution_when_aborted_during_subscription():
        abort_controller = AbortController()
        document = parse(
            """
      subscription {
        foo
      }
    """
        )

        async def foo():
            yield {"foo": "foo"}

        subscription = subscribe(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"foo": foo()},
        )

        assert isinstance(subscription, AsyncIterator)

        assert await anext(subscription) == ({"foo": "foo"}, None)

        abort_controller.abort()

        with pytest.raises(AbortError, match="This operation was aborted"):
            await anext(subscription)

    async def keeps_a_completed_subscription_closed_when_its_signal_aborts_later():
        controller = AbortController()

        class Source:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

        subscription = subscribe_to_foo(Source(), controller.signal)
        assert isinstance(subscription, AsyncIterator)
        with pytest.raises(StopAsyncIteration):
            await anext(subscription)

        controller.abort()
        with pytest.raises(StopAsyncIteration):
            await anext(subscription)

    async def stops_the_execution_when_aborted_during_async_returned_subscription():
        abort_controller = AbortController()
        document = parse(
            """
      subscription {
        foo
      }
    """
        )

        async def foo():
            yield {"foo": "foo"}

        async def resolve_foo(_info):
            return foo()

        subscription_promise = subscribe(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"foo": resolve_foo},
        )
        assert isinstance(subscription_promise, Awaitable)
        subscription = await subscription_promise

        assert isinstance(subscription, AsyncIterator)

        assert await anext(subscription) == ({"foo": "foo"}, None)

        abort_controller.abort()

        with pytest.raises(AbortError, match="This operation was aborted"):
            await anext(subscription)

    async def observes_a_late_item_of_a_pending_async_list_after_a_sibling_fails():
        await expect_pending_list_cleanup("sibling failure")

    async def closes_a_pending_async_list_and_observes_late_item_after_external_abort():
        await expect_pending_list_cleanup("external abort")

    async def closes_a_discarded_list_when_its_deferred_group_ends():
        items = PendingSource()
        other = get_running_loop().create_future()
        result = experimental_execute_incrementally(
            build_schema(
                "type Query { items: [String] required: String! other: String }"
            ),
            parse("{ ... @defer { items required } ... @defer { other } }"),
            {"items": items, "required": None, "other": other},
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        with no_leftovers():
            await wait_for(anext(result.subsequent_results), 1)
            await sleep(0)
            assert items.closed == 1
            other.set_result("ok")
            await result.subsequent_results.aclose()

    async def closes_an_async_list_returned_synchronously_by_a_resolver_that_aborts():
        controller = AbortController()
        source = PendingSource()
        finished = Event()

        def items(_info):
            controller.abort()
            return source

        result = execute(
            schema,
            parse("{ todo { items } }"),
            {"todo": {"items": items}},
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
        assert (source.pulls, source.closed) == (0, 1)

    async def skips_child_fields_when_a_pending_list_pull_cancels_execution():
        controller = AbortController()

        async def todos(_info):
            controller.abort()
            yield {"id": must_not_be_called}

        result = execute(
            build_schema("type Query { todos: [Todo] } type Todo { id: ID }"),
            parse("{ todos { id } }"),
            {"todos": todos},
            abort_signal=controller.signal,
        )
        assert isinstance(result, Awaitable)
        with no_leftovers():
            with pytest.raises(
                AbortedGraphQLExecutionError, match="This operation was aborted"
            ):
                await wait_for(result, 1)
            await sleep(0)

    async def discards_the_values_yielded_by_a_sync_producer_that_aborts():
        """Discards the values yielded by a sync producer that aborts before exhaustion

        In contrast to promises in GraphQL.js, coroutines have not been started yet, so
        they are closed. Everything that is already running is only settled, since it
        may also be used by somebody else. The producer is closed and not exhausted.
        """
        started, release = Event(), Event()

        async def item() -> None:  # pragma: no cover
            pytest.fail("Should not be started")

        async def running_item() -> str:
            started.set()
            await release.wait()
            return "done"

        class Items:
            pulls = closed = 0

            def __init__(self, item: Any, controller: AbortController) -> None:
                self.item = item
                self.controller = controller

            def __iter__(self):
                return self

            def __next__(self):
                self.controller.abort()
                self.pulls += 1
                return self.item

            def close(self) -> None:
                self.closed += 1

        def execute_with(item: Any) -> None:
            controller = AbortController()
            items = Items(item, controller)
            with pytest.raises(
                AbortedGraphQLExecutionError, match="This operation was aborted"
            ):
                execute(
                    schema,
                    parse("{ todo { items } }"),
                    {"todo": {"items": items}},
                    abort_signal=controller.signal,
                )
            assert (items.pulls, items.closed) == (1, 1)

        coroutine = item()
        task = ensure_future(running_item())
        await wait_for(started.wait(), 1)
        with no_leftovers():
            execute_with(coroutine)
            assert getcoroutinestate(coroutine) == CORO_CLOSED
            execute_with(task)
            assert not task.done()
            release.set()
            assert await wait_for(task, 1) == "done"

    async def does_not_start_coroutines_in_a_list_returned_after_an_abort():
        controller = AbortController()

        async def item() -> None:  # pragma: no cover
            pytest.fail("Should not be started")

        coroutines = [item(), item()]

        def items(_info) -> list[Any]:
            controller.abort()
            return coroutines

        with no_leftovers():
            with pytest.raises(AbortedGraphQLExecutionError):
                execute(
                    schema,
                    parse("{ todo { items } }"),
                    {"todo": {"items": items}},
                    abort_signal=controller.signal,
                )
            await sleep(0)
        assert {getcoroutinestate(coroutine) for coroutine in coroutines} == {
            CORO_CLOSED
        }

    def skips_child_fields_of_list_items_after_a_sync_pull_aborts_execution():
        controller = AbortController()

        def todos(_info):
            yield {"id": "1"}
            controller.abort()
            yield {"id": must_not_be_called}

        with pytest.raises(AbortedGraphQLExecutionError) as exc_info:
            execute(
                build_schema("type Query { todos: [Todo] } type Todo { id: ID }"),
                parse("{ todos { id } }"),
                {"todos": todos},
                abort_signal=controller.signal,
            )
        assert exc_info.value.aborted_result == (
            {"todos": None},
            [{"message": "Aborted!", "locations": [(1, 3)], "path": ["todos"]}],
        )

    def retains_the_completed_list_when_its_final_pull_aborts_execution():
        controller = AbortController()

        def items(_info):
            yield "item"
            controller.abort()

        with pytest.raises(AbortedGraphQLExecutionError) as exc_info:
            execute(
                schema,
                parse("{ todo { items } }"),
                {"todo": {"items": items}},
                abort_signal=controller.signal,
            )
        assert exc_info.value.aborted_result == ({"todo": {"items": ["item"]}}, None)

    @pytest.mark.parametrize("early", [False, True])
    async def stops_streaming_a_synchronous_source_after_an_abort(early):
        controller = AbortController()
        log: list[Any] = []

        def todos(_info):
            try:
                for index in range(5):  # pragma: no branch
                    log.append(index)
                    yield {"id": str(index), "name": name}
            finally:
                log.append("closed")

        def name(_info):
            if log[-1] == 1:
                controller.abort(RuntimeError("Custom abort error"))
            return "name"

        result = experimental_execute_incrementally(
            build_schema(
                "type Query { todos: [Todo] } type Todo { id: ID name: String }"
            ),
            parse("{ todos @stream { name } }"),
            {"todos": todos},
            abort_signal=controller.signal,
            enable_early_execution=early,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        with (
            no_leftovers(),
            pytest.raises(RuntimeError, match="Custom abort error"),
        ):
            async for _payload in result.subsequent_results:
                pass  # pragma: no cover
        assert log == [0, 1, "closed"]

    async def does_not_close_a_sync_stream_that_aborts_on_its_final_pull():
        class Items:
            pulls = closed = 0

            def __iter__(self):
                return self

            def __next__(self):
                self.pulls += 1
                if self.pulls > 1:
                    controller.abort()
                    raise StopIteration
                return "item"

            def close(self) -> None:  # pragma: no cover
                self.closed += 1

        controller = AbortController()
        items = Items()
        result = experimental_execute_incrementally(
            schema,
            parse("{ todo { items @stream(initialCount: 1) } }"),
            {"todo": {"items": items}},
            abort_signal=controller.signal,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        with no_leftovers(), pytest.raises(AbortError):
            await wait_for(anext(result.subsequent_results), 1)
        assert (items.pulls, items.closed) == (2, 0)

    async def waits_for_an_outstanding_list_pull_after_cancellation():
        class Source(PendingSource):
            async def __anext__(self) -> Any:
                try:
                    return await super().__anext__()
                finally:
                    await cleaned_up.wait()
                    events.append("pulled")

        controller = AbortController()
        cleaned_up, finished = Event(), Event()
        events: list[str] = []
        items = Source()

        def async_work_finished(_info) -> None:
            events.append("finished")
            finished.set()

        result = execute(
            schema,
            parse("{ todo { items } }"),
            {"todo": {"items": items}},
            abort_signal=controller.signal,
            hooks=ExecutionHooks(async_work_finished=async_work_finished),
        )
        assert isinstance(result, Awaitable)
        with no_leftovers():
            task = ensure_future(result)
            await wait_for(items.pulling.wait(), 1)
            controller.abort()
            with pytest.raises(AbortedGraphQLExecutionError):
                await wait_for(task, 1)
            for _ in range(5):
                await sleep(0)
            assert events == []
            cleaned_up.set()
            await wait_for(finished.wait(), 1)
        assert events == ["pulled", "finished"]

    async def closes_a_pending_async_list_when_a_sibling_fails():
        items = PendingSource("item")

        async def required(_info):
            await items.pulling.wait()
            raise RuntimeError("required")

        result = execute(
            build_schema("type Query { items: [String!] required: String! }"),
            parse("{ items required }"),
            {"items": items, "required": required},
        )
        assert isinstance(result, Awaitable)
        with no_leftovers():
            assert await wait_for(result, 1) == (
                None,
                [
                    {
                        "message": "required",
                        "locations": [(1, 9)],
                        "path": ["required"],
                    }
                ],
            )
        assert (items.pulls, items.closed) == (2, 1)

    async def closes_a_pending_async_list_when_the_execution_task_is_cancelled():
        items = PendingSource("item")
        finished = Event()
        result = execute(
            build_schema("type Query { items: [String] other: String }"),
            parse("{ items other }"),
            {"items": items, "other": lambda _info: Event().wait()},
            hooks=ExecutionHooks(async_work_finished=lambda _info: finished.set()),
        )
        assert isinstance(result, Awaitable)
        with no_leftovers():
            task = ensure_future(result)
            await wait_for(items.pulling.wait(), 1)
            task.cancel()
            with pytest.raises(CancelledError):
                await task
            await wait_for(finished.wait(), 1)
        assert (items.pulls, items.closed) == (2, 1)

    async def cancels_something_shared_by_several_fields_only_once():
        async def load():
            started.set()
            try:
                await Event().wait()
            finally:
                for _ in range(10):
                    await sleep(0)
                events.append("cleaned up")

        started = Event()
        events: list[str] = []
        shared = ensure_future(load())
        level = {"shared": lambda _info: shared, "other": lambda _info: Event().wait()}
        result = execute(
            build_schema("type Query { shared: String other: String level: Query }"),
            parse("{ shared other level { other level { shared other } } }"),
            {**level, "level": {**level, "level": level}},
        )
        assert isinstance(result, Awaitable)
        with no_leftovers():
            task = ensure_future(result)
            await wait_for(started.wait(), 1)
            for _ in range(10):
                await sleep(0)
            task.cancel()
            with pytest.raises(CancelledError):
                await wait_for(task, 1)
        assert events == ["cleaned up"]

    async def closes_async_lists_that_are_cancelled_before_they_are_started():
        first, second = PendingSource(), PendingSource()
        tasks: list[Any] = []

        def trigger(_info):
            get_running_loop().call_soon(tasks[0].cancel)
            return "triggered"

        async def start():
            result = execute(
                build_schema(
                    "type Query { trigger: String first: [String] second: [String] }"
                ),
                parse("{ trigger first second }"),
                {"trigger": trigger, "first": first, "second": second},
            )
            assert isinstance(result, Awaitable)
            return await result

        tasks.append(ensure_future(start()))
        with pytest.raises(CancelledError):
            await wait_for(tasks[0], 1)
        await sleep(0)
        await sleep(0)
        assert (first.closed, second.closed) == (1, 1)

    async def keeps_async_lists_of_the_initial_result_open_when_a_stream_item_ends():
        items = PendingSource("item")
        delivered = Event()

        async def stream():
            yield {"name": "Luke"}
            delivered.set()

        result = experimental_execute_incrementally(
            build_schema(
                "type Query { items: [String] friends: [Friend] }"
                " type Friend { name: String }"
            ),
            parse("{ items friends @stream { name } }"),
            {"items": items, "friends": stream()},
            enable_early_execution=True,
        )
        assert isinstance(result, Awaitable)
        with no_leftovers():
            task = ensure_future(result)
            await wait_for(gather(delivered.wait(), items.pulling.wait()), 1)
            assert items.closed == 0
            items.exhaust()
            result = await wait_for(task, 1)
            assert isinstance(result, ExperimentalIncrementalExecutionResults)
            assert result.initial_result.data == {"items": ["item"], "friends": []}
            await result.subsequent_results.aclose()
        assert (items.pulls, items.closed) == (2, 0)

    async def keeps_async_lists_open_when_another_subscription_event_ends():
        items = PendingSource("item")
        executor = Executor.build(
            build_schema(
                "type Query { noop: String } type Subscription { items: [String] }"
            ),
            parse("subscription { items }"),
            {"items": items},
        )
        assert isinstance(executor, Executor)
        with no_leftovers():
            result = executor.execute_operation()
            assert isinstance(result, Awaitable)
            task = ensure_future(result)
            await wait_for(items.pulling.wait(), 1)
            event_executor = executor.build_per_event_executor({"items": ["event"]})
            assert event_executor.execute_operation() == ({"items": ["event"]}, None)
            assert event_executor.abort() is None
            assert items.closed == 0
            items.exhaust()
            assert await wait_for(task, 1) == ({"items": ["item"]}, None)
        assert (items.pulls, items.closed) == (2, 0)

    async def closes_an_async_list_that_is_delivered_after_the_execution_has_ended():
        async def late_row() -> Any:
            await delivery.wait()
            return row

        delivery, finished = Event(), Event()
        row = PendingSource(1, 2)
        with no_leftovers():
            result = execute(
                build_schema("type Query { rows: [[Int!]!] }"),
                parse("{ rows }"),
                {"rows": [late_row(), None]},
                hooks=ExecutionHooks(async_work_finished=lambda _info: finished.set()),
            )
            assert result == (
                {"rows": None},
                [
                    {
                        "message": "Cannot return null"
                        " for non-nullable field Query.rows.",
                        "locations": [(1, 3)],
                        "path": ["rows", 1],
                    }
                ],
            )
            delivery.set()
            await wait_for(finished.wait(), 1)
        assert (row.pulls, row.closed) == (0, 1)

    @pytest.mark.parametrize("late", ["value", "list item", "type", "type check"])
    async def discards_values_that_are_delivered_after_the_execution_has_ended(late):
        late_schema = build_schema(
            """
            interface Named { name: String }
            type User implements Named { name: String }
            type Query { user: User users: [User] named: Named required: String! }
            """
        )
        user_type = assert_object_type(late_schema.type_map["User"])
        named_type = assert_interface_type(late_schema.type_map["Named"])
        user = {"name": must_not_be_called}

        async def deliver(value: Any) -> Any:
            await delivery.wait()
            return value

        delivery, finished = Event(), Event()
        root_value: dict[str, Any] = {"user": user, "required": None}
        field = "user"
        if late == "value":
            root_value["user"] = deliver(user)
        elif late == "list item":
            field, root_value["users"] = "users", [deliver(user)]
        elif late == "type":
            field, root_value["named"] = "named", user
            named_type.resolve_type = lambda *_args: deliver("User")
        else:
            user_type.is_type_of = lambda *_args: deliver(True)

        with no_leftovers():
            result = execute(
                late_schema,
                parse(f"{{ {field} {{ name }} required }}"),
                root_value,
                hooks=ExecutionHooks(async_work_finished=lambda _info: finished.set()),
            )
            assert isinstance(result, ExecutionResult)
            assert result.data is None
            assert result.errors
            assert len(result.errors) == 1
            delivery.set()
            await wait_for(finished.wait(), 1)
            assert len(result.errors) == 1

    async def completes_async_lists_of_subscription_events_after_an_event_has_ended():
        async def items(_info):
            yield "item"

        executor = Executor.build(
            build_schema(
                "type Query { noop: String } type Subscription { items: [String] }"
            ),
            parse("subscription { items }"),
        )
        assert isinstance(executor, Executor)
        for _ in range(3):
            executor = executor.build_per_event_executor({"items": items})
            result = executor.execute_operation()
            assert isinstance(result, Awaitable)
            assert await wait_for(result, 1) == ({"items": ["item"]}, None)

    async def closes_a_pending_async_list_when_an_anyio_cancel_scope_expires():
        items = PendingSource("item")
        with no_leftovers():
            with anyio.move_on_after(0.01) as scope:
                result = execute(
                    build_schema("type Query { items: [String] }"),
                    parse("{ items }"),
                    {"items": items},
                )
                assert isinstance(result, Awaitable)
                await result
            assert scope.cancelled_caught
            await sleep(0)
        assert (items.pulls, items.closed) == (2, 1)

    async def continues_an_async_list_after_a_timeout_handled_by_its_source():
        async def items(_info):
            for index in range(3):
                with anyio.move_on_after(0.001):
                    await Event().wait()
                with suppress(asyncio.TimeoutError):
                    await wait_for(Event().wait(), 0.001)
                yield index

        async def failing_later():
            with anyio.move_on_after(0.001):
                await Event().wait()
            yield "item"
            with anyio.CancelScope():
                yield failing_item()
                pulling.set()
                await Event().wait()

        async def failing_item():
            await pulling.wait()
            raise RuntimeError("item failed")

        pulling = Event()
        with no_leftovers():
            result = execute(
                build_schema("type Query { items: [Int] later: [String!] }"),
                parse("{ items later }"),
                {"items": items, "later": failing_later()},
            )
            assert isinstance(result, Awaitable)
            assert await wait_for(result, 1) == (
                {"items": [0, 1, 2], "later": None},
                [
                    {
                        "message": "item failed",
                        "locations": [(1, 9)],
                        "path": ["later", 1],
                    }
                ],
            )

    def describe_stopping_a_pending_async_list():
        list_schema = build_schema("type Query { items: [String] }")

        async def _start(items: Any) -> tuple[Executor, Any]:
            executor = Executor.build(list_schema, parse("{ items }"), {"items": items})
            assert isinstance(executor, Executor)
            result = executor.execute_operation()
            assert isinstance(result, Awaitable)
            task = ensure_future(result)
            await wait_for(items.pulling.wait(), 1)
            return executor, task

        async def leaves_no_cancellation_behind():
            items = PendingSource()
            executor = Executor.build(list_schema, parse("{ items }"), {"items": items})
            assert isinstance(executor, Executor)

            async def execute_and_continue():
                result = executor.execute_operation()
                assert isinstance(result, Awaitable)
                result = await result
                await sleep(0)  # would raise if the cancellation was still pending
                return result

            with no_leftovers():
                task = ensure_future(execute_and_continue())
                await wait_for(items.pulling.wait(), 1)
                executor.abort()
                assert await wait_for(task, 1) == (
                    {"items": None},
                    [{"message": "Aborted!", "locations": [(1, 3)], "path": ["items"]}],
                )
            assert items.closed == 1

        async def stops_only_once():
            items = PendingSource()
            with no_leftovers():
                executor, task = await _start(items)
                executor.abort()
                executor.abort()
                assert (await wait_for(task, 1)).data == {"items": None}
                executor.abort()
            assert (items.pulls, items.closed) == (1, 1)

        @pytest.mark.skipif(
            sys.version_info < (3, 11),
            reason="cancellation requests are not counted before Python 3.11",
        )
        @pytest.mark.parametrize("stop_first", [False, True])
        @pytest.mark.parametrize("source_outcome", ["cancelled", "ends", "fails"])
        async def keeps_a_cancellation_from_outside(stop_first, source_outcome):
            class Source(PendingSource):
                async def __anext__(self) -> Any:
                    try:
                        return await super().__anext__()
                    except CancelledError:
                        if source_outcome == "ends":
                            raise StopAsyncIteration from None
                        if source_outcome == "fails":
                            raise RuntimeError("source failed") from None
                        raise

            items = Source()
            with no_leftovers():
                executor, task = await _start(items)
                if stop_first:
                    executor.abort()
                task.cancel()
                if not stop_first:
                    executor.abort()
                with pytest.raises(CancelledError):
                    await wait_for(task, 1)

        @pytest.mark.skipif(
            sys.version_info < (3, 11),
            reason="cancellation requests are not counted before Python 3.11",
        )
        async def keeps_only_the_cancellation_from_outside_during_the_cleanup():
            class Source(PendingSource):
                async def aclose(self) -> None:
                    await super().aclose()
                    closing.set()
                    await Event().wait()

            closing = Event()
            items = Source()
            with no_leftovers():
                executor, task = await _start(items)
                executor.abort()
                await wait_for(closing.wait(), 1)
                assert task.cancelling() == 0
                task.cancel()
                with pytest.raises(CancelledError):
                    await wait_for(task, 1)
            assert (items.pulls, items.closed) == (1, 1)

        async def ignores_cancellations_handled_by_the_source():
            async def pull_with_old_timeout():
                # like timeouts written before Python 3.11, which do not take back
                # their cancellation request
                task = current_task()
                assert task is not None
                get_running_loop().call_soon(task.cancel)
                with suppress(CancelledError):
                    await Event().wait()

            async def items():
                await pull_with_old_timeout()
                yield "first"
                yield "second"
                await pull_with_old_timeout()

            async def failing_items():
                await pull_with_old_timeout()
                yield "first"
                yield failing_item()
                pulling.set()
                await Event().wait()

            async def failing_item():
                await pulling.wait()
                raise RuntimeError("item failed")

            pulling = Event()
            with no_leftovers():
                result = execute(
                    build_schema("type Query { items: [String] failing: [String!] }"),
                    parse("{ items failing }"),
                    {"items": items(), "failing": failing_items()},
                )
                assert isinstance(result, Awaitable)
                assert await wait_for(result, 1) == (
                    {"items": ["first", "second"], "failing": None},
                    [
                        {
                            "message": "item failed",
                            "locations": [(1, 9)],
                            "path": ["failing", 1],
                        }
                    ],
                )

        async def finishes_a_cleanup_in_the_source_before_the_list_is_stopped():
            """Finishes a cleanup in the source before the list is stopped

            The source executes another operation, and a list in this operation is
            cleaning up when the outer list is stopped. Both run in the same task.
            """
            cleaning_up, release, failing = Event(), Event(), Event()
            events: list[str] = []

            class InnerItems:
                def __aiter__(self):
                    return self

                async def __anext__(self):
                    raise RuntimeError("inner failed")

                async def aclose(self) -> None:
                    cleaning_up.set()
                    await release.wait()
                    events.append("inner closed")

            async def failing_item():
                await failing.wait()
                raise RuntimeError("item failed")

            async def items():
                try:
                    yield failing_item()
                    result = execute(
                        list_schema, parse("{ items }"), {"items": InnerItems()}
                    )
                    assert isinstance(result, Awaitable)
                    await result
                    pytest.fail("Should not be continued")  # pragma: no cover
                finally:
                    events.append("closed")

            result = execute(
                build_schema("type Query { items: [String!] }"),
                parse("{ items }"),
                {"items": items()},
            )
            assert isinstance(result, Awaitable)
            with no_leftovers():
                task = ensure_future(result)
                await wait_for(cleaning_up.wait(), 1)
                failing.set()
                for _ in range(5):
                    await sleep(0)
                assert events == []
                release.set()
                assert await wait_for(task, 1) == (
                    {"items": None},
                    [
                        {
                            "message": "item failed",
                            "locations": [(1, 3)],
                            "path": ["items", 0],
                        }
                    ],
                )
            assert events == ["inner closed", "closed"]

        async def can_stop_a_list_in_a_task_that_has_ignored_its_cancellation():
            items = PendingSource()
            started = Event()

            async def late_items(_info):
                started.set()
                with suppress(CancelledError):
                    await Event().wait()
                return items

            async def failing(_info):
                await started.wait()
                raise RuntimeError("failed")

            result = execute(
                build_schema(
                    """
                    type Query { parent: Parent }
                    type Parent { failing: String! items: [String] }
                    """
                ),
                parse("{ parent { failing items } }"),
                {"parent": {"failing": failing, "items": late_items}},
            )
            assert isinstance(result, Awaitable)
            with no_leftovers():
                task = ensure_future(result)
                await wait_for(items.pulling.wait(), 1)
                task.cancel()
                with pytest.raises(CancelledError):
                    await wait_for(task, 1)
                for _ in range(5):
                    await sleep(0)
            assert (items.pulls, items.closed) == (1, 1)

        async def stops_even_if_the_source_ignores_the_cancellation():
            items = LateSource("late")
            with no_leftovers():
                executor, task = await _start(items)
                executor.abort()
                assert (await wait_for(task, 1)).data == {"items": None}
            assert (items.pulls, items.closed) == (1, 1)

        async def ignores_a_cancellation_swallowed_before_the_list_was_started():
            items = PendingSource()
            executor = Executor.build(list_schema, parse("{ items }"), {"items": items})
            assert isinstance(executor, Executor)

            async def swallow_and_execute():
                with suppress(CancelledError):
                    await Event().wait()
                result = executor.execute_operation()
                assert isinstance(result, Awaitable)
                return await result

            with no_leftovers():
                task = ensure_future(swallow_and_execute())
                await sleep(0)
                task.cancel()
                await wait_for(items.pulling.wait(), 1)
                executor.abort()
                assert (await wait_for(task, 1)).data == {"items": None}
            assert items.closed == 1

    async def tracks_a_list_returned_by_a_late_field():
        await expect_late_list_tracked("field")

    async def tracks_a_list_returned_by_a_late_list_item():
        await expect_late_list_tracked("list item")

    async def discards_a_list_returned_by_a_late_field_when_aborted():
        await expect_list_discarded_on_abort("field")

    async def discards_a_list_returned_by_a_late_list_item_when_aborted():
        await expect_list_discarded_on_abort("list item")

    async def ignores_async_iterator_return_errors_after_aborting_list_completion():
        abort_controller = AbortController()
        document = parse(
            """
      query {
        todo {
          items
        }
      }
    """
        )

        next_returned: Future[str] = Future()
        next_started = Event()
        return_called = False

        class AsyncIter:
            def __aiter__(self):
                return self

            def __anext__(self):
                next_started.set()
                return next_returned

            async def aclose(self):
                nonlocal return_called
                return_called = True
                raise RuntimeError("Return failed")

        awaitable_result = execute(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"todo": {"items": AsyncIter()}},
        )
        assert isinstance(awaitable_result, Awaitable)

        task = ensure_future(awaitable_result)
        await next_started.wait()
        abort_controller.abort()
        next_returned.set_result("value")

        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ) as exc_info:
            await task
        # wait for the partial result so that the cleanup has settled
        await exc_info.value.aborted_result
        assert return_called is True

    async def ignores_async_iterator_return_rejections_after_aborting_list_completion():
        abort_controller = AbortController()
        document = parse(
            """
      query {
        todo {
          items
        }
      }
    """
        )

        next_returned: Future[str] = Future()
        next_started = Event()
        return_called = False

        class AsyncIter:
            def __aiter__(self):
                return self

            def __anext__(self):
                next_started.set()
                return next_returned

            async def aclose(self):
                nonlocal return_called
                return_called = True
                raise RuntimeError("Return failed")

        awaitable_result = execute(
            schema,
            document,
            abort_signal=abort_controller.signal,
            root_value={"todo": {"items": AsyncIter()}},
        )
        assert isinstance(awaitable_result, Awaitable)

        task = ensure_future(awaitable_result)
        await next_started.wait()
        abort_controller.abort()
        next_returned.set_result("value")

        with pytest.raises(
            AbortedGraphQLExecutionError, match="This operation was aborted"
        ) as exc_info:
            await task
        # wait for the partial result so that the cleanup has settled
        await exc_info.value.aborted_result
        assert return_called is True


def describe_consumer_cancellation():
    @pytest.mark.parametrize("operation", ["query", "subscription"])
    async def cancels_pending_work_when_the_consumer_task_is_cancelled(operation):
        controller = AbortController()
        started = Event()
        finished = Event()
        pending_task: Future | None = None

        async def pending(_info=None):
            nonlocal pending_task
            pending_task = current_task()
            started.set()
            try:
                await Future()
            finally:
                finished.set()

        async def events():
            yield {"foo": await pending()}

        if operation == "query":
            result = execute(
                schema,
                parse("{ blocker }"),
                root_value={"blocker": pending},
                abort_signal=controller.signal,
            )
            assert is_awaitable(result)
        else:
            stream = subscribe(
                schema,
                parse("subscription { foo }"),
                root_value={"foo": events()},
                abort_signal=controller.signal,
            )
            assert isinstance(stream, AsyncIterator)
            result = anext(stream)
        consumer = ensure_future(result)
        try:
            await wait_for(started.wait(), 1)
            consumer.cancel()
            with pytest.raises(CancelledError):
                await consumer
            assert finished.is_set()
            assert not controller.signal.aborted
        finally:
            consumer.cancel()
            if pending_task is not None:
                pending_task.cancel()
                await gather(consumer, pending_task, return_exceptions=True)
            else:  # pragma: no cover - only reached if starting the resolver fails
                await gather(consumer, return_exceptions=True)

    @pytest.mark.parametrize("enable_early_execution", [False, True])
    async def settles_incremental_work_when_the_consumer_times_out(
        enable_early_execution,
    ):
        controller = AbortController()
        started = Event()
        finished = Event()
        errors = []
        loop = get_running_loop()
        previous_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, context: errors.append(context))

        async def blocker(_info):
            started.set()
            try:
                await Future()
            finally:
                await sleep(0)
                finished.set()

        result = experimental_execute_incrementally(
            schema,
            parse("{ ... @defer { blocker } }"),
            root_value={"blocker": blocker},
            abort_signal=controller.signal,
            enable_early_execution=enable_early_execution,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        consumer = ensure_future(anext(result.subsequent_results))
        try:
            await wait_for(started.wait(), 1)
            with pytest.raises(asyncio.TimeoutError):
                await wait_for(consumer, 0.01)
            assert finished.is_set()
            assert not errors
            assert not controller.signal.aborted
        finally:
            consumer.cancel()
            await gather(consumer, return_exceptions=True)
            await result.subsequent_results.aclose()
            loop.set_exception_handler(previous_handler)


def describe_abort_reason_traceback():
    def does_not_extend_the_traceback_of_the_default_reason():
        abort_controller = AbortController()
        abort_controller.abort()
        reason = abort_controller.signal.reason
        document = parse("{ todo { id } }")

        lengths = []
        for _ in range(3):
            with pytest.raises(AbortError) as exc_info:
                execute(schema, document, abort_signal=abort_controller.signal)
            assert exc_info.value is reason
            lengths.append(len(traceback_entries(reason)))
        assert lengths[0] > 0
        assert lengths[1] == lengths[2] == lengths[0]

    def does_not_extend_the_traceback_of_a_provided_reason():
        try:
            raise RuntimeError("Custom abort error")
        except RuntimeError as error:
            reason = error
        original_traceback = reason.__traceback__
        abort_controller = AbortController()
        abort_controller.abort(reason)
        document = parse("{ todo { id } }")

        lengths = []
        for _ in range(3):
            with pytest.raises(RuntimeError, match=r"^Custom abort error$") as exc_info:
                execute(schema, document, abort_signal=abort_controller.signal)
            assert exc_info.value is reason
            entries = traceback_entries(reason)
            assert entries[-1] is original_traceback
            lengths.append(len(entries))
        assert lengths[1] == lengths[2] == lengths[0]
