# -*- coding: utf-8 -*-
"""builtin.calibration 插件入口：定标入口动作、命令与 Agent 工具。"""
from __future__ import annotations

from functools import partial
from typing import Any, Dict, Mapping, Optional

from PyQt5.QtWidgets import QAction

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EXT_AGENT_TOOLS,
    EXT_CANVAS_TOOLS,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import AnchorSpec, SlotContribution, VisibilityPredicate

from .registry import register_runtime, runtime_for_context, unregister_runtime
from .runtime import CalibrationRuntime
from .slice_geometry import (
    AXIS_SLICE_PAGE_KINDS,
    CURVE_1D_PAGE_KINDS,
    CURVE_COLLECTION_PAGE_KINDS,
    PATH_SLICE_PAGE_KIND,
    SINGLE_CURVE_PAGE_KINDS,
    page_axis_key_from_params,
)
from .slice_tool import (
    SLOT_SLICE_CALIBRATION,
    TOOL_SLICE_CALIBRATION,
    SliceCalibrationToolProvider,
    create_slice_calibration_button,
)

__all__ = [
    "COMMAND_EXPORT_SOURCE",
    "CalibrationPlugin",
    "create_energy_calibration_action",
    "create_momentum_calibration_action",
    "create_slice_calibration_button",
]

SLOT_MOMENTUM_CALIBRATION = "builtin.calibration:momentum_calibration"
SLOT_ENERGY_CALIBRATION = "builtin.calibration:energy_calibration"
SLOT_SOLVER = "builtin.calibration:solver"

COMMAND_OPEN_MOMENTUM = "builtin.calibration:open_momentum_dialog"
COMMAND_OPEN_ENERGY = "builtin.calibration:open_energy_dialog"
COMMAND_EXPORT_SOURCE = "builtin.calibration:export_source"


def _action(ctx: Any, text: str, role: str, callback: Any, *, tooltip: str = "") -> Any:
    runtime = runtime_for_context(ctx)
    if runtime is None:
        return None
    action = QAction(text)
    action.setProperty("calibration_role", role)
    action.setToolTip(tooltip or text)
    action.triggered.connect(lambda _checked=False, rt=runtime, cb=callback: cb(rt))
    return action


def create_momentum_calibration_action(ctx):
    """canvas.context_menu · anchor:ctx.axis_title 的动量两点定标入口。"""
    return _action(
        ctx,
        "Kx / Ky 两点定标…",
        "momentum",
        lambda rt: rt.open_momentum_dialog(),
        tooltip="在 XY 切片上两点定标 Kx/Ky 间距，并可选独立零点 K0",
    )


def create_energy_calibration_action(ctx):
    """canvas.context_menu · anchor:ctx.axis_title 的能量两点定标入口。"""
    return _action(
        ctx,
        "能量两点定标…",
        "energy",
        lambda rt: rt.open_energy_dialog(),
        tooltip="在 XZ/YZ 切片上 E1/E2 两点定标能量间距，并可选零点 E0",
    )


def create_solver_action(ctx):
    from .solver_ui import solver_menu

    return solver_menu(runtime_for_context(ctx))


def _receipt_dict(result: Any) -> Dict[str, Any]:
    if isinstance(result, Mapping):
        return dict(result)
    if result is None:
        return {"ok": False, "code": "invalid_params", "message": "定标未执行。"}
    return {
        "ok": bool(getattr(result, "ok", False)),
        "code": str(getattr(result, "code", "")),
        "message": str(getattr(result, "message", "")),
    }


def _point_arg(payload: Mapping[str, Any], key: str) -> Any:
    value = payload.get(key)
    if value is None:
        raise ValueError(f"缺少参数 {key}。")
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"参数 {key} 必须是两个坐标组成的数组。")
    return (float(value[0]), float(value[1]))


