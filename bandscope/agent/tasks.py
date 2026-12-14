"""Long host tasks: stable IDs, progress, stop and timeout reclaim. No Qt.

A task is the unit the host can query, stop and reclaim while a step runs off the
GUI thread. Workers call :meth:`Task.check` between units of work and must discard
their result unless :meth:`Task.finish` accepts it, so a late answer from a stopped
or timed-out task can never be written.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from bandscope.agent.tools import Rejected

RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"
TIMED_OUT = "timed_out"

#: Terminal records kept for queries; the oldest is dropped beyond this many.
MAX_TASKS = 256


@dataclass
class Task:
    task_id: str
    deadline: float
    started: float
    clock: object = time.monotonic
    state: str = RUNNING
    progress: float = 0.0
    note: str = ""
    error_code: str = ""
    ended: float = 0.0
    _stop: threading.Event = field(default_factory=threading.Event, repr=False)

    def stopped(self) -> bool:
        return self._stop.is_set()

    def check(self) -> None:
        """Raise when the task must stop; call between units of work."""
        if self._stop.is_set():
            raise Rejected("task_stopped", executed=None)
        if self.clock() > self.deadline:
            raise Rejected("task_timeout", executed=None)

    def advance(self, progress, note="") -> None:
        if self.state != RUNNING:
            raise Rejected("task_stopped", executed=None)
        if not 0.0 <= float(progress) <= 1.0:
            raise ValueError("progress must be within 0..1")
        self.progress = float(progress)
        self.note = str(note)[:200]

    def finish(self, state, error_code="") -> bool:
        """Close a running task. False means it was already stopped or timed out."""
        if self.state != RUNNING:
            return False
        self.state = str(state)
        self.error_code = str(error_code or "")
        self.ended = self.clock()
        return True

    def status(self) -> dict:
        return {
            "task_id": self.task_id,
            "state": self.state,
            "progress": self.progress,
            "note": self.note,
            "error_code": self.error_code,
            "started": self.started,
            "ended": self.ended,
        }


class TaskRegistry:
    """Tasks of one grant. Stopping the grant stops every running task."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._tasks = {}
        self._lock = threading.Lock()

    def start(self, task_id, *, timeout) -> Task:
        key = str(task_id)
        with self._lock:
            if key in self._tasks:
                raise ValueError("Duplicate task ID: " + key)
            task = Task(key, self._clock() + float(timeout), self._clock(), self._clock)
            self._tasks[key] = task
            while len(self._tasks) > MAX_TASKS:
                oldest = next(iter(self._tasks))
                if self._tasks[oldest].state == RUNNING:
                    break
                del self._tasks[oldest]
        return task

    def get(self, task_id):
        with self._lock:
            return self._tasks.get(str(task_id))

    def query(self, task_id):
        task = self.get(task_id)
        return None if task is None else task.status()

    def active(self) -> tuple:
        with self._lock:
            return tuple(key for key, task in self._tasks.items() if task.state == RUNNING)

    def cancel(self, task_id) -> bool:
        """Stop one running task; its result is refused from now on."""
        task = self.get(task_id)
        if task is None or task.state != RUNNING:
            return False
        task._stop.set()
        task.state = CANCELLED
        task.ended = self._clock()
        return True

    def cancel_all(self) -> tuple:
        with self._lock:
            keys = tuple(key for key, task in self._tasks.items() if task.state == RUNNING)
        return tuple(key for key in keys if self.cancel(key))

    def reap(self) -> tuple:
        """Mark running tasks past their deadline as timed out and stop them."""
        with self._lock:
            overdue = tuple(key for key, task in self._tasks.items()
                            if task.state == RUNNING and self._clock() > task.deadline)
        for key in overdue:
            task = self.get(key)
            task._stop.set()
            task.state = TIMED_OUT
            task.error_code = "task_timeout"
            task.ended = self._clock()
        return overdue
