"""Pending work by path"""

from __future__ import annotations

from typing import TYPE_CHECKING, Generic, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..pyutils import Path

__all__ = ["PendingWork"]

T = TypeVar("T")


class PendingWork(Generic[T]):
    """Pending work that can be looked up by the path of any of its ancestors.

    For internal use only.
    """

    __slots__ = "by_path", "paths_to_index"

    paths_to_index: dict[T, Path | None]
    """The values that have not been indexed yet with their paths."""

    by_path: dict[int, dict[T, None]] | None
    """The indexed values, as ordered sets, for the paths and all their ancestors.

    The keys are the ids of the paths, since hashing a path takes longer the deeper it
    is. The paths are kept alive by the values, which must hold their own path.
    """

    def __init__(self) -> None:
        self.paths_to_index = {}
        self.by_path = None

    def add(self, path: Path | None, value: T) -> None:
        """Add a value at the given path."""
        self.paths_to_index[value] = path

    def delete(self, path: Path | None, value: T) -> bool:
        """Delete a value at the given path, return whether it was still pending."""
        paths_to_index = self.paths_to_index
        if value in paths_to_index:
            del paths_to_index[value]
            return True
        by_path = self.by_path
        if not by_path:
            return False
        ancestor = path
        while True:
            values = by_path.get(id(ancestor))
            if values is None or value not in values:
                return False
            del values[value]
            if not values:
                del by_path[id(ancestor)]
            if ancestor is None:
                return True
            ancestor = ancestor.prev

    def for_each_at(self, path: Path | None, visit: Callable[[T], None]) -> None:
        """Visit all values at or below the given path.

        The values may be deleted while they are visited.
        """
        if path is None:
            for value in list(self.paths_to_index):
                visit(value)
        elif self.paths_to_index:
            self.index_pending_work()
        values = self.by_path and self.by_path.get(id(path))
        if values:
            for value in list(values):
                visit(value)

    def index_pending_work(self) -> None:
        """Index each pending value once, when a subtree lookup first needs it."""
        by_path = self.by_path
        if by_path is None:
            by_path = self.by_path = {}
        for value, work_path in self.paths_to_index.items():
            ancestor = work_path
            while True:
                values = by_path.get(id(ancestor))
                if values is None:
                    by_path[id(ancestor)] = {value: None}
                else:
                    values[value] = None
                if ancestor is None:
                    break
                ancestor = ancestor.prev
        self.paths_to_index.clear()
