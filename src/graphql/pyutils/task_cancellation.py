"""Cancel tasks without interrupting their cleanup"""

from __future__ import annotations

from asyncio import (
    CancelledError,
    Future,
    current_task,
    ensure_future,
    get_running_loop,
    wait,
)
from contextlib import suppress
from enum import Enum
from inspect import CORO_CREATED, getcoroutinestate
from threading import local
from types import CoroutineType
from typing import TYPE_CHECKING, Any, cast
from weakref import WeakKeyDictionary

if TYPE_CHECKING:
    from asyncio import Task
    from collections.abc import Awaitable, Coroutine, Iterable, Sequence
    from typing import TypeGuard

__all__ = [
    "CancellingFuture",
    "allow_cancelling_again",
    "cancel_task",
    "finish_cleanup",
    "is_unstarted_coroutine",
    "is_unstarted_task",
    "observe_future",
    "protect_task",
    "run_cleanup",
    "settle_all",
    "unprotect_task",
]

# When a task is cancelled, it runs its cleanup, which may take any time. If the task
# was cancelled again, this would interrupt the cleanup, and things would stay open.
# Therefore, we remember the tasks that we have cancelled as long as they exist, and the
# tasks that are cleaning up for another reason until they have finished this, together
# with whether they shall be cancelled afterwards. The methods provided by tasks cannot
# be used for this, since a cancellation that has already been handled by the task (e.g.
# by using a timeout) does not mean that it is cleaning up.


class _Protection(Enum):
    """The reason why a task must not be cancelled."""

    CANCELLED = "cancelled"
    CLEANING_UP = "cleaning up"
    CANCEL_LATER = "cancel later"


_protected_tasks: WeakKeyDictionary[Future[Any], _Protection] = WeakKeyDictionary()


def _get_protection(task: Future[Any]) -> _Protection | None:
    try:
        return _protected_tasks.get(task)
    except TypeError:  # custom class that is not hashable or weakly referenceable
        return None


def _set_protection(task: Future[Any], protection: _Protection) -> None:
    with suppress(TypeError):  # such a task stays unprotected
        _protected_tasks[task] = protection


def cancel_task(task: Future[Any]) -> bool:
    """Cancel a task, but not more than once and not while it is cleaning up.

    If the task is cleaning up, the cancellation is postponed until this is finished.
    If the task has not yet been started, the cancellation is postponed until it has
    made its first step. Otherwise, its coroutine would never run, and the awaitables
    held by the coroutine would never be awaited.

    Returns whether the task will be cancelled because of this call.
    """
    protection = _get_protection(task)
    if protection is None:
        if task.done():
            return False
        if is_unstarted_task(task):
            task.get_loop().call_soon(cancel_task, task)
        else:
            _set_protection(task, _Protection.CANCELLED)
            task.cancel()
        return True
    if protection is _Protection.CLEANING_UP:
        _set_protection(task, _Protection.CANCEL_LATER)
        return True
    return False


def is_unstarted_task(task: Future[Any]) -> bool:
    """Check whether the future is a task that has not made its first step."""
    get_coro = getattr(task, "get_coro", None)
    return get_coro is not None and is_unstarted_coroutine(get_coro())


def is_unstarted_coroutine(value: Any) -> TypeGuard[CoroutineType]:
    """Check whether the value is a coroutine that has not made its first step."""
    return isinstance(value, CoroutineType) and getcoroutinestate(value) == CORO_CREATED


def protect_task(task: Future[Any]) -> bool:
    """Protect a task that is cleaning up from being cancelled with ``cancel_task()``.

    Returns False if the task has already been protected. Otherwise, the caller must
    remove the protection again with ``unprotect_task()``.
    """
    if _get_protection(task) is not None:
        return False
    _set_protection(task, _Protection.CLEANING_UP)
    return True


def unprotect_task(task: Future[Any]) -> bool:
    """Remove the protection of a task that was cleaning up.

    Returns whether the task shall be cancelled now.
    """
    protection = _get_protection(task)
    if protection is None:
        return False
    del _protected_tasks[task]
    return protection is _Protection.CANCEL_LATER


def allow_cancelling_again(task: Future[Any]) -> None:
    """Allow to cancel a task again that has obviously ignored its cancellation."""
    if _get_protection(task) is _Protection.CANCELLED:
        del _protected_tasks[task]


async def finish_cleanup(cleanup: Awaitable[Any]) -> None:
    """Await a cleanup without being interrupted by ``cancel_task()``.

    If the current task shall have been cancelled meanwhile, this is done afterwards.
    """
    task = cast("Task[Any]", current_task())
    protected = protect_task(task)
    try:
        await cleanup
    finally:
        cancelled = protected and unprotect_task(task)
    if cancelled:
        raise CancelledError


_running_cleanups: set[Future[Any]] = set()


def run_cleanup(cleanup: Coroutine[Any, Any, None]) -> Future[None]:
    """Run a cleanup in its own task and return this task.

    It can be awaited with ``asyncio.shield()``, so that the cleanup goes on when the
    task waiting for it is cancelled.
    """
    task = ensure_future(cleanup)
    # keep a reference to the task so that it is not garbage collected
    _running_cleanups.add(task)
    task.add_done_callback(_running_cleanups.discard)
    task.add_done_callback(observe_future)
    return task


class _CancelledLevels(local):
    """The number of levels that are currently being cancelled in this thread."""

    count = 0


_cancelled_levels = _CancelledLevels()


class CancellingFuture(Future):
    """A future to wait for the given tasks, which are cancelled together with it.

    The tasks are cancelled immediately and not only when the waiting task continues.
    Otherwise, something that is awaited by several tasks on different levels would be
    cancelled repeatedly. If the tasks are nested very deeply, this is only done for a
    limited number of levels, and then continued by the waiting tasks.
    """

    def __init__(self, tasks: Sequence[Future[Any]]) -> None:
        super().__init__(loop=get_running_loop())
        self._tasks = tasks

    def cancel(self, msg: Any = None) -> bool:
        """Cancel the future and the tasks."""
        if _cancelled_levels.count < 100:
            _cancelled_levels.count += 1
            try:
                for task in self._tasks:
                    cancel_task(task)
            finally:
                _cancelled_levels.count -= 1
        return super().cancel(msg)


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
