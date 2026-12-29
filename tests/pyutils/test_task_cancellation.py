from asyncio import (
    CancelledError,
    Event,
    Task,
    current_task,
    ensure_future,
    gather,
    get_running_loop,
    sleep,
    wait_for,
)
from typing import Any

import pytest

from graphql.pyutils.task_cancellation import (
    allow_cancelling_again,
    cancel_task,
    protect_task,
    settle_all,
    unprotect_task,
)

from ..fixtures import no_leftovers

pytestmark = pytest.mark.anyio


class Work:
    """Work that needs some time for its cleanup when it is cancelled"""

    def __init__(self) -> None:
        self.started, self.cleaning_up, self.release = Event(), Event(), Event()
        self.cleaned_up = False
        self.task = ensure_future(self.run())

    async def run(self) -> None:
        self.started.set()
        try:
            await Event().wait()
        finally:
            self.cleaning_up.set()
            await self.release.wait()
            self.cleaned_up = True


def describe_cancel_task():
    async def does_not_interrupt_the_cleanup_of_a_cancelled_task():
        work = Work()
        await wait_for(work.started.wait(), 1)
        cancel_task(work.task)
        cancel_task(work.task)
        await wait_for(work.cleaning_up.wait(), 1)
        cancel_task(work.task)
        await sleep(0)
        work.release.set()
        await gather(work.task, return_exceptions=True)
        assert work.task.cancelled()
        assert work.cleaned_up

    async def ignores_a_task_that_is_done():
        task = ensure_future(sleep(0))
        await task
        cancel_task(task)
        assert not task.cancelled()
        assert protect_task(task)
        assert unprotect_task(task) is False


def describe_protect_task():
    async def postpones_the_cancellation_of_a_protected_task():
        cleaning_up, release = Event(), Event()
        requested = []

        async def clean_up():
            task = current_task()
            assert task is not None
            assert protect_task(task)
            assert not protect_task(task)  # can only be protected once
            cleaning_up.set()
            await release.wait()
            requested.append(unprotect_task(task))
            await Event().wait()

        task = ensure_future(clean_up())
        await wait_for(cleaning_up.wait(), 1)
        cancel_task(task)
        await sleep(0)
        release.set()
        for _ in range(3):
            await sleep(0)
        assert requested == [True]
        assert not task.done()
        cancel_task(task)  # not protected any more
        await gather(task, return_exceptions=True)
        assert task.cancelled()


class CustomTask:
    """A task that is neither hashable nor weakly referenceable"""

    __slots__ = ("task",)
    __hash__ = None  # type: ignore[assignment]

    def __init__(self, task: Task) -> None:
        self.task = task

    def __getattr__(self, name: str) -> Any:
        return getattr(self.task, name)


def describe_custom_tasks():
    async def leaves_tasks_unprotected_that_cannot_be_remembered():
        work = Work()
        task: Any = CustomTask(work.task)
        await wait_for(work.started.wait(), 1)
        assert protect_task(task)
        assert unprotect_task(task) is False
        allow_cancelling_again(task)
        assert cancel_task(task)
        await wait_for(work.cleaning_up.wait(), 1)
        work.release.set()
        await gather(work.task, return_exceptions=True)
        assert work.cleaned_up


def describe_settle_all():
    async def waits_for_all_awaitables_and_ignores_their_outcome():
        async def fail():
            await sleep(0)
            raise RuntimeError("failed")

        future = get_running_loop().create_future()
        future.cancel()
        with no_leftovers():
            await settle_all([])
            await wait_for(settle_all([fail(), sleep(0), future]), 1)

    async def does_not_cancel_the_awaitables():
        work = Work()
        failing = get_running_loop().create_future()
        with no_leftovers():
            task = ensure_future(settle_all([work.task, failing]))
            await wait_for(work.started.wait(), 1)
            task.cancel()
            await gather(task, return_exceptions=True)
            assert task.cancelled()
            assert not work.task.done()
            failing.set_exception(RuntimeError("failed"))
            work.task.cancel()
            work.release.set()
            with pytest.raises(CancelledError):
                await work.task
