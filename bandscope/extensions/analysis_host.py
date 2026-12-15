# -*- coding: utf-8 -*-
"""宿主管理的分析任务执行器（阶段 F）。

一个工作线程、最多四个排队任务、每个插件最多一个未结束任务。它**不**复用
``RefreshCoordinator``——那里只有一个待执行槽，塞进插件任务会把渲染请求挤掉。

线程模型：

- 纯数值工作函数在工作线程里跑；工作线程不碰任何 Qt 控件。
- 完成/失败/取消通过信号回到主线程，由宿主在主线程建结果页。
- 取消是协作式的：还没开始的任务直接出队，正在跑的任务在插件自己的检查点上退出。
  绝不强制终止 Python 线程，也绝不从工作线程访问已销毁的控件。
"""
from __future__ import annotations

import queue
import threading
import time
import uuid
from typing import Callable, Dict, List, Mapping, Optional

from PyQt5.QtCore import QObject, pyqtSignal

from bandscope.extensions.api import (
    DEFAULT_NUMERIC_TASK_TIMEOUT,
    ERROR_CANCELLED,
    ERROR_PLUGIN_ERROR,
    ERROR_STALE_INSTANCE,
    ERROR_TIMEOUT,
    MAX_ANALYSIS_QUEUE,
    MAX_NUMERIC_TASKS,
    AnalysisCancelled,
    AnalysisInput2D,
    AnalysisTaskHandle,
    CancelToken,
    PluginActionError,
)


class _Task:
    __slots__ = ("handle", "work", "snapshot", "params", "token", "owner", "started", "done")

    def __init__(self, handle, work, snapshot, params, token, owner=""):
        self.handle = handle
        self.work = work
        self.snapshot = snapshot
        self.params = params
        self.token = token
        #: 提交它的实例标识（宿主内部）；空串表示不按实例归属。
        self.owner = str(owner or "")
        #: 工作线程取到它之后置位；未置位时取消可以直接出队。
        self.started = False
        #: 已经结束（成功、失败、取消或被摘走）；保证信号只发一次。
        self.done = False


