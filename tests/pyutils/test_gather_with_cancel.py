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

from ..fixtures import no_leftovers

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
        # some are already done, others are not
        assert await wait_for(gather_with_cancel(future, sleep(0, 2)), 1) == [1, 2]

    async def does_not_suspend_if_everything_is_done():
        futures = [get_running_loop().create_future() for _ in range(2)]
        futures[0].set_result(1)
        futures[1].set_result(2)
        coroutine = gather_with_cancel(*futures)
        with pytest.raises(StopIteration) as exc_info:
            coroutine.send(None)
        assert exc_info.value.value == [1, 2]

    async def raises_an_exception_that_already_exists_and_cancels_the_others():
        pending, failed = (get_running_loop().create_future() for _ in range(2))
        failed.set_exception(RuntimeError("Oops"))
        with pytest.raises(RuntimeError, match="Oops"):
            await wait_for(gather_with_cancel(pending, failed), 1)
        assert pending.cancelled()

    async def postpones_a_cancellation_while_waiting_for_the_cleanup():
        async def work():
            try:
                await Event().wait()
            finally:
                cleaning_up.set()
                await release.wait()

        cleaning_up, release = Event(), Event()
        future = get_running_loop().create_future()
        task = create_task(gather_with_cancel(work(), future))
        await sleep(0)
        await sleep(0)
        future.set_exception(RuntimeError("Oops"))
        await wait_for(cleaning_up.wait(), 1)
        cancel_task(task)
        for _ in range(3):
            await sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(CancelledError):
            await wait_for(task, 1)

    async def awaits_everything_when_cancelled_before_the_tasks_have_started():
        async def work(level):
            await (work(level - 1) if level else Event().wait())

        async def gather_nested():
            await gather_with_cancel(work(1), gather_with_cancel(work(1), work(0)))

        with no_leftovers():
            for ticks in range(5):
                task = create_task(gather_nested())
                for _ in range(ticks):
                    await sleep(0)
                cancel_task(task)
                with pytest.raises(CancelledError):
                    await wait_for(task, 1)
                del task

    @pytest.mark.parametrize("depth", [50, 1000])
    async def cancels_awaitables_on_any_number_of_levels(depth):
        ended = 0

        async def work(level):
            nonlocal ended
            try:
                await gather_with_cancel(
                    *([work(level - 1)] if level else []), Event().wait()
                )
            finally:
                ended += 1

        task = create_task(work(depth))
        for _ in range(2 * depth + 10):
            await sleep(0)
        task.cancel()
        with pytest.raises(CancelledError):
            await wait_for(task, 10)
        assert ended == depth + 1
