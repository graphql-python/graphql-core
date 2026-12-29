"""GraphQL execution"""

from __future__ import annotations

from collections.abc import Callable
from typing import (
    TYPE_CHECKING,
    Any,
    cast,
)

from ..error import GraphQLError, located_error
from ..language import is_subscription_operation_definition_node
from ..pyutils import (
    Path,
    inspect,
)
from ..pyutils.is_awaitable import (
    is_async_iterable as default_is_async_iterable,
)
from ..pyutils.is_awaitable import (
    is_awaitable as default_is_awaitable,
)
from .async_iterables import aclosing, map_async_iterable
from .collect_fields import collect_fields
from .executor import (
    SELECTIONS_NESTED_TOO_DEEPLY,
    UNEXPECTED_MULTIPLE_PAYLOADS,
    AsyncWorkFinishedInfo,
    ExecutionHooks,
    Executor,
    Middleware,
    default_field_resolver,
    default_type_resolver,
    discard_awaitable,
    to_error_nodes,
)
from .executor_throwing_on_incremental import ExecutorThrowingOnIncremental
from .incremental.incremental_executor import IncrementalExecutor
from .types import ExecutionResult, ExperimentalIncrementalExecutionResults
from .values import get_argument_values

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterable, AsyncIterator, Awaitable
    from typing import TypeAlias, TypeGuard

    from ..language import DocumentNode
    from ..pyutils import AbortSignal, AwaitableOrValue
    from ..type import (
        GraphQLFieldResolver,
        GraphQLSchema,
        GraphQLTypeResolver,
    )
    from .middleware import MiddlewareManager

__all__ = [
    "AsyncWorkFinishedInfo",
    "ExecutionHooks",
    "Executor",
    "Middleware",
    "RootSelectionSetExecutor",
    "create_source_event_stream",
    "default_field_resolver",
    "default_type_resolver",
    "execute",
    "execute_root_selection_set",
    "execute_subscription_event",
    "execute_sync",
    "experimental_execute_incrementally",
    "map_source_to_response_event",
    "subscribe",
]


# Terminology
#
# "Definitions" are the generic name for top-level statements in the document.
# Examples of this include:
# 1) Operations (such as a query)
# 2) Fragments
#
# "Operations" are a generic name for requests in the document.
# Examples of this include:
# 1) query,
# 2) mutation
#
# "Selections" are the definitions that can appear legally and at
# single level of the query. These include:
# 1) field references e.g "a"
# 2) fragment "spreads" e.g. "...c"
# 3) inline fragment "spreads" e.g. "...on Type { a }"


UNEXPECTED_EXPERIMENTAL_DIRECTIVES = (
    "The provided schema unexpectedly contains experimental directives"
    " (@defer or @stream). These directives may only be utilized"
    " if experimental execution features are explicitly enabled."
)

SYNC_EXECUTION_ERROR = "GraphQL execution failed to complete synchronously."


