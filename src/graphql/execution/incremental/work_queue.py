"""Work queue scheduling incremental delivery"""

from __future__ import annotations

from asyncio import (
    CancelledError,
    Event,
    Queue,
    QueueEmpty,
    ensure_future,
    gather,
)
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, TypeAlias, cast

from ...pyutils.is_awaitable import is_awaitable

if TYPE_CHECKING:
    from asyncio import Future, Task
    from collections.abc import AsyncIterator, Awaitable, Sequence

    from .computation import Computation

__all__ = [
    "Group",
    "GroupFailureEvent",
    "GroupSuccessEvent",
    "GroupValuesEvent",
    "Stream",
    "StreamFailureEvent",
    "StreamItem",
    "StreamQueue",
    "StreamSuccessEvent",
    "StreamValuesEvent",
    "TaskResult",
    "Work",
    "WorkQueue",
    "WorkQueueEvent",
    "WorkQueueTerminationEvent",
    "WorkResult",
    "WorkTask",
]

_STOP: Any = object()  # sentinel waking up the event consumer on cancellation


class Group(Protocol):
    """A group of work with an optional parent group. For internal use only."""

    parent: Any  # the parent Group or None


class StreamQueue(Protocol):
    """The queue interface a stream must provide. For internal use only."""

    def batches(self) -> AsyncIterator[Sequence[Any]]:
        """Iterate over the batches of settled stream items."""
        ...

    def is_stopped(self) -> bool:
        """Check whether the stream is known to have stopped normally."""
        ...

    def abort(self, reason: BaseException | None = None) -> Awaitable[None] | None:
        """Abort the stream with an optional reason."""
        ...


class Stream(Protocol):
    """A stream of work items backed by a queue. For internal use only."""

    queue: StreamQueue


class WorkResult(NamedTuple):
    """The value produced by a task or stream item, with new nested work."""

    value: Any
    work: Work | None = None


StreamItem = WorkResult
TaskResult = WorkResult


class WorkTask:
    """A computation belonging to one or more groups.

    Compared and hashed by identity, like all graph nodes.
    """

    __slots__ = "computation", "groups"

    groups: Sequence[Group]
    computation: Computation[WorkResult]

    def __init__(
        self, groups: Sequence[Group], computation: Computation[WorkResult]
    ) -> None:
        self.groups = groups
        self.computation = computation


class Work(NamedTuple):
    """New work produced during execution."""

    groups: Sequence[Group] = ()
    tasks: Sequence[WorkTask] = ()
    streams: Sequence[Stream] = ()


# internal graph events


class _TaskSuccess(NamedTuple):
    task: WorkTask
    result: WorkResult


class _TaskFailure(NamedTuple):
    task: WorkTask
    error: BaseException


class _StreamItems(NamedTuple):
    stream: Stream
    items: Sequence[StreamItem]
    handled: Event  # pacing: the pump proceeds only after handling


class _StreamSuccess(NamedTuple):
    stream: Stream


class _StreamFailure(NamedTuple):
    stream: Stream
    error: BaseException


# public work queue events


class GroupValuesEvent(NamedTuple):
    """All values produced for a completed group."""

    group: Group
    values: Sequence[Any]


class GroupSuccessEvent(NamedTuple):
    """A group completed successfully, promoting new work."""

    group: Group
    new_groups: Sequence[Group]
    new_streams: Sequence[Stream]


class GroupFailureEvent(NamedTuple):
    """A group failed with an error."""

    group: Group
    error: BaseException


class StreamValuesEvent(NamedTuple):
    """New values produced by a stream, promoting new work."""

    stream: Stream
    values: Sequence[Any]
    new_groups: Sequence[Group]
    new_streams: Sequence[Stream]


class StreamSuccessEvent(NamedTuple):
    """A stream completed successfully."""

    stream: Stream


class StreamFailureEvent(NamedTuple):
    """A stream failed with an error."""

    stream: Stream
    error: BaseException


class WorkQueueTerminationEvent(NamedTuple):
    """All work has been delivered; the work queue terminates."""


WorkQueueEvent: TypeAlias = (
    GroupValuesEvent
    | GroupSuccessEvent
    | GroupFailureEvent
    | StreamValuesEvent
    | StreamSuccessEvent
    | StreamFailureEvent
    | WorkQueueTerminationEvent
)


