"""Cooperative cancellation token shared by compute tasks and block readers."""
from __future__ import annotations

import threading

from bandscope.contracts.errors import TaskCancelledError


class CooperativeCancelToken:
    """``CancelToken`` protocol implementation.

    The flag is monotonic: once cancelled it never resets. ``raise_if_cancelled()``
    raises :class:`TaskCancelledError` (stable code ``cancelled``).
    """

    def __init__(self) -> None:
        self._event = threading.Event()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def is_set(self) -> bool:
        return self._event.is_set()

    def cancel(self) -> None:
        self._event.set()

    def wait(self, timeout=None) -> bool:
        return self._event.wait(None if timeout is None else max(0.0, float(timeout)))

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise TaskCancelledError("任务已取消。")

    def __call__(self) -> bool:
        return self._event.is_set()


def check_cancelled(cancel) -> None:
    """Raise when a compatible cancel token reports cancellation."""
    if cancel is None:
        return
    raiser = getattr(cancel, "raise_if_cancelled", None)
    if callable(raiser):
        raiser()
        return
    flag = getattr(cancel, "cancelled", False)
    try:
        cancelled = bool(flag() if callable(flag) else flag)
    except Exception:
        cancelled = True
    if cancelled:
        raise TaskCancelledError("任务已取消。")


def is_cancellation_error(exc: BaseException) -> bool:
    if isinstance(exc, TaskCancelledError):
        return True
    code = getattr(exc, "code", None)
    text = getattr(code, "value", code)
    if str(text) == "cancelled":
        return True
    return exc.__class__.__name__ in ("TaskCancelledError", "JobCancelled")
