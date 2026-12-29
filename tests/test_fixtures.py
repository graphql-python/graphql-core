"""Tests for the test fixtures"""

from asyncio import Event, ensure_future, get_running_loop, sleep
from typing import Any

import pytest

from .fixtures import no_leftovers

pytestmark = pytest.mark.anyio


async def nested_coroutine(inner=None):
    await (inner or sleep(0))


def leave_coroutine(depth=0):
    """Leave an unawaited coroutine behind that can only be garbage collected"""
    coroutine = nested_coroutine()
    for _ in range(depth):
        coroutine = nested_coroutine(coroutine)
    cycle: list[Any] = [coroutine]
    cycle.append(cycle)


async def leave_task():
    """Leave pending tasks behind

    In PyPy, the last ones may still be referenced by compiled code.
    """

    async def wait_forever():
        event = Event()
        await event.wait()

    for _ in range(10):
        ensure_future(wait_forever())  # noqa: RUF006
        await sleep(0)


async def leave_failed_future():
    """Leave a future behind whose exception is not retrieved"""
    get_running_loop().create_future().set_exception(RuntimeError("lost"))


async def check(leave=None):
    with no_leftovers():
        if leave:
            await leave()


def describe_no_leftovers():
    async def passes_if_nothing_is_left_behind():
        await check()
        await check(lambda: nested_coroutine(nested_coroutine()))

    @pytest.mark.parametrize("depth", [0, 1, 10])
    async def reports_coroutines_that_are_never_awaited(depth):
        async def leave():
            leave_coroutine(depth)

        with pytest.raises(AssertionError, match="was never awaited") as exc_info:
            await check(leave)
        assert str(exc_info.value).count("was never awaited") == depth + 1

    async def reports_coroutines_that_have_been_created_before():
        held: list[Any] = [nested_coroutine()]

        async def leave():
            held.append(held)
            held.clear()

        with pytest.raises(AssertionError, match="was never awaited"):
            await check(leave)

    async def ignores_what_has_been_left_behind_before():
        leave_coroutine(10)
        await check()

    async def reports_pending_tasks_that_are_destroyed():
        with pytest.raises(AssertionError, match="Task was destroyed"):
            await check(leave_task)

    async def reports_exceptions_that_are_never_retrieved():
        with pytest.raises(AssertionError, match="exception was never retrieved"):
            await check(leave_failed_future)
