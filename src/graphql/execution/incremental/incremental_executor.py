"""Incremental GraphQL executor"""

from __future__ import annotations

from asyncio import CancelledError, ensure_future
from contextlib import suppress
from copy import copy
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from ...error import GraphQLError, located_error
from ...language import OperationType
from ...pyutils import RefMap
from ...pyutils.task_cancellation import settle_all
from ..executor import (
    DEFER_NOT_SUPPORTED_ON_SUBSCRIPTIONS,
    CollectedErrors,
    Executor,
    collect_iterator_awaitables,
    to_error_nodes,
)
from ..pending_work import PendingWork
from .build_execution_plan import build_execution_plan
from .computation import Computation
from .incremental_publisher import IncrementalPublisher
from .stream_item_queue import StreamItemQueue
from .work_queue import Work, WorkResult, WorkTask

if TYPE_CHECKING:
    from asyncio import Future
    from collections.abc import AsyncIterator, Awaitable, Iterator, Sequence

    from ...pyutils import AwaitableOrValue, Path, SetMap
    from ...type import (
        GraphQLObjectType,
        GraphQLOutputType,
        GraphQLResolveInfo,
    )
    from ..collect_fields import (
        DeferUsage,
        FieldDetailsList,
        GroupedFieldSet,
    )
    from ..executor import StreamUsage
    from ..types import ExecutionResult, ExperimentalIncrementalExecutionResults
    from .build_execution_plan import DeferUsageSet, ExecutionPlan
    from .work_queue import StreamQueue

__all__ = [
    "DeliveryGroup",
    "DeliveryGroupMap",
    "ExecutionGroup",
    "ExecutionGroupValue",
    "IncrementalExecutor",
    "ItemStream",
    "StreamItemValue",
    "should_defer",
]

suppress_exceptions = suppress(Exception)


class DeliveryGroup:
    """A deferred fragment addressable as a unit of delivery.

    Compared and hashed by identity, like all graph nodes.

    For internal use only.
    """

    __slots__ = "label", "parent", "path"

    path: Path | None
    label: str | None
    parent: DeliveryGroup | None

    def __init__(
        self,
        path: Path | None,
        label: str | None,
        parent: DeliveryGroup | None,
    ) -> None:
        self.path = path
        self.label = label
        self.parent = parent

    def __repr__(self) -> str:
        name = self.__class__.__name__
        args: list[str] = []
        if self.path:
            args.append(f"path={self.path.as_list()!r}")
        if self.label:
            args.append(f"label={self.label!r}")
        if self.parent:
            args.append("parent")
        return f"{name}({', '.join(args)})"


DeliveryGroupMap = RefMap["DeferUsage", DeliveryGroup]


class ExecutionGroup(WorkTask):
    """A deferred grouped field set belonging to one or more delivery groups.

    For internal use only.
    """

    __slots__ = ("path",)

    path: Path | None

    def __init__(
        self,
        groups: Sequence[DeliveryGroup],
        computation: Computation[WorkResult],
        path: Path | None,
    ) -> None:
        super().__init__(groups, computation)
        self.path = path


class ItemStream:
    """A streamed list field backed by a queue of stream item results.

    Compared and hashed by identity, like all graph nodes.

    For internal use only.
    """

    __slots__ = "initial_count", "label", "path", "queue"

    path: Path
    label: str | None
    queue: StreamQueue  # a StreamItemQueue in practice
    initial_count: int

    def __init__(
        self,
        path: Path,
        label: str | None,
        queue: StreamItemQueue,
        initial_count: int,
    ) -> None:
        self.path = path
        self.label = label
        self.queue = queue
        self.initial_count = initial_count

    def __repr__(self) -> str:
        name = self.__class__.__name__
        args: list[str] = [f"path={self.path.as_list()!r}"]
        if self.label:
            args.append(f"label={self.label!r}")
        return f"{name}({', '.join(args)})"


