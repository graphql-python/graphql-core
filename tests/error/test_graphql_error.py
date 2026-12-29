from collections import deque
from typing import cast, Any, List, Union

from pytest import mark, raises

from graphql.error import GraphQLError
from graphql.language import (
    parse,
    Node,
    OperationDefinitionNode,
    ObjectTypeDefinitionNode,
    Source,
    SourceLocation,
)

from ..utils import dedent

source = Source(dedent("""
        {
          field
        }
        """))

ast = parse(source)
operation_node = ast.definitions[0]
operation_node = cast(OperationDefinitionNode, operation_node)
assert operation_node and operation_node.kind == "operation_definition"
field_node = operation_node.selection_set.selections[0]
assert field_node


def assert_raised_with_new_traceback(error: GraphQLError, handled_error: Exception):
    # In Python, an error gets its traceback when it is raised, and an error that
    # is being handled at this time becomes its context, not part of its traceback.
    with raises(GraphQLError) as exc_info:
        raise error
    assert exc_info.value is error
    assert error.__traceback__ is not None
    assert error.__traceback__ is not handled_error.__traceback__
    assert error.__traceback__.tb_next is None
    assert error.__context__ is handled_error


def describe_graphql_error():
    def is_a_class_and_is_a_subclass_of_exception():
        assert type(GraphQLError) is type
        assert issubclass(GraphQLError, Exception)
        assert isinstance(GraphQLError("str"), Exception)
        assert isinstance(GraphQLError("str"), GraphQLError)

    def has_a_name_message_extensions_and_stack_trace():
        e = GraphQLError("msg")
        assert e.__class__.__name__ == "GraphQLError"
        assert e.message == "msg"
        assert e.extensions == {}
        assert e.__traceback__ is None
        assert str(e) == "msg"

    def can_pass_positional_and_keyword_arguments():
        e1 = GraphQLError(
            "msg",
            [field_node],
            source,
            [1, 2, 3],
            ["a", "b", "c"],
            Exception("test"),
            {"foo": "bar"},
        )
        e2 = GraphQLError(
            message="msg",
            nodes=[field_node],
            source=source,
            positions=[1, 2, 3],
            path=["a", "b", "c"],
            original_error=Exception("test"),
            extensions={"foo": "bar"},
        )
        assert e1 == e2

    def formatted_dict_has_only_keys_prescribed_in_the_spec():
        e = GraphQLError(
            "msg",
            [field_node],
            source,
            [1, 2, 3],
            ["a", "b", "c"],
            Exception("test"),
            {"foo": "bar"},
        )
        assert set(e.formatted) == {"message", "path", "locations", "extensions"}

    def uses_the_stack_of_an_original_error():
        try:
            raise RuntimeError("original")
        except RuntimeError as runtime_error:
            original = runtime_error
        e = GraphQLError("msg", original_error=original)
        assert e.__class__.__name__ == "GraphQLError"
        assert e.__traceback__ is original.__traceback__
        assert e.message == "msg"
        assert e.original_error is original
        assert str(e.original_error) == "original"

    def passes_the_context_of_an_original_error():
        context = ValueError("cause")
        try:
            raise context
        except ValueError:
            try:
                raise RuntimeError("effect")
            except RuntimeError as runtime_error:
                original = runtime_error
        e = GraphQLError("msg", original_error=original)
        assert e.__context__ is context

    def passes_the_suppressed_context_of_an_original_error():
        context = ValueError("hidden")
        try:
            raise context
        except ValueError:
            try:
                raise RuntimeError("effect") from None
            except RuntimeError as runtime_error:
                original = runtime_error
        e = GraphQLError("msg", original_error=original)
        assert e.__context__ is context
        assert e.__suppress_context__ is True

    def passes_the_cause_of_an_original_error():
        cause = ValueError("cause")
        try:
            raise RuntimeError("effect") from cause
        except RuntimeError as runtime_error:
            original = runtime_error
        e = GraphQLError("msg", original_error=original)
        assert e.__cause__ is cause

    def creates_new_stack_if_original_error_has_no_stack():
        try:
            raise RuntimeError
        except RuntimeError as handled_error:
            original = RuntimeError("original")
            e = GraphQLError("msg", original_error=original)
            # the traceback of the handled error is not adopted
            assert e.__traceback__ is None
            assert_raised_with_new_traceback(e, handled_error)
        assert e.__class__.__name__ == "GraphQLError"
        assert original.__traceback__ is None
        assert e.message == "msg"
        assert e.original_error is original
        assert str(e.original_error) == "original"

    def converts_nodes_to_positions_and_locations():
        e = GraphQLError("msg", [field_node])
        assert e.nodes == [field_node]
        assert e.source is source
        assert e.positions == [4]
        assert e.locations == [(2, 3)]

    def converts_single_node_to_positions_and_locations():
        e = GraphQLError("msg", field_node)  # Non-array value.
        assert e.nodes == [field_node]
        assert e.source is source
        assert e.positions == [4]
        assert e.locations == [(2, 3)]

    def converts_tuple_of_nodes_to_positions_and_locations():
        operation = parse("{ first second }").definitions[0]
        nodes = cast(OperationDefinitionNode, operation).selection_set.selections
        assert isinstance(nodes, tuple)
        e = GraphQLError("msg", nodes)
        assert e.nodes == list(nodes)
        assert e.positions == [2, 8]
        assert e.locations == [(1, 3), (1, 9)]

    def converts_other_collection_of_nodes_to_positions_and_locations():
        e = GraphQLError("msg", deque([field_node, operation_node]))
        assert e.nodes == [field_node, operation_node]
        assert e.source is source
        assert e.positions == [4, 0]
        assert e.locations == [(2, 3), (1, 1)]

    def converts_empty_tuple_of_nodes_to_none():
        e = GraphQLError("msg", ())
        assert e.nodes is None
        assert e.source is None
        assert e.positions is None
        assert e.locations is None

    def converts_node_with_loc_start_zero_to_positions_and_locations():
        e = GraphQLError("msg", operation_node)
        assert e.nodes == [operation_node]
        assert e.source is source
        assert e.positions == [0]
        assert e.locations == [(1, 1)]

    def converts_node_without_location_to_source_positions_and_locations_as_none():
        document_node = parse("{ foo }", no_location=True)

        e = GraphQLError("msg", document_node)
        assert e.nodes == [document_node]
        assert e.source is None
        assert e.positions is None
        assert e.locations is None

    def converts_source_and_positions_to_locations():
        e = GraphQLError("msg", None, source, [6])
        assert e.nodes is None
        assert e.source is source
        assert e.positions == [6]
        assert e.locations == [(2, 5)]

    def uses_overridden_location_method_of_source_for_all_positions():
        class MappedSource(Source):
            def get_location(self, position: int) -> SourceLocation:
                line, column = super().get_location(position)
                return SourceLocation(line + 10, column)

        shifted = MappedSource("a\nb")
        assert GraphQLError("msg", None, shifted, [2]).locations == [(12, 1)]
        assert GraphQLError("msg", None, shifted, [2, 0]).locations == [
            (12, 1),
            (11, 1),
        ]

    def defaults_to_original_error_extension_only_if_arg_is_not_passed():
        original_extensions = {"original": "extensions"}
        original_error = GraphQLError("original", extensions=original_extensions)
        inherited_error = GraphQLError("InheritedError", original_error=original_error)
        assert inherited_error.message == "InheritedError"
        assert inherited_error.original_error is original_error
        assert inherited_error.extensions is original_extensions

        own_extensions = {"own": "extensions"}
        own_error = GraphQLError(
            "OwnError", original_error=original_error, extensions=own_extensions
        )
        assert own_error.message == "OwnError"
        assert own_error.original_error is original_error
        assert own_error.extensions is own_extensions

        own_empty_error = GraphQLError(
            "OwnEmptyError", original_error=original_error, extensions={}
        )
        assert own_empty_error.message == "OwnEmptyError"
        assert own_empty_error.original_error is original_error
        assert own_empty_error.extensions == {}

    def serializes_to_include_message():
        e = GraphQLError("msg")
        assert str(e) == "msg"
        assert repr(e) == "GraphQLError('msg')"

    def serializes_to_include_message_and_locations():
        e = GraphQLError("msg", field_node)
        assert "msg" in str(e)
        assert ":2:3" in str(e)
        assert repr(e) == (
            "GraphQLError('msg', locations=[SourceLocation(line=2, column=3)])"
        )
        assert e.formatted == {
            "locations": [{"column": 3, "line": 2}],
            "message": "msg",
        }

    def serializes_to_include_path():
        path: List[Union[int, str]] = ["path", 3, "to", "field"]
        e = GraphQLError("msg", path=path)
        assert e.path is path
        assert repr(e) == "GraphQLError('msg', path=['path', 3, 'to', 'field'])"
        assert e.formatted == {
            "message": "msg",
            "path": ["path", 3, "to", "field"],
        }

    def serializes_to_include_all_standard_fields():
        e_short = GraphQLError("msg")
        assert str(e_short) == "msg"
        assert repr(e_short) == "GraphQLError('msg')"

        path: List[Union[str, int]] = ["path", 2, "field"]
        extensions = {"foo": "bar "}
        e_full = GraphQLError("msg", field_node, None, None, path, None, extensions)
        assert str(e_full) == (
            "msg\n\nGraphQL request:2:3\n" "1 | {\n2 |   field\n  |   ^\n3 | }"
        )
        assert repr(e_full) == (
            "GraphQLError('msg', locations=[SourceLocation(line=2, column=3)],"
            " path=['path', 2, 'field'], extensions={'foo': 'bar '})"
        )
        assert e_full.formatted == {
            "message": "msg",
            "locations": [{"line": 2, "column": 3}],
            "path": ["path", 2, "field"],
            "extensions": {"foo": "bar "},
        }

    def repr_includes_extensions():
        e = GraphQLError("msg", extensions={"foo": "bar"})
        assert repr(e) == "GraphQLError('msg', extensions={'foo': 'bar'})"

    def always_stores_path_as_list():
        path: List[Union[int, str]] = ["path", 3, "to", "field"]
        e = GraphQLError("msg,", path=tuple(path))
        assert isinstance(e.path, list)
        assert e.path == path

    def is_comparable():
        e1 = GraphQLError("msg,", path=["field", 1])
        assert e1 == e1
        assert e1 == e1.formatted
        assert not e1 != e1
        assert not e1 != e1.formatted
        e2 = GraphQLError("msg,", path=["field", 1])
        assert e1 == e2
        assert not e1 != e2
        assert e2.path and e2.path[1] == 1
        e2.path[1] = 2
        assert not e1 == e2
        assert e1 != e2
        assert not e1 == e2.formatted
        assert e1 != e2.formatted

    def is_hashable():
        hash(GraphQLError("msg"))

    def hashes_are_unique_per_instance():
        e1 = GraphQLError("msg")
        e2 = GraphQLError("msg")
        assert hash(e1) != hash(e2)


