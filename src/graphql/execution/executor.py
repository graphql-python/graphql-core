"""GraphQL executor"""

from __future__ import annotations

from asyncio import (
    FIRST_COMPLETED,
    CancelledError,
    current_task,
    ensure_future,
    gather,
    get_running_loop,
    iscoroutine,
    isfuture,
    shield,
    wait,
)
from collections import deque
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import suppress
from copy import copy
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    NamedTuple,
    TypeVar,
    cast,
)

from ..error import GraphQLError, located_error
from ..error.located_error import MAX_ERROR_NODES
from ..language import (
    DocumentNode,
    FieldNode,
    FragmentDefinitionNode,
    OperationDefinitionNode,
    OperationType,
)
from ..pyutils import (
    AbortSignal,
    AwaitableOrValue,
    Path,
    RefMap,
    SuggestionBudget,
    Undefined,
    async_reduce,
    gather_with_cancel,
    inspect,
    is_iterable,
)
from ..pyutils.is_awaitable import (
    is_async_iterable as default_is_async_iterable,
)
from ..pyutils.is_awaitable import (
    is_awaitable as default_is_awaitable,
)
from ..pyutils.task_cancellation import (
    CancellingFuture,
    allow_cancelling_again,
    cancel_task,
    finish_cleanup,
    is_unstarted_coroutine,
    is_unstarted_task,
    observe_future,
    protect_task,
    run_cleanup,
    settle_all,
    unprotect_task,
)
from ..type import (
    GraphQLAbstractType,
    GraphQLEnumType,
    GraphQLField,
    GraphQLFieldResolver,
    GraphQLLeafType,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLOutputType,
    GraphQLResolveInfo,
    GraphQLResolveInfoHelpers,
    GraphQLScalarType,
    GraphQLSchema,
    GraphQLStreamDirective,
    GraphQLTypeResolver,
    assert_valid_schema,
    get_nullable_type,
    is_abstract_type,
    is_leaf_type,
    is_list_type,
    is_non_null_type,
    is_object_type,
)
from ..type.directives import GraphQLDisableErrorPropagationDirective
from .aborted_graphql_execution_error import AbortedGraphQLExecutionError
from .async_iterables import aclosing
from .collect_fields import (
    CollectedFields,
    DeferUsage,
    FieldDetails,
    FieldDetailsList,
    FragmentDetails,
    GroupedFieldSet,
    collect_fields,
    collect_subfields,
)
from .get_variable_signature import get_variable_signature
from .middleware import MiddlewareManager
from .pending_work import PendingWork
from .types import ExecutionResult, ExperimentalIncrementalExecutionResults
from .values import (
    VariableValues,
    get_argument_values,
    get_directive_values,
    get_variable_values,
)

if TYPE_CHECKING:
    from asyncio import Future, Task
    from typing import TypeAlias, TypeGuard

    from ..pyutils import UndefinedType
    from .get_variable_signature import GraphQLVariableSignature
    from .incremental.build_execution_plan import DeferUsageSet, ExecutionPlan

__all__ = [
    "AsyncWorkFinishedInfo",
    "CollectedErrors",
    "ExecutionHooks",
    "Executor",
    "Middleware",
    "StreamUsage",
    "default_field_resolver",
    "default_type_resolver",
]

T = TypeVar("T")
TContext = TypeVar("TContext")

suppress_exceptions = suppress(Exception)

UNEXPECTED_MULTIPLE_PAYLOADS = (
    "Executing this GraphQL operation would unexpectedly produce multiple payloads"
    " (due to @defer or @stream directive)"
)

SELECTIONS_NESTED_TOO_DEEPLY = "Selections are nested too deeply. Execution aborted."

DEFER_NOT_SUPPORTED_ON_SUBSCRIPTIONS = (
    "`@defer` directive not supported on subscription operations."
    " Disable `@defer` by setting the `if` argument to `false`."
)

Middleware: TypeAlias = tuple | list | MiddlewareManager | None


class StreamUsage(NamedTuple):
    """Stream directive usage information"""

    label: str | None
    initial_count: int
    field_details_list: FieldDetailsList


class AsyncWorkFinishedInfo(NamedTuple):
    """Information passed to hooks after asynchronous execution work has finished.

    This is passed to the ``async_work_finished`` execution hook.
    """

    executor: Executor
    """Executor for the operation that finished async work."""


class ExecutionHooks(NamedTuple):
    """Optional hooks invoked during GraphQL execution.

    The ``async_work_finished`` hook is run when all asynchronous work tracked
    by the execution has finished. Cancelled asynchronous work may still be
    running even after the result has been delivered; this hook allows
    interested execution harnesses to track when this asynchronous work
    completes. Errors raised by the hook are ignored.

    The ``before_complete_list_item`` hook is run synchronously before each item of a
    list is completed, including awaitable items, nested lists and streamed items. It
    gets the response path of the item and the resolver info of the field that returned
    the list. This allows interested execution harnesses to count the list items of a
    request, and to abort the execution via the abort signal if there are too many.
    If the hook raises an error or returns an awaitable, the item is not completed and
    an error is reported at the path of the item.
    """

    async_work_finished: Callable[[AsyncWorkFinishedInfo], None] | None = None
    """Called after all tracked asynchronous execution work has settled."""

    before_complete_list_item: Callable[[Path, GraphQLResolveInfo], None] | None = None
    """Called synchronously before completing each list item."""


class CollectedErrors:
    """Field errors collected during execution, tracking nulled positions.

    For internal use only.
    """

    __slots__ = (
        "_error_positions",
        "_errors",
        "_last_live_parent",
        "aborted",
        "ended",
    )

    aborted: bool
    """Whether the execution collecting these errors has been aborted."""

    ended: bool
    """Whether the execution collecting these errors has ended or been aborted."""

    # The nulled positions by the id of their paths, since hashing a path takes longer
    # the deeper it is. The values keep the paths alive.
    _error_positions: dict[int, Path | None] | None
    _last_live_parent: Path | None
    _errors: list[GraphQLError]

    def __init__(self) -> None:
        self._error_positions = None
        self._last_live_parent = None
        self._errors = []
        self.aborted = False
        self.ended = False

    @property
    def errors(self) -> list[GraphQLError]:
        """Get the collected errors."""
        return self._errors

    def add(self, error: GraphQLError, path: Path | None) -> None:
        """Add an error raised at the given execution position.

        Does not modify the errors list if the execution position for this
        error or any of its ancestors has already been nulled via error
        propagation. This check should be unnecessary for implementations
        able to implement actual cancellation.
        """
        if self.has_nulled_position(path):
            return
        error_positions = self._error_positions
        if error_positions is None:
            self._error_positions = {id(path): path}
        else:
            error_positions[id(path)] = path
        self._errors.append(error)

    def has_nulled_position(self, start_path: Path | None) -> bool:
        """Check whether the given position or one of its ancestors is nulled."""
        error_positions = self._error_positions
        if not error_positions:
            return False
        path = start_path
        while id(path) not in error_positions:
            # Sibling fields and list items share the same ancestors.
            if path is None or path is self._last_live_parent:
                self._last_live_parent = start_path.prev if start_path else None
                return False
            path = path.prev
        return True


class ExecutionEndedError(RuntimeError):
    """Internal error stopping work that is not needed any more.

    It is not reported, since the execution that would report it has ended.
    """

    def __init__(self) -> None:
        super().__init__("Aborted!")


class PendingList:
    """An async list that is being completed and can be stopped from outside.

    It is registered as soon as its iterator has been acquired, since the coroutine
    completing the list may be started late or never, and then could not clean up.

    For internal use only.
    """

    __slots__ = (
        "error",
        "executor",
        "interrupted",
        "interrupted_later",
        "iterator",
        "path",
        "pending_items",
        "task",
        "waiter",
    )

    executor: Executor
    path: Path
    iterator: AsyncIterator[Any]
    task: Task[Any] | None
    """The task completing the list, or None if this has not been started."""
    error: BaseException | None
    """The error with which the list has been stopped, if it has been stopped."""
    interrupted: bool
    """Whether the task has been cancelled in order to stop the list."""
    interrupted_later: bool
    """Whether the task will be cancelled as soon as it has finished a cleanup."""
    pending_items: int
    """The number of items that are still being completed."""
    waiter: Future[None] | None
    """The future on which the task waits for these items after the last pull."""

    def __init__(
        self, executor: Executor, path: Path, iterator: AsyncIterator[Any]
    ) -> None:
        self.executor = executor
        self.path = path
        self.iterator = iterator
        self.task = None
        self.error = None
        self.interrupted = False
        self.interrupted_later = False
        self.pending_items = 0
        self.waiter = None

    def finish(self) -> bool:
        """Unregister the list, return whether it was still registered."""
        pending_lists = self.executor.pending_lists
        return pending_lists is not None and pending_lists.delete(self.path, self)

    def stop(self, error: BaseException) -> None:
        """Stop the list with the given error and close its iterator.

        This must not be called by the task completing the list itself.
        """
        if not self.finish():
            return
        self.error = error
        task, waiter = self.task, self.waiter
        if task is None:
            self.executor.clean_up_in_background(close_async_iterator(self.iterator))
        elif waiter is not None:
            if not waiter.done():
                waiter.set_result(None)
        elif protect_task(task):
            # The task is waiting for the next item. As with asyncio.timeout(), it is
            # cancelled and will convert the cancellation to the given error. It stays
            # protected from other cancellations until it has cleaned up.
            self.interrupted = True
            task.cancel()
        else:
            # The task is already being cancelled, or something that the source is
            # waiting for is cleaning up in the same task and must finish this first.
            self.interrupted_later = cancel_task(task)

    def on_item_done(self, item_task: Future[Any]) -> None:
        """Handle that an item has been completed or has failed.

        A failing item stops the list even if the next pull is still pending.
        """
        self.pending_items -= 1
        error = CancelledError() if item_task.cancelled() else item_task.exception()
        if error is not None:
            self.stop(error)
        elif not self.pending_items:
            waiter = self.waiter
            if waiter is not None and not waiter.done():
                waiter.set_result(None)


class SharedExecutionState:
    """The caches and allowances of one execution or subscription event.

    This is a separate object, because attribute access is slower for classes with 30
    or more instance attributes in CPython.

    For internal use only.
    """

    __slots__ = (
        "cleanups",
        "deferred_execution_plans",
        "discarded_tasks",
        "field_nodes",
        "inherited_defer_usages",
        "initial_execution_plans",
        "relevant_sub_fields",
        "stream_usages",
        "suggestion_budget",
    )

    # The cleanups that are running in the background.
    cleanups: set[Future[Any]]
    # The tasks of fields and list items that are not needed any more.
    discarded_tasks: set[Future[Any]]

    # The caches are keyed by field details lists.
    relevant_sub_fields: dict[
        tuple[GraphQLObjectType, int],
        tuple[FieldDetailsList, CollectedFields | GraphQLError],
    ]
    stream_usages: RefMap[FieldDetailsList, StreamUsage | None]
    # The nodes of fields that have been selected many times.
    field_nodes: RefMap[FieldDetailsList, list[FieldNode]]
    # The distinct defer usages with which fields have been selected.
    inherited_defer_usages: RefMap[FieldDetailsList, tuple[DeferUsage, ...]]
    # The execution plans memoized by the original grouped field set.
    initial_execution_plans: RefMap[GroupedFieldSet, ExecutionPlan]
    deferred_execution_plans: RefMap[
        GroupedFieldSet, list[tuple[DeferUsageSet, ExecutionPlan]]
    ]
    # The work allowance for error suggestions.
    suggestion_budget: SuggestionBudget

    def __init__(self) -> None:
        self.cleanups = set()
        self.discarded_tasks = set()
        self.relevant_sub_fields = {}
        self.stream_usages = RefMap()
        self.field_nodes = RefMap()
        self.inherited_defer_usages = RefMap()
        self.initial_execution_plans = RefMap()
        self.deferred_execution_plans = RefMap()
        self.suggestion_budget = SuggestionBudget()