def execute(  # noqa: PLR0913, PLR0917
    schema: GraphQLSchema,
    document: DocumentNode,
    root_value: Any = None,
    context_value: Any = None,
    variable_values: dict[str, Any] | None = None,
    operation_name: str | None = None,
    field_resolver: GraphQLFieldResolver | None = None,
    type_resolver: GraphQLTypeResolver | None = None,
    subscribe_field_resolver: GraphQLFieldResolver | None = None,
    max_coercion_errors: int = 50,
    enable_early_execution: bool = False,
    middleware: Middleware | None = None,
    executor_class: type[Executor] | None = None,
    is_awaitable: Callable[[Any], TypeGuard[Awaitable]] | None = None,
    is_async_iterable: Callable[[Any], TypeGuard[AsyncIterable]] | None = None,
    hide_suggestions: bool = False,
    abort_signal: AbortSignal | None = None,
    hooks: ExecutionHooks | None = None,
    create_result_map: Callable[[], dict[str, Any]] | None = None,
    **custom_context_args: Any,
) -> AwaitableOrValue[ExecutionResult]:
    """Execute a GraphQL operation.

    Implements the "Executing requests" section of the GraphQL specification.

    Returns an ExecutionResult for synchronous execution, or an awaitable resolving
    to one when the execution is asynchronous.

    If the schema is invalid, an error will be raised immediately. GraphQL request
    errors, including missing operations and variable coercion errors, are returned
    in an errors-only ExecutionResult.

    Field errors are collected into the response instead of raising an exception.
    Only the field that produced the error and its descendants are omitted; sibling
    fields continue to execute. Errors from fields of non-null type may propagate to
    the nearest nullable parent, which can be the entire response data.

    If a running operation is aborted via the ``abort_signal``, an
    :exc:`~graphql.execution.AbortedGraphQLExecutionError` is raised, either
    immediately or when the result is awaited. Its ``aborted_result`` attribute holds
    the partial result, or an awaitable resolving to it. This also tells which fields
    of an aborted mutation have been completed.

    This function does not support incremental delivery (``@defer`` and
    ``@stream``). Use :func:`~graphql.execution.experimental_execute_incrementally`
    to execute operations with incremental delivery enabled.

    Additional keyword arguments are passed on to the constructor of the executor
    class.

    :param schema: The schema used for execution.
    :param document: The parsed GraphQL document to execute.
    :param root_value: Initial root value passed to the operation.
    :param context_value: Application context value passed to every resolver.
    :param variable_values: Runtime variable values keyed by variable name.
    :param operation_name: Name of the operation to execute when the document
        contains multiple operations.
    :param field_resolver: Resolver used when a field does not define its own
        resolver.
    :param type_resolver: Resolver used when an abstract type does not define its
        own resolver.
    :param subscribe_field_resolver: Resolver used for the root subscription field.
    :param max_coercion_errors: Set the maximum number of errors allowed for coercing
        variable values (defaults to 50).
    :param enable_early_execution: Whether incremental execution may begin eligible
        work early.
    :param middleware: The middleware to wrap the resolvers with.
    :param executor_class: The executor class to use to build the executor.
    :param is_awaitable: The predicate to be used for checking whether values are
        awaitable.
    :param is_async_iterable: The predicate to be used for checking whether values
        are async iterables.
    :param hide_suggestions: Whether suggestion text should be omitted from request
        errors.
    :param abort_signal: The abort signal used to cancel execution.
    :param hooks: Execution hooks invoked during this operation.
    :param create_result_map: Function creating the dict for the results of the
        fields each time a set of fields is executed. It must return a new empty dict,
        possibly of a subclass. Defaults to creating a plain ``dict``.
    :returns: A completed execution result, or an awaitable resolving to one when
        execution is asynchronous.

    Execute an asynchronous operation with variables:

    >>> import asyncio
    >>> from graphql import build_schema, execute, parse
    >>> schema = build_schema('''
    ...     type Query {
    ...       greeting(name: String!): String
    ...     }
    ... ''')
    >>> async def greeting(_info, name):
    ...     return f'Hello, {name}!'
    >>> result = asyncio.run(execute(
    ...     schema,
    ...     parse('query ($name: String!) { greeting(name: $name) }'),
    ...     root_value={'greeting': greeting},
    ...     variable_values={'name': 'Ada'},
    ... ))
    >>> result
    ExecutionResult(data={'greeting': 'Hello, Ada!'}, errors=None)

    This variant supplies context, custom field and type resolvers and further
    execution options. Since all resolvers are synchronous, the result is
    returned directly:

    >>> from graphql import ExecutionHooks
    >>> from graphql.pyutils import AbortController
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
    >>> def type_resolver(value, _info, _abstract_type):
    ...     return 'User' if value['kind'] == 'user' else None
    >>> abort_controller = AbortController()
    >>> finished = []
    >>> execute(
    ...     schema,
    ...     parse('query Viewer { viewer { __typename name } }'),
    ...     root_value={'viewer': {'kind': 'user', 'name': 'Ada'}},
    ...     context_value={'locale': 'en'},
    ...     operation_name='Viewer',
    ...     field_resolver=field_resolver,
    ...     type_resolver=type_resolver,
    ...     hide_suggestions=True,
    ...     abort_signal=abort_controller.signal,
    ...     enable_early_execution=True,
    ...     hooks=ExecutionHooks(async_work_finished=finished.append),
    ... )
    ExecutionResult(data={'viewer': {'__typename': 'User', 'name': 'Ada'}},
                    errors=None)
    >>> len(finished)
    1

    This variant shows how resolver errors become field errors in the result:

    >>> schema = build_schema('''
    ...     type Query {
    ...       broken: String
    ...     }
    ... ''')
    >>> def broken(_info):
    ...     raise RuntimeError('Resolver failed.')
    >>> result = execute(schema, parse('{ broken }'), root_value={'broken': broken})
    >>> result.data
    {'broken': None}
    >>> result.errors[0].message
    'Resolver failed.'

    This variant limits how many variable coercion errors are reported:

    >>> schema = build_schema('''
    ...     input ReviewInput {
    ...       stars: Int!
    ...     }
    ...
    ...     type Query {
    ...       review(input: ReviewInput!): String
    ...     }
    ... ''')
    >>> document = parse('''
    ...     query ($first: ReviewInput!, $second: ReviewInput!) {
    ...       first: review(input: $first)
    ...       second: review(input: $second)
    ...     }
    ... ''')
    >>> result = execute(
    ...     schema,
    ...     document,
    ...     variable_values={
    ...         'first': {'stars': 'bad'},
    ...         'second': {'stars': 'also bad'},
    ...     },
    ...     max_coercion_errors=1,
    ... )
    >>> len(result.errors)
    2
    >>> result.errors[1].message
    'Too many errors processing variables, error limit reached. Execution aborted.'

    This variant uses a custom ``dict`` for the results of the fields:

    >>> class ResultMap(dict):
    ...     pass
    >>> result = execute(
    ...     build_schema('type Query { greeting: String }'),
    ...     parse('{ greeting }'),
    ...     {'greeting': 'Hello'},
    ...     create_result_map=ResultMap,
    ... )
    >>> type(result.data).__name__
    'ResultMap'
    """
    assert_single_payload_schema(schema)

    if executor_class is None:
        executor_class = IncrementalExecutor

    # If the request cannot produce a valid executor, return a "Response"
    # with only errors.
    executor = executor_class.build(
        schema,
        document,
        root_value,
        context_value,
        variable_values,
        operation_name,
        field_resolver,
        type_resolver,
        subscribe_field_resolver,
        max_coercion_errors,
        enable_early_execution,
        middleware,
        is_awaitable,
        is_async_iterable,
        hide_suggestions=hide_suggestions,
        abort_signal=abort_signal,
        hooks=hooks,
        create_result_map=create_result_map,
        **custom_context_args,
    )

    # Return early errors if executor failed.
    if isinstance(executor, list):
        return ExecutionResult(None, errors=executor)

    result = executor.execute_operation()
    if isinstance(result, ExecutionResult):
        return result
    if isinstance(result, ExperimentalIncrementalExecutionResults):
        raise discard_incremental_results(executor, result)

    async def await_result() -> Any:
        awaited_result = await result
        if isinstance(awaited_result, ExecutionResult):
            return awaited_result
        raise discard_incremental_results(executor, awaited_result)

    return await_result()


