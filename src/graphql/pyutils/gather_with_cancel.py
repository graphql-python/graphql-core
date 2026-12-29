"""Run awaitables concurrently with cancellation support."""

from __future__ import annotations

from asyncio import CancelledError, Future, ensure_future, get_running_loop
from typing import TYPE_CHECKING, Any

from .task_cancellation import cancel_task, settle_all

if TYPE_CHECKING:
    from collections.abc import Awaitable

__all__ = ["gather_with_cancel"]


async def gather_with_cancel(*awaitables: Awaitable[Any]) -> list[Any]:
    """Run awaitable objects in the sequence concurrently.

    The first raised exception is propagated to the task that awaits on this function,
    after all pending awaitables in the sequence have been cancelled and have settled.
    The same happens when one of the awaitables or this function itself is cancelled.

    This is different from the default behavior of `asyncio.gather`, which does not
    cancel the other tasks when one of them raises an exception. It is also different
    in that the awaitables are cancelled only once, so that their cleanup is never
    interrupted, even if they also have been cancelled for another reason.
    """
    futures: list[Future[Any]] = [ensure_future(aw) for aw in awaitables]
    pending = len(futures)
    if not pending:
        return []
    waiter: Future[Future[Any]] = get_running_loop().create_future()

    def on_done(future: Future[Any]) -> None:
        nonlocal pending
        pending -= 1
        failed = future.cancelled() or future.exception() is not None
        if (failed or not pending) and not waiter.done():
            waiter.set_result(future)

    for future in futures:
        future.add_done_callback(on_done)
    try:
        (await waiter).result()  # raises the first exception
        return [future.result() for future in futures]
    except (Exception, CancelledError):
        for future in futures:
            cancel_task(future)
        await settle_all(futures)
        raise