class AnalysisTaskRunner(QObject):
    """分析任务队列。信号一律在主线程投递。"""

    #: 任务成功：(handle, 校验通过的结果)
    succeeded = pyqtSignal(object, object)
    #: 任务失败：(handle, 可展示的原因)
    failed = pyqtSignal(object, str)
    #: 任务取消：(handle, 原因)
    cancelled = pyqtSignal(object, str)
    #: 提交被拒绝：(plugin_id, 可展示的原因)
    busy = pyqtSignal(str, str)

    def __init__(self, parent=None, *, max_queue: int = MAX_ANALYSIS_QUEUE):
        super().__init__(parent)
        self.max_queue = int(max_queue)
        self._queue: "queue.Queue[Optional[_Task]]" = queue.Queue()
        self._lock = threading.Lock()
        #: plugin_id -> handle，表示该插件有一个未结束（排队或运行中）的任务。
        self._unfinished: Dict[str, AnalysisTaskHandle] = {}
        self._tokens: Dict[str, CancelToken] = {}
        #: task_id -> 提交它的实例标识。
        self._owners: Dict[str, str] = {}
        #: task_id -> 任务本体（按所有者摘走排队任务时要用）。
        self._tasks: Dict[str, _Task] = {}
        self._closing = False
        self._thread: Optional[threading.Thread] = None

    # -- 查询 -----------------------------------------------------------
    def pending_count(self) -> int:
        with self._lock:
            return len(self._unfinished)

    def busy_reason(self, plugin_id: str) -> str:
        """该插件现在能不能提交新任务；能则返回空串。"""
        with self._lock:
            if plugin_id in self._unfinished:
                return "上一个分析任务还没有结束，请等它完成或取消后再试。"
            if len(self._unfinished) >= self.max_queue:
                return f"分析任务队列已满（最多 {self.max_queue} 个），请稍后再试。"
        return ""

    # -- 提交与取消 ------------------------------------------------------
    def submit(
        self,
        plugin_id: str,
        snapshot: AnalysisInput2D,
        work: Callable,
        *,
        title: str = "",
        params: Optional[Mapping] = None,
        owner: str = "",
    ) -> Optional[AnalysisTaskHandle]:
        """登记并排队一次分析；忙碌时提示用户并返回 None。

        ``owner`` 是提交它的实例标识（宿主内部）：替换实例时按它判断哪些任务属于
        正在退出的旧实例，空串表示不按实例归属。
        """
        reason = self.busy_reason(plugin_id)
        if reason:
            self.busy.emit(plugin_id, reason)
            return None
        handle = AnalysisTaskHandle(
            task_id=uuid.uuid4().hex,
            plugin_id=plugin_id,
            page_id=snapshot.page_id,
            snapshot_id=snapshot.snapshot_id,
            title=str(title or ""),
        )
        token = CancelToken()
        task = _Task(handle, work, snapshot, dict(params or {}), token, owner)
        with self._lock:
            if self._closing:
                return None
            self._unfinished[plugin_id] = handle
            self._tokens[handle.task_id] = token
            self._owners[handle.task_id] = task.owner
            self._tasks[handle.task_id] = task
        self._queue.put(task)
        self._ensure_worker()
        return handle

    def cancel(self, handle: Optional[AnalysisTaskHandle]) -> bool:
        """请求取消一个任务；返回是否确实登记了取消。"""
        if handle is None:
            return False
        with self._lock:
            token = self._tokens.get(handle.task_id)
            known = self._unfinished.get(handle.plugin_id) == handle
        if token is None or not known:
            return False
        token.cancel()
        return True

    def cancel_page(self, page_id: str) -> int:
        """来源页关闭时取消它名下所有任务。"""
        key = str(page_id)
        return self._cancel_where(lambda handle: handle.page_id == key)

    def cancel_plugin(self, plugin_id: str) -> int:
        key = str(plugin_id)
        return self._cancel_where(lambda handle: handle.plugin_id == key)

    def cancel_all(self) -> int:
        return self._cancel_where(lambda _handle: True)

    def cancel_owner(self, plugin_id: str, owner: str) -> int:
        """取消某个实例名下的未结束任务；还没开始的直接出队并立刻回报取消。

        替换实例时用：排队中的任务不再占用这个插件的名额，也不等别的插件先跑完；
        正在执行的任务仍然只在插件自己的检查点上退出。返回登记了取消的任务数。
        """
        key = str(plugin_id)
        owner_key = str(owner or "")
        if not owner_key:
            return 0
        tokens: List[CancelToken] = []
        dequeued: List[_Task] = []
        with self._lock:
            for handle in list(self._unfinished.values()):
                if handle.plugin_id != key:
                    continue
                task = self._tasks.get(handle.task_id)
                if task is None or task.done or task.owner != owner_key:
                    continue
                task.token.cancel()
                if task.started:
                    tokens.append(task.token)
                elif self._finish_locked(task):
                    dequeued.append(task)
        for task in dequeued:
            self._emit_cancelled(task, "分析任务已取消。")
        return len(tokens) + len(dequeued)

    def owner_active(self, owner: str) -> bool:
        """该实例名下是否还有未结束的任务；别的插件的任务不影响这个判定。"""
        key = str(owner or "")
        if not key:
            return False
        with self._lock:
            return any(task.owner == key and not task.done for task in self._tasks.values())

    def owner_task_ids(self, owner: str) -> List[str]:
        """该实例名下未结束任务的 ``task_id``（诊断与测试用）。"""
        key = str(owner or "")
        with self._lock:
            return [
                task.handle.task_id
                for task in self._tasks.values()
                if task.owner == key and not task.done
            ]

    def _cancel_where(self, predicate) -> int:
        """按句柄筛选出未结束任务的取消令牌；令牌一置位，排队任务就不会执行。"""
        with self._lock:
            tokens = [
                self._tokens[handle.task_id]
                for handle in self._unfinished.values()
                if handle.task_id in self._tokens and predicate(handle)
            ]
        for token in tokens:
            token.cancel()
        return len(tokens)

    # -- 工作线程 --------------------------------------------------------
    def _ensure_worker(self) -> None:
        thread = self._thread
        if thread is not None and thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, name="bandscope-analysis", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        while True:
            task = self._queue.get()
            if task is None:
                return
            with self._lock:
                task.started = True
                retired = task.done
            if retired:
                # 替换实例时已被按所有者摘走：不再执行，也不再补发信号。
                continue
            if task.token.cancelled:
                # 排队期间已被取消：不执行工作函数，直接回报。
                if self._finish(task):
                    self._emit_cancelled(task, "分析任务已取消。")
                continue
            try:
                result = task.work(task.snapshot, dict(task.params), task.token)
            except AnalysisCancelled:
                if self._finish(task):
                    self._emit_cancelled(task, "分析任务已取消。")
            except Exception as exc:
                if self._finish(task):
                    self._emit_failed(task, f"{type(exc).__name__}: {exc}")
            else:
                cancelled = task.token.cancelled
                if not self._finish(task):
                    continue
                if cancelled:
                    self._emit_cancelled(task, "分析任务已取消。")
                else:
                    self._emit_succeeded(task, result)

    def _finish(self, task: _Task) -> bool:
        """标记任务结束并摘掉登记；返回这次调用是否真的结束了它。"""
        with self._lock:
            return self._finish_locked(task)

    def _finish_locked(self, task: _Task) -> bool:
        if task.done:
            return False
        task.done = True
        if self._unfinished.get(task.handle.plugin_id) == task.handle:
            self._unfinished.pop(task.handle.plugin_id, None)
        self._tokens.pop(task.handle.task_id, None)
        self._owners.pop(task.handle.task_id, None)
        self._tasks.pop(task.handle.task_id, None)
        return True

    # -- 回调（信号只在没进入关闭流程时发出） -----------------------------
    def _emit_succeeded(self, task, result) -> None:
        if not self._closing:
            self.succeeded.emit(task.handle, result)

    def _emit_failed(self, task, message) -> None:
        if not self._closing:
            self.failed.emit(task.handle, message)

    def _emit_cancelled(self, task, reason) -> None:
        if not self._closing:
            self.cancelled.emit(task.handle, reason)

    # -- 关闭 -----------------------------------------------------------
    def shutdown(self, wait_ms: int = 2000) -> None:
        """停止接受新任务并等待当前任务退出；不强制结束线程。"""
        with self._lock:
            self._closing = True
            tokens = list(self._tokens.values())
        for token in tokens:
            token.cancel()
        self._queue.put(None)
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0, wait_ms) / 1000.0)
        self._thread = None



