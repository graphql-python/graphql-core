from asyncio import get_running_loop, sleep

import pytest

from graphql import default_harness, execute, graphql, graphql_sync
from graphql.error import GraphQLError
from graphql.language import Source
from graphql.type import (
    GraphQLField,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
)
from graphql.validation import ValidationRule

from .fixtures import cleanup, no_leftovers

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.filterwarnings("ignore:coroutine .* was never awaited:RuntimeWarning"),
]


NOT_SYNCHRONOUS = r"^GraphQL execution failed to complete synchronously\.$"


def must_not_be_called(*_args, **_kwargs):
    raise AssertionError("must not be called")  # pragma: no cover


def _resolve_context_echo(_source, info):
    return str(info.context)  # pragma: no cover


def _resolve_root_value(root_value, _info):
    return root_value


async def _resolve_root_value_async(root_value, _info):
    return root_value


schema = GraphQLSchema(
    query=GraphQLObjectType(
        "Query",
        {
            "a": GraphQLField(GraphQLString, resolve=lambda *_args: "A"),
            "b": GraphQLField(GraphQLString, resolve=lambda *_args: "B"),
            "contextEcho": GraphQLField(GraphQLString, resolve=_resolve_context_echo),
            "syncField": GraphQLField(GraphQLString, resolve=_resolve_root_value),
            "asyncField": GraphQLField(
                GraphQLString, resolve=_resolve_root_value_async
            ),
        },
    )
)