def make_agent_tools(runtime: Any):
    """构造定标 Agent 工具贡献（handler 为普通可调用闭包）。"""

    def _healthy() -> bool:
        return runtime is not None and not bool(getattr(runtime, "_closed", False))

    page_field = {"type": "string", "description": "明确指定目标页，使用该页所属数据源的完整数据体"}
    target_fields = {
        "page_id": page_field,
        "include_source_transforms": {
            "type": "boolean",
            "description": "仅限 as_new_source=true。保留该页已生效的源级变换（如去噪），没有生效变换时拒绝。",
        },
    }

    def _target(body):
        page_id = body.get("page_id") or None
        options = {"page_id": page_id}
        if body.get("include_source_transforms"):
            if not body.get("as_new_source") or not page_id:
                raise ValueError("带变换派生需要明确 page_id 和 as_new_source=true。")
            options["snapshot"] = runtime.transformed_source(page_id)
        return options

    def momentum_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "定标插件已停用。"}
        body = payload if isinstance(payload, Mapping) else {}
        try:
            point_a = _point_arg(body, "point_a")
            point_b = _point_arg(body, "point_b")
            target = float(body.get("target_distance"))
            if not (target > 0):
                raise ValueError("target_distance 必须是正数。")
            zero_raw = body.get("zero_point")
            zero_point = None
            if zero_raw is not None:
                zero_point = _point_arg(body, "zero_point")
            unit = str(body.get("unit") or "")
            target_options = _target(body)
        except (TypeError, ValueError) as exc:
            return {"ok": False, "code": "invalid_params", "message": str(exc)}
        return _receipt_dict(
            runtime.apply_momentum(
                point_a,
                point_b,
                target,
                unit,
                zero_point=zero_point,
                **target_options,
                activate=bool(body.get("activate", True)),
                title=body.get("title") or None,
                as_new_source=bool(body.get("as_new_source", False)),
            )
        )

    def momentum_zero_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "定标插件已停用。"}
        body = payload if isinstance(payload, Mapping) else {}
        try:
            zero_point = _point_arg(body, "zero_point")
            target_options = _target(body)
        except (TypeError, ValueError) as exc:
            return {"ok": False, "code": "invalid_params", "message": str(exc)}
        return _receipt_dict(
            runtime.apply_momentum_zero(
                zero_point,
                **target_options,
                activate=bool(body.get("activate", True)),
                title=body.get("title") or None,
                as_new_source=bool(body.get("as_new_source", False)),
            )
        )

    def energy_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "定标插件已停用。"}
        body = payload if isinstance(payload, Mapping) else {}
        try:
            reference = float(body.get("reference_index"))
            second = float(body.get("second_index"))
            target = float(body.get("target_spacing"))
            if not (target > 0):
                raise ValueError("target_spacing 必须是正数。")
            zero_raw = body.get("zero_index")
            zero_index = None if zero_raw is None else float(zero_raw)
            unit = str(body.get("unit") or "")
            target_options = _target(body)
        except (TypeError, ValueError) as exc:
            return {"ok": False, "code": "invalid_params", "message": str(exc)}
        return _receipt_dict(
            runtime.apply_energy(
                reference,
                second,
                target,
                unit,
                zero_index=zero_index,
                **target_options,
                activate=bool(body.get("activate", True)),
                title=body.get("title") or None,
                as_new_source=bool(body.get("as_new_source", False)),
            )
        )

    def energy_zero_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "定标插件已停用。"}
        body = payload if isinstance(payload, Mapping) else {}
        try:
            zero_index = float(body.get("zero_index"))
        except (TypeError, ValueError):
            return {"ok": False, "code": "invalid_params", "message": "zero_index 必须是数值。"}
        try:
            target_options = _target(body)
        except ValueError as exc:
            return {"ok": False, "code": "invalid_params", "message": str(exc)}
        return _receipt_dict(
            runtime.apply_energy_zero(
                zero_index,
                **target_options,
                activate=bool(body.get("activate", True)),
                title=body.get("title") or None,
                as_new_source=bool(body.get("as_new_source", False)),
            )
        )

    def export_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "定标插件已停用。"}
        body = payload if isinstance(payload, Mapping) else {}
        path = str(body.get("path") or "").strip()
        if not path:
            return {"ok": False, "code": "invalid_params", "message": "缺少导出路径 path。"}
        try:
            snapshot = runtime._source_snapshot(page_id=body.get("page_id") or None)
        except Exception as exc:
            return {"ok": False, "code": "input_unavailable", "message": str(exc)}
        return _receipt_dict(runtime.export_calibrated(path, snapshot=snapshot))

    return (
        AgentToolContribution(
            tool_id="builtin.calibration:momentum_calibration",
            title="动量两点定标（Kx/Ky + K0）",
            description_plain="用两个 XY 切片逻辑点与目标物理间距统一缩放 Kx、Ky，可选独立零点 K0；默认原位更新当前数据源坐标，as_new_source=true 时另存为新的定标派生数据源。",
            handler=momentum_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    **target_fields,
                    "point_a": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                    "point_b": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                    "target_distance": {"type": "number"},
                    "unit": {"type": "string"},
                    "zero_point": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                    "activate": {"type": "boolean"},
                    "as_new_source": {"type": "boolean"},
                },
                "required": ["point_a", "point_b", "target_distance"],
                "additionalProperties": False,
            },
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("以 P1=(0,0)、P2=(1,2) 和实际间距 1.0 Å⁻¹ 定标动量轴",),
        ),
        AgentToolContribution(
            tool_id="builtin.calibration:momentum_zero",
            title="仅应用动量零点 K0",
            description_plain="只平移 Kx、Ky 使给定 K0 为零，保留当前比例与单位；默认原位更新，as_new_source=true 时另存为新的定标派生数据源。",
            handler=momentum_zero_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    **target_fields,
                    "zero_point": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                    "activate": {"type": "boolean"},
                    "as_new_source": {"type": "boolean"},
                },
                "required": ["zero_point"],
                "additionalProperties": False,
            },
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("把当前动量零点移到逻辑点 (1.0, 1.0)",),
        ),
        AgentToolContribution(
            tool_id="builtin.calibration:energy_calibration",
            title="能量两点定标（E1/E2 + E0）",
            description_plain="以两个能量参考逻辑索引与目标间距重新生成均匀能量轴，可选独立零点 E0；默认原位更新当前数据源坐标，as_new_source=true 时另存为新的定标派生数据源。",
            handler=energy_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    **target_fields,
                    "reference_index": {"type": "number"},
                    "second_index": {"type": "number"},
                    "target_spacing": {"type": "number"},
                    "unit": {"type": "string"},
                    "zero_index": {"type": "number"},
                    "activate": {"type": "boolean"},
                    "as_new_source": {"type": "boolean"},
                },
                "required": ["reference_index", "second_index", "target_spacing"],
                "additionalProperties": False,
            },
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("以 E1=1、E2=3 和间距 0.5 eV 定标能量轴",),
        ),
        AgentToolContribution(
            tool_id="builtin.calibration:energy_zero",
            title="仅应用能量零点 E0",
            description_plain="平移能量轴使 E0 为零。原位更新影响整个来源，独立派生用 as_new_source=true、activate=false，保留去噪须给 page_id 和 include_source_transforms=true。",
            handler=energy_zero_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    **target_fields,
                    "zero_index": {"type": "number"},
                    "activate": {"type": "boolean"},
                    "as_new_source": {"type": "boolean"},
                },
                "required": ["zero_index"],
                "additionalProperties": False,
            },
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("把当前能量零点移到逻辑索引 2.0",),
        ),
        AgentToolContribution(
            tool_id="builtin.calibration:export_calibrated",
            title="导出定标后的完整数据体",
            description_plain="把指定页所属来源的完整原始强度和最新坐标导出为 .npz 或 .mat 文件。导出派生结果须选择该派生来源的页面。",
            handler=export_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    "page_id": page_field,
                    "path": {"type": "string", "description": "已授权目录中的 .npz 或 .mat 简单文件名，不含目录"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            op_class=AuthorizationClass.EXPORT,
            examples=("导出指定来源的定标数据体到 calibrated.npz",),
        ),
        *runtime.delegation.tools,
    )


