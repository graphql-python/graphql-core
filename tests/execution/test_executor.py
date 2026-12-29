from __future__ import annotations

import asyncio
import gc
from collections.abc import Awaitable
from importlib import import_module
from typing import Any, cast

import pytest

from graphql import default_harness, graphql, graphql_sync
from graphql.error import GraphQLError
from graphql.execution import (
    ExecutionResult,
    Executor,
    ExperimentalIncrementalExecutionResults,
    create_source_event_stream,
    execute,
    execute_root_selection_set,
    execute_sync,
    experimental_execute_incrementally,
    subscribe,
)
from graphql.execution.collect_fields import FieldDetails, FieldDetailsList
from graphql.execution.get_variable_signature import GraphQLVariableSignature
from graphql.execution.incremental.incremental_executor import IncrementalExecutor
from graphql.execution.values import VariableValues, VariableValueSource
from graphql.language import FieldNode, OperationDefinitionNode, parse
from graphql.pyutils import SuggestionBudget, Undefined, inspect, is_awaitable
from graphql.pyutils.path import Path
from graphql.pyutils.suggestion_budget import DEFAULT_SUGGESTION_BUDGET
from graphql.type import (
    GraphQLArgument,
    GraphQLBoolean,
    GraphQLDeferDirective,
    GraphQLField,
    GraphQLInputField,
    GraphQLInputObjectType,
    GraphQLInt,
    GraphQLInterfaceType,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLResolveInfo,
    GraphQLResolveInfoHelpers,
    GraphQLScalarType,
    GraphQLSchema,
    GraphQLStreamDirective,
    GraphQLString,
    GraphQLUnionType,
    ResponsePath,
)
from graphql.utilities import build_schema

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.filterwarnings("ignore:coroutine .* was never awaited:RuntimeWarning"),
    pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning"),
]


class ResultMap(dict):
    """A custom dict for the results of the fields."""


def all_maps(value: Any) -> list[Any]:
    """Get all nested dicts of a result."""
    if isinstance(value, list):
        return [map_ for item in value for map_ in all_maps(item)]
    if isinstance(value, dict):
        return [value, *(map_ for item in value.values() for map_ in all_maps(item))]
    return []