def describe_graphql():
    async def passes_source_through_to_parse():
        source = Source("{", "custom-query.graphql")

        result = await graphql(schema, source)

        assert result.errors
        assert result.errors[0].source is not None
        assert result.errors[0].source.name == "custom-query.graphql"

    async def passes_rules_through_to_validate():
        class CustomRule(ValidationRule):
            def enter_field(self, node, *_args):
                self.context.report_error(GraphQLError("custom rule error", node))

        result = await graphql(schema, "{ a }", rules=[CustomRule])

        assert result.errors
        assert result.errors[0].message == "custom rule error"

    async def passes_parse_options_through_to_parse():
        class CustomRule(ValidationRule):
            def enter_operation_definition(self, node, *_args):
                message = "no location" if node.loc is None else "has location"
                self.context.report_error(GraphQLError(message, node))

        result = await graphql(schema, "{ a }", no_location=True, rules=[CustomRule])

        assert result.errors
        assert result.errors[0].message == "no location"

    async def passes_token_limits_through_to_parse():
        for result in (
            await graphql(schema, "{ a }", max_tokens=2),
            await graphql(schema, "{ a }", max_lexical_tokens=2),
        ):
            assert result.errors
            assert result.errors[0].message == (
                "Syntax Error: Document contains more than 2 tokens. Parsing aborted."
            )
            assert result.data is None

    async def passes_comment_limit_through_to_parse():
        result = await graphql(schema, "# comment\n{ a }", max_comments=0)

        assert result.errors
        assert result.errors[0].message == (
            "Syntax Error: Document contains more than 0 comments. Parsing aborted."
        )
        assert result.data is None

    async def passes_source_length_limit_through_to_parse():
        result = await graphql(schema, "{ a }", max_source_length=4)

        assert result.errors
        assert result.errors[0].message == (
            "Syntax Error: Source contains more than 4 code points. Parsing aborted."
        )
        assert result.data is None

    async def passes_validation_options_through_to_validate():
        result = await graphql(schema, "{ contextEho }", hide_suggestions=True)

        assert result.errors
        assert (
            result.errors[0].message
            == "Cannot query field 'contextEho' on type 'Query'."
        )

    async def passes_fragment_reuse_limit_through_to_validate():
        source = "{ ...A ...A } fragment A on Query { a }"
        result = await graphql(schema, source, max_fragment_reuse_work=0)

        assert result.data is None
        assert result.errors
        assert result.errors[0].message == "Maximum fragment reuse exceeded"

        result = graphql_sync(schema, source, max_fragment_reuse_work=1)

        assert result.errors is None

    async def passes_execution_args_through_to_execute():
        result = await graphql(
            schema,
            """
            query First {
              a
            }

            query Second {
              b
            }
            """,
            operation_name="Second",
        )

        assert result == ({"b": "B"}, None)

    async def returns_schema_validation_errors():
        bad_schema = GraphQLSchema()
        result = await graphql(bad_schema, "{ __typename }")

        assert result.errors
        assert result.errors[0].message == "Query root type must be provided."

    async def works_when_a_custom_harness_is_provided():
        def custom_execute(schema, document, root_value=None, *args, **kwargs):
            return execute(schema, document, f"**{root_value}**", *args, **kwargs)

        result = await graphql(
            schema,
            "{ syncField }",
            root_value="rootValue",
            harness=default_harness._replace(execute=custom_execute),
        )

        assert result == ({"syncField": "**rootValue**"}, None)

    async def works_with_a_custom_parse_function_with_a_fixed_parameter_list():
        def custom_parse(
            source,
            no_location=False,
            max_tokens=None,
            experimental_fragment_arguments=False,
        ):
            return default_harness.parse(
                source,
                no_location=no_location,
                max_tokens=max_tokens,
                experimental_fragment_arguments=experimental_fragment_arguments,
            )

        result = graphql_sync(
            schema, "{ a }", harness=default_harness._replace(parse=custom_parse)
        )

        assert result == ({"a": "A"}, None)

    async def returns_parse_errors_thrown_synchronously_by_a_custom_harness():
        parse_error = GraphQLError("sync parse error")

        def custom_parse(*_args, **_kwargs):
            raise parse_error

        result = await graphql(
            schema,
            "{ syncField }",
            harness=default_harness._replace(parse=custom_parse),
        )

        assert result == (None, [parse_error])

    async def works_with_asynchronous_parse_from_a_custom_harness():
        async def custom_parse(source, **options):
            return default_harness.parse(source, **options)

        result = await graphql(
            schema,
            "{ syncField }",
            root_value="rootValue",
            harness=default_harness._replace(parse=custom_parse),
        )

        assert result == ({"syncField": "rootValue"}, None)

    async def handles_errors_from_an_asynchronous_parse_from_a_custom_harness():
        parse_error = GraphQLError("async parse error")

        async def custom_parse(*_args, **_kwargs):
            raise parse_error

        result = await graphql(
            schema,
            "{ syncField }",
            harness=default_harness._replace(parse=custom_parse),
        )

        assert result == (None, [parse_error])

    async def works_with_a_custom_harness_that_does_not_know_the_reuse_limit():
        def custom_validate(
            schema, document, rules=None, max_errors=None, hide_suggestions=False
        ):
            return default_harness.validate(
                schema, document, rules, max_errors, hide_suggestions
            )

        result = await graphql(
            schema,
            "{ a }",
            harness=default_harness._replace(validate=custom_validate),
        )

        assert result.errors is None

    async def works_with_asynchronous_validation_from_a_custom_harness():
        async def custom_validate(schema, document, *args, **kwargs):
            return default_harness.validate(schema, document, *args, **kwargs)

        result = await graphql(
            schema,
            "{ syncField }",
            root_value="rootValue",
            harness=default_harness._replace(validate=custom_validate),
        )

        assert result == ({"syncField": "rootValue"}, None)

    async def returns_validation_errors_from_synchronous_validation():
        validation_error = GraphQLError("async validation error")

        def custom_validate(*_args, **_kwargs):
            return [validation_error]

        result = await graphql(
            schema,
            "{ syncField }",
            harness=default_harness._replace(validate=custom_validate),
        )

        assert result == (None, [validation_error])

    async def returns_validation_errors_from_asynchronous_validation():
        validation_error = GraphQLError("async validation error")

        async def custom_validate(*_args, **_kwargs):
            return [validation_error]

        result = await graphql(
            schema,
            "{ syncField }",
            harness=default_harness._replace(validate=custom_validate),
        )

        assert result == (None, [validation_error])

    async def propagates_an_exception_from_a_custom_validator():
        error = RuntimeError("validation failed")

        async def custom_validate(*_args, **_kwargs):
            raise error

        with pytest.raises(RuntimeError) as exc_info:
            await graphql(
                schema,
                "{ a }",
                harness=default_harness._replace(validate=custom_validate),
            )
        assert exc_info.value is error

    async def works_with_asynchronous_parse_and_asynchronous_execution():
        # Unlike JS promises, Python coroutines do not auto-flatten, so the
        # asynchronous parse path must await the asynchronous execution result.
        async def custom_parse(source, **options):
            return default_harness.parse(source, **options)

        result = await graphql(
            schema,
            "{ asyncField }",
            root_value="rootValue",
            harness=default_harness._replace(parse=custom_parse),
        )

        assert result == ({"asyncField": "rootValue"}, None)

    async def works_with_asynchronous_validation_and_asynchronous_execution():
        async def custom_validate(schema, document, *args, **kwargs):
            return default_harness.validate(schema, document, *args, **kwargs)

        result = await graphql(
            schema,
            "{ asyncField }",
            root_value="rootValue",
            harness=default_harness._replace(validate=custom_validate),
        )

        assert result == ({"asyncField": "rootValue"}, None)