def assert_single_payload_schema(schema: GraphQLSchema) -> None:
    """Assert that the schema does not contain experimental directives.

    :meta private:
    """
    if schema.get_directive("defer") or schema.get_directive("stream"):
        raise GraphQLError(UNEXPECTED_EXPERIMENTAL_DIRECTIVES)


def discard_incremental_results(
    executor: Executor, result: ExperimentalIncrementalExecutionResults
) -> GraphQLError:
    """Discard incremental results that a single-payload execution cannot deliver.

    Aborts the pending incremental work and finishes the incremental execution in
    the background, returning the error to raise instead of the results.
    """
    error = GraphQLError(UNEXPECTED_MULTIPLE_PAYLOADS)
    awaitables: list[Awaitable[Any]] = [result.subsequent_results.aclose()]
    abort_result = executor.abort(error)
    if executor.is_awaitable(abort_result):
        awaitables.insert(0, abort_result)
    executor.settle_in_background(awaitables)
    return error


def experimental_execute_incrementally(  # noqa: PLR0913, PLR0917
    schema: GraphQLSchema,
    document: DocumentNode,
    root_value: Any = None,
    context_value: Any = None,
    variable_values: dict[str, Any] | None = None,
    operation_name: str | None = None,
    field_resolver: GraphQLFieldResolver | None = None,
    type_resolver: GraphQLTypeResolver | None = None,
    subscribe_field_resolver: GraphQLFieldResolver | None = None,
    max_coercion_errors: int = 50,
    enable_early_execution: bool = False,
    middleware: Middleware | None = None,
    executor_class: type[Executor] | None = None,
    is_awaitable: Callable[[Any], TypeGuard[Awaitable]] | None = None,
    is_async_iterable: Callable[[Any], TypeGuard[AsyncIterable]] | None = None,
    hide_suggestions: bool = False,
    abort_signal: AbortSignal | None = None,
    hooks: ExecutionHooks | None = None,
    create_result_map: Callable[[], dict[str, Any]] | None = None,
    **custom_context_args: Any,
) -> AwaitableOrValue[ExecutionResult | ExperimentalIncrementalExecutionResults]:
    """Execute a GraphQL operation incrementally.

    Implements the "Executing requests" section of the GraphQL specification,
    including ``@defer`` and ``@stream`` as proposed in
    https://github.com/graphql/graphql-spec/pull/742

    This function returns either a single ExecutionResult, or an
    ExperimentalIncrementalExecutionResults object containing an ``initial_result``
    and a stream of ``subsequent_results``, or an awaitable resolving to one of
    these when execution is asynchronous.

    If the schema is invalid, an error will be raised immediately. GraphQL request
    errors, including missing operations and variable coercion errors, are returned
    in an errors-only ExecutionResult.

    Additional keyword arguments are passed on to the constructor of the executor
    class.

    :param schema: The schema used for execution.
    :param document: The parsed GraphQL document to execute.
    :param root_value: Initial root value passed to the operation.
    :param context_value: Application context value passed to every resolver.
    :param variable_values: Runtime variable values keyed by variable name.
    :param operation_name: Name of the operation to execute when the document
        contains multiple operations.
    :param field_resolver: Resolver used when a field does not define its own
        resolver.
    :param type_resolver: Resolver used when an abstract type does not define its
        own resolver.
    :param subscribe_field_resolver: Resolver used for the root subscription field.
    :param max_coercion_errors: Set the maximum number of errors allowed for coercing
        variable values (defaults to 50).
    :param enable_early_execution: Whether incremental execution may begin eligible
        work early.
    :param middleware: The middleware to wrap the resolvers with.
    :param executor_class: The executor class to use to build the executor
        (defaults to the incremental executor).
    :param is_awaitable: The predicate to be used for checking whether values are
        awaitable.
    :param is_async_iterable: The predicate to be used for checking whether values
        are async iterables.
    :param hide_suggestions: Whether suggestion text should be omitted from request
        errors.
    :param abort_signal: The abort signal used to cancel execution.
    :param hooks: Execution hooks invoked during this operation.
    :param create_result_map: Function creating the dict for the results of the
        fields each time a set of fields is executed. It must return a new empty dict,
        possibly of a subclass. Defaults to creating a plain ``dict``.
    :returns: A single execution result or incremental execution results.

    >>> from graphql import build_schema, parse
    >>> from graphql import experimental_execute_incrementally
    >>> schema = build_schema('''
    ...     type Query {
    ...       greeting: String
    ...     }
    ... ''')
    >>> experimental_execute_incrementally(
    ...     schema, parse('{ greeting }'), root_value={'greeting': 'Hello'}
    ... )
    ExecutionResult(data={'greeting': 'Hello'}, errors=None)

    This variant defers a fragment, so the result is delivered incrementally:

    >>> import asyncio
    >>> schema = build_schema('''
    ...     directive @defer(label: String, if: Boolean! = true)
    ...       on FRAGMENT_SPREAD | INLINE_FRAGMENT
    ...
    ...     type Query {
    ...       greeting: String
    ...       name: String
    ...     }
    ... ''')
    >>> result = experimental_execute_incrementally(
    ...     schema,
    ...     parse('{ greeting ... @defer { name } }'),
    ...     root_value={'greeting': 'Hello', 'name': 'Ada'},
    ... )
    >>> result.initial_result.formatted
    {'data': {'greeting': 'Hello'}, 'pending': [{'id': '0', 'path': []}],
     'hasNext': True}
    >>> async def subsequent_results():
    ...     return [item.formatted async for item in result.subsequent_results]
    >>> asyncio.run(subsequent_results())
    [{'hasNext': False, 'incremental': [{'data': {'name': 'Ada'}, 'id': '0'}],
      'completed': [{'id': '0'}]}]
    """
    if executor_class is None:
        executor_class = IncrementalExecutor

    # If the request cannot produce a valid executor, return a "Response"
    # with only errors.
    executor = executor_class.build(
        schema,
        document,
        root_value,
        context_value,
        variable_values,
        operation_name,
        field_resolver,
        type_resolver,
        subscribe_field_resolver,
        max_coercion_errors,
        enable_early_execution,
        middleware,
        is_awaitable,
        is_async_iterable,
        hide_suggestions=hide_suggestions,
        abort_signal=abort_signal,
        hooks=hooks,
        create_result_map=create_result_map,
        **custom_context_args,
    )

    # Return early errors if executor failed.
    if isinstance(executor, list):
        return ExecutionResult(None, errors=executor)

    return executor.execute_operation()


