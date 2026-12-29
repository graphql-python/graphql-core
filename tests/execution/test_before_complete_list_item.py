"""Tests for the hook that is called before completing list items."""

from __future__ import annotations

from asyncio import CancelledError, Event, get_running_loop, sleep, wait_for
from collections.abc import AsyncIterator, Awaitable, Callable
from inspect import CORO_CLOSED, getcoroutinestate
from typing import TYPE_CHECKING, Any, cast

import pytest

from graphql.execution import (
    AbortedGraphQLExecutionError,
    ExecutionHooks,
    ExecutionResult,
    ExperimentalIncrementalExecutionResults,
    execute,
    execute_sync,
    experimental_execute_incrementally,
)
from graphql.language import parse
from graphql.pyutils import AbortController
from graphql.utilities import build_schema

from ..fixtures import no_leftovers

if TYPE_CHECKING:
    from graphql.pyutils import Path
    from graphql.type import GraphQLResolveInfo

pytestmark = pytest.mark.anyio

schema = build_schema(
    """
    type Query { teams: [Team], rows: [[Int]], numbers: [Int] }
    type Team { members: [Int] }
    """
)


class Recorder:
    """A hook recording the paths of the items and of the fields with the lists."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str]] = []

    def __call__(self, path: Path, info: GraphQLResolveInfo) -> None:
        self.seen.append((path_as_string(path), path_as_string(info.path)))

    @property
    def paths(self) -> list[str]:
        return [path for path, _field_path in self.seen]


def path_as_string(path: Path) -> str:
    return ".".join(map(str, path.as_list()))


async def execute_incrementally(
    query: str, root_value: Any, hook: Callable, **kwargs: Any
) -> ExperimentalIncrementalExecutionResults:
    result = experimental_execute_incrementally(
        schema,
        parse(query),
        root_value,
        hooks=ExecutionHooks(before_complete_list_item=hook),
        **kwargs,
    )
    if isinstance(result, Awaitable):
        result = await result
    assert isinstance(result, ExperimentalIncrementalExecutionResults)
    return result


async def consume_without_errors(
    result: ExperimentalIncrementalExecutionResults,
) -> None:
    async for payload in result.subsequent_results:
        for completed in payload.completed or ():
            assert completed.errors is None


async def value_of(value: Any) -> Any:
    await sleep(0)
    return value


async def must_not_be_started() -> Any:  # pragma: no cover
    pytest.fail("Should not be started")


def describe_before_complete_list_item():
    async def counts_null_and_awaitable_items_at_each_dimension_of_a_list():
        seen = []
        infos = []

        def resolve(_source, info):
            infos.append(info)
            return [None, [], value_of([value_of(1), None])]

        def hook(path, info):
            assert info is infos[0]
            assert info.field_name == "rows"
            assert info.path.as_list() == ["matrix"]
            seen.append(path.as_list())

        result = experimental_execute_incrementally(
            schema,
            parse("{ matrix: rows @stream(if: false) }"),
            field_resolver=resolve,
            hooks=ExecutionHooks(before_complete_list_item=hook),
        )
        assert isinstance(result, Awaitable)
        assert await result == ({"matrix": [None, [], [1, None]]}, None)
        assert seen == [
            ["matrix", 0],
            ["matrix", 1],
            ["matrix", 2],
            ["matrix", 2, 0],
            ["matrix", 2, 1],
        ]

    @pytest.mark.parametrize("early", [False, True])
    @pytest.mark.parametrize("async_source", [False, True])
    async def passes_the_path_of_the_owning_field_for_initial_and_streamed_rows(
        async_source, early
    ):
        teams = [{"members": [1, 2]}, {"members": [3, 4]}]

        async def team_rows(_info):
            for team in teams:
                yield team

        hook = Recorder()
        result = await execute_incrementally(
            "{ t: teams @stream(initialCount: 1)"
            " { m: members @stream(initialCount: 1) } }",
            {"teams": team_rows if async_source else teams},
            hook,
            enable_early_execution=early,
        )
        assert result.initial_result.data == {"t": [{"m": [1]}]}
        await consume_without_errors(result)
        assert sorted(hook.seen) == [
            ("t.0", "t"),
            ("t.0.m.0", "t.0.m"),
            ("t.0.m.1", "t.0.m"),
            ("t.1", "t"),
            ("t.1.m.0", "t.1.m"),
            ("t.1.m.1", "t.1.m"),
        ]

    async def observes_buffered_rows_only_when_completion_starts():
        hook = Recorder()
        result = await execute_incrementally(
            "{ rows @stream }", {"rows": [[1], value_of([2, 3])]}, hook
        )
        assert hook.seen == []
        await consume_without_errors(result)
        assert sorted(hook.paths) == [
            "rows.0",
            "rows.0.0",
            "rows.1",
            "rows.1.0",
            "rows.1.1",
        ]

    def closes_a_synchronous_iterator_without_completing_more_items_after_abort():
        """Closes a synchronous iterator without completing more items after abort

        In contrast to GraphQL.js, the iterator is not read to its end, since its items
        do not exist before they are pulled.
        """
        controller = AbortController()
        reason = RuntimeError("Too many list items")
        count = 0
        seen: list[Any] = []

        def rows(_info):
            try:
                for value in (1, 2, 3):  # pragma: no branch
                    seen.append(value)
                    yield [value]
            finally:
                seen.append("closed")

        def hook(_path, _info):
            nonlocal count
            count += 1
            if count > 1:
                controller.abort(reason)

        with pytest.raises(AbortedGraphQLExecutionError) as exc_info:
            execute_sync(
                schema,
                parse("{ rows }"),
                {"rows": rows},
                abort_signal=controller.signal,
                hooks=ExecutionHooks(before_complete_list_item=hook),
            )
        assert exc_info.value.__cause__ is reason
        assert count == 2
        assert seen == [1, "closed"]

    async def skips_buffered_items_discarded_before_completion():
        hook = Recorder()
        result = await execute_incrementally(
            "{ numbers @stream(initialCount: 1) }", {"numbers": [1, 2, 3]}, hook
        )
        await result.subsequent_results.aclose()
        assert hook.paths == ["numbers.0"]

    @pytest.mark.parametrize("early", [False, True])
    @pytest.mark.parametrize("async_source", [False, True])
    async def aborts_subsequent_payloads_at_a_shared_cap_and_closes_the_source(
        async_source, early
    ):
        controller = AbortController()
        reason = RuntimeError("List item limit")
        count = closed = 0

        async def async_numbers(_info):
            nonlocal closed
            try:
                for number in range(10):
                    yield number
            finally:
                closed += 1

        def sync_numbers(_info):
            nonlocal closed
            try:
                yield from range(10)
            finally:
                closed += 1

        def hook(_path, _info):
            nonlocal count
            count += 1
            if count > 2:
                controller.abort(reason)

        with no_leftovers():
            result = await execute_incrementally(
                "{ numbers @stream(initialCount: 1) }",
                {"numbers": async_numbers if async_source else sync_numbers},
                hook,
                abort_signal=controller.signal,
                enable_early_execution=early,
            )
            with pytest.raises(RuntimeError, match="List item limit") as exc_info:
                await consume_without_errors(result)
            assert exc_info.value is reason
        assert count == 3
        assert closed == 1

    async def discards_awaitables_in_the_remaining_items_on_abort():
        controller = AbortController()
        finished = Event()
        coroutines = [must_not_be_started() for _ in range(3)]
        row = must_not_be_started()
        with no_leftovers():
            with pytest.raises(AbortedGraphQLExecutionError):
                execute(
                    schema,
                    parse("{ rows }"),
                    {
                        "rows": [
                            row,
                            {coroutines[0]},
                            {1: 2},
                            [coroutines[1], coroutines[2]],
                        ]
                    },
                    abort_signal=controller.signal,
                    hooks=ExecutionHooks(
                        before_complete_list_item=lambda *_args: controller.abort(),
                        async_work_finished=lambda _info: finished.set(),
                    ),
                )
            await wait_for(finished.wait(), 1)
        assert {getcoroutinestate(coro) for coro in [row, *coroutines]} == {CORO_CLOSED}

    async def tracks_the_discarded_item_if_reading_the_hook_fails():
        item = get_running_loop().create_future()
        finished: list[Any] = []
        reads = 0

        class Hooks:
            async_work_finished = finished.append

            @property
            def before_complete_list_item(self) -> Any:
                nonlocal reads
                reads += 1
                if reads == 1:
                    raise RuntimeError("hook lookup failed")
                return None

        with no_leftovers():
            result = execute(
                schema,
                parse("{ numbers }"),
                {"numbers": [item, 2]},
                hooks=cast("ExecutionHooks", Hooks()),
            )
            assert result == (
                {"numbers": [None, 2]},
                [
                    {
                        "message": "hook lookup failed",
                        "locations": [(1, 3)],
                        "path": ["numbers", 0],
                    }
                ],
            )
            for _ in range(3):
                await sleep(0)
            assert finished == []
            item.set_exception(RuntimeError("discarded"))
            for _ in range(5):
                await sleep(0)
            assert len(finished) == 1

    async def reports_a_hook_error_at_the_item_path_and_settles_discarded_items():
        settled = 0

        async def discarded():
            nonlocal settled
            settled += 1
            raise RuntimeError("discarded")

        def hook(_path, _info):
            raise RuntimeError("hook failed")

        with no_leftovers():
            result = execute(
                schema,
                parse("{ rows numbers }"),
                {
                    "rows": [[discarded()], discarded()],
                    "numbers": {discarded(), discarded()},
                },
                hooks=ExecutionHooks(before_complete_list_item=hook),
            )
            assert isinstance(result, ExecutionResult)
            assert result.data == {"rows": [None, None], "numbers": [None, None]}
            assert result.errors
            assert {error.message for error in result.errors} == {"hook failed"}
            assert [error.path for error in result.errors] == [
                ["rows", 0],
                ["rows", 1],
                ["numbers", 0],
                ["numbers", 1],
            ]
            for _ in range(3):
                await sleep(0)
        assert settled == 4

    async def nulls_the_list_if_the_hook_fails_for_a_non_null_item():
        class Source:
            pulls = closed = 0

            def __aiter__(self) -> AsyncIterator[Any]:
                return self

            async def __anext__(self) -> Any:
                self.pulls += 1
                return value_of(self.pulls)

            async def aclose(self) -> None:
                self.closed += 1

        def hook(path, _info):
            if path.key == 1:
                raise RuntimeError("hook failed")

        source = Source()
        with no_leftovers():
            result = execute(
                build_schema("type Query { numbers: [Int!] }"),
                parse("{ numbers }"),
                {"numbers": source},
                hooks=ExecutionHooks(before_complete_list_item=hook),
            )
            assert isinstance(result, Awaitable)
            assert await wait_for(result, 1) == (
                {"numbers": None},
                [
                    {
                        "message": "hook failed",
                        "locations": [(1, 3)],
                        "path": ["numbers", 1],
                    }
                ],
            )
        assert (source.pulls, source.closed) == (2, 1)

    async def closes_an_async_list_that_is_discarded_because_the_hook_fails():
        closed = 0

        class Source:
            def __aiter__(self) -> AsyncIterator[Any]:
                return self

            async def __anext__(self) -> Any:  # pragma: no cover
                pytest.fail("Should not be pulled")

            async def aclose(self) -> None:
                nonlocal closed
                await sleep(0)
                closed += 1

        def hook(path, _info):
            raise RuntimeError(f"hook failed at {path_as_string(path)}")

        with no_leftovers():
            result = await execute_incrementally(
                "{ rows @stream(initialCount: 1) }",
                {"rows": [Source(), Source()]},
                hook,
            )
            assert result.initial_result.data == {"rows": [None]}
            errors = [
                error.message
                async for payload in result.subsequent_results
                for incremental in payload.incremental or ()
                for error in incremental.errors or ()
            ]
            assert errors == ["hook failed at rows.1"]
        assert closed == 2

    async def passes_resolver_info_for_a_deferred_field_in_a_streamed_row():
        hook = Recorder()
        result = await execute_incrementally(
            "{ teams @stream { ... @defer { members } } }",
            {"teams": [{"members": [1]}]},
            hook,
        )
        await consume_without_errors(result)
        assert hook.seen == [
            ("teams.0", "teams"),
            ("teams.0.members.0", "teams.0.members"),
        ]

    def reports_a_coroutine_returned_by_the_hook_at_the_item_path():
        """Reports an async hook as an error and closes its coroutine"""
        coroutines = []

        def hook(_path, _info):
            coroutines.append(must_not_be_started())
            return coroutines[-1]

        with no_leftovers():
            result = execute_sync(
                schema,
                parse("{ numbers }"),
                {"numbers": [1]},
                hooks=ExecutionHooks(before_complete_list_item=hook),
            )
        assert result == (
            {"numbers": [None]},
            [
                {
                    "message": "The before_complete_list_item hook"
                    " must complete synchronously.",
                    "locations": [(1, 3)],
                    "path": ["numbers", 0],
                }
            ],
        )
        assert [getcoroutinestate(coro) for coro in coroutines] == [CORO_CLOSED]

    async def tracks_a_future_returned_by_the_hook_until_it_settles():
        pending = get_running_loop().create_future()
        finished: list[Any] = []
        with no_leftovers():
            result = execute_sync(
                schema,
                parse("{ numbers }"),
                {"numbers": [1]},
                hooks=ExecutionHooks(
                    before_complete_list_item=cast("Any", lambda *_args: pending),
                    async_work_finished=finished.append,
                ),
            )
            assert result.data == {"numbers": [None]}
            for _ in range(3):
                await sleep(0)
            assert finished == []
            assert not pending.done()
            pending.set_exception(RuntimeError("late"))
            for _ in range(5):
                await sleep(0)
            assert len(finished) == 1

    async def discards_the_item_if_the_hook_is_cancelled():
        def hook(_path, _info):
            raise CancelledError

        async def item():
            settled.append("item")

        async def numbers(_info):
            yield item()

        settled: list[str] = []
        with no_leftovers():
            result = execute(
                schema,
                parse("{ numbers }"),
                {"numbers": numbers},
                hooks=ExecutionHooks(before_complete_list_item=hook),
            )
            assert isinstance(result, Awaitable)
            with pytest.raises(CancelledError):
                await result
            await sleep(0)
        assert settled == ["item"]

    def does_not_run_without_a_hook_for_list_items():
        finished: list[Any] = []
        result = execute_sync(
            schema,
            parse("{ numbers }"),
            {"numbers": [1, 2]},
            hooks=ExecutionHooks(finished.append),
        )
        assert result == ExecutionResult({"numbers": [1, 2]}, None)
        assert len(finished) == 1
