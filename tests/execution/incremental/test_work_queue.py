from __future__ import annotations

from asyncio import CancelledError, Event, Future, ensure_future, sleep, wait_for
from typing import TYPE_CHECKING, Any

import pytest

from graphql.execution.incremental import Computation
from graphql.execution.incremental.work_queue import (
    GroupFailureEvent,
    GroupSuccessEvent,
    GroupValuesEvent,
    StreamFailureEvent,
    StreamQueue,
    StreamSuccessEvent,
    StreamValuesEvent,
    Work,
    WorkQueue,
    WorkQueueTerminationEvent,
    WorkResult,
    WorkTask,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

pytestmark = pytest.mark.anyio


class Spy:
    """Wrap a function, counting its calls."""

    def __init__(self, fn: Callable[..., Any]) -> None:
        self.fn = fn
        self.call_count = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.call_count += 1
        return self.fn(*args, **kwargs)


class Group:
    """A test group with an optional parent and a name for debugging."""

    def __init__(self, parent: Group | None = None, name: str = "group") -> None:
        self.parent = parent
        self.name = name

    def __repr__(self) -> str:
        return f"<Group {self.name}>"


class FakeStreamQueue:
    """A fake stream queue yielding predefined batches of stream items."""

    def __init__(
        self,
        item_batches: Sequence[Sequence[WorkResult]] = (),
        error: BaseException | None = None,
        on_abort: Callable[[BaseException | None], Awaitable[None] | None]
        | None = None,
        never_stops: bool = False,
        stops_early: bool = False,
    ) -> None:
        self.item_batches = item_batches
        self.error = error
        self.on_abort = on_abort
        self.never_stops = never_stops
        self.stops_early = stops_early
        self.stopped = False
        self.aborted_with: list[BaseException | None] = []

    async def batches(self) -> AsyncIterator[Sequence[WorkResult]]:
        item_batches = self.item_batches
        last_index = len(item_batches) - 1
        for index, item_batch in enumerate(item_batches):
            if index == last_index and self.stops_early:
                # known to have stopped while delivering the last batch,
                # like the real stream item queue for fast sources
                self.stopped = True
            yield item_batch
        if self.error:
            raise self.error
        if self.never_stops:
            # cancelled while parked, possibly before this step runs
            await Event().wait()  # pragma: no cover
        self.stopped = True

    def is_stopped(self) -> bool:
        return self.stopped

    def abort(self, reason: BaseException | None = None) -> Awaitable[None] | None:
        self.aborted_with.append(reason)
        if self.on_abort:
            return self.on_abort(reason)
        return None


class Stream:
    """A test stream with a name for debugging."""

    def __init__(self, queue: FakeStreamQueue, name: str = "stream") -> None:
        self.queue: StreamQueue = queue
        self.name = name

    def __repr__(self) -> str:
        return f"<Stream {self.name}>"


def make_task(
    groups: Sequence[Group],
    value_or_fn: Any,
    work: Work | None = None,
) -> WorkTask:
    if callable(value_or_fn):
        return WorkTask(groups, Computation(value_or_fn))
    return WorkTask(groups, Computation(lambda: WorkResult(value_or_fn, work)))


def stream_from(
    items: Sequence[WorkResult],
    error: BaseException | None = None,
    batched: bool = False,
    name: str = "stream",
) -> Stream:
    item_batches = [items] if batched else [[item] for item in items]
    return Stream(FakeStreamQueue(item_batches, error=error), name)


async def collect_work_run(work: Work) -> tuple[Any, Any, list[Any]]:
    events: list[Any] = []
    work_queue = WorkQueue(work)
    async for batch in work_queue.events():
        events.extend(batch)
    return work_queue.initial_groups, work_queue.initial_streams, events


async def close_queue(
    work_queue: WorkQueue, reason: BaseException | None = None
) -> None:
    """Close the work queue and wait until all of its work has been cancelled"""
    cleanup = work_queue.cancel(reason)
    if cleanup is not None:
        await cleanup


def describe_work_queue():
    async def cancels_a_shared_task_when_its_only_registered_group_fails():
        group = Group(name="group")
        missing = Group(name="missing")

        async def never() -> Any:
            await Event().wait()

        def fail() -> Any:
            raise RuntimeError("group failed")

        on_abort = Spy(lambda _reason: None)
        shared_task = WorkTask([group, missing], Computation(never, on_abort))
        await wait_for(
            collect_work_run(
                Work(groups=[group], tasks=[shared_task, make_task([group], fail)])
            ),
            1,
        )
        assert on_abort.call_count == 1

    async def cancels_shared_work_once_when_the_queue_is_closed():
        groups = [Group(name="first"), Group(name="second")]
        stream = Stream(FakeStreamQueue())

        async def never() -> Any:
            await Event().wait()

        slow_tasks = [make_task([group], never) for group in groups]
        shared_task = make_task(groups, "shared", Work(streams=[stream]))
        work_queue = WorkQueue(Work(groups=groups, tasks=[shared_task, *slow_tasks]))
        next_batch = ensure_future(anext(work_queue.events()))
        for _ in range(3):
            await sleep(0)
        assert not next_batch.done()  # the result of the shared task is buffered
        await wait_for(close_queue(work_queue), 1)
        with pytest.raises(StopAsyncIteration):
            await wait_for(next_batch, 1)
        assert isinstance(stream.queue, FakeStreamQueue)
        assert stream.queue.aborted_with == [None]

    async def cancels_a_primed_task_discovered_after_its_parent_group_was_removed():
        parent = Group(name="parent")
        child = Group(parent, name="child")

        async def never() -> Any:
            await Event().wait()

        async def clean_up() -> None:
            await sleep(0)
            closed.append("closed")

        closed: list[str] = []
        computation: Computation[Any] = Computation(never, lambda _reason: clean_up())
        computation.prime()

        work_queue = WorkQueue(
            Work(groups=[child], tasks=[WorkTask([child], computation)])
        )
        assert work_queue.initial_groups == []
        with pytest.raises(CancelledError):
            computation.result()
        await wait_for(close_queue(work_queue), 1)
        assert closed == ["closed"]
        assert computation.pending_future is None

    async def keeps_a_stream_lazy_when_the_consumer_pulls_after_abort():
        class LazyQueue(FakeStreamQueue):
            async def batches(self) -> AsyncIterator[Sequence[WorkResult]]:
                raise AssertionError("must not be started")  # pragma: no cover
                yield

        group = Group()
        run_spy = Spy(lambda: WorkResult("group"))
        reason = RuntimeError("delivery cancelled")
        queue = LazyQueue()
        work_queue = WorkQueue(
            Work(
                groups=[group],
                tasks=[make_task([group], run_spy)],
                streams=[Stream(queue)],
            )
        )
        await wait_for(close_queue(work_queue, reason), 1)
        with pytest.raises(StopAsyncIteration):
            await wait_for(anext(work_queue.events()), 1)
        await sleep(0)
        assert queue.aborted_with == [reason]
        assert run_spy.call_count == 0

    async def closes_a_buffered_child_stream_when_its_last_group_fails():
        group = Group()
        failed: Future[WorkResult] = Future()
        error = RuntimeError("group failed")
        closed: list[str] = []

        async def clean_up() -> None:
            await sleep(0)
            closed.append("closed")

        child_queue = FakeStreamQueue(on_abort=lambda _reason: clean_up())
        work_queue = WorkQueue(
            Work(
                groups=[group],
                tasks=[
                    make_task([group], "ready", Work(streams=[Stream(child_queue)])),
                    make_task([group], lambda: failed),
                ],
            )
        )
        next_task = ensure_future(anext(work_queue.events()))
        await sleep(0)
        failed.set_exception(error)
        assert await wait_for(next_task, 1) == [
            GroupFailureEvent(group, error),
            WorkQueueTerminationEvent(),
        ]
        assert child_queue.aborted_with == [error]
        await wait_for(close_queue(work_queue), 1)
        assert closed == ["closed"]

    async def discards_a_completed_task_result_once_when_two_groups_are_cancelled():
        groups = [Group(name="first"), Group(name="second")]
        on_abort = Spy(lambda _reason: None)
        task = WorkTask(groups, Computation(lambda: WorkResult("done"), on_abort))
        result = task.computation.result()
        work_queue = WorkQueue(Work(groups=groups, tasks=[task]))

        await wait_for(close_queue(work_queue), 1)
        assert on_abort.call_count == 1
        assert task.computation.result() is result

    async def cancels_the_work_of_stream_items_that_have_not_been_handled():
        async def never() -> Any:
            await Event().wait()

        abort_task = Spy(lambda _reason: None)
        task = WorkTask([Group()], Computation(never, abort_task))
        task.computation.prime()
        child_queue = FakeStreamQueue()
        work = Work(tasks=[task], streams=[Stream(child_queue)])
        first = Group(name="first")
        stream = stream_from([WorkResult("item", work), WorkResult("other")])
        work_queue = WorkQueue(
            Work(groups=[first], tasks=[make_task([first], "first")], streams=[stream])
        )
        # the item is delivered, but the events after the first one are not requested
        await wait_for(anext(work_queue.events()), 1)
        for _ in range(3):
            await sleep(0)

        reason = RuntimeError("closed")
        await wait_for(close_queue(work_queue, reason), 1)
        assert abort_task.call_count == 1
        assert child_queue.aborted_with == [reason]

    async def cancels_the_child_after_the_queue_accepts_its_parent_result():
        group = Group()
        started = Event()

        async def never() -> Any:
            started.set()
            await Event().wait()

        abort_parent = Spy(lambda _reason: None)
        abort_child = Spy(lambda _reason: None)
        child = WorkTask([group], Computation(never, abort_child))
        parent = WorkTask(
            [group],
            Computation(
                lambda: WorkResult("parent", Work(tasks=[child])), abort_parent
            ),
        )
        work_queue = WorkQueue(Work(groups=[group], tasks=[parent]))
        next_task = ensure_future(anext(work_queue.events()))
        await wait_for(started.wait(), 1)

        await wait_for(close_queue(work_queue), 1)
        with pytest.raises(StopAsyncIteration):
            await wait_for(next_task, 1)
        assert abort_parent.call_count == 0
        assert abort_child.call_count == 1

    async def cancels_sibling_tasks_and_streams_when_a_new_task_closes_the_queue():
        group = Group()
        stream = Stream(FakeStreamQueue())

        async def never() -> Any:
            await Event().wait()

        def close() -> Any:
            # must be done in another task, since this one will be cancelled
            closing.append(ensure_future(close_queue(work_queue)))
            return never()

        closing: list[Future[None]] = []

        abort_spy = Spy(lambda _reason: None)
        sibling = WorkTask([group], Computation(never, abort_spy))
        sibling.computation.prime()
        child = make_task([group], close)
        parent = make_task(
            [group], "parent", Work(tasks=[child, sibling], streams=[stream])
        )
        work_queue = WorkQueue(Work(groups=[group], tasks=[parent]))

        with pytest.raises(StopAsyncIteration):
            await wait_for(anext(work_queue.events()), 1)
        await wait_for(closing[0], 1)
        assert abort_spy.call_count == 1
        assert isinstance(stream.queue, FakeStreamQueue)
        assert stream.queue.aborted_with == [None]

    async def closes_a_sibling_stream_when_a_newly_released_group_cancels():
        root = Group(name="root")
        group = Group(root)
        stream = Stream(FakeStreamQueue(never_stops=True))

        def close() -> Any:
            closing.append(ensure_future(close_queue(work_queue)))
            return Event().wait()

        closing: list[Future[None]] = []

        child = make_task([group], close)
        parent = make_task(
            [root], "parent", Work(groups=[group], tasks=[child], streams=[stream])
        )
        work_queue = WorkQueue(Work(groups=[root], tasks=[parent]))
        events = work_queue.events()

        await wait_for(anext(events), 1)
        with pytest.raises(StopAsyncIteration):
            await wait_for(anext(events), 1)
        await wait_for(closing[0], 1)
        assert isinstance(stream.queue, FakeStreamQueue)
        assert stream.queue.aborted_with == [None]

    async def runs_parent_and_child_groups_sequentially():
        root = Group(name="root")
        child = Group(root, name="child")

        child_ran_spy = Spy(lambda: WorkResult("child"))
        child_task = make_task([child], child_ran_spy)
        root_task = make_task([root], "root", Work(groups=[child], tasks=[child_task]))

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[root], tasks=[root_task])
        )

        assert initial_groups == [root]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(root, ["root"]),
            GroupSuccessEvent(root, [child], []),
            GroupValuesEvent(child, ["child"]),
            GroupSuccessEvent(child, [], []),
            WorkQueueTerminationEvent(),
        ]
        assert child_ran_spy.call_count == 1

    async def can_handle_child_groups_passed_prior_to_parents():
        root = Group(name="root")
        child = Group(root, name="child")

        child_task = make_task([child], "child", Work())
        root_task = make_task([root], "root", Work())

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[child, root], tasks=[root_task, child_task])
        )

        assert initial_groups == [root]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(root, ["root"]),
            GroupSuccessEvent(root, [child], []),
            GroupValuesEvent(child, ["child"]),
            GroupSuccessEvent(child, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def propagates_task_failures_and_skips_descendant_groups():
        root = Group(name="root")
        child = Group(root, name="child")
        grandchild = Group(child, name="grandchild")
        grandchild_ran_spy = Spy(lambda: WorkResult("grandchild"))
        grandchild_task = make_task([grandchild], grandchild_ran_spy)

        boom = RuntimeError("boom")

        def fail() -> WorkResult:
            raise boom

        child_ran_spy = Spy(fail)
        failing_child_task = make_task([child], child_ran_spy)

        root_task = make_task(
            [root],
            "root",
            Work(
                groups=[child, grandchild], tasks=[failing_child_task, grandchild_task]
            ),
        )

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[root], tasks=[root_task])
        )

        assert initial_groups == [root]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(root, ["root"]),
            GroupSuccessEvent(root, [child], []),
            GroupFailureEvent(child, boom),
            WorkQueueTerminationEvent(),
        ]
        assert grandchild_ran_spy.call_count == 0
        assert child_ran_spy.call_count == 1

    async def replays_the_first_cached_shared_failure_when_its_group_is_announced():
        failing_root = Group(name="failing_root")
        second_root = Group(name="second_root")
        other_root = Group(name="other_root")
        child = Group(other_root, name="child")

        error = RuntimeError("shared failure")
        second_error = RuntimeError("second shared failure")

        def fail() -> WorkResult:
            raise error

        def fail_second() -> WorkResult:
            raise second_error

        shared_task = make_task([failing_root, child], fail)

        async def other() -> WorkResult:
            await sleep(0)
            return WorkResult("other")

        other_task = make_task([other_root], other)
        second_task = make_task([second_root, child], fail_second)

        initial_groups, initial_streams, events = await collect_work_run(
            Work(
                groups=[failing_root, second_root, other_root, child],
                tasks=[
                    shared_task,
                    second_task,
                    other_task,
                    make_task([child], "child"),
                ],
            )
        )

        assert initial_groups == [failing_root, second_root, other_root]
        assert initial_streams == []
        assert events == [
            GroupFailureEvent(failing_root, error),
            GroupFailureEvent(second_root, second_error),
            GroupValuesEvent(other_root, ["other"]),
            GroupSuccessEvent(other_root, [child], []),
            GroupFailureEvent(child, error),
            WorkQueueTerminationEvent(),
        ]

    async def replays_cached_failures_in_task_order_when_earlier_child_work_succeeds():
        first_root = Group(name="first_root")
        second_root = Group(name="second_root")
        parent = Group(name="parent")
        child = Group(parent, name="child")

        first_error = RuntimeError("first task")
        second_error = RuntimeError("first failure")

        async def fail_first() -> WorkResult:
            await sleep(0)
            raise first_error

        first_task_spy = Spy(fail_first)

        def fail_second() -> WorkResult:
            raise second_error

        async def slow_parent() -> WorkResult:
            await sleep(0)
            await sleep(0)
            return WorkResult("parent")

        initial_groups, initial_streams, events = await collect_work_run(
            Work(
                groups=[first_root, second_root, parent, child],
                tasks=[
                    make_task([child], "child"),
                    make_task([first_root, child], first_task_spy),
                    make_task([second_root, child], fail_second),
                    make_task([parent], slow_parent),
                ],
            )
        )

        assert initial_groups == [first_root, second_root, parent]
        assert initial_streams == []
        assert events == [
            GroupFailureEvent(second_root, second_error),
            GroupFailureEvent(first_root, first_error),
            GroupValuesEvent(parent, ["parent"]),
            GroupSuccessEvent(parent, [child], []),
            GroupFailureEvent(child, first_error),
            WorkQueueTerminationEvent(),
        ]
        assert first_task_spy.call_count == 1

    async def discards_children_discovered_after_their_parent_fails():
        root = Group(name="root")
        other_root = Group(name="other_root")
        parent = Group(name="parent")
        child = Group(parent, name="child")
        late_child = Group(child, name="late_child")
        empty_child = Group(root, name="empty_child")
        late_grandchild = Group(empty_child, name="late_grandchild")

        error = RuntimeError("shared failure")
        other_error = RuntimeError("other failure")

        def fail() -> WorkResult:
            raise error

        def fail_other() -> WorkResult:
            raise other_error

        def fail_cancelled() -> WorkResult:
            raise RuntimeError("cancelled failure")

        async def slow_parent() -> WorkResult:
            await sleep(0)
            await sleep(0)
            return WorkResult("parent")

        initial_groups, initial_streams, events = await collect_work_run(
            Work(
                groups=[root, other_root, parent, child],
                tasks=[
                    make_task([root, child], fail),
                    make_task(
                        [root, other_root],
                        "producer",
                        Work(
                            groups=[late_child, late_grandchild, empty_child],
                            tasks=[
                                make_task([other_root], fail_other),
                                make_task(
                                    [other_root, late_child, late_grandchild, child],
                                    fail_cancelled,
                                ),
                            ],
                        ),
                    ),
                    make_task([parent], slow_parent),
                ],
            )
        )

        assert initial_groups == [root, other_root, parent]
        assert initial_streams == []
        assert events == [
            GroupFailureEvent(root, error),
            GroupFailureEvent(other_root, other_error),
            GroupValuesEvent(parent, ["parent"]),
            GroupSuccessEvent(parent, [child], []),
            GroupFailureEvent(child, error),
            WorkQueueTerminationEvent(),
        ]

    async def ignores_late_outcomes_owned_only_by_failed_groups_and_their_descendants():
        root = Group(name="root")
        parent = Group(name="parent")
        child = Group(parent, name="child")
        descendant = Group(child, name="descendant")

        error = RuntimeError("shared failure")

        def fail() -> WorkResult:
            raise error

        def fail_cancelled() -> WorkResult:
            raise RuntimeError("cancelled failure")

        async def slow_parent() -> WorkResult:
            await sleep(0)
            return WorkResult("parent")

        initial_groups, initial_streams, events = await collect_work_run(
            Work(
                groups=[root, parent, child, descendant],
                tasks=[
                    make_task([root, child], fail),
                    make_task([root], "cancelled root"),
                    make_task([root, child], "cancelled child"),
                    make_task([root, descendant], "cancelled descendant"),
                    make_task([root, descendant], fail_cancelled),
                    make_task([parent], slow_parent),
                ],
            )
        )

        assert initial_groups == [root, parent]
        assert initial_streams == []
        assert events == [
            GroupFailureEvent(root, error),
            GroupValuesEvent(parent, ["parent"]),
            GroupSuccessEvent(parent, [child], []),
            GroupFailureEvent(child, error),
            WorkQueueTerminationEvent(),
        ]

    async def releases_buffered_shared_work_and_stream_when_its_group_is_announced():
        root = Group(name="root")
        parent = Group(name="parent")
        child = Group(parent, name="child")
        stream = stream_from([WorkResult(1)])

        error = RuntimeError("root failure")

        def fail() -> WorkResult:
            raise error

        async def slow_parent() -> WorkResult:
            await sleep(0)
            return WorkResult("parent")

        initial_groups, initial_streams, events = await collect_work_run(
            Work(
                groups=[root, parent, child],
                tasks=[
                    make_task([root], fail),
                    make_task([root, child], "shared", Work(streams=[stream])),
                    make_task([parent], slow_parent),
                ],
            )
        )

        assert initial_groups == [root, parent]
        assert initial_streams == []
        assert events == [
            GroupFailureEvent(root, error),
            GroupValuesEvent(parent, ["parent"]),
            GroupSuccessEvent(parent, [child], []),
            GroupValuesEvent(child, ["shared"]),
            GroupSuccessEvent(child, [], [stream]),
            StreamValuesEvent(stream, [1], [], []),
            StreamSuccessEvent(stream),
            WorkQueueTerminationEvent(),
        ]

    async def integrates_work_object_returned_by_task():
        root = Group(name="root")
        child = Group(root, name="child")

        child_task = make_task([child], lambda: WorkResult("child"))
        root_task = make_task(
            [root],
            lambda: WorkResult("root", Work(groups=[child], tasks=[child_task])),
        )

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[root], tasks=[root_task])
        )

        assert initial_groups == [root]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(root, ["root"]),
            GroupSuccessEvent(root, [child], []),
            GroupValuesEvent(child, ["child"]),
            GroupSuccessEvent(child, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def purges_shared_tasks_so_sibling_groups_finish_without_rerunning_work():
        group_a = Group(name="a")
        group_b = Group(name="b")

        shared_task = make_task([group_a, group_b], "shared")

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[group_a, group_b], tasks=[shared_task])
        )

        assert initial_groups == [group_a, group_b]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(group_a, ["shared"]),
            GroupSuccessEvent(group_a, [], []),
            GroupSuccessEvent(group_b, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def ignores_task_emitted_groups_without_a_valid_parent():
        root = Group(name="root")
        orphan_group = Group(name="orphan")

        task = make_task([root], "root", Work(groups=[orphan_group]))

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[root], tasks=[task])
        )

        assert initial_groups == [root]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(root, ["root"]),
            GroupSuccessEvent(root, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def handles_shared_child_tasks_settled_before_second_parent_completes():
        parent1 = Group(name="parent1")
        parent2 = Group(name="parent2")
        child1 = Group(parent1, name="child1")
        child2 = Group(parent2, name="child2")

        parent1_task = make_task([parent1], "parent1")

        async def slow_parent2() -> WorkResult:
            await sleep(0)
            return WorkResult("parent2-slow")

        slow_parent2_task = make_task([parent2], slow_parent2)
        shared_child_task = make_task([child1, child2], "child-shared")

        async def slow_child1_follow_up() -> WorkResult:
            await sleep(0)
            await sleep(0)
            await sleep(0)
            return WorkResult("child1-slow")

        slow_child1_follow_up_task = make_task([child1], slow_child1_follow_up)

        initial_groups, initial_streams, events = await collect_work_run(
            Work(
                groups=[parent1, parent2, child1, child2],
                tasks=[
                    parent1_task,
                    slow_parent2_task,
                    shared_child_task,
                    slow_child1_follow_up_task,
                ],
            )
        )

        assert initial_groups == [parent1, parent2]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(parent1, ["parent1"]),
            GroupSuccessEvent(parent1, [child1], []),
            GroupValuesEvent(parent2, ["parent2-slow"]),
            GroupSuccessEvent(parent2, [child2], []),
            GroupValuesEvent(child2, ["child-shared"]),
            GroupSuccessEvent(child2, [], []),
            GroupValuesEvent(child1, ["child1-slow"]),
            GroupSuccessEvent(child1, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def skips_promoted_child_groups_that_already_completed_shared_tasks():
        parent = Group(name="parent")
        child = Group(parent, name="child")

        async def slow_parent() -> WorkResult:
            await sleep(0)
            await sleep(0)
            return WorkResult("parent")

        parent_task = make_task([parent], slow_parent)
        shared_task = make_task([parent, child], "shared")

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[parent, child], tasks=[parent_task, shared_task])
        )

        assert initial_groups == [parent]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(parent, ["parent", "shared"]),
            GroupSuccessEvent(parent, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def handles_a_ready_child_whose_shared_co_owner_still_has_pending_tasks():
        parent = Group(name="parent")
        child = Group(parent, name="child")
        other_root = Group(name="other_root")

        async def slow_parent() -> WorkResult:
            await sleep(0)
            await sleep(0)
            return WorkResult("parent")

        parent_task = make_task([parent], slow_parent)
        shared_task = make_task([child, other_root], "shared")

        async def slow_other_root() -> WorkResult:
            await sleep(0)
            await sleep(0)
            await sleep(0)
            await sleep(0)
            return WorkResult("other-root")

        slow_other_root_task = make_task([other_root], slow_other_root)

        initial_groups, initial_streams, events = await collect_work_run(
            Work(
                groups=[parent, other_root, child],
                tasks=[parent_task, shared_task, slow_other_root_task],
            )
        )

        assert initial_groups == [parent, other_root]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(parent, ["parent"]),
            GroupSuccessEvent(parent, [child], []),
            GroupValuesEvent(child, ["shared"]),
            GroupSuccessEvent(child, [], []),
            GroupValuesEvent(other_root, ["other-root"]),
            GroupSuccessEvent(other_root, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def accounts_for_shared_work_delivered_before_another_owner_is_announced():
        root = Group(name="root")
        first_parent = Group(name="first_parent")
        second_parent = Group(name="second_parent")
        first_child = Group(first_parent, name="first_child")
        second_child = Group(second_parent, name="second_child")

        error = RuntimeError("root failure")

        def fail() -> WorkResult:
            raise error

        shared_task_spy = Spy(lambda: WorkResult("shared"))

        async def slow_first_parent() -> WorkResult:
            await sleep(0)
            return WorkResult("first parent")

        async def slower_second_parent() -> WorkResult:
            await sleep(0)
            await sleep(0)
            return WorkResult("second parent")

        initial_groups, initial_streams, events = await collect_work_run(
            Work(
                groups=[root, first_parent, second_parent, first_child, second_child],
                tasks=[
                    make_task([root], fail),
                    make_task([root, first_child, second_child], shared_task_spy),
                    make_task([first_parent], slow_first_parent),
                    make_task([second_parent], slower_second_parent),
                    make_task([second_child], "second child"),
                ],
            )
        )

        assert initial_groups == [root, first_parent, second_parent]
        assert initial_streams == []
        assert events == [
            GroupFailureEvent(root, error),
            GroupValuesEvent(first_parent, ["first parent"]),
            GroupSuccessEvent(first_parent, [first_child], []),
            GroupValuesEvent(first_child, ["shared"]),
            GroupSuccessEvent(first_child, [], []),
            GroupValuesEvent(second_parent, ["second parent"]),
            GroupSuccessEvent(second_parent, [second_child], []),
            GroupValuesEvent(second_child, ["second child"]),
            GroupSuccessEvent(second_child, [], []),
            WorkQueueTerminationEvent(),
        ]
        assert shared_task_spy.call_count == 1

    async def does_not_promote_child_groups_that_only_share_work_with_the_parent():
        parent = Group(name="parent")
        child = Group(parent, name="child")

        shared_task = make_task([parent, child], "shared")

        async def slow_parent_only() -> WorkResult:
            await sleep(0)
            return WorkResult("parent-only")

        parent_only_task = make_task([parent], slow_parent_only)

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[parent, child], tasks=[shared_task, parent_only_task])
        )

        assert initial_groups == [parent]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(parent, ["shared", "parent-only"]),
            GroupSuccessEvent(parent, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def does_not_promote_children_when_final_shared_task_completes_the_parent():
        parent = Group(name="parent")
        child = Group(parent, name="child")

        shared_task = make_task([parent, child], "shared")
        parent_only_task = make_task([parent], "parent-only")

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[parent, child], tasks=[parent_only_task, shared_task])
        )

        assert initial_groups == [parent]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(parent, ["parent-only", "shared"]),
            GroupSuccessEvent(parent, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def ignores_work_returned_by_tasks_whose_groups_already_failed():
        group = Group(name="group")
        late_group = Group(name="late_group")

        fail_early = RuntimeError("fail early")

        def fail() -> WorkResult:
            raise fail_early

        failing = make_task([group], fail)

        async def slow() -> WorkResult:
            await sleep(0)
            return WorkResult("late", Work(groups=[late_group]))

        slow_task = make_task([group], slow)

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[group], tasks=[failing, slow_task])
        )

        assert initial_groups == [group]
        assert initial_streams == []
        assert events == [
            GroupFailureEvent(group, fail_early),
            WorkQueueTerminationEvent(),
        ]

    async def defers_task_emitted_streams_until_the_parent_group_succeeds():
        parent = Group(name="parent")
        deferred_stream = stream_from([WorkResult(7)], name="deferred")

        parent_task = make_task([parent], "parent", Work(streams=[deferred_stream]))

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[parent], tasks=[parent_task])
        )

        assert initial_groups == [parent]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(parent, ["parent"]),
            GroupSuccessEvent(parent, [], [deferred_stream]),
            StreamValuesEvent(deferred_stream, [7], [], []),
            StreamSuccessEvent(deferred_stream),
            WorkQueueTerminationEvent(),
        ]

    async def only_promotes_shared_streams_after_all_parent_groups_finish():
        group_a = Group(name="a")
        group_b = Group(name="b")
        shared_stream = stream_from([WorkResult(1)], name="shared")

        shared_task = make_task(
            [group_a, group_b], "shared", Work(streams=[shared_stream])
        )

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[group_a, group_b], tasks=[shared_task])
        )

        assert initial_groups == [group_a, group_b]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(group_a, ["shared"]),
            GroupSuccessEvent(group_a, [], [shared_stream]),
            GroupSuccessEvent(group_b, [], []),
            StreamValuesEvent(shared_stream, [1], [], []),
            StreamSuccessEvent(shared_stream),
            WorkQueueTerminationEvent(),
        ]

    async def starts_a_shared_stream_once_even_when_the_second_parent_is_slower():
        group_a = Group(name="a")
        group_b = Group(name="b")
        shared_stream = stream_from([WorkResult(5)], name="shared")

        shared_task = make_task(
            [group_a, group_b], "shared", Work(streams=[shared_stream])
        )
        fast_task_a = make_task([group_a], "A-only")

        async def slow_b() -> WorkResult:
            await sleep(0)
            await sleep(0)
            await sleep(0)
            return WorkResult("B-slow")

        slow_task_b = make_task([group_b], slow_b)

        initial_groups, initial_streams, events = await collect_work_run(
            Work(
                groups=[group_a, group_b], tasks=[shared_task, fast_task_a, slow_task_b]
            )
        )

        assert initial_groups == [group_a, group_b]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(group_a, ["shared", "A-only"]),
            GroupSuccessEvent(group_a, [], [shared_stream]),
            StreamValuesEvent(shared_stream, [5], [], []),
            StreamSuccessEvent(shared_stream),
            GroupValuesEvent(group_b, ["B-slow"]),
            GroupSuccessEvent(group_b, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def does_not_promote_a_child_stream_if_the_parent_fails():
        group = Group(name="group")
        stream = stream_from([WorkResult(99)])

        task = make_task([group], "task", Work(streams=[stream]))
        boom = RuntimeError("boom")

        def fail() -> WorkResult:
            raise boom

        failing_task = make_task([group], fail)

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[group], tasks=[task, failing_task])
        )

        assert initial_groups == [group]
        assert initial_streams == []
        assert events == [
            GroupFailureEvent(group, boom),
            WorkQueueTerminationEvent(),
        ]

    async def promotes_a_stream_with_multiple_parents_when_only_a_single_parent_fails():
        group_a = Group(name="a")
        group_b = Group(name="b")
        shared_stream = stream_from([WorkResult(99)], name="shared")

        shared_task = make_task(
            [group_a, group_b], "shared", Work(streams=[shared_stream])
        )
        boom = RuntimeError("boom")

        def fail() -> WorkResult:
            raise boom

        failing_task = make_task([group_a], fail)

        async def slow_b() -> WorkResult:
            await sleep(0)
            return WorkResult("B-resolved")

        slow_task_b = make_task([group_b], slow_b)

        initial_groups, initial_streams, events = await collect_work_run(
            Work(
                groups=[group_a, group_b],
                tasks=[shared_task, failing_task, slow_task_b],
            )
        )

        assert initial_groups == [group_a, group_b]
        assert initial_streams == []
        assert events == [
            GroupFailureEvent(group_a, boom),
            GroupValuesEvent(group_b, ["shared", "B-resolved"]),
            GroupSuccessEvent(group_b, [], [shared_stream]),
            StreamValuesEvent(shared_stream, [99], [], []),
            StreamSuccessEvent(shared_stream),
            WorkQueueTerminationEvent(),
        ]

    async def emits_stream_items_followed_by_success():
        stream = stream_from([WorkResult(1), WorkResult(2), WorkResult(3)])

        initial_groups, initial_streams, events = await collect_work_run(
            Work(streams=[stream])
        )

        assert initial_groups == []
        assert initial_streams == [stream]
        assert events == [
            StreamValuesEvent(stream, [1], [], []),
            StreamValuesEvent(stream, [2], [], []),
            StreamValuesEvent(stream, [3], [], []),
            StreamSuccessEvent(stream),
            WorkQueueTerminationEvent(),
        ]

    async def handles_batched_stream_items():
        spawned = Group(name="spawned")
        spawned_task = make_task([spawned], "spawned-from-stream")

        stream = stream_from(
            [
                WorkResult(1),
                WorkResult(2, Work(groups=[spawned], tasks=[spawned_task])),
            ],
            batched=True,
        )

        initial_groups, initial_streams, events = await collect_work_run(
            Work(streams=[stream])
        )

        assert initial_groups == []
        assert initial_streams == [stream]
        assert events == [
            StreamValuesEvent(stream, [1, 2], [spawned], []),
            GroupValuesEvent(spawned, ["spawned-from-stream"]),
            GroupSuccessEvent(spawned, [], []),
            StreamSuccessEvent(stream),
            WorkQueueTerminationEvent(),
        ]

    async def emits_stream_failure_when_the_iterator_throws():
        broken_stream_error = RuntimeError("broken stream")
        failing_stream = stream_from([WorkResult(42)], error=broken_stream_error)

        initial_groups, initial_streams, events = await collect_work_run(
            Work(streams=[failing_stream])
        )

        assert initial_groups == []
        assert initial_streams == [failing_stream]
        assert events == [
            StreamValuesEvent(failing_stream, [42], [], []),
            StreamFailureEvent(failing_stream, broken_stream_error),
            WorkQueueTerminationEvent(),
        ]

    async def emits_stream_success_in_a_later_payload_when_stream_is_slow_to_stop():
        proceed: Future[None] = Future()

        class SlowToStopQueue(FakeStreamQueue):
            async def batches(self) -> AsyncIterator[Sequence[WorkResult]]:
                yield [WorkResult(1)]
                await proceed

        stream = Stream(SlowToStopQueue())

        events: list[Any] = []
        work_queue = WorkQueue(Work(streams=[stream]))
        iterator = work_queue.events()
        events.extend(await anext(iterator))
        proceed.set_result(None)
        async for batch in iterator:
            events.extend(batch)

        assert events == [
            StreamValuesEvent(stream, [1], [], []),
            StreamSuccessEvent(stream),
            WorkQueueTerminationEvent(),
        ]

    async def emits_late_root_groups_and_streams_triggered_from_stream():
        initial = Group(name="initial")
        late_group = Group(name="late_group")

        late_task = make_task([late_group], "late")
        secondary_stream = stream_from([WorkResult(9)], name="secondary")
        trigger_stream = stream_from(
            [
                WorkResult(
                    0,
                    Work(
                        groups=[late_group],
                        tasks=[late_task],
                        streams=[secondary_stream],
                    ),
                )
            ],
            name="trigger",
        )

        initial_task = make_task([initial], "initial")

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[initial], tasks=[initial_task], streams=[trigger_stream])
        )

        assert initial_groups == [initial]
        assert initial_streams == [trigger_stream]
        assert events == [
            GroupValuesEvent(initial, ["initial"]),
            GroupSuccessEvent(initial, [], []),
            StreamValuesEvent(trigger_stream, [0], [late_group], [secondary_stream]),
            GroupValuesEvent(late_group, ["late"]),
            GroupSuccessEvent(late_group, [], []),
            StreamValuesEvent(secondary_stream, [9], [], []),
            StreamSuccessEvent(trigger_stream),
            StreamSuccessEvent(secondary_stream),
            WorkQueueTerminationEvent(),
        ]

    async def handles_tasks_that_are_started_manually_before_they_complete():
        group = Group(name="group")

        async def primed() -> WorkResult:
            await sleep(0)
            return WorkResult("primed")

        computation: Computation[WorkResult] = Computation(primed)
        primed_task = WorkTask([group], computation)

        computation.prime()

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[group], tasks=[primed_task])
        )

        assert initial_groups == [group]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(group, ["primed"]),
            GroupSuccessEvent(group, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def propagates_failures_for_tasks_started_manually():
        group = Group(name="group")
        primed_failure = RuntimeError("primed failure")

        async def primed() -> WorkResult:
            await sleep(0)
            raise primed_failure

        computation: Computation[WorkResult] = Computation(primed)
        primed_task = WorkTask([group], computation)

        computation.prime()

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[group], tasks=[primed_task])
        )

        assert initial_groups == [group]
        assert initial_streams == []
        assert events == [
            GroupFailureEvent(group, primed_failure),
            WorkQueueTerminationEvent(),
        ]

    async def skips_groups_with_no_tasks_and_promotes_descendants():
        root = Group(name="root")
        empty_parent = Group(root, name="empty_parent")
        leaf = Group(empty_parent, name="leaf")

        leaf_task = make_task([leaf], "leaf")

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[root, empty_parent, leaf], tasks=[leaf_task])
        )

        assert initial_groups == [leaf]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(leaf, ["leaf"]),
            GroupSuccessEvent(leaf, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def handles_tasks_that_are_already_settled_before_being_queued():
        group = Group(name="group")
        computation: Computation[WorkResult] = Computation(lambda: WorkResult("eager"))
        eager_task = WorkTask([group], computation)

        computation.prime()

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[group], tasks=[eager_task])
        )

        assert initial_groups == [group]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(group, ["eager"]),
            GroupSuccessEvent(group, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def cancels_nested_work_when_the_work_queue_is_cancelled():
        root = Group(name="root")
        child = Group(root, name="child")
        root_stream = stream_from([WorkResult(1)], name="root_stream")

        child_stream_cancelled = False
        child_stream_cleanup: Future[None] = Future()

        def cancel_child_stream(_reason: BaseException | None) -> Future[None]:
            nonlocal child_stream_cancelled
            child_stream_cancelled = True
            return child_stream_cleanup

        child_stream = Stream(
            FakeStreamQueue(never_stops=True, on_abort=cancel_child_stream),
            name="child_stream",
        )

        child_task_cancelled = False
        child_task_cleanup: Future[None] = Future()

        def cancel_child_task(_reason: BaseException | None) -> Future[None]:
            nonlocal child_task_cancelled
            child_task_cancelled = True
            return child_task_cleanup

        async def never() -> WorkResult:
            # cancelled while parked, possibly before this step runs
            await Event().wait()  # pragma: no cover
            raise AssertionError("never resolves")  # pragma: no cover

        child_task = WorkTask([root], Computation(never, cancel_child_task))

        root_task = make_task(
            [root], lambda: WorkResult("root", Work(streams=[child_stream]))
        )

        work_queue = WorkQueue(
            Work(
                groups=[root, child],
                tasks=[root_task, child_task],
                streams=[root_stream],
            )
        )

        assert work_queue.initial_groups == [root]
        assert work_queue.initial_streams == [root_stream]
        iterator = work_queue.events()
        assert await anext(iterator) == [
            StreamValuesEvent(root_stream, [1], [], []),
        ]

        cancelled = ensure_future(close_queue(work_queue))
        await sleep(0)
        assert child_task_cancelled is True
        assert child_stream_cancelled is True
        assert not cancelled.done()  # cancellation awaits async cleanup

        child_stream_cleanup.set_result(None)
        child_task_cleanup.set_result(None)
        await cancelled

        with pytest.raises(StopAsyncIteration):
            await anext(iterator)

    async def forwards_cancellation_reason_when_cancelling_nested_work():
        root = Group(name="root")
        root_stream = stream_from([WorkResult(1)], name="root_stream")
        abort_reason = RuntimeError("Abort nested work")

        child_stream_cancel_reasons: list[BaseException | None] = []
        child_stream = Stream(
            FakeStreamQueue(
                never_stops=True, on_abort=child_stream_cancel_reasons.append
            ),
            name="child_stream",
        )

        child_task_cancel_reasons: list[BaseException | None] = []

        async def never() -> WorkResult:
            # cancelled while parked, possibly before this step runs
            await Event().wait()  # pragma: no cover
            raise AssertionError("never resolves")  # pragma: no cover

        child_task = WorkTask(
            [root], Computation(never, child_task_cancel_reasons.append)
        )

        root_task = make_task(
            [root], lambda: WorkResult("root", Work(streams=[child_stream]))
        )

        work_queue = WorkQueue(
            Work(groups=[root], tasks=[root_task, child_task], streams=[root_stream])
        )

        iterator = work_queue.events()
        await anext(iterator)

        await close_queue(work_queue, abort_reason)

        assert child_task_cancel_reasons == [abort_reason]
        assert child_stream_cancel_reasons == [abort_reason]

    async def ends_iteration_when_cancelled_while_waiting_for_events():
        group = Group(name="group")

        async def never() -> WorkResult:
            # cancelled while parked, possibly before this step runs
            await Event().wait()  # pragma: no cover
            raise AssertionError("never resolves")  # pragma: no cover

        never_task = make_task([group], never)
        work_queue = WorkQueue(Work(groups=[group], tasks=[never_task]))

        events: list[Any] = []

        async def consume() -> None:
            async for batch in work_queue.events():
                events.extend(batch)  # pragma: no cover

        consumer = ensure_future(consume())
        await sleep(0)  # park the consumer on the event channel
        await close_queue(work_queue)
        await consumer  # the stop sentinel ends the iteration

        assert events == []

    async def aborts_unstarted_tasks_of_pending_child_groups_when_cancelled():
        parent = Group(name="parent")
        child = Group(parent, name="child")

        async def never() -> WorkResult:
            # cancelled while parked, possibly before this step runs
            await Event().wait()  # pragma: no cover
            raise AssertionError("never resolves")  # pragma: no cover

        never_task = make_task([parent], never)
        run_spy = Spy(lambda: WorkResult("child"))
        lazy_child_task = make_task([child], run_spy)

        work_queue = WorkQueue(
            Work(groups=[parent, child], tasks=[never_task, lazy_child_task])
        )
        iterator = work_queue.events()
        consumer = ensure_future(anext(iterator))
        await sleep(0)
        await close_queue(work_queue)
        with pytest.raises(StopAsyncIteration):
            await consumer

        assert run_spy.call_count == 0  # poisoned before running
        with pytest.raises(CancelledError):
            lazy_child_task.computation.result()

    async def ignores_tasks_and_streams_emitted_for_already_failed_groups():
        group = Group(name="group")

        fail_early = RuntimeError("fail early")

        def fail() -> WorkResult:
            raise fail_early

        failing = make_task([group], fail)

        run_spy = Spy(lambda: WorkResult("more"))
        late_stream = stream_from([WorkResult(1)], name="late")

        async def slow() -> WorkResult:
            await sleep(0)
            return WorkResult(
                "late",
                Work(tasks=[make_task([group], run_spy)], streams=[late_stream]),
            )

        slow_task = make_task([group], slow)

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[group], tasks=[failing, slow_task])
        )

        assert initial_groups == [group]
        assert initial_streams == []
        assert events == [
            GroupFailureEvent(group, fail_early),
            WorkQueueTerminationEvent(),
        ]
        assert run_spy.call_count == 0

    async def promotes_multiple_streams_from_the_same_task_together():
        parent = Group(name="parent")
        stream1 = stream_from([WorkResult(1)], name="stream1")
        stream2 = stream_from([WorkResult(2)], name="stream2")

        parent_task = make_task([parent], "parent", Work(streams=[stream1, stream2]))

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[parent], tasks=[parent_task])
        )

        assert initial_groups == [parent]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(parent, ["parent"]),
            GroupSuccessEvent(parent, [], [stream1, stream2]),
            StreamValuesEvent(stream1, [1], [], []),
            StreamValuesEvent(stream2, [2], [], []),
            StreamSuccessEvent(stream1),
            StreamSuccessEvent(stream2),
            WorkQueueTerminationEvent(),
        ]

    async def finishes_shared_tasks_that_settle_after_one_of_their_groups_failed():
        group_a = Group(name="a")
        group_b = Group(name="b")

        boom = RuntimeError("boom")

        def fail() -> WorkResult:
            raise boom

        failing_task = make_task([group_a], fail)

        async def slow_shared() -> WorkResult:
            await sleep(0)
            await sleep(0)
            return WorkResult("shared-slow")

        slow_shared_task = make_task([group_a, group_b], slow_shared)

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[group_a, group_b], tasks=[failing_task, slow_shared_task])
        )

        assert initial_groups == [group_a, group_b]
        assert initial_streams == []
        assert events == [
            GroupFailureEvent(group_a, boom),
            GroupValuesEvent(group_b, ["shared-slow"]),
            GroupSuccessEvent(group_b, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def fails_all_pending_groups_when_a_shared_task_fails():
        group_a = Group(name="a")
        group_b = Group(name="b")

        boom = RuntimeError("boom")

        def fail_a() -> WorkResult:
            raise boom

        failing_task_a = make_task([group_a], fail_a)

        async def slow_fail_shared() -> WorkResult:
            await sleep(0)
            raise boom

        slow_failing_shared_task = make_task([group_a, group_b], slow_fail_shared)

        initial_groups, initial_streams, events = await collect_work_run(
            Work(
                groups=[group_a, group_b],
                tasks=[failing_task_a, slow_failing_shared_task],
            )
        )

        assert initial_groups == [group_a, group_b]
        assert initial_streams == []
        assert events == [
            GroupFailureEvent(group_a, boom),
            GroupFailureEvent(group_b, boom),
            WorkQueueTerminationEvent(),
        ]

    async def removes_unannounced_children_with_the_failed_subtree():
        parent = Group(name="parent")
        child_a = Group(parent, name="child_a")
        child_b = Group(parent, name="child_b")

        boom = RuntimeError("boom")

        def fail() -> WorkResult:
            raise boom

        failing_shared_task = make_task([child_a, parent], fail)
        child_b_ran_spy = Spy(lambda: WorkResult("child_b"))
        child_b_task = make_task([child_b], child_b_ran_spy)

        initial_groups, initial_streams, events = await collect_work_run(
            Work(
                groups=[parent, child_a, child_b],
                tasks=[failing_shared_task, child_b_task],
            )
        )

        assert initial_groups == [parent]
        assert initial_streams == []
        assert events == [
            GroupFailureEvent(parent, boom),
            WorkQueueTerminationEvent(),
        ]
        assert child_b_ran_spy.call_count == 0

    async def replays_a_cancelled_shared_task_when_its_group_is_announced():
        root = Group(name="root")
        parent = Group(name="parent")
        child = Group(parent, name="child")

        async def cancelled() -> WorkResult:
            raise CancelledError

        async def slow_parent() -> WorkResult:
            await sleep(0)
            await sleep(0)
            return WorkResult("parent")

        initial_groups, initial_streams, events = await collect_work_run(
            Work(
                groups=[root, parent, child],
                tasks=[
                    make_task([root, child], cancelled),
                    make_task([parent], slow_parent),
                ],
            )
        )

        assert initial_groups == [root, parent]
        assert initial_streams == []
        assert [type(event) for event in events] == [
            GroupFailureEvent,
            GroupValuesEvent,
            GroupSuccessEvent,
            GroupFailureEvent,
            WorkQueueTerminationEvent,
        ]
        root_failure, parent_values, parent_success, child_failure = events[:4]
        assert root_failure.group is root
        assert isinstance(root_failure.error, CancelledError)
        assert parent_values == GroupValuesEvent(parent, ["parent"])
        assert parent_success == GroupSuccessEvent(parent, [child], [])
        assert child_failure.group is child
        assert isinstance(child_failure.error, CancelledError)

    async def integrates_late_work_referencing_dead_groups_gracefully():
        dead1 = Group(name="dead1")
        dead2 = Group(name="dead2")
        alive = Group(name="alive")

        boom1 = RuntimeError("boom1")
        boom2 = RuntimeError("boom2")

        def fail1() -> WorkResult:
            raise boom1

        def fail2() -> WorkResult:
            raise boom2

        run_spy = Spy(lambda: WorkResult("never"))
        late_stream = stream_from([WorkResult(1)], name="late")

        async def slow_dead() -> WorkResult:
            await sleep(0)
            await sleep(0)
            return WorkResult(
                "late",
                Work(
                    groups=[Group(dead1, name="child_of_dead")],
                    tasks=[make_task([dead1, dead2], run_spy)],
                    streams=[late_stream],
                ),
            )

        async def slow_alive() -> WorkResult:
            await sleep(0)
            await sleep(0)
            await sleep(0)
            await sleep(0)
            return WorkResult("alive")

        initial_groups, initial_streams, events = await collect_work_run(
            Work(
                groups=[dead1, dead2, alive],
                tasks=[
                    make_task([dead1], fail1),
                    make_task([dead2], fail2),
                    make_task([dead1], slow_dead),
                    make_task([alive], slow_alive),
                ],
            )
        )

        assert initial_groups == [dead1, dead2, alive]
        assert initial_streams == []
        assert events == [
            GroupFailureEvent(dead1, boom1),
            GroupFailureEvent(dead2, boom2),
            GroupValuesEvent(alive, ["alive"]),
            GroupSuccessEvent(alive, [], []),
            WorkQueueTerminationEvent(),
        ]
        assert run_spy.call_count == 0

    async def starts_tasks_added_to_a_pending_root_group_immediately():
        group = Group(name="group")

        async def slow() -> WorkResult:
            await sleep(0)
            await sleep(0)
            return WorkResult("slow")

        extra_task = make_task([group], "extra")
        stream = stream_from([WorkResult(1, Work(tasks=[extra_task]))])

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[group], tasks=[make_task([group], slow)], streams=[stream])
        )

        assert initial_groups == [group]
        assert initial_streams == [stream]
        assert events == [
            StreamValuesEvent(stream, [1], [], []),
            StreamSuccessEvent(stream),
            GroupValuesEvent(group, ["slow", "extra"]),
            GroupSuccessEvent(group, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def prunes_duplicate_empty_child_group_entries():
        group = Group(name="group")
        child = Group(group, name="child")

        async def slow_two() -> WorkResult:
            await sleep(0)
            return WorkResult("two", Work(groups=[child]))

        initial_groups, initial_streams, events = await collect_work_run(
            Work(
                groups=[group],
                tasks=[
                    make_task([group], "one", Work(groups=[child])),
                    make_task([group], slow_two),
                ],
            )
        )

        assert initial_groups == [group]
        assert initial_streams == []
        assert events == [
            GroupValuesEvent(group, ["one", "two"]),
            GroupSuccessEvent(group, [], []),
            WorkQueueTerminationEvent(),
        ]

    async def merges_stream_success_when_the_queue_is_known_to_have_stopped():
        group = Group(name="group")
        stream = Stream(FakeStreamQueue([[WorkResult(1)]], stops_early=True))

        async def slow() -> WorkResult:
            await sleep(0)
            await sleep(0)
            return WorkResult("slow")

        initial_groups, initial_streams, events = await collect_work_run(
            Work(groups=[group], tasks=[make_task([group], slow)], streams=[stream])
        )

        assert initial_groups == [group]
        assert initial_streams == [stream]
        # the stream success is delivered together with its values,
        # and the redundant stream success signal from the pump is ignored
        assert events == [
            StreamValuesEvent(stream, [1], [], []),
            StreamSuccessEvent(stream),
            GroupValuesEvent(group, ["slow"]),
            GroupSuccessEvent(group, [], []),
            WorkQueueTerminationEvent(),
        ]

    def can_print_test_groups_and_streams():
        group = Group(name="some group")
        assert repr(group) == "<Group some group>"
        stream = Stream(FakeStreamQueue(), name="some stream")
        assert repr(stream) == "<Stream some stream>"