def assume_not_awaitable(_value: Any) -> TypeGuard[Awaitable]:
    """Replacement for isawaitable if everything is assumed to be synchronous.

    :meta private:
    """
    return False


def assume_not_async_iterable(_value: Any) -> TypeGuard[AsyncIterable]:
    """Replacement for is_async_iterable if everything is assumed to be synchronous.

    :meta private:
    """
    return False


def execute_sync(  # noqa: PLR0913, PLR0917
    schema: GraphQLSchema,
    document: DocumentNode,
    root_value: Any = None,
    context_value: Any = None,
    variable_values: dict[str, Any] | None = None,
    operation_name: str | None = None,
    field_resolver: GraphQLFieldResolver | None = None,
    type_resolver: GraphQLTypeResolver | None = None,
    max_coercion_errors: int = 50,
    middleware: Middleware | None = None,
    executor_class: type[Executor] | None = None,
    check_sync: bool = False,
    hide_suggestions: bool = False,
    abort_signal: AbortSignal | None = None,
    hooks: ExecutionHooks | None = None,
    single_payload_schema: bool = False,
    create_result_map: Callable[[], dict[str, Any]] | None = None,
) -> ExecutionResult:
    """Execute a GraphQL operation synchronously.

    Also implements the "Executing requests" section of the GraphQL specification.
    However, it guarantees to complete synchronously (or throw an error) assuming
    that all field resolvers are also synchronous.

    :param schema: The schema used for execution.
    :param document: The parsed GraphQL document to execute.
    :param root_value: Initial root value passed to the operation.
    :param context_value: Application context value passed to every resolver.
    :param variable_values: Runtime variable values keyed by variable name.
    :param operation_name: Name of the operation to execute when the document
        contains multiple operations.
    :param field_resolver: Resolver used when a field does not define its own
        resolver.
    :param type_resolver: Resolver used when an abstract type does not define its
        own resolver.
    :param max_coercion_errors: Set the maximum number of errors allowed for coercing
        variable values (defaults to 50).
    :param middleware: The middleware to wrap the resolvers with.
    :param executor_class: The executor class to use to build the executor.
    :param check_sync: Set this to ``True`` to still run checks that no awaitable
        values are returned. By default, everything is assumed to be synchronous.
    :param hide_suggestions: Whether suggestion text should be omitted from request
        errors.
    :param abort_signal: The abort signal used to cancel execution.
    :param hooks: Execution hooks invoked during this operation.
    :param single_payload_schema: Whether to reject schemas with directives for
        incremental delivery, like :func:`~graphql.execution.execute`. This is used by
        :func:`~graphql.graphql_sync`.
    :param create_result_map: Function creating the dict for the results of the
        fields each time a set of fields is executed. It must return a new empty dict,
        possibly of a subclass. Defaults to creating a plain ``dict``.
    :returns: The completed execution result for a synchronous operation.

    Execute an operation synchronously when all resolvers are synchronous:

    >>> from graphql import build_schema, execute_sync, parse
    >>> schema = build_schema('''
    ...     type Query {
    ...       greeting: String
    ...     }
    ... ''')
    >>> document = parse('{ greeting }')
    >>> execute_sync(schema, document, root_value={'greeting': 'Hello'})
    ExecutionResult(data={'greeting': 'Hello'}, errors=None)

    This variant shows ``execute_sync`` raising an error when ``check_sync`` is set
    and a resolver returns an awaitable. Coroutines returned by resolvers are closed in
    this case, without having been run:

    >>> async def greeting(_info):
    ...     return 'Hello'
    >>> try:
    ...     execute_sync(schema, document, {'greeting': greeting}, check_sync=True)
    ... except RuntimeError as error:
    ...     print(error)
    GraphQL execution failed to complete synchronously.
    """
    if single_payload_schema:
        assert_single_payload_schema(schema)

    if executor_class is None:
        executor_class = IncrementalExecutor

    executor = executor_class.build(
        schema,
        document,
        root_value,
        context_value,
        variable_values,
        operation_name,
        field_resolver,
        type_resolver,
        None,
        max_coercion_errors,
        False,
        middleware,
        cast("Callable[[Any], TypeGuard[Awaitable]]", check_sync)
        if callable(check_sync)
        else (None if check_sync else assume_not_awaitable),
        None if check_sync else assume_not_async_iterable,
        hide_suggestions=hide_suggestions,
        abort_signal=abort_signal,
        hooks=hooks,
        create_result_map=create_result_map,
    )

    # Return early errors if executor failed.
    if isinstance(executor, list):
        return ExecutionResult(None, errors=executor)

    if check_sync:
        executor.track_awaitables()

    result = executor.execute_operation()

    # Assert that the execution was synchronous.
    if default_is_awaitable(result) or isinstance(
        result, ExperimentalIncrementalExecutionResults
    ):
        error = (
            GraphQLError(UNEXPECTED_MULTIPLE_PAYLOADS)
            if single_payload_schema and not default_is_awaitable(result)
            else RuntimeError(SYNC_EXECUTION_ERROR)
        )
        if default_is_awaitable(result):
            discard_awaitable(result)
        executor.discard_tracked_awaitables()
        abort_result = executor.abort(error)
        if default_is_awaitable(abort_result):
            executor.settle_in_background([abort_result])
        executor.run_async_work_finished_hook()
        raise error

    return cast("ExecutionResult", result)


