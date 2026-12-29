"""GraphQL execution"""

from asyncio import Future, ensure_future, gather, get_running_loop
from collections import OrderedDict, deque
from collections.abc import Mapping
from contextlib import suppress
from inspect import isawaitable, iscoroutine
from typing import (
    Any,
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    NoReturn,
    Optional,
    Set,
    Sized,
    Tuple,
    Type,
    Union,
    cast,
)

try:
    from typing import TypedDict
except ImportError:  # Python < 3.8
    from typing_extensions import TypedDict

from ..error import GraphQLError, GraphQLFormattedError, located_error
from ..language import (
    DocumentNode,
    FieldNode,
    FragmentDefinitionNode,
    OperationDefinitionNode,
    OperationType,
)
from ..pyutils import (
    AwaitableOrValue,
    Path,
    Undefined,
    inspect,
    is_iterable,
)
from ..pyutils import (
    is_awaitable as default_is_awaitable,
)
from ..type import (
    GraphQLAbstractType,
    GraphQLField,
    GraphQLFieldResolver,
    GraphQLLeafType,
    GraphQLList,
    GraphQLNonNull,
    GraphQLNullableType,
    GraphQLObjectType,
    GraphQLOutputType,
    GraphQLResolveInfo,
    GraphQLSchema,
    GraphQLTypeResolver,
    SchemaMetaFieldDef,
    TypeMetaFieldDef,
    TypeNameMetaFieldDef,
    assert_valid_schema,
    get_nullable_type,
    is_abstract_type,
    is_leaf_type,
    is_list_type,
    is_non_null_type,
    is_object_type,
)
from .collect_fields import collect_fields, collect_sub_fields
from .middleware import MiddlewareManager
from .values import get_argument_values, get_variable_values

__all__ = [
    "assert_valid_execution_arguments",
    "default_field_resolver",
    "default_type_resolver",
    "execute",
    "execute_sync",
    "get_field_def",
    "ExecutionResult",
    "ExecutionContext",
    "FormattedExecutionResult",
    "Middleware",
]

SELECTIONS_NESTED_TOO_DEEPLY = "Selections are nested too deeply. Execution aborted."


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


class FormattedExecutionResult(TypedDict, total=False):
    """Formatted execution result

    A JSON-serializable GraphQL execution result.
    """

    errors: List[GraphQLFormattedError]
    """Errors raised while parsing, validating, or executing the operation."""

    data: Optional[Dict[str, Any]]
    """Data returned by execution, or None when execution could not produce data."""

    extensions: Dict[str, Any]
    """Extension fields to include in the formatted result."""


class ExecutionResult:
    """The result of GraphQL execution.

    Represents the response produced by executing a GraphQL operation.

    - ``data`` is the result of a successful execution of the query.
    - ``errors`` is included when any errors occurred as a non-empty list.
    - ``extensions`` is reserved for adding non-standard properties.

    :param data: Data returned by execution, or None when execution could not produce
        data.
    :param errors: Errors raised while parsing, validating, or executing the operation.
    :param extensions: Extension fields to include in the formatted result.

    >>> from graphql import ExecutionResult, GraphQLError
    >>> result = ExecutionResult(
    ...     data={'greeting': None},
    ...     errors=[GraphQLError('Resolver failed.', path=['greeting'])],
    ...     extensions={'cost': 1},
    ... )
    >>> result.data
    {'greeting': None}
    >>> result.formatted
    {'data': {'greeting': None},
     'errors': [{'message': 'Resolver failed.', 'path': ['greeting']}],
     'extensions': {'cost': 1}}

    For backward compatibility, the result can also be unpacked as a tuple:

    >>> data, errors = result
    >>> errors[0].message
    'Resolver failed.'
    """

    __slots__ = "data", "errors", "extensions"

    data: Optional[Dict[str, Any]]
    """Data returned by execution, or None when execution could not produce data."""

    errors: Optional[List[GraphQLError]]
    """Errors raised while parsing, validating, or executing the operation."""

    extensions: Optional[Dict[str, Any]]
    """Extension fields to include in the formatted result."""

    def __init__(
        self,
        data: Optional[Dict[str, Any]] = None,
        errors: Optional[List[GraphQLError]] = None,
        extensions: Optional[Dict[str, Any]] = None,
    ):
        self.data = data
        self.errors = errors
        self.extensions = extensions

    def __repr__(self) -> str:
        name = self.__class__.__name__
        ext = "" if self.extensions is None else f", extensions={self.extensions}"
        return f"{name}(data={self.data!r}, errors={self.errors!r}{ext})"

    def __iter__(self) -> Iterable[Any]:
        return iter((self.data, self.errors))

    @property
    def formatted(self) -> FormattedExecutionResult:
        """Get execution result formatted according to the specification."""
        formatted: FormattedExecutionResult = {"data": self.data}
        if self.errors is not None:
            formatted["errors"] = [error.formatted for error in self.errors]
        if self.extensions is not None:
            formatted["extensions"] = self.extensions
        return formatted

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, dict):
            if "extensions" not in other:
                return other == dict(data=self.data, errors=self.errors)
            return other == dict(
                data=self.data, errors=self.errors, extensions=self.extensions
            )
        if isinstance(other, tuple):
            if len(other) == 2:
                return other == (self.data, self.errors)
            return other == (self.data, self.errors, self.extensions)
        return (
            isinstance(other, self.__class__)
            and other.data == self.data
            and other.errors == self.errors
            and other.extensions == self.extensions
        )

    def __ne__(self, other: Any) -> bool:
        return not self == other


Middleware = Optional[Union[Tuple, List, MiddlewareManager]]


class CollectedErrors:
    """A list of errors collected during execution, ignoring nulled positions.

    For internal use only.
    """

    _error_positions: Set[Optional[Path]]
    _errors: List[GraphQLError]

    def __init__(self) -> None:
        self._error_positions = set()
        self._errors = []

    @property
    def errors(self) -> List[GraphQLError]:
        return self._errors

    def add(self, error: GraphQLError, path: Optional[Path]) -> None:
        # Do not modify errors list if the execution position for this error or
        # any of its ancestors has already been nulled via error propagation.
        # This check should be unnecessary for implementations able to implement
        # actual cancellation.
        if self._has_nulled_position(path):
            return
        self._error_positions.add(path)
        self._errors.append(error)

    def _has_nulled_position(self, start_path: Optional[Path]) -> bool:
        path = start_path
        while path is not None:
            if path in self._error_positions:
                return True
            path = path.prev
        return None in self._error_positions


