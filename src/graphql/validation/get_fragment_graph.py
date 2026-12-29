"""Get fragment graph"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from ..language import FragmentDefinitionNode, FragmentSpreadNode
from ..pyutils import RefMap, RefSet

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .validation_context import ASTValidationContext

__all__ = ["FragmentCycle", "FragmentGraph", "get_fragment_graph"]

MAX_CYCLE_NODES = 10


class FragmentCycle(NamedTuple):
    """A cycle of fragment spreads with a path of bounded length."""

    spread: FragmentSpreadNode
    via: list[FragmentSpreadNode]
    truncated: bool


class FragmentGraph(NamedTuple):
    """The graph of the fragment definitions in a document."""

    dependency_order: RefSet[FragmentDefinitionNode]
    """Each acyclic fragment follows its dependencies."""
    closing_spreads: RefSet[FragmentSpreadNode]
    cycles_by_root: RefMap[FragmentDefinitionNode, list[FragmentCycle]]


def get_fragment_graph(context: ASTValidationContext) -> FragmentGraph:
    """Get the graph of the fragment definitions in the validated document.

    Start each traversal from the next unvisited fragment in document order.
    Keep a bounded path for each cycle reported by NoFragmentCyclesRule.

    The graph is only built once for each validation context.

    For internal use only.
    """
    graph = context._fragment_graph  # noqa: SLF001
    if graph is None:
        graph = context._fragment_graph = build_fragment_graph(context)  # noqa: SLF001
    return graph


def build_fragment_graph(context: ASTValidationContext) -> FragmentGraph:
    get_fragment = context.get_fragment
    get_fragment_spreads = context.get_fragment_spreads
    # AST nodes are matched by identity, because they are compared by value.
    finished: RefSet[FragmentDefinitionNode] = RefSet()
    closing_spreads: RefSet[FragmentSpreadNode] = RefSet()
    cycles_by_root: RefMap[FragmentDefinitionNode, list[FragmentCycle]] = RefMap()
    # The fragments on the current path with the position after their spread.
    active: RefMap[FragmentDefinitionNode, int] = RefMap()
    spread_path: list[FragmentSpreadNode] = []
    visits: list[tuple[FragmentDefinitionNode, Iterator[FragmentSpreadNode]]] = []

    def enter(fragment: FragmentDefinitionNode) -> None:
        active[fragment] = len(spread_path)
        visits.append((fragment, iter(get_fragment_spreads(fragment.selection_set))))

    for root in context.document.definitions:
        if not isinstance(root, FragmentDefinitionNode) or root in finished:
            continue
        enter(root)
        while visits:
            fragment, spreads = visits[-1]
            spread = next(spreads, None)
            if spread is None:
                visits.pop()
                del active[fragment]
                finished.add(fragment)
                if visits:
                    spread_path.pop()
                continue
            target = get_fragment(spread.name.value)
            if not target or target in finished:
                continue
            start = active.get(target)
            if start is None:
                spread_path.append(spread)
                enter(target)
                continue

            closing_spreads.add(spread)
            # Reserve the last location for the spread that closes the cycle.
            end = start + MAX_CYCLE_NODES - 1
            cycle = FragmentCycle(
                spread, spread_path[start:end], len(spread_path) > end
            )
            cycles = cycles_by_root.get(root)
            if cycles is None:
                cycles_by_root[root] = [cycle]
            else:
                cycles.append(cycle)
    return FragmentGraph(finished, closing_spreads, cycles_by_root)
