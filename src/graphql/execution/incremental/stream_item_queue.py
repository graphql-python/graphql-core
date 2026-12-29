"""Queue of stream item results"""

from __future__ import annotations

from asyncio import (
    CancelledError,
    Event,
    Future,
    Queue,
    QueueEmpty,
    Semaphore,
    ensure_future,
    gather,
    get_running_loop,
    isfuture,
    shield,
    wait,
)
from typing import TYPE_CHECKING, Any, NamedTuple

from ...pyutils.is_awaitable import is_awaitable
from ..executor import is_unstarted_coroutine

if TYPE_CHECKING:
    from asyncio import Task
    from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Sequence

    from ...pyutils import AwaitableOrValue
    from .work_queue import WorkResult

    AbortFn = Callable[[BaseException | None], AwaitableOrValue[None]]

__all__ = ["StreamItemQueue"]

_END: Any = object()  # sentinel marking the normal end of the stream


class _Entry(NamedTuple):
    """An entry with the result of a stream item."""

    result: WorkResult | Future[WorkResult]
    abort: AbortFn | None


class _ErrorEntry(NamedTuple):
    """An entry marking the failure of the stream."""

    error: BaseException


def cancel_aborted(future: Future[Any]) -> None:
    """Cancel the future of an execution that is also aborted.

    If the task was cancelled before its first step, the coroutines held by it would
    never be awaited. After it has been started, it notices that the execution has been
    aborted and closes them. Every nested task needs one more iteration of the event
    loop for this, so that a few iterations are granted before it is cancelled.
    """
    get_coro = getattr(future, "get_coro", None)
    if get_coro is None or not is_unstarted_coroutine(get_coro()):
        future.cancel()
        return

    def cancel_later(remaining_iterations: int) -> None:
        if remaining_iterations:
            loop.call_soon(cancel_later, remaining_iterations - 1)
        else:
            future.cancel()

    loop = future.get_loop()
    loop.call_soon(cancel_later, 10)


