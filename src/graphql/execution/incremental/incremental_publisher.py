"""Incremental publisher"""

from __future__ import annotations

from asyncio import (
    FIRST_COMPLETED,
    CancelledError,
    ensure_future,
    gather,
    shield,
    wait,
)
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any, Protocol, cast

from ...error import GraphQLError, located_error
from ...pyutils import RefMap
from ...pyutils.task_cancellation import run_cleanup
from ..types import (
    CompletedResult,
    ExperimentalIncrementalExecutionResults,
    IncrementalDeferResult,
    IncrementalStreamResult,
    InitialIncrementalExecutionResult,
    PendingResult,
    SubsequentIncrementalExecutionResult,
)
from .work_queue import (
    GroupFailureEvent,
    GroupSuccessEvent,
    GroupValuesEvent,
    StreamFailureEvent,
    StreamSuccessEvent,
    StreamValuesEvent,
    WorkQueue,
)

if TYPE_CHECKING:
    from asyncio import Future
    from collections.abc import Awaitable, Callable, Sequence
    from types import TracebackType

    from ...pyutils import AbortSignal, Path
    from ..types import IncrementalResult
    from .incremental_executor import (
        DeliveryGroup,
        ExecutionGroupValue,
        ItemStream,
        StreamItemValue,
    )
    from .work_queue import Work, WorkQueueEvent

__all__ = [
    "IncrementalPublisher",
    "IncrementalPublisherContext",
    "SubsequentResults",
]


class IncrementalPublisherContext(Protocol):
    """The context for incremental publishing."""

    abort_signal: AbortSignal | None

    def abort_error(self) -> Exception:
        """Return the exception to raise when execution has been aborted."""
        ...  # pragma: no cover

    def cancel_incremental_work(
        self, reason: BaseException | None = None
    ) -> Awaitable[None] | None:
        """Cancel all pending incremental work and close the stream sources.

        Returns an awaitable for the cleanup or None if nothing must be awaited.
        """
        ...  # pragma: no cover

    def run_async_work_finished_hook(self) -> None:
        """Run the hook signaling that all asynchronous work has finished."""
        ...  # pragma: no cover


class SubsequentResults(AsyncGenerator[SubsequentIncrementalExecutionResult, None]):
    """The stream of subsequent incremental results.

    This async generator wraps the native async generator producing the results.
    Unlike a native async generator, it also finishes the incremental execution
    when it is closed before the first result has been requested.

    For internal use only.
    """

    __slots__ = "_finish", "_is_finishing", "_results", "_started"

    def __init__(
        self,
        results: AsyncGenerator[SubsequentIncrementalExecutionResult, None],
        finish: Callable[[], Awaitable[None]],
        is_finishing: Callable[[], bool],
    ) -> None:
        self._results = results
        self._finish = finish
        self._is_finishing = is_finishing
        self._started = False

    async def asend(self, value: None) -> SubsequentIncrementalExecutionResult:
        """Request the next subsequent result."""
        self._started = True
        return await self._results.asend(value)

    async def athrow(
        self,
        typ: type[BaseException] | BaseException,
        val: BaseException | object = None,
        tb: TracebackType | None = None,
    ) -> SubsequentIncrementalExecutionResult:
        """Raise an exception in the stream of subsequent results."""
        results = self._results
        if val is None and tb is None:
            athrow = results.athrow(typ)
        else:  # pragma: no cover
            athrow = results.athrow(typ, val, tb)  # type: ignore[arg-type]
        if self._started:
            return await athrow
        self._started = True
        try:
            return await athrow
        finally:
            await self._finish()

    async def aclose(self) -> None:
        """Close the stream, finishing the incremental execution.

        If this is already being finished, wait until this has been done.
        """
        self._started = True
        if not self._is_finishing():
            await self._results.aclose()
        # a native async generator that has not been started runs no code when
        # it is closed, so the incremental execution must be finished here
        await self._finish()


class _SubsequentResultContext:
    """The context collecting the parts of a subsequent incremental result."""

    __slots__ = "completed", "has_next", "incremental", "pending"

    def __init__(self) -> None:
        self.pending: list[PendingResult] = []
        self.incremental: list[IncrementalResult] = []
        self.completed: list[CompletedResult] = []
        self.has_next = True