class ExecutionGroupValue(NamedTuple):
    """The value produced by a completed execution group."""

    delivery_groups: Sequence[DeliveryGroup]
    path: list[str | int]
    data: dict[str, Any]
    errors: list[GraphQLError] | None = None


class StreamItemValue(NamedTuple):
    """The value produced by a completed stream item."""

    item: Any
    errors: list[GraphQLError] | None = None


class CollectedIncrementalWork:
    """Incremental work collected by an executor, allocated on demand."""

    __slots__ = "groups", "pending", "streams", "tasks"

    groups: list[DeliveryGroup]
    tasks: list[ExecutionGroup]
    streams: list[ItemStream]

    pending: PendingWork[ExecutionGroup | ItemStream] | None
    """The tasks and streams by path, collected when a position is nulled."""

    def __init__(self) -> None:
        self.groups = []
        self.tasks = []
        self.streams = []
        self.pending = None

    def add_task(self, task: ExecutionGroup) -> None:
        """Add an execution group."""
        self.tasks.append(task)
        if self.pending is not None:
            self.pending.add(task.path, task)

    def add_stream(self, stream: ItemStream) -> None:
        """Add an item stream."""
        self.streams.append(stream)
        if self.pending is not None:
            self.pending.add(stream.path, stream)

    def get_pending(self) -> PendingWork[ExecutionGroup | ItemStream]:
        """Get the tasks and streams that have not been cancelled by path."""
        pending = self.pending
        if pending is None:
            pending = self.pending = PendingWork()
            for task in self.tasks:
                pending.add(task.path, task)
            for stream in self.streams:
                pending.add(stream.path, stream)
        return pending


