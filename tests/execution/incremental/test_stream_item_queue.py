"""Unit tests for the stream item queue.

These tests cover the asyncio-specific seams of the stream item queue that
are not (or not deterministically) reachable via the defer/stream test
suites, especially the batching of pending entries and the abort paths.
"""

from __future__ import annotations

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
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import pytest

from graphql.execution.incremental import StreamItemQueue, WorkResult
from graphql.pyutils import is_awaitable

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def make_queue(
    produce: Callable[[StreamItemQueue], Any],
    on_abort: Callable[[BaseException | None], Awaitable[None] | None] | None = None,
    eager: bool = False,
    capacity: int = 100,
) -> StreamItemQueue:
    return StreamItemQueue(produce, on_abort, eager=eager, capacity=capacity)


async def collect_batches(queue: StreamItemQueue) -> list[Sequence[WorkResult]]:
    return [batch async for batch in queue.batches()]


def describe_stream_item_queue():
    async def delivers_settled_results_in_one_batch():
        async def produce(queue: StreamItemQueue) -> None:
            await queue.push(WorkResult(1))
            await queue.push(WorkResult(2))

        queue = make_queue(produce)
        assert not queue.is_stopped()
        batches = await collect_batches(queue)
        assert batches == [[WorkResult(1), WorkResult(2)]]
        assert queue.is_stopped()

    async def delivers_batches_in_order_with_pending_futures():
        loop_futures: list[Future[WorkResult]] = []

        async def produce(queue: StreamItemQueue) -> None:
            loop = get_running_loop()
            first: Future[WorkResult] = loop.create_future()
            second: Future[WorkResult] = loop.create_future()
            loop_futures.extend([first, second])
            await queue.push(first)
            await queue.push(second)
            await queue.push(WorkResult(3))
            # settle out of order: the batches must stay in source order
            second.set_result(WorkResult(2))
            first.set_result(WorkResult(1))

        queue = make_queue(produce)
        batches = await collect_batches(queue)
        assert batches in (
            [[WorkResult(1), WorkResult(2), WorkResult(3)]],
            [[WorkResult(1)], [WorkResult(2), WorkResult(3)]],
        )

    async def holds_back_pending_futures_at_the_end_of_a_batch():
        release = Event()

        async def produce(queue: StreamItemQueue) -> None:
            await queue.push(WorkResult(1))
            loop = get_running_loop()
            future: Future[WorkResult] = loop.create_future()
            await queue.push(future)

            async def settle_later() -> None:
                await release.wait()
                future.set_result(WorkResult(2))

            task = ensure_future(settle_later())
            release.set()
            await task

        queue = make_queue(produce)
        batches = await collect_batches(queue)
        assert batches == [[WorkResult(1)], [WorkResult(2)]]

    async def raises_stream_failure_after_delivering_settled_results():
        error = RuntimeError("stream failed")

        async def produce(queue: StreamItemQueue) -> None:
            await queue.push(WorkResult(1))
            raise error

        queue = make_queue(produce)
        batches: list[Sequence[WorkResult]] = []

        async def consume() -> None:
            async for batch in queue.batches():
                batches.append(batch)  # noqa: PERF401

        with pytest.raises(RuntimeError, match="stream failed"):
            await consume()
        assert batches == [[WorkResult(1)]]
        assert not queue.is_stopped()

    async def runs_cleanup_before_delivering_a_stream_failure():
        cleaned_up: list[BaseException | None] = []

        async def produce(_queue: StreamItemQueue) -> None:
            raise RuntimeError("stream failed")

        async def async_cleanup() -> None:
            cleaned_up.append(None)

        def on_abort(reason: BaseException | None) -> Awaitable[None]:
            cleaned_up.append(reason)
            return async_cleanup()

        queue = make_queue(produce, on_abort)
        with pytest.raises(RuntimeError, match="stream failed"):
            await collect_batches(queue)
        assert len(cleaned_up) == 2
        assert isinstance(cleaned_up[0], RuntimeError)

    async def delivers_rejection_of_a_pending_head_after_cleanup():
        aborted: list[BaseException | None] = []

        async def produce(queue: StreamItemQueue) -> None:
            loop = get_running_loop()
            failing: Future[WorkResult] = loop.create_future()
            failing.set_exception(RuntimeError("item failed"))
            await queue.push(failing)
            await Event().wait()  # never finishes normally

        queue = make_queue(produce, aborted.append)
        with pytest.raises(RuntimeError, match="item failed"):
            await collect_batches(queue)
        assert len(aborted) == 1
        assert queue.abort() is None  # already aborted

    async def holds_back_a_rejected_future_at_the_end_of_a_batch():
        async def produce(queue: StreamItemQueue) -> None:
            await queue.push(WorkResult(1))
            loop = get_running_loop()
            failing: Future[WorkResult] = loop.create_future()
            failing.set_exception(RuntimeError("item failed"))
            await queue.push(failing)

        queue = make_queue(produce)
        batches: list[Sequence[WorkResult]] = []

        async def consume() -> None:
            async for batch in queue.batches():
                batches.append(batch)  # noqa: PERF401

        with pytest.raises(RuntimeError, match="item failed"):
            await consume()
        assert batches == [[WorkResult(1)]]

    async def starts_the_producer_eagerly_when_a_loop_is_running():
        started = Event()

        async def produce(queue: StreamItemQueue) -> None:
            started.set()
            await queue.push(WorkResult(1))

        queue = make_queue(produce, eager=True)
        await sleep(0)
        assert started.is_set()  # started before consumption
        batches = await collect_batches(queue)
        assert batches == [[WorkResult(1)]]

    def starts_the_producer_lazily_without_a_running_loop():
        async def produce(_queue: StreamItemQueue) -> None:
            return  # pragma: no cover

        queue = make_queue(produce, eager=True)  # no loop running here
        assert queue._producer_task is None  # noqa: SLF001

    async def aborting_an_unconsumed_queue_runs_the_cleanup_synchronously():
        aborted: list[BaseException | None] = []

        async def produce(_queue: StreamItemQueue) -> None:
            return  # pragma: no cover

        queue = make_queue(produce, aborted.append)
        reason = RuntimeError("abort")
        assert queue.abort(reason) is None
        assert aborted == [reason]

    async def aborting_a_started_queue_cancels_the_producer():
        aborted: list[BaseException | None] = []
        parked = Event()

        async def produce(_queue: StreamItemQueue) -> None:
            parked.set()
            await Event().wait()  # park forever

        queue = make_queue(produce, aborted.append, eager=True)
        await parked.wait()
        cleanup = queue.abort()
        assert is_awaitable(cleanup)
        await cleanup
        assert aborted == [None]
        producer_task = queue._producer_task  # noqa: SLF001
        assert producer_task is not None
        assert producer_task.cancelled()

    async def aborting_a_started_queue_cancels_pending_item_futures():
        pending: list[Future[WorkResult]] = []

        async def parked_item() -> WorkResult:
            await Event().wait()  # park forever
            return WorkResult(None)  # pragma: no cover

        async def produce(queue: StreamItemQueue) -> None:
            future = ensure_future(parked_item())
            pending.append(future)
            await queue.push(future)

        queue = make_queue(produce, eager=True)
        while not pending:  # noqa: ASYNC110
            await sleep(0)
        await sleep(0)  # let the producer finish normally
        cleanup = queue.abort()
        assert is_awaitable(cleanup)
        await cleanup
        assert pending[0].cancelled()

    async def aborting_an_unconsumed_queue_without_cleanup_callback():
        async def produce(_queue: StreamItemQueue) -> None:
            return  # pragma: no cover

        queue = make_queue(produce)
        assert queue.abort() is None

    async def awaiting_cleanup_settles_pending_item_futures():
        pushed = Event()

        async def parked_item() -> WorkResult:
            await Event().wait()  # park forever
            return WorkResult(None)  # pragma: no cover

        async def produce(queue: StreamItemQueue) -> None:
            await queue.push(ensure_future(parked_item()))
            pushed.set()
            await Event().wait()  # park forever

        queue = make_queue(produce, eager=True)
        await pushed.wait()
        cleanup = queue.abort()
        assert is_awaitable(cleanup)
        await cleanup

    async def aborting_after_normal_finish_skips_the_cleanup_callback():
        aborted: list[BaseException | None] = []

        async def produce(queue: StreamItemQueue) -> None:
            await queue.push(WorkResult(1))

        queue = make_queue(produce, aborted.append)
        batches = await collect_batches(queue)
        assert batches == [[WorkResult(1)]]
        assert queue.abort() is None
        assert aborted == []  # the source finished and must not be cleaned up

    async def awaiting_cleanup_awaits_the_abort_callback():
        cleanup_done = Event()
        parked = Event()

        async def produce(_queue: StreamItemQueue) -> None:
            parked.set()
            await Event().wait()  # park forever

        async def async_cleanup() -> None:
            await sleep(0)
            cleanup_done.set()

        def on_abort(_reason: BaseException | None) -> Awaitable[None]:
            return async_cleanup()

        queue = make_queue(produce, on_abort, eager=True)
        await parked.wait()
        cleanup = queue.abort()
        assert is_awaitable(cleanup)
        await cleanup
        assert cleanup_done.is_set()

    async def consumer_cancellation_does_not_settle_pending_items():
        pushed = Event()

        async def produce(queue: StreamItemQueue) -> None:
            future: Future[WorkResult] = get_running_loop().create_future()
            await queue.push(future)
            pushed.set()
            await Event().wait()  # park forever

        queue = make_queue(produce)

        async def consume() -> None:
            async for _batch in queue.batches():  # pragma: no cover
                pass

        consumer = ensure_future(consume())
        await pushed.wait()
        consumer.cancel()
        with pytest.raises(CancelledError):
            await consumer
        cleanup = queue.abort()
        assert is_awaitable(cleanup)
        await cleanup

    async def does_not_block_when_the_source_ends_while_the_queue_is_full():
        aborted: list[BaseException | None] = []

        async def produce(queue: StreamItemQueue) -> None:
            await queue.push(WorkResult(1))

        queue = make_queue(produce, aborted.append, eager=True, capacity=1)
        for _ in range(3):
            await sleep(0)
        assert queue.abort() is None  # the producer is already done
        assert aborted == []  # the source finished and must not be cleaned up

    async def does_not_block_when_the_source_fails_while_the_queue_is_full():
        aborted: list[BaseException | None] = []

        async def produce(queue: StreamItemQueue) -> None:
            await queue.push(WorkResult(1))
            raise RuntimeError("boom")

        queue = make_queue(produce, aborted.append, eager=True, capacity=1)
        for _ in range(3):
            await sleep(0)
        assert len(aborted) == 1  # the producer has already run the cleanup
        assert queue.abort() is None  # the producer is already done
        assert len(aborted) == 1  # the cleanup must not run again

    async def aborts_a_producer_whose_source_has_cancelled_its_own_task():
        async def produce(queue: StreamItemQueue) -> None:
            # like a timeout that does not take back its cancellation request
            task = current_task()
            assert task is not None
            get_running_loop().call_soon(task.cancel)
            with suppress(CancelledError):
                await Event().wait()
            await queue.push(WorkResult(1))
            await Event().wait()

        queue = make_queue(produce, eager=True)
        assert await wait_for(anext(queue.batches()), 1) == [WorkResult(1)]
        cleanup = queue.abort()
        assert cleanup is not None
        await wait_for(cleanup, 1)

    def describe_discarding_results():
        def _abort_spy() -> tuple[list[Any], Any]:
            reasons: list[Any] = []

            def abort(reason: BaseException | None) -> Awaitable[None]:
                reasons.append(reason)
                return sleep(0)

            return reasons, abort

        async def aborts_the_work_of_buffered_and_pending_results_only_once():
            reasons, abort = _abort_spy()
            reason = RuntimeError("closed")
            done: Future[WorkResult] = Future()
            done.set_result(WorkResult(2))
            pending: Future[WorkResult] = Future()

            async def produce(queue: StreamItemQueue) -> None:
                await queue.push(WorkResult(1), abort)
                await queue.push(done, abort)
                await queue.push(pending, abort)
                await queue.push(WorkResult(3))
                pushed.set()

            pushed = Event()
            queue = StreamItemQueue(produce, eager=True)
            await wait_for(pushed.wait(), 1)
            cleanup = queue.abort(reason)
            assert cleanup is not None
            await wait_for(cleanup, 1)
            assert pending.cancelled()
            assert set(reasons) == {reason}
            assert len(reasons) >= 3
            reasons.clear()
            assert queue.abort() is None
            assert reasons == []

        async def does_not_abort_the_work_of_delivered_results():
            reasons, abort = _abort_spy()

            async def produce(queue: StreamItemQueue) -> None:
                await queue.push(WorkResult(1), abort)
                await Event().wait()

            queue = StreamItemQueue(produce, eager=True)
            batches = queue.batches()
            assert await wait_for(anext(batches), 1) == [WorkResult(1)]
            cleanup = queue.abort()
            assert cleanup is not None
            await wait_for(cleanup, 1)
            assert reasons == []

        async def aborts_the_work_of_a_result_waiting_for_free_capacity():
            reasons, abort = _abort_spy()

            async def produce(queue: StreamItemQueue) -> None:
                await queue.push(WorkResult(1))
                await queue.push(WorkResult(2), abort)

            queue = StreamItemQueue(produce, eager=True, capacity=1)
            await sleep(0)
            await sleep(0)
            assert reasons == []
            cleanup = queue.abort()
            assert cleanup is not None
            await wait_for(cleanup, 1)
            assert reasons == [None]

        async def ends_the_batches_when_aborted_while_waiting_for_a_result():
            async def produce(queue: StreamItemQueue) -> None:
                await queue.push(Future())
                await Event().wait()

            queue = StreamItemQueue(produce)
            task = ensure_future(collect_batches(queue))
            for _ in range(3):
                await sleep(0)
            cleanup = queue.abort()
            assert cleanup is not None
            await wait_for(cleanup, 1)
            assert await wait_for(task, 1) == []

        async def finishes_the_cleanup_when_the_consumer_is_cancelled():
            events: list[str] = []
            release = Event()
            failed: Future[WorkResult] = Future()

            async def item() -> Any:
                try:
                    await Event().wait()
                finally:
                    cleaning_up.set()
                    await release.wait()
                    events.append("item")

            async def produce(queue: StreamItemQueue) -> None:
                await queue.push(failed)
                await queue.push(ensure_future(item()))
                await Event().wait()

            async def clean_up_source() -> None:
                events.append("source")

            cleaning_up = Event()
            queue = StreamItemQueue(produce, lambda _reason: clean_up_source())
            task = ensure_future(collect_batches(queue))
            for _ in range(3):
                await sleep(0)
            failed.set_exception(RuntimeError("item failed"))
            await wait_for(cleaning_up.wait(), 1)
            task.cancel()
            await gather(task, return_exceptions=True)
            assert task.cancelled()
            cleanup = queue.abort()
            assert cleanup is not None
            assert events == []
            release.set()
            await wait_for(cleanup, 1)
            assert events == ["item", "source"]

        async def raises_when_an_item_is_cancelled():
            item: Future[WorkResult] = Future()

            async def produce(queue: StreamItemQueue) -> None:
                await queue.push(WorkResult(1))
                await queue.push(item)

            queue = StreamItemQueue(produce)
            batches = queue.batches()
            assert await wait_for(anext(batches), 1) == [WorkResult(1)]
            item.cancel()
            with pytest.raises(CancelledError):
                await wait_for(anext(batches), 1)

        async def raises_the_failure_of_the_source_instead_of_a_pending_result():
            reasons, abort = _abort_spy()
            failure = RuntimeError("source failed")

            async def produce(queue: StreamItemQueue) -> None:
                await queue.push(WorkResult(1))
                await queue.push(Future(), abort)
                await queue.push(WorkResult(2), abort)
                raise failure

            queue = StreamItemQueue(produce)
            batches = queue.batches()
            assert await wait_for(anext(batches), 1) == [WorkResult(1)]
            with pytest.raises(RuntimeError) as exc_info:
                await wait_for(anext(batches), 1)
            assert exc_info.value is failure
            assert reasons
            assert set(reasons) == {failure}

        async def delivers_items_completed_just_before_the_source_fails():
            reasons, abort = _abort_spy()
            failure = RuntimeError("source failed")
            item: Future[WorkResult] = Future()

            async def produce(queue: StreamItemQueue) -> None:
                await queue.push(item, abort)
                item.set_result(WorkResult(1))
                raise failure

            batches = StreamItemQueue(produce).batches()
            assert await wait_for(anext(batches), 1) == [WorkResult(1)]
            with pytest.raises(RuntimeError) as exc_info:
                await wait_for(anext(batches), 1)
            assert exc_info.value is failure
            assert reasons == []

        async def aborts_the_work_of_a_result_that_is_pushed_after_the_abort():
            reasons, abort = _abort_spy()

            async def produce(queue: StreamItemQueue) -> None:
                with suppress(CancelledError):
                    await Event().wait()
                await queue.push(WorkResult(1), abort)

            queue = StreamItemQueue(produce, eager=True)
            await sleep(0)
            cleanup = queue.abort()
            assert cleanup is not None
            await wait_for(cleanup, 1)
            assert reasons == [None]