def subscribe(
    schema: GraphQLSchema,
    document: DocumentNode,
    root_value: Any = None,
    context_value: Any = None,
    variable_values: dict[str, Any] | None = None,
    operation_name: str | None = None,
    field_resolver: GraphQLFieldResolver | None = None,
    type_resolver: GraphQLTypeResolver | None = None,
    subscribe_field_resolver: GraphQLFieldResolver | None = None,
    max_coercion_errors: int = 50,
    enable_early_execution: bool = False,
    executor_class: type[Executor] | None = None,
    middleware: MiddlewareManager | None = None,
    hide_suggestions: bool = False,
    create_result_map: Callable[[], dict[str, Any]] | None = None,
    **custom_context_args: Any,
) -> AwaitableOrValue[AsyncIterator[ExecutionResult] | ExecutionResult]:
    """Create a GraphQL subscription.

    Implements the "Subscribe" algorithm described in the GraphQL specification.

    Returns either an AsyncIterator (if successful), an ExecutionResult (error),
    or an awaitable resolving to one of those results. The call will raise an
    exception immediately if the schema is invalid or the selected operation is not
    a subscription.

    GraphQL request errors, including missing operations and variable coercion
    errors, return or resolve to a GraphQL Response (ExecutionResult) with
    descriptive errors and no data.

    If the source stream could not be created due to faulty subscription resolver
    logic, a non-async-iterable resolver result, or a system error, the function
    will return or resolve to a single ExecutionResult containing ``errors`` and no
    ``data``.

    If the operation succeeded, the result is an AsyncIterator, which yields a
    stream of ExecutionResults representing the response stream.

    This function does not support incremental delivery (``@defer`` and
    ``@stream``). If an operation which would defer or stream data is executed with
    this function, a field error will be raised at the location of the ``@defer`` or
    ``@stream`` directive.

    To customize how each subscription event is executed, compose the subscription
    pipeline directly instead of calling this function: build an executor with
    :meth:`Executor.build`, resolve the source event stream with
    :func:`~graphql.execution.create_source_event_stream`, and map it to the response
    stream with :func:`~graphql.execution.map_source_to_response_event`, passing a
    custom ``root_selection_set_executor``.

    Additional keyword arguments are passed on to the constructor of the executor
    class.

    :param schema: The schema used for execution.
    :param document: The parsed GraphQL document containing the subscription
        operation.
    :param root_value: Initial root value passed to the subscription resolver.
    :param context_value: Application context value passed to every resolver.
    :param variable_values: Runtime variable values keyed by variable name.
    :param operation_name: Name of the subscription operation to execute when the
        document contains multiple operations.
    :param field_resolver: Resolver used when a field does not define its own
        resolver while executing the payloads of the source event stream.
    :param type_resolver: Resolver used when an abstract type does not define its
        own resolver.
    :param subscribe_field_resolver: Resolver used for the root subscription field.
    :param max_coercion_errors: Set the maximum number of errors allowed for coercing
        variable values (defaults to 50).
    :param enable_early_execution: Whether incremental execution may begin eligible
        work early.
    :param executor_class: The executor class to use to build the executor.
    :param middleware: The middleware to wrap the resolvers with.
    :param hide_suggestions: Whether suggestion text should be omitted from request
        errors.
    :param create_result_map: Function creating the dict for the results of the
        fields each time a set of fields is executed. It must return a new empty dict,
        possibly of a subclass. Defaults to creating a plain ``dict``.
    :returns: A response stream for a valid subscription, or an execution result
        containing errors.

    Use a same-named root value function to provide the source event stream:

    >>> import asyncio
    >>> from graphql import build_schema, parse, subscribe
    >>> async def greetings():
    ...     yield {'greeting': 'Hello'}
    ...     yield {'greeting': 'Bonjour'}
    >>> schema = build_schema('''
    ...     type Query {
    ...       noop: String
    ...     }
    ...
    ...     type Subscription {
    ...       greeting: String
    ...     }
    ... ''')
    >>> result = subscribe(
    ...     schema,
    ...     parse('subscription { greeting }'),
    ...     root_value={'greeting': lambda _info: greetings()},
    ... )
    >>> asyncio.run(result.__anext__())
    ExecutionResult(data={'greeting': 'Hello'}, errors=None)

    This variant supplies events through a custom ``subscribe_field_resolver``:

    >>> async def default_greetings():
    ...     yield {'greeting': 'Hello'}
    >>> async def french_greetings():
    ...     yield {'greeting': 'Bonjour'}
    >>> schema = build_schema('''
    ...     type Query {
    ...       noop: String
    ...     }
    ...
    ...     type Subscription {
    ...       greeting(locale: String): String
    ...     }
    ... ''')
    >>> def greeting(args, context):
    ...     locale = args.get('locale') or context['default_locale']
    ...     return french_greetings() if locale == 'fr' else default_greetings()
    >>> def subscribe_field_resolver(root_value, info, **args):
    ...     assert args['locale'] == 'fr'
    ...     return root_value[info.field_name](args, info.context)
    >>> result = subscribe(
    ...     schema,
    ...     parse(
    ...         'subscription Greeting($locale: String)'
    ...         ' { greeting(locale: $locale) }'
    ...     ),
    ...     root_value={'greeting': greeting},
    ...     context_value={'default_locale': 'fr'},
    ...     variable_values={'locale': 'fr'},
    ...     operation_name='Greeting',
    ...     subscribe_field_resolver=subscribe_field_resolver,
    ... )
    >>> asyncio.run(result.__anext__())
    ExecutionResult(data={'greeting': 'Bonjour'}, errors=None)

    This variant shows the error result when the schema has no subscription root:

    >>> schema = build_schema('''
    ...     type Query {
    ...       noop: String
    ...     }
    ... ''')
    >>> result = subscribe(schema, parse('subscription { greeting }'))
    >>> result.errors[0].message
    'Schema is not configured to execute subscription operation.'
    """
    if executor_class is None:
        executor_class = ExecutorThrowingOnIncremental

    # If the request cannot produce a valid executor, return a "Response"
    # with only errors.
    executor = executor_class.build(
        schema,
        document,
        root_value,
        context_value,
        variable_values,
        operation_name,
        field_resolver,
        type_resolver,
        subscribe_field_resolver,
        max_coercion_errors,
        enable_early_execution,
        middleware=middleware,
        hide_suggestions=hide_suggestions,
        create_result_map=create_result_map,
        **custom_context_args,
    )

    # Return early errors if executor failed.
    if isinstance(executor, list):
        return ExecutionResult(None, errors=executor)

    if not is_subscription_operation_definition_node(executor.operation):
        msg = "Expected subscription operation."
        raise GraphQLError(msg)

    result_or_stream = create_source_event_stream(executor)

    if executor.is_awaitable(result_or_stream):

        async def await_result() -> Any:
            awaited_result_or_stream = await result_or_stream
            return (
                map_source_to_response_event(executor, awaited_result_or_stream)
                if executor.is_async_iterable(awaited_result_or_stream)
                else awaited_result_or_stream
            )

        return await_result()

    return (
        map_source_to_response_event(executor, result_or_stream)  # type: ignore
        if executor.is_async_iterable(result_or_stream)
        else result_or_stream
    )