# ---------------------------------------------------------------------------
# 数值任务执行器（API 6）
# ---------------------------------------------------------------------------


class _NumericTask:
    __slots__ = (
        "handle",
        "work",
        "validate",
        "plugin_id",
        "task_id",
        "owner",
        "token",
        "timeout",
        "started",
        "done",
        "owner_cancelled",
        "timed_out",
        "timer",
        "thread",
    )

    def __init__(self, handle, work, validate, plugin_id, task_id, owner, timeout):
        self.handle = handle
        self.work = work
        self.validate = validate
        self.plugin_id = str(plugin_id or "")
        self.task_id = str(task_id or "")
        self.owner = str(owner or "")
        self.token = handle.cancel_token
        self.timeout = float(timeout if timeout is not None else DEFAULT_NUMERIC_TASK_TIMEOUT)
        self.started = False
        self.done = False
        self.owner_cancelled = False
        self.timed_out = False
        self.timer = None
        self.thread = None


class NumericTaskRunner(QObject):
    """API 6 数值任务线程池：每个任务独立守护线程，宿主控制进度、取消与超时。

    与 AnalysisTaskRunner 相同，工作函数只做纯数值计算，不碰 Qt 控件；
    成功结果通过队列信号回到主线程由 PluginSession 校验登记。失败、取消与
    超时已经在工作线程/计时器线程解析到句柄上，主线程只做清理与通知。
    """

    #: 成功：(handle, 已校验结果, 结果摘要)，主线程负责建页/另存并解析句柄。
    succeeded = pyqtSignal(object, object, object)
    #: 失败：(handle, 错误码, 可展示原因, 详情)。
    failed = pyqtSignal(object, str, str, object)
    cancelled = pyqtSignal(object, str)
    timed_out = pyqtSignal(object, str)
    progressed = pyqtSignal(object, float, str)
    busy = pyqtSignal(str, str)

    def __init__(self, parent=None, *, max_active: int = MAX_NUMERIC_TASKS):
        super().__init__(parent)
        self.max_active = max(1, int(max_active))
        self._lock = threading.Lock()
        self._unfinished = {}
        self._tasks = {}
        self._closing = False

    def pending_count(self) -> int:
        with self._lock:
            return len(self._unfinished)

    def busy_reason(self, plugin_id: str) -> str:
        key = str(plugin_id or "")
        with self._lock:
            if key in self._unfinished:
                return "上一个数值任务还没有结束，请等它完成或取消后再试。"
            if len(self._unfinished) >= self.max_active:
                return f"数值任务并发上限为 {self.max_active} 个，请稍后再试。"
        return ""

    def submit(self, handle, work, *, validate, timeout=None, owner=""):
        key = str(getattr(handle, "plugin_id", "") or "")
        seconds = float(timeout if timeout is not None else DEFAULT_NUMERIC_TASK_TIMEOUT)
        task_id = str(getattr(handle, "task_id", "") or "")
        task = _NumericTask(handle, work, validate, key, task_id, owner, seconds)
        reason = ""
        with self._lock:
            if self._closing:
                return None
            if key in self._unfinished:
                reason = "上一个数值任务还没有结束，请等它完成或取消后再试。"
            elif len(self._unfinished) >= self.max_active:
                reason = f"数值任务并发上限为 {self.max_active} 个，请稍后再试。"
            else:
                self._unfinished[key] = handle
                self._tasks[task_id] = task
        if reason:
            self.busy.emit(key, reason)
            return None
        handle._set_status("queued")
        thread = threading.Thread(
            target=self._run,
            args=(task,),
            name=f"bandscope-numeric-{task_id[:8]}",
            daemon=True,
        )
        task.thread = thread
        timer = threading.Timer(seconds, self._on_timeout, args=(task,))
        timer.daemon = True
        task.timer = timer
        thread.start()
        timer.start()
        return handle

    # -- 工作线程 --------------------------------------------------------
    def _run(self, task: _NumericTask) -> None:
        handle = task.handle
        try:
            with self._lock:
                task.started = True
                already = task.done
            if already:
                return
            handle._set_status("running")
            if task.token.cancelled or task.owner_cancelled:
                self._finish_cancelled_or_stale(task)
                return

            def progress(fraction, message=""):
                if task.done:
                    return handle.progress
                value = handle.report_progress(fraction, message)
                if not self._closing and not task.done:
                    self.progressed.emit(handle, value, handle.progress_message)
                return value

            try:
                raw = task.work(task.token, progress)
            except AnalysisCancelled:
                self._finish_cancelled_or_stale(task)
                return
            except PluginActionError as exc:
                if task.owner_cancelled:
                    self._finish_cancelled_or_stale(task)
                else:
                    self._finish_failure(task, exc.code, exc.message, exc.details)
                return
            except Exception as exc:
                if task.owner_cancelled:
                    self._finish_cancelled_or_stale(task)
                else:
                    self._finish_failure(
                        task,
                        ERROR_PLUGIN_ERROR,
                        f"{type(exc).__name__}: {exc}",
                        {"type": type(exc).__name__},
                    )
                return

            with self._lock:
                if task.done:
                    return
                if task.owner_cancelled:
                    cancelled = True
                    state = "stale"
                elif task.token.cancelled:
                    cancelled = True
                    state = "cancelled"
                else:
                    cancelled = False
                    state = ""
            if cancelled:
                self._finish_cancelled_or_stale(task, stale=(state == "stale"))
                return

            try:
                validated = task.validate(raw)
                if isinstance(validated, tuple) and len(validated) == 2:
                    validated_result, summary = validated
                else:
                    validated_result, summary = validated, None
            except PluginActionError as exc:
                self._finish_failure(task, exc.code, exc.message, exc.details)
                return
            except Exception as exc:
                self._finish_failure(
                    task,
                    "output_wrong_shape",
                    f"结果校验失败：{type(exc).__name__}: {exc}",
                    {"type": type(exc).__name__},
                )
                return

            with self._lock:
                if task.done:
                    return
                if task.owner_cancelled:
                    stale = True
                else:
                    stale = False
                if stale or task.token.cancelled:
                    cancelled_after_validate = True
                else:
                    cancelled_after_validate = False
                    self._take_done_locked(task)
                timer = None if cancelled_after_validate else task.timer
            if cancelled_after_validate:
                self._finish_cancelled_or_stale(task, stale=stale)
                return
            if timer is not None:
                timer.cancel()
            if not self._closing:
                self.succeeded.emit(handle, validated_result, summary)
        finally:
            with self._lock:
                self._tasks.pop(task.task_id, None)

    def _take_done_locked(self, task: _NumericTask) -> None:
        task.done = True
        if self._unfinished.get(task.plugin_id) is task.handle:
            self._unfinished.pop(task.plugin_id, None)

    def _finish_failure(self, task: _NumericTask, code: str, message: str, details=None) -> None:
        handle = task.handle
        details = dict(details or {})
        with self._lock:
            if task.done:
                return
            if task.owner_cancelled:
                stale = True
            else:
                stale = False
                task.done = True
                if self._unfinished.get(task.plugin_id) is handle:
                    self._unfinished.pop(task.plugin_id, None)
            timer = task.timer
        if stale:
            self._finish_cancelled_or_stale(task, stale=True)
            return
        if timer is not None:
            timer.cancel()
        handle._fail(code, message, status="failed", details=details)
        if not self._closing:
            self.failed.emit(handle, str(code), str(message or code), details)

    def _finish_cancelled_or_stale(self, task: _NumericTask, *, stale: bool = False) -> None:
        handle = task.handle
        with self._lock:
            if task.done:
                return
            task.done = True
            stale = bool(stale or task.owner_cancelled)
            if self._unfinished.get(task.plugin_id) is handle:
                self._unfinished.pop(task.plugin_id, None)
            timer = task.timer
        if timer is not None:
            timer.cancel()
        if stale:
            message = "插件实例已失效，数值任务已作废。"
            handle._fail(ERROR_STALE_INSTANCE, message, status="failed", details={"reason": "stale_instance"})
            if not self._closing:
                self.failed.emit(handle, ERROR_STALE_INSTANCE, message, {"reason": "stale_instance"})
        else:
            message = "数值任务已取消。"
            handle._fail(ERROR_CANCELLED, message, status="cancelled", details={})
            if not self._closing:
                self.cancelled.emit(handle, message)

    def _on_timeout(self, task: _NumericTask) -> None:
        handle = task.handle
        with self._lock:
            if task.done:
                return
            task.done = True
            task.timed_out = True
            if self._unfinished.get(task.plugin_id) is handle:
                self._unfinished.pop(task.plugin_id, None)
        task.token.cancel()
        message = f"数值任务超时（超过 {task.timeout:g} 秒）。"
        handle._fail(ERROR_TIMEOUT, message, status="timeout", details={"timeout": float(task.timeout)})
        if not self._closing:
            self.timed_out.emit(handle, message)

    # -- 取消、归属查询与关闭 -------------------------------------------
    def cancel(self, handle) -> bool:
        if handle is None:
            return False
        task_id = str(getattr(handle, "task_id", "") or "")
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.done:
                return False
            task.token.cancel()
            return True

    def cancel_owner(self, plugin_id: str, owner: str) -> int:
        key = str(plugin_id or "")
        owner_key = str(owner or "")
        if not owner_key:
            return 0
        count = 0
        with self._lock:
            for task in self._tasks.values():
                if task.plugin_id != key or task.owner != owner_key or task.done:
                    continue
                task.owner_cancelled = True
                task.token.cancel()
                count += 1
        return count

    def cancel_all(self) -> int:
        count = 0
        with self._lock:
            for task in self._tasks.values():
                if task.done:
                    continue
                task.token.cancel()
                count += 1
        return count

    def owner_active(self, owner: str) -> bool:
        key = str(owner or "")
        if not key:
            return False
        with self._lock:
            tasks = list(self._tasks.values())
        for task in tasks:
            if task.owner != key:
                continue
            thread = task.thread
            if thread is not None and thread.is_alive():
                return True
        return False

    def owner_task_ids(self, owner: str):
        key = str(owner or "")
        if not key:
            return []
        with self._lock:
            return [
                task.task_id
                for task in self._tasks.values()
                if task.owner == key
            ]

    def shutdown(self, wait_ms: int = 2000) -> None:
        with self._lock:
            self._closing = True
            tasks = list(self._tasks.values())
            for task in tasks:
                task.token.cancel()
                if task.timer is not None:
                    task.timer.cancel()
            threads = [task.thread for task in tasks if task.thread is not None]
        deadline = time.monotonic() + max(0, int(wait_ms)) / 1000.0
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if thread.is_alive():
                thread.join(timeout=remaining)
        with self._lock:
            for task in list(self._tasks.values()):
                if task.done:
                    continue
                task.done = True
                if self._unfinished.get(task.plugin_id) is task.handle:
                    self._unfinished.pop(task.plugin_id, None)
                task.handle._fail(
                    ERROR_CANCELLED,
                    "会话已关闭，数值任务已取消。",
                    status="cancelled",
                    details={},
                )
            self._unfinished.clear()