class ExecutionContext:
    """Data that must be available at all points during query execution.

    Namely, schema of the type system that is currently executing, and the fragments
    defined in the query document.

    The execution context is normally created with the ``build()`` class method from
    the arguments passed to :func:`~graphql.execution.execute`. You can pass a subclass
    as ``execution_context_class`` to :func:`~graphql.execution.execute` in order to
    customize the execution; the methods used internally for executing and completing
    fields are not part of the public API, though.

    :param schema: The schema of the type system that is currently executing.
    :param fragments: The fragment definitions of the document, keyed by name.
    :param root_value: Initial root value passed to the operation.
    :param context_value: Application context value passed to every resolver.
    :param operation: The operation that is executed.
    :param variable_values: The coerced variable values keyed by variable name.
    :param field_resolver: Resolver used when a field does not define its own
        resolver.
    :param type_resolver: Resolver used when an abstract type does not define its own
        resolver.
    :param subscribe_field_resolver: Resolver used for the root subscription field.
    :param collected_errors: The errors collected during execution.
    :param middleware_manager: The manager for the middleware that wraps the field
        resolvers, if any.
    :param is_awaitable: The predicate to be used for checking whether values are
        awaitable. If not provided, the default predicate is used.

    >>> from graphql import ExecutionContext, build_schema, parse
    >>> schema = build_schema('type Query { greeting: String }')
    >>> context = ExecutionContext.build(
    ...     schema, parse('query Greeting { greeting }'), {'greeting': 'Hello'}
    ... )
    >>> context.operation.name.value
    'Greeting'
    >>> context.root_value
    {'greeting': 'Hello'}

    If the context cannot be built, a list of errors is returned instead:

    >>> ExecutionContext.build(schema, parse('{ greeting }'), operation_name='Other')
    [GraphQLError("Unknown operation named 'Other'.")]
    """

    schema: GraphQLSchema
    """The schema of the type system that is currently executing."""

    fragments: Dict[str, FragmentDefinitionNode]
    """The fragment definitions of the document, keyed by name."""

    root_value: Any
    """Initial root value passed to the operation."""

    context_value: Any
    """Application context value passed to every resolver."""

    operation: OperationDefinitionNode
    """The operation that is executed."""

    variable_values: Dict[str, Any]
    """The coerced variable values keyed by variable name."""

    field_resolver: GraphQLFieldResolver
    """Resolver used when a field does not define its own resolver."""

    type_resolver: GraphQLTypeResolver
    """Resolver used when an abstract type does not define its own resolver."""

    subscribe_field_resolver: GraphQLFieldResolver
    """Resolver used for the root subscription field."""

    collected_errors: CollectedErrors
    """The errors collected during execution."""

    middleware_manager: Optional[MiddlewareManager]
    """The manager for the middleware that wraps the field resolvers, if any."""

    is_awaitable = staticmethod(default_is_awaitable)

    def __init__(
        self,
        schema: GraphQLSchema,
        fragments: Dict[str, FragmentDefinitionNode],
        root_value: Any,
        context_value: Any,
        operation: OperationDefinitionNode,
        variable_values: Dict[str, Any],
        field_resolver: GraphQLFieldResolver,
        type_resolver: GraphQLTypeResolver,
        subscribe_field_resolver: GraphQLFieldResolver,
        collected_errors: CollectedErrors,
        middleware_manager: Optional[MiddlewareManager],
        is_awaitable: Optional[Callable[[Any], bool]],
    ) -> None:
        self.schema = schema
        self.fragments = fragments
        self.root_value = root_value
        self.context_value = context_value
        self.operation = operation
        self.variable_values = variable_values
        self.field_resolver = field_resolver
        self.type_resolver = type_resolver
        self.subscribe_field_resolver = subscribe_field_resolver
        self.collected_errors = collected_errors
        self.middleware_manager = middleware_manager
        if is_awaitable:
            self.is_awaitable = is_awaitable  # type: ignore
        self._subfields_cache: Dict[Tuple, Dict[str, List[FieldNode]]] = {}
        self._subfields_errors: Dict[Tuple, GraphQLError] = {}
        self._background_futures: Set[Future] = set()

    @classmethod
    def build(
        cls,
        schema: GraphQLSchema,
        document: DocumentNode,
        root_value: Any = None,
        context_value: Any = None,
        raw_variable_values: Optional[Dict[str, Any]] = None,
        operation_name: Optional[str] = None,
        field_resolver: Optional[GraphQLFieldResolver] = None,
        type_resolver: Optional[GraphQLTypeResolver] = None,
        subscribe_field_resolver: Optional[GraphQLFieldResolver] = None,
        max_coercion_errors: int = 50,
        middleware: Optional[Middleware] = None,
        is_awaitable: Optional[Callable[[Any], bool]] = None,
        hide_suggestions: bool = False,
    ) -> Union[List[GraphQLError], "ExecutionContext"]:
        """Build an execution context

        Constructs a ExecutionContext object from the arguments passed to execute, which
        we will pass throughout the other execution methods.

        Returns a list of GraphQLErrors if a valid execution context cannot be created.

        For internal use only.

        :meta private:
        """
        operation: Optional[OperationDefinitionNode] = None
        fragments: Dict[str, FragmentDefinitionNode] = {}
        middleware_manager: Optional[MiddlewareManager] = None
        if middleware is not None:
            if isinstance(middleware, (list, tuple)):
                middleware_manager = MiddlewareManager(*middleware)
            elif isinstance(middleware, MiddlewareManager):
                middleware_manager = middleware
            else:
                raise TypeError(
                    "Middleware must be passed as a list or tuple of functions"
                    " or objects, or as a single MiddlewareManager object."
                    f" Got {inspect(middleware)} instead."
                )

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
                fragments[definition.name.value] = definition

        if not operation:
            if operation_name is not None:
                return [GraphQLError(f"Unknown operation named '{operation_name}'.")]
            return [GraphQLError("Must provide an operation.")]

        coerced_variable_values = get_variable_values(
            schema,
            operation.variable_definitions or (),
            raw_variable_values or {},
            max_errors=max_coercion_errors,
            hide_suggestions=hide_suggestions,
        )

        if isinstance(coerced_variable_values, list):
            return coerced_variable_values  # errors

        return cls(
            schema,
            fragments,
            root_value,
            context_value,
            operation,
            coerced_variable_values,  # coerced values
            field_resolver or default_field_resolver,
            type_resolver or default_type_resolver,
            subscribe_field_resolver or default_field_resolver,
            CollectedErrors(),
            middleware_manager,
            is_awaitable,
        )

    @staticmethod
    def build_response(
        data: Optional[Dict[str, Any]], errors: List[GraphQLError]
    ) -> ExecutionResult:
        """Build response.

        Given a completed execution context and data, build the (data, errors) response
        defined by the "Response" section of the GraphQL spec.

        :meta private:
        """
        if not errors:
            return ExecutionResult(data, None)
        # Sort the error list in order to make it deterministic, since we might have
        # been using parallel execution.
        errors.sort(
            key=lambda error: (error.locations or [], error.path or [], error.message)
        )
        return ExecutionResult(data, errors)

    def execute_operation(
        self, operation: OperationDefinitionNode, root_value: Any
    ) -> Optional[AwaitableOrValue[Any]]:
        """Execute an operation.

        Implements the "Executing operations" section of the spec.

        :meta private:
        """
        root_type = self.schema.get_root_type(operation.operation)
        if root_type is None:
            raise GraphQLError(
                "Schema is not configured to execute"
                f" {operation.operation.value} operation.",
                operation,
            )

        try:
            root_fields = collect_fields(
                self.schema,
                self.fragments,
                self.variable_values,
                root_type,
                operation.selection_set,
            )
        except RecursionError:
            root_fields = None
        # Leave the block above first, or the RecursionError would be kept as the
        # context of this error and keep all the frames of the recursion alive.
        if root_fields is None:
            raise GraphQLError(SELECTIONS_NESTED_TOO_DEEPLY, operation)

        path = None

        return (
            self.execute_fields_serially
            if operation.operation == OperationType.MUTATION
            else self.execute_fields
        )(root_type, root_value, path, root_fields)

    def execute_fields_serially(
        self,
        parent_type: GraphQLObjectType,
        source_value: Any,
        path: Optional[Path],
        fields: Dict[str, List[FieldNode]],
    ) -> AwaitableOrValue[Dict[str, Any]]:
        """Execute the given fields serially.

        Implements the "Executing selection sets" section of the spec
        for fields that must be executed serially.

        :meta private:
        """
        results: AwaitableOrValue[Dict[str, Any]] = {}
        is_awaitable = self.is_awaitable
        for response_name, field_nodes in fields.items():
            field_path = Path(path, response_name, parent_type.name)
            result = self.execute_field(
                parent_type, source_value, field_nodes, field_path
            )
            if result is Undefined:
                continue
            if is_awaitable(results):
                # noinspection PyShadowingNames
                async def await_and_set_result(
                    results: Awaitable[Dict[str, Any]],
                    response_name: str,
                    result: AwaitableOrValue[Any],
                ) -> Dict[str, Any]:
                    awaited_results = await results
                    awaited_results[response_name] = (
                        await result if is_awaitable(result) else result
                    )
                    return awaited_results

                results = await_and_set_result(
                    cast(Awaitable, results), response_name, result
                )
            elif is_awaitable(result):
                # noinspection PyShadowingNames
                async def set_result(
                    results: Dict[str, Any],
                    response_name: str,
                    result: Awaitable,
                ) -> Dict[str, Any]:
                    results[response_name] = await result
                    return results

                results = set_result(
                    cast(Dict[str, Any], results), response_name, result
                )
            else:
                cast(Dict[str, Any], results)[response_name] = result
        return results

    def execute_fields(
        self,
        parent_type: GraphQLObjectType,
        source_value: Any,
        path: Optional[Path],
        fields: Dict[str, List[FieldNode]],
    ) -> AwaitableOrValue[Dict[str, Any]]:
        """Execute the given fields concurrently.

        Implements the "Executing selection sets" section of the spec
        for fields that may be executed in parallel.

        :meta private:
        """
        results = {}
        is_awaitable = self.is_awaitable
        awaitable_fields: List[str] = []
        append_awaitable = awaitable_fields.append
        for response_name, field_nodes in fields.items():
            field_path = Path(path, response_name, parent_type.name)
            result = self.execute_field(
                parent_type, source_value, field_nodes, field_path
            )
            if result is not Undefined:
                results[response_name] = result
                if is_awaitable(result):
                    append_awaitable(response_name)

        #  If there are no coroutines, we can just return the object
        if not awaitable_fields:
            return results

        # Otherwise, results is a map from field name to the result of resolving that
        # field, which is possibly a coroutine object. Return a coroutine object that
        # will yield this same map, but with any coroutines awaited in parallel and
        # replaced with the values they yielded.
        async def get_results() -> Dict[str, Any]:
            results.update(
                zip(
                    awaitable_fields,
                    await gather(*(results[field] for field in awaitable_fields)),
                )
            )
            return results

        return get_results()

    def build_resolve_info(
        self,
        field_def: GraphQLField,
        field_nodes: List[FieldNode],
        parent_type: GraphQLObjectType,
        path: Path,
    ) -> GraphQLResolveInfo:
        """Build the GraphQLResolveInfo object.

        For internal use only.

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
            self.fragments,
            self.root_value,
            self.operation,
            self.variable_values,
            self.context_value,
            self.is_awaitable,
        )

    def execute_field(
        self,
        parent_type: GraphQLObjectType,
        source: Any,
        field_nodes: List[FieldNode],
        path: Path,
    ) -> AwaitableOrValue[Any]:
        """Resolve the field on the given source object.

        Implements the "Executing fields" section of the spec.

        In particular, this method figures out the value that the field returns by
        calling its resolve function, then calls complete_value to await coroutine
        objects, serialize scalars, or execute the sub-selection-set for objects.

        :meta private:
        """
        field_def = get_field_def(self.schema, parent_type, field_nodes[0])
        if not field_def:
            return Undefined

        return_type = field_def.type
        resolve_fn = field_def.resolve or self.field_resolver

        if self.middleware_manager:
            resolve_fn = self.middleware_manager.get_field_resolver(resolve_fn)

        info = self.build_resolve_info(field_def, field_nodes, parent_type, path)

        # Get the resolve function, regardless of if its result is normal or abrupt
        # (error).
        try:
            # Build a dictionary of arguments from the field.arguments AST, using the
            # variables scope to fulfill any variable references.
            args = get_argument_values(field_def, field_nodes[0], self.variable_values)

            # Note that contrary to the JavaScript implementation, we pass the context
            # value as part of the resolve info.
            result = resolve_fn(source, info, **args)

            if self.is_awaitable(result):
                # noinspection PyShadowingNames
                async def await_result() -> Any:
                    try:
                        completed = self.complete_value(
                            return_type, field_nodes, info, path, await result
                        )
                        if self.is_awaitable(completed):
                            return await completed
                        return completed
                    except Exception as raw_error:
                        error = located_error(
                            raw_error, to_error_nodes(field_nodes), path.as_list()
                        )
                        self.handle_field_error(error, return_type, path)
                        return None

                return await_result()

            completed = self.complete_value(
                return_type, field_nodes, info, path, result
            )
            if self.is_awaitable(completed):
                # noinspection PyShadowingNames
                async def await_completed() -> Any:
                    try:
                        return await completed
                    except Exception as raw_error:
                        error = located_error(
                            raw_error, to_error_nodes(field_nodes), path.as_list()
                        )
                        self.handle_field_error(error, return_type, path)
                        return None

                return await_completed()

            return completed
        except Exception as raw_error:
            error = located_error(
                raw_error, to_error_nodes(field_nodes), path.as_list()
            )
            self.handle_field_error(error, return_type, path)
            return None

    def handle_field_error(
        self,
        error: GraphQLError,
        return_type: GraphQLOutputType,
        path: Path,
    ) -> None:
        """Handle an error that occurred while resolving or completing a field.

        Errors of non-nullable fields are propagated to the parent field, other errors
        are collected and the field value is resolved as null.

        :meta private:
        """
        # If the field type is non-nullable, then it is resolved without any protection
        # from errors, however it still properly locates the error.
        if is_non_null_type(return_type):
            raise error
        # Otherwise, error protection is applied, logging the error and resolving a
        # null value for this field if one is encountered.
        self.collected_errors.add(error, path)
        return None

    def complete_value(
        self,
        return_type: GraphQLOutputType,
        field_nodes: List[FieldNode],
        info: GraphQLResolveInfo,
        path: Path,
        result: Any,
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
        value of the type by calling the ``serialize`` method of GraphQL type
        definition.

        If the field is an abstract type, determine the runtime type of the value and
        then complete based on that type.

        Otherwise, the field type expects a sub-selection set, and will complete the
        value by evaluating all sub-selections.

        :meta private:
        """
        # If result is an Exception, throw a located error.
        if isinstance(result, Exception):
            raise result

        # If field type is NonNull, complete for inner type, and throw field error if
        # result is null.
        if is_non_null_type(return_type):
            completed = self.complete_value(
                cast(GraphQLNonNull, return_type).of_type,
                field_nodes,
                info,
                path,
                result,
            )
            if completed is None:
                raise TypeError(
                    "Cannot return null for non-nullable field"
                    f" {info.parent_type.name}.{info.field_name}."
                )
            return completed

        # If result value is null or undefined then return null.
        if result is None or result is Undefined:
            return None

        # If field type is List, complete each item in the list with inner type
        if is_list_type(return_type):
            return self.complete_list_value(
                cast(GraphQLList, return_type), field_nodes, info, path, result
            )

        # If field type is a leaf type, Scalar or Enum, serialize to a valid value,
        # returning null if serialization is not possible.
        if is_leaf_type(return_type):
            return self.complete_leaf_value(cast(GraphQLLeafType, return_type), result)

        # If field type is an abstract type, Interface or Union, determine the runtime
        # Object type and complete for that type.
        if is_abstract_type(return_type):
            return self.complete_abstract_value(
                cast(GraphQLAbstractType, return_type), field_nodes, info, path, result
            )

        # If field type is Object, execute and complete all sub-selections.
        if is_object_type(return_type):
            return self.complete_object_value(
                cast(GraphQLObjectType, return_type), field_nodes, info, path, result
            )

        # Not reachable. All possible output types have been considered.
        raise TypeError(  # pragma: no cover
            "Cannot complete value of unexpected output type:"
            f" '{inspect(return_type)}'."
        )

    def complete_list_value(
        self,
        return_type: GraphQLList[GraphQLOutputType],
        field_nodes: List[FieldNode],
        info: GraphQLResolveInfo,
        path: Path,
        result: Union[AsyncIterable[Any], Iterable[Any]],
    ) -> AwaitableOrValue[List[Any]]:
        """Complete a list value.

        Complete a list value by completing each item in the list with the inner type.

        :meta private:
        """
        item_type = return_type.of_type
        is_awaitable = self.is_awaitable

        if not is_iterable(result):
            # experimental: allow async iterables
            if isinstance(result, AsyncIterable):
                # noinspection PyShadowingNames
                async def async_iterable_to_list(
                    async_result: AsyncIterable[Any],
                ) -> Any:
                    sync_result: List[Any] = []
                    try:
                        async for item in async_result:
                            sync_result.append(item)
                    except Exception:
                        self.settle_in_background(
                            collect_iterator_awaitables(
                                iter(sync_result), is_awaitable, item_type
                            )
                        )
                        raise
                    completed = self.complete_list_value(
                        return_type, field_nodes, info, path, sync_result
                    )
                    if self.is_awaitable(completed):
                        return await cast(Awaitable[List[Any]], completed)
                    return completed

                return async_iterable_to_list(result)

            raise GraphQLError(
                "Expected Iterable, but did not find one for field"
                f" '{info.parent_type.name}.{info.field_name}'."
            )
        result = cast(Iterable[Any], result)

        # This is specified as a simple map, however we're optimizing the path where
        # the list contains no coroutine objects by avoiding creating another coroutine
        # object.
        awaitable_indices: List[int] = []
        append_awaitable = awaitable_indices.append
        completed_results: List[Any] = []
        append_result = completed_results.append
        iterator = iter(result)
        reading = True
        try:
            for index, item in enumerate(iterator):
                reading = False
                # No need to modify the info object containing the path, since from
                # here on it is not ever accessed by resolver functions.
                item_path = path.add_key(index, None)
                completed_item: AwaitableOrValue[Any]
                if is_awaitable(item):
                    # noinspection PyShadowingNames
                    async def await_completed(item: Any, item_path: Path) -> Any:
                        try:
                            completed = self.complete_value(
                                item_type, field_nodes, info, item_path, await item
                            )
                            if is_awaitable(completed):
                                return await completed
                            return completed
                        except Exception as raw_error:
                            error = located_error(
                                raw_error,
                                to_error_nodes(field_nodes),
                                item_path.as_list(),
                            )
                            self.handle_field_error(error, item_type, item_path)
                            return None

                    completed_item = await_completed(item, item_path)
                else:
                    try:
                        completed_item = self.complete_value(
                            item_type, field_nodes, info, item_path, item
                        )
                        if is_awaitable(completed_item):
                            # noinspection PyShadowingNames
                            async def await_completed(
                                item: Any, item_path: Path
                            ) -> Any:
                                try:
                                    return await item
                                except Exception as raw_error:
                                    error = located_error(
                                        raw_error,
                                        to_error_nodes(field_nodes),
                                        item_path.as_list(),
                                    )
                                    self.handle_field_error(error, item_type, item_path)
                                    return None

                            completed_item = await_completed(completed_item, item_path)
                    except Exception as raw_error:
                        error = located_error(
                            raw_error, to_error_nodes(field_nodes), item_path.as_list()
                        )
                        self.handle_field_error(error, item_type, item_path)
                        completed_item = None

                if is_awaitable(completed_item):
                    append_awaitable(index)
                append_result(completed_item)
                reading = True
        except Exception:
            # Settle the awaitable items in the background before they would be
            # orphaned, including the remaining items of a collection. Unlike in
            # GraphQL.js, other iterators are closed without reading them to the end,
            # because they usually create their items only when these are requested.
            awaitables = [completed_results[index] for index in awaitable_indices]
            if reading or not is_materialized(result, iterator):
                close_iterator(iterator)
            else:
                awaitables.extend(
                    collect_iterator_awaitables(iterator, is_awaitable, item_type)
                )
            self.settle_in_background(awaitables)
            raise

        if not awaitable_indices:
            return completed_results

        # noinspection PyShadowingNames
        async def get_completed_results() -> List[Any]:
            for index, result in zip(
                awaitable_indices,
                await gather(
                    *(completed_results[index] for index in awaitable_indices)
                ),
            ):
                completed_results[index] = result
            return completed_results

        return get_completed_results()

    def settle_in_background(self, awaitables: List[Awaitable[Any]]) -> None:
        """Settle the given pending awaitables in the background.

        A bubbling synchronous error must not wait for pending awaitables of the same
        list, but they must still be settled so that their errors can be observed
        before they would be orphaned. Without a running event loop the awaitables can
        never run. Pending coroutines are then closed instead to dispose of them.

        :meta private:
        """
        if not awaitables:
            return
        try:
            get_running_loop()
        except RuntimeError:  # no running event loop
            for awaitable in awaitables:
                if iscoroutine(awaitable):
                    awaitable.close()
            return
        future = gather(*ensure_futures(awaitables), return_exceptions=True)
        background_futures = self._background_futures
        background_futures.add(future)
        future.add_done_callback(background_futures.discard)

    @staticmethod
    def complete_leaf_value(return_type: GraphQLLeafType, result: Any) -> Any:
        """Complete a leaf value.

        Complete a Scalar or Enum by serializing to a valid value, returning null if
        serialization is not possible.

        :meta private:
        """
        serialized_result = return_type.serialize(result)
        if serialized_result is Undefined or serialized_result is None:
            raise TypeError(
                f"Expected `{inspect(return_type)}.serialize({inspect(result)})`"
                f" to return non-nullable value, returned: {inspect(serialized_result)}"
            )
        return serialized_result

    def complete_abstract_value(
        self,
        return_type: GraphQLAbstractType,
        field_nodes: List[FieldNode],
        info: GraphQLResolveInfo,
        path: Path,
        result: Any,
    ) -> AwaitableOrValue[Any]:
        """Complete an abstract value.

        Complete a value of an abstract type by determining the runtime object type of
        that value, then complete the value for that type.

        :meta private:
        """
        resolve_type_fn = return_type.resolve_type or self.type_resolver
        runtime_type = resolve_type_fn(result, info, return_type)

        if self.is_awaitable(runtime_type):
            runtime_type = cast(Awaitable, runtime_type)

            async def await_complete_object_value() -> Any:
                value = self.complete_object_value(
                    self.ensure_valid_runtime_type(
                        await runtime_type,  # type: ignore
                        return_type,
                        field_nodes,
                        info,
                        result,
                    ),
                    field_nodes,
                    info,
                    path,
                    result,
                )
                if self.is_awaitable(value):
                    return await value  # type: ignore
                return value  # pragma: no cover

            return await_complete_object_value()
        runtime_type = cast(Optional[str], runtime_type)

        return self.complete_object_value(
            self.ensure_valid_runtime_type(
                runtime_type, return_type, field_nodes, info, result
            ),
            field_nodes,
            info,
            path,
            result,
        )

    def ensure_valid_runtime_type(
        self,
        runtime_type_name: Any,
        return_type: GraphQLAbstractType,
        field_nodes: List[FieldNode],
        info: GraphQLResolveInfo,
        result: Any,
    ) -> GraphQLObjectType:
        """Ensure that the resolved runtime type is a valid possible object type.

        Returns the runtime object type for the given type name, or raises a
        GraphQLError if that type is not a valid object type for the abstract type.

        :meta private:
        """
        if runtime_type_name is None:
            raise GraphQLError(
                f"Abstract type '{return_type.name}' must resolve"
                " to an Object type at runtime"
                f" for field '{info.parent_type.name}.{info.field_name}'."
                f" Either the '{return_type.name}' type should provide"
                " a 'resolve_type' function or each possible type should provide"
                " an 'is_type_of' function.",
                to_error_nodes(field_nodes),
            )

        if is_object_type(runtime_type_name):  # pragma: no cover
            raise GraphQLError(
                "Support for returning GraphQLObjectType from resolve_type was"
                " removed in GraphQL-core 3.2, please return type name instead."
            )

        if not isinstance(runtime_type_name, str):
            raise GraphQLError(
                f"Abstract type '{return_type.name}' must resolve"
                " to an Object type at runtime"
                f" for field '{info.parent_type.name}.{info.field_name}' with value"
                f" {inspect(result)}, received '{inspect(runtime_type_name)}'.",
                to_error_nodes(field_nodes),
            )

        runtime_type = self.schema.get_type(runtime_type_name)

        if runtime_type is None:
            raise GraphQLError(
                f"Abstract type '{return_type.name}' was resolved to a type"
                f" '{runtime_type_name}' that does not exist inside the schema.",
                to_error_nodes(field_nodes),
            )

        if not is_object_type(runtime_type):
            raise GraphQLError(
                f"Abstract type '{return_type.name}' was resolved"
                f" to a non-object type '{runtime_type_name}'.",
                to_error_nodes(field_nodes),
            )

        runtime_type = cast(GraphQLObjectType, runtime_type)

        if not self.schema.is_sub_type(return_type, runtime_type):
            raise GraphQLError(
                f"Runtime Object type '{runtime_type.name}' is not a possible"
                f" type for '{return_type.name}'.",
                to_error_nodes(field_nodes),
            )

        return runtime_type

    def complete_object_value(
        self,
        return_type: GraphQLObjectType,
        field_nodes: List[FieldNode],
        info: GraphQLResolveInfo,
        path: Path,
        result: Any,
    ) -> AwaitableOrValue[Dict[str, Any]]:
        """Complete an Object value by executing all sub-selections.

        :meta private:
        """
        # Collect sub-fields to execute to complete this value.
        sub_field_nodes = self.collect_subfields(return_type, field_nodes)

        # If there is an `is_type_of()` predicate function, call it with the current
        # result. If `is_type_of()` returns False, then raise an error rather than
        #  continuing execution.
        if return_type.is_type_of:
            is_type_of = return_type.is_type_of(result, info)

            if self.is_awaitable(is_type_of):

                async def execute_subfields_async() -> Dict[str, Any]:
                    if not await is_type_of:  # type: ignore
                        raise invalid_return_type_error(
                            return_type, result, field_nodes
                        )
                    return self.execute_fields(
                        return_type, result, path, sub_field_nodes
                    )  # type: ignore

                return execute_subfields_async()

            if not is_type_of:
                raise invalid_return_type_error(return_type, result, field_nodes)

        return self.execute_fields(return_type, result, path, sub_field_nodes)

    def collect_subfields(
        self, return_type: GraphQLObjectType, field_nodes: List[FieldNode]
    ) -> Dict[str, List[FieldNode]]:
        """Collect subfields.

        A cached collection of relevant subfields with regard to the return type is
        kept in the execution context as ``_subfields_cache``. This ensures the
        subfields are not repeatedly calculated, which saves overhead when resolving
        lists of values.

        :meta private:
        """
        cache = self._subfields_cache
        # We cannot use the field_nodes themselves as key for the cache, since they
        # are not hashable as a list. We also do not want to use the field_nodes
        # themselves (converted to a tuple) as keys, since hashing them is slow.
        # Therefore we use the ids of the field_nodes as keys. Note that we do not
        # use the id of the list, since we want to hit the cache for all lists of
        # the same nodes, not only for the same list of nodes. Also, the list id may
        # even be reused, in which case we would get wrong results from the cache.
        key = (
            (return_type, id(field_nodes[0]))
            if len(field_nodes) == 1  # optimize most frequent case
            else tuple((return_type, *map(id, field_nodes)))
        )
        sub_field_nodes = cache.get(key)
        if sub_field_nodes is not None:
            return sub_field_nodes

        # If this fails, do not try it again for every item of a list. The stored error
        # itself is never raised, so it does not keep any frames alive.
        errors = self._subfields_errors
        error = errors.get(key)
        if error is None:
            try:
                sub_field_nodes = cache[key] = collect_sub_fields(
                    self.schema,
                    self.fragments,
                    self.variable_values,
                    return_type,
                    field_nodes,
                )
                return sub_field_nodes
            except GraphQLError as raised_error:
                error = GraphQLError(raised_error.message, raised_error.nodes)
                errors[key] = error
        raise GraphQLError(error.message, error.nodes)