class IncrementalPublisher:
    """Publish incremental results.

    This class is used to publish incremental results to the client, enabling
    semi-concurrent execution while preserving result order. It translates the
    work queue events into incremental execution results, assigning the ids of
    the pending results.

    For internal use only.
    """

    _cleanup: Future[None] | None
    _finishing: bool
    _ids: dict[DeliveryGroup | ItemStream, str]
    _next_id: int
    _path_lists: RefMap[Path, list[str | int]]

    def __init__(self) -> None:
        self._cleanup = None
        self._finishing = False
        self._ids = {}
        self._next_id = 0
        # Paths are shared by every defer label at one response position, so the
        # flattened list is built once per Path instead of once per label.
        self._path_lists = RefMap()

    def build_response(
        self,
        data: dict[str, Any],
        errors: list[GraphQLError] | None,
        work: Work,
        context: IncrementalPublisherContext,
    ) -> ExperimentalIncrementalExecutionResults:
        """Build the initial response and the subsequent result stream."""
        work_queue = WorkQueue(work)

        pending = self._to_pending_results(
            cast("Sequence[DeliveryGroup]", work_queue.initial_groups),
            cast("Sequence[ItemStream]", work_queue.initial_streams),
        )

        initial_result = InitialIncrementalExecutionResult(
            data,
            errors,
            pending=pending,
            has_next=True,
        )

        async def finish() -> None:
            await self._finish(work_queue, context)

        return ExperimentalIncrementalExecutionResults(
            initial_result,
            SubsequentResults(
                self._subscribe(work_queue, context),
                finish,
                lambda: self._finishing,
            ),
        )

    def _path_to_list(self, path: Path | None) -> list[str | int]:
        """Get the given path as a list of keys, building it only once."""
        if path is None:
            return []
        path_list = self._path_lists.get(path)
        if path_list is None:
            path_list = path.as_list()
            self._path_lists[path] = path_list
        return path_list

    def _ensure_id(self, node: DeliveryGroup | ItemStream) -> str:
        """Get the id assigned to the given node, assigning one if needed."""
        id_ = self._ids.get(node)
        if id_ is None:
            id_ = str(self._next_id)
            self._next_id += 1
            self._ids[node] = id_
        return id_

    def _to_pending_results(
        self,
        new_groups: Sequence[DeliveryGroup],
        new_streams: Sequence[ItemStream],
    ) -> list[PendingResult]:
        """Convert new delivery groups and streams to pending results."""
        pending_results: list[PendingResult] = []
        nodes: list[DeliveryGroup | ItemStream] = [*new_groups, *new_streams]
        for node in nodes:
            id_ = self._ensure_id(node)
            pending_results.append(
                PendingResult(id_, self._path_to_list(node.path), node.label)
            )
        return pending_results

    async def _subscribe(
        self,
        work_queue: WorkQueue,
        context: IncrementalPublisherContext,
    ) -> AsyncGenerator[SubsequentIncrementalExecutionResult, None]:
        """Subscribe to the incremental results."""
        abort_signal = context.abort_signal
        events = work_queue.events()
        try:
            while True:
                if abort_signal is not None and abort_signal.aborted:
                    raise context.abort_error()

                next_batch = ensure_future(anext(events))
                if abort_signal is None:
                    try:
                        batch = await next_batch
                    except StopAsyncIteration:
                        return
                else:
                    # reject the pending request when the operation is aborted
                    abort = ensure_future(abort_signal.wait())
                    try:
                        await wait({next_batch, abort}, return_when=FIRST_COMPLETED)
                    except CancelledError:
                        next_batch.cancel()
                        abort.cancel()
                        await gather(next_batch, abort, return_exceptions=True)
                        raise
                    finally:
                        if not abort.done():
                            abort.cancel()
                    if abort_signal.aborted:
                        next_batch.cancel()
                        raise context.abort_error()
                    try:
                        batch = next_batch.result()
                    except StopAsyncIteration:
                        return

                subsequent_result = self._handle_batch(batch)
                yield subsequent_result

                if not subsequent_result.has_next:
                    return
        finally:
            await self._finish(work_queue, context)

    async def _finish(
        self, work_queue: WorkQueue, context: IncrementalPublisherContext
    ) -> None:
        """Finish the incremental execution.

        This is only done once and goes on when waiting for it is cancelled.
        """
        if not self._finishing:
            self._finishing = True
            self._cleanup = self._start_cleanup(work_queue, context)
        if self._cleanup is not None:
            await shield(self._cleanup)

    @staticmethod
    def _start_cleanup(
        work_queue: WorkQueue, context: IncrementalPublisherContext
    ) -> Future[None] | None:
        """Cancel all work immediately and run the cleanup in its own task.

        Returns this task or None if there is nothing to be awaited.
        """
        cancelled: Awaitable[None] | None = work_queue.cancel()
        if cancelled is None:
            cancelled = context.cancel_incremental_work()
            if cancelled is None:
                context.run_async_work_finished_hook()
                return None

        async def clean_up() -> None:
            await cancelled
            remaining = context.cancel_incremental_work()
            if remaining is not None:
                await remaining
            context.run_async_work_finished_hook()

        return run_cleanup(clean_up())

    def _handle_batch(
        self, batch: Sequence[WorkQueueEvent]
    ) -> SubsequentIncrementalExecutionResult:
        """Translate a batch of work queue events into a subsequent result."""
        context = _SubsequentResultContext()

        for event in batch:
            self._handle_work_queue_event(event, context)

        return SubsequentIncrementalExecutionResult(
            has_next=context.has_next,
            pending=context.pending or None,
            incremental=context.incremental or None,
            completed=context.completed or None,
        )

    def _handle_work_queue_event(
        self,
        event: WorkQueueEvent,
        context: _SubsequentResultContext,
    ) -> None:
        """Translate a single work queue event."""
        if isinstance(event, GroupValuesEvent):
            group = cast("DeliveryGroup", event.group)
            id_ = self._ensure_id(group)
            for value in cast("Sequence[ExecutionGroupValue]", event.values):
                best_id, sub_path = self._get_best_id_and_sub_path(id_, group, value)
                context.incremental.append(
                    IncrementalDeferResult(
                        data=value.data,
                        id=best_id,
                        sub_path=sub_path,
                        errors=value.errors,
                    )
                )
        elif isinstance(event, GroupSuccessEvent):
            group = cast("DeliveryGroup", event.group)
            context.completed.append(CompletedResult(self._ensure_id(group)))
            del self._ids[group]
            if event.new_groups or event.new_streams:
                context.pending.extend(
                    self._to_pending_results(
                        cast("Sequence[DeliveryGroup]", event.new_groups),
                        cast("Sequence[ItemStream]", event.new_streams),
                    )
                )
        elif isinstance(event, GroupFailureEvent):
            group = cast("DeliveryGroup", event.group)
            context.completed.append(
                CompletedResult(
                    self._ensure_id(group), [ensure_graphql_error(event.error)]
                )
            )
            del self._ids[group]
        elif isinstance(event, StreamValuesEvent):
            stream = cast("ItemStream", event.stream)
            id_ = self._ensure_id(stream)
            items: list[Any] = []
            errors: list[GraphQLError] = []
            for item_value in cast("Sequence[StreamItemValue]", event.values):
                items.append(item_value.item)
                if item_value.errors:
                    errors.extend(item_value.errors)
            context.incremental.append(
                IncrementalStreamResult(items=items, id=id_, errors=errors or None)
            )
            if event.new_groups or event.new_streams:
                context.pending.extend(
                    self._to_pending_results(
                        cast("Sequence[DeliveryGroup]", event.new_groups),
                        cast("Sequence[ItemStream]", event.new_streams),
                    )
                )
        elif isinstance(event, StreamSuccessEvent):
            stream = cast("ItemStream", event.stream)
            context.completed.append(CompletedResult(self._ensure_id(stream)))
            del self._ids[stream]
        elif isinstance(event, StreamFailureEvent):
            stream = cast("ItemStream", event.stream)
            context.completed.append(
                CompletedResult(
                    self._ensure_id(stream), [ensure_graphql_error(event.error)]
                )
            )
            del self._ids[stream]
        else:  # WorkQueueTerminationEvent
            context.has_next = False

    def _get_best_id_and_sub_path(
        self,
        initial_id: str,
        initial_delivery_group: DeliveryGroup,
        value: ExecutionGroupValue,
    ) -> tuple[str, list[str | int] | None]:
        """Get the best id and sub path for an execution group value."""
        max_length = len(self._path_to_list(initial_delivery_group.path))
        best_id = initial_id

        for delivery_group in value.delivery_groups:
            if delivery_group is initial_delivery_group:
                continue
            id_ = self._ids.get(delivery_group)
            if id_ is None:
                continue
            length = len(self._path_to_list(delivery_group.path))
            if length > max_length:
                max_length = length
                best_id = id_

        sub_path = value.path[max_length:]
        return best_id, sub_path or None


def ensure_graphql_error(error: BaseException) -> GraphQLError:
    """Ensure that the given error is returned as a GraphQL error."""
    if isinstance(error, GraphQLError):
        return error
    if isinstance(error, Exception):
        return located_error(error)
    # BaseExceptions like CancelledError normally do not surface here,
    # since cancellation stops the delivery of events.
    return GraphQLError(str(error) or repr(error))
