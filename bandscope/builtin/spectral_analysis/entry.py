# -*- coding: utf-8 -*-
"""builtin.spectral_analysis 插件入口：页型、锚点动作、命令与 Agent 工具。"""
from __future__ import annotations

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
    EXT_AGENT_TOOLS,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import AnchorSpec, SlotContribution, VisibilityPredicate

from .providers import (
    CurveComparisonProvider,
    EdcCurveProvider,
    EnergyDosProvider,
    GenericCurveProvider,
    GenericCurvesProvider,
    GenericMap2DProvider,
    LogCurveProvider,
    SecondDerivativeProvider,
    SliceDosProvider,
)
from .registry import register_runtime, runtime_for_context, unregister_runtime
from .runtime import SpectralRuntime

__all__ = [
    "SpectralAnalysisPlugin",
    "create_copy_curve_action",
    "create_edc_action",
    "create_energy_dos_action",
    "create_log_curve_action",
    "create_paste_curve_action",
    "create_second_derivative_action",
    "create_slice_dos_action",
]

SLOT_EDC = "builtin.spectral_analysis:edc"
SLOT_SLICE_DOS = "builtin.spectral_analysis:slice_dos"
SLOT_ENERGY_DOS = "builtin.spectral_analysis:energy_dos"
SLOT_SECOND_DERIVATIVE = "builtin.spectral_analysis:second_derivative"
SLOT_COPY_CURVE = "builtin.spectral_analysis:copy_curve"
SLOT_PASTE_CURVE = "builtin.spectral_analysis:paste_curve"
SLOT_LOG_CURVE = "builtin.spectral_analysis:log_curve"

COMMAND_CREATE_EDC = "builtin.spectral_analysis:create_edc"
COMMAND_CREATE_SLICE_DOS = "builtin.spectral_analysis:create_slice_dos"
COMMAND_CREATE_ENERGY_DOS = "builtin.spectral_analysis:create_energy_dos"
COMMAND_CREATE_SECOND_DERIVATIVE = "builtin.spectral_analysis:create_second_derivative"
COMMAND_LOG_CURVE = "builtin.spectral_analysis:log_curve"
COMMAND_COPY_CURVE = "builtin.spectral_analysis:copy_curve"
COMMAND_PASTE_CURVE = "builtin.spectral_analysis:paste_curve"
COMMAND_SET_SECOND_DERIVATIVE_THRESHOLD = "builtin.spectral_analysis:set_second_derivative_threshold"


def _action(ctx: Any, text: str, role: str, callback: Any, *, tooltip: str = "") -> Any:
    runtime = runtime_for_context(ctx)
    if runtime is None:
        return None
    action = QAction(text)
    action.setProperty("spectral_analysis_role", role)
    action.setToolTip(tooltip or text)
    action.triggered.connect(lambda _checked=False, rt=runtime, cb=callback: cb(rt))
    return action


def create_edc_action(ctx):
    """canvas.floating_toolbar · anchor:tool.edc 的模块级动作工厂。"""
    return _action(
        ctx,
        "EDC",
        "edc",
        lambda rt: rt.create_edc(),
        tooltip="按当前三维或切片页计算 EDC 曲线",
    )


def create_slice_dos_action(ctx):
    """canvas.floating_toolbar · anchor:tool.slice_dos 的模块级动作工厂。"""
    return _action(
        ctx,
        "切片内强度积分",
        "slice_dos",
        lambda rt: rt.create_slice_dos(),
        tooltip="沿扫描轴逐帧积分当前切片内强度",
    )


def create_energy_dos_action(ctx):
    """canvas.context_menu · anchor:ctx.analysis_submenu 的能级 DOS 动作（order 10.0）。"""
    return _action(
        ctx,
        "能级态密度",
        "energy_dos",
        lambda rt: rt.create_energy_dos(),
        tooltip="对当前三维或二维图沿能量轴求和",
    )


def create_second_derivative_action(ctx):
    """canvas.context_menu · anchor:ctx.analysis_submenu 的二阶导动作（order 40.0）。"""
    return _action(
        ctx,
        "二阶导",
        "second_derivative",
        lambda rt: rt.create_second_derivative(),
        tooltip="对当前动量-能量图计算能量轴二阶导",
    )