def describe_execute_handles_basic_execution_tasks():
    def coerces_a_custom_scalar_literal_for_each_field_invocation():
        coercions = 0

        def coerce_input_literal(_node, *_args):
            nonlocal coercions
            coercions += 1
            return coercions

        counted = GraphQLScalarType(
            "Counted",
            coerce_input_value=lambda value: value,
            coerce_input_literal=coerce_input_literal,
        )
        item = GraphQLObjectType(
            "Item",
            {
                "value": GraphQLField(
                    GraphQLInt,
                    {"n": GraphQLArgument(counted)},
                    resolve=lambda _source, _info, n: n,
                )
            },
        )
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query", {"item": GraphQLField(item, resolve=lambda *_args: {})}
            )
        )
        document = parse(
            """
            { left: item { ...Value } right: item { ...Value } }
            fragment Value on Item { value(n: 1) }
            """
        )
        assert execute_sync(schema, document) == (
            {"left": {"value": 1}, "right": {"value": 2}},
            None,
        )

    def reports_a_field_argument_coercion_error_at_each_response_path():
        schema = build_schema("type Query { items: [Query] value(ns: [Int!]): Int }")
        document = parse("query ($n: Int = 1) { items { value(ns: [$n]) } }")
        root_value = {"items": [{"value": 1}, {"value": 2}]}

        errors = execute_sync(
            schema, document, root_value, variable_values={"n": None}
        ).errors
        assert errors
        assert [error.path for error in errors] == [
            ["items", 0, "value"],
            ["items", 1, "value"],
        ]
        assert isinstance(errors[0].original_error, Exception)
        assert errors[1].original_error is not errors[0].original_error

        assert execute_sync(schema, document, root_value) == (
            {"items": [{"value": 1}, {"value": 2}]},
            None,
        )

    def uses_the_concrete_field_definition_for_argument_defaults():
        schema = build_schema(
            """
            interface Item { value(n: Int): Int }
            type A implements Item { value(n: Int = 1): Int }
            type B implements Item { value(n: Int = 2): Int }
            type Query { items: [Item] }
            """
        )

        def value(_info, n):
            return n

        root_value = {
            "items": [
                {"__typename": "A", "value": value},
                {"__typename": "B", "value": value},
            ]
        }
        assert execute_sync(schema, parse("{ items { value } }"), root_value) == (
            {"items": [{"value": 1}, {"value": 2}]},
            None,
        )

    def gives_each_list_item_its_own_field_arguments():
        schema = build_schema("type Query { items: [Query] value(n: Int): Int }")

        def value(_info, **args):
            args["n"] += 1
            return args["n"]

        item = {"value": value}
        assert execute_sync(
            schema, parse("{ items { value(n: 10) } }"), {"items": [item, item]}
        ) == ({"items": [{"value": 11}, {"value": 11}]}, None)

    def coerces_a_list_literal_per_item_in_each_fragment_variable_scope():
        schema = build_schema("type Query { items: [Query] value(ns: [Int]): Int }")
        document = parse(
            """
            { left: items { ...Value(n: 1) } right: items { ...Value(n: 2) } }
            fragment Value($n: Int) on Query { value(ns: [$n]) }
            """,
            experimental_fragment_arguments=True,
        )
        item = {"value": lambda _info, ns: ns.pop(0)}
        assert execute_sync(schema, document, {"items": [item, item]}) == (
            {
                "left": [{"value": 1}, {"value": 1}],
                "right": [{"value": 2}, {"value": 2}],
            },
            None,
        )

    def accepts_positional_arguments():
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Type",
                {"a": GraphQLField(GraphQLString, resolve=lambda obj, *_args: obj)},
            )
        )

        result = execute_sync(schema, parse("{ a }"), "rootValue")

        assert result == ({"a": "rootValue"}, None)

    def executes_the_root_selection_set_of_a_built_executor():
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Type",
                {"a": GraphQLField(GraphQLString, resolve=lambda obj, *_args: obj)},
            )
        )

        executor = Executor.build(schema, parse("{ a }"), "rootValue")
        assert isinstance(executor, Executor)

        assert execute_root_selection_set(executor) == ({"a": "rootValue"}, None)

    async def executes_arbitrary_code():
        class Data:
            def a(self, _info):
                return "Apple"

            def b(self, _info):
                return "Banana"

            def c(self, _info):
                return "Cookie"

            def d(self, _info):
                return "Donut"

            def e(self, _info):
                return "Egg"

            f = "Fish"

            # Called only by DataType::pic static resolver
            def pic(self, _info, size: int):
                return f"Pic of size: {size}"

            def deep(self, _info):
                return DeepData()

            def promise(self, _info):
                return promise_data()

        class DeepData:
            def a(self, _info):
                return "Already Been Done"

            def b(self, _info):
                return "Boring"

            def c(self, _info):
                return ["Contrived", None, "Confusing"]

            def deeper(self, _info):
                return [Data(), None, Data()]

        async def promise_data():
            await asyncio.sleep(0)
            return Data()

        DeepDataType: GraphQLObjectType

        DataType = GraphQLObjectType(
            "DataType",
            lambda: {
                "a": GraphQLField(GraphQLString),
                "b": GraphQLField(GraphQLString),
                "c": GraphQLField(GraphQLString),
                "d": GraphQLField(GraphQLString),
                "e": GraphQLField(GraphQLString),
                "f": GraphQLField(GraphQLString),
                "pic": GraphQLField(
                    GraphQLString,
                    args={"size": GraphQLArgument(GraphQLInt)},
                    resolve=lambda obj, info, size: obj.pic(info, size),
                ),
                "deep": GraphQLField(DeepDataType),
                "promise": GraphQLField(DataType),
            },
        )

        DeepDataType = GraphQLObjectType(
            "DeepDataType",
            {
                "a": GraphQLField(GraphQLString),
                "b": GraphQLField(GraphQLString),
                "c": GraphQLField(GraphQLList(GraphQLString)),
                "deeper": GraphQLField(GraphQLList(DataType)),
            },
        )

        document = parse(
            """
            query ($size: Int) {
              a,
              b,
              x: c
              ...c
              f
              ...on DataType {
                pic(size: $size)
                promise {
                  a
                }
              }
              deep {
                a
                b
                c
                deeper {
                  a
                  b
                }
              }
            }

            fragment c on DataType {
              d
              e
            }
            """
        )

        awaitable_result = execute(
            GraphQLSchema(DataType), document, Data(), variable_values={"size": 100}
        )
        assert isinstance(awaitable_result, Awaitable)
        result = await awaitable_result

        assert result == (
            {
                "a": "Apple",
                "b": "Banana",
                "x": "Cookie",
                "d": "Donut",
                "e": "Egg",
                "f": "Fish",
                "pic": "Pic of size: 100",
                "promise": {"a": "Apple"},
                "deep": {
                    "a": "Already Been Done",
                    "b": "Boring",
                    "c": ["Contrived", None, "Confusing"],
                    "deeper": [
                        {"a": "Apple", "b": "Banana"},
                        None,
                        {"a": "Apple", "b": "Banana"},
                    ],
                },
            },
            None,
        )

    async def stores_parallel_field_results_in_a_dict_by_default():
        async def value(_info):
            return 42

        result = await execute(  # type: ignore[misc]
            build_schema("type Query { value: Int }"),
            parse("{ __proto__: value }"),
            {"value": value},
        )

        assert result == ({"__proto__": 42}, None)
        assert type(result.data) is dict

    async def stores_parallel_field_results_in_the_supplied_result_map():
        async def value(_info):
            return 42

        map_ = ResultMap()
        result = await execute(  # type: ignore[misc]
            build_schema("type Query { value: Int }"),
            parse("{ __proto__: value }"),
            {"value": value},
            create_result_map=lambda: map_,
        )

        assert result == ({"__proto__": 42}, None)
        assert result.data is map_

    def merges_parallel_fragments():
        Type = GraphQLObjectType(
            "Type",
            lambda: {
                "a": GraphQLField(GraphQLString, resolve=lambda *_args: "Apple"),
                "b": GraphQLField(GraphQLString, resolve=lambda *_args: "Banana"),
                "c": GraphQLField(GraphQLString, resolve=lambda *_args: "Cherry"),
                "deep": GraphQLField(Type, resolve=lambda *_args: {}),
            },
        )
        schema = GraphQLSchema(Type)

        ast = parse(
            """
            { a, ...FragOne, ...FragTwo }

            fragment FragOne on Type {
              b
              deep { b, deeper: deep { b } }
            }

            fragment FragTwo on Type {
              c
              deep { c, deeper: deep { c } }
            }
            """
        )

        result = execute_sync(schema, ast)
        assert result == (
            {
                "a": "Apple",
                "b": "Banana",
                "c": "Cherry",
                "deep": {
                    "b": "Banana",
                    "c": "Cherry",
                    "deeper": {"b": "Banana", "c": "Cherry"},
                },
            },
            None,
        )

    def executes_empty_selection_sets():
        Type = GraphQLObjectType(
            "Type",
            lambda: {
                "a": GraphQLField(GraphQLString, resolve=lambda *_args: "Apple"),
                "deep": GraphQLField(Type, resolve=lambda *_args: {}),
            },
        )
        schema = GraphQLSchema(Type)

        document = parse(
            "{ a deep { } ...Frag } fragment Frag on Type { }",
            allow_empty_selection_sets=True,
        )

        result = execute_sync(schema, document)
        assert result == ({"a": "Apple", "deep": {}}, None)

        empty_document = parse("{ }", allow_empty_selection_sets=True)
        assert execute_sync(schema, empty_document) == ({}, None)

    def provides_info_about_current_execution_state():
        resolved_infos = []

        def resolve(_obj, info):
            resolved_infos.append(info)

        test_type = GraphQLObjectType(
            "Test", {"test": GraphQLField(GraphQLString, resolve=resolve)}
        )

        schema = GraphQLSchema(test_type)

        document = parse("query ($var: String) { result: test }")
        root_value = {"root": "val"}
        variable_values = {"var": "abc"}
        execute_sync(schema, document, root_value, variable_values=variable_values)

        assert len(resolved_infos) == 1
        async_helpers = resolved_infos[0].async_helpers
        assert isinstance(async_helpers, GraphQLResolveInfoHelpers)
        assert async_helpers._fields == ("gather", "track")
        gather = async_helpers.gather
        assert callable(gather)
        track = async_helpers.track
        assert callable(track)
        track(["not awaitable"])  # non-awaitable values are ignored

        operation = cast("OperationDefinitionNode", document.definitions[0])
        assert operation
        assert operation.kind == "operation_definition"
        field = cast("FieldNode", operation.selection_set.selections[0])

        assert resolved_infos[0] == GraphQLResolveInfo(
            field_name="test",
            field_nodes=[field],
            return_type=GraphQLString,
            parent_type=cast("GraphQLObjectType", schema.query_type),
            path=ResponsePath(None, "result", "Test"),
            schema=schema,
            fragments={},
            root_value=root_value,
            operation=operation,
            variable_values=VariableValues(
                sources={
                    "var": VariableValueSource(
                        signature=GraphQLVariableSignature(
                            name="var",
                            type=GraphQLString,
                            default=None,
                        ),
                        value="abc",
                    )
                },
                coerced={"var": "abc"},
            ),
            context=None,
            is_awaitable=resolved_infos[0].is_awaitable,
            abort_signal=None,
            async_helpers=async_helpers,
        )

    def it_populates_path_correctly_with_complex_types():
        path: ResponsePath | None = None

        def resolve(_val, info):
            nonlocal path
            path = info.path

        def resolve_type(_val, _info, _type):
            return "SomeObject"

        some_object = GraphQLObjectType(
            "SomeObject", {"test": GraphQLField(GraphQLString, resolve=resolve)}
        )
        some_union = GraphQLUnionType(
            "SomeUnion", [some_object], resolve_type=resolve_type
        )
        test_type = GraphQLObjectType(
            "SomeQuery",
            {
                "test": GraphQLField(
                    GraphQLNonNull(GraphQLList(GraphQLNonNull(some_union)))
                )
            },
        )
        schema = GraphQLSchema(test_type)
        root_value: Any = {"test": [{}]}
        document = parse(
            """
            query {
              l1: test {
                ... on SomeObject {
                  l2: test
                }
              }
            }
            """
        )

        execute_sync(schema, document, root_value)

        assert path is not None
        prev, key, typename = path
        assert key == "l2"
        assert typename == "SomeObject"
        assert prev is not None
        prev, key, typename = prev
        assert key == 0
        assert typename is None
        assert prev is not None
        prev, key, typename = prev
        assert key == "l1"
        assert typename == "SomeQuery"
        assert prev is None

    def threads_root_value_context_correctly():
        resolved_values = []

        class Data:
            context_thing = "thing"

        def resolve(obj, _info):
            resolved_values.append(obj)

        schema = GraphQLSchema(
            GraphQLObjectType(
                "Type", {"a": GraphQLField(GraphQLString, resolve=resolve)}
            )
        )

        document = parse("query Example { a }")
        root_value = Data()
        execute_sync(schema, document, root_value)

        assert len(resolved_values) == 1
        assert resolved_values[0] is root_value

    def correctly_threads_arguments():
        resolved_args = []

        def resolve(_obj, _info, **args):
            resolved_args.append(args)

        schema = GraphQLSchema(
            GraphQLObjectType(
                "Type",
                {
                    "b": GraphQLField(
                        GraphQLString,
                        args={
                            "numArg": GraphQLArgument(GraphQLInt),
                            "stringArg": GraphQLArgument(GraphQLString),
                        },
                        resolve=resolve,
                    )
                },
            )
        )

        document = parse(
            """
            query Example {
              b(numArg: 123, stringArg: "foo")
            }
            """
        )

        execute_sync(schema, document)

        assert len(resolved_args) == 1
        assert resolved_args[0] == {"numArg": 123, "stringArg": "foo"}

    async def nulls_out_error_subtrees():
        document = parse(
            """
            {
              syncOk
              syncError
              syncRawError
              syncReturnError
              syncReturnErrorList
              asyncOk
              asyncError
              asyncRawError
              asyncReturnError
              asyncReturnErrorWithExtensions
            }
            """
        )

        schema = GraphQLSchema(
            GraphQLObjectType(
                "Type",
                {
                    "syncOk": GraphQLField(GraphQLString),
                    "syncError": GraphQLField(GraphQLString),
                    "syncRawError": GraphQLField(GraphQLString),
                    "syncReturnError": GraphQLField(GraphQLString),
                    "syncReturnErrorList": GraphQLField(GraphQLList(GraphQLString)),
                    "asyncOk": GraphQLField(GraphQLString),
                    "asyncError": GraphQLField(GraphQLString),
                    "asyncErrorWithExtensions": GraphQLField(GraphQLString),
                    "asyncRawError": GraphQLField(GraphQLString),
                    "asyncReturnError": GraphQLField(GraphQLString),
                    "asyncReturnErrorWithExtensions": GraphQLField(GraphQLString),
                },
            )
        )

        class Data:
            def syncOk(self, _info):
                return "sync ok"

            def syncError(self, _info):
                raise GraphQLError("Error getting syncError")

            def syncRawError(self, _info):
                raise Exception("Error getting syncRawError")

            def syncReturnError(self, _info):
                return Exception("Error getting syncReturnError")

            def syncReturnErrorList(self, _info):
                return [
                    "sync0",
                    Exception("Error getting syncReturnErrorList1"),
                    "sync2",
                    Exception("Error getting syncReturnErrorList3"),
                ]

            async def asyncOk(self, _info):
                return "async ok"

            async def asyncError(self, _info):
                raise GraphQLError("Error getting asyncError")

            async def asyncRawError(self, _info):
                raise Exception("Error getting asyncRawError")

            async def asyncReturnError(self, _info):
                return GraphQLError("Error getting asyncReturnError")

            async def asyncReturnErrorWithExtensions(self, _info):
                return GraphQLError(
                    "Error getting asyncReturnErrorWithExtensions",
                    extensions={"foo": "bar"},
                )

        awaitable_result = execute(schema, document, Data())
        assert isinstance(awaitable_result, Awaitable)
        result = await awaitable_result

        assert result == (
            {
                "syncOk": "sync ok",
                "syncError": None,
                "syncRawError": None,
                "syncReturnError": None,
                "syncReturnErrorList": ["sync0", None, "sync2", None],
                "asyncOk": "async ok",
                "asyncError": None,
                "asyncRawError": None,
                "asyncReturnError": None,
                "asyncReturnErrorWithExtensions": None,
            },
            [
                {
                    "message": "Error getting syncError",
                    "locations": [(4, 15)],
                    "path": ["syncError"],
                },
                {
                    "message": "Error getting syncRawError",
                    "locations": [(5, 15)],
                    "path": ["syncRawError"],
                },
                {
                    "message": "Error getting syncReturnError",
                    "locations": [(6, 15)],
                    "path": ["syncReturnError"],
                },
                {
                    "message": "Error getting syncReturnErrorList1",
                    "locations": [(7, 15)],
                    "path": ["syncReturnErrorList", 1],
                },
                {
                    "message": "Error getting syncReturnErrorList3",
                    "locations": [(7, 15)],
                    "path": ["syncReturnErrorList", 3],
                },
                {
                    "message": "Error getting asyncError",
                    "locations": [(9, 15)],
                    "path": ["asyncError"],
                },
                {
                    "message": "Error getting asyncRawError",
                    "locations": [(10, 15)],
                    "path": ["asyncRawError"],
                },
                {
                    "message": "Error getting asyncReturnError",
                    "locations": [(11, 15)],
                    "path": ["asyncReturnError"],
                },
                {
                    "message": "Error getting asyncReturnErrorWithExtensions",
                    "locations": [(12, 15)],
                    "path": ["asyncReturnErrorWithExtensions"],
                    "extensions": {"foo": "bar"},
                },
            ],
        )

    def handles_sync_errors_combined_with_async_ones():
        is_async_resolver_finished = False

        async def async_resolver(_obj, _info):
            nonlocal is_async_resolver_finished
            is_async_resolver_finished = True  # pragma: no cover

        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {
                    "syncNullError": GraphQLField(
                        GraphQLNonNull(GraphQLString), resolve=lambda _obj, _info: None
                    ),
                    "asyncNullError": GraphQLField(
                        GraphQLNonNull(GraphQLString), resolve=async_resolver
                    ),
                },
            )
        )

        document = parse(
            """
            {
              asyncNullError
              syncNullError
            }
            """
        )

        result = execute(schema, document)

        assert is_async_resolver_finished is False

        assert result == (
            None,
            [
                {
                    "message": "Cannot return null"
                    " for non-nullable field Query.syncNullError.",
                    "locations": [(4, 15)],
                    "path": ["syncNullError"],
                }
            ],
        )

    @pytest.mark.filterwarnings("error:.*was never awaited:RuntimeWarning")
    async def handles_sync_errors_combined_with_async_ones_in_async_context():
        is_async_resolver_finished = False

        async def async_resolver(_obj, _info):
            nonlocal is_async_resolver_finished
            is_async_resolver_finished = True

        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {
                    "syncNullError": GraphQLField(
                        GraphQLNonNull(GraphQLString), resolve=lambda _obj, _info: None
                    ),
                    "asyncNullError": GraphQLField(
                        GraphQLNonNull(GraphQLString), resolve=async_resolver
                    ),
                },
            )
        )

        document = parse(
            """
            {
              asyncNullError
              syncNullError
            }
            """
        )

        result = execute(schema, document)

        assert is_async_resolver_finished is False

        assert result == (
            None,
            [
                {
                    "message": "Cannot return null"
                    " for non-nullable field Query.syncNullError.",
                    "locations": [(4, 15)],
                    "path": ["syncNullError"],
                }
            ],
        )

        # within an event loop, the pending async resolver
        # is settled in the background instead of being orphaned
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert is_async_resolver_finished is True

    async def handles_async_bubbling_errors_combined_with_non_bubbling():
        async def resolve_null(*_args):
            await asyncio.sleep(0)

        async def resolve_error(*_args):
            await asyncio.sleep(0)
            raise RuntimeError("Oops")

        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {
                    "asyncNonNullError": GraphQLField(
                        GraphQLNonNull(GraphQLString), resolve=resolve_null
                    ),
                    "asyncError": GraphQLField(GraphQLString, resolve=resolve_error),
                },
            )
        )

        # Order is important here, as the nullable error should resolve first

        document = parse(
            """
            {
                asyncError
                asyncNonNullError
            }
            """
        )

        awaitable_result = execute(schema, document)
        assert isinstance(awaitable_result, Awaitable)
        result = await awaitable_result

        assert result == (
            None,
            [
                {"message": "Oops", "locations": [(3, 17)], "path": ["asyncError"]},
                {
                    "message": "Cannot return null for non-nullable field"
                    " Query.asyncNonNullError.",
                    "locations": [(4, 17)],
                    "path": ["asyncNonNullError"],
                },
            ],
        )

    def full_response_path_is_included_for_non_nullable_fields():
        def resolve_ok(*_args):
            return {}

        def resolve_error(*_args):
            raise Exception("Catch me if you can")

        A = GraphQLObjectType(
            "A",
            lambda: {
                "nullableA": GraphQLField(A, resolve=resolve_ok),
                "nonNullA": GraphQLField(GraphQLNonNull(A), resolve=resolve_ok),
                "throws": GraphQLField(GraphQLNonNull(A), resolve=resolve_error),
            },
        )

        schema = GraphQLSchema(
            GraphQLObjectType(
                "query", lambda: {"nullableA": GraphQLField(A, resolve=resolve_ok)}
            )
        )

        document = parse(
            """
            query {
              nullableA {
                aliasedA: nullableA {
                  nonNullA {
                    anotherA: nonNullA {
                      throws
                    }
                  }
                }
              }
            }
            """
        )

        assert execute_sync(schema, document) == (
            {"nullableA": {"aliasedA": None}},
            [
                {
                    "message": "Catch me if you can",
                    "locations": [(7, 23)],
                    "path": ["nullableA", "aliasedA", "nonNullA", "anotherA", "throws"],
                }
            ],
        )

    def uses_the_inline_operation_if_no_operation_name_is_provided():
        schema = GraphQLSchema(
            GraphQLObjectType("Type", {"a": GraphQLField(GraphQLString)})
        )

        document = parse("{ a }")

        class Data:
            a = "b"

        result = execute_sync(schema, document, Data())
        assert result == ({"a": "b"}, None)

    def uses_the_only_operation_if_no_operation_name_is_provided():
        schema = GraphQLSchema(
            GraphQLObjectType("Type", {"a": GraphQLField(GraphQLString)})
        )

        document = parse("query Example { a }")

        class Data:
            a = "b"

        result = execute_sync(schema, document, Data())
        assert result == ({"a": "b"}, None)

    def uses_the_named_operation_if_operation_name_is_provided():
        schema = GraphQLSchema(
            GraphQLObjectType("Type", {"a": GraphQLField(GraphQLString)})
        )

        document = parse(
            """
            query Example { first: a }
            query OtherExample { second: a }
            """
        )

        class Data:
            a = "b"

        result = execute_sync(schema, document, Data(), operation_name="OtherExample")
        assert result == ({"second": "b"}, None)

    def provides_error_if_no_operation_is_provided():
        schema = GraphQLSchema(
            GraphQLObjectType("Type", {"a": GraphQLField(GraphQLString)})
        )

        document = parse("fragment Example on Type { a }")

        class Data:
            a = "b"

        result = execute_sync(schema, document, Data())
        assert result == (None, [{"message": "Must provide an operation."}])

    def errors_if_no_operation_name_is_provided_with_multiple_operations():
        schema = GraphQLSchema(
            GraphQLObjectType("Type", {"a": GraphQLField(GraphQLString)})
        )

        document = parse(
            """
            query Example { a }
            query OtherExample { a }
            """
        )

        result = execute_sync(schema, document)
        assert result == (
            None,
            [
                {
                    "message": "Must provide operation name if query contains"
                    " multiple operations."
                }
            ],
        )

    def errors_if_unknown_operation_name_is_provided():
        schema = GraphQLSchema(
            GraphQLObjectType("Type", {"a": GraphQLField(GraphQLString)})
        )

        document = parse(
            """
            query Example { a }
            query OtherExample { a }
            """
        )

        result = execute_sync(schema, document, operation_name="UnknownExample")
        assert result == (
            None,
            [{"message": "Unknown operation named 'UnknownExample'."}],
        )

    def errors_if_unknown_operation_name_is_provided_for_incremental_execution():
        schema = GraphQLSchema(
            GraphQLObjectType("Type", {"a": GraphQLField(GraphQLString)})
        )

        result = experimental_execute_incrementally(
            schema, parse("query Example { a }"), operation_name="UnknownExample"
        )
        assert result == (
            None,
            [{"message": "Unknown operation named 'UnknownExample'."}],
        )

    def errors_if_empty_string_is_provided_as_operation_name():
        schema = GraphQLSchema(
            GraphQLObjectType("Type", {"a": GraphQLField(GraphQLString)})
        )

        document = parse("{ a }")

        result = execute_sync(schema, document, operation_name="")
        assert result == (
            None,
            [{"message": "Unknown operation named ''."}],
        )

    def uses_the_query_schema_for_queries():
        schema = GraphQLSchema(
            GraphQLObjectType("Q", {"a": GraphQLField(GraphQLString)}),
            GraphQLObjectType("M", {"c": GraphQLField(GraphQLString)}),
            GraphQLObjectType("S", {"a": GraphQLField(GraphQLString)}),
        )

        document = parse(
            """
            query Q { a }
            mutation M { c }
            subscription S { a }
            """
        )

        class Data:
            a = "b"
            c = "d"

        result = execute_sync(schema, document, Data(), operation_name="Q")
        assert result == ({"a": "b"}, None)

    def uses_the_mutation_schema_for_mutations():
        schema = GraphQLSchema(
            GraphQLObjectType("Q", {"a": GraphQLField(GraphQLString)}),
            GraphQLObjectType("M", {"c": GraphQLField(GraphQLString)}),
        )

        document = parse(
            """
            query Q { a }
            mutation M { c }
            """
        )

        class Data:
            a = "b"
            c = "d"

        result = execute_sync(schema, document, Data(), operation_name="M")
        assert result == ({"c": "d"}, None)

    def uses_the_subscription_schema_for_subscriptions():
        schema = GraphQLSchema(
            query=GraphQLObjectType("Q", {"a": GraphQLField(GraphQLString)}),
            subscription=GraphQLObjectType("S", {"a": GraphQLField(GraphQLString)}),
        )

        document = parse(
            """
            query Q { a }
            subscription S { a }
            """
        )

        class Data:
            a = "b"
            c = "d"

        result = execute_sync(schema, document, Data(), operation_name="S")
        assert result == ({"a": "b"}, None)

    def errors_when_using_original_execute_with_schemas_including_experimental_defer():
        schema = GraphQLSchema(
            query=GraphQLObjectType("Q", {"a": GraphQLField(GraphQLString)}),
            directives=[GraphQLDeferDirective],
        )
        document = parse("query Q { a }")

        with pytest.raises(GraphQLError) as exc_info:
            execute(schema, document)

        assert str(exc_info.value) == (
            "The provided schema unexpectedly contains experimental directives"
            " (@defer or @stream). These directives may only be utilized"
            " if experimental execution features are explicitly enabled."
        )

    def errors_when_using_original_execute_with_schemas_including_experimental_stream():
        schema = GraphQLSchema(
            query=GraphQLObjectType("Q", {"a": GraphQLField(GraphQLString)}),
            directives=[GraphQLStreamDirective],
        )
        document = parse("query Q { a }")

        with pytest.raises(GraphQLError) as exc_info:
            execute(schema, document)

        assert str(exc_info.value) == (
            "The provided schema unexpectedly contains experimental directives"
            " (@defer or @stream). These directives may only be utilized"
            " if experimental execution features are explicitly enabled."
        )

    def resolves_to_an_error_if_schema_does_not_support_operation():
        schema = GraphQLSchema(assume_valid=True)

        document = parse(
            """
            query Q { __typename }
            mutation M { __typename }
            subscription S { __typename }
            """
        )

        assert execute_sync(schema, document, operation_name="Q") == (
            None,
            [
                {
                    "message": "Schema is not configured to execute query operation.",
                    "locations": [(2, 13)],
                }
            ],
        )

        assert execute_sync(schema, document, operation_name="M") == (
            None,
            [
                {
                    "message": "Schema is not configured to execute"
                    " mutation operation.",
                    "locations": [(3, 13)],
                }
            ],
        )

        assert execute_sync(schema, document, operation_name="S") == (
            None,
            [
                {
                    "message": "Schema is not configured to execute"
                    " subscription operation.",
                    "locations": [(4, 13)],
                }
            ],
        )

    async def correct_field_ordering_despite_execution_order():
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Type",
                {
                    "a": GraphQLField(GraphQLString),
                    "b": GraphQLField(GraphQLString),
                    "c": GraphQLField(GraphQLString),
                    "d": GraphQLField(GraphQLString),
                    "e": GraphQLField(GraphQLString),
                },
            )
        )

        document = parse("{ a, b, c, d, e}")

        class Data:
            def a(self, _info):
                return "a"

            async def b(self, _info):
                return "b"

            def c(self, _info):
                return "c"

            async def d(self, _info):
                return "d"

            def e(self, _info):
                return "e"

        awaitable_result = execute(schema, document, Data())
        assert isinstance(awaitable_result, Awaitable)
        result = await awaitable_result

        assert result == ({"a": "a", "b": "b", "c": "c", "d": "d", "e": "e"}, None)

    async def returns_correct_field_values_when_awaitables_resolve_in_reverse_order():
        schema = build_schema("type Query { slow: String, sync: String, fast: String }")
        fast_done = asyncio.Event()
        finished: list[str] = []

        async def slow(_info):
            await fast_done.wait()
            finished.append("slow")
            return "slow"

        async def fast(_info):
            fast_done.set()
            finished.append("fast")
            return "fast"

        awaitable_result = execute(
            schema,
            parse("{ slow sync fast }"),
            {"slow": slow, "sync": "sync", "fast": fast},
        )
        assert isinstance(awaitable_result, Awaitable)
        result = await awaitable_result

        assert finished == ["fast", "slow"]
        assert result == ({"slow": "slow", "sync": "sync", "fast": "fast"}, None)
        assert list(result.data or {}) == ["slow", "sync", "fast"]

    def avoids_recursion():
        schema = GraphQLSchema(
            GraphQLObjectType("Type", {"a": GraphQLField(GraphQLString)})
        )

        document = parse(
            """
            query Q {
              a
              ...Frag
              ...Frag
            }

            fragment Frag on Type {
              a,
              ...Frag
            }
            """
        )

        class Data:
            a = "b"

        result = execute_sync(schema, document, Data(), operation_name="Q")

        assert result == ({"a": "b"}, None)

    def ignores_missing_sub_selections_on_fields():
        some_type = GraphQLObjectType("SomeType", {"b": GraphQLField(GraphQLString)})
        schema = GraphQLSchema(
            GraphQLObjectType("Query", {"a": GraphQLField(some_type)})
        )
        document = parse("{ a }")
        root_value = {"a": {"b": "c"}}

        result = execute_sync(schema, document, root_value)
        assert result == ({"a": {}}, None)

    def does_not_include_illegal_fields_in_output():
        schema = GraphQLSchema(
            GraphQLObjectType("Q", {"a": GraphQLField(GraphQLString)})
        )

        document = parse("{ thisIsIllegalDoNotIncludeMe }")

        result = execute_sync(schema, document)

        assert result == ({}, None)

    def does_not_include_arguments_that_were_not_set():
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Type",
                {
                    "field": GraphQLField(
                        GraphQLString,
                        args={
                            "a": GraphQLArgument(GraphQLBoolean),
                            "b": GraphQLArgument(GraphQLBoolean),
                            "c": GraphQLArgument(GraphQLBoolean),
                            "d": GraphQLArgument(GraphQLInt),
                            "e": GraphQLArgument(GraphQLInt),
                        },
                        resolve=lambda _source, _info, **args: inspect(args),
                    )
                },
            )
        )

        document = parse("{ field(a: true, c: false, e: 0) }")

        assert execute_sync(schema, document) == (
            {"field": "{'a': True, 'c': False, 'e': 0}"},
            None,
        )

    async def fails_when_is_type_of_check_is_not_met():
        class Special:
            value: str

            def __init__(self, value):
                self.value = value

        class NotSpecial:
            value: str

            def __init__(self, value):
                self.value = value

        def is_type_of_special(obj, _info):
            is_special = isinstance(obj, Special)
            if not _info.context["async"]:
                return is_special

            async def async_is_special():
                return is_special

            return async_is_special()

        SpecialType = GraphQLObjectType(
            "SpecialType",
            {"value": GraphQLField(GraphQLString)},
            is_type_of=is_type_of_special,
        )

        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query", {"specials": GraphQLField(GraphQLList(SpecialType))}
            )
        )

        document = parse("{ specials { value } }")
        root_value = {"specials": [Special("foo"), NotSpecial("bar")]}

        result = execute_sync(schema, document, root_value, {"async": False})
        assert not isinstance(result, Awaitable)
        assert result == (
            {"specials": [{"value": "foo"}, None]},
            [
                {
                    "message": "Expected value of type 'SpecialType' but got:"
                    " <NotSpecial instance>.",
                    "locations": [(1, 3)],
                    "path": ["specials", 1],
                }
            ],
        )

        async_result = execute(schema, document, root_value, {"async": True})
        assert isinstance(async_result, Awaitable)
        awaited_result = await async_result
        assert awaited_result == result

    def fails_when_coerce_output_value_of_custom_scalar_does_not_return_a_value():
        custom_scalar = GraphQLScalarType(
            "CustomScalar",
            coerce_output_value=lambda _value: Undefined,  # returns nothing
        )
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query",
                {
                    "customScalar": GraphQLField(
                        custom_scalar, resolve=lambda *_args: "CUSTOM_VALUE"
                    )
                },
            )
        )

        result = execute_sync(schema, parse("{ customScalar }"))
        assert result == (
            {"customScalar": None},
            [
                {
                    "message": "Expected `CustomScalar.coerce_output_value("
                    "'CUSTOM_VALUE')` to return non-nullable value,"
                    " returned: Undefined",
                    "locations": [(1, 3)],
                    "path": ["customScalar"],
                }
            ],
        )

    def executes_ignoring_invalid_non_executable_definitions():
        schema = GraphQLSchema(
            GraphQLObjectType("Query", {"foo": GraphQLField(GraphQLString)})
        )

        document = parse(
            """
            { foo }

            type Query { bar: String }
            """
        )

        result = execute_sync(schema, document)
        assert result == ({"foo": None}, None)

    def uses_a_custom_field_resolver():
        schema = GraphQLSchema(
            GraphQLObjectType("Query", {"foo": GraphQLField(GraphQLString)})
        )
        document = parse("{ foo }")

        def field_resolver(_source, info):
            # For the purposes of test, just return the name of the field!
            return info.field_name

        result = execute_sync(schema, document, field_resolver=field_resolver)
        assert result == ({"foo": "foo"}, None)

    def uses_a_custom_type_resolver():
        document = parse("{ foo { bar } }")

        foo_interface = GraphQLInterfaceType(
            "FooInterface", {"bar": GraphQLField(GraphQLString)}
        )

        foo_object = GraphQLObjectType(
            "FooObject", {"bar": GraphQLField(GraphQLString)}, [foo_interface]
        )

        schema = GraphQLSchema(
            GraphQLObjectType("Query", {"foo": GraphQLField(foo_interface)}),
            types=[foo_object],
        )

        possible_types = None

        def type_resolver(_source, info, abstract_type):
            # Resolver should be able to figure out all possible types on its own
            nonlocal possible_types
            possible_types = info.schema.get_possible_types(abstract_type)
            return "FooObject"

        root_value = {"foo": {"bar": "bar"}}
        result = execute_sync(schema, document, root_value, type_resolver=type_resolver)

        assert result == ({"foo": {"bar": "bar"}}, None)
        assert possible_types == [foo_object]

    def uses_a_different_number_of_max_coercion_errors():
        schema = GraphQLSchema(
            query=GraphQLObjectType("Query", {"dummy": GraphQLField(GraphQLString)}),
            mutation=GraphQLObjectType(
                "Mutation",
                {
                    "updateUser": GraphQLField(
                        GraphQLString,
                        args={
                            "data": GraphQLArgument(
                                GraphQLInputObjectType(
                                    "User",
                                    {
                                        "email": GraphQLInputField(
                                            GraphQLNonNull(GraphQLString)
                                        )
                                    },
                                )
                            )
                        },
                    )
                },
            ),
        )

        document = parse(
            """
            mutation ($data: User) {
                updateUser(data: $data)
            }
            """
        )

        result = execute_sync(
            schema,
            document,
            variable_values={
                "data": {
                    "email": "",
                    "wrongArg": "wrong",
                    "wrongArg2": "wrong",
                    "wrongArg3": "wrong",
                }
            },
            max_coercion_errors=1,
        )

        # Returns at least 2 errors, one for the first 'wrongArg', and one for the
        # coercion limit
        assert result == (
            None,
            [
                {
                    "message": "Variable '$data' has invalid value:"
                    " Expected value of type 'User' not to include unknown field"
                    " 'wrongArg', found: {'email': '', 'wrongArg': 'wrong',"
                    " 'wrongArg2': 'wrong', 'wrongArg3': 'wrong'}.",
                    "locations": [(2, 23)],
                },
                {
                    "message": "Too many errors processing variables,"
                    " error limit reached. Execution aborted.",
                },
            ],
        )

    def uses_the_shared_subfield_cache_in_incremental_child_executors(monkeypatch):
        module = import_module("graphql.execution.executor")
        collect_subfields = module.collect_subfields
        calls: list[tuple] = []

        def recording_collect_subfields(*args):
            calls.append(args)
            return collect_subfields(*args)

        monkeypatch.setattr(module, "collect_subfields", recording_collect_subfields)
        parent = IncrementalExecutor.build(
            build_schema("type Query { nested: Query, name: String }"),
            parse("{ nested { name } }"),
            {"nested": {"name": "value"}},
        )
        assert isinstance(parent, IncrementalExecutor)
        child = parent.create_sub_executor()
        assert child._shared_state is parent._shared_state  # noqa: SLF001
        assert child.execute_operation() == ({"nested": {"name": "value"}}, None)
        assert len(calls) == 1

    def memoizes_subfields_separately_for_each_execution():
        schema = build_schema("type Query { nested: Query, name: String }")
        document = parse("{ nested { name } }")
        query_type = schema.query_type
        assert query_type
        parent, other = (IncrementalExecutor.build(schema, document) for _ in range(2))
        assert isinstance(parent, IncrementalExecutor)
        assert isinstance(other, IncrementalExecutor)
        node = parent.operation.selection_set.selections[0]
        assert isinstance(node, FieldNode)
        fields = [FieldDetails(node, None)]

        collected = parent.collect_subfields(query_type, fields)
        child = parent.create_sub_executor()
        assert child.collect_subfields(query_type, fields) is collected
        assert other.collect_subfields(query_type, fields) is not collected

    def memoizes_collect_subfields_results():
        deep_type = GraphQLObjectType("DeepType", {"name": GraphQLField(GraphQLString)})
        schema = GraphQLSchema(
            GraphQLObjectType("Query", {"deep": GraphQLField(deep_type)})
        )
        document = parse("{ deep { name } }")
        executor = Executor.build(schema, document)

        assert isinstance(executor, Executor)

        operation = executor.operation
        node = operation.selection_set.selections[0]
        assert isinstance(node, FieldNode)

        field_details_list = [FieldDetails(node=node, defer_usage=None)]

        first = executor.collect_subfields(deep_type, field_details_list)
        second = executor.collect_subfields(deep_type, field_details_list)

        assert second is first

        third = executor.collect_subfields(
            deep_type, [FieldDetails(node=node, defer_usage=None)]
        )

        assert third is not first

    def retains_memoization_keys_until_execution_finishes():
        released: list[str] = []

        class TrackedFieldDetails(FieldDetails):
            def __del__(self) -> None:
                released.append(self.node.name.value)

        item_type = GraphQLObjectType(
            "Item",
            {"key": GraphQLField(GraphQLString), "name": GraphQLField(GraphQLString)},
        )
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query", {"a": GraphQLField(item_type), "b": GraphQLField(item_type)}
            )
        )
        document = parse("{ a { key } b { name } }")
        executor = Executor.build(schema, document)
        assert isinstance(executor, Executor)
        a_node, b_node = executor.operation.selection_set.selections
        assert isinstance(a_node, FieldNode)
        assert isinstance(b_node, FieldNode)

        first_fields: list[FieldDetails] = [TrackedFieldDetails(a_node, None)]
        first = executor.collect_subfields(item_type, first_fields)
        del first_fields
        gc.collect()
        assert released == []

        second_fields: list[FieldDetails] = [TrackedFieldDetails(b_node, None)]
        second = executor.collect_subfields(item_type, second_fields)
        assert second is not first
        assert list(first.grouped_field_set) == ["key"]
        assert list(second.grouped_field_set) == ["name"]
        del second_fields
        gc.collect()
        assert released == []

        del executor
        gc.collect()
        assert sorted(released) == ["a", "b"]


