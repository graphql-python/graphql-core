"""Print location in GraphQL source"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from .location import SourceLocation, get_location

if TYPE_CHECKING:
    from .ast import Location
    from .source import Source

__all__ = ["print_location", "print_source_location"]


def print_location(location: Location) -> str:
    r"""Render a helpful description of the location in the GraphQL Source document.

    :param location: The AST location to print.
    :returns: A formatted source excerpt with line and column information.

    >>> from graphql.language import parse, print_location
    >>> document = parse('type Query { hello: String }')
    >>> print_location(document.definitions[0].loc)
    'GraphQL request:1:1\n1 | type Query { hello: String }\n  | ^'
    """
    return print_source_location(
        location.source, get_location(location.source, location.start)
    )


def print_source_location(source: Source, source_location: SourceLocation) -> str:
    r"""Render a helpful description of the location in the GraphQL Source document.

    :param source: The source document that contains the location.
    :param source_location: The 1-indexed line and column to print.
    :returns: A formatted source excerpt with line and column information.

    >>> from graphql.language import (
    ...     Source, SourceLocation, print_source_location)
    >>> source = Source('type Query { hello: String }')
    >>> print_source_location(source, SourceLocation(line=1, column=14))
    'GraphQL request:1:14\n1 | type Query { hello: String }\n  |              ^'
    """
    first_line_column_offset = source.location_offset.column - 1

    line_index = source_location.line - 1
    line_offset = source.location_offset.line - 1
    line_num = source_location.line + line_offset

    column_offset = first_line_column_offset if source_location.line == 1 else 0
    column_num = source_location.column + column_offset
    location_str = f"{source.name}:{line_num}:{column_num}\n"

    # Get only the lines that are printed, without splitting the whole body.
    body = source.body
    line_starts = source._line_starts()  # noqa: SLF001
    num_lines = len(line_starts) + 1

    def get_line(index: int) -> str:
        """Get the line with the given zero-based index."""
        if not 0 <= index < num_lines:
            msg = "list index out of range"
            raise IndexError(msg)
        start = line_starts[index - 1] if index else 0
        if index < num_lines - 1:
            end = line_starts[index]
            end -= 2 if end > 1 and body.startswith("\r\n", end - 2) else 1
        else:
            end = len(body)
        line = body[start:end]
        return "".rjust(first_line_column_offset) + line if index == 0 else line

    location_line = get_line(line_index)

    # Special case for minified documents
    if len(location_line) > 120:
        # At EOF, point just after the last character, even in a full chunk.
        last_sub_line_index = (len(location_line) + 79) // 80 - 1
        sub_line_index = min((column_num - 1) // 80, last_sub_line_index)

        # Print the first two chunks and the chunks around the location.
        last_printed_index = min(sub_line_index + 1, last_sub_line_index)
        printed_indices = {0, 1, *range(sub_line_index - 1, sub_line_index + 2)}
        sub_lines: list[tuple[str, str | None]] = []
        next_index = 0
        for i in sorted(printed_indices):
            if not 0 <= i <= last_printed_index:
                continue
            if i > next_index:
                sub_lines.append(("", omitted_columns((i - next_index) * 80)))
            sub_line = location_line[i * 80 : (i + 1) * 80]
            sub_lines.append(("|" if i else f"{line_num} |", sub_line))
            if i == sub_line_index:
                sub_lines.append(("|", "^".rjust(column_num - i * 80)))
            next_index = i + 1
        return location_str + print_prefixed_lines(*sub_lines)

    def get_context_line(index: int) -> str:
        """Get a neighboring line, shortened if it is minified."""
        line = get_line(index)
        # Keep the first two chunks and the last.
        return (
            line[:160] + omitted_columns(len(line) - 240) + line[-80:]
            if len(line) > 320
            else line
        )

    return location_str + print_prefixed_lines(
        (
            f"{line_num - 1} |",
            get_context_line(line_index - 1) if line_index > 0 else None,
        ),
        (f"{line_num} |", location_line),
        ("|", "^".rjust(column_num)),
        (
            f"{line_num + 1} |",
            get_context_line(line_index + 1) if line_index < num_lines - 1 else None,
        ),
    )


def omitted_columns(count: int) -> str:
    """Get the marker for the given number of omitted columns."""
    return f"[...{count:,} columns omitted...]"


def print_prefixed_lines(*lines: tuple[str, str | None]) -> str:
    """Print lines specified like this: ("prefix", "string")"""
    existing_lines = [
        cast("tuple[str, str]", line) for line in lines if line[1] is not None
    ]
    pad_len = max(len(line[0]) for line in existing_lines)
    return "\n".join(
        prefix.rjust(pad_len) + (" " + line if line else "") if prefix else line
        for prefix, line in existing_lines
    )
