from asyncio import get_running_loop, sleep
from inspect import CORO_CLOSED, getcoroutinestate, iscoroutine
from typing import Any

import pytest

from graphql import (
    AbortController,
    GraphQLError,
    build_schema,
    graphql_sync,
    print_schema,
)
from graphql.execution import (
    AsyncWorkFinishedInfo,
    ExecutionHooks,
    execute,
    execute_sync,
)
from graphql.language import parse
from graphql.pyutils import is_awaitable
from graphql.type import (
    GraphQLField,
    GraphQLList,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLStreamDirective,
    GraphQLString,
    assert_object_type,
)
from graphql.validation import validate

from ..fixtures import cleanup, no_leftovers

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.filterwarnings("ignore:coroutine .* was never awaited:RuntimeWarning"),
]


NOT_SYNCHRONOUS = r"^GraphQL execution failed to complete synchronously\.$"


def expect_pending_mutation_aborted(execute_synchronously, **kwargs):
    coroutines = []

    async def first():  # pragma: no cover
        return "done"

    def resolve_first(_info):
        coroutines.append(first())
        return coroutines[0]

    def resolve_second(_info):  # pragma: no cover
        raise AssertionError("must not be called")

    with no_leftovers():
        with pytest.raises(RuntimeError, match=NOT_SYNCHRONOUS):
            execute_synchronously(
                build_schema(
                    """
                    type Query { noop: String }
                    type Mutation { first: String second: String third: String }
                    """
                ),
                root_value={
                    "first": resolve_first,
                    "second": resolve_second,
                    "third": resolve_second,
                },
                check_sync=True,
                **kwargs,
            )
        assert [getcoroutinestate(coroutine) for coroutine in coroutines] == [
            CORO_CLOSED
        ]
        coroutines.clear()