def describe_base_executor_without_incremental_delivery():
    def deduplicates_errors_at_nulled_positions():
        from graphql.execution.executor import CollectedErrors
        from graphql.pyutils import Path

        collected_errors = CollectedErrors()
        path = Path(None, "foo", "Foo")
        error = GraphQLError("first")
        collected_errors.add(error, path)
        assert collected_errors.errors == [error]
        assert collected_errors.has_nulled_position(path)
        # errors at or under an already nulled position are not added
        collected_errors.add(GraphQLError("same position"), path)
        collected_errors.add(GraphQLError("under position"), path.add_key("bar"))
        assert collected_errors.errors == [error]
        assert not collected_errors.has_nulled_position(Path(None, "other", "Foo"))

    async def awaits_each_item_once_when_execution_ignores_stream():
        awaited = 0

        class Item:
            def __await__(self):
                nonlocal awaited
                awaited += 1
                yield from asyncio.sleep(0).__await__()
                return 1

        result = execute(
            build_schema("type Query { items: [Int] }"),
            parse("{ items @stream }"),
            {"items": [Item()]},
            executor_class=Executor,
        )
        assert isinstance(result, Awaitable)
        assert await result == ({"items": [1]}, None)
        assert awaited == 1

    def ignores_stream_directives():
        schema = GraphQLSchema(
            GraphQLObjectType(
                "Query", {"list": GraphQLField(GraphQLList(GraphQLString))}
            ),
            directives=[GraphQLStreamDirective],
        )
        document = parse("{ list @stream(initialCount: 1) }")
        executor = Executor.build(schema, document, {"list": ["a", "b", "c"]})
        assert isinstance(executor, Executor)
        # the base executor completes the whole list, ignoring @stream
        assert executor.execute_operation() == ({"list": ["a", "b", "c"]}, None)

    def memoizes_the_stream_usage_of_a_field(monkeypatch):
        executor = Executor.build(
            build_schema("type Query { items: [Int] }"),
            parse(
                """
                {
                  plain: items
                  included: items @include(if: true)
                  streamed: items @stream(initialCount: 1)
                }
                """
            ),
        )
        assert isinstance(executor, Executor)
        lookups: list[FieldDetailsList] = []
        read_stream_usage = executor.read_stream_usage

        def spy_on_lookup(field_details_list):
            lookups.append(field_details_list)
            return read_stream_usage(field_details_list)

        monkeypatch.setattr(executor, "read_stream_usage", spy_on_lookup)
        plain, included, streamed = (
            [FieldDetails(cast("FieldNode", node), None)]
            for node in executor.operation.selection_set.selections
        )
        path = Path(None, "items", "Query")

        assert executor.get_stream_usage(plain, path) is None
        assert lookups == []

        # also memoizes the absence of @stream on a field with other directives
        assert executor.get_stream_usage(included, path) is None
        assert executor.get_stream_usage(included, path) is None
        assert lookups == [included]

        stream_usage = executor.get_stream_usage(streamed, path)
        assert stream_usage is not None
        assert stream_usage.initial_count == 1
        assert executor.get_stream_usage(streamed, path) is stream_usage
        assert lookups == [included, streamed]

    def ignores_defer_directives_on_subfields():
        obj_type = GraphQLObjectType("Obj", {"echo": GraphQLField(GraphQLString)})
        schema = GraphQLSchema(
            GraphQLObjectType("Query", {"obj": GraphQLField(obj_type)}),
            directives=[GraphQLDeferDirective],
        )
        document = parse("{ obj { ... @defer { echo } } }")
        executor = Executor.build(schema, document, {"obj": {"echo": "hello"}})
        assert isinstance(executor, Executor)
        # the base executor executes deferred subfields inline
        assert executor.execute_operation() == ({"obj": {"echo": "hello"}}, None)

    async def completes_async_is_type_of_with_async_subfields():
        async def is_obj(_value, _info):
            return True

        async def echo(_value, _info):
            return "hello"

        obj_type = GraphQLObjectType(
            "Obj",
            {"echo": GraphQLField(GraphQLString, resolve=echo)},
            is_type_of=is_obj,
        )
        schema = GraphQLSchema(
            GraphQLObjectType("Query", {"obj": GraphQLField(obj_type)})
        )
        document = parse("{ obj { echo } }")
        executor = Executor.build(schema, document, {"obj": {}})
        assert isinstance(executor, Executor)
        result = executor.execute_operation()
        assert is_awaitable(result)
        assert await result == ({"obj": {"echo": "hello"}}, None)


