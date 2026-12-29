"""Execute a GraphQL operation"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, TypeVar, cast

from .error import GraphQLError
from .execution import ExecutionResult, Executor, Middleware, execute_sync
from .execution.execute import (
    SYNC_EXECUTION_ERROR,
    assume_not_async_iterable,
    assume_not_awaitable,
)
from .execution.executor import discard_awaitable
from .harness import GraphQLHarness, default_harness
from .pyutils.is_awaitable import is_awaitable as default_is_awaitable
from .type import (
    GraphQLFieldResolver,
    GraphQLSchema,
    GraphQLTypeResolver,
    validate_schema,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterable, Awaitable, Callable, Collection
    from typing import TypeGuard

    from .language import DocumentNode, Source
    from .pyutils import AbortSignal, AwaitableOrValue
    from .validation import ASTValidationRule

__all__ = ["graphql", "graphql_sync"]

T = TypeVar("T")


async def graphql(  # noqa: PLR0913, PLR0917
    schema: GraphQLSchema,
    source: str | Source,
    root_value: Any = None,
    context_value: Any = None,
    variable_values: dict[str, Any] | None = None,
    operation_name: str | None = None,
    field_resolver: GraphQLFieldResolver | None = None,
    type_resolver: GraphQLTypeResolver | None = None,
    middleware: Middleware | None = None,
    executor_class: type[Executor] | None = None,
    is_awaitable: Callable[[Any], TypeGuard[Awaitable]] | None = None,
    is_async_iterable: Callable[[Any], TypeGuard[AsyncIterable]] | None = None,
    hide_suggestions: bool = False,
    abort_signal: AbortSignal | None = None,
    no_location: bool = False,
    max_tokens: int | None = None,
    experimental_fragment_arguments: bool = False,
    rules: Collection[type[ASTValidationRule]] | None = None,
    max_errors: int | None = None,
    harness: GraphQLHarness = default_harness,
    max_lexical_tokens: int | None = None,
    max_comments: int | None = None,
    max_source_length: int | None = None,
    max_fragment_reuse_work: float | None = None,
    create_result_map: Callable[[], dict[str, Any]] | None = None,
) -> ExecutionResult:
    """Execute a GraphQL operation asynchronously.

    Parses, validates, and executes a GraphQL document against a schema.

    This is the primary entry point for fulfilling GraphQL operations. Use this
    when you want a single-call request lifecycle that always needs to be awaited.

    More sophisticated GraphQL servers, such as those which persist queries, may
    wish to separate the validation and execution phases to a static-time tooling
    step and a server runtime step.

    This function does not support incremental delivery (``@defer`` and
    ``@stream``); use :func:`~graphql.execution.experimental_execute_incrementally`
    after parsing and validating when incremental delivery is required.

    :param schema: The schema used for validation or execution.
    :param source: A GraphQL language-formatted string or source object representing
        the requested operation.
    :param root_value: Initial root value passed to the operation.
    :param context_value: Application context value passed to every resolver.
        It is made available as the ``context`` attribute of the resolve info.
    :param variable_values: Runtime variable values keyed by variable name.
    :param operation_name: Name of the operation to execute when the document
        contains multiple operations.
    :param field_resolver: Resolver used when a field does not define its own
        resolver.
    :param type_resolver: Resolver used when an abstract type does not define its own
        resolver.
    :param middleware: The middleware to wrap the resolvers with.
    :param executor_class: The executor class to use to build the executor.
    :param is_awaitable: The predicate to be used for checking whether values are
        awaitable.
    :param is_async_iterable: The predicate to be used for checking whether values
        are async iterables.
    :param hide_suggestions: Whether suggestion text should be omitted from request
        errors.
    :param abort_signal: AbortSignal used to cancel execution, e.g. the signal of an
        :class:`~graphql.AbortController`.
    :param no_location: By default, the parser creates AST nodes that know the
        location in the source that they correspond to. Setting this parameter to
        ``True`` disables that behavior for performance or testing.
    :param max_tokens: Deprecated, use ``max_lexical_tokens`` together with
        ``max_comments`` or ``max_source_length`` instead. Unlike
        ``max_lexical_tokens``, this limit also counts comments.
    :param experimental_fragment_arguments: Allows fragment variable definitions
        and arguments on fragment spreads to be parsed (experimental).
    :param rules: Validation rules to use instead of the specified rules.
    :param max_errors: Maximum number of validation errors before validation stops.
    :param harness: Custom parse, validate, execute, and subscribe functions for this
        request pipeline. Defaults to ``default_harness``.
    :param max_lexical_tokens: The maximum number of lexical tokens allowed within the
        document, to limit the CPU time and memory the parser can burn. This limit
        does not count comments, use ``max_comments`` for these, and it does not limit
        the length of the source text, use ``max_source_length`` for this.
    :param max_comments: The maximum number of comments allowed within the document,
        to limit the memory used by comments in the token linked list.
    :param max_source_length: The maximum length of the source text in code points,
        checked before lexing.
    :param max_fragment_reuse_work: Limit per operation for
        :class:`~graphql.validation.MaxFragmentReuseRule`. Defaults to 50,000 units.
        Use ``math.inf`` to disable this rule. Document-wide limits still apply. The
        default can be changed by assigning to
        ``graphql.validation.validation_context.MAX_FRAGMENT_REUSE_WORK``.
    :param create_result_map: Function creating the dict for the results of the
        fields each time a set of fields is executed. It must return a new empty dict,
        possibly of a subclass. Defaults to creating a plain ``dict``.
    :returns: An execution result or validation errors.

    Execute a complete asynchronous request with variables:

    >>> import asyncio
    >>> from graphql import graphql, build_schema
    >>> schema = build_schema('''
    ...   type Query {
    ...     greeting(name: String!): String
    ...   }
    ... ''')
    >>> result = asyncio.run(graphql(
    ...     schema,
    ...     'query SayHello($name: String!) { greeting(name: $name) }',
    ...     root_value={'greeting': lambda _info, name: f'Hello, {name}!'},
    ...     variable_values={'name': 'Ada'},
    ...     operation_name='SayHello',
    ... ))
    >>> result
    ExecutionResult(data={'greeting': 'Hello, Ada!'}, errors=None)

    This variant supplies context plus custom field and type resolvers:

    >>> schema = build_schema('''
    ...   interface Named {
    ...     name: String!
    ...   }
    ...
    ...   type User implements Named {
    ...     name: String!
    ...   }
    ...
    ...   type Query {
    ...     viewer: Named
    ...   }
    ... ''')
    >>> def field_resolver(source, info, **_args):
    ...     assert info.context['locale'] == 'en'
    ...     return source[info.field_name]
    >>> def type_resolver(value, _info, _abstract_type):
    ...     return 'User' if value['kind'] == 'user' else None
    >>> result = asyncio.run(graphql(
    ...     schema,
    ...     '{ viewer { __typename name } }',
    ...     root_value={'viewer': {'kind': 'user', 'name': 'Ada'}},
    ...     context_value={'locale': 'en'},
    ...     field_resolver=field_resolver,
    ...     type_resolver=type_resolver,
    ... ))
    >>> result
    ExecutionResult(data={'viewer': {'__typename': 'User', 'name': 'Ada'}}, errors=None)

    This variant customizes the request pipeline with a harness:

    >>> from graphql import AbortController
    >>> from graphql.harness import default_harness
    >>> schema = build_schema('''
    ...   type Query {
    ...     greeting: String
    ...   }
    ... ''')
    >>> stages = []
    >>> def record_stage(stage):
    ...     def stage_fn(*args, **kwargs):
    ...         stages.append(stage)
    ...         return getattr(default_harness, stage)(*args, **kwargs)
    ...     return stage_fn
    >>> harness = default_harness._replace(
    ...     parse=record_stage('parse'),
    ...     validate=record_stage('validate'),
    ...     execute=record_stage('execute'),
    ...     subscribe=record_stage('subscribe'),
    ... )
    >>> result = asyncio.run(graphql(
    ...     schema,
    ...     '{ greeting }',
    ...     root_value={'greeting': 'Hello'},
    ...     rules=[],
    ...     max_errors=25,
    ...     hide_suggestions=True,
    ...     no_location=True,
    ...     abort_signal=AbortController().signal,
    ...     harness=harness,
    ... ))
    >>> result
    ExecutionResult(data={'greeting': 'Hello'}, errors=None)
    >>> stages
    ['parse', 'validate', 'execute']
    """
    result = graphql_impl(
        schema,
        source,
        root_value,
        context_value,
        variable_values,
        operation_name,
        field_resolver,
        type_resolver,
        middleware,
        executor_class,
        is_awaitable,
        is_async_iterable,
        hide_suggestions,
        abort_signal,
        no_location,
        max_tokens,
        experimental_fragment_arguments,
        rules,
        max_errors,
        harness,
        max_lexical_tokens,
        max_comments,
        max_source_length,
        max_fragment_reuse_work,
        create_result_map=create_result_map,
    )
    if default_is_awaitable(result):
        return await cast("Awaitable[ExecutionResult]", result)
    return cast("ExecutionResult", result)


def graphql_sync(  # noqa: PLR0913, PLR0917
    schema: GraphQLSchema,
    source: str | Source,
    root_value: Any = None,
    context_value: Any = None,
    variable_values: dict[str, Any] | None = None,
    operation_name: str | None = None,
    field_resolver: GraphQLFieldResolver | None = None,
    type_resolver: GraphQLTypeResolver | None = None,
    middleware: Middleware | None = None,
    executor_class: type[Executor] | None = None,
    check_sync: bool = False,
    hide_suggestions: bool = False,
    abort_signal: AbortSignal | None = None,
    no_location: bool = False,
    max_tokens: int | None = None,
    experimental_fragment_arguments: bool = False,
    rules: Collection[type[ASTValidationRule]] | None = None,
    max_errors: int | None = None,
    harness: GraphQLHarness = default_harness,
    max_lexical_tokens: int | None = None,
    max_comments: int | None = None,
    max_source_length: int | None = None,
    max_fragment_reuse_work: float | None = None,
    create_result_map: Callable[[], dict[str, Any]] | None = None,
) -> ExecutionResult:
    """Execute a GraphQL operation synchronously.

    Parses, validates, and executes a GraphQL document synchronously.

    This function guarantees that execution completes synchronously, or raises an
    error, assuming that all field resolvers are also synchronous. It raises a
    :exc:`RuntimeError` when execution does not complete synchronously.

    :param schema: The schema used for validation or execution.
    :param source: A GraphQL language-formatted string or source object representing
        the requested operation.
    :param root_value: Initial root value passed to the operation.
    :param context_value: Application context value passed to every resolver.
        It is made available as the ``context`` attribute of the resolve info.
    :param variable_values: Runtime variable values keyed by variable name.
    :param operation_name: Name of the operation to execute when the document
        contains multiple operations.
    :param field_resolver: Resolver used when a field does not define its own
        resolver.
    :param type_resolver: Resolver used when an abstract type does not define its own
        resolver.
    :param middleware: The middleware to wrap the resolvers with.
    :param executor_class: The executor class to use to build the executor.
    :param check_sync: Set this to ``True`` to still run checks that no awaitable
        values are returned by resolvers. You can also pass a custom predicate for
        checking whether values are awaitable.
    :param hide_suggestions: Whether suggestion text should be omitted from request
        errors.
    :param abort_signal: AbortSignal used to cancel execution, e.g. the signal of an
        :class:`~graphql.AbortController`.
    :param no_location: By default, the parser creates AST nodes that know the
        location in the source that they correspond to. Setting this parameter to
        ``True`` disables that behavior for performance or testing.
    :param max_tokens: Deprecated, use ``max_lexical_tokens`` together with
        ``max_comments`` or ``max_source_length`` instead. Unlike
        ``max_lexical_tokens``, this limit also counts comments.
    :param experimental_fragment_arguments: Allows fragment variable definitions
        and arguments on fragment spreads to be parsed (experimental).
    :param rules: Validation rules to use instead of the specified rules.
    :param max_errors: Maximum number of validation errors before validation stops.
    :param harness: Custom parse, validate, execute, and subscribe functions for this
        request pipeline. Defaults to ``default_harness``.
    :param max_lexical_tokens: The maximum number of lexical tokens allowed within the
        document, to limit the CPU time and memory the parser can burn. This limit
        does not count comments, use ``max_comments`` for these, and it does not limit
        the length of the source text, use ``max_source_length`` for this.
    :param max_comments: The maximum number of comments allowed within the document,
        to limit the memory used by comments in the token linked list.
    :param max_source_length: The maximum length of the source text in code points,
        checked before lexing.
    :param max_fragment_reuse_work: Limit per operation for
        :class:`~graphql.validation.MaxFragmentReuseRule`. Defaults to 50,000 units.
        Use ``math.inf`` to disable this rule. Document-wide limits still apply. The
        default can be changed by assigning to
        ``graphql.validation.validation_context.MAX_FRAGMENT_REUSE_WORK``.
    :param create_result_map: Function creating the dict for the results of the
        fields each time a set of fields is executed. It must return a new empty dict,
        possibly of a subclass. Defaults to creating a plain ``dict``.
    :returns: Completed execution output, or request errors if parsing or
        validation fails.

    Execute a complete synchronous request with variables:

    >>> from graphql import graphql_sync, build_schema
    >>> schema = build_schema('''
    ...   type Query {
    ...     greeting(name: String!): String
    ...   }
    ... ''')
    >>> result = graphql_sync(
    ...     schema,
    ...     'query SayHello($name: String!) { greeting(name: $name) }',
    ...     root_value={'greeting': lambda _info, name: f'Hello, {name}!'},
    ...     variable_values={'name': 'Ada'},
    ...     operation_name='SayHello',
    ... )
    >>> result
    ExecutionResult(data={'greeting': 'Hello, Ada!'}, errors=None)

    This variant uses a synchronous custom field resolver and context:

    >>> schema = build_schema('''
    ...   type Query {
    ...     greeting: String
    ...   }
    ... ''')
    >>> result = graphql_sync(
    ...     schema,
    ...     '{ greeting }',
    ...     field_resolver=lambda _source, info, **_args: (
    ...         info.context['default_greeting']
    ...     ),
    ...     context_value={'default_greeting': 'Hello'},
    ... )
    >>> result
    ExecutionResult(data={'greeting': 'Hello'}, errors=None)
    """
    is_awaitable = (
        cast("Callable[[Any], TypeGuard[Awaitable]]", check_sync)
        if callable(check_sync)
        else (None if check_sync else assume_not_awaitable)
    )
    is_async_iterable = assume_not_async_iterable if not check_sync else None

    result = graphql_impl(
        schema,
        source,
        root_value,
        context_value,
        variable_values,
        operation_name,
        field_resolver,
        type_resolver,
        middleware,
        executor_class,
        is_awaitable,
        is_async_iterable,
        hide_suggestions,
        abort_signal,
        no_location,
        max_tokens,
        experimental_fragment_arguments,
        rules,
        max_errors,
        harness,
        max_lexical_tokens,
        max_comments,
        max_source_length,
        max_fragment_reuse_work,
        check_sync or False,  # any value but None requires a synchronous request
        create_result_map,
    )
    return cast("ExecutionResult", result)


# Note: Tools that trace GraphQL requests wrap this function, although it is internal,
# and the functions ``execute`` and ``execute_sync`` that it calls. So these should be
# kept, and new parameters should only be added at the end.
def graphql_impl(  # noqa: PLR0913, PLR0917
    schema: GraphQLSchema,
    source: str | Source,
    root_value: Any,
    context_value: Any,
    variable_values: dict[str, Any] | None,
    operation_name: str | None,
    field_resolver: GraphQLFieldResolver | None,
    type_resolver: GraphQLTypeResolver | None,
    middleware: Middleware | None,
    executor_class: type[Executor] | None,
    is_awaitable: Callable[[Any], TypeGuard[Awaitable]] | None,
    is_async_iterable: Callable[[Any], TypeGuard[AsyncIterable]] | None = None,
    hide_suggestions: bool = False,
    abort_signal: AbortSignal | None = None,
    no_location: bool = False,
    max_tokens: int | None = None,
    experimental_fragment_arguments: bool = False,
    rules: Collection[type[ASTValidationRule]] | None = None,
    max_errors: int | None = None,
    harness: GraphQLHarness = default_harness,
    max_lexical_tokens: int | None = None,
    max_comments: int | None = None,
    max_source_length: int | None = None,
    max_fragment_reuse_work: float | None = None,
    check_sync: bool | Callable[[Any], TypeGuard[Awaitable]] | None = None,
    create_result_map: Callable[[], dict[str, Any]] | None = None,
) -> AwaitableOrValue[ExecutionResult]:
    """Execute a query, return asynchronously only if necessary.

    If ``check_sync`` is not ``None``, then the request must complete synchronously, and
    an error is raised at the first stage that returns an awaitable.

    :meta private:
    """
    sync = check_sync is not None

    def execute_document(
        validation_errors: list[GraphQLError], document: DocumentNode
    ) -> AwaitableOrValue[ExecutionResult]:
        if validation_errors:
            return ExecutionResult(data=None, errors=validation_errors)

        if sync and harness.execute is default_harness.execute:
            return execute_sync(
                schema,
                document,
                root_value,
                context_value,
                variable_values,
                operation_name,
                field_resolver,
                type_resolver,
                50,
                middleware,
                executor_class,
                cast("bool", check_sync),  # can also be a function
                hide_suggestions,
                abort_signal,
                single_payload_schema=True,
                create_result_map=create_result_map,
            )

        # Pass this option only when set, so that a custom harness
        # with an execute function that does not know it keeps working.
        options: dict[str, Any] = (
            {}
            if create_result_map is None
            else {"create_result_map": create_result_map}
        )

        result = harness.execute(
            schema,
            document,
            root_value,
            context_value,
            variable_values,
            operation_name,
            field_resolver,
            type_resolver,
            None,
            50,
            False,
            middleware,
            executor_class,
            is_awaitable,
            is_async_iterable,
            hide_suggestions=hide_suggestions,
            abort_signal=abort_signal,
            **options,
        )
        return require_synchronous(result) if sync else result

    def validate_and_execute(
        document: DocumentNode,
    ) -> AwaitableOrValue[ExecutionResult]:
        validation_errors = harness.validate(
            schema,
            document,
            rules,
            max_errors,
            hide_suggestions=hide_suggestions,
            **get_validation_limits(max_fragment_reuse_work),
        )
        if sync:
            validation_errors = require_synchronous(validation_errors)
        elif default_is_awaitable(validation_errors):
            awaitable_errors = cast("Awaitable[list[GraphQLError]]", validation_errors)

            async def await_validation() -> ExecutionResult:
                result = execute_document(await awaitable_errors, document)
                if default_is_awaitable(result):
                    return await cast("Awaitable[ExecutionResult]", result)
                return cast("ExecutionResult", result)

            return await_validation()

        return execute_document(cast("list[GraphQLError]", validation_errors), document)

    document: Any = parse_request(
        schema,
        source,
        harness,
        no_location,
        max_tokens,
        experimental_fragment_arguments,
        max_lexical_tokens,
        max_comments,
        max_source_length,
    )
    if sync:
        document = require_synchronous(document)
    elif default_is_awaitable(document):
        awaitable_document: Awaitable[DocumentNode] = document

        async def await_document() -> ExecutionResult:
            try:
                parsed_document = await awaitable_document
            except GraphQLError as error:
                return ExecutionResult(data=None, errors=[error])
            if isinstance(parsed_document, ExecutionResult):
                return parsed_document
            result = validate_and_execute(parsed_document)
            if default_is_awaitable(result):
                return await cast("Awaitable[ExecutionResult]", result)
            return cast("ExecutionResult", result)

        return await_document()

    if isinstance(document, ExecutionResult):
        return document
    return validate_and_execute(document)


def require_synchronous(value: AwaitableOrValue[T]) -> T:
    """Assert that the given result of a request stage is not awaitable.

    :meta private:
    """
    if default_is_awaitable(value):
        discard_awaitable(value)
        raise RuntimeError(SYNC_EXECUTION_ERROR)
    return cast("T", value)


def parse_request(
    schema: GraphQLSchema,
    source: str | Source,
    harness: GraphQLHarness,
    no_location: bool,
    max_tokens: int | None,
    experimental_fragment_arguments: bool,
    max_lexical_tokens: int | None,
    max_comments: int | None,
    max_source_length: int | None,
) -> AwaitableOrValue[DocumentNode] | ExecutionResult:
    """Validate the schema and parse the source of a request.

    Returns an execution result with only errors if one of these steps fails.

    :meta private:
    """
    if schema_validation_errors := validate_schema(schema):
        return ExecutionResult(data=None, errors=schema_validation_errors)

    # Pass these limits only when set, so that a custom harness
    # with a parse function that does not know them keeps working.
    parse_limits = {
        name: limit
        for name, limit in (
            ("max_lexical_tokens", max_lexical_tokens),
            ("max_comments", max_comments),
            ("max_source_length", max_source_length),
        )
        if limit is not None
    }

    try:
        return harness.parse(
            source,
            no_location=no_location,
            max_tokens=max_tokens,
            experimental_fragment_arguments=experimental_fragment_arguments,
            **parse_limits,
        )
    except GraphQLError as error:
        return ExecutionResult(data=None, errors=[error])


def get_validation_limits(max_fragment_reuse_work: float | None) -> dict[str, Any]:
    """Get the limits that must be passed to the validation function.

    They are passed only when set, so that a custom harness with a validation function
    that does not know them keeps working.

    :meta private:
    """
    if max_fragment_reuse_work is None:
        return {}
    return {"max_fragment_reuse_work": max_fragment_reuse_work}