class Executor(Generic[TContext]):
    """Executor for a validated GraphQL operation.

    Carries the data that must be available at all points during query
    execution - namely, the schema of the type system that is currently
    executing and the fragments defined in the query document - together
    with the state of the current execution.

    This base executor implements plain execution without incremental
    delivery: any ``@defer`` and ``@stream`` directives in the operation
    are ignored.

    The executor is normally created with the :meth:`build` class method from the
    arguments passed to :func:`~graphql.execution.execute`. You can pass a subclass
    as ``executor_class`` to :func:`~graphql.execution.execute` in order to customize
    the execution; the methods used internally for executing and completing fields
    are not part of the public API, though.

    :param schema: Schema used for execution.
    :param fragment_definitions: Fragment definitions keyed by fragment name.
    :param fragments: Fragment details keyed by fragment name.
    :param root_value: Root value passed to the operation.
    :param context_value: Application context value passed to every resolver.
    :param operation: Operation definition selected for execution.
    :param variable_values: Operation variable values with source metadata and
        coerced runtime values.
    :param field_resolver: Resolver used for fields without an explicit resolver.
    :param type_resolver: Resolver used for abstract types without an explicit type
        resolver.
    :param subscribe_field_resolver: Resolver used for subscription fields without an
        explicit subscribe resolver.
    :param enable_early_execution: Whether incremental execution may begin eligible
        work early.
    :param middleware_manager: The manager for the middleware that wraps the field
        resolvers, if any.
    :param is_awaitable: The predicate to be used for checking whether values are
        awaitable. If not provided, the default predicate is used.
    :param is_async_iterable: The predicate to be used for checking whether values
        are async iterables. If not provided, the default predicate is used.
    :param hide_suggestions: Whether suggestion text should be omitted from execution
        errors.
    :param abort_signal: External signal that may abort execution.
    :param hooks: Execution hooks supplied by the caller.
    :param create_result_map: Function creating the dicts for the results of the fields.

    >>> from graphql import Executor, build_schema, parse
    >>> schema = build_schema('type Query { greeting: String }')
    >>> executor = Executor.build(
    ...     schema, parse('query Greeting { greeting }'), {'greeting': 'Hello'}
    ... )
    >>> executor.operation.name.value
    'Greeting'
    >>> executor.root_value
    {'greeting': 'Hello'}
    >>> executor.execute_operation()
    ExecutionResult(data={'greeting': 'Hello'}, errors=None)

    If the executor cannot be built, a list of errors is returned instead:

    >>> Executor.build(schema, parse('{ greeting }'), operation_name='Other')
    [GraphQLError("Unknown operation named 'Other'.")]
    """

    schema: GraphQLSchema
    """Schema used for execution."""

    # TODO: consider deprecating/removing fragment_definitions if/when fragment
    # arguments are officially supported and/or the full fragment details are
    # exposed within GraphQLResolveInfo.
    fragment_definitions: dict[str, FragmentDefinitionNode]
    """Fragment definitions keyed by fragment name."""

    fragments: dict[str, FragmentDetails]
    """Fragment details keyed by fragment name."""

    root_value: Any
    """Root value passed to the operation."""

    context_value: Any
    """Application context value passed to every resolver."""

    operation: OperationDefinitionNode
    """Operation definition selected for execution."""

    variable_values: VariableValues
    """Operation variable values with source metadata and coerced runtime values."""

    field_resolver: GraphQLFieldResolver
    """Resolver used for fields without an explicit resolver."""

    type_resolver: GraphQLTypeResolver
    """Resolver used for abstract types without an explicit type resolver."""

    subscribe_field_resolver: GraphQLFieldResolver
    """Resolver used for subscription fields without an explicit subscribe resolver."""

    enable_early_execution: bool
    """Whether incremental execution may begin eligible work early."""

    hide_suggestions: bool
    """Whether suggestion text should be omitted from execution errors."""

    abort_signal: AbortSignal | None
    """External signal that may abort execution."""

    hooks: ExecutionHooks | None
    """Execution hooks supplied by the caller."""

    create_result_map: Callable[[], dict[str, Any]] | None = None
    """Optional function creating the dicts that store the results of the fields."""

    async_helpers: GraphQLResolveInfoHelpers
    """Helpers for asynchronous work that are passed to the resolvers."""

    collected_errors: CollectedErrors
    """The errors collected during execution."""

    pending_lists: PendingWork[PendingList] | None
    """The async lists being completed (an ordered set, created on demand)."""

    pending_incremental_futures: set[Future[Any]]
    """Pending futures belonging to incremental work (shared with sub-executors)."""

    background_futures: set[Future[Any]]
    """Futures of work settled in the background (shared with sub-executors)."""

    async_work_finished_hook_task: Future[None] | None
    """The task running the ``async_work_finished`` hook, if it has been started."""

    middleware_manager: MiddlewareManager | None
    """The manager for the middleware that wraps the field resolvers, if any."""

    tracked_awaitables: list[Any] | None = None
    """The awaitables to discard if a synchronous execution fails, if tracked."""

    error_propagation: bool
    """Whether execution should use error propagation."""

    is_awaitable: Callable[[Any], TypeGuard[Awaitable]] = staticmethod(
        default_is_awaitable  # type: ignore
    )
    """The predicate used for checking whether values are awaitable."""

    is_async_iterable: Callable[[Any], TypeGuard[AsyncIterable]] = staticmethod(
        default_is_async_iterable  # type: ignore
    )
    """The predicate used for checking whether values are async iterables."""

    def __init__(  # noqa: PLR0913, PLR0917
        self,
        schema: GraphQLSchema,
        fragment_definitions: dict[str, FragmentDefinitionNode],
        fragments: dict[str, FragmentDetails],
        root_value: Any,
        context_value: Any,
        operation: OperationDefinitionNode,
        variable_values: VariableValues,
        field_resolver: GraphQLFieldResolver,
        type_resolver: GraphQLTypeResolver,
        subscribe_field_resolver: GraphQLFieldResolver,
        enable_early_execution: bool = False,
        middleware_manager: MiddlewareManager | None = None,
        is_awaitable: Callable[[Any], TypeGuard[Awaitable]] | None = None,
        is_async_iterable: Callable[[Any], TypeGuard[AsyncIterable]] | None = None,
        hide_suggestions: bool = False,
        abort_signal: AbortSignal | None = None,
        hooks: ExecutionHooks | None = None,
        create_result_map: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.schema = schema
        self.fragment_definitions = fragment_definitions
        self.fragments = fragments
        self.root_value = root_value
        self.context_value = context_value
        self.operation = operation
        self.variable_values = variable_values
        self.field_resolver = field_resolver
        self.type_resolver = type_resolver
        self.subscribe_field_resolver = subscribe_field_resolver
        self.enable_early_execution = enable_early_execution
        self.hide_suggestions = hide_suggestions
        self.abort_signal = abort_signal
        self.hooks = hooks
        if create_result_map is not None:
            self.create_result_map = create_result_map
        self.async_helpers = GraphQLResolveInfoHelpers(
            gather=self.gather_async_work, track=self.track_async_work
        )
        self.middleware_manager = middleware_manager
        self.error_propagation = not any(
            directive.name.value == GraphQLDisableErrorPropagationDirective.name
            for directive in operation.directives or ()
        )
        self.is_awaitable = is_awaitable or default_is_awaitable
        self.is_async_iterable = is_async_iterable or default_is_async_iterable
        self.collected_errors = CollectedErrors()
        self.pending_lists = None
        # Attributes holding shared execution state: these are shared between
        # this executor and all its sub-executors, since sub-executors are
        # created as shallow copies that replace only the per-execution state.
        self.pending_incremental_futures = set()
        self.background_futures = set()
        self.async_work_finished_hook_task = None
        # This is also shared between this executor and all its sub-executors,
        # but not between subscription events.
        self._shared_state = SharedExecutionState()

    @classmethod
    def build(  # noqa: PLR0913, PLR0917
        cls,
        schema: GraphQLSchema,
        document: DocumentNode,
        root_value: Any = None,
        context_value: Any = None,
        raw_variable_values: dict[str, Any] | None = None,
        operation_name: str | None = None,
        field_resolver: GraphQLFieldResolver | None = None,
        type_resolver: GraphQLTypeResolver | None = None,
        subscribe_field_resolver: GraphQLFieldResolver | None = None,
        max_coercion_errors: int = 50,
        enable_early_execution: bool = False,
        middleware: Middleware | None = None,
        is_awaitable: Callable[[Any], TypeGuard[Awaitable]] | None = None,
        is_async_iterable: Callable[[Any], TypeGuard[AsyncIterable]] | None = None,
        hide_suggestions: bool = False,
        abort_signal: AbortSignal | None = None,
        hooks: ExecutionHooks | None = None,
        create_result_map: Callable[[], dict[str, Any]] | None = None,
        **custom_args: Any,
    ) -> list[GraphQLError] | Executor:
        """Build an executor.

        Constructs an Executor object from the arguments passed to execute, which
        we will pass throughout the other execution methods.

        Returns a list of GraphQLErrors if a valid executor cannot be created.

        Additional keyword arguments are passed on to the constructor, which is
        useful for custom executor classes.

        :param schema: The schema used for execution.
        :param document: The parsed GraphQL document to execute.
        :param root_value: Initial root value passed to the operation.
        :param context_value: Application context value passed to every resolver.
        :param raw_variable_values: Runtime variable values keyed by variable name.
        :param operation_name: Name of the operation to execute when the document
            contains multiple operations.
        :param field_resolver: Resolver used when a field does not define its own
            resolver.
        :param type_resolver: Resolver used when an abstract type does not define its
            own resolver.
        :param subscribe_field_resolver: Resolver used for the root subscription field.
        :param max_coercion_errors: Set the maximum number of errors allowed for
            coercing (defaults to 50).
        :param enable_early_execution: Whether incremental execution may begin
            eligible work early.
        :param middleware: Middleware wrapping the field resolvers, either as a list
            or tuple of functions or objects, or as a single
            :class:`~graphql.execution.MiddlewareManager`.
        :param is_awaitable: The predicate to be used for checking whether values are
            awaitable. If not provided, the default predicate is used.
        :param is_async_iterable: The predicate to be used for checking whether values
            are async iterables. If not provided, the default predicate is used.
        :param hide_suggestions: Whether suggestion text should be omitted from
            request errors.
        :param abort_signal: AbortSignal used to cancel execution.
        :param hooks: Execution hooks invoked during this operation.
        :param create_result_map: Function creating the dict for the results of the
            fields each time a set of fields is executed. It must return a new empty
            dict, possibly of a subclass. Defaults to creating a plain ``dict``.
        :returns: The executor for the validated execution arguments, or a list of
            validation errors.

        >>> from graphql import (
        ...     AbortController, Executor, ExecutionHooks, build_schema, parse
        ... )
        >>> schema = build_schema('''
        ...     interface Named {
        ...       name: String!
        ...     }
        ...
        ...     type User implements Named {
        ...       name: String!
        ...     }
        ...
        ...     type Query {
        ...       viewer: Named
        ...     }
        ... ''')
        >>> def field_resolver(source, info, **_args):
        ...     assert info.context['locale'] == 'en'
        ...     return source[info.field_name]
        >>> abort_controller = AbortController()
        >>> executor = Executor.build(
        ...     schema,
        ...     parse('query Viewer { viewer { __typename name } }'),
        ...     root_value={'viewer': {'kind': 'user', 'name': 'Ada'}},
        ...     context_value={'locale': 'en'},
        ...     operation_name='Viewer',
        ...     field_resolver=field_resolver,
        ...     type_resolver=lambda value, _info, _type: (
        ...         'User' if value['kind'] == 'user' else None
        ...     ),
        ...     hide_suggestions=True,
        ...     abort_signal=abort_controller.signal,
        ...     enable_early_execution=True,
        ...     hooks=ExecutionHooks(async_work_finished=lambda _info: None),
        ...     max_coercion_errors=1,
        ... )
        >>> executor.operation.name.value
        'Viewer'
        >>> executor.hide_suggestions
        True
        """
        # If the schema used for execution is invalid, raise an error.
        assert_valid_schema(schema)

        operation: OperationDefinitionNode | None = None
        fragment_definitions: dict[str, FragmentDefinitionNode] = {}
        fragments: dict[str, FragmentDetails] = {}
        fragment_variable_signature_errors: list[GraphQLError] = []
        middleware_manager: MiddlewareManager | None = None
        if middleware is not None:
            if isinstance(middleware, (list, tuple)):
                middleware_manager = MiddlewareManager(*middleware)
            elif isinstance(middleware, MiddlewareManager):
                middleware_manager = middleware
            else:
                msg = (
                    "Middleware must be passed as a list or tuple of functions"
                    " or objects, or as a single MiddlewareManager object."
                    f" Got {inspect(middleware)} instead."
                )
                raise TypeError(msg)

        for definition in document.definitions:
            if isinstance(definition, OperationDefinitionNode):
                if operation_name is None:
                    if operation:
                        return [
                            GraphQLError(
                                "Must provide operation name"
                                " if query contains multiple operations."
                            )
                        ]
                    operation = definition
                elif definition.name and definition.name.value == operation_name:
                    operation = definition
            elif isinstance(definition, FragmentDefinitionNode):
                fragment_definitions[definition.name.value] = definition
                variable_signatures: dict[str, GraphQLVariableSignature] | None = None
                if definition.variable_definitions:
                    variable_signatures = {}
                    for var_def in definition.variable_definitions:
                        signature = get_variable_signature(schema, var_def)
                        if isinstance(signature, GraphQLError):
                            fragment_variable_signature_errors.append(signature)
                            continue
                        variable_signatures[signature.name] = signature
                fragments[definition.name.value] = FragmentDetails(
                    definition, variable_signatures
                )

        if not operation:
            if operation_name is not None:
                return [GraphQLError(f"Unknown operation named '{operation_name}'.")]
            return [GraphQLError("Must provide an operation.")]

        if fragment_variable_signature_errors:
            return fragment_variable_signature_errors

        variable_values = get_variable_values(
            schema,
            operation.variable_definitions or (),
            raw_variable_values or {},
            max_errors=max_coercion_errors,
            hide_suggestions=hide_suggestions,
        )

        if isinstance(variable_values, list):
            return variable_values  # errors

        # Pass this only when set, so that custom executor classes with a constructor
        # that does not know it keep working.
        if create_result_map is not None:
            custom_args["create_result_map"] = create_result_map

        return cls(
            schema,
            fragment_definitions,
            fragments,
            root_value,
            context_value,
            operation,
            variable_values,
            field_resolver or default_field_resolver,
            type_resolver or default_type_resolver,
            subscribe_field_resolver or default_field_resolver,
            enable_early_execution,
            middleware_manager,
            is_awaitable,
            is_async_iterable,
            hide_suggestions=hide_suggestions,
            abort_signal=abort_signal,
            hooks=hooks,
            **custom_args,
        )

    def build_per_event_executor(self, payload: Any) -> Executor:
        """Create a copy of the executor for usage with subscribe events.

        The copy shares the validated execution arguments with this executor, but
        uses the given event payload as root value and collects its own errors.

        :param payload: The subscription event payload used as root value.
        :returns: The per-event executor.

        >>> from graphql import Executor, build_schema, parse
        >>> schema = build_schema('''
        ...     type Query {
        ...       dummy: String
        ...     }
        ...
        ...     type Subscription {
        ...       greeting: String
        ...     }
        ... ''')
        >>> executor = Executor.build(schema, parse('subscription { greeting }'))
        >>> event_executor = executor.build_per_event_executor({'greeting': 'Hello'})
        >>> event_executor.root_value
        {'greeting': 'Hello'}
        >>> event_executor.execute_operation(False)
        ExecutionResult(data={'greeting': 'Hello'}, errors=None)
        """
        executor = copy(self)
        executor.root_value = payload
        executor.collected_errors = CollectedErrors()
        executor.pending_lists = None
        # The field details lists used as cache keys are created anew for every event,
        # so sharing the caches would only keep the lists of past events alive. Also,
        # an event must not find the work allowance of past events exhausted.
        executor._shared_state = SharedExecutionState()  # noqa: SLF001
        return executor

    def execute_operation(
        self,
        serially: bool | None = None,
    ) -> AwaitableOrValue[ExecutionResult | ExperimentalIncrementalExecutionResults]:
        """Execute an operation.

        Implements the "Executing operations" section of the spec.

        Return a possible coroutine object that will eventually yield the data described
        by the "Response" section of the GraphQL specification.

        If errors are encountered while executing a GraphQL field, only that field and
        its descendants will be omitted, and sibling fields will still be executed. An
        execution which encounters errors will still result in a coroutine object that
        can be executed without errors.

        Errors from sub-fields of a NonNull type may propagate to the top level,
        at which point we still collect the error and null the parent field,
        which in this case is the entire response.

        If the operation is aborted, the whole operation is rejected with an
        aborted execution error rather than resolving to a partial response with
        located errors; the partial result that the unwinding execution can still
        produce is exposed on that error.

        :param serially: Whether the root fields shall be executed serially. If not
            specified, root fields are executed serially only for mutations.
        :returns: The execution result, or an awaitable resolving to it.

        >>> from graphql import Executor, build_schema, parse
        >>> schema = build_schema('''
        ...     type Query {
        ...       greeting: String
        ...     }
        ... ''')
        >>> executor = Executor.build(
        ...     schema, parse('{ greeting }'), {'greeting': 'Hello'}
        ... )
        >>> executor.execute_operation()
        ExecutionResult(data={'greeting': 'Hello'}, errors=None)

        If a resolver returns an awaitable, the result must be awaited:

        >>> import asyncio
        >>> async def greeting(_info):
        ...     return 'Hello'
        >>> executor = Executor.build(
        ...     schema, parse('{ greeting }'), {'greeting': greeting}
        ... )
        >>> asyncio.run(executor.execute_operation())
        ExecutionResult(data={'greeting': 'Hello'}, errors=None)
        """
        abort_signal = self.abort_signal
        if abort_signal is not None and abort_signal.aborted:
            self.run_async_work_finished_hook()
            raise self.abort_error()
        try:
            operation = self.operation
            schema = self.schema
            operation_type = operation.operation
            root_type = schema.get_root_type(operation_type)
            if root_type is None:
                msg = (
                    "Schema is not configured to execute"
                    f" {operation_type.value} operation."
                )
                raise GraphQLError(msg, operation)  # noqa: TRY301
            root_value = self.root_value

            try:
                collected_fields = collect_fields(
                    schema,
                    self.fragments,
                    self.variable_values,
                    root_type,
                    operation,
                    self.hide_suggestions,
                    suggestion_budget=self._shared_state.suggestion_budget,
                )
            except RecursionError:
                collected_fields = None
            # Leave the block above first, or the RecursionError would be kept as the
            # context of this error and keep all the frames of the recursion alive.
            if collected_fields is None:
                raise GraphQLError(SELECTIONS_NESTED_TOO_DEEPLY, operation)  # noqa: TRY301

            grouped_field_set, new_defer_usages, _forbidden = collected_fields

            result = self.execute_collected_root_fields(
                root_type,
                root_value,
                grouped_field_set,
                operation_type == OperationType.MUTATION
                if serially is None
                else serially,
                new_defer_usages,
            )

            if self.is_awaitable(result):

                async def await_result() -> (
                    ExecutionResult | ExperimentalIncrementalExecutionResults
                ):
                    try:
                        data = await result
                    except GraphQLError as error:
                        self.add_error(error, None)
                        return self.build_response(None)
                    except (Exception, CancelledError):
                        # cancel incremental work started early and close the
                        # stream sources before re-raising, e.g. the abort reason
                        await self.finish_incremental_work()
                        raise
                    return self.build_response(data)

                awaitable_result = await_result()
                if abort_signal is None:
                    return awaitable_result
                if self.tracked_awaitables is not None:
                    self.tracked_awaitables.append(awaitable_result)
                return self.with_aborted_execution_error(awaitable_result)

            data = cast("dict[str, Any]", result)

        except GraphQLError as error:
            self.add_error(error, None)
            return self.finish(self.build_response(None))

        return self.finish(self.build_response(data))

    def execute_collected_root_fields(
        self,
        root_type: GraphQLObjectType,
        root_value: Any,
        grouped_field_set: GroupedFieldSet,
        serially: bool,
        new_defer_usages: Sequence[DeferUsage],
    ) -> AwaitableOrValue[dict[str, Any]]:
        """Execute the collected root fields, ignoring incremental delivery.

        :meta private:
        """
        return self.execute_root_grouped_field_set(
            root_type,
            root_value,
            grouped_field_set,
            serially,
            None,
        )

    def execute_root_grouped_field_set(
        self,
        root_type: GraphQLObjectType,
        root_value: Any,
        grouped_field_set: GroupedFieldSet,
        serially: bool,
        position_context: TContext | None,
    ) -> AwaitableOrValue[dict[str, Any]]:
        """Execute the root grouped field set.

        :meta private:
        """
        return (self.execute_fields_serially if serially else self.execute_fields)(
            root_type,
            root_value,
            None,
            grouped_field_set,
            position_context,
        )

    def build_response(
        self, data: dict[str, Any] | None
    ) -> ExecutionResult | ExperimentalIncrementalExecutionResults:
        """Build the response for the given completed data.

        Given completed execution data, build the ``(data, errors)`` response
        defined by the "Response" section of the GraphQL specification.

        :meta private:
        """
        self.end_execution()
        self.run_async_work_finished_hook()
        errors = self.collected_errors.errors
        return ExecutionResult(data, errors or None)

    def execute_fields_serially(
        self,
        parent_type: GraphQLObjectType,
        source_value: Any,
        path: Path | None,
        grouped_field_set: GroupedFieldSet,
        position_context: TContext | None,
    ) -> AwaitableOrValue[dict[str, Any]]:
        """Execute the given fields serially.

        Implements the "Executing selection sets" section of the spec
        for fields that must be executed serially.

        :meta private:
        """
        is_awaitable = self.is_awaitable

        def reducer(
            results: dict[str, Any],
            field_item: tuple[str, FieldDetailsList],
        ) -> AwaitableOrValue[dict[str, Any]]:
            response_name, field_details_list = field_item
            field_path = Path(path, response_name, parent_type.name)
            if self.is_aborted():
                self.skip_field(parent_type, field_details_list, field_path, results)
                return results
            result = self.execute_field(
                parent_type,
                source_value,
                field_details_list,
                field_path,
                position_context,
            )
            if result is Undefined:
                return results
            if is_awaitable(result):

                async def set_result() -> dict[str, Any]:
                    results[response_name] = await result
                    return results

                return set_result()

            results[response_name] = result
            return results

        create_result_map = self.create_result_map
        initial_results = {} if create_result_map is None else create_result_map()
        return async_reduce(
            reducer, grouped_field_set.items(), initial_results, is_awaitable
        )

    def execute_fields(
        self,
        parent_type: GraphQLObjectType,
        source_value: Any,
        path: Path | None,
        grouped_field_set: GroupedFieldSet,
        position_context: TContext | None,
    ) -> AwaitableOrValue[dict[str, Any]]:
        """Execute the given fields concurrently.

        Implements the "Executing selection sets" section of the spec
        for fields that may be executed in parallel.

        :meta private:
        """
        create_result_map = self.create_result_map
        results = {} if create_result_map is None else create_result_map()
        is_awaitable = self.is_awaitable
        abort_signal = self.abort_signal
        awaitable_fields: list[str] = []
        append_awaitable = awaitable_fields.append
        try:
            for response_name, field_details_list in grouped_field_set.items():
                field_path = Path(path, response_name, parent_type.name)
                if abort_signal is not None and abort_signal.aborted:
                    self.skip_field(
                        parent_type, field_details_list, field_path, results
                    )
                    continue
                result = self.execute_field(
                    parent_type,
                    source_value,
                    field_details_list,
                    field_path,
                    position_context,
                )
                if result is not Undefined:
                    results[response_name] = result
                    if is_awaitable(result):
                        append_awaitable(response_name)
        except Exception:
            if awaitable_fields:
                # Ensure that awaitables created by other fields are settled,
                # as they may also fail.
                self.settle_in_background(
                    [results[field] for field in awaitable_fields], cancellable=True
                )
            raise

        # If there are no coroutines, we can just return the object.
        if not awaitable_fields:
            return results

        # Otherwise, results is a map from field name to the result of resolving that
        # field, which is possibly a coroutine object. Return a coroutine object that
        # will yield this same map, but with any coroutines awaited in parallel and
        # replaced with the values they yielded.
        async def get_results() -> dict[str, Any]:
            if len(awaitable_fields) == 1:
                # If there is only one field, avoid the overhead of parallelization.
                field = awaitable_fields[0]
                results[field] = await results[field]
            else:
                awaited_results = await gather_with_cancel(
                    *(results[field] for field in awaitable_fields)
                )
                results.update(zip(awaitable_fields, awaited_results, strict=True))

            return results

        return get_results()

    def skip_field(
        self,
        parent_type: GraphQLObjectType,
        field_details_list: FieldDetailsList,
        path: Path,
        results: dict[str, Any],
    ) -> None:
        """Skip a field because the execution has been aborted.

        :meta private:
        """
        field_name = field_details_list[0].node.name.value
        field_def = self.schema.get_field(parent_type, field_name)
        if field_def:
            self.handle_field_error(
                ExecutionEndedError(), field_def.type, field_details_list, path
            )
            results[cast("str", path.key)] = None

    def execute_field(
        self,
        parent_type: GraphQLObjectType,
        source: Any,
        field_details_list: FieldDetailsList,
        path: Path,
        position_context: TContext | None,
    ) -> AwaitableOrValue[Any] | UndefinedType:
        """Resolve the field on the given source object.

        Implements the "Executing fields" section of the spec.

        In particular, this method figures out the value that the field returns by
        calling its resolve function, then calls complete_value to await coroutine
        objects, coercing scalars, or execute the sub-selection-set for objects.

        :meta private:
        """
        first_field_details = field_details_list[0]
        first_field_node = first_field_details.node
        field_name = first_field_node.name.value
        field_def = self.schema.get_field(parent_type, field_name)
        if not field_def:
            return Undefined

        return_type = field_def.type
        resolve_fn = field_def.resolve or self.field_resolver

        if self.middleware_manager:
            resolve_fn = self.middleware_manager.get_field_resolver(resolve_fn)

        if len(field_details_list) == 1:
            field_nodes = [first_field_node]
        elif len(field_details_list) <= MAX_ERROR_NODES:
            field_nodes = to_nodes(field_details_list)
        else:
            # Do not collect many nodes again for every item of a list. The items share
            # the list of nodes in this case.
            nodes_cache = self._shared_state.field_nodes
            field_nodes = nodes_cache.get(field_details_list) or to_nodes(
                field_details_list
            )
            nodes_cache[field_details_list] = field_nodes

        info = self.build_resolve_info(field_def, field_nodes, parent_type, path)

        # Get the resolve function, regardless of if its result is normal or abrupt
        # (error).
        try:
            # TODO: Document that resolvers should treat arguments and all nested
            # values, including custom scalar values, as read-only because field
            # argument coercion may be memoized in the future.
            args = (
                get_argument_values(
                    field_def,
                    first_field_node,
                    self.variable_values,
                    first_field_details.fragment_variable_values,
                    self.hide_suggestions,
                    self._shared_state.suggestion_budget,
                )
                if field_def.args or first_field_node.arguments
                else {}
            )

            # Note that contrary to the JavaScript implementation, we pass the context
            # value as part of the resolve info.
            result = resolve_fn(source, info, **args)

            if self.is_awaitable(result):
                return self.complete_awaitable_value(
                    return_type,
                    field_details_list,
                    info,
                    path,
                    result,
                    position_context,
                )

            completed = self.complete_value(
                return_type,
                field_details_list,
                info,
                path,
                result,
                position_context,
            )
            if self.is_awaitable(completed):

                async def await_completed(
                    executor: Executor,
                    completed: Awaitable[Any],
                    return_type: GraphQLOutputType,
                    field_details_list: FieldDetailsList,
                    path: Path,
                ) -> Any:
                    try:
                        return await completed
                    except Exception as raw_error:
                        executor.handle_field_error(
                            raw_error,
                            return_type,
                            field_details_list,
                            path,
                        )
                        return None

                return await_completed(
                    self, completed, return_type, field_details_list, path
                )

        except Exception as raw_error:
            self.handle_field_error(
                raw_error,
                return_type,
                field_details_list,
                path,
            )
            return None

        return completed

    def build_resolve_info(
        self,
        field_def: GraphQLField,
        field_nodes: list[FieldNode],
        parent_type: GraphQLObjectType,
        path: Path,
    ) -> GraphQLResolveInfo:
        """Build the GraphQLResolveInfo object.

        :meta private:
        """
        # The resolve function's second argument is a collection of information about
        # the current execution state.
        return GraphQLResolveInfo(
            field_nodes[0].name.value,
            field_nodes,
            field_def.type,
            parent_type,
            path,
            self.schema,
            self.fragment_definitions,
            self.root_value,
            self.operation,
            self.variable_values,
            self.context_value,
            self.is_awaitable,
            self.abort_signal,
            self.async_helpers,
        )

    def handle_field_error(
        self,
        raw_error: Exception,
        return_type: GraphQLOutputType,
        field_details_list: FieldDetailsList,
        path: Path,
    ) -> None:
        """Handle error properly according to the field type.

        :meta private:
        """
        error = located_error(
            raw_error, to_error_nodes(field_details_list), path.as_list()
        )

        # If the field type is non-nullable, then it is resolved without any protection
        # from errors, however it still properly locates the error.
        if self.error_propagation and is_non_null_type(return_type):
            raise error

        # Otherwise, error protection is applied, logging the error and resolving a
        # null value for this field if one is encountered.
        self.add_error(error, path, return_type)

    def complete_value(
        self,
        return_type: GraphQLOutputType,
        field_details_list: FieldDetailsList,
        info: GraphQLResolveInfo,
        path: Path,
        result: Any,
        position_context: TContext | None,
    ) -> AwaitableOrValue[Any]:
        """Complete a value.

        Implements the instructions for completeValue as defined in the
        "Value Completion" section of the spec.

        If the field type is Non-Null, then this recursively completes the value
        for the inner type. It throws a field error if that completion returns null,
        as per the "Nullability" section of the spec.

        If the field type is a List, then this recursively completes the value
        for the inner type on each item in the list.

        If the field type is a Scalar or Enum, ensures the completed value is a legal
        value of the type by calling the ``coerce_output_value`` method of GraphQL type
        definition.

        If the field is an abstract type, determine the runtime type of the value and
        then complete based on that type.

        Otherwise, the field type expects a sub-selection set, and will complete the
        value by executing all sub-selections.

        :meta private:
        """
        # If result is an Exception, throw a located error.
        if isinstance(result, Exception):
            raise result

        # Most types are checked directly and not with the type predicates here, because
        # this code runs for every value and the additional calls would be noticeable.

        # If field type is NonNull, complete for inner type, and throw field error if
        # result is null.
        if isinstance(return_type, GraphQLNonNull):
            completed = self.complete_value(
                return_type.of_type,
                field_details_list,
                info,
                path,
                result,
                position_context,
            )
            if completed is None:
                msg = (
                    "Cannot return null for non-nullable field"
                    f" {info.parent_type}.{info.field_name}."
                )
                raise TypeError(msg)
            return completed

        # If result value is null or undefined then return null.
        if result is None or result is Undefined:
            return None

        # If field type is List, complete each item in the list with inner type
        if isinstance(return_type, GraphQLList):
            return self.complete_list_value(
                return_type,
                field_details_list,
                info,
                path,
                result,
                position_context,
            )

        # If field type is a leaf type, Scalar or Enum, coerce to a valid value,
        # returning null if coercion is not possible.
        if isinstance(return_type, (GraphQLScalarType, GraphQLEnumType)):
            return self.complete_leaf_value(return_type, result)

        # If field type is an abstract type, Interface or Union, determine the runtime
        # Object type and complete for that type.
        if is_abstract_type(return_type):
            return self.complete_abstract_value(
                return_type,
                field_details_list,
                info,
                path,
                result,
                position_context,
            )

        # If field type is Object, execute and complete all sub-selections.
        if is_object_type(return_type):
            return self.complete_object_value(
                return_type,
                field_details_list,
                info,
                path,
                result,
                position_context,
            )

        # Not reachable. All possible output types have been considered.
        msg = (
            "Cannot complete value of unexpected output type:"
            f" '{inspect(return_type)}'."
        )  # pragma: no cover
        raise TypeError(msg)  # pragma: no cover

    async def with_abort_signal(
        self,
        awaitable: Awaitable[T],
        on_discard: Callable[[T], Any] | None = None,
        discard_type: GraphQLOutputType | None = None,
    ) -> T:
        """Await a value, but cancel immediately if the abort signal is triggered.

        This wraps awaitables returned by resolvers (and awaitable list items) so
        that a triggered abort signal interrupts execution *immediately* instead of
        only at the next field boundary. Without this, a hanging asynchronous
        resolver would prevent the operation from ever being cancelled.

        If the abort signal fires before the awaitable settles, the underlying
        awaitable is cancelled and the abort reason is raised (an exception reason
        is raised as is, any other value is reported as an unexpected error value).
        If the awaitable still produces a value, e.g. because it settled in the same
        tick or ignored the cancellation, this value is passed to ``on_discard``,
        or discarded following the given ``discard_type``.

        If the abort signal has already fired, the awaitable is not awaited any more,
        but also not cancelled, since it may be used by somebody else.

        :meta private:
        """
        abort_signal = self.abort_signal
        if abort_signal is None:
            return await awaitable
        if abort_signal.aborted:
            if is_unstarted_coroutine(awaitable):
                awaitable.close()
            else:
                task = ensure_future(awaitable)
                self.discard_when_done(task, on_discard, discard_type)
                self.settle_in_background([task])
            raise self.abort_error()
        task = ensure_future(awaitable)
        abort = ensure_future(abort_signal.wait())
        try:
            await wait({task, abort}, return_when=FIRST_COMPLETED)
        except CancelledError:
            await self.cancel_and_discard(task, on_discard, discard_type)
            raise
        finally:
            if not abort.done():
                abort.cancel()
        if not abort_signal.aborted:
            return task.result()
        # The abort signal fired (possibly in the same tick the task settled);
        # discard any task result and reject with the abort reason.
        await self.cancel_and_discard(task, on_discard, discard_type)
        raise self.abort_error()

    def discard_when_done(
        self,
        task: Future[T],
        on_discard: Callable[[T], Any] | None,
        discard_type: GraphQLOutputType | None,
    ) -> None:
        """Discard the value of a task as soon as it produces one.

        :meta private:
        """

        def discard(task: Future[T]) -> None:
            if task.cancelled() or task.exception() is not None:
                return
            if on_discard is not None:
                on_discard(task.result())
            elif discard_type is not None:
                self.discard_value(discard_type, task.result())

        if task.done():
            discard(task)
        else:
            task.add_done_callback(discard)

    async def cancel_and_discard(
        self,
        task: Future[T],
        on_discard: Callable[[T], Any] | None,
        discard_type: GraphQLOutputType | None,
    ) -> None:
        """Cancel a task and discard the value if it still produces one.

        :meta private:
        """
        task.cancel()
        # This uses a callback, since the value would be lost here if we were cancelled
        # when the task has just finished.
        self.discard_when_done(task, on_discard, discard_type)
        if task.done():
            return
        # If we were cancelled again, this would interrupt the cleanup of the task.
        await finish_cleanup(settle_all([task]))

    def abort_error(self) -> Exception:
        """Return the exception to raise when execution has been aborted.

        An abort reason that is itself an exception is raised as is; any other value
        is reported as an unexpected error value.

        :meta private:
        """
        abort_signal = self.abort_signal
        reason = abort_signal.reason  # type: ignore[union-attr]
        if isinstance(reason, Exception):
            # Restore the traceback the reason had when the signal was aborted,
            # since raising the same reason again and again would extend it.
            return reason.with_traceback(
                getattr(abort_signal, "_reason_traceback", reason.__traceback__)
            )
        msg = f"Unexpected error value: {inspect(reason)}"
        return TypeError(msg)

    async def with_aborted_execution_error(self, awaitable: Awaitable[T]) -> T:
        """Await a result, but raise an aborted execution error when aborted.

        Unlike ``with_abort_signal()``, the awaited work is not cancelled as a
        whole when the abort signal is triggered: only its in-flight resolvers are
        cancelled individually, so that it still settles into a partial result,
        which is exposed via the raised aborted execution error.

        :meta private:
        """
        abort_signal = self.abort_signal
        task = ensure_future(awaitable)
        if not abort_signal.aborted:  # type: ignore[union-attr]
            abort = ensure_future(abort_signal.wait())  # type: ignore[union-attr]
            try:
                await wait({task, abort}, return_when=FIRST_COMPLETED)
            except CancelledError:
                task.cancel()
                with suppress(BaseException):
                    await self.discard_result(task)
                raise
            finally:
                if not abort.done():
                    abort.cancel()
            if not abort_signal.aborted:  # type: ignore[union-attr]
                return task.result()
        # The abort signal fired (possibly in the same tick the task settled);
        # let the partial result settle in the background and expose it on the
        # aborted execution error that the operation is rejected with.
        # If it is not yet available, an incremental result will finish by itself.
        self.settle_in_background([self.discard_result(task) if task.done() else task])
        raise self.create_aborted_execution_error(task)

    async def discard_result(self, task: Future[Any]) -> None:
        """Wait for a result that will not be returned to the caller.

        If this is an incremental result, nobody else would finish its execution.

        :meta private:
        """
        result = await task
        if isinstance(result, ExperimentalIncrementalExecutionResults):
            await result.subsequent_results.aclose()

    def finish(self, result: T) -> T:
        """Check that execution has not been aborted before returning its result.

        If the operation has been aborted during otherwise synchronous execution,
        raise an aborted execution error exposing the already completed result.

        :meta private:
        """
        abort_signal = self.abort_signal
        if abort_signal is not None and abort_signal.aborted:
            raise self.create_aborted_execution_error(result)
        return result

    def create_aborted_execution_error(
        self, result: AwaitableOrValue[Any]
    ) -> AbortedGraphQLExecutionError:
        """Create an aborted execution error exposing the given result.

        :meta private:
        """
        reason = self.abort_signal.reason  # type: ignore[union-attr]
        return AbortedGraphQLExecutionError(reason, result)

    def abort(self, reason: BaseException | None = None) -> AwaitableOrValue[None]:
        """Abort the pending work of this executor.

        The base executor produces no incremental work, so this only closes the
        async lists that are still being completed.

        :meta private:
        """
        self.collected_errors.aborted = True
        self.end_execution()
        return None

    def is_aborted(self) -> bool:
        """Check whether this execution has been aborted or has already ended.

        :meta private:
        """
        abort_signal = self.abort_signal
        return self.collected_errors.ended or (
            abort_signal is not None and abort_signal.aborted
        )

    def is_path_aborted(self, path: Path) -> bool:
        """Check whether the value at the given position is not needed any more.

        This is the case when the execution has been aborted or has already ended, or
        when the position or one of its ancestors has been nulled.

        :meta private:
        """
        collected_errors = self.collected_errors
        return collected_errors.ended or collected_errors.has_nulled_position(path)

    def end_execution(self) -> None:
        """Mark the execution as ended and close all lists still being completed.

        These can only be lists that have been discarded. Other values that are still
        delivered from now on will be discarded as well.

        :meta private:
        """
        self.collected_errors.ended = True
        self.close_pending_lists(None, ExecutionEndedError())

    def add_error(
        self,
        error: GraphQLError,
        path: Path | None,
        return_type: GraphQLOutputType | None = None,
    ) -> None:
        """Record an error nulling the given position and cancel the work below it.

        :meta private:
        """
        self.collected_errors.add(error, path)
        if return_type is None or not is_leaf_type(get_nullable_type(return_type)):
            self.cancel_work_at(path, error)

    def cancel_work_at(self, path: Path | None, error: GraphQLError) -> None:
        """Cancel the work at or below the given position, which has been nulled.

        :meta private:
        """
        self.close_pending_lists(path, error)

    def close_pending_lists(self, path: Path | None, error: BaseException) -> None:
        """Close all lists still being completed at or below the given position.

        :meta private:
        """
        pending_lists = self.pending_lists
        if pending_lists is not None:
            pending_lists.for_each_at(path, lambda pending: pending.stop(error))

    def track_awaitables(self) -> None:
        """Track the awaitables found during execution.

        An execution that must be synchronous can thus discard them when it fails.

        :meta private:
        """
        is_awaitable = self.is_awaitable
        awaitables = self.tracked_awaitables = []

        def track_awaitable(value: Any) -> TypeGuard[Awaitable]:
            if not is_awaitable(value):
                return False
            awaitables.append(value)
            return True

        self.is_awaitable = track_awaitable

    def discard_tracked_awaitables(self) -> None:
        """Discard all tracked awaitables that have not been awaited.

        Coroutines hold the coroutines they are waiting for, but these are not closed
        together with them, which would cause "was never awaited" warnings.

        :meta private:
        """
        for awaitable in self.tracked_awaitables or ():
            discard_awaitable(awaitable)

    def track_incremental_future(self, future: Future[Any]) -> None:
        """Register a pending future belonging to incremental work.

        The registered futures can be cancelled via
        ``cancel_incremental_work()`` when the incremental execution is
        stopped before they have settled.

        :meta private:
        """
        futures = self.pending_incremental_futures
        futures.add(future)
        future.add_done_callback(futures.discard)

    def cancel_incremental_work(
        self, reason: BaseException | None = None
    ) -> Coroutine[Any, Any, None] | None:
        """Cancel all pending incremental work and close the stream sources.

        Aborts the incremental work produced by this executor, which cancels
        the still pending incremental execution tasks and triggers the early
        return of the stream sources. Returns a coroutine that cancels any remaining
        pending incremental futures and waits until all cancellation has settled,
        or None if there is nothing to be awaited.

        :meta private:
        """
        abort_result = self.abort(reason)
        discarded_tasks = self._shared_state.discarded_tasks
        cleanups = self._shared_state.cleanups
        pending_futures = self.pending_incremental_futures
        if abort_result is None and not (
            discarded_tasks or cleanups or pending_futures
        ):
            return None

        async def settle() -> None:
            if default_is_awaitable(abort_result):
                await abort_result
            futures = [*discarded_tasks]
            for future in futures:
                cancel_aborted(future)
            for future in pending_futures:
                cancel_task(future)
                futures.append(future)
            await settle_all(futures)
            while cleanups:
                await wait(list(cleanups))

        return settle()

    async def finish_incremental_work(self) -> None:
        """Cancel all pending incremental work and signal that it has finished.

        The work is aborted immediately. The cleanup is run in its own task and goes on
        when waiting for it is cancelled.

        :meta private:
        """
        cancelled = self.cancel_incremental_work()

        async def finish() -> None:
            if cancelled is not None:
                await cancelled
            self.run_async_work_finished_hook()

        await shield(run_cleanup(finish()))

    def settle_in_background(
        self, awaitables: list[Awaitable[Any]], cancellable: bool = False
    ) -> Future[Any] | None:
        """Settle the given pending awaitables in the background.

        A bubbling synchronous error must not wait for pending sibling awaitables,
        but they must still be settled so that their errors can be observed before
        they would be orphaned (the Python analog of silencing JS unhandled
        rejections). Without a running event loop the awaitables can never run;
        pending coroutines are then closed instead to dispose of them.

        If the awaitables are cancellable, the coroutines among them are cancelled
        when the incremental execution is stopped before they have settled.

        Returns a future for the outcome if there is a running event loop.

        :meta private:
        """
        try:
            get_running_loop()
        except RuntimeError:  # no running event loop
            for awaitable in awaitables:
                if iscoroutine(awaitable):  # pragma: no branch
                    awaitable.close()
            return None
        futures = ensure_futures(awaitables)
        if cancellable:
            # do not cancel futures that may also be used by somebody else
            other_futures = {id(awaitable) for awaitable in awaitables}
            self.add_discarded_tasks(
                [task for task in futures if id(task) not in other_futures]
            )
        future = gather(*futures, return_exceptions=True)
        background_futures = self.background_futures
        background_futures.add(future)
        future.add_done_callback(background_futures.discard)
        return future

    def clean_up_in_background(self, *cleanups: Awaitable[Any]) -> None:
        """Run cleanups in the background.

        In contrast to other things that are settled in the background, this is waited
        for when the incremental execution is stopped.

        :meta private:
        """
        future = self.settle_in_background(list(cleanups))
        if future is not None:  # pragma: no branch
            pending_cleanups = self._shared_state.cleanups
            pending_cleanups.add(future)
            future.add_done_callback(pending_cleanups.discard)

    def add_discarded_tasks(self, tasks: list[Future[Any]]) -> None:
        """Remember tasks to be cancelled when the incremental execution is stopped.

        :meta private:
        """
        discarded_tasks = self._shared_state.discarded_tasks
        for task in tasks:
            discarded_tasks.add(task)
            task.add_done_callback(discarded_tasks.discard)

    def discard_value(self, type_: GraphQLOutputType, value: Any) -> None:
        """Discard a value of the given type that will not be completed.

        Asynchronous list sources are closed without being pulled from, and
        awaitables held by the value are settled in the background, following its
        declared type, so that their errors can be observed before they would
        otherwise be orphaned. If the execution has been aborted, coroutines held by
        the value are closed instead of being started.

        :meta private:
        """
        awaitables: list[Awaitable[Any]] = []
        collect_discarded_value(value, type_, self, awaitables)
        if awaitables:
            self.settle_in_background(awaitables)

    def is_discarded_awaitable(self, value: Any) -> TypeGuard[Awaitable]:
        """Check whether a discarded value is an awaitable that needs to be settled.

        If the execution has been aborted, coroutines that have not been started are
        closed and do not need to be settled. Futures and tasks are never cancelled,
        since they may also be used by somebody else.

        :meta private:
        """
        if not self.is_awaitable(value):
            return False
        if not is_unstarted_coroutine(value):
            return True
        abort_signal = self.abort_signal
        aborted = self.collected_errors.aborted or (
            abort_signal is not None and abort_signal.aborted
        )
        if aborted:
            value.close()
        return not aborted

    def track_async_work(self, values: Sequence[Any]) -> None:
        """Track possibly awaitable values as pending asynchronous work.

        Awaitables among the given values are settled in the background, so that
        they are still settled and their errors observed when they would otherwise
        be abandoned. Non-awaitable values are ignored.

        :meta private:
        """
        is_awaitable = self.is_awaitable
        awaitables: list[Awaitable[Any]] = [
            value for value in values if is_awaitable(value)
        ]
        if awaitables:
            self.settle_in_background(awaitables)

    def gather_async_work(
        self, values: Sequence[Awaitable[Any]]
    ) -> Awaitable[list[Any]]:
        """Concurrently await the given values as one unit of asynchronous work.

        This allows resolvers to await multiple concurrent operations together.
        When one of the values fails, the others are cancelled and settled before
        the error is propagated, so that no asynchronous work is orphaned.

        :meta private:
        """
        return gather_with_cancel(*values)

    def run_hook_safely(self, hook: Callable[[T], Any], info: T) -> None:
        """Run the given execution hook, ignoring its errors.

        The hook's return value is discarded, but if it is awaitable, it is still
        settled in the background, so that its errors are observed.

        :meta private:
        """
        with suppress_exceptions:
            result = hook(info)
            if self.is_awaitable(result):
                self.settle_in_background([result])

    def run_async_work_finished_hook(self) -> None:
        """Run the hook signaling that all asynchronous work has finished.

        If an ``async_work_finished`` execution hook is provided, run it as soon as
        all tracked pending asynchronous work has been settled - synchronously when
        there is no pending asynchronous work, which allows synchronous execution
        paths to remain synchronous. Errors raised by the hook are ignored.

        :meta private:
        """
        hooks = self.hooks
        hook = hooks.async_work_finished if hooks is not None else None
        if hook is None:
            return
        info = AsyncWorkFinishedInfo(self)
        background_futures = self.background_futures
        if not background_futures:
            self.run_hook_safely(hook, info)
            return

        async def wait_and_run_hook() -> None:
            while background_futures:
                await wait(list(background_futures))
            self.run_hook_safely(hook, info)

        # keep a reference to the task so that it is not garbage collected
        self.async_work_finished_hook_task = ensure_future(wait_and_run_hook())

    def cancellable_iterable(
        self,
        iterable: AsyncIterable[T],
        item_type: GraphQLOutputType | None = None,
    ) -> AsyncIterable[T]:
        """Wrap an async iterable so pending iteration is cancelled on abort.

        When the abort signal is triggered, any pending ``__anext__`` call returns
        immediately by raising the abort reason. This mirrors the JavaScript
        ``cancellableIterable``; GraphQL-core needs no ``AbortSignalListener``
        class since ``with_abort_signal()`` already provides the cancellation
        mechanism. An item that is still yielded after the abort is discarded
        following the given ``item_type``.

        :meta private:
        """
        if self.abort_signal is None:
            return iterable
        abort_signal = self.abort_signal
        with_abort_signal = self.with_abort_signal
        iterator = iterable.__aiter__()

        async def raise_abort_error() -> T:
            raise self.abort_error()

        class CancellableAsyncIterator:
            def __aiter__(self) -> AsyncIterator[T]:
                return self

            def __anext__(self) -> Awaitable[T]:
                if abort_signal.aborted:
                    return raise_abort_error()  # do not start another pull
                return with_abort_signal(iterator.__anext__(), None, item_type)

            async def aclose(self) -> None:
                aclose = getattr(iterator, "aclose", None)
                if aclose is not None:
                    await aclose()

        return CancellableAsyncIterator()

    async def complete_awaitable_value(
        self,
        return_type: GraphQLOutputType,
        field_details_list: FieldDetailsList,
        info: GraphQLResolveInfo,
        path: Path,
        result: Any,
        position_context: TContext | None,
    ) -> Any:
        """Complete an awaitable value.

        :meta private:
        """
        try:
            if self.collected_errors.aborted:
                self.discard_value(return_type, result)
                raise ExecutionEndedError  # noqa: TRY301
            resolved = await self.with_abort_signal(result, None, return_type)
            if self.is_path_aborted(path):
                self.discard_value(return_type, resolved)
                raise ExecutionEndedError  # noqa: TRY301
            completed = self.complete_value(
                return_type,
                field_details_list,
                info,
                path,
                resolved,
                position_context,
            )
            if self.is_awaitable(completed):
                completed = await completed
        except Exception as raw_error:
            self.handle_field_error(raw_error, return_type, field_details_list, path)
            completed = None
        return completed

    def get_stream_usage(
        self, field_details_list: FieldDetailsList, path: Path
    ) -> StreamUsage | None:
        """Get stream usage.

        Returns an object containing info for streaming if a field should be
        streamed based on the experimental flag, stream directive present and
        not disabled by the "if" argument.

        :meta private:
        """
        # do not stream inner lists of multidimensional lists
        if isinstance(path.key, int):
            return None

        # fields without directives cannot be streamed
        if not field_details_list[0].node.directives:
            return None

        stream_usages = self._shared_state.stream_usages
        stream_usage = stream_usages.get(field_details_list, Undefined)
        if stream_usage is Undefined:
            stream_usage = self.read_stream_usage(field_details_list)
            stream_usages[field_details_list] = stream_usage
        return stream_usage

    def read_stream_usage(
        self, field_details_list: FieldDetailsList
    ) -> StreamUsage | None:
        """Read the stream usage from the directives of the given field.

        :meta private:
        """
        # Validation rejects overlapping fields with @stream, so we only need to check
        # the first field node for the directive.
        stream = get_directive_values(
            GraphQLStreamDirective,
            field_details_list[0].node,
            self.variable_values,
            field_details_list[0].fragment_variable_values,
        )

        if not stream or stream.get("if") is False:
            return None

        initial_count = stream.get("initialCount")
        if initial_count is None or initial_count < 0:
            msg = "initialCount must be a positive integer"
            raise ValueError(msg)

        if self.operation.operation == OperationType.SUBSCRIPTION:
            msg = (
                "`@stream` directive not supported on subscription operations."
                " Disable `@stream` by setting the `if` argument to `false`."
            )
            raise TypeError(msg)

        streamed_field_details_list: FieldDetailsList = [
            FieldDetails(
                field_details.node, None, field_details.fragment_variable_values
            )
            for field_details in field_details_list
        ]

        return StreamUsage(
            stream.get("label"), stream["initialCount"], streamed_field_details_list
        )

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
        """Handle streaming of the remaining list items, if supported.

        The base executor does not support streaming, so this is a no-op
        returning False, which means that the list is completed normally.

        :meta private:
        """
        return False

    async def complete_async_iterator_value(
        self,
        item_type: GraphQLOutputType,
        field_details_list: FieldDetailsList,
        info: GraphQLResolveInfo,
        path: Path,
        async_iterator: AsyncIterator[Any],
        position_context: TContext | None,
        pending_list: PendingList,
    ) -> list[Any]:
        """Complete an async iterator.

        Complete an async iterator value by completing the result and calling
        recursively until all the results are completed.

        :meta private:
        """
        if pending_list.error is not None:  # stopped before the first step
            raise pending_list.error
        task = pending_list.task = cast("Task[Any]", current_task())
        allow_cancelling_again(task)
        # Tasks can count their cancellation requests since Python 3.11. A source can
        # increase this number by using timeouts that cancel the task.
        cancelling: Callable[[], int] = getattr(task, "cancelling", int)
        is_awaitable = self.is_awaitable
        complete_list_item_value = self.complete_list_item_value
        complete_awaitable_list_item_value = self.complete_awaitable_list_item_value
        completed_results: list[Any] = []
        append_completed = completed_results.append
        awaitable_indices: list[int] = []
        append_awaitable = awaitable_indices.append
        hooks = self.hooks
        try:
            early_return = async_iterator.aclose  # type: ignore[attr-defined]
        except AttributeError:
            early_return = None
        index = 0
        try:
            stream_usage = self.get_stream_usage(field_details_list, path)
            while True:
                if (
                    stream_usage
                    and index == stream_usage.initial_count
                    and self.handle_stream(
                        index,
                        path,
                        async_iterator,
                        True,
                        stream_usage,
                        info,
                        item_type,
                    )
                ):
                    early_return = None  # the stream owns the iterator now
                    break

                item_path = Path(path, index, None)
                cancelled_before = cancelling()
                try:
                    item = await anext(async_iterator)
                except StopAsyncIteration:
                    early_return = None  # exhausted
                    break
                except Exception as raw_error:
                    raise located_error(
                        raw_error, to_error_nodes(field_details_list), path.as_list()
                    ) from raw_error

                if pending_list.error is not None:
                    # the source has yielded although the pull has been cancelled
                    self.discard_value(item_type, item)
                    raise pending_list.error  # noqa: TRY301

                if hooks is not None:
                    item = self.observe_list_item(item, item_type, item_path, info)

                item_task: Future[Any]
                if is_awaitable(item):
                    item_task = ensure_future(
                        complete_awaitable_list_item_value(
                            item,
                            item_type,
                            field_details_list,
                            info,
                            item_path,
                            position_context,
                        )
                    )
                    append_completed(item_task)

                elif complete_list_item_value(
                    item,
                    completed_results,
                    item_type,
                    field_details_list,
                    info,
                    item_path,
                    position_context,
                ):
                    item_task = ensure_future(completed_results[index])
                    completed_results[index] = item_task

                else:
                    index += 1
                    continue

                append_awaitable(index)
                index += 1
                if item_task.done():
                    item_task.result()  # completed eagerly, raise if it failed
                else:
                    pending_list.pending_items += 1
                    item_task.add_done_callback(pending_list.on_item_done)

            if pending_list.error is not None:
                # the source has ended because the pull has been cancelled
                raise pending_list.error  # noqa: TRY301

            if pending_list.pending_items:
                waiter = pending_list.waiter = CancellingFuture(
                    [completed_results[index] for index in awaitable_indices]
                )
                await waiter
                if pending_list.error is not None:
                    raise pending_list.error  # noqa: TRY301
        except (Exception, CancelledError) as raw_error:
            pending_list.finish()
            error: BaseException = raw_error
            interrupted = pending_list.interrupted
            if interrupted:
                # Take back our own cancellation of the task. In Python 3.10, it cannot
                # be told apart from another one that was requested at the same time.
                uncancel = getattr(task, "uncancel", None)
                if uncancel is None or uncancel() <= cancelled_before:
                    error = cast("BaseException", pending_list.error)
                elif not isinstance(raw_error, CancelledError):
                    error = CancelledError()
            elif pending_list.interrupted_later:
                error = cast("BaseException", pending_list.error)
            # protect the cleanup, unless this has already been done
            protected = interrupted or protect_task(task)
            try:
                await self.discard_item_tasks(
                    [completed_results[index] for index in awaitable_indices]
                )
            finally:
                try:
                    if early_return is not None:
                        with suppress_exceptions:
                            await early_return()
                finally:
                    cancelled = protected and unprotect_task(task)
            if cancelled and not isinstance(error, CancelledError):
                raise CancelledError from None
            if error is raw_error:
                raise
        else:
            pending_list.finish()
            for index in awaitable_indices:
                completed_results[index] = completed_results[index].result()
            return completed_results
        # Raised here in order to keep the cause and the context of the error.
        raise error

    async def discard_item_tasks(self, item_tasks: list[Future[Any]]) -> None:
        """Discard the given tasks completing the items of a list that has failed.

        :meta private:
        """
        started: list[Future[Any]] = []
        unstarted: list[Future[Any]] = []
        for task in item_tasks:
            if not task.done():
                if is_unstarted_task(task):
                    # If this was cancelled, the awaitables held by the coroutine
                    # would never be awaited.
                    unstarted.append(task)
                else:
                    cancel_task(task)
                    started.append(task)
        if unstarted:
            self.add_discarded_tasks(unstarted)
            self.settle_in_background(cast("list[Awaitable[Any]]", unstarted))
        if started:
            await settle_all(started)

    def complete_list_value(
        self,
        return_type: GraphQLList[GraphQLOutputType],
        field_details_list: FieldDetailsList,
        info: GraphQLResolveInfo,
        path: Path,
        result: AsyncIterable[Any] | Iterable[Any],
        position_context: TContext | None,
    ) -> AwaitableOrValue[list[Any]]:
        """Complete a list value.

        Complete a list value by completing each item in the list with the inner type.

        :meta private:
        """
        item_type = return_type.of_type

        if self.is_async_iterable(result):
            async_iterator = self.cancellable_iterable(result, item_type).__aiter__()

            pending_list = PendingList(self, path, async_iterator)
            pending_lists = self.pending_lists
            if pending_lists is None:
                pending_lists = self.pending_lists = PendingWork()
            pending_lists.add(path, pending_list)

            return self.complete_async_iterator_value(
                item_type,
                field_details_list,
                info,
                path,
                async_iterator,
                position_context,
                pending_list,
            )

        if not is_iterable(result):
            msg = (
                "Expected Iterable, but did not find one for field"
                f" '{info.parent_type}.{info.field_name}'."
            )
            raise GraphQLError(msg)

        return self.complete_iterable_value(
            item_type,
            field_details_list,
            info,
            path,
            result,
            position_context,
        )

    def complete_iterable_value(
        self,
        item_type: GraphQLOutputType,
        field_details_list: FieldDetailsList,
        info: GraphQLResolveInfo,
        path: Path,
        items: Iterable[Any],
        position_context: TContext | None,
    ) -> AwaitableOrValue[list[Any]]:
        """Complete an iterable value.

        :meta private:
        """
        is_awaitable = self.is_awaitable
        complete_list_item_value = self.complete_list_item_value
        complete_awaitable_list_item_value = self.complete_awaitable_list_item_value
        completed_results: list[Any] = []
        append_completed = completed_results.append
        awaitable_indices: list[int] = []
        append_awaitable = awaitable_indices.append
        try:
            stream_usage = self.get_stream_usage(field_details_list, path)
        except Exception:
            self.discard_value(GraphQLList(item_type), items)
            raise
        iterator = iter(items)
        abort_signal = self.abort_signal
        hooks = self.hooks
        index = 0
        read_failed = False
        try:
            while True:
                if abort_signal is not None and abort_signal.aborted:
                    raise ExecutionEndedError  # noqa: TRY301

                if (
                    stream_usage
                    and index == stream_usage.initial_count
                    and self.handle_stream(
                        index,
                        path,
                        iterator,
                        False,
                        stream_usage,
                        info,
                        item_type,
                        is_materialized(items),
                    )
                ):
                    break

                try:
                    item = next(iterator)
                except StopIteration:
                    break
                except Exception:
                    read_failed = True
                    raise

                if abort_signal is not None and abort_signal.aborted:
                    # the iterator itself has aborted the execution
                    self.discard_value(item_type, item)
                    continue

                # No need to modify the info object containing the path,
                # since from here on it is not ever accessed by resolver functions.
                item_path = path.add_key(index, None)

                if hooks is not None:
                    item = self.observe_list_item(item, item_type, item_path, info)

                if is_awaitable(item):
                    append_completed(
                        complete_awaitable_list_item_value(
                            item,
                            item_type,
                            field_details_list,
                            info,
                            item_path,
                            position_context,
                        )
                    )
                    append_awaitable(index)

                elif complete_list_item_value(
                    item,
                    completed_results,
                    item_type,
                    field_details_list,
                    info,
                    item_path,
                    position_context,
                ):
                    append_awaitable(index)

                index += 1
        except Exception:
            # Settle the awaitable items in the background before they would be
            # orphaned, including those that a collection still holds. An iterator
            # that creates its items on demand is closed instead.
            maybe_awaitables = [completed_results[index] for index in awaitable_indices]
            maybe_awaitables.extend(
                collect_iterator_awaitables(
                    iterator,
                    not read_failed and is_materialized(items),
                    self,
                    item_type,
                )
            )
            if maybe_awaitables:
                self.settle_in_background(maybe_awaitables, cancellable=True)
            raise

        # Return the list directly if every collected item completed synchronously.
        if not awaitable_indices:
            return completed_results

        if self.tracked_awaitables is not None:
            self.tracked_awaitables.extend(
                completed_results[index] for index in awaitable_indices
            )

        async def get_completed_results() -> list[Any]:
            if len(awaitable_indices) == 1:
                # If there is only one index, avoid the overhead of parallelization.
                index = awaitable_indices[0]
                completed_results[index] = await completed_results[index]
            else:
                awaited_results = await gather_with_cancel(
                    *(completed_results[index] for index in awaitable_indices)
                )
                for index, sub_result in zip(
                    awaitable_indices, awaited_results, strict=True
                ):
                    completed_results[index] = sub_result
            return completed_results

        return get_completed_results()

    def observe_list_item(
        self,
        item: Any,
        item_type: GraphQLOutputType,
        item_path: Path,
        info: GraphQLResolveInfo,
    ) -> Any:
        """Run the hook that is called before completing a list item.

        Returns the item to be completed. If the hook fails or aborts the execution, the
        item is discarded and the error is returned instead.

        :meta private:
        """
        try:
            hook = self.hooks.before_complete_list_item  # type: ignore[union-attr]
            if hook is None:
                return item
            result: Any = hook(item_path, info)
            if result is not None and default_is_awaitable(result):
                if is_unstarted_coroutine(result):
                    result.close()
                else:
                    self.settle_in_background([result])
                msg = "The before_complete_list_item hook must complete synchronously."
                raise TypeError(msg)  # noqa: TRY301
            abort_signal = self.abort_signal
            if abort_signal is not None and abort_signal.aborted:
                raise self.abort_error()  # noqa: TRY301
        except BaseException as error:
            self.discard_value(item_type, item)
            if not isinstance(error, Exception):
                raise
            return error
        return item

    def complete_list_item_value(
        self,
        item: Any,
        complete_results: list[Any],
        item_type: GraphQLOutputType,
        field_details_list: FieldDetailsList,
        info: GraphQLResolveInfo,
        item_path: Path,
        position_context: TContext | None,
    ) -> bool:
        """Complete a list item value by adding it to the completed results.

        Returns True if the value is awaitable.

        :meta private:
        """
        is_awaitable = self.is_awaitable

        try:
            completed_item = self.complete_value(
                item_type,
                field_details_list,
                info,
                item_path,
                item,
                position_context,
            )

            if is_awaitable(completed_item):

                async def await_completed() -> Any:
                    try:
                        return await completed_item
                    except Exception as raw_error:
                        self.handle_field_error(
                            raw_error,
                            item_type,
                            field_details_list,
                            item_path,
                        )
                        return None

                complete_results.append(await_completed())
                return True

            complete_results.append(completed_item)

        except Exception as raw_error:
            self.handle_field_error(
                raw_error,
                item_type,
                field_details_list,
                item_path,
            )
            complete_results.append(None)

        return False

    async def complete_awaitable_list_item_value(
        self,
        item: Any,
        item_type: GraphQLOutputType,
        field_details_list: FieldDetailsList,
        info: GraphQLResolveInfo,
        item_path: Path,
        position_context: TContext | None,
    ) -> Any:
        """Complete an awaitable list item value.

        :meta private:
        """
        try:
            if self.collected_errors.aborted:
                self.discard_value(item_type, item)
                raise ExecutionEndedError  # noqa: TRY301
            resolved = await self.with_abort_signal(item, None, item_type)
            if self.is_path_aborted(item_path):
                self.discard_value(item_type, resolved)
                raise ExecutionEndedError  # noqa: TRY301
            completed = self.complete_value(
                item_type,
                field_details_list,
                info,
                item_path,
                resolved,
                position_context,
            )
            if self.is_awaitable(completed):
                completed = await completed
        except Exception as raw_error:
            self.handle_field_error(
                raw_error,
                item_type,
                field_details_list,
                item_path,
            )
            return None
        return completed

    @staticmethod
    def complete_leaf_value(return_type: GraphQLLeafType, result: Any) -> Any:
        """Complete a leaf value.

        Complete a Scalar or Enum by coercing to a valid value, returning null if
        coercion is not possible.

        :meta private:
        """
        coerced = return_type.coerce_output_value(result)
        if coerced is Undefined or coerced is None:
            msg = (
                f"Expected `{inspect(return_type)}.coerce_output_value("
                f"{inspect(result)})` to return non-nullable value, returned:"
                f" {inspect(coerced)}"
            )
            raise TypeError(msg)
        return coerced

    def complete_abstract_value(
        self,
        return_type: GraphQLAbstractType,
        field_details_list: FieldDetailsList,
        info: GraphQLResolveInfo,
        path: Path,
        result: Any,
        position_context: TContext | None,
    ) -> AwaitableOrValue[dict[str, Any]]:
        """Complete an abstract value.

        Complete a value of an abstract type by determining the runtime object type of
        that value, then complete the value for that type.

        :meta private:
        """
        resolve_type_fn = return_type.resolve_type or self.type_resolver
        runtime_type = resolve_type_fn(result, info, return_type)

        if self.is_awaitable(runtime_type):

            async def await_complete_object_value() -> Any:
                if self.collected_errors.aborted:
                    self.discard_value(return_type, runtime_type)
                    raise ExecutionEndedError
                resolved_type = await self.with_abort_signal(runtime_type)  # type: ignore
                if self.is_path_aborted(path):
                    raise ExecutionEndedError
                value = self.complete_object_value(
                    self.ensure_valid_runtime_type(
                        resolved_type,
                        return_type,
                        field_details_list,
                        info,
                        result,
                    ),
                    field_details_list,
                    info,
                    path,
                    result,
                    position_context,
                )
                if self.is_awaitable(value):
                    return await value
                return value  # pragma: no cover

            return await_complete_object_value()
        runtime_type = cast("str | None", runtime_type)

        return self.complete_object_value(
            self.ensure_valid_runtime_type(
                runtime_type, return_type, field_details_list, info, result
            ),
            field_details_list,
            info,
            path,
            result,
            position_context,
        )

    def ensure_valid_runtime_type(
        self,
        runtime_type_name: Any,
        return_type: GraphQLAbstractType,
        field_details_list: FieldDetailsList,
        info: GraphQLResolveInfo,
        result: Any,
    ) -> GraphQLObjectType:
        """Ensure that the given type is valid at runtime.

        :meta private:
        """
        if runtime_type_name is None:
            msg = (
                f"Abstract type '{return_type}' must resolve"
                " to an Object type at runtime"
                f" for field '{info.parent_type}.{info.field_name}'."
                f" Either the '{return_type}' type should provide"
                " a 'resolve_type' function or each possible type should provide"
                " an 'is_type_of' function."
            )
            raise GraphQLError(msg, to_error_nodes(field_details_list))

        if not isinstance(runtime_type_name, str):
            msg = (
                f"Abstract type '{return_type}' must resolve"
                " to an Object type at runtime"
                f" for field '{info.parent_type}.{info.field_name}' with value"
                f" {inspect(result)}, received '{inspect(runtime_type_name)}',"
                " which is not a valid Object type name."
            )
            raise GraphQLError(msg, to_error_nodes(field_details_list))

        runtime_type = self.schema.get_type(runtime_type_name)

        if runtime_type is None:
            msg = (
                f"Abstract type '{return_type}' was resolved to a type"
                f" '{runtime_type_name}' that does not exist inside the schema."
            )
            raise GraphQLError(msg, to_error_nodes(field_details_list))

        if not is_object_type(runtime_type):
            msg = (
                f"Abstract type '{return_type}' was resolved"
                f" to a non-object type '{runtime_type_name}'."
            )
            raise GraphQLError(msg, to_error_nodes(field_details_list))

        if not self.schema.is_sub_type(return_type, runtime_type):
            msg = (
                f"Runtime Object type '{runtime_type}' is not a possible"
                f" type for '{return_type}'."
            )
            raise GraphQLError(msg, to_error_nodes(field_details_list))

        return runtime_type

    def complete_object_value(
        self,
        return_type: GraphQLObjectType,
        field_details_list: FieldDetailsList,
        info: GraphQLResolveInfo,
        path: Path,
        result: Any,
        position_context: TContext | None,
    ) -> AwaitableOrValue[dict[str, Any]]:
        """Complete an Object value by executing all sub-selections.

        :meta private:
        """
        # If there is an `is_type_of()` predicate function, call it with the current
        # result. If `is_type_of()` returns False, then raise an error rather than
        # continuing execution.
        if return_type.is_type_of:
            is_type_of = return_type.is_type_of(result, info)

            if self.is_awaitable(is_type_of):

                async def execute_subfields_async() -> dict[str, Any]:
                    if self.collected_errors.aborted:
                        self.discard_value(return_type, is_type_of)
                        raise ExecutionEndedError
                    is_valid_type = await self.with_abort_signal(is_type_of)
                    if self.is_path_aborted(path):
                        raise ExecutionEndedError
                    if not is_valid_type:
                        raise invalid_return_type_error(
                            return_type, result, field_details_list
                        )
                    sub_fields = self.collect_and_execute_subfields(
                        return_type,
                        field_details_list,
                        path,
                        result,
                        position_context,
                    )
                    if self.is_awaitable(sub_fields):
                        return await sub_fields
                    return cast("dict[str, Any]", sub_fields)  # pragma: no cover

                return execute_subfields_async()

            if not is_type_of:
                raise invalid_return_type_error(return_type, result, field_details_list)

        return self.collect_and_execute_subfields(
            return_type,
            field_details_list,
            path,
            result,
            position_context,
        )

    def collect_and_execute_subfields(
        self,
        return_type: GraphQLObjectType,
        field_details_list: FieldDetailsList,
        path: Path,
        result: Any,
        position_context: TContext | None,
    ) -> AwaitableOrValue[dict[str, Any]]:
        """Collect sub-fields to execute to complete this value.

        :meta private:
        """
        collected_subfields = self.collect_subfields(return_type, field_details_list)
        grouped_field_set, new_defer_usages, _forbidden = collected_subfields

        return self.execute_collected_subfields(
            return_type,
            result,
            path,
            grouped_field_set,
            new_defer_usages,
            field_details_list,
            position_context,
        )

    def execute_collected_subfields(
        self,
        parent_type: GraphQLObjectType,
        source_value: Any,
        path: Path,
        grouped_field_set: GroupedFieldSet,
        new_defer_usages: Sequence[DeferUsage],
        field_details_list: FieldDetailsList,
        position_context: TContext | None,
    ) -> AwaitableOrValue[dict[str, Any]]:
        """Execute the collected subfields, ignoring incremental delivery.

        :meta private:
        """
        return self.execute_fields(
            parent_type,
            source_value,
            path,
            grouped_field_set,
            None,
        )

    def collect_subfields(
        self, return_type: GraphQLObjectType, field_details_list: FieldDetailsList
    ) -> CollectedFields:
        """Collect subfields.

        A memoized function collecting relevant subfields regarding the return type.
        Memoizing ensures the subfields are not repeatedly calculated, which saves
        overhead when resolving lists of values.

        :meta private:
        """
        relevant_sub_fields = self._shared_state.relevant_sub_fields
        # Like GraphQL.js, we memoize on the identity of the field_details_list.
        # Since lists cannot be weakly referenced, we keep the list alive together
        # with the cached value, so that its id cannot be reused during execution.
        key = (return_type, id(field_details_list))
        cached = relevant_sub_fields.get(key)
        if cached is not None:
            collected_fields = cached[1]
            if isinstance(collected_fields, GraphQLError):
                raise copy_error(collected_fields)
            return collected_fields
        try:
            collected_fields = collect_subfields(
                self.schema,
                self.fragments,
                self.variable_values,
                self.operation,
                return_type,
                field_details_list,
                self.hide_suggestions,
                self._shared_state.suggestion_budget,
            )
        except GraphQLError as error:
            # Do not try this again for every item of a list. The stored error itself
            # is never raised, so it does not keep any frames alive.
            relevant_sub_fields[key] = (field_details_list, copy_error(error))
            raise
        relevant_sub_fields[key] = (field_details_list, collected_fields)
        return collected_fields


def to_nodes(field_details_list: FieldDetailsList) -> list[FieldNode]:
    """Convert a field group to a list of field nodes."""
    return [field_details.node for field_details in field_details_list]


def to_error_nodes(field_details_list: FieldDetailsList) -> list[FieldNode]:
    """Convert a field group to the limited list of field nodes used in errors."""
    return to_nodes(field_details_list[:MAX_ERROR_NODES])


def copy_error(error: GraphQLError) -> GraphQLError:
    """Create a new error like the given one, without its traceback."""
    return GraphQLError(
        error.message,
        error.nodes,
        error.source,
        error.positions,
        error.path,
        error.original_error,
        error.extensions,
    )


def invalid_return_type_error(
    return_type: GraphQLObjectType, result: Any, field_details_list: FieldDetailsList
) -> GraphQLError:
    """Create a GraphQLError for an invalid return type."""
    return GraphQLError(
        f"Expected value of type '{return_type}' but got: {inspect(result)}.",
        to_error_nodes(field_details_list),
    )


def cancel_aborted(future: Future[Any]) -> None:
    """Cancel the future of an execution that is also aborted.

    If a task is cancelled before its first step, the coroutines and tasks held by it
    are left behind. When it has been started, it notices that the execution has been
    aborted and discards them. Nested tasks need one more iteration of the event loop
    for this on every level, so a few iterations are granted before the cancellation.
    """

    def cancel_later(remaining_iterations: int) -> None:
        if remaining_iterations and not future.done():
            loop.call_soon(cancel_later, remaining_iterations - 1)
        else:
            cancel_task(future)

    loop = future.get_loop()
    cancel_later(10)


def discard_awaitable(awaitable: Awaitable[Any]) -> None:
    """Discard an awaitable that will not be awaited, without causing warnings.

    Closes a coroutine that has not been started, and observes the outcome of a future.
    """
    if isfuture(awaitable):
        awaitable.add_done_callback(observe_future)
    elif is_unstarted_coroutine(awaitable):
        awaitable.close()


materialized_types: tuple[type, ...] = (
    list,
    tuple,
    set,
    frozenset,
    deque,
    dict,
    type({}.keys()),
    type({}.values()),
    type({}.items()),
)


def is_materialized(items: Any) -> bool:
    """Check whether all items of a list exist before they are pulled.

    This holds for the builtin collections, but not for generators and other iterators,
    which can create their items on demand and can even be endless. It is also not
    assumed for custom collections, since these could load their items on demand. This
    is decided by the type, so that nothing is evaluated.
    """
    return isinstance(items, materialized_types)


def collect_iterator_awaitables(
    iterator: Iterator[Any],
    materialized: bool,
    executor: Executor,
    item_type: GraphQLOutputType,
) -> list[Awaitable[Any]]:
    """Discard a synchronous iterator after an abrupt completion.

    If the remaining items already exist, collects any awaitable values among them so
    that their errors can be observed before they would otherwise be left orphaned.
    Items of list types are followed according to the given item type, without running
    field resolvers. If pulling from the iterator fails, the iterator is closed without
    pulling from it again.

    Otherwise, the iterator is only closed. Unlike in GraphQL.js, it is not drained,
    since no awaitable value exists before it is pulled, and it may never end.
    """
    awaitables: list[Awaitable[Any]] = []
    if not materialized:
        close_iterator(iterator)
        return awaitables
    try:
        for item in iterator:
            collect_discarded_value(item, item_type, executor, awaitables)
    except Exception:
        close_iterator(iterator)
    return awaitables


def collect_discarded_value(
    value: Any,
    type_: GraphQLOutputType,
    executor: Executor,
    awaitables: list[Awaitable[Any]],
) -> None:
    """Collect the awaitables of a discarded value following its declared type.

    Asynchronous list sources held by the value are closed in the background.
    """
    try:
        nullable_type = get_nullable_type(type_)
        if executor.is_discarded_awaitable(value):
            if not is_list_type(nullable_type):
                awaitables.append(value)
                return
            discarded = discard_awaited_list(value, nullable_type.of_type, executor)
            if isfuture(value):
                # This must not be cancelled together with the other awaitables, since
                # the future may also be used by somebody else.
                executor.settle_in_background([discarded])
            else:
                awaitables.append(discarded)
        elif is_list_type(nullable_type):
            discard_list(value, nullable_type.of_type, executor, awaitables)
    except Exception:  # noqa: S110
        pass  # inspection must preserve the error reported by execution


def discard_list(
    items: Any,
    item_type: GraphQLOutputType,
    executor: Executor,
    awaitables: list[Awaitable[Any]],
) -> None:
    """Close a discarded list value or collect the awaitables that it holds."""
    if default_is_async_iterable(items):
        executor.clean_up_in_background(close_async_iterator(items.__aiter__()))
    elif is_materialized(items):
        awaitables.extend(
            collect_iterator_awaitables(iter(items), True, executor, item_type)
        )
    elif isinstance(items, Iterator):
        close_iterator(items)
    # Other values are not touched, since they could load their items on demand.


async def discard_awaited_list(
    value: Awaitable[Any],
    item_type: GraphQLOutputType,
    executor: Executor,
) -> None:
    """Await a discarded list value, then settle what it still holds."""
    awaitables: list[Awaitable[Any]] = []
    discard_list(await value, item_type, executor, awaitables)
    await gather(*ensure_futures(awaitables), return_exceptions=True)


def ensure_futures(awaitables: list[Awaitable[Any]]) -> list[Future[Any]]:
    """Schedule all discarded awaitables that can be scheduled.

    An awaitable that cannot be run in the current event loop must neither replace the
    execution error nor prevent the other awaitables from being run.
    """
    loop = get_running_loop()
    futures: list[Future[Any]] = []
    for awaitable in awaitables:
        with suppress_exceptions:
            futures.append(ensure_future(awaitable, loop=loop))
    return futures


async def close_async_iterator(iterator: AsyncIterator[Any]) -> None:
    """Close an asynchronous iterator if it can be closed, ignoring any errors."""
    async with aclosing(iterator):
        pass


def close_iterator(iterator: Iterator[Any]) -> None:
    """Close a synchronous iterator if it can be closed, ignoring any errors."""
    close = getattr(iterator, "close", None)
    if close is not None:
        with suppress_exceptions:
            close()


def get_typename(value: Any) -> str | None:
    """Get the ``__typename`` property of the given value."""
    if isinstance(value, Mapping):
        return value.get("__typename")
    # need to de-mangle the attribute assumed to be "private" in Python
    # (the mangling strips leading underscores from the name of the class)
    for cls in value.__class__.__mro__:
        __typename = getattr(value, f"_{cls.__name__.lstrip('_')}__typename", None)
        if __typename:
            return __typename
    return None


def default_type_resolver(
    value: Any, info: GraphQLResolveInfo, abstract_type: GraphQLAbstractType
) -> AwaitableOrValue[str | None]:
    """Default type resolver function.

    If a resolve_type function is not given, then a default resolve behavior is used
    which attempts two strategies:

    First, See if the provided value has a ``__typename`` field defined, if so, use that
    value as name of the resolved type.

    Otherwise, test each possible type for the abstract type by calling
    :meth:`~graphql.type.GraphQLObjectType.is_type_of` for the object
    being coerced, returning the first type that matches.

    :param value: The value for which the object type shall be determined.
    :param info: Information about the current execution state.
    :param abstract_type: The abstract type whose possible types are tested.
    :returns: The name of the resolved object type, or ``None`` if it could not be
        determined (or an awaitable resolving to one of these values).

    >>> from graphql import build_schema, default_type_resolver, graphql_sync
    >>> schema = build_schema('''
    ...     interface Pet {
    ...       name: String
    ...     }
    ...
    ...     type Cat implements Pet {
    ...       name: String
    ...     }
    ...
    ...     type Dog implements Pet {
    ...       name: String
    ...     }
    ...
    ...     type Query {
    ...       pets: [Pet]
    ...     }
    ... ''')
    >>> schema.type_map['Dog'].is_type_of = lambda value, _info: 'barks' in value
    >>> pets = [{'__typename': 'Cat', 'name': 'Tom'}, {'name': 'Rex', 'barks': True}]
    >>> graphql_sync(
    ...     schema,
    ...     '{ pets { __typename name } }',
    ...     root_value={'pets': pets},
    ...     type_resolver=default_type_resolver,
    ... )
    ExecutionResult(data={'pets': [{'__typename': 'Cat', 'name': 'Tom'},
                                   {'__typename': 'Dog', 'name': 'Rex'}]},
                    errors=None)
    """
    # First, look for `__typename`.
    type_name = get_typename(value)
    if isinstance(type_name, str):
        return type_name

    # Otherwise, test each possible type.
    possible_types = info.schema.get_possible_types(abstract_type)
    is_awaitable = info.is_awaitable
    awaitable_is_type_of_results: list[Awaitable[bool]] = []
    append_awaitable_result = awaitable_is_type_of_results.append
    awaitable_types: list[GraphQLObjectType] = []
    append_awaitable_type = awaitable_types.append

    try:
        for type_ in possible_types:
            if type_.is_type_of:
                is_type_of_result = type_.is_type_of(value, info)

                if is_awaitable(is_type_of_result):
                    append_awaitable_result(cast("Awaitable[bool]", is_type_of_result))
                    append_awaitable_type(type_)
                elif is_type_of_result:
                    if awaitable_is_type_of_results:
                        info.async_helpers.track(awaitable_is_type_of_results)
                    return type_.name
    except Exception:
        if awaitable_is_type_of_results:
            # Settle the pending isTypeOf results in the background so that
            # their errors can be observed before they would be orphaned.
            info.async_helpers.track(awaitable_is_type_of_results)
        raise

    if awaitable_is_type_of_results:

        async def get_type() -> str | None:
            is_type_of_results = await info.async_helpers.gather(
                awaitable_is_type_of_results
            )
            for is_type_of_result, type_ in zip(
                is_type_of_results, awaitable_types, strict=True
            ):
                if is_type_of_result:
                    return type_.name
            return None

        return get_type()

    return None


def default_field_resolver(source: Any, info: GraphQLResolveInfo, **args: Any) -> Any:
    """Default field resolver.

    If a resolve function is not given, then a default resolve behavior is used which
    takes the property of the source object of the same name as the field and returns
    it as the result, or if it's a function, returns the result of calling that function
    while passing along args and context.

    For dictionaries, the field names are used as keys, for all other objects they are
    used as attribute names.

    :param source: The source value of the parent field.
    :param info: Information about the current execution state. The arguments passed
        to the field follow as keyword arguments.
    :returns: The resolved field value.

    >>> from graphql import build_schema, default_field_resolver, graphql_sync
    >>> schema = build_schema('''
    ...     type Query {
    ...       greeting(name: String): String
    ...       answer: Int
    ...     }
    ... ''')
    >>> class Root:
    ...     answer = 42
    ...     def greeting(self, _info, name):
    ...         return f'Hello, {name}!'
    >>> graphql_sync(
    ...     schema,
    ...     '{ greeting(name: "Ada") answer }',
    ...     root_value=Root(),
    ...     field_resolver=default_field_resolver,
    ... )
    ExecutionResult(data={'greeting': 'Hello, Ada!', 'answer': 42}, errors=None)
    """
    # Ensure source is a value for which property access is acceptable.
    field_name = info.field_name
    value = (
        source.get(field_name)
        if isinstance(source, Mapping)
        else getattr(source, field_name, None)
    )
    if callable(value):
        return value(info, **args)
    return value
