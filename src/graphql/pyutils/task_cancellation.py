"""Cancel tasks without interrupting their cleanup"""

from __future__ import annotations

from asyncio import ensure_future, wait
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

if TYPE_CHECKING:
    from asyncio import Future
    from collections.abc import Awaitable, Iterable

__all__ = [
    "cancel_task",
    "observe_future",
    "protect_task",
    "settle_all",
    "unprotect_task",
]

# When a task is cancelled, it runs its cleanup, which may take any time. If the task
# was cancelled again, this would interrupt the cleanup, and things would stay open.
# Therefore, we remember all tasks that have already been cancelled or that are cleaning
# up for another reason, together with whether another cancellation was requested. The
# methods provided by tasks cannot be used for this, since a cancellation that has been
# handled by the task (e.g. by using a timeout) does not mean that it is cleaning up.
_protected_tasks: WeakKeyDictionary[Future[Any], bool] = WeakKeyDictionary()


def cancel_task(task: Future[Any]) -> None:
    """Cancel a task, but not more than once and not while it is cleaning up.

    If the task is protected, the cancellation is only remembered.
    """
    if task in _protected_tasks:
        _protected_tasks[task] = True
    elif not task.done():
        _protected_tasks[task] = False
        task.cancel()


def protect_task(task: Future[Any]) -> bool:
    """Protect a task from being cancelled with ``cancel_task()``.

    Returns False if the task has already been protected. Otherwise, the caller must
    remove the protection again with ``unprotect_task()``.
    """
    if task in _protected_tasks:
        return False
    _protected_tasks[task] = False
    return True


def unprotect_task(task: Future[Any]) -> bool:
    """Remove the protection of a task.

    Returns whether a cancellation of the task has been requested meanwhile.
    """
    return _protected_tasks.pop(task, False)


async def settle_all(awaitables: Iterable[Awaitable[Any]]) -> None:
    """Wait until all the given awaitables have settled, ignoring their outcome.

    Unlike with ``asyncio.gather()``, the awaitables are not cancelled when the task
    waiting for them is cancelled.
    """
    futures = {ensure_future(awaitable) for awaitable in awaitables}
    if futures:
        for future in futures:
            future.add_done_callback(observe_future)
        await wait(futures)


def observe_future(future: Future[Any]) -> None:
    """Retrieve the exception of a future, so that it is not reported as lost."""
    if not future.cancelled():
        future.exception()
