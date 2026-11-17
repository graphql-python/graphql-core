import pytest

from graphql.language import Source, SourceLocation, print_source_location
from graphql.language import source as source_module

from ..utils import dedent


def describe_print_location():
    def prints_minified_documents():
        minified_source = Source(
            "query SomeMinifiedQueryWithErrorInside("
            "$foo:String!=FIRST_ERROR_HERE$bar:String)"
            "{someField(foo:$foo bar:$bar baz:SECOND_ERROR_HERE)"
            "{fieldA fieldB{fieldC fieldD...on THIRD_ERROR_HERE}}}"
        )

        first_location = print_source_location(
            minified_source,
            SourceLocation(1, minified_source.body.index("FIRST_ERROR_HERE") + 1),
        )
        assert first_location == dedent(
            """
            GraphQL request:1:53
            1 | query SomeMinifiedQueryWithErrorInside($foo:String!=FIRST_ERROR_HERE$bar:String)
              |                                                     ^
              | {someField(foo:$foo bar:$bar baz:SECOND_ERROR_HERE){fieldA fieldB{fieldC fieldD.
            """  # noqa: E501
        )

        second_location = print_source_location(
            minified_source,
            SourceLocation(1, minified_source.body.index("SECOND_ERROR_HERE") + 1),
        )
        assert second_location == dedent(
            """
            GraphQL request:1:114
            1 | query SomeMinifiedQueryWithErrorInside($foo:String!=FIRST_ERROR_HERE$bar:String)
              | {someField(foo:$foo bar:$bar baz:SECOND_ERROR_HERE){fieldA fieldB{fieldC fieldD.
              |                                  ^
              | ..on THIRD_ERROR_HERE}}}
            """  # noqa: E501
        )

        third_location = print_source_location(
            minified_source,
            SourceLocation(1, minified_source.body.index("THIRD_ERROR_HERE") + 1),
        )
        assert third_location == dedent(
            """
            GraphQL request:1:166
            1 | query SomeMinifiedQueryWithErrorInside($foo:String!=FIRST_ERROR_HERE$bar:String)
              | {someField(foo:$foo bar:$bar baz:SECOND_ERROR_HERE){fieldA fieldB{fieldC fieldD.
              | ..on THIRD_ERROR_HERE}}}
              |      ^
            """  # noqa: E501
        )

    def prints_minified_locations_at_80_character_boundaries():
        source = Source("a" * 80 + "b" * 80 + "c" * 40)

        for column, next_line in ((80, "b" * 80), (160, "c" * 40)):
            result = print_source_location(source, SourceLocation(1, column))
            lines = result.split("\n")
            assert lines[-2] == f"  | {' ' * 79}^"
            assert lines[-1] == f"  | {next_line}"

    def prints_minified_locations_just_after_80_character_boundaries():
        source = Source("a" * 80 + "b" * 80 + "c" * 80 + "d" * 40)

        for column, previous_line in ((81, "b" * 80), (161, "c" * 80)):
            result = print_source_location(source, SourceLocation(1, column))
            lines = result.split("\n")
            assert lines[-3] == f"  | {previous_line}"
            assert lines[-2] == "  | ^"

    def prints_eof_after_the_final_minified_chunk():
        source = Source("a" * 80 + "b" * 80)
        result = print_source_location(source, SourceLocation(1, 161))

        assert result == "\n".join(
            [
                "GraphQL request:1:161",
                f"1 | {'a' * 80}",
                f"  | {'b' * 80}",
                f"  | {' ' * 80}^",
            ]
        )

    def prints_single_digit_line_number_with_no_padding():
        result = print_source_location(
            Source("*", "Test", SourceLocation(9, 1)), SourceLocation(1, 1)
        )

        assert result == dedent(
            """
            Test:9:1
            9 | *
              | ^
            """
        )

    def prints_line_numbers_with_correct_padding():
        result = print_source_location(
            Source("*\n", "Test", SourceLocation(9, 1)), SourceLocation(1, 1)
        )

        assert result == dedent(
            """
            Test:9:1
             9 | *
               | ^
            10 |
            """
        )

    def prints_locations_from_get_location_on_non_graphql_line_breaks():
        # Characters like VT, FF, NEL or U+2028/U+2029 are not GraphQL line
        # terminators, so Source.get_location() reports line 1 for positions
        # after them. Rendering that location must not fail.
        source = Source("x\vy")
        result = print_source_location(source, source.get_location(3))
        assert result == dedent(
            """
            GraphQL request:1:4
            1 | x\x0by
              |    ^
            """
        )

    def prints_lines_around_different_line_endings():
        source = Source("a\r\nb\rc\nd")

        assert [
            print_source_location(source, SourceLocation(line, 1))
            for line in range(1, 5)
        ] == [
            "GraphQL request:1:1\n1 | a\n  | ^\n2 | b",
            "GraphQL request:2:1\n1 | a\n2 | b\n  | ^\n3 | c",
            "GraphQL request:3:1\n2 | b\n3 | c\n  | ^\n4 | d",
            "GraphQL request:4:1\n3 | c\n4 | d\n  | ^",
        ]

    def prints_the_previous_first_line_with_its_column_offset():
        result = print_source_location(
            Source("ab\ncd", "Test", SourceLocation(1, 3)), SourceLocation(2, 1)
        )

        assert result == "Test:2:1\n1 |   ab\n2 | cd\n  | ^"

    def raises_an_index_error_for_lines_outside_the_source():
        source = Source("a\nb")

        for line in (0, 3):
            with pytest.raises(IndexError):
                print_source_location(source, SourceLocation(line, 1))

    def does_not_scan_the_source_again_for_each_location(monkeypatch):
        pattern = source_module._re_newline  # noqa: SLF001
        calls = []

        class CountingPattern:
            @staticmethod
            def finditer(body):
                calls.append(body)
                return pattern.finditer(body)

        monkeypatch.setattr(source_module, "_re_newline", CountingPattern)
        source = Source("{\n" + "\n" * 100 + "a\n" * 100 + "}")

        for line in range(102, 202):
            print_source_location(source, SourceLocation(line, 1))
        assert len(calls) == 1

        for position in range(102, 302, 2):
            print_source_location(source, source.get_location(position))
        assert len(calls) == 1

    def prints_locations_of_the_current_source_body():
        source = Source("a\nb")
        assert print_source_location(source, SourceLocation(2, 1)) == (
            "GraphQL request:2:1\n1 | a\n2 | b\n  | ^"
        )

        source.body = "c\r\nd\re"
        assert print_source_location(source, SourceLocation(2, 1)) == (
            "GraphQL request:2:1\n1 | c\n2 | d\n  | ^\n3 | e"
        )
