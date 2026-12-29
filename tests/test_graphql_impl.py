"""Tests for the internal functions that external tools rely on.

Tools that trace GraphQL requests wrap these functions and read or replace some of their
arguments by position. So the functions must be called by both entry points, and
parameters must not be moved.
"""

from __future__ import annotations

from importlib import import_module
from inspect import isawaitable, signature
from typing import Any

import pytest

from graphql import (
    ExecutionResult,
    build_schema,
    default_harness,
    graphql,
    graphql_sync,
)
from graphql.execution.execute import (
    assume_not_async_iterable,
    assume_not_awaitable,
    execute,
    execute_sync,
)
from graphql.language.parser import parse
from graphql.validation.validate import validate

pytestmark = pytest.mark.anyio

graphql_module = import_module("graphql.graphql")

schema = build_schema("type Query { a: String, b: String }")


async def _resolve_later(_info):
    return "B"


root_value = {"a": "A", "b": _resolve_later}


@pytest.fixture
def calls(monkeypatch) -> list[tuple[str, tuple, Any]]:
    """Wrap the internal functions like an external tool, recording the results."""
    recorded: list[tuple[str, tuple, Any]] = []

    def wrap(name: str) -> None:
        wrapped = getattr(graphql_module, name)

        def wrapper(*args, **kwargs):
            result = wrapped(*args, **kwargs)
            recorded.append((name, args, result))
            return result

        monkeypatch.setattr(graphql_module, name, wrapper)

    wrap("graphql_impl")
    wrap("execute_sync")
    return recorded


def describe_graphql_impl():
    def keeps_the_position_of_the_parameters():
        assert list(signature(graphql_module.graphql_impl).parameters)[:23] == [
            "schema",
            "source",
            "root_value",
            "context_value",
            "variable_values",
            "operation_name",
            "field_resolver",
            "type_resolver",
            "middleware",
            "executor_class",
            "is_awaitable",
            "is_async_iterable",
            "hide_suggestions",
            "abort_signal",
            "no_location",
            "max_tokens",
            "experimental_fragment_arguments",
            "rules",
            "max_errors",
            "harness",
            "max_lexical_tokens",
            "max_comments",
            "max_source_length",
        ]
        for function, index in ((execute, 11), (execute_sync, 9)):
            parameters = list(signature(function).parameters)
            assert parameters[:2] == ["schema", "document"]
            assert parameters[index] == "middleware"

    def uses_the_functions_of_the_modules_as_stages():
        assert default_harness.parse is parse
        assert default_harness.validate is validate
        assert default_harness.execute is execute

    def is_called_for_synchronous_requests(calls):
        source = "{ a }"
        middleware = [lambda next_, *args, **kwargs: next_(*args, **kwargs)]
        result = graphql_sync(schema, source, root_value, middleware=middleware)

        assert result == ({"a": "A"}, None)
        assert [name for name, *_ in calls] == ["execute_sync", "graphql_impl"]
        assert all(call_result is result for _, _, call_result in calls)
        (_, execute_args, _), (_, impl_args, _) = calls
        assert impl_args[:2] == (schema, source)
        assert execute_args[0] is schema
        assert execute_args[1].loc.source.body == source
        assert execute_args[9] is middleware

    async def is_called_for_asynchronous_requests(calls):
        # The result is only awaitable if necessary.
        result = await graphql(schema, "{ a }", root_value)
        assert result == ({"a": "A"}, None)
        ((name, args, call_result),) = calls
        assert name == "graphql_impl"
        assert args[:2] == (schema, "{ a }")
        assert call_result is result

        calls.clear()
        result = await graphql(schema, "{ a b }", root_value)
        assert result == ({"a": "A", "b": "B"}, None)
        ((name, _, call_result),) = calls
        assert name == "graphql_impl"
        assert isawaitable(call_result)

    async def passes_the_document_and_middleware_to_execute_by_position():
        execute_args: list[tuple] = []

        def custom_execute(*args, **kwargs):
            execute_args.append(args)
            return execute(*args, **kwargs)

        harness = default_harness._replace(execute=custom_execute)
        middleware = [lambda next_, *args, **kwargs: next_(*args, **kwargs)]
        for result in (
            await graphql(
                schema, "{ a }", root_value, middleware=middleware, harness=harness
            ),
            graphql_sync(
                schema, "{ a }", root_value, middleware=middleware, harness=harness
            ),
        ):
            assert isinstance(result, ExecutionResult)
            assert result == ({"a": "A"}, None)
        for args in execute_args:
            assert args[0] is schema
            assert args[1].loc.source.body == "{ a }"
            assert args[11] is middleware
        assert len(execute_args) == 2

    @pytest.mark.parametrize("check_sync", [None, False, True])
    async def requires_synchronous_stages_for_any_check_sync(check_sync):
        async def custom_parse(source, **options):  # pragma: no cover
            return parse(source, **options)

        harness = default_harness._replace(parse=custom_parse)
        with pytest.raises(RuntimeError, match="failed to complete synchronously"):
            graphql_sync(schema, "{ a }", harness=harness, check_sync=check_sync)
        result = graphql_sync(schema, "{ a }", root_value, check_sync=check_sync)
        assert result == ({"a": "A"}, None)

    def passes_a_custom_check_for_awaitables_to_the_execution():
        checked: list[Any] = []

        def check_sync(value: Any) -> Any:
            checked.append(value)
            return False

        check: Any = check_sync
        result = graphql_sync(schema, "{ a }", root_value, check_sync=check)
        assert result == ({"a": "A"}, None)
        assert "A" in checked

        execute_args: list[tuple] = []

        def custom_execute(*args, **kwargs):
            execute_args.append(args)
            return execute(*args, **kwargs)

        harness = default_harness._replace(execute=custom_execute)
        for value in (check, True, False):
            graphql_sync(schema, "{ a }", root_value, check_sync=value, harness=harness)
        assert [args[13] for args in execute_args] == [
            check_sync,
            None,
            assume_not_awaitable,
        ]
        assert [args[14] for args in execute_args] == [
            None,
            None,
            assume_not_async_iterable,
        ]

    async def returns_an_execution_result_from_an_asynchronous_parser():
        parse_result = ExecutionResult({"cached": True}, None)

        async def custom_parse(_source, **_options):
            return parse_result

        harness = default_harness._replace(parse=custom_parse)
        assert await graphql(schema, "{ a }", harness=harness) is parse_result