def describe_limits_the_number_of_locations():
    def _nodes(count: int) -> List[Node]:
        document = parse("{ " + "f " * count + "}")
        operation = cast(OperationDefinitionNode, document.definitions[0])
        return list(operation.selection_set.selections)

    def uses_all_of_100_nodes():
        nodes = _nodes(100)
        e = GraphQLError("msg", nodes)
        assert e.nodes is nodes
        assert e.positions == [2 + 2 * i for i in range(100)]
        assert e.locations == [(1, 3 + 2 * i) for i in range(100)]
        assert str(e).count("GraphQL request:") == 100

    def uses_only_the_first_100_nodes():
        nodes = _nodes(101)
        e = GraphQLError("msg", nodes)
        assert e.nodes is nodes
        expected = GraphQLError("msg", nodes[:100])
        assert e.source is expected.source
        assert e.positions == expected.positions
        assert e.locations == expected.locations
        assert e.formatted == expected.formatted
        assert str(e) == str(expected)

    @mark.parametrize("positions_type", [list, tuple])
    def uses_only_the_first_100_positions(positions_type):
        source = Source("f " * 101)
        positions = positions_type(range(0, 202, 2))
        e = GraphQLError("msg", source=source, positions=positions[:100])
        assert e.positions == positions[:100]
        assert len(e.locations or ()) == 100
        e = GraphQLError("msg", source=source, positions=positions)
        assert e.positions == list(positions[:100])
        assert e.locations == [(1, 1 + 2 * i) for i in range(100)]
        assert str(e).count("GraphQL request:") == 100

    def limits_positions_given_as_an_iterator():
        source = Source("f " * 101)
        positions = list(range(0, 202, 2))
        iterator: Any = iter(positions)
        e = GraphQLError("msg", source=source, positions=iterator)
        assert e.positions == positions[:100]
        assert e.locations == [(1, 1 + 2 * i) for i in range(100)]
        iterator = iter([])
        e = GraphQLError("msg", source=source, positions=iterator)
        assert e.positions is None
        assert e.locations is None
        nodes = parse("{ f }").definitions
        e = GraphQLError("msg", nodes, positions=iter(iterator))
        assert e.positions == [0]
        assert e.locations == [(1, 1)]


