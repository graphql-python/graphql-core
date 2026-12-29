"""Located GraphQL Error"""

from __future__ import annotations

from collections.abc import Collection, Iterator
from itertools import islice
from typing import Any

from ..language.ast import Node
from ..language.source import Source, is_source
from ..pyutils import inspect
from .graphql_error import GraphQLError

__all__ = ["located_error"]

# The maximum number of nodes in a located error. The same field can be selected many
# times, and it can fail for many items of a list. Therefore, only
# the first nodes are used.
MAX_ERROR_NODES = 10


def located_error(
    original_error: Exception,
    nodes: Collection[Node] | None = None,
    path: Collection[str | int] | None = None,
) -> GraphQLError:
    """Located GraphQL Error

    Given an arbitrary Exception, presumably thrown while attempting to execute a
    GraphQL operation, produce a new GraphQLError aware of the location in the document
    responsible for the original Exception.

    :param original_error: The original error value to wrap.
    :param nodes: The AST nodes associated with the error. Only the first 10 nodes are
        used. This also holds for the nodes of the original error.
    :param path: The response path associated with the error.
    :returns: The GraphQL error.

    >>> from graphql import located_error, parse
    >>> document = parse('{ viewer { name } }')
    >>> field_node = document.definitions[0].selection_set.selections[0]
    >>> error = located_error(RuntimeError('Resolver failed'), [field_node], ['viewer'])
    >>> error.message
    'Resolver failed'
    >>> error.locations
    [SourceLocation(line=1, column=3)]
    >>> error.path
    ['viewer']
    """
    # Sometimes a non-error is thrown, wrap it as a TypeError to ensure consistency.
    if not isinstance(original_error, Exception):
        original_error = TypeError(f"Unexpected error value: {inspect(original_error)}")
    # Note: this uses a brand-check to support GraphQL errors originating from
    # other contexts.
    if isinstance(original_error, GraphQLError) and original_error.path is not None:
        return original_error
    message = get_error_message(original_error)
    return GraphQLError(
        message,
        limit_error_nodes(get_error_nodes(original_error) or nodes),
        get_error_source(original_error),
        get_error_positions(original_error),
        path,
        original_error,
    )


def limit_error_nodes(nodes: Any) -> Any:
    """Limit the given nodes or positions of an error to the maximum number."""
    if nodes is None or (
        isinstance(nodes, (list, tuple)) and len(nodes) <= MAX_ERROR_NODES
    ):
        return nodes  # this is the common case, check it cheaply first
    if isinstance(nodes, Collection) and len(nodes) > MAX_ERROR_NODES:
        return [*islice(nodes, MAX_ERROR_NODES)]
    return nodes


def get_error_nodes(error: Exception) -> Any:
    """Get the nodes of an arbitrary exception if they are AST nodes.

    Exceptions of an application can have a different attribute with this name.
    Iterators are ignored, so that they are not consumed.
    """
    try:
        nodes = getattr(error, "nodes", None)
        if nodes is None or isinstance(nodes, Node) or isinstance(error, GraphQLError):
            return nodes
        if isinstance(nodes, Collection) and not isinstance(nodes, Iterator):
            nodes = [*islice(nodes, MAX_ERROR_NODES)]
            if all(isinstance(node, Node) for node in nodes):
                return nodes
    except Exception:  # noqa: BLE001, S110
        pass  # the attribute cannot be read
    return None


def get_error_source(error: Exception) -> Source | None:
    """Get the source of an arbitrary exception if it is a source or a string.

    Exceptions of an application can have a different attribute with this name.
    """
    try:
        source = getattr(error, "source", None)
        if is_source(source):
            return source
        if isinstance(source, str):
            return Source(source)
    except Exception:  # noqa: BLE001, S110
        pass  # the attribute cannot be read
    return None


def get_error_positions(error: Exception) -> Any:
    """Get the positions of an arbitrary exception, limited to the maximum number.

    Exceptions of an application can have a different attribute with this name.
    """
    try:
        positions = getattr(error, "positions", None)
        if positions is None or isinstance(error, GraphQLError):
            return limit_error_nodes(positions)
        if isinstance(positions, (Collection, Iterator)):
            positions = [*islice(positions, MAX_ERROR_NODES)]
            if all(isinstance(position, int) for position in positions):
                return positions
    except Exception:  # noqa: BLE001, S110
        pass  # the attribute cannot be read
    return None


def get_error_message(error: Exception) -> str:
    """Get the message of an arbitrary exception, even if it cannot be formatted."""
    try:
        try:
            return str(error.message)  # type: ignore
        except AttributeError:
            return str(error)
    except Exception:  # noqa: BLE001
        return f"Unexpected error value: {inspect(error)}"