def execute_root_selection_set(
    executor: Executor,
) -> AwaitableOrValue[ExecutionResult]:
    """Execute the root selection set.

    Implements the "Executing operations" section of the GraphQL specification,
    running the given executor to completion.

    Returns either a synchronous ExecutionResult, or an awaitable for an
    ExecutionResult, described by the "Response" section of the GraphQL
    specification.

    If errors are encountered while executing a GraphQL field, only that field and
    its descendants will be omitted, and sibling fields will still be executed.
    These field errors are collected into the returned result instead of being
    raised.

    Errors from sub-fields of a NonNull type may propagate to the top level, at
    which point we still collect the error and null the parent field, which in this
    case is the entire response.

    This does not support incremental delivery (``@defer`` and ``@stream``).

    :param executor: The executor built for the operation.
    :returns: Execution result for the operation root selection set.

    >>> from graphql import Executor, build_schema, execute_root_selection_set, parse
    >>> schema = build_schema('type Query { greeting: String }')
    >>> executor = Executor.build(
    ...     schema, parse('{ greeting }'), root_value={'greeting': 'Hello'}
    ... )
    >>> execute_root_selection_set(executor)
    ExecutionResult(data={'greeting': 'Hello'}, errors=None)
    """
    return cast("AwaitableOrValue[ExecutionResult]", executor.execute_operation())