class StreamItemQueue:
    """An ordered queue of stream item results with back-pressure.

    The queue is fed by a producer coroutine which pushes the stream item
    results in source order, either settled or as pending futures when items
    are completed early. The queue buffers up to ``capacity`` entries; when
    the buffer is full, pushing blocks, which paces the producer.

    The batches of settled results are consumed via :meth:`batches`, which
    preserves the source order: a still pending head entry delays delivery,
    while consecutive already settled entries are delivered together in one
    batch. This implements the stream queue interface consumed by the
    :class:`~graphql.execution.incremental.WorkQueue` scheduler.

    In eager mode, the producer is started as soon as possible; otherwise it
    is started lazily when the batches are first consumed.

    Aborting the queue discards all results that have not been delivered: the
    work belonging to them is aborted, and pending item futures are cancelled.
    The producer is cancelled as well, and the cleanup callback is run after
    these cancellations have settled. This is done only once and will also be
    finished when the consumer waiting for it is cancelled.

    For internal use only.
    """

    def __init__(
        self,
        produce: Callable[[StreamItemQueue], Coroutine[Any, Any, None]],
        on_abort: AbortFn | None = None,
        eager: bool = False,
        capacity: int = 100,
    ) -> None:
        """Initialize the queue with a producer and an abort callback."""
        self._produce = produce
        self._on_abort = on_abort
        self._eager = eager
        self._entries: Queue[Any] = Queue()
        self._free_capacity = Semaphore(capacity)
        self._held_entry: Any = None
        self._started = Event()
        self._producer_task: Task[None] | None = None
        self._cleanup_task: Task[None] | None = None
        self._pending_futures: dict[Future[WorkResult], AbortFn | None] = {}
        self._discarded_futures: set[Future[WorkResult]] = set()
        self._discarded_work: list[Awaitable[Any]] = []
        self._failure: BaseException | None = None
        self._aborted = False
        self._discarded = False
        self._finished = False
        self._stopped = False
        if eager:
            try:
                get_running_loop()
            except RuntimeError:
                pass  # no running event loop yet, start on first consumption
            else:
                self._start()

    def _start(self) -> None:
        """Start the producer task if it has not been started yet."""
        if self._producer_task is None and not self._aborted:
            self._producer_task = ensure_future(self._run())

    async def _run(self) -> None:
        """Run the producer, finishing the queue when it is done."""
        if not self._eager:
            await self._started.wait()
        last_entry = _END
        try:
            await self._produce(self)
        except (Exception, CancelledError) as error:
            if self._aborted:
                if isinstance(error, CancelledError):
                    raise
                return  # the source failed while it was being cancelled
            # settle the pending item futures and clean up the source
            # before delivering the failure
            self._aborted = True
            self._failure = error
            self._discard_pending(error)
            await self._clean_up(error)
            last_entry = _ErrorEntry(error)
        else:
            if self._aborted:
                return  # the source ignored that it was being cancelled
            self._finished = True
        if not self._discarded:
            self._entries.put_nowait(last_entry)

    async def push(
        self, result: WorkResult | Future[WorkResult], abort: AbortFn | None = None
    ) -> None:
        """Push a settled or still pending stream item result onto the queue.

        If the result is discarded before it has been delivered, the given function
        is called to abort the work belonging to the item.

        Blocks when the queue has reached its capacity, pacing the producer.
        """
        if isfuture(result):
            self._pending_futures[result] = abort
            result.add_done_callback(self._forget_future)
        entry = _Entry(result, abort)
        try:
            await self._free_capacity.acquire()
        except CancelledError:
            self._discard_entry(entry, None)
            raise
        self._entries.put_nowait(entry)

    def _forget_future(self, future: Future[WorkResult]) -> None:
        """Forget an item future that is done."""
        self._pending_futures.pop(future, None)

    async def batches(self) -> AsyncIterator[Sequence[WorkResult]]:
        """Iterate over the batches of settled stream item results in order.

        Starts the producer on the first iteration step. A failure of the
        stream is raised only after all results settled before the failure
        have been delivered.
        """
        self._start()
        self._started.set()
        entries = self._entries
        while True:
            entry, self._held_entry = self._held_entry, None
            if entry is None:
                entry = await entries.get()
                self._free_capacity.release()
            if entry is _END:
                self._stopped = True
                return
            if isinstance(entry, _ErrorEntry):
                raise entry.error
            result = entry.result
            if isfuture(result):
                if not result.done():
                    self._held_entry = entry  # can still be discarded
                    await wait([result])
                    if self._held_entry is None:
                        return
                    self._held_entry = None
                error = (
                    # the item has been discarded because the source has failed
                    self._failure
                    if result in self._discarded_futures
                    else get_error(result)
                )
                if error is not None:
                    cleanup = self.abort(error)
                    if cleanup is not None:
                        await cleanup
                    raise error
                result = result.result()
            batch = [result]
            while True:
                try:
                    entry = entries.get_nowait()
                except QueueEmpty:
                    break
                self._free_capacity.release()
                if entry is _END:
                    # allow peeking ahead to see that the stream has stopped
                    self._stopped = True
                    self._held_entry = entry  # finish after delivering this batch
                    break
                if isinstance(entry, _ErrorEntry):
                    self._held_entry = entry  # deliver the current batch first
                    break
                result = entry.result
                if isfuture(result):
                    if (
                        not result.done()
                        or result in self._discarded_futures
                        or get_error(result) is not None
                    ):
                        self._held_entry = entry  # deliver the current batch first
                        break
                    result = result.result()
                batch.append(result)
            yield batch

    def is_stopped(self) -> bool:
        """Check whether the stream is known to have stopped normally."""
        return self._stopped

    def is_aborted(self) -> bool:
        """Check whether the stream has been aborted or has failed."""
        return self._aborted

    def abort(self, reason: BaseException | None = None) -> Awaitable[Any] | None:
        """Abort the stream with an optional reason.

        Discards everything that has not been delivered and returns an awaitable
        for the asynchronous part of the cleanup, or None when the whole cleanup
        could be run synchronously or has already been finished.
        """
        self._discarded = True
        self._discard_entries(reason)
        self._discard_pending(reason)
        # If the source finished normally or failed, it must not be cleaned up again.
        clean_up_source = not self._aborted and not self._finished
        self._aborted = True
        producer_task = self._producer_task
        if producer_task is not None and producer_task.done():
            producer_task = None
        if clean_up_source:
            if producer_task is None:
                # nothing to settle asynchronously, just run the cleanup callback
                on_abort = self._on_abort
                cleanup = None if on_abort is None else on_abort(reason)
                return cleanup if is_awaitable(cleanup) else None
            producer_task.cancel()
            self._cleanup_task = ensure_future(self._clean_up(reason, producer_task))
        elif self._discarded_work and self._cleanup_task is None:
            self._cleanup_task = ensure_future(self._settle_discarded())
        tasks = [
            task
            for task in (producer_task, self._cleanup_task)
            if task is not None and not task.done()
        ]
        # The cleanup shall be finished even if nobody waits for it any more.
        return shield(gather(*tasks, return_exceptions=True)) if tasks else None

    def _discard_entries(self, reason: BaseException | None) -> None:
        """Discard all buffered entries."""
        entries = self._entries
        held_entry, self._held_entry = self._held_entry, None
        if held_entry is not None:
            self._discard_entry(held_entry, reason)
        while not entries.empty():
            self._discard_entry(entries.get_nowait(), reason)

    def _discard_entry(self, entry: Any, reason: BaseException | None) -> None:
        """Discard an entry, aborting the work belonging to it."""
        if isinstance(entry, _Entry) and entry.abort is not None:
            self._abort_work(entry.abort, reason)

    def _discard_pending(self, reason: BaseException | None) -> None:
        """Cancel all pending item futures and abort the work belonging to them."""
        pending_futures, self._pending_futures = self._pending_futures, {}
        for future, abort in pending_futures.items():
            cancel_aborted(future)
            self._discarded_futures.add(future)
            self._discarded_work.append(future)
            if abort is not None:
                self._abort_work(abort, reason)

    def _abort_work(self, abort: AbortFn, reason: BaseException | None) -> None:
        """Abort the work belonging to a discarded item."""
        cleanup = abort(reason)
        if is_awaitable(cleanup):
            self._discarded_work.append(ensure_future(cleanup))

    async def _settle_discarded(self) -> None:
        """Wait until all discarded work has settled."""
        while self._discarded_work:
            discarded_work, self._discarded_work = self._discarded_work, []
            await gather(*discarded_work, return_exceptions=True)

    async def _clean_up(
        self, reason: BaseException | None, producer_task: Task[None] | None = None
    ) -> None:
        """Wait until all work has settled, then run the abort callback."""
        if producer_task is not None:
            await gather(producer_task, return_exceptions=True)
        await self._settle_discarded()
        on_abort = self._on_abort
        if on_abort is not None:
            cleanup = on_abort(reason)
            if is_awaitable(cleanup):
                await cleanup


def get_error(future: Future[Any]) -> BaseException | None:
    """Get the error of a future that is done, if it has failed or was cancelled."""
    return CancelledError() if future.cancelled() else future.exception()
