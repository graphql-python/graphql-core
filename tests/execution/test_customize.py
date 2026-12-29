from asyncio import Event, get_running_loop, wait_for
from inspect import isasyncgen

import pytest

from graphql.execution import (
    Executor,
    execute,
    execute_sync,
    experimental_execute_incrementally,
    subscribe,
)
from graphql.language import parse
from graphql.type import GraphQLField, GraphQLObjectType, GraphQLSchema, GraphQLString

pytestmark = pytest.mark.anyio


def describe_customize_execution():
    def uses_a_custom_field_resolver():
        query = parse("{ foo }")

        schema = GraphQLSchema(
            GraphQLObjectType("Query", {"foo": GraphQLField(GraphQLString)})
        )

        # For the purposes of test, just return the name of the field!
        def custom_resolver(_source, info, **_args):
            return info.field_name

        assert execute(schema, query, field_resolver=custom_resolver) == (
            {"foo": "foo"},
            None,
        )

    def uses_a_custom_executor_class():
        query = parse("{ foo }")

        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {"foo": GraphQLField(GraphQLString, resolve=lambda *_args: "bar")},
            )
        )

        class TestExecutor(Executor):
            def __init__(self, *args, **kwargs):
                assert kwargs.pop("custom_arg", None) == "baz"
                super().__init__(*args, **kwargs)

            def execute_field(
                self,
                parent_type,
                source,
                field_details_list,
                path,
                position_context,
            ):
                result = super().execute_field(
                    parent_type,
                    source,
                    field_details_list,
                    path,
                    position_context,
                )
                assert isinstance(result, str)
                return result * 2

        assert execute(
            schema,
            query,
            executor_class=TestExecutor,
            custom_arg="baz",
        ) == (
            {"foo": "barbar"},
            None,
        )

    def uses_a_custom_executor_class_for_incremental_execution():
        query = parse("{ foo }")

        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {"foo": GraphQLField(GraphQLString, resolve=lambda *_args: "bar")},
            )
        )

        class TestExecutor(Executor):
            def __init__(self, *args, **kwargs):
                assert kwargs.pop("custom_arg", None) == "baz"
                super().__init__(*args, **kwargs)

        assert experimental_execute_incrementally(
            schema,
            query,
            executor_class=TestExecutor,
            custom_arg="baz",
        ) == (
            {"foo": "bar"},
            None,
        )

    async def uses_a_custom_executor_class_for_synchronous_execution():
        schema = GraphQLSchema(
            GraphQLObjectType("Query", {"foo": GraphQLField(GraphQLString)})
        )
        cleaned_up = Event()

        class TestExecutor(Executor):
            async def abort(self, reason=None):
                assert str(reason).endswith("failed to complete synchronously.")
                cleaned_up.set()

        assert execute_sync(
            schema, parse("{ foo }"), {"foo": "bar"}, executor_class=TestExecutor
        ) == ({"foo": "bar"}, None)

        future = get_running_loop().create_future()
        with pytest.raises(RuntimeError, match="failed to complete synchronously"):
            execute_sync(
                schema,
                parse("{ foo }"),
                {"foo": future},
                executor_class=TestExecutor,
                check_sync=True,
            )
        await wait_for(cleaned_up.wait(), 1)
        # only coroutines are closed, not other awaitables that are already running
        assert not future.cancelled()


def describe_customize_subscription():
    async def uses_a_custom_subscribe_field_resolver():
        schema = GraphQLSchema(
            query=GraphQLObjectType("Query", {"foo": GraphQLField(GraphQLString)}),
            subscription=GraphQLObjectType(
                "Subscription", {"foo": GraphQLField(GraphQLString)}
            ),
        )

        class Root:
            @staticmethod
            async def custom_foo():
                yield {"foo": "FooValue"}

        subscription = subscribe(
            schema,
            document=parse("subscription { foo }"),
            root_value=Root(),
            subscribe_field_resolver=lambda root, _info: root.custom_foo(),
        )
        assert isasyncgen(subscription)

        assert await anext(subscription) == (
            {"foo": "FooValue"},
            None,
        )

        await subscription.aclose()

    async def uses_a_custom_executor_class():
        class TestExecutor(Executor):
            def __init__(self, *args, **kwargs):
                assert kwargs.pop("custom_arg", None) == "baz"
                super().__init__(*args, **kwargs)

            def build_resolve_info(self, *args, **kwargs):
                resolve_info = super().build_resolve_info(*args, **kwargs)
                resolve_info.context["foo"] = "bar"
                return resolve_info

        async def generate_foo(_obj, info):
            yield info.context["foo"]

        def resolve_foo(message, _info):
            return message

        schema = GraphQLSchema(
            query=GraphQLObjectType("Query", {"foo": GraphQLField(GraphQLString)}),
            subscription=GraphQLObjectType(
                "Subscription",
                {
                    "foo": GraphQLField(
                        GraphQLString,
                        resolve=resolve_foo,
                        subscribe=generate_foo,
                    )
                },
            ),
        )

        document = parse("subscription { foo }")
        subscription = subscribe(
            schema,
            document,
            context_value={},
            executor_class=TestExecutor,
            custom_arg="baz",
        )
        assert isasyncgen(subscription)

        assert await anext(subscription) == ({"foo": "bar"}, None)
