from __future__ import annotations

from graphql.execution.pending_work import PendingWork
from graphql.pyutils import Path

root = Path(None, "root", "Query")
first, second = root.add_key("first", "Item"), root.add_key("second", "Item")
nested = first.add_key("nested", "Item").add_key(0)


def visited(work: PendingWork[str], path: Path | None) -> list[str]:
    values: list[str] = []
    work.for_each_at(path, values.append)
    return values


def describe_pending_work():
    def visits_the_values_at_or_below_a_path():
        work: PendingWork[str] = PendingWork()
        for path in (None, root, first):
            assert visited(work, path) == []
        work.add(first, "first")
        work.add(second, "second")
        work.add(nested, "nested")
        work.add(None, "all")
        assert visited(work, None) == ["first", "second", "nested", "all"]
        assert work.by_path is None  # not indexed yet
        assert visited(work, first) == ["first", "nested"]
        assert visited(work, nested) == ["nested"]
        assert visited(work, second) == ["second"]
        assert visited(work, root) == ["first", "second", "nested"]
        assert visited(work, root.add_key("other")) == []
        assert visited(work, None) == ["first", "second", "nested", "all"]

    def visits_values_that_are_added_after_indexing():
        work: PendingWork[str] = PendingWork()
        work.add(first, "first")
        assert visited(work, root) == ["first"]
        work.add(nested, "nested")
        assert set(visited(work, None)) == {"first", "nested"}
        assert visited(work, first) == ["first", "nested"]

    def deletes_values_before_and_after_indexing():
        work: PendingWork[str] = PendingWork()
        work.add(first, "first")
        work.add(nested, "nested")
        assert work.delete(first, "first") is True
        assert work.delete(first, "first") is False
        assert visited(work, root) == ["nested"]
        assert work.delete(first, "first") is False
        assert work.delete(second, "nested") is False
        assert work.delete(nested, "nested") is True
        assert work.delete(nested, "nested") is False
        assert visited(work, None) == visited(work, root) == []
        assert not work.by_path

    def allows_deleting_values_while_visiting_them():
        for path in (None, root):
            work: PendingWork[str] = PendingWork()
            values = {"first": first, "second": second, "nested": nested}
            for value, value_path in values.items():
                work.add(value_path, value)
            deleted: list[tuple[str, bool]] = []

            def delete(value, work=work, values=values, deleted=deleted):
                deleted.append((value, work.delete(values[value], value)))

            work.for_each_at(path, delete)
            assert deleted == [(value, True) for value in values]
            assert visited(work, None) == []