def describe_to_string():
    def deprecated_prints_an_error_using_print_error():
        # noinspection PyProtectedMember
        from graphql.error.graphql_error import print_error

        error = GraphQLError("Error")
        assert print_error(error) == "Error"
        with raises(TypeError) as exc_info:
            # noinspection PyTypeChecker
            print_error(Exception)  # type: ignore
        assert str(exc_info.value) == "Expected a GraphQLError."

    def prints_an_error_without_location():
        error = GraphQLError("Error without location")
        assert str(error) == "Error without location"

    def prints_an_error_using_node_without_location():
        error = GraphQLError(
            "Error attached to node without location",
            parse("{ foo }", no_location=True),
        )
        assert str(error) == "Error attached to node without location"

    def prints_an_error_with_nodes_from_different_sources():
        doc_a = parse(
            Source(
                dedent("""
                    type Foo {
                      field: String
                    }
                    """),
                "SourceA",
            )
        )
        op_a = doc_a.definitions[0]
        op_a = cast(ObjectTypeDefinitionNode, op_a)
        assert op_a and op_a.kind == "object_type_definition" and op_a.fields
        field_a = op_a.fields[0]
        doc_b = parse(
            Source(
                dedent("""
                    type Foo {
                      field: Int
                    }
                    """),
                "SourceB",
            )
        )
        op_b = doc_b.definitions[0]
        op_b = cast(ObjectTypeDefinitionNode, op_b)
        assert op_b and op_b.kind == "object_type_definition" and op_b.fields
        field_b = op_b.fields[0]

        error = GraphQLError(
            "Example error with two nodes", [field_a.type, field_b.type]
        )

        assert str(error) == dedent("""
            Example error with two nodes

            SourceA:2:10
            1 | type Foo {
            2 |   field: String
              |          ^
            3 | }

            SourceB:2:10
            1 | type Foo {
            2 |   field: Int
              |          ^
            3 | }
            """)

    def locates_and_prints_many_errors_with_one_scan_of_the_source(monkeypatch):
        from graphql import build_schema, graphql_sync
        from graphql.language import source as source_module

        pattern = source_module._re_newline
        calls = []

        class CountingPattern:
            @staticmethod
            def finditer(body):
                calls.append(body)
                return pattern.finditer(body)

        monkeypatch.setattr(source_module, "_re_newline", CountingPattern)
        schema = build_schema("type User { id: ID } type Query { user(id: ID!): User }")
        query = (
            'query ($v: ID = "1") {'
            + "\n" * 100
            + "\n".join(f"a{i}: user(id: $v) {{ id }}" for i in range(100))
            + "}"
        )

        result = graphql_sync(schema, query, variable_values={"v": None})

        errors = result.errors
        assert errors
        assert len(errors) == 100
        lines = [101 + i for i in range(100)]
        assert [loc.line for error in errors for loc in error.locations or ()] == lines
        assert all(
            f"GraphQL request:{line}:" in str(error)
            for line, error in zip(lines, errors)
        )
        assert len(calls) == 1