def create_copy_curve_action(ctx):
    """canvas.context_menu · anchor:ctx.curve_ops 的复制曲线动作。"""
    return _action(
        ctx,
        "复制曲线",
        "copy_curve",
        lambda rt: rt.copy_curve(),
        tooltip="复制当前单条 1D 曲线到曲线剪贴板",
    )


def create_paste_curve_action(ctx):
    """canvas.context_menu · anchor:ctx.curve_ops 的粘贴曲线动作。"""
    return _action(
        ctx,
        "粘贴曲线",
        "paste_curve",
        lambda rt: rt.paste_curve(),
        tooltip="把剪贴板曲线追加到当前 1D 曲线比较页",
    )


def create_log_curve_action(ctx):
    """canvas.context_menu · anchor:ctx.curve_ops 的取对数动作。"""
    return _action(
        ctx,
        "取对数（log10）",
        "log_curve",
        lambda rt: rt.apply_log_curve(),
        tooltip="对当前 1D 曲线取 log10 并生成对数页",
    )


def _receipt_payload(receipt: Any) -> Dict[str, Any]:
    if receipt is None:
        return {"ok": False, "code": "input_unavailable", "message": "操作未执行。"}
    if hasattr(receipt, "to_dict"):
        try:
            return dict(receipt.to_dict())
        except Exception:
            pass
    if isinstance(receipt, Mapping):
        return dict(receipt)
    return {"ok": bool(getattr(receipt, "ok", False)), "code": str(getattr(receipt, "code", "")), "message": str(getattr(receipt, "message", ""))}


def make_agent_tools(runtime: Any):
    """构造能谱分析 Agent 工具贡献（handler 为普通可调用闭包）。"""

    def _healthy() -> bool:
        return runtime is not None and not bool(getattr(runtime, "_closed", False))

    def _page_id(payload: Optional[Mapping[str, Any]]) -> Optional[str]:
        body = payload if isinstance(payload, Mapping) else {}
        value = body.get("page_id")
        return str(value) if value else None

    def edc_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "能谱分析插件已停用。"}
        return _receipt_payload(runtime.create_edc(_page_id(payload)))

    def slice_dos_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "能谱分析插件已停用。"}
        return _receipt_payload(runtime.create_slice_dos(_page_id(payload)))

    def energy_dos_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "能谱分析插件已停用。"}
        return _receipt_payload(runtime.create_energy_dos(_page_id(payload)))

    def second_derivative_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "能谱分析插件已停用。"}
        body = payload if isinstance(payload, Mapping) else {}
        threshold = body.get("threshold", 0.0)
        try:
            threshold_value = float(threshold or 0.0)
        except (TypeError, ValueError):
            return {"ok": False, "code": "invalid_params", "message": "threshold 必须是数值。"}
        return _receipt_payload(
            runtime.create_second_derivative(
                _page_id(body), threshold=threshold_value
            )
        )

    def copy_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "能谱分析插件已停用。"}
        return runtime.copy_curve(_page_id(payload))

    def paste_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "能谱分析插件已停用。"}
        return _receipt_payload(runtime.paste_curve(_page_id(payload)))

    def log_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "能谱分析插件已停用。"}
        return _receipt_payload(runtime.apply_log_curve(_page_id(payload)))

    page_schema = {
        "type": "object",
        "properties": {
            "page_id": {"type": "string", "description": "来源页 ID（省略时取活动页）"}
        },
        "required": [],
        "additionalProperties": False,
    }
    empty_schema = {"type": "object", "properties": {}, "required": []}
    return (
        AgentToolContribution(
            tool_id="builtin.spectral_analysis:create_edc",
            title="生成 EDC 曲线",
            description_plain="按当前三维页或包含能量轴的二维页计算 EDC 曲线并登记 builtin:edc_curve 结果页。",
            handler=edc_handler,
            parameters_schema=page_schema,
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("为当前三维页生成 EDC 曲线",),
        ),
        AgentToolContribution(
            tool_id="builtin.spectral_analysis:create_slice_dos",
            title="切片内强度积分",
            description_plain="沿扫描轴逐帧积分当前切片内强度，登记 builtin:slice_dos 结果页。",
            handler=slice_dos_handler,
            parameters_schema=page_schema,
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("按当前切片生成逐帧积分曲线",),
        ),
        AgentToolContribution(
            tool_id="builtin.spectral_analysis:create_energy_dos",
            title="生成能级态密度",
            description_plain="对当前三维体或包含能量轴的二维图沿动量轴求和，登记 builtin:energy_dos 结果页。",
            handler=energy_dos_handler,
            parameters_schema=page_schema,
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("为当前页生成能级 DOS",),
        ),
        AgentToolContribution(
            tool_id="builtin.spectral_analysis:create_second_derivative",
            title="生成二阶导",
            description_plain="对当前动量-能量二维图计算能量轴二阶导，登记 builtin:second_derivative 结果页。",
            handler=second_derivative_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    "page_id": {"type": "string", "description": "来源页 ID（省略时取活动页）"},
                    "threshold": {"type": "number", "description": "曲率阈值，低于该值的值置零"},
                },
                "required": [],
                "additionalProperties": False,
            },
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("对当前二维图做能量二阶导",),
        ),
        AgentToolContribution(
            tool_id="builtin.spectral_analysis:copy_curve",
            title="复制 1D 曲线",
            description_plain="把当前可比较的单条 1D 曲线复制到插件曲线剪贴板。",
            handler=copy_handler,
            parameters_schema=page_schema,
            op_class=AuthorizationClass.READ,
            examples=("复制当前 EDC 曲线",),
        ),
        AgentToolContribution(
            tool_id="builtin.spectral_analysis:paste_curve",
            title="粘贴曲线到比较页",
            description_plain="把曲线剪贴板中的曲线追加到当前 1D 曲线页，生成 curve_comparison_1d 比较页。",
            handler=paste_handler,
            parameters_schema=page_schema,
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("把已复制曲线追加到当前曲线比较",),
        ),
        AgentToolContribution(
            tool_id="builtin.spectral_analysis:log_curve",
            title="对 1D 曲线取对数",
            description_plain="对当前 1D 曲线（或曲线比较页）取 log10 并登记 builtin:log_curve 结果页。",
            handler=log_handler,
            parameters_schema=page_schema,
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("对当前 EDC 取 log10",),
        ),
    )