class CalibrationPlugin(BandScopePlugin):
    """随附定标插件：动量/能量两点定标入口、对话框与定标派生数据源。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._runtime: Optional[CalibrationRuntime] = None
        self._command_disposables: Dict[str, Any] = {}

    @property
    def runtime(self) -> Optional[CalibrationRuntime]:
        return self._runtime

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        workspace = ctx.get_service(CORE_WORKSPACE, required=False)
        data = ctx.get_service(CORE_DATA, required=False)
        canvas = ctx.get_service(CORE_CANVAS, required=False)
        shell = ctx.get_service(CORE_SHELL, required=False)
        runtime = CalibrationRuntime(
            ctx, workspace=workspace, data=data, canvas=canvas, shell=shell
        )
        runtime.solver_catalog.register_with_kernel(ctx)
        self._runtime = runtime
        register_runtime(ctx.instance_token, runtime)
        ctx.contribute(EXT_CANVAS_TOOLS, SliceCalibrationToolProvider(runtime.slice_controller))
        for contribution in _slot_contributions():
            ctx.contribute(EXT_UI_SLOTS, contribution)
        self._ensure_commands()
        ctx.subscribe("builtin.canvas.context_menu_requested", runtime.on_solver_menu_requested)
        ctx.subscribe("builtin.canvas.context_menu_closed", runtime.on_solver_menu_closed)
        try:
            ctx.subscribe(EVENT_KERNEL_PLUGIN_ACTIVATED, self._on_kernel_event)
            ctx.subscribe(EVENT_KERNEL_PLUGIN_RELOADED, self._on_kernel_event)
            ctx.subscribe(EVENT_WORKSPACE_FOCUS_CHANGED, runtime.slice_controller.on_workspace_focus_changed)
            ctx.subscribe(EVENT_WORKSPACE_PAGE_UPDATED, runtime.slice_controller.on_workspace_page_updated)
            ctx.subscribe("builtin.canvas.curve_zoom_changed", runtime.slice_controller.on_curve_zoom_changed)
        except Exception:
            pass
        for tool in make_agent_tools(runtime):
            ctx.contribute(EXT_AGENT_TOOLS, tool)

    def _on_kernel_event(self, _payload: Any = None) -> None:
        self._ensure_commands()

    def _ensure_commands(self) -> None:
        ctx, runtime = self._ctx, self._runtime
        if ctx is None or runtime is None:
            return
        try:
            shell = ctx.get_service(CORE_SHELL, required=False)
        except Exception:
            shell = None
        if shell is None:
            return
        def _open_momentum(**kwargs):
            return runtime.open_momentum_dialog(
                source_id=kwargs.get("source_id"),
                energy_index=kwargs.get("energy_index"),
                scan_index=kwargs.get("scan_index"),
                parent=kwargs.get("parent"),
            )

        def _open_energy(**kwargs):
            return runtime.open_energy_dialog(
                source_id=kwargs.get("source_id"),
                plane=kwargs.get("plane") or "XZ",
                normal_index=kwargs.get("normal_index"),
                scan_index=kwargs.get("scan_index"),
                parent=kwargs.get("parent"),
            )

        def _export_source(**kwargs):
            return runtime.export_source(
                source_id=kwargs.get("source_id"),
                path=kwargs.get("path"),
                parent=kwargs.get("parent"),
            )

        commands = (
            (COMMAND_OPEN_MOMENTUM, "打开 Kx / Ky 两点定标对话框", _open_momentum),
            (COMMAND_OPEN_ENERGY, "打开能量两点定标对话框", _open_energy),
            (COMMAND_EXPORT_SOURCE, "导出数据源完整定标数据体", _export_source),
            *((tool.command_id, tool.title, partial(runtime.delegation.execute, tool))
              for tool in runtime.delegation.tools),
        )
        for command_id, title, handler in commands:
            existing = self._command_disposables.pop(command_id, None)
            if existing is not None:
                try:
                    existing.release()
                except Exception:
                    pass
            try:
                disposable = shell.register_command(command_id, title, handler)
            except Exception:
                continue
            try:
                ctx.track(disposable)
            except Exception:
                pass
            self._command_disposables[command_id] = disposable

    def deactivate(self) -> None:
        for disposable in list(self._command_disposables.values()):
            try:
                disposable.release()
            except Exception:
                pass
        self._command_disposables.clear()
        runtime = self._runtime
        self._runtime = None
        ctx = self._ctx
        self._ctx = None
        if ctx is not None:
            unregister_runtime(ctx.instance_token)
        if runtime is not None:
            runtime.deactivate()

    def export_state(self) -> Optional[Dict[str, Any]]:
        return {"schema_version": 1}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        return None


_SLICE_2D_PAGE_KINDS = AXIS_SLICE_PAGE_KINDS + (PATH_SLICE_PAGE_KIND,)
_SLICE_SLOT_PAGE_KINDS = _SLICE_2D_PAGE_KINDS + CURVE_1D_PAGE_KINDS


def _slice_calibration_when(context: Any) -> bool:
    view_kind = str(getattr(context, "view_kind", "") or "")
    page_kind = str(getattr(context, "page_kind", "") or "")
    if view_kind == "2d":
        return bool(getattr(context, "has_source", False)) and page_kind in _SLICE_2D_PAGE_KINDS
    if view_kind == "1d":
        return page_kind in SINGLE_CURVE_PAGE_KINDS
    if view_kind == "custom":
        return page_kind in CURVE_COLLECTION_PAGE_KINDS
    return False


def _slice_calibration_enabled(context: Any) -> bool:
    page_kind = str(getattr(context, "page_kind", "") or "")
    if page_kind not in CURVE_1D_PAGE_KINDS:
        return True
    params = getattr(context, "page_params", None)
    axis_key = page_axis_key_from_params(page_kind, params)
    if axis_key is None:
        return True
    return axis_key == "E"


def _slot_contributions():
    return (
        SlotContribution(
            item_id=SLOT_SLICE_CALIBRATION,
            slot_id="canvas.floating_toolbar",
            anchor=AnchorSpec(relative_to="anchor:tool.axes", position="after"),
            order=50.0,
            when=VisibilityPredicate(
                view_kinds=("2d", "1d", "custom"),
                page_kinds=_SLICE_SLOT_PAGE_KINDS,
                predicate=_slice_calibration_when,
            ),
            enabled_when=VisibilityPredicate(predicate=_slice_calibration_enabled),
            widget_factory=create_slice_calibration_button,
        ),
        SlotContribution(
            item_id=SLOT_SOLVER,
            slot_id="canvas.context_menu",
            anchor=AnchorSpec(relative_to="anchor:ctx.analysis_submenu", position="after"),
            order=45.0,
            when=VisibilityPredicate(has_source=True),
            action_factory=create_solver_action,
        ),
    )
