from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from graphql.execution.collect_fields import DeferUsage
from graphql.execution.incremental.build_execution_plan import get_ancestor_at_depth

if TYPE_CHECKING:
    from graphql.language import DirectiveNode

directive_node = cast("DirectiveNode", None)


def build_chain(depth: int) -> list[DeferUsage]:
    chain = [DeferUsage(directive_node, "defer 1")]
    while len(chain) < depth:
        chain.append(DeferUsage(directive_node, f"defer {len(chain) + 1}", chain[-1]))
    return chain


def describe_defer_usage():
    def can_be_printed_and_is_compared_by_identity():
        usage = build_chain(100)[-1]
        assert repr(usage) == "DeferUsage(label='defer 100', depth=100)"
        assert repr(DeferUsage(directive_node)) == "DeferUsage(depth=1)"
        same = DeferUsage(directive_node, usage.label, usage.parent_defer_usage)
        assert usage != same
        assert len({usage, same}) == 2


def describe_get_ancestor_at_depth():
    def finds_the_ancestors_at_all_depths():
        chain = build_chain(40)
        for usage in chain:
            for depth in range(1, usage.depth + 1):
                assert get_ancestor_at_depth(usage, depth) is chain[depth - 1]

    def needs_only_a_logarithmic_number_of_steps():
        steps = 0

        class CountingDeferUsage(DeferUsage):
            def __getattribute__(self, name: str) -> Any:
                nonlocal steps
                steps += name in {"parent_defer_usage", "jump"}
                return super().__getattribute__(name)

        usage = CountingDeferUsage(directive_node)
        for _ in range(9_999):
            usage = CountingDeferUsage(directive_node, None, usage)
        for depth in (1, 2, 1_234, 5_000, 9_998):
            steps = 0
            assert get_ancestor_at_depth(usage, depth).depth == depth
            assert steps < 100
