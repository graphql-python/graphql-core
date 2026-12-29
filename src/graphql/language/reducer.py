"""AST reducer"""

from sys import maxsize
from typing import Any, Callable, List, Mapping, Optional, Tuple

from ..pyutils import inspect
from .ast import QUERY_DOCUMENT_KEYS, Node

__all__ = ["ReducedNode", "reduce"]


class ReducedNode:
    """A copy of an AST node with its children replaced by their reduced values."""


def reduce(
    root: Node,
    reducer: Mapping[str, Callable[[Any], Any]],
    max_size: int = maxsize,
    get_leaf_size: Optional[Callable[[Any], int]] = None,
) -> Any:
    """Reduce children before their parents without changing the input AST.

    Missing callbacks produce ``None``; returned values are not revisited.

    For internal use only.

    :param root: The AST node to reduce.
    :param reducer: Callbacks by node kind, receiving nodes with their children reduced.
    :param max_size: Stop starting new list entries at this size.
    :param get_leaf_size: Size of a reduced leaf. All nodes count as one by default.
    :returns: The reduced root value, or ``None`` if it has no callback.

    :meta private:
    """
    if not isinstance(root, Node):
        raise TypeError(f"Not an AST Node: {inspect(root)}.")
    document_keys = QUERY_DOCUMENT_KEYS
    get_callback = reducer.get
    stack: List[Tuple[Any, Optional[Tuple[str, ...]], Any, int]] = []
    push = stack.append
    pop = stack.pop
    parent: Any = (root,)
    keys: Optional[Tuple[str, ...]] = None
    results: Any = []
    index = -1
    remaining = max(1, max_size)

    while True:
        kind: Optional[str] = None
        is_leaf = False
        index += 1
        if (
            (index == len(parent) or remaining <= 0)
            if keys is None
            else index == len(keys)
        ):
            node: Any = results
            if keys is not None:
                kind = parent.kind
            parent, keys, results, index = pop()
        else:
            node = parent[index] if keys is None else getattr(parent, keys[index])
            if node is None:
                continue
            if isinstance(node, (list, tuple)):
                if node:
                    push((parent, keys, results, index))
                    parent, keys, results, index = node, None, [], -1
                    continue
            elif isinstance(node, Node):
                kind = node.kind
                node_keys = document_keys.get(kind)
                if node_keys:
                    remaining -= 1
                    push((parent, keys, results, index))
                    results = ReducedNode()
                    # The attributes of a node are slots, so they are copied by name.
                    for key in node.keys:
                        setattr(results, key, getattr(node, key))
                    parent, keys, index = node, node_keys, -1
                    continue
                is_leaf = True
            else:
                raise TypeError(f"Invalid AST Node: {inspect(node)}.")
        if kind is not None:
            callback = get_callback(kind)
            node = callback(node) if callback else None
            if is_leaf:
                remaining -= get_leaf_size(node) if get_leaf_size else 1
        if keys is None:
            results.append(node)
        else:
            setattr(results, keys[index], node)
        if not stack:
            return node