class SpectralAnalysisPlugin(BandScopePlugin):
    """随附能谱分析插件：9 个 1D/2D 结果页型、锚点动作、曲线剪贴板与 Agent 工具。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._runtime: Optional[SpectralRuntime] = None
        self._providers: Dict[str, Any] = {}
        self._command_disposables: Dict[str, Any] = {}

    @property
    def runtime(self) -> Optional[SpectralRuntime]:
        return self._runtime

    @property
    def page_providers(self) -> Dict[str, Any]:
        return dict(self._providers)

    def provider(self, page_kind: str) -> Any:
        return self._providers.get(str(page_kind or ""))

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        workspace = ctx.get_service(CORE_WORKSPACE, required=False)
        data = ctx.get_service(CORE_DATA, required=False)
        canvas = ctx.get_service(CORE_CANVAS, required=False)
        shell = ctx.get_service(CORE_SHELL, required=False)
        runtime = SpectralRuntime(
            ctx, workspace=workspace, data=data, canvas=canvas, shell=shell
        )
        self._runtime = runtime
        register_runtime(ctx.instance_token, runtime)
        providers = (
            EdcCurveProvider(),
            SliceDosProvider(),
            EnergyDosProvider(),
            SecondDerivativeProvider(),
            CurveComparisonProvider(),
            LogCurveProvider(),
            GenericCurveProvider(),
            GenericCurvesProvider(),
            GenericMap2DProvider(),
        )
        self._providers = {provider.page_kind: provider for provider in providers}
        for provider in providers:
            ctx.contribute(EXT_PAGE_TYPES, provider)
        for contribution in _slot_contributions():
            ctx.contribute(EXT_UI_SLOTS, contribution)
        self._ensure_commands()
        try:
            ctx.subscribe(EVENT_KERNEL_PLUGIN_ACTIVATED, self._on_kernel_event)
            ctx.subscribe(EVENT_KERNEL_PLUGIN_RELOADED, self._on_kernel_event)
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
        commands = (
            (COMMAND_CREATE_EDC, "生成 EDC 曲线", lambda **kw: runtime.create_edc(kw.get("page_id"))),
            (COMMAND_CREATE_SLICE_DOS, "切片内强度积分", lambda **kw: runtime.create_slice_dos(kw.get("page_id"))),
            (COMMAND_CREATE_ENERGY_DOS, "生成能级态密度", lambda **kw: runtime.create_energy_dos(kw.get("page_id"))),
            (
                COMMAND_CREATE_SECOND_DERIVATIVE,
                "生成二阶导",
                lambda **kw: runtime.create_second_derivative(
                    kw.get("page_id"), threshold=float(kw.get("threshold", 0.0) or 0.0)
                ),
            ),
            (
                COMMAND_SET_SECOND_DERIVATIVE_THRESHOLD,
                "设置二阶导阈值",
                lambda **kw: runtime.set_second_derivative_threshold(
                    kw.get("page_id"), threshold=float(kw.get("threshold", 0.0) or 0.0)
                ),
            ),
            (COMMAND_LOG_CURVE, "对 1D 曲线取 log10", lambda **kw: runtime.apply_log_curve(kw.get("page_id"))),
            (COMMAND_COPY_CURVE, "复制 1D 曲线", lambda **kw: runtime.copy_curve(kw.get("page_id"))),
            (COMMAND_PASTE_CURVE, "粘贴曲线到比较页", lambda **kw: runtime.paste_curve(kw.get("page_id"))),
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
        self._providers = {}

    def export_state(self) -> Optional[Dict[str, Any]]:
        return {"schema_version": 1}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        return None


def _slot_contributions():
    return (
        SlotContribution(
            item_id=SLOT_EDC,
            slot_id="canvas.floating_toolbar",
            anchor=AnchorSpec(relative_to="anchor:tool.edc", position="after"),
            order=10.0,
            when=VisibilityPredicate(has_source=True),
            action_factory=create_edc_action,
        ),
        SlotContribution(
            item_id=SLOT_SLICE_DOS,
            slot_id="canvas.floating_toolbar",
            anchor=AnchorSpec(relative_to="anchor:tool.slice_dos", position="after"),
            order=10.0,
            when=VisibilityPredicate(has_source=True),
            action_factory=create_slice_dos_action,
        ),
        SlotContribution(
            item_id=SLOT_ENERGY_DOS,
            slot_id="canvas.context_menu",
            anchor=AnchorSpec(relative_to="anchor:ctx.analysis_submenu", position="after"),
            order=10.0,
            when=VisibilityPredicate(has_source=True),
            action_factory=create_energy_dos_action,
        ),
        SlotContribution(
            item_id=SLOT_SECOND_DERIVATIVE,
            slot_id="canvas.context_menu",
            anchor=AnchorSpec(relative_to="anchor:ctx.analysis_submenu", position="after"),
            order=40.0,
            when=VisibilityPredicate(has_source=True),
            action_factory=create_second_derivative_action,
        ),
        SlotContribution(
            item_id=SLOT_COPY_CURVE,
            slot_id="canvas.context_menu",
            anchor=AnchorSpec(relative_to="anchor:ctx.curve_ops", position="after"),
            order=10.0,
            when=VisibilityPredicate(has_source=True),
            action_factory=create_copy_curve_action,
        ),
        SlotContribution(
            item_id=SLOT_PASTE_CURVE,
            slot_id="canvas.context_menu",
            anchor=AnchorSpec(relative_to="anchor:ctx.curve_ops", position="after"),
            order=20.0,
            when=VisibilityPredicate(has_source=True),
            action_factory=create_paste_curve_action,
        ),
        SlotContribution(
            item_id=SLOT_LOG_CURVE,
            slot_id="canvas.context_menu",
            anchor=AnchorSpec(relative_to="anchor:ctx.curve_ops", position="after"),
            order=30.0,
            when=VisibilityPredicate(has_source=True),
            action_factory=create_log_curve_action,
        ),
    )