def execute(
    schema: GraphQLSchema,
    document: DocumentNode,
    root_value: Any = None,
    context_value: Any = None,
    variable_values: Optional[Dict[str, Any]] = None,
    operation_name: Optional[str] = None,
    field_resolver: Optional[GraphQLFieldResolver] = None,
    type_resolver: Optional[GraphQLTypeResolver] = None,
    subscribe_field_resolver: Optional[GraphQLFieldResolver] = None,
    max_coercion_errors: int = 50,
    middleware: Optional[Middleware] = None,
    execution_context_class: Optional[Type["ExecutionContext"]] = None,
    is_awaitable: Optional[Callable[[Any], bool]] = None,
    hide_suggestions: bool = False,
) -> AwaitableOrValue[ExecutionResult]:
    """Execute a GraphQL operation.

    Implements the "Executing requests" section of the GraphQL specification.

    Returns an ExecutionResult (if all encountered resolvers are synchronous),
    or a coroutine object eventually yielding an ExecutionResult.

    If the arguments to this function do not result in a legal execution context,
    a GraphQLError will be thrown immediately explaining the invalid input.

    Field errors are collected into the response instead of raising an exception.
    Only the field that produced the error and its descendants are omitted; sibling
    fields continue to execute. Errors from fields of non-null type may propagate to
    the nearest nullable parent, which can be the entire response data.

    :param schema: The schema used for execution.
    :param document: The parsed GraphQL document to execute.
    :param root_value: Initial root value passed to the operation.
    :param context_value: Application context value passed to every resolver.
    :param variable_values: Runtime variable values keyed by variable name.
    :param operation_name: Name of the operation to execute when the document contains
        multiple operations.
    :param field_resolver: Resolver used when a field does not define its own
        resolver.
    :param type_resolver: Resolver used when an abstract type does not define its own
        resolver.
    :param subscribe_field_resolver: Resolver used for the root subscription field.
    :param max_coercion_errors: Set the maximum number of errors allowed for coercing
        variable values (defaults to 50).
    :param middleware: The middleware to wrap the resolvers with.
    :param execution_context_class: The execution context class to use to build the
        context.
    :param is_awaitable: The predicate to be used for checking whether values are
        awaitable.
    :param hide_suggestions: Omit suggestions from input coercion errors.
    :returns: A completed execution result, or a coroutine object yielding one when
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

    This variant supplies context plus custom field and type resolvers. Since all
    resolvers are synchronous, the result is returned directly:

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
    >>> execute(
    ...     schema,
    ...     parse('query Viewer { viewer { __typename name } }'),
    ...     root_value={'viewer': {'kind': 'user', 'name': 'Ada'}},
    ...     context_value={'locale': 'en'},
    ...     operation_name='Viewer',
    ...     field_resolver=field_resolver,
    ...     type_resolver=type_resolver,
    ... )
    ExecutionResult(data={'viewer': {'__typename': 'User', 'name': 'Ada'}},
                    errors=None)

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
    """
    # If arguments are missing or incorrect, throw an error.
    assert_valid_execution_arguments(schema, document, variable_values)

    if execution_context_class is None:
        execution_context_class = ExecutionContext

    # If a valid execution context cannot be created due to incorrect arguments,
    # a "Response" with only errors is returned.
    # Pass this option only when it is set, so that subclasses
    # overriding the build method with a fixed signature keep working.
    build_options: Dict[str, Any] = (
        {"hide_suggestions": True} if hide_suggestions else {}
    )
    exe_context = execution_context_class.build(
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
        middleware,
        is_awaitable,
        **build_options,
    )

    # Return early errors if execution context failed.
    if isinstance(exe_context, list):
        return ExecutionResult(data=None, errors=exe_context)

    # Return a possible coroutine object that will eventually yield the data described
    # by the "Response" section of the GraphQL specification.
    #
    # If errors are encountered while executing a GraphQL field, only that field and
    # its descendants will be omitted, and sibling fields will still be executed. An
    # execution which encounters errors will still result in a coroutine object that
    # can be executed without errors.
    #
    # Errors from sub-fields of a NonNull type may propagate to the top level,
    # at which point we still log the error and null the parent field, which
    # in this case is the entire response.
    collected_errors = exe_context.collected_errors
    build_response = exe_context.build_response
    try:
        operation = exe_context.operation
        result = exe_context.execute_operation(operation, root_value)

        if exe_context.is_awaitable(result):
            # noinspection PyShadowingNames
            async def await_result() -> Any:
                try:
                    data = await result  # type: ignore
                    return build_response(data, collected_errors.errors)
                except GraphQLError as error:
                    collected_errors.add(error, None)
                    return build_response(None, collected_errors.errors)

            return await_result()
    except GraphQLError as error:
        collected_errors.add(error, None)
        return build_response(None, collected_errors.errors)
    else:
        return build_response(result, collected_errors.errors)  # type: ignore