def describe_execute_fields_that_are_selected_many_times():
    repeated = " ".join(["field"] * 50)

    def _check(errors: Any) -> None:
        assert len(errors) == 3
        for error in errors:
            assert len(error.nodes) == len(error.locations) == 10
            assert [node.name.value for node in error.nodes] == ["field"] * 10
            columns = [location.column for location in error.locations]
            assert columns == [columns[0] + 6 * i for i in range(10)]

    def _fail(_info: GraphQLResolveInfo) -> Any:
        raise RuntimeError("failed")

    def _fail_with_nodes(info: GraphQLResolveInfo) -> Any:
        assert len(info.field_nodes) == 50
        raise GraphQLError("failed", info.field_nodes)

    async def _fail_later(_info: GraphQLResolveInfo) -> Any:
        raise RuntimeError("failed later")

    def _failing_list() -> Any:
        yield None
        raise RuntimeError("list failed")

    async def _failing_async_list() -> Any:
        yield None
        raise RuntimeError("async list failed")

    @pytest.mark.parametrize(
        ("type_", "value"),
        [
            ("Int", _fail),
            ("Int", _fail_with_nodes),
            ("Int", _fail_later),
            ("Int", "invalid"),
            ("Int!", None),
            ("[Int!]", [None]),
            ("[Int]", 1),
            ("[Int]", lambda _info: _failing_list()),
            ("[Int]", lambda _info: _failing_async_list()),
            ("Named", {}),
            ("Named", {"__typename": "Missing"}),
            ("Named", {"__typename": 1}),
            ("Named", {"__typename": "Named"}),
            ("Named", {"__typename": "Query"}),
        ],
    )
    async def limits_the_number_of_nodes_in_errors(type_, value):
        schema = build_schema(
            f"""
            interface Named {{ name: String }}
            type Item {{ field: {type_} }}
            type Query {{ items: [Item] }}
            """
        )
        selection = " { name }" if type_ == "Named" else ""
        source = f"{{ items {{ {repeated.replace('field', 'field' + selection)} }} }}"
        result = execute(schema, parse(source), {"items": [{"field": value}] * 3})
        if is_awaitable(result):
            result = await result
        assert isinstance(result, ExecutionResult)
        if selection:
            assert result.errors
            assert [len(error.nodes or []) for error in result.errors] == [10] * 3
        else:
            _check(result.errors)

    @pytest.mark.parametrize("is_async", [False, True])
    async def limits_the_number_of_nodes_in_errors_of_type_checks(is_async):
        async def is_type_of_async(_value: Any, _info: GraphQLResolveInfo) -> bool:
            return False

        item_type = GraphQLObjectType(
            "Item",
            {"x": GraphQLField(GraphQLInt)},
            is_type_of=is_type_of_async if is_async else lambda _value, _info: False,
        )
        schema = GraphQLSchema(
            GraphQLObjectType("Query", {"field": GraphQLField(item_type)})
        )
        document = parse("{" + "field { x } " * 50 + "}")
        result = execute(schema, document, {"field": {}})
        if is_awaitable(result):
            result = await result
        assert isinstance(result, ExecutionResult)
        assert result.errors
        assert [len(error.nodes or []) for error in result.errors] == [10]
        assert "Expected value of type 'Item'" in result.errors[0].message

    @pytest.mark.parametrize("with_path", [False, True])
    def limits_the_locations_of_errors_that_a_resolver_creates(with_path):
        raised: list[GraphQLError] = []

        def fail(info: GraphQLResolveInfo) -> Any:
            path = info.path.as_list() if with_path else None
            error = GraphQLError("failed", info.field_nodes, path=path)
            raised.append(error)
            raise error

        schema = build_schema("type Item { field: Int } type Query { items: [Item] }")
        source = f"{{ items {{ {'field ' * 150} }} }}"
        result = execute_sync(schema, parse(source), {"items": [{"field": fail}] * 3})

        assert result.errors
        assert [error.path for error in result.errors] == [
            ["items", index, "field"] for index in range(3)
        ]
        # An error that already has a path is not changed.
        limit = 100 if with_path else 10
        for error, original_error in zip(result.errors, raised, strict=True):
            assert (error is original_error) is with_path
            assert len(error.locations or []) == len(error.positions or []) == limit
            assert len(original_error.locations or []) == 100
            assert len(original_error.nodes or []) == 150

    async def limits_the_number_of_nodes_in_errors_of_subscriptions():
        schema = build_schema(
            "type Query { field: Int } type Subscription { field: Int }"
        )
        document = parse(f"subscription {{ {repeated} }}")
        unknown = parse(f"subscription {{ {repeated.replace('field', 'other')} }}")
        for doc, resolver in (
            (document, _fail),
            (document, _fail_later),
            (unknown, _fail),
        ):
            executor = Executor.build(schema, doc, {"field": resolver})
            assert isinstance(executor, Executor)
            stream: Any = create_source_event_stream(executor)
            if is_awaitable(stream):
                stream = await stream
            assert [len(error.nodes) for error in stream.errors] == [10]

    async def limits_the_number_of_nodes_in_errors_of_streams():
        schema = build_schema("type Query { field: [Int] }")
        schema = GraphQLSchema(
            schema.query_type, directives=[*schema.directives, GraphQLStreamDirective]
        )
        streamed = " ".join(["field @stream(initialCount: 1)"] * 50)
        for value in (_failing_list, _failing_async_list):
            result = experimental_execute_incrementally(
                schema,
                parse(f"{{ {streamed} }}"),
                {"field": lambda _info, value=value: value()},
            )
            if is_awaitable(result):
                result = await result
            assert isinstance(result, ExperimentalIncrementalExecutionResults)
            errors = [
                error
                async for payload in result.subsequent_results
                for completed in payload.completed or []
                for error in completed.errors or []
            ]
            assert [len(error.nodes or []) for error in errors] == [10]

    def collects_subfields_only_once_if_this_fails(monkeypatch):
        module = import_module("graphql.execution.executor")
        collect_subfields = module.collect_subfields
        calls: list[tuple] = []

        def recording_collect_subfields(*args):
            calls.append(args)
            return collect_subfields(*args)

        monkeypatch.setattr(module, "collect_subfields", recording_collect_subfields)

        def coerce(_value: Any) -> Any:
            raise GraphQLError("bad scalar", extensions={"code": "BAD"})

        scalar = GraphQLScalarType("Scalar", coerce_input_value=coerce)
        base = build_schema(
            """
            scalar Scalar
            type Item { x(arg: Scalar): Int }
            type Query { items: [Item] }
            """
        )
        base.type_map["Scalar"].coerce_input_literal = scalar.parse_literal  # type: ignore
        null_message = (
            "Argument 'if' has invalid value: Expected variable '$v'"
            " provided to non-null type 'Boolean!' not to be None."
        )
        for source, message, extensions in (
            (
                """
                query ($v: Boolean = true) { items { x @include(if: $v) } }
                """,
                null_message,
                None,
            ),
            (
                """
                { items { ...F(arg: 1) } }
                fragment F($arg: Scalar) on Item { x(arg: $arg) }
                """,
                "Variable '$arg' defined by fragment 'F' has invalid value: bad scalar",
                {"code": "BAD"},
            ),
        ):
            calls.clear()
            result = execute_sync(
                base,
                parse(source, experimental_fragment_arguments=True),
                {"items": [{}] * 3},
                variable_values={"v": None},
            )
            assert result.data == {"items": [None] * 3}
            assert result.errors
            for index, error in enumerate(result.errors):
                assert error.message == message
                assert error.path == ["items", index]
                assert error.extensions == (extensions or {})
                assert error.locations == result.errors[0].locations
            assert len({id(error.original_error) for error in result.errors}) == 3
            assert len(calls) == 1

    def passes_all_nodes_to_the_resolvers():
        infos: list[GraphQLResolveInfo] = []

        def resolve(info: GraphQLResolveInfo) -> int:
            infos.append(info)
            return 1

        schema = build_schema(
            "type Item { field: Int, other: Int } type Query { items: [Item] }"
        )
        result = execute_sync(
            schema,
            parse(f"{{ items {{ {repeated} other }} }}"),
            {"items": [{"field": resolve, "other": resolve}] * 3},
        )
        assert result == ({"items": [{"field": 1, "other": 1}] * 3}, None)
        assert [len(info.field_nodes) for info in infos] == [50, 1] * 3
        # The nodes are not collected again for every item.
        assert infos[0].field_nodes is infos[2].field_nodes is infos[4].field_nodes
        assert all(
            node.name.value == info.field_name
            for info in infos
            for node in info.field_nodes
        )