def describe_too_deeply_nested_documents():
    depth = 100_000
    message = "Syntax Error: Document is nested too deeply. Parsing aborted."

    documents = {
        "nested fields": "{a" * depth + "}" * depth,
        "inline fragments": "{" + "...{" * depth + "a" + "}" * depth + "}",
        "object literal": "{f(a:" + "{a:" * depth + "1" + "}" * depth + ")}",
        "list literal": "{f(a:" + "[" * depth + "]" * depth + ")}",
        "list type": "query($a:" + "[" * depth + "A" + "]" * depth + "){f}",
    }

    def _assert_parse_error(result):
        assert result.data is None
        assert result.errors
        assert len(result.errors) == 1
        error = result.errors[0]
        assert error.message == message
        assert error.locations
        assert error.__context__ is None
        assert error.__cause__ is None

    @pytest.mark.parametrize("shape", documents)
    @pytest.mark.usefixtures("without_nesting_limit")
    def graphql_sync_returns_a_parse_error(shape):
        _assert_parse_error(graphql_sync(schema, documents[shape]))

    @pytest.mark.parametrize("shape", documents)
    @pytest.mark.usefixtures("without_nesting_limit")
    async def graphql_returns_a_parse_error(shape):
        _assert_parse_error(await graphql(schema, documents[shape]))

    def _fragment_chain():
        # Far beyond the recursion limit on all interpreters.
        count = 10_000
        chain = " ".join(
            f"fragment F{i} on Query {{ a ...F{i + 1} }}" for i in range(count)
        )
        return f"{{ a ...F0 }} {chain} fragment F{count} on Query {{ a }}"

    def _assert_validation_aborted(result):
        assert result.data is None
        assert result.errors
        assert len(result.errors) == 1
        error = result.errors[0]
        assert error.message == "Validation aborted."
        assert error.locations is None
        assert error.__traceback__ is None
        assert error.__context__ is None

    @pytest.mark.usefixtures("without_nesting_limit")
    def graphql_sync_aborts_validation_of_a_fragment_chain():
        _assert_validation_aborted(graphql_sync(schema, _fragment_chain()))

    @pytest.mark.usefixtures("without_nesting_limit")
    async def graphql_aborts_validation_of_a_fragment_chain():
        _assert_validation_aborted(await graphql(schema, _fragment_chain()))


def describe_graphql_sync():
    def returns_result_for_synchronous_execution():
        result = graphql_sync(schema, "{ syncField }", root_value="rootValue")

        assert result == ({"syncField": "rootValue"}, None)

    async def stops_before_validation_when_the_parser_returns_an_awaitable():
        async def custom_parse(source, **options):  # pragma: no cover
            return default_harness.parse(source, **options)

        harness = default_harness._replace(
            parse=custom_parse,
            validate=must_not_be_called,
            execute=must_not_be_called,
        )
        with no_leftovers():
            with pytest.raises(RuntimeError, match=NOT_SYNCHRONOUS):
                graphql_sync(schema, "{ syncField }", harness=harness)
            await sleep(0)

    async def stops_before_execution_when_validation_returns_an_awaitable():
        async def custom_validate(*_args, **_kwargs):  # pragma: no cover
            return []

        harness = default_harness._replace(
            validate=custom_validate, execute=must_not_be_called
        )
        with no_leftovers():
            with pytest.raises(RuntimeError, match=NOT_SYNCHRONOUS):
                graphql_sync(schema, "{ syncField }", harness=harness)
            await sleep(0)

    def observes_an_asynchronous_custom_executor_result():
        async def custom_execute(*_args, **_kwargs):  # pragma: no cover
            raise RuntimeError("execution failed")

        harness = default_harness._replace(execute=custom_execute)
        with no_leftovers(), pytest.raises(RuntimeError, match=NOT_SYNCHRONOUS):
            graphql_sync(schema, "{ syncField }", harness=harness)

    async def observes_failed_futures_returned_by_a_custom_harness():
        def fail(*_args, **_kwargs):
            future = get_running_loop().create_future()
            future.set_exception(RuntimeError("stage failed"))
            return future

        with no_leftovers():
            for stage in ("parse", "validate", "execute"):
                harness = default_harness._replace(**{stage: fail})
                with pytest.raises(RuntimeError, match=NOT_SYNCHRONOUS):
                    graphql_sync(schema, "{ syncField }", harness=harness)
            await sleep(0)

    def stops_when_a_custom_harness_returns_a_custom_awaitable():
        class CustomAwaitable:
            def __await__(self):  # pragma: no cover
                raise AssertionError("must not be awaited")
                yield

        harness = default_harness._replace(parse=lambda *_a, **_k: CustomAwaitable())
        with pytest.raises(RuntimeError, match=NOT_SYNCHRONOUS):
            graphql_sync(schema, "{ syncField }", harness=harness)

    async def throws_for_asynchronous_execution():
        # Unlike graphql-js, graphql_sync only detects asynchronous execution when
        # check_sync is set; without it, the coroutine is treated as a plain value.
        with pytest.raises(RuntimeError) as exc_info:
            graphql_sync(
                schema, "{ asyncField }", root_value="rootValue", check_sync=True
            )
        assert (
            str(exc_info.value) == "GraphQL execution failed to complete synchronously."
        )
        del exc_info
        await sleep(0)  # let the loop process the cancelled execution task
        cleanup()
