from __future__ import annotations

from asyncio import (
    CancelledError,
    Event,
    create_task,
    gather,
    get_running_loop,
    sleep,
    wait_for,
)
from typing import TYPE_CHECKING

import pytest

from graphql.pyutils import gather_with_cancel, is_awaitable
from graphql.pyutils.task_cancellation import cancel_task

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.anyio


class Controller:
    def reset(self, wait=False):
        self.event = Event()
        if not wait:
            self.event.set()
        self.returned = []


controller = Controller()


async def coroutine(value: int) -> int:
    """Simple coroutine that returns a value."""
    if value > 2:
        raise RuntimeError("Oops")
    await controller.event.wait()
    controller.returned.append(value)
    return value


class CustomAwaitable:
    """Custom awaitable that return a value."""

    def __init__(self, value: int):
        self.value = value
        self.coroutine = coroutine(value)

    def __await__(self):
        return self.coroutine.__await__()


awaitable_factories: dict[str, Callable] = {
    "coroutine": coroutine,
    "task": lambda value: create_task(coroutine(value)),
    "custom": CustomAwaitable,
}

with_all_types_of_awaitables = pytest.mark.parametrize(
    "type_of_awaitable", awaitable_factories
)


def describe_gather_with_cancel():
    @with_all_types_of_awaitables
    async def gathers_all_values(type_of_awaitable: str):
        factory = awaitable_factories[type_of_awaitable]
        values = list(range(3))

        controller.reset()
        aws = [factory(i) for i in values]

        assert await gather(*aws) == values
        assert controller.returned == values

        controller.reset()
        aws = [factory(i) for i in values]

        result = gather_with_cancel(*aws)
        assert is_awaitable(result)

        awaited = await wait_for(result, 1)
        assert awaited == values

    @with_all_types_of_awaitables
    async def raises_on_exception(type_of_awaitable: str):
        factory = awaitable_factories[type_of_awaitable]
        values = list(range(4))

        controller.reset()
        aws = [factory(i) for i in values]

        with pytest.raises(RuntimeError, match="Oops"):
            await gather(*aws)
        assert controller.returned == values[:-1]

        controller.reset()
        aws = [factory(i) for i in values]

        result = gather_with_cancel(*aws)
        assert is_awaitable(result)

        with pytest.raises(RuntimeError, match="Oops"):
            await wait_for(result, 1)
        assert controller.returned == values[:-1]

    @with_all_types_of_awaitables
    async def cancels_on_exception(type_of_awaitable: str):
        factory = awaitable_factories[type_of_awaitable]
        values = list(range(4))

        controller.reset(wait=True)
        aws = [factory(i) for i in values]

        with pytest.raises(RuntimeError, match="Oops"):
            await gather(*aws)
        assert not controller.returned

        # check that the standard gather continues to produce results
        controller.event.set()
        await sleep(0)
        assert controller.returned == values[:-1]

        controller.reset(wait=True)
        aws = [factory(i) for i in values]

        result = gather_with_cancel(*aws)
        assert is_awaitable(result)

        with pytest.raises(RuntimeError, match="Oops"):
            await wait_for(result, 1)
        assert not controller.returned

        # check that gather_with_cancel stops producing results
        controller.event.set()
        await sleep(0)
        assert not controller.returned

    async def cancels_the_other_awaitables_when_one_of_them_is_cancelled():
        async def wait_forever():
            try:
                await Event().wait()
            finally:
                cancelled.append("cancelled")

        cancelled: list[str] = []
        future = get_running_loop().create_future()
        task = create_task(gather_with_cancel(wait_forever(), future, wait_forever()))
        await sleep(0)
        await sleep(0)
        future.cancel()
        with pytest.raises(CancelledError):
            await wait_for(task, 1)
        assert cancelled == ["cancelled", "cancelled"]

    @pytest.mark.parametrize("reason", ["failure", "cancellation"])
    async def waits_for_the_cleanup_of_the_awaitables_without_interrupting_it(reason):
        async def work():
            try:
                await Event().wait()
            finally:
                cleaning_up.set()
                await release.wait()
                cleaned_up.append("cleaned up")

        cleaning_up, release = Event(), Event()
        cleaned_up: list[str] = []
        future = get_running_loop().create_future()
        inner_task = create_task(gather_with_cancel(work(), work()))
        task = create_task(gather_with_cancel(inner_task, future))
        await sleep(0)
        await sleep(0)
        await sleep(0)
        if reason == "failure":
            future.set_exception(RuntimeError("Oops"))
        else:
            task.cancel()
        await wait_for(cleaning_up.wait(), 1)
        cancel_task(inner_task)  # has already been cancelled
        for _ in range(3):
            await sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(RuntimeError if reason == "failure" else CancelledError):
            await wait_for(task, 1)
        assert cleaned_up == ["cleaned up", "cleaned up"]

    async def accepts_no_or_repeated_awaitables():
        assert await gather_with_cancel() == []
        future = get_running_loop().create_future()
        future.set_result(1)
        assert await wait_for(gather_with_cancel(future, future), 1) == [1, 1]
