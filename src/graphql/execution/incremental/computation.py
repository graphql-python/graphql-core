"""Memoized abortable computation"""

from __future__ import annotations

from asyncio import CancelledError, ensure_future
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast

from ...pyutils.is_awaitable import is_awaitable
from ..executor import cancel_aborted

if TYPE_CHECKING:
    from asyncio import Future
    from collections.abc import Callable
    from types import TracebackType

    from ...pyutils import AwaitableOrValue

__all__ = ["Computation"]

T = TypeVar("T")

_PENDING = "pending"
_FULFILLED = "fulfilled"
_REJECTED = "rejected"


class Computation(Generic[T]):
    """A lazily primed, memoized, abortable computation.

    Runs the given function at most once, no matter how often the computation
    is primed or its result is requested. The outcome is memoized, whether the
    function returns a value, returns an awaitable, or raises. An awaitable
    result is scheduled as a future immediately, so that it can start running
    early and can be cancelled on abort.

    Aborting an unprimed computation poisons it so that the function never
    runs. Aborting a computation that has been started, but has not yet settled,
    cancels its future, invokes the optional abort callback and returns its result.
    Aborting a computation with a completed result invokes the abort callback once
    as well, but keeps the result. Aborting a computation that has failed or that
    was already aborted has no effect. Requesting the result of a
    computation that was aborted without a reason raises a CancelledError.

    For internal use only.
    """

    __slots__ = (
        "_fn",
        "_future",
        "_on_abort",
        "_started",
        "_status",
        "_traceback",
        "_value",
    )

    _future: Future[T] | None
    _started: bool
    _status: str | None
    _traceback: TracebackType | None
    _value: Any

    def __init__(
        self,
        fn: Callable[[], AwaitableOrValue[T]],
        on_abort: Callable[[BaseException | None], AwaitableOrValue[None]]
        | None = None,
    ) -> None:
        """Initialize the computation with a function and an abort callback."""
        self._fn = fn
        self._on_abort = on_abort
        self._future = None
        self._started = False
        self._status = None
        self._traceback = None
        self._value = None

    def prime(self) -> None:
        """Run the computation if it has not been started or aborted yet."""
        if self._status is not None:
            return
        self._started = True
        try:
            result = self._fn()
        except (Exception, CancelledError) as reason:
            if self._status is None:
                self._reject(reason)
            return
        # The function can abort the computation before returning.
        aborted = self._status is not None
        if is_awaitable(result):
            future = self._future = ensure_future(result)
            if not aborted:
                self._status = _PENDING
            future.add_done_callback(self._settle)
        elif not aborted:
            self._status = _FULFILLED
            self._value = result

    @property
    def pending_future(self) -> Future[T] | None:
        """Get the still pending future, or None if there is none.

        The future can still be pending when the computation has been aborted.
        """
        future = self._future
        return None if future is None or future.done() else future

    def result(self) -> AwaitableOrValue[T]:
        """Get the memoized result, priming the computation if necessary.

        Returns the result or a future for it, or raises the reason why the
        computation failed or was aborted.
        """
        self.prime()
        status = self._status
        if status is _FULFILLED:
            return self._value
        if status is _REJECTED:
            reason = self._value
            if reason is None:
                raise CancelledError
            # Restore the original traceback, which would grow otherwise,
            # since the same reason is raised every time the result is requested.
            raise reason.with_traceback(self._traceback)
        return cast("Future[T]", self._future)

    def abort(self, reason: BaseException | None = None) -> AwaitableOrValue[None]:
        """Abort the computation with an optional reason.

        Returns the result of the abort callback when it has been invoked, None
        otherwise.
        """
        status = self._status
        if status is _REJECTED:
            return None
        # Discarding a fulfilled result runs the cleanup and preserves its value.
        if status is not _FULFILLED:
            self._reject(reason)
        future = self._future
        if future is not None and not future.done():
            cancel_aborted(future)
        if self._started:
            on_abort, self._on_abort = self._on_abort, None
            if on_abort is not None:
                return on_abort(reason)
        return None

    def _settle(self, future: Future[T]) -> None:
        """Memoize the outcome when the scheduled future is done."""
        if future.cancelled():
            if self._status is _PENDING:
                # cancelled externally, not via abort
                self._reject(CancelledError())
            return
        reason = future.exception()  # always retrieve, avoiding warnings
        if self._status is not _PENDING:
            return  # aborted after the future had already completed
        if reason is not None:
            self._reject(reason)
        else:
            self._status = _FULFILLED
            self._value = future.result()

    def _reject(self, reason: BaseException | None) -> None:
        """Memoize the reason why the computation failed or was aborted."""
        self._status = _REJECTED
        self._value = reason
        self._traceback = None if reason is None else reason.__traceback__
