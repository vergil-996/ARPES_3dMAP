# -*- coding: utf-8 -*-
"""「二维积分演示」2.0 插件入口。

* 经 ``ui.slot`` 贡献右侧卡片（``when=view_is_2d``）；
* 抓取二维只读快照（优先 ``canvas.capture_view_snapshot``，未渲染时回退
  ``core.data.capture_view_data``），经 ``core.compute.submit_task`` 异步积分；
* 结果经 ``core.workspace.create_page("builtin:generic_curve", open_view=False,
  activate=False)`` 登记，绝不抢焦点；
* 取消与数据代次过期都丢弃迟到结果，不写回页面。
"""
from __future__ import annotations

import weakref
from typing import Any, Dict, Mapping, Optional

import numpy as np
from PyQt5.QtCore import QObject, pyqtSignal
from PyQt5.QtWidgets import QWidget

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.data import DataKind
from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_COMPUTE,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EXT_AGENT_TOOLS,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import AnchorSpec, SlotContribution, VisibilityPredicate
from bandscope.ui.plugin_text import PluginText

from .analysis import (
    AXIS_CHOICES,
    AXIS_X,
    CHUNK,
    axis_text,
    build_generic_curve_params,
    map_arrays,
    run_integral,
)

PLUGIN_ID = "integral_demo"
PLUGIN_VERSION = "2.0.2"
SLOT_ID = "integral_demo:card"
GENERIC_CURVE_PAGE_KIND = "builtin:generic_curve"
COMMAND_ANALYZE = "integral_demo:analyze"
COMMAND_CANCEL = "integral_demo:cancel"

_RUNTIMES: Dict[str, "IntegralDemoRuntime"] = {}

#: 非二维 MAP 结果页（一维曲线 / 曲线集合 / 自定义页）：不显示积分卡片（G6-071）。
_NON_MAP_2D_PAGE_KINDS = frozenset(
    {
        "builtin:generic_curve",
        "builtin:curve_comparison",
        "builtin:log_curve",
        "builtin:generic_curves",
        "builtin:edc_curve",
        "builtin:slice_dos",
        "builtin:energy_dos",
        "edc_waterfall:waterfall",
    }
)


def integral_demo_card_visible(context: Any) -> bool:
    """卡片只对具备二维结果来源的 MAP 2D 页面可见，排除曲线/空白页。"""
    page_kind = str(getattr(context, "page_kind", "") or "")
    if not page_kind:
        return False
    if page_kind in _NON_MAP_2D_PAGE_KINDS or "curve" in page_kind.lower():
        return False
    return bool(getattr(context, "has_source", False))


def create_integral_demo_card(parent: Optional[QWidget], ctx: PluginContext) -> QWidget:
    parent_widget = parent if isinstance(parent, QWidget) else None
    runtime = _runtime_for(ctx)
    from .panel import IntegralDemoCard

    return IntegralDemoCard(parent_widget, runtime)


def _runtime_for(ctx: Any) -> Optional["IntegralDemoRuntime"]:
    token = str(getattr(ctx, "instance_token", "") or "")
    runtime = _RUNTIMES.get(token)
    if runtime is not None:
        return runtime
    plugin_id = str(getattr(ctx, "plugin_id", "") or "")
    for candidate in _RUNTIMES.values():
        if candidate.plugin_id == plugin_id:
            return candidate
    return None