class _GroupNode:
    """Bookkeeping for a group in the work graph."""

    __slots__ = "child_groups", "pending", "tasks"

    child_groups: list[Group]
    tasks: dict[WorkTask, None]  # used as ordered set
    pending: int

    def __init__(self) -> None:
        self.child_groups = []
        self.tasks = {}
        self.pending = 0


class WorkQueue:
    """Dependency-graph scheduler for incremental delivery.

    Integrates the work produced during execution into a dependency graph,
    starts tasks and streams when their group becomes deliverable, prunes
    empty groups, removes failed subtrees, and translates task and stream
    completions into an asynchronous sequence of work queue event batches.

    For internal use only.
    """

    initial_groups: Sequence[Group]
    initial_streams: Sequence[Stream]

    def __init__(self, initial_work: Work | None = None) -> None:
        """Initialize the work queue with the initially produced work."""
        self._root_groups: dict[Group, None] = {}  # used as ordered set
        self._root_streams: dict[Stream, None] = {}  # used as ordered set
        self._group_nodes: dict[Group, _GroupNode] = {}
        # The results of the started tasks, None if they have not been completed yet
        self._task_results: dict[WorkTask, WorkResult | None] = {}
        self._channel: Queue[Any] = Queue()
        self._stopped = False
        self._pump_tasks: set[Task[None]] = set()
        self._background_cleanups: set[Future[Any]] = set()

        non_empty_initial_root_groups = self._prune_empty_groups(
            self._add_groups_and_tasks(initial_work)
        )
        initial_root_streams = list(initial_work.streams) if initial_work else []
        # Initialize root groups and streams at startup to prepare for
        # cancellation prior to starting the work queue.
        for group in non_empty_initial_root_groups:
            self._root_groups[group] = None
        for stream in initial_root_streams:
            self._root_streams[stream] = None
        self.initial_groups = non_empty_initial_root_groups
        self.initial_streams = initial_root_streams

    async def events(self) -> AsyncIterator[Sequence[WorkQueueEvent]]:
        """Iterate over the batches of work queue events.

        Starts the root groups and streams on the first iteration step.
        """
        for group in list(self._root_groups):
            self._start_group(group)
        for stream in list(self._root_streams):
            self._start_stream(stream)
        channel = self._channel
        while not self._stopped:
            work_queue_events: list[WorkQueueEvent] = []
            graph_event = await channel.get()
            while True:
                if graph_event is not _STOP:
                    # Handling a graph event may synchronously push further
                    # graph events (e.g. when a completed group releases a
                    # child group whose tasks complete synchronously); these
                    # are picked up and handled within the same batch.
                    work_queue_events.extend(self._handle_graph_event(graph_event))
                try:
                    graph_event = channel.get_nowait()
                except QueueEmpty:
                    break
            if self._stopped:
                return
            if not self._root_groups and not self._root_streams:
                self._stopped = True
                work_queue_events.append(WorkQueueTerminationEvent())
            if work_queue_events:
                yield work_queue_events

    async def cancel(self, reason: BaseException | None = None) -> None:
        """Cancel all pending work, awaiting any asynchronous cleanup."""
        self._stopped = True
        cleanups: list[Awaitable[Any]] = []

        # Discard stream items that have been delivered, but have not been handled.
        channel = self._channel
        while not channel.empty():
            graph_event = channel.get_nowait()
            if isinstance(graph_event, _StreamItems):
                for item in graph_event.items:
                    cleanups.extend(self._cancel_work(item.work, reason))
        channel.put_nowait(_STOP)  # wake up a parked event consumer

        def cancel_group(group: Group) -> None:
            group_node = self._group_nodes.get(group)
            # defensive guard mirroring the JS version; while pending groups are
            # never cancelled twice, their nodes always exist
            if group_node:  # pragma: no branch
                for task in group_node.tasks:
                    cleanups.extend(self._cancel_task(task, reason))
                for child_group in group_node.child_groups:
                    cancel_group(child_group)

        # A first pull after this still runs the startup loops over the roots.
        root_groups, self._root_groups = self._root_groups, {}
        for group in root_groups:
            cancel_group(group)
        root_streams, self._root_streams = self._root_streams, {}
        for stream in root_streams:
            cleanup = stream.queue.abort(reason)
            if is_awaitable(cleanup):
                cleanups.append(cleanup)
        for pump_task in self._pump_tasks:
            pump_task.cancel()
        cleanups.extend(self._pump_tasks)
        cleanups.extend(self._background_cleanups)
        if cleanups:
            await gather(*cleanups, return_exceptions=True)

    def _cancel_task(
        self, task: WorkTask, reason: BaseException | None
    ) -> list[Awaitable[Any]]:
        """Cancel a task or the streams of its result, returning the cleanups."""
        task_result = self._task_results.get(task)
        if task_result:
            # the new tasks have already been added to the graph
            work = task_result.work
            return self._cancel_work(Work(streams=work.streams), reason) if work else []
        return self._cancel_work(Work(tasks=[task]), reason)

    def _cancel_task_in_background(
        self, task: WorkTask, reason: BaseException | None = None
    ) -> None:
        """Cancel a task without waiting for its cleanup before cancel() is called."""
        cleanups = self._cancel_task(task, reason)
        if cleanups:
            future = gather(*cleanups, return_exceptions=True)
            self._background_cleanups.add(future)
            future.add_done_callback(self._background_cleanups.discard)

    @staticmethod
    def _cancel_work(
        work: Work | None, reason: BaseException | None
    ) -> list[Awaitable[Any]]:
        """Cancel all tasks and streams of the given work, returning the cleanups."""
        if not work:
            return []
        cleanups: list[Any] = []
        for task in work.tasks:
            # not in GraphQL.js: also settle the future that abort() cancels
            cleanups.append(task.computation.pending_future)
            cleanups.append(task.computation.abort(reason))
        cleanups.extend(stream.queue.abort(reason) for stream in work.streams)
        return [cleanup for cleanup in cleanups if is_awaitable(cleanup)]

    def _push(self, graph_event: Any) -> None:
        """Push a graph event to the channel unless already stopped."""
        if not self._stopped:
            self._channel.put_nowait(graph_event)

    def _add_groups_and_tasks(self, work: Work | None) -> list[Group]:
        """Add new groups and tasks to the graph, returning the new root groups."""
        if not work:
            return []
        new_groups = self._add_groups(work.groups) if work.groups else []
        for task in work.tasks:
            self._add_task(task)
        return new_groups

    def _add_groups(self, original_groups: Sequence[Group]) -> list[Group]:
        """Add new groups to the graph, returning the new root groups."""
        remaining_groups = set(original_groups)
        new_root_groups: list[Group] = []
        for group in original_groups:
            self._add_group(group, remaining_groups, new_root_groups)
        return new_root_groups

    def _add_group(
        self,
        group: Group,
        remaining_groups: set[Group],
        new_root_groups: list[Group],
    ) -> None:
        """Add a new group to the graph, parents first."""
        if group not in remaining_groups:
            return
        remaining_groups.remove(group)
        parent = group.parent
        if parent is not None:
            self._add_group(parent, remaining_groups, new_root_groups)

            # Discard newly discovered children of removed parents.
            if parent not in self._group_nodes:
                return

        self._group_nodes[group] = _GroupNode()

        if parent is None:
            new_root_groups.append(group)
        else:
            parent_node = self._group_nodes.get(parent)
            # defensive guard mirroring the JS version; children of
            # removed parents have already been discarded above
            if parent_node:  # pragma: no branch
                parent_node.child_groups.append(group)

    def _add_task(self, task: WorkTask) -> None:
        """Add a new task to the graph, starting it if its group is a root."""
        owned = False
        for group in task.groups:
            group_node = self._group_nodes.get(group)
            if group_node:
                owned = True
                group_node.tasks[task] = None
                group_node.pending += 1
                if group in self._root_groups:
                    self._start_task(task)
        if not owned:
            self._cancel_task_in_background(task)

    def _prune_empty_groups(
        self,
        new_groups: Sequence[Group],
        non_empty_new_groups: list[Group] | None = None,
    ) -> list[Group]:
        """Prune empty groups, promoting their non-empty descendants."""
        if non_empty_new_groups is None:
            non_empty_new_groups = []
        group_nodes = self._group_nodes
        for new_group in new_groups:
            new_group_node = group_nodes.get(new_group)
            if new_group_node:
                # Settled tasks can still hold values that have not been published.
                if new_group_node.tasks:
                    non_empty_new_groups.append(new_group)
                else:
                    del group_nodes[new_group]
                    self._prune_empty_groups(
                        new_group_node.child_groups, non_empty_new_groups
                    )
        return non_empty_new_groups

    def _start_new_work(
        self, new_groups: Sequence[Group], new_streams: Sequence[Stream]
    ) -> list[GroupValuesEvent | GroupSuccessEvent]:
        """Promote new groups and streams to root and start them.

        Returns the events for groups that could be finished right away.
        """
        group_events: list[GroupValuesEvent | GroupSuccessEvent] = []
        # Completing a released group can append more groups and streams to start.
        groups_to_start = list(new_groups)
        streams_to_start = list(new_streams)
        for group in groups_to_start:
            self._root_groups[group] = None
            self._start_group(group)
            group_node = self._group_nodes.get(group)
            # defensive guard mirroring the JS version; starting a group
            # never removes its node
            if group_node:  # pragma: no branch
                self._maybe_finish_group(
                    group, group_node, group_events, groups_to_start, streams_to_start
                )
        for stream in streams_to_start:
            self._root_streams[stream] = None
            self._start_stream(stream)
        return group_events

    def _start_group(self, group: Group) -> None:
        """Start all tasks of a group."""
        group_node = self._group_nodes.get(group)
        # defensive guard mirroring the JS version; groups are only
        # promoted right after pruning, when their nodes always exist
        if group_node:  # pragma: no branch
            for task in list(group_node.tasks):
                self._start_task(task)

    def _start_task(self, task: WorkTask) -> None:
        """Start a task, pushing a graph event when its computation settles."""
        task_results = self._task_results
        already_started = task in task_results
        if not already_started:
            task_results[task] = None
        try:
            result = task.computation.result()
        except (Exception, CancelledError) as error:
            self._push(_TaskFailure(task, error))
            return
        if already_started:
            # Pending tasks already have a result handler. Successful results are
            # handled once for all owning groups, including those not yet started.
            return
        if is_awaitable(result):
            future: Future[WorkResult] = ensure_future(result)

            def settle_task(future: Future[WorkResult]) -> None:
                if future.cancelled():
                    self._push(_TaskFailure(task, CancelledError()))
                    return
                error = future.exception()
                if error is None:
                    self._push(_TaskSuccess(task, future.result()))
                else:
                    self._push(_TaskFailure(task, error))

            future.add_done_callback(settle_task)
        else:
            self._push(_TaskSuccess(task, cast("WorkResult", result)))

    def _start_stream(self, stream: Stream) -> None:
        """Start pumping the batches of a stream into the channel."""

        async def pump() -> None:
            try:
                async for items in stream.queue.batches():
                    handled = Event()
                    self._push(_StreamItems(stream, list(items), handled))
                    # Wait until the items were handled before proceeding, so
                    # that work spawned by them is scheduled before the next
                    # batch and before the success of this stream.
                    await handled.wait()
            except CancelledError as error:
                if self._stopped:
                    raise
                # not this pump has been cancelled, but a stream item
                self._push(_StreamFailure(stream, error))
            except Exception as error:
                self._push(_StreamFailure(stream, error))
            else:
                self._push(_StreamSuccess(stream))

        pump_task = ensure_future(pump())
        pump_tasks = self._pump_tasks
        pump_tasks.add(pump_task)
        pump_task.add_done_callback(pump_tasks.discard)

    def _handle_graph_event(self, graph_event: Any) -> Sequence[WorkQueueEvent]:
        """Translate a single graph event into work queue events."""
        if isinstance(graph_event, _TaskSuccess):
            return self._task_success(graph_event)
        if isinstance(graph_event, _TaskFailure):
            return self._task_failure(graph_event)
        if isinstance(graph_event, _StreamItems):
            return self._stream_items(graph_event)
        root_streams = self._root_streams
        if isinstance(graph_event, _StreamSuccess):
            stream = graph_event.stream
            # check whether already delivered within _stream_items()
            if stream in root_streams:
                del root_streams[stream]
                return [StreamSuccessEvent(stream)]
            return []
        # _StreamFailure
        stream, error = graph_event
        root_streams.pop(stream, None)
        return [StreamFailureEvent(stream, error)]

    def _task_success(
        self, graph_event: _TaskSuccess
    ) -> Sequence[GroupValuesEvent | GroupSuccessEvent]:
        """Handle a task success, finishing groups that become complete."""
        task, result = graph_event
        if task not in self._task_results:
            return []
        self._task_results[task] = result
        self._add_groups_and_tasks(result.work)

        group_events: list[GroupValuesEvent | GroupSuccessEvent] = []
        new_groups: list[Group] = []
        new_streams: list[Stream] = []
        for group in task.groups:
            group_node = self._group_nodes.get(group)
            if group_node:
                group_node.pending -= 1
                self._maybe_finish_group(
                    group, group_node, group_events, new_groups, new_streams
                )

        return [*group_events, *self._start_new_work(new_groups, new_streams)]

    def _task_failure(self, graph_event: _TaskFailure) -> Sequence[GroupFailureEvent]:
        """Handle a task failure, removing all groups it belongs to."""
        task, error = graph_event
        if task not in self._task_results:
            return []
        group_failure_events: list[GroupFailureEvent] = []
        root_groups = self._root_groups
        for group in task.groups:
            group_node = self._group_nodes.get(group)
            if group_node and group in root_groups:
                group_failure_events.append(
                    self._finish_group_failure(group, group_node, error)
                )
        return group_failure_events

    def _stream_items(
        self, graph_event: _StreamItems
    ) -> Sequence[StreamValuesEvent | StreamSuccessEvent]:
        """Handle new stream items, integrating the work they produced."""
        stream, items, handled = graph_event
        values: list[Any] = []
        new_groups: list[Group] = []
        new_streams: list[Stream] = []
        for value, work in items:
            values.append(value)
            if work is None:
                continue
            non_empty_new_groups = self._prune_empty_groups(
                self._add_groups_and_tasks(work)
            )
            item_new_streams = work.streams
            # These groups are newly introduced, so their task outcomes have not yet
            # been processed. Even synchronous task results are queued as graph
            # events. Therefore, no group events can be returned here.
            self._start_new_work(non_empty_new_groups, item_new_streams)
            new_groups.extend(non_empty_new_groups)
            new_streams.extend(item_new_streams)
        handled.set()  # resume the pump of this stream
        stream_values_event = StreamValuesEvent(stream, values, new_groups, new_streams)

        # queues allow peeking ahead to see if the stream has stopped
        if stream.queue.is_stopped():
            self._root_streams.pop(stream, None)
            return [stream_values_event, StreamSuccessEvent(stream)]
        return [stream_values_event]

    def _maybe_finish_group(
        self,
        group: Group,
        group_node: _GroupNode,
        group_events: list[GroupValuesEvent | GroupSuccessEvent],
        groups_to_start: list[Group],
        streams_to_start: list[Stream],
    ) -> None:
        """Finish a root group without pending tasks, promoting its children."""
        if group_node.pending or group not in self._root_groups:
            return
        del self._group_nodes[group]
        values: list[Any] = []
        new_streams: list[Stream] = []
        for task in list(group_node.tasks):
            task_result = self._task_results.get(task)
            if task_result:  # pragma: no branch
                values.append(task_result.value)
                if task_result.work:
                    new_streams.extend(task_result.work.streams)
                self._remove_task(task)
        new_groups = self._prune_empty_groups(group_node.child_groups)
        del self._root_groups[group]
        if values:
            group_events.append(GroupValuesEvent(group, values))
        group_events.append(GroupSuccessEvent(group, new_groups, new_streams))
        groups_to_start.extend(new_groups)
        streams_to_start.extend(new_streams)

    def _finish_group_failure(
        self, group: Group, group_node: _GroupNode, error: BaseException
    ) -> GroupFailureEvent:
        """Finish a failed group, removing its whole subtree."""
        self._remove_group(group, group_node, error)
        return GroupFailureEvent(group, error)

    def _remove_group(
        self, group: Group, group_node: _GroupNode, reason: BaseException
    ) -> None:
        """Remove a group with its tasks and child groups from the graph."""
        self._root_groups.pop(group, None)
        group_nodes = self._group_nodes
        del group_nodes[group]
        for task in list(group_node.tasks):
            if all(task_group not in group_nodes for task_group in task.groups):
                self._cancel_task_in_background(task, reason)
                self._remove_task(task)
        for child_group in group_node.child_groups:
            child_group_node = group_nodes.get(child_group)
            # defensive guard mirroring the JS version; only root groups
            # fail, so the children of a removed group still exist
            if child_group_node:  # pragma: no branch
                self._remove_group(child_group, child_group_node, reason)

    def _remove_task(self, task: WorkTask) -> None:
        """Remove a task from all its groups and from the graph."""
        group_nodes = self._group_nodes
        for group in task.groups:
            group_node = group_nodes.get(group)
            if group_node:
                group_node.tasks.pop(task, None)
        self._task_results.pop(task, None)