def describe_execute_with_custom_result_maps():
    schema = build_schema(
        """
        type Item { name: String, item: Item }
        type Query { items: [Item], item: Item }
        type Mutation { item: Item }
        type Subscription { item: Item }
        """
    )
    incremental_schema = GraphQLSchema(
        schema.query_type,
        directives=[
            *schema.directives,
            GraphQLDeferDirective,
            GraphQLStreamDirective,
        ],
    )
    inner = {"name": "inner"}
    root_value = {"item": {"name": "outer", "item": inner}, "items": [inner, inner]}
    source = "{ items { name } item { name item { name } } }"

    def _check(data: Any, count: int) -> None:
        maps = all_maps(data)
        assert len(maps) == count
        assert all(type(map_) is ResultMap for map_ in maps)

    async def are_used_on_all_levels_by_all_entry_points():
        document = parse(source)
        kwargs: Any = {"create_result_map": ResultMap}
        executor = Executor.build(schema, document, root_value, **kwargs)
        assert isinstance(executor, Executor)
        for result in (
            execute(schema, document, root_value, **kwargs),
            execute_sync(schema, document, root_value, **kwargs),
            experimental_execute_incrementally(schema, document, root_value, **kwargs),
            executor.execute_operation(),
            graphql_sync(schema, source, root_value, **kwargs),
            await graphql(schema, source, root_value, **kwargs),
        ):
            assert isinstance(result, ExecutionResult)
            assert result.errors is None
            _check(result.data, 5)
        for result in (
            execute_sync(schema, document, root_value),
            graphql_sync(schema, source, root_value),
        ):
            assert all(type(map_) is dict for map_ in all_maps(result.data))

    def are_used_for_mutations():
        result = execute_sync(
            schema,
            parse("mutation { item { name } }"),
            root_value,
            create_result_map=ResultMap,
        )
        assert result == ({"item": {"name": "outer"}}, None)
        _check(result.data, 2)

    async def are_used_for_subscriptions():
        async def events(_info):
            yield {"item": inner}
            yield {"item": {"item": inner}}

        responses: Any = subscribe(
            schema,
            parse("subscription { item { name item { name } } }"),
            {"item": events},
            create_result_map=ResultMap,
        )
        results = [result async for result in responses]
        assert [len(all_maps(result.data)) for result in results] == [2, 3]
        for result, count in zip(results, (2, 3), strict=True):
            _check(result.data, count)

    async def are_used_for_incremental_results():
        result: Any = experimental_execute_incrementally(
            incremental_schema,
            parse(
                """
                {
                  items @stream(initialCount: 1) { name }
                  ... @defer { item { name item { name } } }
                }
                """
            ),
            root_value,
            create_result_map=ResultMap,
        )
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        _check(result.initial_result.data, 2)
        incremental: list[Any] = [
            entry
            async for payload in result.subsequent_results
            for entry in payload.incremental or []
        ]
        data = [getattr(entry, "data", None) for entry in incremental]
        items = [getattr(entry, "items", None) for entry in incremental]
        _check([data, items], 4)

    def are_only_passed_to_custom_classes_and_functions_when_set():
        class CustomExecutor(IncrementalExecutor):
            def __init__(self, *args: Any, hide_suggestions, abort_signal, hooks):
                super().__init__(
                    *args,
                    hide_suggestions=hide_suggestions,
                    abort_signal=abort_signal,
                    hooks=hooks,
                )

        document = parse("{ item { name } }")
        expected = ({"item": {"name": "outer"}}, None)
        result = execute_sync(
            schema, document, root_value, executor_class=CustomExecutor
        )
        assert result == expected

        options: list[dict[str, Any]] = []

        def custom_execute(*args: Any, **kwargs: Any) -> Any:
            options.append(kwargs)
            return execute(*args, **kwargs)

        harness = default_harness._replace(execute=custom_execute)
        kwargs: Any = {"harness": harness}
        assert (
            graphql_sync(schema, "{ item { name } }", root_value, **kwargs) == expected
        )
        kwargs["create_result_map"] = ResultMap
        result = graphql_sync(schema, "{ item { name } }", root_value, **kwargs)
        assert result == expected
        _check(result.data, 2)
        assert "create_result_map" not in options[0]
        assert options[1]["create_result_map"] is ResultMap