def describe_execute_synchronously_when_possible():
    def _resolve_sync(root_value, _info):
        return root_value

    async def _resolve_async(root_value, _info):
        return root_value

    schema = GraphQLSchema(
        GraphQLObjectType(
            "Query",
            {
                "syncField": GraphQLField(GraphQLString, resolve=_resolve_sync),
                "asyncField": GraphQLField(GraphQLString, resolve=_resolve_async),
            },
        ),
        GraphQLObjectType(
            "Mutation",
            {"syncMutationField": GraphQLField(GraphQLString, resolve=_resolve_sync)},
        ),
    )

    list_schema = GraphQLSchema(
        GraphQLObjectType(
            "Query",
            {
                "listField": GraphQLField(
                    GraphQLList(GraphQLString), resolve=_resolve_sync
                )
            },
        )
    )

    class _SyncAndAsyncIterable:
        """An iterable that is also an async iterable, like a Django QuerySet."""

        def __iter__(self):
            return iter(["sync"])

        def __aiter__(self):
            return self

        async def __anext__(self):  # pragma: no cover
            raise StopAsyncIteration

    def does_not_return_an_awaitable_for_initial_errors():
        doc = "fragment Example on Query { syncField }"
        assert execute(schema, parse(doc), "rootValue") == (
            None,
            [{"message": "Must provide an operation."}],
        )

    def does_not_return_an_awaitable_if_fields_are_all_synchronous():
        doc = "query Example { syncField }"
        assert execute(schema, parse(doc), "rootValue") == (
            {"syncField": "rootValue"},
            None,
        )

    def does_not_return_an_awaitable_if_mutation_fields_are_all_synchronous():
        doc = "mutation Example { syncMutationField }"
        assert execute(schema, parse(doc), "rootValue") == (
            {"syncMutationField": "rootValue"},
            None,
        )

    async def returns_an_awaitable_if_any_field_is_asynchronous():
        doc = "query Example { syncField, asyncField }"
        result = execute(schema, parse(doc), "rootValue")
        assert is_awaitable(result)
        assert await result == (
            {"syncField": "rootValue", "asyncField": "rootValue"},
            None,
        )

    def describe_aborting_an_asynchronous_mutation_during_synchronous_execution():
        source = "mutation { first second third }"

        def aborts_pending_work_before_execute_sync_raises():
            finished: list[AsyncWorkFinishedInfo] = []
            expect_pending_mutation_aborted(
                execute_sync,
                document=parse(source),
                hooks=ExecutionHooks(async_work_finished=finished.append),
            )
            assert len(finished) == 1

        async def aborts_pending_work_before_execute_sync_raises_in_event_loop():
            finished: list[AsyncWorkFinishedInfo] = []
            expect_pending_mutation_aborted(
                execute_sync,
                document=parse(source),
                hooks=ExecutionHooks(async_work_finished=finished.append),
            )
            assert len(finished) == 1

        def aborts_pending_work_before_graphql_sync_raises():
            expect_pending_mutation_aborted(graphql_sync, source=source)

    def describe_closing_all_coroutines_when_execution_is_not_synchronous():
        nested_schema = build_schema(
            """
            interface Named { name: String }

            type Person implements Named {
              name: String
              names: [String]
              friends: [Named]
              matrix: [[String]]
            }

            type Query { person: Person named: Named people: [Person] }
            """
        )

        async def _is_type_of(_value, _info):  # pragma: no cover
            return True

        person_type = assert_object_type(nested_schema.type_map["Person"])
        person_type.is_type_of = _is_type_of

        document = parse(
            """
            {
              person { ...PersonFragment friends { ...PersonFragment } }
              named { ...PersonFragment }
              people { ...PersonFragment }
            }

            fragment PersonFragment on Person { name names matrix }
            """
        )

        async def _value(_info=None):  # pragma: no cover
            return "value"

        def _person(depth=1):
            result: dict[str, Any] = {
                "name": _value,
                "names": lambda _info: ["sync", _value(), _value()],
                "matrix": lambda _info: [[_value()], ["sync", _value()]],
            }
            if depth:
                result["friends"] = [_person(depth - 1), _person(depth - 1)]
            return result

        root_value = {"person": _person(), "named": _person(), "people": [_person()]}

        def _expect_everything_closed(schema, **kwargs):
            with (
                no_leftovers(),
                pytest.raises(RuntimeError, match=NOT_SYNCHRONOUS),
            ):
                execute_sync(schema, document, root_value, check_sync=True, **kwargs)

        def without_event_loop():
            _expect_everything_closed(nested_schema)

        async def with_event_loop():
            _expect_everything_closed(nested_schema)

        def with_abort_signal():
            _expect_everything_closed(
                nested_schema, abort_signal=AbortController().signal
            )

        def with_custom_predicate():
            check_sync: Any = iscoroutine
            with (
                no_leftovers(),
                pytest.raises(RuntimeError, match=NOT_SYNCHRONOUS),
            ):
                execute_sync(nested_schema, document, root_value, check_sync=check_sync)

        async def observes_futures_without_cancelling_them():
            loop = get_running_loop()
            failed, cancelled, pending = (loop.create_future() for _ in range(3))
            root_value = {"person": failed, "named": cancelled, "people": pending}
            failed.set_exception(RuntimeError("resolver failed"))
            cancelled.cancel()
            with no_leftovers():
                with pytest.raises(RuntimeError, match=NOT_SYNCHRONOUS):
                    execute_sync(nested_schema, document, root_value, check_sync=True)
                assert not pending.done()
                pending.set_exception(RuntimeError("late failure"))
                await sleep(0)
                root_value.clear()
                del failed, cancelled, pending

        def with_synchronous_type_checks():
            sync_schema = build_schema(print_schema(nested_schema))
            person_type = assert_object_type(sync_schema.type_map["Person"])
            person_type.is_type_of = lambda *_args: True
            _expect_everything_closed(sync_schema)

    def preserves_the_schema_policy_of_each_synchronous_entry_point():
        stream_schema = GraphQLSchema(
            schema.query_type, directives=[GraphQLStreamDirective]
        )
        source = "{ syncField }"
        assert execute_sync(stream_schema, parse(source), "ok") == (
            {"syncField": "ok"},
            None,
        )
        with pytest.raises(
            GraphQLError,
            match="The provided schema unexpectedly contains experimental directives",
        ):
            graphql_sync(stream_schema, source)

    def describe_execute_sync():
        def does_not_return_an_awaitable_for_sync_execution():
            doc = "query Example { syncField }"
            result = execute_sync(schema, document=parse(doc), root_value="rootValue")
            assert result == (
                {"syncField": "rootValue"},
                None,
            )

        def does_not_throw_if_not_encountering_async_execution_with_check_sync():
            doc = "query Example { syncField }"
            result = execute_sync(
                schema, document=parse(doc), root_value="rootValue", check_sync=True
            )
            assert result == (
                {"syncField": "rootValue"},
                None,
            )

        async def throws_if_encountering_async_execution_with_check_sync():
            doc = "query Example { syncField, asyncField }"
            with pytest.raises(RuntimeError) as exc_info:
                execute_sync(
                    schema, document=parse(doc), root_value="rootValue", check_sync=True
                )
            msg = str(exc_info.value)
            assert msg == "GraphQL execution failed to complete synchronously."
            del exc_info
            cleanup()

        def throws_if_encountering_async_execution_with_check_sync_without_loop():
            doc = "query Example { syncField, asyncField }"
            with pytest.raises(RuntimeError) as exc_info:
                execute_sync(
                    schema, document=parse(doc), root_value="rootValue", check_sync=True
                )
            msg = str(exc_info.value)
            assert msg == "GraphQL execution failed to complete synchronously."

        async def throws_if_encountering_async_operation_without_check_sync():
            doc = "query Example { syncField, asyncField }"
            result = execute_sync(schema, document=parse(doc), root_value="rootValue")
            assert result == (
                {"syncField": "rootValue", "asyncField": None},
                [
                    {
                        "message": "String cannot represent value:"
                        " <coroutine _resolve_async>",
                        "locations": [(1, 28)],
                        "path": ["asyncField"],
                    }
                ],
            )
            del result
            cleanup()

        async def throws_if_encountering_async_iterable_execution_with_check_sync():
            doc = """
                query Example {
                  ...deferFrag @defer(label: "deferLabel")
                }
                fragment deferFrag on Query {
                  syncField
                }
            """
            with pytest.raises(RuntimeError) as exc_info:
                execute_sync(
                    schema, document=parse(doc), root_value="rootValue", check_sync=True
                )
            msg = str(exc_info.value)
            assert msg == "GraphQL execution failed to complete synchronously."
            del exc_info
            cleanup()

        async def throws_if_encountering_async_iterable_execution_without_check_sync():
            doc = """
                query Example {
                  ...deferFrag @defer(label: "deferLabel")
                }
                fragment deferFrag on Query {
                  syncField
                }
            """
            with pytest.raises(RuntimeError) as exc_info:
                execute_sync(schema, document=parse(doc), root_value="rootValue")
            msg = str(exc_info.value)
            assert msg == "GraphQL execution failed to complete synchronously."
            del exc_info
            cleanup()

        def iterates_sync_and_async_iterables_synchronously_without_check_sync():
            doc = "query Example { listField }"
            result = execute_sync(
                list_schema, document=parse(doc), root_value=_SyncAndAsyncIterable()
            )
            assert result == ({"listField": ["sync"]}, None)

        async def throws_if_encountering_sync_and_async_iterable_with_check_sync():
            doc = "query Example { listField }"
            with pytest.raises(RuntimeError) as exc_info:
                execute_sync(
                    list_schema,
                    document=parse(doc),
                    root_value=_SyncAndAsyncIterable(),
                    check_sync=True,
                )
            msg = str(exc_info.value)
            assert msg == "GraphQL execution failed to complete synchronously."
            del exc_info
            cleanup()

        def reports_async_iterables_as_errors_without_check_sync():
            async def _async_iterable():
                yield "async"  # pragma: no cover

            doc = "query Example { listField }"
            result = execute_sync(
                list_schema, document=parse(doc), root_value=_async_iterable()
            )
            assert result == (
                {"listField": None},
                [
                    {
                        "message": "Expected Iterable, but did not find one"
                        " for field 'Query.listField'.",
                        "locations": [(1, 17)],
                        "path": ["listField"],
                    }
                ],
            )

    def describe_graphql_sync():
        def reports_errors_raised_during_schema_validation():
            bad_schema = GraphQLSchema()
            result = graphql_sync(schema=bad_schema, source="{ __typename }")
            assert result == (None, [{"message": "Query root type must be provided."}])

        def does_not_return_an_awaitable_for_syntax_errors():
            doc = "fragment Example on Query { { { syncField }"
            assert graphql_sync(schema, doc) == (
                None,
                [
                    {
                        "message": "Syntax Error: Expected Name, found '{'.",
                        "locations": [(1, 29)],
                    }
                ],
            )

        def does_not_return_an_awaitable_for_validation_errors():
            doc = "fragment Example on Query { unknownField }"
            validation_errors = validate(schema, parse(doc))
            result = graphql_sync(schema, doc)
            assert result == (None, validation_errors)

        def does_not_return_an_awaitable_for_sync_execution():
            doc = "query Example { syncField }"
            assert graphql_sync(schema, doc, "rootValue") == (
                {"syncField": "rootValue"},
                None,
            )

        def does_not_throw_if_not_encountering_async_operation_with_check_sync():
            doc = "query Example { syncField }"
            assert graphql_sync(schema, doc, "rootValue") == (
                {"syncField": "rootValue"},
                None,
            )

        async def throws_if_encountering_async_operation_with_check_sync():
            doc = "query Example { syncField, asyncField }"
            with pytest.raises(RuntimeError) as exc_info:
                graphql_sync(schema, doc, "rootValue", check_sync=True)
            msg = str(exc_info.value)
            assert msg == "GraphQL execution failed to complete synchronously."
            del exc_info
            cleanup()

        def throws_if_encountering_async_operation_with_check_sync_without_loop():
            doc = "query Example { syncField, asyncField }"
            with pytest.raises(RuntimeError) as exc_info:
                graphql_sync(schema, doc, "rootValue", check_sync=True)
            msg = str(exc_info.value)
            assert msg == "GraphQL execution failed to complete synchronously."

        async def throws_if_encountering_async_operation_without_check_sync():
            doc = "query Example { syncField, asyncField }"
            result = graphql_sync(schema, doc, "rootValue")
            assert result == (
                {"syncField": "rootValue", "asyncField": None},
                [
                    {
                        "message": "String cannot represent value:"
                        " <coroutine _resolve_async>",
                        "locations": [(1, 28)],
                        "path": ["asyncField"],
                    }
                ],
            )
            del result
            cleanup()