class _TaskBridge(QObject):
    """主线程投递桥：计算线程完成后排队把句柄送回主线程。"""

    finished = pyqtSignal(object)

    def __init__(self, callback, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._callback = callback
        self.finished.connect(self._deliver)

    def _deliver(self, handle) -> None:
        callback = self._callback
        if callback is not None:
            try:
                callback(handle)
            except Exception:
                pass

    def notify(self, handle) -> None:
        try:
            self.finished.emit(handle)
        except RuntimeError:
            pass

    def dispose(self) -> None:
        self._callback = None
        try:
            self.finished.disconnect(self._deliver)
        except Exception:
            pass
        try:
            self.deleteLater()
        except Exception:
            pass


def _source_generation_is_current(workspace: Any, source_id: Any, expected: int) -> bool:
    """校验数据源代次是否仍与任务冻结时一致；源不存在判为过期。"""
    text = str(source_id or "").strip()
    if not text:
        return True
    if workspace is None:
        return True
    try:
        records = tuple(workspace.list_sources() or ())
    except Exception:
        return False
    for record in records:
        if str(getattr(record, "source_id", "") or "") == text:
            try:
                return int(getattr(record, "data_generation", 0) or 0) == int(expected)
            except (TypeError, ValueError):
                return False
    return False


class IntegralDemoRuntime:
    """任务、卡片与状态归属。"""

    def __init__(
        self,
        ctx: PluginContext,
        *,
        shell: Any = None,
        workspace: Any = None,
        data: Any = None,
        compute: Any = None,
        canvas: Any = None,
    ) -> None:
        self.ctx = ctx
        self.text = PluginText(ctx)
        self.plugin_id = str(getattr(ctx, "plugin_id", PLUGIN_ID))
        self.shell = shell
        self.workspace = workspace
        self.data = data
        self.compute = compute
        self.canvas = canvas
        self.last_axis = AXIS_X
        self._cards: "weakref.WeakSet[Any]" = weakref.WeakSet()
        self._handle: Any = None
        self._current_task_id: str = ""
        self._tasks: Dict[str, Dict[str, Any]] = {}
        self._processed: set = set()
        self._closed = False
        self._bridge = _TaskBridge(self._on_task_finished_main)

    @property
    def cards(self):
        return tuple(self._cards)

    @property
    def active_task_id(self) -> Optional[str]:
        handle = self._handle
        return str(getattr(handle, "task_id", "") or "") or None

    def register_card(self, card: Any) -> None:
        if not self._closed:
            self._cards.add(card)

    def unregister_card(self, card: Any) -> None:
        self._cards.discard(card)

    def _notify_cards(self, *, message: Optional[str] = None, running: Optional[bool] = None,
                      **values: Any) -> None:
        for card in list(self._cards):
            try:
                if running is not None:
                    card.set_running(bool(running))
                if message is not None:
                    card.set_status(str(message), **values)
            except RuntimeError:
                self._cards.discard(card)
            except Exception:
                pass

    def remember_axis(self, axis: str) -> None:
        value = str(axis or AXIS_X).strip().lower()
        if value not in AXIS_CHOICES:
            value = AXIS_X
        self.last_axis = value

    def set_last_axis(self, axis: str) -> None:
        self.remember_axis(axis)
        value = self.last_axis
        for card in list(self._cards):
            try:
                card.set_axis(value)
            except Exception:
                pass

    # ------------------------------------------------------------------ 快照
    def _active_view_id(self) -> str:
        workspace = self.workspace
        if workspace is None:
            return ""
        try:
            view = workspace.active_view()
        except Exception:
            return ""
        return str(getattr(view, "view_id", "") or "")

    def _active_page(self):
        workspace = self.workspace
        if workspace is None:
            return None
        try:
            return workspace.active_page()
        except Exception:
            return None

    def _valid_source_id(self, page: Any, snapshot: Any) -> Optional[str]:
        candidates = []
        if page is not None:
            candidates.append(getattr(page, "source_id", None))
        candidates.append(getattr(snapshot, "source_id", None))
        known = set()
        if self.workspace is not None:
            try:
                known = {str(item.source_id) for item in (self.workspace.list_sources() or ())}
            except Exception:
                known = set()
        for candidate in candidates:
            text = str(candidate or "").strip()
            if not text:
                continue
            if not known or text in known:
                return text
        return None

    def capture_snapshot(self):
        """优先视图当前呈现的快照，未渲染时回退数据服务。"""
        view_id = self._active_view_id()
        page = self._active_page()
        page_id = str(getattr(page, "page_id", "") or "")
        snapshot = None
        if self.canvas is not None and view_id:
            try:
                snapshot = self.canvas.capture_view_snapshot(view_id)
            except Exception:
                snapshot = None
        if snapshot is not None and getattr(snapshot, "kind", None) is DataKind.MAP_2D and np.asarray(getattr(snapshot, "array", ())).ndim == 2:
            return snapshot, page
        if self.data is not None:
            try:
                snapshot = self.data.capture_view_data(
                    view_id=view_id or None,
                    page_id=page_id or None,
                    scope="displayed_current",
                )
            except Exception:
                snapshot = None
        return snapshot, page

    # ------------------------------------------------------------------ 分析
    def run_analysis(self, axis: str = AXIS_X) -> Dict[str, Any]:
        if self._closed:
            return {"ok": False, "code": ErrorCode.STALE_INSTANCE.value, "message": "插件实例已停用。"}
        selected = str(axis or self.last_axis or AXIS_X).strip().lower()
        if selected not in AXIS_CHOICES:
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": f"未知的积分方向：{axis!r}"}
        self.set_last_axis(selected)
        handle = self._handle
        if handle is not None:
            try:
                if not handle.done():
                    self._notify_cards(message="上一个任务还没结束或队列已满，稍后再试。", running=True)
                    return {"ok": False, "code": "task_busy", "message": "上一个任务还没结束。"}
            except Exception:
                self._handle = None
        if self.compute is None:
            self._notify_cards(message="计算服务不可用，无法运行二维积分。")
            return {"ok": False, "code": ErrorCode.INPUT_UNAVAILABLE.value, "message": "计算服务不可用。"}
        snapshot, page = self.capture_snapshot()
        if snapshot is None:
            message = "当前没有可读取的二维结果页。请先打开二维结果后重试。"
            self._notify_cards(message=message)
            return {"ok": False, "code": ErrorCode.INPUT_UNAVAILABLE.value, "message": message}
        array = np.asarray(getattr(snapshot, "array", ()))
        if getattr(snapshot, "kind", None) is not DataKind.MAP_2D or array.ndim != 2:
            message = "当前页面不是二维结果（需要 MAP_2D 快照）。"
            self._notify_cards(message=message)
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": message}
        axes = tuple(getattr(snapshot, "axes", ()) or ())
        if len(axes) < 2:
            message = "二维结果缺少坐标轴信息。"
            self._notify_cards(message=message)
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": message}
        x_axis, y_axis = axes[0], axes[1]
        page_id = str(getattr(page, "page_id", "") or getattr(snapshot, "page_id", "") or "")
        source_id = self._valid_source_id(page, snapshot)
        source_title = str(getattr(page, "title", "") or getattr(snapshot, "metadata", {}).get("title") or "二维结果")
        data_generation = int(getattr(snapshot, "data_generation", 0) or 0)
        metadata = getattr(snapshot, "metadata", None) or {}
        # 旧源切片按维序存放。宿主画布已转置的旧快照带 image_order=yx。
        source_slice = metadata.get("slice") and metadata.get("axes_roles")
        order = metadata.get("array_axis_order", (0, 1) if source_slice else (1, 0))
        if metadata.get("image_order") == "yx" and isinstance(order, (tuple, list)) and tuple(order) == (0, 1):
            order = (1, 0)
        inputs: Dict[str, Any] = {
            "data": array,
            "mask": getattr(snapshot, "mask", None),
            "array_axis_order": order,
            "x_values": getattr(x_axis, "values", ()),
            "y_values": getattr(y_axis, "values", ()),
            "x_label": str(getattr(x_axis, "label", "") or "x"),
            "x_unit": str(getattr(x_axis, "unit", "") or ""),
            "y_label": str(getattr(y_axis, "label", "") or "y"),
            "y_unit": str(getattr(y_axis, "unit", "") or ""),
            "x_axis_key": str(getattr(x_axis, "role", "") or "X").upper(),
            "y_axis_key": str(getattr(y_axis, "role", "") or "Y").upper(),
            "source_title": source_title,
            "page_id": page_id,
            "data_generation": data_generation,
        }
        try:
            map_arrays(inputs)
        except (TypeError, ValueError) as exc:
            self._notify_cards(message=str(exc))
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": str(exc)}
        params = {"axis": selected, "chunk": CHUNK}
        try:
            handle = self.compute.submit_task(
                run_integral,
                inputs=inputs,
                params=params,
                title=self.text.tr("{title} 积分", title=source_title),
                owner_plugin_id=self.plugin_id,
                data_generation=data_generation,
                timeout=60.0,
                heavy=False,
                on_finished=self._on_task_finished_worker,
            )
        except Exception as exc:
            template = "无法提交分析任务：{error}"
            message = self.text.tr(template, error=str(exc))
            self._notify_cards(message=template, error=str(exc))
            return {"ok": False, "code": ErrorCode.INPUT_UNAVAILABLE.value, "message": message}
        task_id = str(getattr(handle, "task_id", "") or "")
        self._tasks[task_id] = {
            "source_id": source_id,
            "source_page_id": page_id,
            "data_generation": data_generation,
            "title": self.text.tr("{title}积分", title=source_title),
            "axis": selected,
        }
        self._handle = handle
        self._current_task_id = task_id
        self._notify_cards(
            message="已提交：沿 {axis} 轴积分，快照 {rows}×{columns}。",
            axis=selected, rows=array.shape[0], columns=array.shape[1],
            running=True,
        )
        try:
            if handle.done():
                self._on_task_finished_main(handle)
        except Exception:
            pass
        return {"ok": True, "code": ErrorCode.OK.value, "task_id": task_id}

    def cancel(self) -> Dict[str, Any]:
        if self._closed:
            return {"ok": False, "code": ErrorCode.STALE_INSTANCE.value, "message": "插件实例已停用。"}
        handle = self._handle
        if handle is None:
            return {"ok": True, "code": ErrorCode.OK.value, "message": "没有正在运行的任务。"}
        try:
            if handle.done():
                return {"ok": True, "code": ErrorCode.OK.value, "message": "任务已经结束。"}
            handle.cancel()
        except Exception as exc:
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": str(exc)}
        self._notify_cards(message="已请求取消；任务会在下一个检查点退出。")
        return {"ok": True, "code": ErrorCode.OK.value}

    def _on_task_finished_worker(self, handle: Any) -> None:
        if self._closed:
            return
        self._bridge.notify(handle)

    def _on_task_finished_main(self, handle: Any) -> None:
        if self._closed or handle is None:
            return
        task_id = str(getattr(handle, "task_id", "") or "")
        if task_id and task_id in self._processed:
            return
        if task_id:
            self._processed.add(task_id)
        current_handle = self._handle
        is_current = current_handle is handle or bool(
            task_id
            and task_id == (self._current_task_id or str(getattr(current_handle, "task_id", "") or ""))
        )
        if not is_current:
            # 旧任务（已取消 / 被新任务替换）的迟到回调：只清理自己的任务记录，
            # 不覆盖当前任务句柄、卡片状态或页面登记（G6-066）。
            pending = self._tasks.get(task_id)
            if pending is not None and pending.get("handle") is handle:
                self._tasks.pop(task_id, None)
            elif task_id and pending is not None:
                self._tasks.pop(task_id, None)
            return
        pending = self._tasks.pop(task_id, {})
        self._handle = None
        self._current_task_id = ""
        try:
            from bandscope.contracts.compute import TaskState

            state = handle.state()
        except Exception:
            state = None
        if state is TaskState.CANCELLED:
            code = str(getattr(handle, "error_code", "") or "")
            if code == ErrorCode.DATA_GENERATION_STALE.value:
                message = "数据代次已变化，结果已丢弃。"
            else:
                message = "已取消。"
            self._notify_cards(message=message, running=False)
            return
        if state is not TaskState.SUCCEEDED:
            detail = str(getattr(handle, "error_message", "") or "")
            reason = detail or (state.value if state is not None else "未知原因")
            self._notify_cards(message="分析失败：{error}", error=self.text.tr(str(reason)), running=False)
            return
        try:
            result = handle.result(timeout=0.0)
        except BandScopeError as exc:
            if exc.code is ErrorCode.DATA_GENERATION_STALE:
                self._notify_cards(message="数据代次已变化，结果已丢弃。", running=False)
            else:
                self._notify_cards(message="分析失败：{error}", error=self.text.tr(exc.message), running=False)
            return
        except Exception as exc:
            self._notify_cards(message="分析失败：{error}", error=self.text.tr(str(exc)), running=False)
            return
        if not isinstance(result, Mapping):
            self._notify_cards(message="分析失败：结果格式无效。", running=False)
            return
        expected_generation = int(pending.get("data_generation", result.get("data_generation", 0)) or 0)
        source_id = pending.get("source_id")
        if not _source_generation_is_current(self.workspace, source_id, expected_generation):
            self._notify_cards(message="数据代次已变化，结果已丢弃。", running=False)
            return
        if self.workspace is None:
            self._notify_cards(message="工作区服务不可用，无法登记结果页。", running=False)
            return
        try:
            params = build_generic_curve_params(result)
            receipt = self.workspace.create_page(
                GENERIC_CURVE_PAGE_KIND,
                source_id=source_id,
                parent_page_id=pending.get("source_page_id") or None,
                params=params,
                title=str(pending.get("title") or result.get("title") or "二维积分结果"),
                open_view=False,
                activate=False,
            )
        except Exception as exc:
            self._notify_cards(message="登记结果页失败：{error}", error=self.text.tr(str(exc)), running=False)
            return
        if receipt is not None and bool(getattr(receipt, "ok", False)) and bool(getattr(receipt, "page_registered", False)):
            self._notify_cards(message="分析完成：结果页已加入左侧页面树。", running=False)
        else:
            message = str(getattr(receipt, "message", "") or "登记结果页失败。")
            self._notify_cards(message="分析失败：{error}", error=self.text.tr(message), running=False)

    # ------------------------------------------------------------------ 状态
    def snapshot_state(self) -> Dict[str, Any]:
        return {"schema_version": 1, "axis": self.last_axis}

    def restore_snapshot(self, state: Mapping[str, Any]) -> None:
        if isinstance(state, Mapping):
            axis = str(state.get("axis") or AXIS_X)
            self.set_last_axis(axis)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.text.close()
        handle = self._handle
        self._handle = None
        self._current_task_id = ""
        if handle is not None:
            try:
                if not handle.done():
                    handle.cancel()
            except Exception:
                pass
        bridge = self._bridge
        self._bridge = None
        if bridge is not None:
            try:
                bridge.dispose()
            except Exception:
                pass
        self._cards.clear()
        self._tasks.clear()
        self._processed.clear()


def make_agent_tools() -> tuple:
    return (
        AgentToolContribution(
            tool_id="integral_demo:analyze",
            title="沿指定轴积分当前二维结果",
            description_plain="读取当前二维结果快照并在后台积分，结果登记为通用一维曲线结果页（不抢焦点）。",
            command_id=COMMAND_ANALYZE,
            parameters_schema={
                "type": "object",
                "properties": {
                    "axis": {"type": "string", "enum": ["x", "y"], "description": "积分方向"}
                },
                "required": [],
                "additionalProperties": False,
            },
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("沿 x 轴积分当前二维结果",),
        ),
        AgentToolContribution(
            tool_id="integral_demo:cancel",
            title="取消二维积分任务",
            description_plain="请求取消当前正在运行的二维积分后台任务。",
            command_id=COMMAND_CANCEL,
            parameters_schema={"type": "object", "properties": {}, "required": []},
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("取消当前积分任务",),
        ),
    )


class IntegralDemoPlugin(BandScopePlugin):
    """二维积分演示 2.0 插件。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._runtime: Optional[IntegralDemoRuntime] = None
        self._commands: Dict[str, Any] = {}

    @property
    def runtime(self) -> Optional[IntegralDemoRuntime]:
        return self._runtime

    @property
    def last_axis(self) -> str:
        runtime = self._runtime
        return runtime.last_axis if runtime is not None else AXIS_X

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        runtime = IntegralDemoRuntime(
            ctx,
            shell=ctx.get_service(CORE_SHELL, required=False),
            workspace=ctx.get_service(CORE_WORKSPACE, required=False),
            data=ctx.get_service(CORE_DATA, required=False),
            compute=ctx.get_service(CORE_COMPUTE, required=False),
            canvas=ctx.get_service(CORE_CANVAS, required=False),
        )
        self._runtime = runtime
        _RUNTIMES[ctx.instance_token] = runtime
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_ID,
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec(relative_to="anchor:card.denoise", position="after"),
                order=30.0,
                when=VisibilityPredicate(
                    view_kinds=("2d",),
                    predicate=integral_demo_card_visible,
                ),
                widget_factory=create_integral_demo_card,
            ),
        )
        for tool in make_agent_tools():
            ctx.contribute(EXT_AGENT_TOOLS, tool)
        ctx.subscribe(EVENT_KERNEL_PLUGIN_ACTIVATED, self._on_kernel_event)
        ctx.subscribe(EVENT_KERNEL_PLUGIN_RELOADED, self._on_kernel_event)
        self._ensure_commands()

    def _on_kernel_event(self, _payload: Any = None) -> None:
        self._ensure_commands()

    def _ensure_commands(self) -> None:
        ctx = self._ctx
        runtime = self._runtime
        if ctx is None or runtime is None:
            return
        try:
            shell = ctx.get_service(CORE_SHELL, required=False)
        except Exception:
            shell = None
        if shell is None:
            return
        for disposable in list(self._commands.values()):
            try:
                disposable.release()
            except Exception:
                pass
        self._commands.clear()

        def _analyze(axis: Optional[str] = None, **_kwargs):
            return runtime.run_analysis(axis or runtime.last_axis or AXIS_X)

        def _cancel(**_kwargs):
            return runtime.cancel()

        for command_id, title, handler in (
            (COMMAND_ANALYZE, "分析当前二维结果", _analyze),
            (COMMAND_CANCEL, "取消二维积分分析", _cancel),
        ):
            try:
                disposable = shell.register_command(command_id, title, handler)
            except Exception:
                continue
            try:
                ctx.track(disposable)
            except Exception:
                pass
            self._commands[command_id] = disposable

    def deactivate(self) -> None:
        for disposable in list(self._commands.values()):
            try:
                disposable.release()
            except Exception:
                pass
        self._commands.clear()
        runtime = self._runtime
        self._runtime = None
        ctx = self._ctx
        self._ctx = None
        if ctx is not None:
            _RUNTIMES.pop(ctx.instance_token, None)
        if runtime is not None:
            runtime.close()

    def export_state(self) -> Optional[Dict[str, Any]]:
        runtime = self._runtime
        return runtime.snapshot_state() if runtime is not None else {"schema_version": 1, "axis": AXIS_X}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        runtime = self._runtime
        if runtime is not None:
            runtime.restore_snapshot(state)


__all__ = [
    "COMMAND_ANALYZE",
    "COMMAND_CANCEL",
    "GENERIC_CURVE_PAGE_KIND",
    "IntegralDemoPlugin",
    "IntegralDemoRuntime",
    "SLOT_ID",
    "create_integral_demo_card",
    "make_agent_tools",
];