def describe_execute_suggestion_budget():
    schema = build_schema(
        """
        enum Color { RED }
        type Query { nested: Query, color(value: Color): Color }
        type Subscription { nested(value: Color): Query }
        """
    )
    message = (
        "Argument 'value' has invalid value:"
        " Value 'REDD' does not exist in 'Color' enum."
    )
    fragment_message = (
        "Variable '$value' defined by fragment 'F' has invalid value:"
        " Value 'REDD' does not exist in 'Color' enum."
    )
    hint = " Did you mean the enum value 'RED'?"

    def _build_executor(
        document: str,
        root_value: Any = None,
        cls: type[Executor] = Executor,
        exhausted: bool = False,
        **kwargs: Any,
    ) -> Executor:
        executor = cls.build(
            schema,
            parse(document, experimental_fragment_arguments=True),
            root_value,
            **kwargs,
        )
        assert isinstance(executor, Executor)
        if exhausted:
            executor._shared_state.suggestion_budget = SuggestionBudget(0)  # noqa: SLF001
        return executor

    def _get_messages(result: Any) -> list[str]:
        assert isinstance(result, ExecutionResult)
        return [error.message for error in result.errors or []]

    def honors_hide_suggestions_for_root_fragment_arguments():
        executor = _build_executor(
            """
            { ...F(value: REDD) }
            fragment F($value: Color) on Query { color(value: $value) }
            """,
            hide_suggestions=True,
        )

        assert _get_messages(executor.execute_operation()) == [fragment_message]

    def shares_the_budget_with_incremental_child_executors():
        parent = _build_executor("{ color(value: REDD) }", cls=IncrementalExecutor)
        assert isinstance(parent, IncrementalExecutor)
        child = parent.create_sub_executor()
        assert _get_messages(child.execute_operation()) == [message + hint]

        parent._shared_state.suggestion_budget.spend(DEFAULT_SUGGESTION_BUDGET // 2)  # noqa: SLF001
        with pytest.raises(Exception, match="Suggestion budget exceeded"):
            parent._shared_state.suggestion_budget.spend(  # noqa: SLF001
                DEFAULT_SUGGESTION_BUDGET // 2
            )
        child = parent.create_sub_executor()
        assert _get_messages(child.execute_operation()) == [message]

    def uses_the_execution_budget_for_fragment_arguments_when_collecting_subfields():
        document = """
            query { nested { ...F(value: REDD) } }
            fragment F($value: Color) on Query { color(value: $value) }
            """
        executor = _build_executor(document, {"nested": {}})
        assert _get_messages(executor.execute_operation()) == [fragment_message + hint]
        executor = _build_executor(document, {"nested": {}}, exhausted=True)
        assert _get_messages(executor.execute_operation()) == [fragment_message]

    async def gives_overlapping_executions_separate_budgets():
        async def nested(_info: GraphQLResolveInfo) -> dict:
            return {}

        document = "{ nested { color(value: REDD) } }"
        first = _build_executor(document, {"nested": nested}, exhausted=True)
        second = _build_executor(document, {"nested": nested})

        results = await asyncio.gather(
            first.execute_operation(),  # type: ignore[arg-type]
            second.execute_operation(),  # type: ignore[arg-type]
        )
        assert [_get_messages(result) for result in results] == [
            [message],
            [message + hint],
        ]

    def gives_every_subscription_event_its_own_budget():
        executor = _build_executor(
            "subscription { nested { color(value: REDD) } }", exhausted=True
        )

        first = executor.build_per_event_executor({"nested": {}})
        assert _get_messages(first.execute_operation()) == [message + hint]
        first = executor.build_per_event_executor({"nested": {}})
        first._shared_state.suggestion_budget = SuggestionBudget(0)  # noqa: SLF001
        assert _get_messages(first.execute_operation()) == [message]
        second = first.build_per_event_executor({"nested": {}})
        assert _get_messages(second.execute_operation()) == [message + hint]

    def uses_the_execution_budget_when_creating_a_source_event_stream():
        document = "subscription { nested(value: REDD) { color } }"
        executor = _build_executor(document)
        assert _get_messages(create_source_event_stream(executor)) == [message + hint]
        executor = _build_executor(document, exhausted=True)
        assert _get_messages(create_source_event_stream(executor)) == [message]
