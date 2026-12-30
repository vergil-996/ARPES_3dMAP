"""普通插件、菜单与助手共用的定标委托命令。用户决定只来自宿主。"""
from __future__ import annotations

import copy
import threading
import uuid
from typing import Any

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.errors import BandScopeError, ErrorCode

LIST = "builtin.calibration:list_calibration_solvers"
PREVIEW = "builtin.calibration:preview_calibration"
REQUEST = "builtin.calibration:request_calibration_commit"
CANCEL = "builtin.calibration:cancel_calibration"

_TARGET = {
    "source_id": {"type": "string", "description": "目标数据源编号。助手须指定数据源或页面。"},
    "page_id": {"type": "string", "description": "目标页面编号，须属于本次定标的数据源。"},
}
_REFERENCE = {"candidate_id": {"type": "string"}, **_TARGET}


def _tool(key, title, description, fields, required=(), op=AuthorizationClass.READ):
    return AgentToolContribution(
        tool_id=key, title=title, description_plain=description, command_id=key,
        parameters_schema={"type": "object", "properties": fields,
                           "required": list(required), "additionalProperties": False},
        op_class=op,
    )


_SOLVER_TOOLS = (
    _tool(LIST, "列出定标求解器", "列出当前可见的定标算法、版本、参数和可用性。", {}),
    _tool(PREVIEW, "预览定标结果",
          "在目标源运行求解器，返回候选编号、坐标变化、依据与受影响页面。不会修改数据或选区。",
          {"solver_id": {"type": "string"}, **_TARGET, "params": {"type": "object", "free": True}},
          ("solver_id",)),
    _tool(REQUEST, "请求用户确认定标",
          "请求用户在宿主界面确认指定候选。仅用户批准后修改原数据源并换算选区，待确认不表示提交成功。",
          _REFERENCE, ("candidate_id",), AuthorizationClass.PROJECT_EDIT),
    _tool(CANCEL, "放弃定标候选", "丢弃本次预览，保留原数据源和选区。",
          _REFERENCE, ("candidate_id",)),
)


class CalibrationDelegation:
    """每个运行时只保留有限数量的未决预览，重载后引用立即失效。"""

    def __init__(self, runtime):
        self.runtime = runtime
        # 工具按实际贡献实例授权，热换后不能复用旧对象。
        self.tools = copy.deepcopy(_SOLVER_TOOLS)
        self._pending = {}
        self._asking = set()
        self._lock = threading.RLock()

    def close(self):
        with self._lock:
            self._pending.clear()
            self._asking.clear()

    def execute(self, tool, **kwargs) -> dict:
        try:
            if self.runtime._closed:
                raise BandScopeError(ErrorCode.STALE_INSTANCE, "定标插件已停用。")
            schema = tool.parameters_schema
            if set(kwargs).difference(schema["properties"]) or set(schema["required"]).difference(kwargs):
                raise BandScopeError(ErrorCode.INVALID_PARAMS, "定标请求包含未知字段或缺少必填参数。")
            for key, value in kwargs.items():
                if key != "params" and (not isinstance(value, str) or not value.strip()):
                    raise BandScopeError(ErrorCode.INVALID_PARAMS, f"{key} 须为非空标识。")
            if tool.command_id == LIST:
                return {"ok": True, "code": "ok", "message": "已查询定标求解器。",
                        "solvers": list(self.runtime.list_calibration_solvers())}
            access = self.runtime._ctx.get_service("kernel.action_access")
            if access.channel() != "manual" and not _TARGET.keys() & kwargs.keys():
                raise BandScopeError(ErrorCode.INVALID_PARAMS, "助手须明确指定定标的数据源或页面。")
            origin = access.origin_key()
            if tool.command_id == PREVIEW:
                candidate = self.runtime.solve_with_solver(**kwargs)
                self.runtime.solver_catalog.validate_axes(candidate)
                key = uuid.uuid4().hex
                preview = self._preview(key, candidate)
                with self._lock:
                    if len(self._pending) >= 32:
                        oldest = next((k for k in self._pending if k not in self._asking), None)
                        if oldest is None:
                            raise BandScopeError(ErrorCode.TASK_BUSY, "请先完成其他定标确认。")
                        del self._pending[oldest]
                    self._pending[key] = (origin, candidate)
                return preview
            return self._finish(tool.command_id, access, origin, **kwargs)
        except BandScopeError as exc:
            return {**exc.to_receipt(), "committed": False}
        except Exception as exc:
            return {"ok": False, "code": ErrorCode.INPUT_UNAVAILABLE.value,
                    "message": f"定标请求未完成。{exc}", "committed": False}

    @staticmethod
    def _preview(key, candidate):
        return {"ok": True, "code": "ok", "message": "已生成定标预览，尚未修改数据。",
                "candidate_id": key, "status": "preview", "committed": False, **candidate.preview()}

    def _finish(self, command, access, origin, *, candidate_id, source_id=None, page_id=None):
        key = candidate_id
        with self._lock:
            pending = self._pending.get(key)
            if pending is None:
                raise BandScopeError(ErrorCode.REVISION_CONFLICT, "定标候选已失效或已处理，请重新预览。")
            owner, candidate = pending
            if origin != owner:
                raise BandScopeError(ErrorCode.NOT_AUTHORIZED, "无法操作其他会话的定标候选。")
            if source_id not in (None, candidate.source_id) or page_id not in (None, candidate.page_id):
                raise BandScopeError(ErrorCode.INVALID_PARAMS, "请求目标与定标候选不符。")
            if command == CANCEL:
                del self._pending[key]
                return self._cancelled(key, discarded=True)
            if key in self._asking:
                raise BandScopeError(ErrorCode.TASK_BUSY, "此候选正在等待用户确认。")
            self._asking.add(key)

        retain = False
        try:
            catalog = self.runtime.solver_catalog
            catalog.check_target(candidate, self.runtime._workspace)
            preview = self._preview(key, candidate)
            # 弹窗可派发其他事件。不能持锁询问，也不能把命令参数或助手答复当作用户决定。
            decision = self.runtime.confirm_calibration(preview)
            with self._lock:
                if key not in self._pending or self.runtime._closed:
                    return self._cancelled(key)
                if decision is None:
                    retain = True
                    return {"ok": False, "code": ErrorCode.CONFIRMATION_REQUIRED.value,
                            "message": "等待用户在 BandScope 中确认定标。", "committed": False,
                            "status": "pending_confirmation", "candidate_id": key}
                if decision is not True:
                    return self._cancelled(key)
                del self._pending[key]
            if access.origin_key() != owner or not all(
                access.allows_extension("builtin.calibration", action) for action in (PREVIEW, REQUEST)
            ):
                raise BandScopeError(ErrorCode.NOT_AUTHORIZED, "定标提交权限已失效。")
            return {**catalog.commit_candidate(candidate, confirmed=True, runtime=self.runtime),
                    "candidate_id": key}
        finally:
            with self._lock:
                self._asking.discard(key)
                if not retain:
                    self._pending.pop(key, None)

    @staticmethod
    def _cancelled(key, *, discarded=False) -> dict[str, Any]:
        return {"ok": discarded, "code": "ok" if discarded else ErrorCode.CANCELLED.value,
                "message": "已放弃定标候选，原数据源与选区保持不变。", "candidate_id": key,
                "status": "cancelled", "committed": False}
