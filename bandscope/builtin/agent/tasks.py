# -*- coding: utf-8 -*-
"""长宿主任务：稳定 ID、进度、停止与超时回收。无 Qt。

与旧 `bandscope/agent/tasks.py` 等价；后台线程计算走 JobRunner（jobs.py），
需由模型查询/停止的单步长任务用此注册表登记。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

from .tools import Rejected

RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"
TIMED_OUT = "timed_out"

MAX_TASKS = 256


@dataclass
class Task:
    task_id: str
    deadline: float
    started: float
    clock: Any = time.monotonic
    state: str = RUNNING
    progress: float = 0.0
    note: str = ""
    error_code: str = ""
    ended: float = 0.0
    _stop: threading.Event = field(default_factory=threading.Event, repr=False)

    def stopped(self) -> bool:
        return self._stop.is_set()

    def check(self) -> None:
        if self._stop.is_set():
            raise Rejected("task_stopped", executed=None)
        if self.clock() > self.deadline:
            raise Rejected("task_timeout", executed=None)

    def advance(self, progress: float, note: str = "") -> None:
        if self.state != RUNNING:
            raise Rejected("task_stopped", executed=None)
        if not 0.0 <= float(progress) <= 1.0:
            raise ValueError("progress must be within 0..1")
        self.progress = float(progress)
        self.note = str(note)[:200]

    def finish(self, state: str, error_code: str = "") -> bool:
        if self.state != RUNNING:
            return False
        self.state = str(state)
        self.error_code = str(error_code or "")
        self.ended = self.clock()
        return True

    def status(self) -> Dict[str, Any]:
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

    def __init__(self, clock: Any = time.monotonic) -> None:
        self._clock = clock
        self._tasks: Dict[str, Task] = {}
        self._lock = threading.Lock()

    def start(self, task_id: str, *, timeout: float) -> Task:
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

    def get(self, task_id: str) -> Optional[Task]:
        with self._lock:
            return self._tasks.get(str(task_id))

    def query(self, task_id: str) -> Optional[Dict[str, Any]]:
        task = self.get(task_id)
        return None if task is None else task.status()

    def active(self) -> Tuple[str, ...]:
        with self._lock:
            return tuple(key for key, task in self._tasks.items() if task.state == RUNNING)

    def cancel(self, task_id: str) -> bool:
        task = self.get(task_id)
        if task is None or task.state != RUNNING:
            return False
        task._stop.set()
        task.state = CANCELLED
        task.ended = self._clock()
        return True

    def cancel_all(self) -> Tuple[str, ...]:
        with self._lock:
            keys = tuple(key for key, task in self._tasks.items() if task.state == RUNNING)
        return tuple(key for key in keys if self.cancel(key))

    def reap(self) -> Tuple[str, ...]:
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


__all__ = ["Task", "TaskRegistry", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT", "MAX_TASKS"]
