"""Get the graph of fragments in a document"""

from typing import Dict, Iterator, List, NamedTuple, Tuple

from ..language import FragmentDefinitionNode, FragmentSpreadNode
from .validation_context import ASTValidationContext

__all__ = ["FragmentCycle", "FragmentGraph", "get_fragment_graph"]

MAX_CYCLE_NODES = 10


class FragmentCycle(NamedTuple):
    """A cycle of fragment spreads"""

    spread: FragmentSpreadNode
    via: List[FragmentSpreadNode]
    truncated: bool


class FragmentGraph(NamedTuple):
    """The graph of fragments in a document"""

    dependency_order: List[FragmentDefinitionNode]
    """All fragments, where each acyclic fragment follows its dependencies."""
    cycles_by_root: Dict[int, List[FragmentCycle]]
    """The cycles by the ids of the fragments from which they have been found."""


def get_fragment_graph(context: ASTValidationContext) -> FragmentGraph:
    """Get the graph of the fragments in the document of the given context.

    Starts each traversal from the next unvisited fragment in document order.
    Keeps a bounded path for each cycle reported by NoFragmentCyclesRule.

    The graph is built only once per context. Since AST nodes are compared by value,
    but different fragment definitions can be equal, they are tracked by their ids.

    For internal use only.

    :meta private:
    """
    graph = context._fragment_graph
    if graph is None:
        graph = context._fragment_graph = build_fragment_graph(context)
    return graph


def build_fragment_graph(context: ASTValidationContext) -> FragmentGraph:
    """Build the graph of the fragments in the document of the given context."""
    get_fragment = context.get_fragment
    get_fragment_spreads = context.get_fragment_spreads

    finished: Dict[int, FragmentDefinitionNode] = {}
    cycles_by_root: Dict[int, List[FragmentCycle]] = {}
    # The position in the spread path for each fragment that is currently visited
    active: Dict[int, int] = {}
    spread_path: List[FragmentSpreadNode] = []
    visits: List[Tuple[FragmentDefinitionNode, Iterator[FragmentSpreadNode]]] = []

    def enter(fragment: FragmentDefinitionNode) -> None:
        active[id(fragment)] = len(spread_path)
        visits.append((fragment, iter(get_fragment_spreads(fragment.selection_set))))

    for root in context.document.definitions:
        if not isinstance(root, FragmentDefinitionNode) or id(root) in finished:
            continue
        enter(root)
        while visits:
            fragment, spreads = visits[-1]
            for spread in spreads:
                target = get_fragment(spread.name.value)
                if not target or id(target) in finished:
                    continue
                start = active.get(id(target))
                if start is None:
                    spread_path.append(spread)
                    enter(target)
                    break
                # Reserve the last location for the spread that closes the cycle.
                end = start + MAX_CYCLE_NODES - 1
                cycles_by_root.setdefault(id(root), []).append(
                    FragmentCycle(
                        spread, spread_path[start:end], len(spread_path) > end
                    )
                )
            else:
                visits.pop()
                del active[id(fragment)]
                finished[id(fragment)] = fragment
                if spread_path:
                    spread_path.pop()

    return FragmentGraph(list(finished.values()), cycles_by_root)