def execute_subscription_event(
    executor: Executor,
) -> AwaitableOrValue[ExecutionResult]:
    """Execute a single subscription event.

    Executes a subscription operation once for a single source event.

    This is the default ``root_selection_set_executor`` used by
    :func:`map_source_to_response_event`. It provides the "ExecuteSubscriptionEvent"
    algorithm described in the GraphQL specification, which is nearly identical to the
    "ExecuteQuery" algorithm. A custom executor may wrap this function to set up and
    tear down a per-event executor.

    The passed executor should be a per-event executor as created by
    :meth:`Executor.build_per_event_executor`.

    :param executor: The per-event executor for the subscription event.
    :returns: Execution result for the subscription event.

    >>> from graphql import Executor, build_schema, execute_subscription_event, parse
    >>> schema = build_schema('''
    ...     type Query {
    ...       noop: String
    ...     }
    ...
    ...     type Subscription {
    ...       greeting: String
    ...     }
    ... ''')
    >>> executor = Executor.build(schema, parse('subscription { greeting }'))
    >>> execute_subscription_event(
    ...     executor.build_per_event_executor({'greeting': 'Hello'})
    ... )
    ExecutionResult(data={'greeting': 'Hello'}, errors=None)
    """
    return cast("AwaitableOrValue[ExecutionResult]", executor.execute_operation(False))


RootSelectionSetExecutor: TypeAlias = Callable[
    ["Executor"], "AwaitableOrValue[ExecutionResult]"
]


def map_source_to_response_event(
    executor: Executor,
    source_event_stream: AsyncIterable[Any],
    root_selection_set_executor: RootSelectionSetExecutor = execute_subscription_event,
) -> AsyncGenerator[ExecutionResult, None]:
    """Map a subscription source event stream to a response event stream.

    Implements the "MapSourceToResponseEvent" algorithm described in the GraphQL
    specification, mapping each event from a subscription source event stream to an
    ExecutionResult in the response stream.

    For each payload yielded from the source event stream, it is mapped over the normal
    GraphQL :func:`~graphql.execution.execute` function, with ``payload`` as the
    ``root_value``. Each event is executed with the given
    ``root_selection_set_executor``, which defaults to
    :func:`~graphql.execution.execute_subscription_event` (providing the
    "ExecuteSubscriptionEvent" algorithm) but can be overridden to set up and tear
    down a custom executor around the execution of each event.

    :param executor: The executor built for the subscription operation.
    :param source_event_stream: Source event stream returned by the subscription
        resolver.
    :param root_selection_set_executor: Function used to execute each source event.
    :returns: A response stream of execution results.

    >>> import asyncio
    >>> from graphql import Executor, build_schema, map_source_to_response_event, parse
    >>> async def events():
    ...     yield {'greeting': 'Hello'}
    >>> schema = build_schema('''
    ...     type Query {
    ...       noop: String
    ...     }
    ...
    ...     type Subscription {
    ...       greeting: String
    ...     }
    ... ''')
    >>> executor = Executor.build(schema, parse('subscription { greeting }'))
    >>> response_stream = map_source_to_response_event(executor, events())
    >>> asyncio.run(response_stream.__anext__())
    ExecutionResult(data={'greeting': 'Hello'}, errors=None)
    """
    build_executor = executor.build_per_event_executor

    async def callback(payload: Any) -> ExecutionResult:
        result = root_selection_set_executor(build_executor(payload))
        # typecast to ExecutionResult, not possible to return
        # ExperimentalIncrementalExecutionResults when operation is 'subscription'.
        return (
            await cast("Awaitable[ExecutionResult]", result)
            if executor.is_awaitable(result)
            else cast("ExecutionResult", result)
        )

    return map_async_iterable(
        executor.cancellable_iterable(source_event_stream), callback
    )