def assume_not_awaitable(_value: Any) -> bool:
    """Replacement for isawaitable if everything is assumed to be synchronous.

    :meta private:
    """
    return False


def execute_sync(
    schema: GraphQLSchema,
    document: DocumentNode,
    root_value: Any = None,
    context_value: Any = None,
    variable_values: Optional[Dict[str, Any]] = None,
    operation_name: Optional[str] = None,
    field_resolver: Optional[GraphQLFieldResolver] = None,
    type_resolver: Optional[GraphQLTypeResolver] = None,
    max_coercion_errors: int = 50,
    middleware: Optional[Middleware] = None,
    execution_context_class: Optional[Type["ExecutionContext"]] = None,
    check_sync: bool = False,
    hide_suggestions: bool = False,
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
    :param operation_name: Name of the operation to execute when the document contains
        multiple operations.
    :param field_resolver: Resolver used when a field does not define its own
        resolver.
    :param type_resolver: Resolver used when an abstract type does not define its own
        resolver.
    :param max_coercion_errors: Set the maximum number of errors allowed for coercing
        variable values (defaults to 50).
    :param middleware: The middleware to wrap the resolvers with.
    :param execution_context_class: The execution context class to use to build the
        context.
    :param check_sync: Set this to ``True`` to still run checks that no awaitable
        values are returned. By default, everything is assumed to be synchronous.
    :param hide_suggestions: Omit suggestions from input coercion errors.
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
    and a resolver returns an awaitable (the check requires a running event loop, and
    warnings about the resulting unawaited coroutines are suppressed here):

    >>> import asyncio, gc, warnings
    >>> async def greeting(_info):
    ...     return 'Hello'
    >>> async def main():
    ...     try:
    ...         execute_sync(
    ...             schema, document, {'greeting': greeting}, check_sync=True
    ...         )
    ...     except RuntimeError as error:
    ...         return str(error)
    >>> with warnings.catch_warnings():
    ...     warnings.simplefilter('ignore', RuntimeWarning)
    ...     message = asyncio.run(main())
    ...     _ = gc.collect()
    >>> message
    'GraphQL execution failed to complete synchronously.'
    """
    is_awaitable = (
        check_sync
        if callable(check_sync)
        else (None if check_sync else assume_not_awaitable)
    )

    result = execute(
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
        middleware,
        execution_context_class,
        is_awaitable,
        hide_suggestions,
    )

    # Assert that the execution was synchronous.
    if isawaitable(result):
        if iscoroutine(result):  # pragma: no branch
            # close the coroutine to avoid a "was never awaited" warning
            result.close()
        raise RuntimeError("GraphQL execution failed to complete synchronously.")

    return result


def assert_valid_execution_arguments(
    schema: GraphQLSchema,
    document: DocumentNode,
    raw_variable_values: Optional[Dict[str, Any]] = None,
) -> None:
    """Check that the arguments are acceptable.

    Essential assertions before executing to provide developer feedback for improper use
    of the GraphQL library.

    For internal use only.

    :meta private:
    """
    if not document:
        raise TypeError("Must provide document.")

    # If the schema used for execution is invalid, throw an error.
    assert_valid_schema(schema)

    # Variables, if provided, must be a dictionary.
    if not (raw_variable_values is None or isinstance(raw_variable_values, dict)):
        raise TypeError(
            "Variable values must be provided as a dictionary"
            " with variable names as keys. Perhaps look to see"
            " if an unparsed JSON string was provided."
        )


def get_field_def(
    schema: GraphQLSchema, parent_type: GraphQLObjectType, field_node: FieldNode
) -> GraphQLField:
    """Get field definition.

    This method looks up the field on the given type definition. It has special casing
    for the three introspection fields, ``__schema``, ``__type``, and ``__typename``.
    ``__typename`` is special because it can always be queried as a field, even in
    situations where no other fields are allowed, like on a Union. ``__schema`` and
    ``__type`` could get automatically added to the query type, but that would require
    mutating type definitions, which would cause issues.

    For internal use only.

    :meta private:
    """
    field_name = field_node.name.value

    if field_name == "__schema" and schema.query_type == parent_type:
        return SchemaMetaFieldDef
    elif field_name == "__type" and schema.query_type == parent_type:
        return TypeMetaFieldDef
    elif field_name == "__typename":
        return TypeNameMetaFieldDef
    return parent_type.fields.get(field_name)


# A field can be repeated many times in a document, and it can fail for many items of a
# list. Therefore, the errors do not refer to all of the nodes that request the field.
MAX_ERROR_NODES = 10


def to_error_nodes(field_nodes: List[FieldNode]) -> List[FieldNode]:
    """Get the nodes to be reported in an error for the field with the given nodes.

    For internal use only.

    :meta private:
    """
    return field_nodes[:MAX_ERROR_NODES]


def invalid_return_type_error(
    return_type: GraphQLObjectType, result: Any, field_nodes: List[FieldNode]
) -> GraphQLError:
    """Create a GraphQLError for an invalid return type.

    :meta private:
    """
    return GraphQLError(
        f"Expected value of type '{return_type.name}' but got: {inspect(result)}.",
        to_error_nodes(field_nodes),
    )


def collect_iterator_awaitables(
    iterator: Iterator[Any],
    is_awaitable: Callable[[Any], bool],
    item_type: GraphQLOutputType,
) -> List[Awaitable[Any]]:
    """Drain the iterator of a collection after an abrupt completion.

    Collects any awaitable values the collection still holds so that their errors can be
    observed before they would otherwise be left orphaned. Items of list types are
    followed according to the given item type, without running field resolvers. If
    pulling from the iterator fails, the iterator is closed without pulling from it
    again.
    """
    awaitables: List[Awaitable[Any]] = []
    try:
        for item in iterator:
            collect_discarded_value(item, item_type, is_awaitable, awaitables)
    except Exception:
        close_iterator(iterator)
    return awaitables


def is_materialized(items: Any, iterator: Any) -> bool:
    """Check whether all items of a list exist before they are pulled.

    This holds for collections with a known size, but not for generators and other
    iterators, which can create their items on demand and can even be endless, and not
    for ranges. The iterators of the builtin collections are supported as well.
    """
    return type(iterator) in _collection_iterators or (
        iterator is not items
        and isinstance(items, Sized)
        and not isinstance(items, range)
    )


_collections: List[Iterable[Any]] = [
    [],
    (),
    set(),
    deque(),
    {},
    {}.values(),
    {}.items(),
    OrderedDict(),
    reversed([]),
]
_collection_iterators = frozenset(type(iter(items)) for items in _collections)


def collect_discarded_value(
    value: Any,
    type_: GraphQLOutputType,
    is_awaitable: Callable[[Any], bool],
    awaitables: List[Awaitable[Any]],
) -> None:
    """Collect the awaitables of a discarded value following its declared type."""
    # Discarded values must not replace the execution error.
    with suppress(Exception):
        nullable_type = get_nullable_type(cast(GraphQLNullableType, type_))
        if not is_list_type(nullable_type):
            if is_awaitable(value):
                awaitables.append(value)
            return
        item_type = cast(GraphQLList, nullable_type).of_type
        if is_awaitable(value):
            awaitables.append(discard_awaited_list(value, item_type, is_awaitable))
        else:
            discard_list(value, item_type, is_awaitable, awaitables)


def discard_list(
    items: Any,
    item_type: GraphQLOutputType,
    is_awaitable: Callable[[Any], bool],
    awaitables: List[Awaitable[Any]],
) -> None:
    """Collect the awaitables of a discarded collection or close other iterators."""
    if is_iterable(items):
        iterator = iter(items)
        if is_materialized(items, iterator):
            awaitables.extend(
                collect_iterator_awaitables(iterator, is_awaitable, item_type)
            )
        else:
            close_iterator(iterator)
    elif isinstance(items, AsyncIterable):
        awaitables.append(close_async_iterator(items.__aiter__()))


async def discard_awaited_list(
    value: Awaitable[Any],
    item_type: GraphQLOutputType,
    is_awaitable: Callable[[Any], bool],
) -> None:
    """Await a discarded list value, then settle what it still holds."""
    awaitables: List[Awaitable[Any]] = []
    discard_list(await value, item_type, is_awaitable, awaitables)
    await gather(*ensure_futures(awaitables), return_exceptions=True)


def ensure_futures(awaitables: List[Awaitable[Any]]) -> List[Future]:
    """Schedule all discarded awaitables that can be scheduled.

    An awaitable that cannot be run in the current event loop must neither replace the
    execution error nor prevent the other awaitables from being run.
    """
    loop = get_running_loop()
    futures: List[Future] = []
    for awaitable in awaitables:
        with suppress(Exception):
            futures.append(ensure_future(awaitable, loop=loop))
    return futures


async def close_async_iterator(iterator: AsyncIterator[Any]) -> None:
    """Close an asynchronous iterator if it can be closed."""
    aclose = getattr(iterator, "aclose", None)
    if aclose:
        await aclose()


def close_iterator(iterator: Iterator[Any]) -> None:
    """Close a synchronous iterator if it can be closed, ignoring any errors."""
    with suppress(Exception):
        close = getattr(iterator, "close", None)
        if close:
            close()


def get_typename(value: Any) -> Optional[str]:
    """Get the ``__typename`` property of the given value.

    :meta private:
    """
    if isinstance(value, Mapping):
        return value.get("__typename")
    # need to de-mangle the attribute assumed to be "private" in Python
    for cls in value.__class__.__mro__:
        __typename = getattr(value, f"_{cls.__name__}__typename", None)
        if __typename:
            return __typename
    return None


def default_type_resolver(
    value: Any, info: GraphQLResolveInfo, abstract_type: GraphQLAbstractType
) -> AwaitableOrValue[Optional[str]]:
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
    awaitable_is_type_of_results: List[Awaitable] = []
    append_awaitable_results = awaitable_is_type_of_results.append
    awaitable_types: List[GraphQLObjectType] = []
    append_awaitable_types = awaitable_types.append

    try:
        for type_ in possible_types:
            if type_.is_type_of:
                is_type_of_result = type_.is_type_of(value, info)

                if is_awaitable(is_type_of_result):
                    append_awaitable_results(cast(Awaitable, is_type_of_result))
                    append_awaitable_types(type_)
                elif is_type_of_result:
                    if awaitable_is_type_of_results:
                        # noinspection PyShadowingNames
                        async def await_is_type_of_and_return_type(
                            resolved_type_name: str = type_.name,
                        ) -> str:
                            with suppress(Exception):
                                await gather(*awaitable_is_type_of_results)
                            return resolved_type_name

                        return await_is_type_of_and_return_type()
                    return type_.name
    except Exception as error:
        if awaitable_is_type_of_results:
            # Settle the pending isTypeOf results so that their errors can be
            # observed before they would be orphaned.
            async def settle_and_raise(error: Exception = error) -> NoReturn:
                await gather(*awaitable_is_type_of_results, return_exceptions=True)
                raise error

            return settle_and_raise()
        raise

    if awaitable_is_type_of_results:
        # noinspection PyShadowingNames
        async def get_type() -> Optional[str]:
            is_type_of_results = await gather(*awaitable_is_type_of_results)
            for is_type_of_result, type_ in zip(is_type_of_results, awaitable_types):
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
