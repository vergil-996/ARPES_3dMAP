# -*- coding: utf-8 -*-
"""显示控件的轻量 Qt 调度辅助：预览合并定时器与后台直方图任务。

仅由 ``entry.py`` 在需要时延迟导入，``state.py`` 保持纯模型（零 Qt 依赖）。
"""
from __future__ import annotations

import threading
from typing import Any, Callable, Dict, List, Optional

from PyQt5.QtCore import QObject, QTimer, pyqtSignal, pyqtSlot


class QtPreviewScheduler(QObject):
    """单个单次定时器合并连续预览；回调由状态层注册一次并自行取最新待派发项。"""

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._fire)
        self._callbacks: List[Callable[[], None]] = []
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def schedule(self, delay_ms: int, callback: Callable[[], None]) -> None:
        if self._closed or not callable(callback):
            return
        self._callbacks.append(callback)
        if not self._timer.isActive():
            self._timer.start(int(max(1, int(delay_ms))))

    def _fire(self) -> None:
        if self._closed:
            self._callbacks.clear()
            return
        callbacks = self._callbacks
        self._callbacks = []
        for callback in callbacks:
            try:
                callback()
            except Exception:
                pass

    def shutdown(self) -> None:
        self._closed = True
        self._callbacks.clear()
        try:
            self._timer.stop()
        except Exception:
            pass


class QtHistogramRunner(QObject):
    """单个后台线程串行计算直方图；同页只保留最新任务，结果经队列信号回 UI 线程。"""

    _computed = pyqtSignal(str, int, object, object)

    def __init__(self, state: Any, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._state = state
        self._queue: Dict[str, Dict[str, Any]] = {}
        self._order: List[str] = []
        self._running: Optional[Dict[str, Any]] = None
        self._closed = False
        self._computed.connect(self._on_computed)

    @property
    def closed(self) -> bool:
        return self._closed

    def submit(self, job: Any) -> None:
        if self._closed or self._state is None or not isinstance(job, dict):
            return
        key = str(job.get("page_id") or "")
        if not key:
            return
        if key in self._queue:
            self._queue[key] = job
        else:
            self._queue[key] = job
            self._order.append(key)
        self._start_next()

    def _start_next(self) -> None:
        if self._closed or self._running is not None or self._state is None:
            return
        state = self._state
        while self._order:
            key = self._order.pop(0)
            job = self._queue.pop(key, None)
            if job is None:
                continue
            current = getattr(state, "histogram_job_current", None)
            try:
                if callable(current) and not current(job):
                    continue
            except Exception:
                continue
            self._running = job
            thread = threading.Thread(
                target=self._work,
                args=(job,),
                name="BandScope-Histogram",
                daemon=True,
            )
            thread.start()
            return

    def _work(self, job: Dict[str, Any]) -> None:
        state = self._state
        histogram = None
        try:
            compute = getattr(state, "compute_histogram_array", None) if state is not None else None
            if callable(compute):
                histogram = compute(job.get("array"))
        except Exception:
            histogram = None
        if self._closed:
            return
        try:
            self._computed.emit(
                str(job.get("page_id") or ""),
                int(job.get("token") or 0),
                job.get("signature"),
                histogram,
            )
        except Exception:
            pass

    @pyqtSlot(str, int, object, object)
    def _on_computed(self, page_id: str, token: int, signature: Any, histogram: Any) -> None:
        if self._closed:
            return
        self._running = None
        state = self._state
        apply = getattr(state, "apply_histogram_result", None) if state is not None else None
        if callable(apply):
            try:
                apply(page_id, token, signature, histogram)
            except Exception:
                pass
        self._start_next()

    def shutdown(self) -> None:
        self._closed = True
        self._queue.clear()
        self._order.clear()
        self._running = None
        self._state = None


__all__ = ["QtPreviewScheduler", "QtHistogramRunner"]