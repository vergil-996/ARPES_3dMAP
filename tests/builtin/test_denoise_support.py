# -*- coding: utf-8 -*-
"""R6A 去噪测试替身：可控同步/手动异步计算服务与合成源快照。"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Mapping, Optional

import numpy as np

from bandscope.contracts.compute import TaskState


class FakeDataService:
    """只实现 IDataService 契约中流水线用到的 capture_view_data(scope="source_raw")。"""

    def __init__(self, array: Any, *, source_id: str = "source-1", generation: int = 1) -> None:
        self.array = np.asarray(array)
        self.source_id = source_id
        self.generation = int(generation)
        self.calls: List[Dict[str, Any]] = []

    def capture_view_data(
        self,
        view_id=None,
        page_id=None,
        *,
        scope="displayed_current",
        include_source_transforms=True,
    ):
        self.calls.append(
            {
                "view_id": view_id,
                "page_id": page_id,
                "scope": scope,
                "include_source_transforms": include_source_transforms,
            }
        )
        return SimpleNamespace(
            array=self.array,
            source_id=self.source_id,
            data_generation=self.generation,
            view_id=view_id,
            page_id=page_id,
        )


class FakeTask:
    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        self._state = TaskState.QUEUED
        self._value: Any = None
        self._error: Optional[BaseException] = None
        self.cancel_calls = 0
        self.started = False
        self.error_message = ""

    def cancel(self) -> None:
        self.cancel_calls += 1
        if self._state is TaskState.QUEUED:
            self._state = TaskState.CANCELLED

    def done(self) -> bool:
        return self._state in (
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.TIMEOUT,
        )

    def state(self) -> TaskState:
        return self._state

    def result(self, *, timeout: Optional[float] = None) -> Any:
        if self._error is not None:
            raise self._error
        if self._state is not TaskState.SUCCEEDED:
            raise RuntimeError(f"任务尚未成功：{self._state.value}")
        return self._value


class FakeComputeService:
    """实现 IComputeService.submit_task 的最小替身；支持同步立即完成与手动完成两种模式。"""

    def __init__(self, mode: str = "sync") -> None:
        if mode not in ("sync", "manual"):
            raise ValueError(mode)
        self.mode = mode
        self.calls: List[Dict[str, Any]] = []
        self._seq = 0

    def active_backend(self) -> str:
        return "CPU"

    def is_cuda_available(self) -> bool:
        return False

    def health_check(self) -> bool:
        return True

    def submit_task(
        self,
        fn,
        *,
        inputs,
        params,
        title="",
        owner_plugin_id,
        data_generation,
        timeout=60.0,
        heavy=False,
        on_finished=None,
    ):
        self._seq += 1
        task = FakeTask(f"fake-task-{self._seq}")
        record = {
            "task": task,
            "fn": fn,
            "inputs": dict(inputs),
            "params": dict(params),
            "title": str(title),
            "owner_plugin_id": str(owner_plugin_id),
            "data_generation": int(data_generation),
            "timeout": timeout,
            "heavy": bool(heavy),
            "on_finished": on_finished,
        }
        self.calls.append(record)
        if self.mode == "sync":
            self.complete(len(self.calls) - 1)
        return task

    def complete(self, index: int, *, fail: Optional[BaseException] = None) -> FakeTask:
        record = self.calls[index]
        task: FakeTask = record["task"]
        task.started = True
        if fail is not None:
            task._error = fail
            task._state = TaskState.FAILED
            task.error_message = str(fail)
        elif task._state is TaskState.CANCELLED:
            pass
        else:
            try:
                value = record["fn"](record["inputs"], record["params"], None, None)
            except Exception as exc:  # noqa: BLE001
                task._error = exc
                task._state = TaskState.FAILED
                task.error_message = str(exc)
            else:
                task._value = value
                task._state = TaskState.SUCCEEDED
        callback = record["on_finished"]
        if callback is not None:
            callback(task)
        return task

    def complete_with_timeout(self, index: int) -> FakeTask:
        record = self.calls[index]
        task: FakeTask = record["task"]
        task._state = TaskState.TIMEOUT
        task._error = TimeoutError("fake timeout")
        if record["on_finished"] is not None:
            record["on_finished"](task)
        return task
