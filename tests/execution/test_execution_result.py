from copy import copy
from typing import Any

import pytest

from graphql.error import GraphQLError
from graphql.execution import (
    ExecutionResult,
    execute,
    execute_sync,
    experimental_execute_incrementally,
    subscribe,
)
from graphql.graphql import graphql, graphql_sync
from graphql.language import parse
from graphql.type import GraphQLSchema
from graphql.utilities import build_schema

pytestmark = pytest.mark.anyio


def describe_execution_result():
    data = {"foo": "Some data"}
    error = GraphQLError("Some error")
    errors = [error]
    extensions = {"bar": "Some extension"}

    def initializes_properly():
        res = ExecutionResult(data, errors)
        assert res.data is data
        assert res.errors is errors
        assert res.extensions is None
        res = ExecutionResult(data, errors, extensions)
        assert res.data is data
        assert res.errors is errors
        assert res.extensions is extensions

    def prints_a_representation():
        assert repr(ExecutionResult(data, errors)) == (
            "ExecutionResult(data={'foo': 'Some data'},"
            " errors=[GraphQLError('Some error')])"
        )
        assert repr(ExecutionResult(data, errors, extensions)) == (
            "ExecutionResult(data={'foo': 'Some data'},"
            " errors=[GraphQLError('Some error')],"
            " extensions={'bar': 'Some extension'})"
        )

    def formats_properly():
        res = ExecutionResult(data, None)
        assert res.formatted == {"data": data}
        res = ExecutionResult(data, errors)
        assert res.formatted == {
            "data": data,
            "errors": [{"message": "Some error"}],
        }
        res = ExecutionResult(data, None, extensions)
        assert res.formatted == {
            "data": data,
            "extensions": extensions,
        }
        res = ExecutionResult(data, errors, extensions)
        assert res.formatted == {
            "data": data,
            "errors": [{"message": "Some error"}],
            "extensions": extensions,
        }

    def compares_to_dict():
        res = ExecutionResult(data, errors)
        assert res == {"data": data, "errors": errors}
        assert res == {"data": data, "errors": errors, "extensions": None}
        assert res == {"data": data, "errors": errors, "extensions": {}}
        assert res != {"errors": errors}
        assert res != {"data": data}
        assert res != {"data": data, "errors": errors, "extensions": extensions}
        res = ExecutionResult(data, errors, extensions)
        assert res == {"data": data, "errors": errors, "extensions": extensions}
        assert res != {"errors": errors, "extensions": extensions}
        assert res != {"data": data, "extensions": extensions}
        assert res != {"data": data, "errors": errors}

    def compares_to_tuple():
        res = ExecutionResult(data, errors)
        assert res == (data, errors)
        assert res == (data, errors, None)
        assert res != (data, None)
        assert res != (None, errors)
        assert res != (data, errors, extensions)
        res = ExecutionResult(data, errors, extensions)
        assert res == (data, errors)
        assert res == (data, errors, extensions)
        assert res != (data, None)
        assert res != (None, errors)
        assert res != (data, errors, None)

    def does_not_compare_to_list():
        res = ExecutionResult(data, errors)
        assert res != [data, errors]
        res = ExecutionResult(data, errors, extensions)
        assert res != [data, errors, extensions]

    def compares_to_another_execution_result():
        res1 = ExecutionResult(data, errors)
        res2 = ExecutionResult(data, errors)
        assert res1 == res2
        res2 = ExecutionResult({"foo": "other data"}, errors)
        assert res1 != res2
        res2 = ExecutionResult(data, [GraphQLError("Another error")])
        assert res1 != res2
        res2 = ExecutionResult(data, errors, extensions)
        assert res1 != res2
        res1 = ExecutionResult(data, errors, extensions)
        res2 = ExecutionResult(data, errors, extensions)
        assert res1 == res2
        res2 = ExecutionResult({"foo": "other data"}, errors, extensions)
        assert res1 != res2
        res2 = ExecutionResult(data, [GraphQLError("Another error")], extensions)
        assert res1 != res2
        res2 = ExecutionResult(data, errors, {"bar": "Another extension"})
        assert res1 != res2

    def unpacks_as_two_tuple():
        res = ExecutionResult(data, errors)
        res_data, res_errors = res
        assert res_data == data
        assert res_errors == errors
        res = ExecutionResult(data, errors, extensions)
        with pytest.raises(ValueError, match="not enough values to unpack"):
            _res_data, _res_errors, _res_extensions = res


def describe_formatted_result_without_data():
    schema = build_schema(
        """
        type Query {
          field(arg: Int): String
          required: String!
        }

        type Subscription {
          field(arg: Int): String
        }
        """
    )
    message = (
        "Variable '$v' has invalid value: Int cannot represent non-integer value: 'bad'"
    )
    source = "query ($v: Int) { field(arg: $v) }"
    variables = {"v": "bad"}

    def _check(result: Any, error_message: str) -> None:
        assert isinstance(result, ExecutionResult)
        assert result.data is None
        assert result.errors
        assert [error.message for error in result.errors] == [error_message]
        assert result.formatted == {"errors": [result.errors[0].formatted]}
        assert result == ExecutionResult(None, result.errors)
        assert copy(result).formatted == result.formatted
        result.extensions = {"foo": "bar"}
        assert result.formatted == {
            "errors": [result.errors[0].formatted],
            "extensions": {"foo": "bar"},
        }

    async def omits_data_for_invalid_variable_values():
        document = parse(source)
        for function in (execute, execute_sync, experimental_execute_incrementally):
            _check(function(schema, document, variable_values=variables), message)
        _check(graphql_sync(schema, source, variable_values=variables), message)
        _check(await graphql(schema, source, variable_values=variables), message)
        document = parse("subscription ($v: Int) { field(arg: $v) }")
        _check(subscribe(schema, document, variable_values=variables), message)

    async def omits_data_for_other_request_errors():
        for invalid_schema, invalid_source, error_message in (
            (GraphQLSchema(), "{ field }", "Query root type must be provided."),
            (schema, "{", "Syntax Error: Expected Name, found <EOF>."),
            (schema, "{ foo }", "Cannot query field 'foo' on type 'Query'."),
        ):
            _check(graphql_sync(invalid_schema, invalid_source), error_message)
            _check(await graphql(invalid_schema, invalid_source), error_message)
        _check(
            execute(schema, parse("fragment F on Query { field }")),
            "Must provide an operation.",
        )

    def omits_data_if_the_source_event_stream_cannot_be_created():
        def fail(_root: Any, _info: Any) -> Any:
            raise RuntimeError("Oops")

        document = parse("subscription { field }")
        _check(subscribe(schema, document, subscribe_field_resolver=fail), "Oops")

    def keeps_data_if_a_field_error_makes_the_whole_result_null():
        result = graphql_sync(schema, "{ required }")
        assert result.errors
        assert result.formatted == {
            "data": None,
            "errors": [result.errors[0].formatted],
        }

    def keeps_data_in_results_created_by_applications():
        error = GraphQLError("Some error")
        assert ExecutionResult(None, [error]).formatted == {
            "data": None,
            "errors": [{"message": "Some error"}],
        }

    def keeps_data_in_subclasses_that_do_not_call_the_constructor():
        class CustomResult(ExecutionResult):
            def __init__(self) -> None:
                self.data = self.errors = self.extensions = None

        assert CustomResult().formatted == {"data": None}