def create_source_event_stream(
    executor: Executor,
) -> AwaitableOrValue[AsyncIterable[Any] | ExecutionResult]:
    """Create source event stream

    Implements the "CreateSourceEventStream" algorithm described in the GraphQL
    specification, resolving the subscription source event stream for a
    previously built executor.

    Returns either an AsyncIterable (if successful), an ExecutionResult (error),
    or an awaitable resolving to one of those results.

    If the source stream could not be created due to faulty subscription resolver
    logic, a non-async-iterable resolver result, or a system error, the function
    will return or resolve to a single ExecutionResult containing ``errors`` and no
    ``data``.

    If the operation succeeded, the result is the AsyncIterable for the event stream
    returned by the resolver.

    A source event stream represents a sequence of events, each of which triggers a
    GraphQL execution for that event.

    This may be useful when hosting the stateful subscription service in a different
    process or machine than the stateless GraphQL execution engine, or otherwise
    separating these two steps. For more on this, see the "Supporting Subscriptions
    at Scale" information in the GraphQL specification.

    :param executor: The executor built for the subscription operation.
    :returns: A source event stream, or an execution result containing errors.

    >>> from collections.abc import AsyncIterable
    >>> from graphql import Executor, build_schema, create_source_event_stream, parse
    >>> async def greetings():
    ...     yield {'greeting': 'Hello'}
    >>> schema = build_schema('''
    ...     type Query {
    ...       noop: String
    ...     }
    ...
    ...     type Subscription {
    ...       greeting: String
    ...     }
    ... ''')
    >>> executor = Executor.build(
    ...     schema,
    ...     parse('subscription { greeting }'),
    ...     root_value={'greeting': lambda _info: greetings()},
    ... )
    >>> stream = create_source_event_stream(executor)
    >>> isinstance(stream, AsyncIterable)
    True
    """
    if not isinstance(executor, Executor):
        msg = (
            "Passing execution arguments to create_source_event_stream()"
            " was removed in graphql-core version 3.3;"
            " call Executor.build() first and pass the result instead,"
            " or use subscribe() for the full subscription pipeline."
        )
        raise GraphQLError(msg)

    try:
        event_stream = execute_subscription(executor)
    except GraphQLError as error:
        return ExecutionResult(None, errors=[error])
    except RecursionError:
        # This error is never raised, so it has no traceback or context
        # that would keep all the frames of the recursion alive.
        return ExecutionResult(
            None,
            errors=[GraphQLError(SELECTIONS_NESTED_TOO_DEEPLY, executor.operation)],
        )

    if executor.is_awaitable(event_stream):

        async def await_event_stream() -> AsyncIterable[Any] | ExecutionResult:
            try:
                return await event_stream
            except GraphQLError as error:
                return ExecutionResult(None, errors=[error])

        return await_event_stream()

    return event_stream


def execute_subscription(
    executor: Executor,
) -> AwaitableOrValue[AsyncIterable[Any]]:
    schema = executor.schema

    root_type = schema.subscription_type
    if root_type is None:
        msg = "Schema is not configured to execute subscription operation."
        raise GraphQLError(msg, executor.operation)

    grouped_field_set = collect_fields(
        schema,
        executor.fragments,
        executor.variable_values,
        root_type,
        executor.operation,
        executor.hide_suggestions,
        suggestion_budget=executor._shared_state.suggestion_budget,  # noqa: SLF001
    ).grouped_field_set

    if len(grouped_field_set) != 1:
        msg = "Subscription must select exactly one top level field."
        raise GraphQLError(msg, executor.operation.selection_set)

    first_root_field = next(iter(grouped_field_set.items()))
    response_name, field_details_list = first_root_field
    field_name = field_details_list[0].node.name.value
    field_def = schema.get_field(root_type, field_name)

    field_nodes = [field_details.node for field_details in field_details_list]
    if not field_def:
        msg = f"The subscription field '{field_name}' is not defined."
        raise GraphQLError(msg, to_error_nodes(field_details_list))

    path = Path(None, response_name, root_type.name)
    info = executor.build_resolve_info(field_def, field_nodes, root_type, path)

    # Implements the "ResolveFieldEventStream" algorithm from GraphQL specification.
    # It differs from "ResolveFieldValue" due to providing a different `resolveFn`.

    try:
        abort_signal = executor.abort_signal
        if abort_signal is not None and abort_signal.aborted:
            raise executor.abort_error()  # noqa: TRY301

        # Build a dictionary of arguments from the field.arguments AST, using the
        # variables scope to fulfill any variable references.
        args = get_argument_values(
            field_def,
            field_nodes[0],
            executor.variable_values,
            field_details_list[0].fragment_variable_values,
            executor.hide_suggestions,
            executor._shared_state.suggestion_budget,  # noqa: SLF001
        )

        # Call the `subscribe()` resolver or the default resolver to produce an
        # AsyncIterable yielding raw payloads.
        resolve_fn = field_def.subscribe or executor.subscribe_field_resolver

        result = resolve_fn(executor.root_value, info, **args)
        if executor.is_awaitable(result):

            async def close_iterator(iterator: AsyncIterator[Any]) -> None:
                async with aclosing(iterator):
                    pass

            def close_event_stream(discarded: Any) -> None:
                # close an event stream that arrived after the setup was aborted
                if default_is_async_iterable(discarded):
                    executor.settle_in_background(
                        [close_iterator(discarded.__aiter__())]
                    )

            async def await_result() -> AsyncIterable[Any]:
                try:
                    return assert_event_stream(
                        await executor.with_abort_signal(result, close_event_stream)
                    )
                except Exception as error:
                    raise located_error(
                        error, to_error_nodes(field_details_list), path.as_list()
                    ) from error

            return await_result()

        return assert_event_stream(result)

    except Exception as error:
        raise located_error(
            error, to_error_nodes(field_details_list), path.as_list()
        ) from error


def assert_event_stream(result: Any) -> AsyncIterable:
    if isinstance(result, Exception):
        raise result

    # Assert field returned an event stream, otherwise yield an error.
    if not default_is_async_iterable(result):
        msg = (
            "Subscription field must return AsyncIterable."
            f" Received: {inspect(result)}."
        )
        raise GraphQLError(msg)

    return result