class IncrementalExecutor(Executor[DeliveryGroupMap]):
    """Executor supporting incremental delivery via ``@defer`` and ``@stream``.

    Produces incremental work as data: each deferred grouped field set becomes
    an execution group wrapping its executable in a computation, and each
    streamed list field becomes an item stream owning a stream item queue.
    Each execution group and stream item is executed by a fresh sub-executor
    with its own collected errors, sharing the overall execution state.

    For internal use only.
    """

    defer_usage_set: DeferUsageSet | None
    incremental_work: CollectedIncrementalWork | None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.defer_usage_set = None
        self.incremental_work = None

    def create_sub_executor(
        self, defer_usage_set: DeferUsageSet | None = None
    ) -> IncrementalExecutor:
        """Create a sub-executor with fresh per-execution state.

        The sub-executor is a shallow copy sharing the overall execution
        state, with its own collected errors and produced incremental work.
        """
        sub_executor = copy(self)
        sub_executor.defer_usage_set = defer_usage_set
        sub_executor.collected_errors = CollectedErrors()
        sub_executor.pending_lists = None
        sub_executor.incremental_work = None
        return sub_executor

    def abort(self, reason: BaseException | None = None) -> AwaitableOrValue[None]:
        """Abort the pending work and the incremental work of this executor.

        Closes the pending lists and aborts the computations of all execution groups
        and the queues of all item streams produced by this executor, returning an
        awaitable for the asynchronous part of the cleanup, or None when the whole
        cleanup could be run synchronously.
        """
        super().abort(reason)
        work = self.incremental_work
        if work is None:
            return None
        awaitables: list[Awaitable[Any]] = []
        for task in work.tasks:
            self.abort_task_or_stream(task, reason, awaitables)
        for stream in work.streams:
            self.abort_task_or_stream(stream, reason, awaitables)
        return settle_all(awaitables) if awaitables else None

    def abort_task_or_stream(
        self,
        task_or_stream: ExecutionGroup | ItemStream,
        reason: BaseException | None,
        awaitables: list[Awaitable[Any]],
    ) -> None:
        """Abort an execution group or an item stream produced by this executor.

        Adds everything that must be awaited to finish this to the given awaitables.
        """
        if isinstance(task_or_stream, ItemStream):
            abort_result = task_or_stream.queue.abort(reason)
        else:
            computation = task_or_stream.computation
            # also settle the future that abort() cancels
            pending_future = computation.pending_future
            if pending_future is not None:
                awaitables.append(pending_future)
            abort_result = computation.abort(reason)
        if self.is_awaitable(abort_result):
            awaitables.append(abort_result)

    def cancel_work_at(self, path: Path | None, error: GraphQLError) -> None:
        """Cancel the work at or below the given position, which has been nulled.

        This includes the execution groups and item streams that have been produced.
        """
        super().cancel_work_at(path, error)
        work = self.incremental_work
        if work is None:
            return
        pending = work.get_pending()
        awaitables: list[Awaitable[Any]] = []

        def cancel(task_or_stream: ExecutionGroup | ItemStream) -> None:
            pending.delete(task_or_stream.path, task_or_stream)
            self.abort_task_or_stream(task_or_stream, error, awaitables)

        pending.for_each_at(path, cancel)
        if awaitables:
            self.clean_up_in_background(*awaitables)

    def abort_in_background(self, reason: BaseException | None = None) -> None:
        """Abort the produced incremental work, settling cleanup in background.

        Used on synchronous failure paths that cannot await the asynchronous
        part of the cleanup.
        """
        abort_result = self.abort(reason)
        if self.is_awaitable(abort_result):
            self.clean_up_in_background(abort_result)

    def abort_if_failed(self, future: Future[Any]) -> None:
        """Abort the produced incremental work if its future has not succeeded."""
        if future.cancelled() or future.exception() is not None:
            self.abort_in_background()

    def build_response(
        self, data: dict[str, Any] | None
    ) -> ExecutionResult | ExperimentalIncrementalExecutionResults:
        """Build the response for the given completed initial data.

        When execution groups or item streams are still pending, an
        incremental response is built which delivers them via an incremental
        publisher; otherwise, the normal response is built.
        """
        work = self.get_incremental_work()
        if work is None or (not work.tasks and not work.streams):
            return super().build_response(data)

        self.end_execution()
        errors = self.collected_errors.errors
        incremental_publisher = IncrementalPublisher()
        result = incremental_publisher.build_response(
            cast("dict[str, Any]", data), list(errors) or None, work, self
        )
        abort_signal = self.abort_signal
        if abort_signal is not None and abort_signal.aborted:
            # the result will not be published, so finish its execution now
            self.settle_in_background([result.subsequent_results.aclose()])
        return result

    def execute_collected_root_fields(
        self,
        root_type: GraphQLObjectType,
        root_value: Any,
        grouped_field_set: GroupedFieldSet,
        serially: bool,
        new_defer_usages: Sequence[DeferUsage],
    ) -> AwaitableOrValue[dict[str, Any]]:
        """Execute the collected root fields with incremental delivery."""
        if not new_defer_usages:
            return self.execute_root_grouped_field_set(
                root_type,
                root_value,
                grouped_field_set,
                serially,
                None,
            )

        if self.operation.operation == OperationType.SUBSCRIPTION:
            raise GraphQLError(DEFER_NOT_SUPPORTED_ON_SUBSCRIPTIONS)

        new_delivery_groups, new_delivery_group_map = self.get_new_delivery_group_map(
            new_defer_usages
        )

        execution_plan = self.build_root_execution_plan(grouped_field_set)
        planned_field_set, new_grouped_field_sets = execution_plan

        data = self.execute_root_grouped_field_set(
            root_type,
            root_value,
            planned_field_set,
            serially,
            new_delivery_group_map,
        )

        self.get_or_create_incremental_work().groups.extend(new_delivery_groups)

        if new_grouped_field_sets:
            self.collect_execution_groups(
                root_type,
                root_value,
                None,
                new_grouped_field_sets,
                new_delivery_group_map,
            )

        return data

    def build_root_execution_plan(
        self, original_grouped_field_set: GroupedFieldSet
    ) -> ExecutionPlan:
        """Build a memoized execution plan for the root fields."""
        execution_plans = self._shared_state.initial_execution_plans
        execution_plan = execution_plans.get(original_grouped_field_set)
        if execution_plan is None:
            execution_plan = build_execution_plan(original_grouped_field_set)
            execution_plans[original_grouped_field_set] = execution_plan
        return execution_plan

    def execute_collected_subfields(
        self,
        parent_type: GraphQLObjectType,
        source_value: Any,
        path: Path,
        grouped_field_set: GroupedFieldSet,
        new_defer_usages: Sequence[DeferUsage],
        field_details_list: FieldDetailsList,
        delivery_group_map: DeliveryGroupMap | None,
    ) -> AwaitableOrValue[dict[str, Any]]:
        """Execute the collected subfields with incremental delivery."""
        if new_defer_usages and self.operation.operation == OperationType.SUBSCRIPTION:
            raise GraphQLError(DEFER_NOT_SUPPORTED_ON_SUBSCRIPTIONS)

        if delivery_group_map is None and not new_defer_usages:
            return self.execute_fields(
                parent_type,
                source_value,
                path,
                grouped_field_set,
                delivery_group_map,
            )

        new_delivery_groups, new_delivery_group_map = self.get_new_delivery_group_map(
            new_defer_usages, field_details_list, delivery_group_map, path
        )

        execution_plan = self.build_sub_execution_plan(grouped_field_set)
        planned_field_set, new_grouped_field_sets = execution_plan

        data = self.execute_fields(
            parent_type,
            source_value,
            path,
            planned_field_set,
            new_delivery_group_map,
        )

        if new_delivery_groups:
            self.get_or_create_incremental_work().groups.extend(new_delivery_groups)

        if new_grouped_field_sets:
            self.collect_execution_groups(
                parent_type,
                source_value,
                path,
                new_grouped_field_sets,
                new_delivery_group_map,
            )

        return data

    def build_sub_execution_plan(
        self, original_grouped_field_set: GroupedFieldSet
    ) -> ExecutionPlan:
        """Build a memoized execution plan for the subfields."""
        defer_usage_set = self.defer_usage_set
        if defer_usage_set is None:
            return self.build_root_execution_plan(original_grouped_field_set)
        execution_plans = self._shared_state.deferred_execution_plans
        planned = execution_plans.get(original_grouped_field_set)
        if planned is None:
            planned = []
            execution_plans[original_grouped_field_set] = planned
        else:
            for planned_defer_usage_set, execution_plan in planned:
                if planned_defer_usage_set is defer_usage_set:
                    return execution_plan
        execution_plan = build_execution_plan(
            original_grouped_field_set, defer_usage_set
        )
        planned.append((defer_usage_set, execution_plan))
        return execution_plan

    def collect_execution_groups(
        self,
        parent_type: GraphQLObjectType,
        source_value: Any,
        path: Path | None,
        new_grouped_field_sets: SetMap[DeferUsageSet, GroupedFieldSet],
        delivery_group_map: DeliveryGroupMap,
    ) -> None:
        """Create execution groups for the new deferred grouped field sets."""
        add_task = self.get_or_create_incremental_work().add_task
        parent_defer_usages = self.defer_usage_set
        enable_early_execution = self.enable_early_execution
        for defer_usage_set, grouped_field_set in new_grouped_field_sets.items():
            if self.is_aborted():
                return

            delivery_groups = get_delivery_groups(defer_usage_set, delivery_group_map)

            sub_executor = self.create_sub_executor(defer_usage_set)

            def execute_group(
                sub_executor: IncrementalExecutor = sub_executor,
                delivery_groups: Sequence[DeliveryGroup] = delivery_groups,
                grouped_field_set: GroupedFieldSet = grouped_field_set,
            ) -> AwaitableOrValue[WorkResult]:
                return sub_executor.execute_execution_group(
                    delivery_groups,
                    parent_type,
                    source_value,
                    path,
                    grouped_field_set,
                    delivery_group_map,
                )

            computation = Computation(execute_group, sub_executor.abort)
            add_task(ExecutionGroup(delivery_groups, computation, path))

            if enable_early_execution:
                if should_defer(parent_defer_usages, defer_usage_set):
                    self.prime_soon(computation)
                else:
                    self.prime_now(computation)

    def prime_now(self, computation: Computation[WorkResult]) -> None:
        """Prime the computation immediately, tracking its pending future."""
        computation.prime()
        future = computation.pending_future
        if future is not None:
            self.track_incremental_future(future)

    def prime_soon(self, computation: Computation[WorkResult]) -> None:
        """Prime the computation early, but only after the current work.

        This makes sure that a new deferred execution group does not run
        before the execution step that created it has finished.
        """

        async def prime() -> None:
            abort_signal = self.abort_signal
            if abort_signal is None or not abort_signal.aborted:
                self.prime_now(computation)

        self.track_incremental_future(ensure_future(prime()))

    def execute_execution_group(
        self,
        delivery_groups: Sequence[DeliveryGroup],
        parent_type: GraphQLObjectType,
        source_value: Any,
        path: Path | None,
        grouped_field_set: GroupedFieldSet,
        delivery_group_map: DeliveryGroupMap,
    ) -> AwaitableOrValue[WorkResult]:
        """Execute an execution group on this sub-executor."""
        try:
            result = self.execute_fields(
                parent_type,
                source_value,
                path,
                grouped_field_set,
                delivery_group_map,
            )
        except Exception:
            self.abort_in_background()
            raise

        if self.is_awaitable(result):

            async def await_result() -> WorkResult:
                try:
                    data = await result
                except Exception:
                    abort_result = self.abort()
                    if self.is_awaitable(abort_result):
                        await abort_result
                    raise
                return self.build_execution_group_result(delivery_groups, path, data)

            return await_result()

        return self.build_execution_group_result(
            delivery_groups, path, cast("dict[str, Any]", result)
        )

    def build_execution_group_result(
        self,
        delivery_groups: Sequence[DeliveryGroup],
        path: Path | None,
        data: dict[str, Any],
    ) -> WorkResult:
        """Build the result of a completed execution group."""
        self.end_execution()
        errors = self.collected_errors.errors
        value = ExecutionGroupValue(
            delivery_groups,
            path.as_list() if path else [],
            data,
            list(errors) if errors else None,
        )
        return WorkResult(value, self.get_incremental_work())

    def get_or_create_incremental_work(self) -> CollectedIncrementalWork:
        """Get the incremental work collected by this executor, creating it."""
        work = self.incremental_work
        if work is None:
            work = self.incremental_work = CollectedIncrementalWork()
        return work

    def get_incremental_work(self) -> Work | None:
        """Get the incremental work produced by this executor.

        Execution groups and item streams whose position has been nulled via error
        propagation have already been cancelled and are filtered out here.
        """
        work = self.incremental_work
        if work is None:
            return None
        groups, tasks, streams = work.groups, work.tasks, work.streams
        collected_errors = self.collected_errors

        if not collected_errors.errors:
            return Work(groups, tasks, streams)

        has_nulled_position = collected_errors.has_nulled_position
        return Work(
            groups,
            [task for task in tasks if not has_nulled_position(task.path)],
            [stream for stream in streams if not has_nulled_position(stream.path)],
        )

    def get_new_delivery_group_map(
        self,
        new_defer_usages: Sequence[DeferUsage],
        field_details_list: FieldDetailsList | None = None,
        delivery_group_map: DeliveryGroupMap | None = None,
        path: Path | None = None,
    ) -> tuple[list[DeliveryGroup], DeliveryGroupMap]:
        """Get the new delivery group map.

        Instantiates new DeliveryGroups for the given path, returning an
        updated map of DeferUsage objects to DeliveryGroups.

        Note: As defer directives may be used with operations returning lists,
        a DeferUsage object may correspond to many DeliveryGroups.
        """
        new_delivery_groups: list[DeliveryGroup] = []
        if delivery_group_map is not None and not new_defer_usages:
            return new_delivery_groups, delivery_group_map
        new_delivery_group_map: DeliveryGroupMap = RefMap()
        # Only defers that selected this field can reach its children. Each list
        # item extends those bindings with its own delivery groups.
        if field_details_list is not None and delivery_group_map is not None:
            for defer_usage in self.get_inherited_defer_usages(field_details_list):
                new_delivery_group_map[defer_usage] = delivery_group_from_defer_usage(
                    defer_usage, delivery_group_map
                )

        # For each new DeferUsage object:
        for new_defer_usage in new_defer_usages:
            parent_defer_usage = new_defer_usage.parent_defer_usage

            parent = (
                None
                if parent_defer_usage is None
                else delivery_group_from_defer_usage(
                    parent_defer_usage, new_delivery_group_map
                )
            )

            # Instantiate the new delivery group.
            delivery_group = DeliveryGroup(path, new_defer_usage.label, parent)

            # Add it to the list of new delivery groups.
            new_delivery_groups.append(delivery_group)

            # Update the map.
            new_delivery_group_map[new_defer_usage] = delivery_group

        return new_delivery_groups, new_delivery_group_map

    def get_inherited_defer_usages(
        self, field_details_list: FieldDetailsList
    ) -> tuple[DeferUsage, ...]:
        """Get the memoized distinct defer usages with which a field was selected."""
        inherited_defer_usages = self._shared_state.inherited_defer_usages
        defer_usages = inherited_defer_usages.get(field_details_list)
        if defer_usages is None:
            defer_usages = tuple(
                dict.fromkeys(
                    field_details.defer_usage
                    for field_details in field_details_list
                    if field_details.defer_usage is not None
                )
            )
            inherited_defer_usages[field_details_list] = defer_usages
        return defer_usages

    def handle_stream(
        self,
        index: int,
        path: Path,
        iterator: Iterator[Any] | AsyncIterator[Any],
        is_async: bool,
        stream_usage: StreamUsage,
        info: GraphQLResolveInfo,
        item_type: GraphQLOutputType,
        materialized: bool = False,
    ) -> bool:
        """Stream the remaining list items via an item stream."""
        queue = self.build_stream_item_queue(
            index,
            path,
            iterator,
            stream_usage.field_details_list,
            info,
            item_type,
            is_async,
            materialized,
        )

        item_stream = ItemStream(path, stream_usage.label, queue, index)

        self.get_or_create_incremental_work().add_stream(item_stream)
        return True

    def build_stream_item_queue(
        self,
        initial_index: int,
        stream_path: Path,
        iterator: Iterator[Any] | AsyncIterator[Any],
        field_details_list: FieldDetailsList,
        info: GraphQLResolveInfo,
        item_type: GraphQLOutputType,
        is_async: bool,
        materialized: bool,
    ) -> StreamItemQueue:
        """Build the stream item queue for a streamed list field."""
        enable_early_execution = self.enable_early_execution
        is_awaitable = self.is_awaitable
        abort_signal = self.abort_signal

        async def produce(queue: StreamItemQueue) -> None:
            nonlocal materialized
            index = initial_index
            while True:
                if abort_signal is not None and abort_signal.aborted:
                    raise self.abort_error()
                try:
                    item = (
                        await anext(cast("AsyncIterator[Any]", iterator))
                        if is_async
                        else next(cast("Iterator[Any]", iterator))
                    )
                except (StopAsyncIteration, StopIteration):
                    return
                except Exception as raw_error:
                    materialized = False  # do not pull from the iterator again
                    raise located_error(
                        raw_error,
                        to_error_nodes(field_details_list),
                        stream_path.as_list(),
                    ) from raw_error

                if queue.is_aborted():
                    # the source has yielded although the pull has been cancelled
                    self.discard_value(item_type, item)
                    return

                item_path = stream_path.add_key(index, None)

                sub_executor = self.create_sub_executor()

                try:
                    result = sub_executor.complete_stream_item(
                        item_path, item, field_details_list, info, item_type
                    )
                    if is_awaitable(result):
                        if enable_early_execution:
                            result = ensure_future(result)
                            result.add_done_callback(sub_executor.abort_if_failed)
                        else:
                            result = await result
                except (Exception, CancelledError):
                    sub_executor.abort_in_background()
                    raise
                await queue.push(
                    cast("WorkResult | Future[WorkResult]", result), sub_executor.abort
                )

                index += 1

        def on_abort(_reason: BaseException | None) -> AwaitableOrValue[None]:
            if is_async:
                aclose = getattr(iterator, "aclose", None)
                if aclose is not None:

                    async def close_iterator() -> None:
                        with suppress_exceptions:
                            await aclose()

                    return close_iterator()
                return None
            # Settle any awaitable items that a collection still holds before they
            # would be orphaned, or close an iterator creating its items on demand.
            awaitables = collect_iterator_awaitables(
                cast("Iterator[Any]", iterator), materialized, self, item_type
            )
            if awaitables:
                self.settle_in_background(awaitables, cancellable=True)
            return None

        return StreamItemQueue(produce, on_abort, eager=enable_early_execution)

    def complete_stream_item(
        self,
        item_path: Path,
        item: Any,
        field_details_list: FieldDetailsList,
        info: GraphQLResolveInfo,
        item_type: GraphQLOutputType,
    ) -> AwaitableOrValue[WorkResult]:
        """Complete a stream item on this sub-executor.

        If this fails, the caller must abort the work that was already produced.
        """
        is_awaitable = self.is_awaitable
        if self.hooks is not None:
            item = self.observe_list_item(item, item_type, item_path, info)
        if is_awaitable(item):

            async def await_stream_item_result() -> WorkResult:
                completed = await self.complete_awaitable_value(
                    item_type, field_details_list, info, item_path, item, None
                )
                return self.build_stream_item_result(completed)

            return await_stream_item_result()

        try:
            completed = self.complete_value(
                item_type, field_details_list, info, item_path, item, None
            )
        except Exception as raw_error:
            self.handle_field_error(raw_error, item_type, field_details_list, item_path)
            completed = None

        if is_awaitable(completed):

            async def await_completed_stream_item_result() -> WorkResult:
                try:
                    resolved = await completed
                except Exception as raw_error:
                    self.handle_field_error(
                        raw_error, item_type, field_details_list, item_path
                    )
                    resolved = None
                return self.build_stream_item_result(resolved)

            return await_completed_stream_item_result()

        return self.build_stream_item_result(completed)

    def build_stream_item_result(self, item: Any) -> WorkResult:
        """Build the result of a completed stream item."""
        self.end_execution()
        errors = self.collected_errors.errors
        value = StreamItemValue(item, list(errors) if errors else None)
        return WorkResult(value, self.get_incremental_work())


def should_defer(
    parent_defer_usages: DeferUsageSet | None, defer_usage_set: DeferUsageSet
) -> bool:
    """Decide whether to defer the given defer usage set.

    If we have a new child defer usage, defer.
    Otherwise, this defer usage was already deferred when it was initially
    encountered, and is now in the midst of executing early, so the new
    deferred grouped fields set can be executed immediately.
    """
    return parent_defer_usages is None or not all(
        defer_usage in parent_defer_usages for defer_usage in defer_usage_set
    )


def get_delivery_groups(
    defer_usage_set: DeferUsageSet, delivery_group_map: DeliveryGroupMap
) -> list[DeliveryGroup]:
    """Get the delivery groups for the given defer usages."""
    return [
        delivery_group_from_defer_usage(defer_usage, delivery_group_map)
        for defer_usage in defer_usage_set
    ]


def delivery_group_from_defer_usage(
    defer_usage: DeferUsage, delivery_group_map: DeliveryGroupMap
) -> DeliveryGroup:
    """Get the delivery group mapped to the given defer usage."""
    return delivery_group_map[defer_usage]
