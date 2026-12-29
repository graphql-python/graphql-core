"""Value inspection for error messages"""

from __future__ import annotations

from collections import deque
from inspect import (
    isasyncgen,
    isasyncgenfunction,
    isclass,
    iscoroutine,
    iscoroutinefunction,
    isfunction,
    isgenerator,
    isgeneratorfunction,
    ismethod,
)
from itertools import islice
from typing import TYPE_CHECKING, Any

from .undefined import Undefined

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ["inspect", "truncate_string"]

max_recursive_depth = 2
max_str_size = 240
max_list_size = 10

# Integers of this size have at most 640 digits, which can always be converted to a
# string. For larger ones, this can be slow or forbidden by the Python interpreter.
max_int_bits = 2126


def inspect(value: Any) -> str:
    """Inspect value and a return string representation for error messages.

    Used to print values in error messages. We do not use repr() in order to not
    leak too much of the inner Python representation of unknown objects, and we
    do not use json.dumps() because not all objects can be serialized as JSON and
    we want to output strings with single quotes like Python repr() does it.

    We also restrict the size of the representation by truncating strings and
    collections and allowing only a maximum recursion depth.
    """
    try:
        return inspect_recursive(value, [])
    except Exception:  # noqa: BLE001
        # A custom formatter can raise while another error is being reported.
        return "<unavailable>"


def truncate_string(value: str, max_length: int = 100) -> str:
    """Truncate the given string at the end if it exceeds the maximum length.

    For internal use only.
    """
    return value if len(value) <= max_length else value[:max_length] + "..."


def inspect_recursive(value: Any, seen_values: list) -> str:
    if value is None or value is Undefined or isinstance(value, (bool, float, complex)):
        return trunc_str(repr(value))
    if isinstance(value, int) and value.bit_length() > max_int_bits:
        return "<very large int>"
    if isinstance(value, (int, str, bytes, bytearray)):
        return trunc_str(repr(value))
    if len(seen_values) < max_recursive_depth and not any(
        value is seen for seen in seen_values
    ):
        # check if we have a custom inspect method
        inspect_method = getattr(value, "__inspect__", None)
        if inspect_method is not None and callable(inspect_method):
            s = inspect_method()
            if isinstance(s, str):
                return trunc_str(s)
            seen_values = [*seen_values, value]
            return inspect_recursive(s, seen_values)
        # recursively inspect collections
        if isinstance(value, (list, tuple, dict, set, frozenset)):
            if not value:
                return trunc_str(repr(value))
            seen_values = [*seen_values, value]
            items = trunc_list(
                value.items() if isinstance(value, dict) else value, len(value)
            )
            if isinstance(value, dict):
                s = ", ".join(
                    "..."
                    if v is ELLIPSIS
                    else inspect_recursive(v[0], seen_values)
                    + ": "
                    + inspect_recursive(v[1], seen_values)
                    for v in items
                )
            else:
                s = ", ".join(
                    "..." if v is ELLIPSIS else inspect_recursive(v, seen_values)
                    for v in items
                )
            if isinstance(value, tuple):
                if len(items) == 1:
                    return f"({s},)"
                return f"({s})"
            if isinstance(value, (dict, set)):
                return "{" + s + "}"
            if isinstance(value, frozenset):
                return f"frozenset({{{s}}})"
            return f"[{s}]"
    elif isinstance(value, (list, tuple, dict, set, frozenset)):
        if not value:
            return trunc_str(repr(value))
        if isinstance(value, list):
            return "[...]"
        if isinstance(value, tuple):
            return "(...)"
        if isinstance(value, dict):
            return "{...}"
        if isinstance(value, set):
            return "set(...)"
        return "frozenset(...)"
    if isinstance(value, Exception):
        type_ = "exception"
        value = type(value)
    elif isclass(value):
        type_ = "exception class" if issubclass(value, Exception) else "class"
    elif ismethod(value):
        type_ = "method"
    elif iscoroutinefunction(value):
        type_ = "coroutine function"
    elif isasyncgenfunction(value):
        type_ = "async generator function"
    elif isgeneratorfunction(value):
        type_ = "generator function"
    elif isfunction(value):
        type_ = "function"
    elif iscoroutine(value):
        type_ = "coroutine"
    elif isasyncgen(value):
        type_ = "async generator"
    elif isgenerator(value):
        type_ = "generator"
    else:
        # stringify (only) the well-known GraphQL types
        from ..type import (
            GraphQLDirective,
            GraphQLNamedType,
            GraphQLScalarType,
            GraphQLWrappingType,
        )

        if isinstance(
            value,
            (
                GraphQLDirective,
                GraphQLNamedType,
                GraphQLScalarType,
                GraphQLWrappingType,
            ),
        ):
            return trunc_str(str(value))
        try:
            name = type(value).__name__
            if not name or "<" in name or ">" in name:
                raise AttributeError  # noqa: TRY301
        except AttributeError:
            return "<object>"
        else:
            return f"<{truncate_string(name)} instance>"
    try:
        name = value.__name__
        if not name or "<" in name or ">" in name:
            raise AttributeError  # noqa: TRY301
    except AttributeError:
        return f"<{type_}>"
    else:
        return f"<{type_} {truncate_string(name)}>"


def trunc_str(s: str) -> str:
    """Truncate strings to maximum length."""
    if len(s) > max_str_size:
        i = max(0, (max_str_size - 3) // 2)
        j = max(0, max_str_size - 3 - i)
        s = s[:i] + "..." + s[-j:]
    return s


def trunc_list(s: Iterable, size: int) -> list:
    """Truncate iterables to maximum length, without copying the omitted items."""
    if size <= max_list_size:
        return list(s)
    i = max_list_size // 2
    j = i - 1
    head = [*islice(s, i)]
    try:
        tail = [*islice(reversed(s), j)][::-1]  # type: ignore[call-overload]
    except TypeError:  # sets and iterators are not reversible
        tail = [*deque(s, j)]
    return [*head, ELLIPSIS, *tail]


class InspectEllipsisType:
    """Singleton class for indicating ellipses in iterables."""


ELLIPSIS = InspectEllipsisType()
