"""外部能谱任务的 GUI 提交与轻量终态回执。"""
from __future__ import annotations

from collections import OrderedDict
from contextvars import copy_context
from dataclasses import dataclass
from typing import Any, Callable, Optional

from PyQt5.QtCore import QObject, Qt, pyqtSignal, pyqtSlot

from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.services import CORE_COMPUTE


@dataclass
class _Running:
    job: Any
    task: Any
    origin: str
    ticket: Optional[Callable[[], bool]]
    open_view: bool
    activate: bool


def _failure(code, message):
    return {"ok": False, "state": "failed", "code": code.value, "message": message}


class AnalysisTasks(QObject):
    """只在宿主线程修改登记表。取消时即撤销提交权，即使工作线程尚未退出。"""

    finished = pyqtSignal(str, object)
    HISTORY_LIMIT = 128

    def __init__(self, runtime):
        super().__init__()
        self.runtime = runtime
        self.running = {}
        self.history = OrderedDict()
        self.finished.connect(self._deliver, Qt.QueuedConnection)

    def _access(self):
        return self.runtime._ctx.get_service("kernel.action_access", required=False)

    @staticmethod
    def _valid(origin, ticket):
        if origin == "manual":
            return True
        try:
            return ticket is not None and ticket()
        except Exception:
            return False

    def submit(self, job, *, open_view, activate):
        runtime = self.runtime
        compute = runtime._ctx.get_service(CORE_COMPUTE, required=False)
        if compute is None:
            return _failure(ErrorCode.INPUT_UNAVAILABLE, "后台计算服务不可用。")
        access = self._access()
        origin = access.origin_key() if access is not None else "manual"
        ticket = access.ticket() if origin != "manual" else None

        def worker(inputs, params, cancel, progress):
            return job.invoke(cancel, progress)

        def done(task):
            # 超预算时可能在 submit_task 返回前同步回调。始终延后到 GUI 队列。
            self.finished.emit(task.task_id, copy_context())

        params = {"__involved_plugins__": (job.handle,)}
        if not job.page.source_id and job.request.snapshot.data_generation == 0:
            params["__sourceless_page_id__"] = job.page.page_id
        task = compute.submit_task(
            worker, inputs={"snapshot": job.request.snapshot, "selection": job.request.selection,
                            "params": job.request.params},
            params=params,
            owner_plugin_id=runtime._ctx.plugin_id, title=job.handle.descriptor.display_name,
            data_generation=job.request.snapshot.data_generation, on_finished=done, heavy=True,
        )
        self.running[task.task_id] = _Running(job, task, origin, ticket, open_view, activate)
        return self.lookup(task.task_id)

    def _complete(self, pending, result):
        task_id = pending.task.task_id
        receipt = {k: result[k] for k in ("ok", "code", "message", "page_id", "page_kind", "view_id",
                                         "page_registered", "view_opened")
                   if k in result}
        receipt["task_id"] = task_id
        receipt["analysis_id"] = pending.job.request.analysis_id
        receipt["source_page_id"] = pending.job.page.page_id
        receipt["source_id"] = pending.job.page.source_id
        for key in ("provider_plugin_id", "provider_version", "version", "data_generation", "params_revision"):
            receipt[key] = pending.job.record[key]
        receipt["state"] = ("succeeded" if result["ok"] else
                            "cancelled" if result["code"] == ErrorCode.CANCELLED.value else "failed")
        self.history[task_id] = (pending.origin, pending.ticket, receipt)
        if len(self.history) > self.HISTORY_LIMIT:
            self.history.popitem(last=False)
        if not result["ok"] and pending.origin == "manual":
            self.runtime._toast("warning", result["message"])
        return dict(receipt)

    @pyqtSlot(str, object)
    def _deliver(self, task_id, context):
        pending = self.running.pop(task_id, None)
        if pending is None or self.runtime._closed:
            return
        try:
            result = context.run(self._commit, pending)
        except BandScopeError as exc:
            result = _failure(exc.code, exc.message)
        except Exception as exc:
            result = _failure(ErrorCode.OUTPUT_VALIDATION_FAILED, f"无法登记能谱结果：{exc}")
        self._complete(pending, result)

    def _commit(self, pending):
        if not self._valid(pending.origin, pending.ticket):
            return _failure(ErrorCode.NOT_AUTHORIZED, "原任务的调用授权已失效。")
        raw = pending.task.result()
        return self.runtime.analysis_catalog._commit(
            pending.job, raw, workspace=self.runtime._workspace,
            open_view=pending.open_view, activate=pending.activate,
        )

    def lookup(self, task_id, *, cancel=False):
        key = str(task_id or "")
        access = self._access()
        origin = access.origin_key() if access is not None else "manual"
        pending = self.running.get(key)
        if pending is None:
            owner, ticket, receipt = self.history.get(key, (None, None, None))
        else:
            owner, ticket = pending.origin, pending.ticket
        if owner != origin or not self._valid(owner, ticket):
            return _failure(ErrorCode.NOT_AUTHORIZED, "当前会话无权访问该分析任务。")
        if pending is None:
            return dict(receipt)
        if cancel:
            self.running.pop(key)
            pending.task.cancel()
            return self._complete(pending, _failure(ErrorCode.CANCELLED, "已取消分析，结果不会提交。"))
        progress = getattr(pending.task, "progress", None)
        fraction, message = progress() if callable(progress) else (0.0, "")
        return {"ok": True, "state": "running", "task_id": key, "progress": fraction,
                "message": message or "已受理，等待计算和登记。", "code": "accepted",
                "source_page_id": pending.job.page.page_id, "analysis_id": pending.job.request.analysis_id}

    def close(self):
        running, self.running = self.running, {}
        self.history.clear()
        for item in running.values():
            item.task.cancel()