def describe_formatted():
    def deprecated_formats_an_error_using_format_error():
        # noinspection PyProtectedMember
        from graphql.error.graphql_error import format_error

        error = GraphQLError("Example Error")
        assert format_error(error) == {
            "message": "Example Error",
        }
        with raises(TypeError) as exc_info:
            # noinspection PyTypeChecker
            format_error(Exception)  # type: ignore
        assert str(exc_info.value) == "Expected a GraphQLError."

    def formats_graphql_error():
        path: List[Union[int, str]] = ["one", 2]
        extensions = {"ext": None}
        error = GraphQLError(
            "test message",
            Node(),
            Source("""
                query {
                  something
                }
                """),
            [16, 41],
            ["one", 2],
            ValueError("original"),
            extensions=extensions,
        )
        assert error.formatted == {
            "message": "test message",
            "locations": [{"line": 2, "column": 16}, {"line": 3, "column": 17}],
            "path": path,
            "extensions": extensions,
        }

    def uses_default_message():
        # noinspection PyTypeChecker
        formatted = GraphQLError(None).formatted  # type: ignore

        assert formatted == {
            "message": "An unknown error occurred.",
        }

    def includes_path():
        path: List[Union[int, str]] = ["path", 3, "to", "field"]
        error = GraphQLError("msg", path=path)
        assert error.formatted == {"message": "msg", "path": path}

    def includes_extension_fields():
        error = GraphQLError("msg", extensions={"foo": "bar"})
        assert error.formatted == {
            "message": "msg",
            "extensions": {"foo": "bar"},
        }

    def can_be_created_from_dict():
        args = dict(
            nodes=[operation_node],
            source=source,
            positions=[6],
            path=["path", 2, "a"],
            original_error=Exception("I like turtles"),
            extensions=dict(hee="I like turtles"),
        )
        error = GraphQLError("msg", **args)  # type: ignore
        assert error.formatted == {
            "message": "msg",
            "locations": [{"column": 5, "line": 2}],
            "path": ["path", 2, "a"],
            "extensions": {"hee": "I like turtles"},
        }
