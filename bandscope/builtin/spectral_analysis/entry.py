# -*- coding: utf-8 -*-
"""builtin.spectral_analysis 插件入口：页型、锚点动作、命令与 Agent 工具。"""
from __future__ import annotations

from functools import partial
from typing import Any, Dict, Mapping, Optional

from PyQt5.QtCore import QSize, Qt
from PyQt5.QtGui import QColor, QIcon
from PyQt5.QtWidgets import QAction, QToolButton, QWidget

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
from .common import (
    can_create_edc_page,
    can_create_energy_dos_page,
    can_create_second_derivative_page,
    can_create_slice_dos_page,
    copy_curve_page_available,
    curve_ops_view_available,
    log_curve_page_available,
    paste_curve_page_available,
)
from .curve_pages import (
    CURVE_PAGES_SERVICE_ID,
    CURVE_PAGES_SERVICE_VERSION,
    CurvePagesService,
)
from .registry import register_runtime, runtime_for_context, unregister_runtime
from .runtime import SpectralRuntime
from .analysis_actions import analysis_tools, create_analysis_menu
from .analysis_tasks import AnalysisTasks

#: 框选工具 ID（跨插件只使用公开工具 ID，不导入 builtin.crop_selection）。
SELECTION_TOOL_ID = "builtin.crop_selection:selection"

__all__ = [
    "SpectralAnalysisPlugin",
    "create_copy_curve_action",
    "create_edc_action",
    "create_energy_dos_action",
    "create_log_curve_action",
    "create_paste_curve_action",
    "create_second_derivative_action",
    "create_second_derivative_card",
    "create_slice_dos_action",
]

SLOT_EDC = "builtin.spectral_analysis:edc"
SLOT_SLICE_DOS = "builtin.spectral_analysis:slice_dos"
SLOT_ENERGY_DOS = "builtin.spectral_analysis:energy_dos"
SLOT_SECOND_DERIVATIVE = "builtin.spectral_analysis:second_derivative"
SLOT_COPY_CURVE = "builtin.spectral_analysis:copy_curve"
SLOT_PASTE_CURVE = "builtin.spectral_analysis:paste_curve"
SLOT_LOG_CURVE = "builtin.spectral_analysis:log_curve"
SLOT_SECOND_DERIVATIVE_THRESHOLD = "builtin.spectral_analysis:second_derivative_threshold"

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


def _letter_icon(letter: str) -> QIcon:
    """1.x 字母工具图标（E / T）：内联 SVG，随主题文字色刷新。"""
    from bandscope.ui.fluent_icon import FluentIconEngine
    import bandscope.ui.theme as theme

    paths = {"E": "M11 3H5V13H11M5 8H10", "T": "M4 3H12M8 3V13"}
    color = QColor(theme.TEXT_2).name()
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
        f'<path d="{paths.get(letter, paths["E"])}" fill="none" stroke="{color}" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
        '</svg>'
    ).encode("utf-8")
    return QIcon(FluentIconEngine(svg))


def _selection_letter_button(parent: Optional[QWidget], ctx: Any, letter: str, name: str, callback: Any):
    """框选次栏字母按钮：1.x 28×26、quiet、空文本 + 无障碍名/提示。"""
    runtime = runtime_for_context(ctx)
    if runtime is None:
        return None
    from bandscope.ui.ui_controls import ActionButton
    import bandscope.ui.theme as theme

    button = ActionButton(parent if isinstance(parent, QWidget) else None)
    button.setProperty("compactIconButton", True)
    button.setText("")
    button.setAccessibleName(name)
    button.setToolTip(name)
    button.setProperty("iconLetter", letter)
    button.setIcon(_letter_icon(letter))
    button.setIconSize(QSize(16, 16))
    button.setFixedSize(28, 26)
    button.setCursor(Qt.PointingHandCursor)
    button.setFocusPolicy(Qt.StrongFocus)
    theme.style_push_button(button, "quiet")
    button.clicked.connect(lambda _checked=False, rt=runtime, cb=callback: cb(rt))
    return button


def create_edc_action(ctx):
    """canvas.selection_toolbar · anchor:sel.edc 的模块级按钮工厂（1.x 字母按钮 E）。"""
    return _selection_letter_button(None, ctx, "E", "生成 EDC", lambda rt: rt.create_edc())


def create_slice_dos_action(ctx):
    """canvas.selection_toolbar · anchor:sel.slice_dos 的模块级按钮工厂（1.x 字母按钮 T）。"""
    return _selection_letter_button(None, ctx, "T", "切片内强度积分", lambda rt: rt.create_slice_dos())


CANVAS_CONTEXT_MENU_TOPIC = "builtin.canvas.context_menu_requested"
CANVAS_CONTEXT_MENU_CLOSED_TOPIC = "builtin.canvas.context_menu_closed"


def _context_menu_hit_page_id(ctx: Any) -> Optional[str]:
    """右键菜单打开时，取被右键（命中）页面的 page_id；不在菜单上下文中返回 None。"""
    runtime = runtime_for_context(ctx)
    if runtime is None:
        return None
    getter = getattr(runtime, "context_menu_page_id", None)
    if not callable(getter):
        return None
    try:
        return getter()
    except Exception:
        return None


def create_energy_dos_action(ctx):
    """canvas.context_menu · anchor:ctx.analysis_submenu 的能级 DOS 动作（order 10.0）。"""
    page_id = _context_menu_hit_page_id(ctx)
    return _action(
        ctx,
        "能级态密度",
        "energy_dos",
        lambda rt, pid=page_id: rt.create_energy_dos(pid),
        tooltip="对当前三维或二维图沿能量轴求和",
    )


def _analysis_button(ctx, role: str, symbol: str, name: str, tooltip: str, run):
    """主栏按钮跨页面复用，只在点击时解析活动页。"""
    from bandscope.ui import theme

    runtime = runtime_for_context(ctx)
    if runtime is None:
        return None
    button = QToolButton()
    button.setObjectName(f"tool_{role}_button")
    button.setProperty("spectral_analysis_role", role)
    button.setProperty("buttonKind", "quiet")
    button.setAutoRaise(True)
    button.setFixedSize(28, 26)
    button.setCursor(Qt.PointingHandCursor)
    button.setText(symbol)
    button.setAccessibleName(name)
    button.setToolTip(tooltip)
    button.setStyleSheet(theme.tool_button_qss("quiet"))
    button.clicked.connect(lambda _checked=False: run(runtime))
    return button


def create_second_derivative_action(ctx):
    return _analysis_button(
        ctx, "second_derivative", "∂²", "二阶导",
        "二阶导（二维沿 E 轴，三维可选方向）",
        lambda rt: rt.create_second_derivative(),
    )


def create_second_derivative_card(parent, ctx):
    """sidebar.right.cards · 二阶导页内阈值卡片（仅 builtin:second_derivative 页可见）。"""
    from .widgets import SecondDerivativeThresholdCard

    runtime = runtime_for_context(ctx)
    try:
        workspace = ctx.get_service(CORE_WORKSPACE, required=False)
    except Exception:
        workspace = None
    card = SecondDerivativeThresholdCard(
        parent, runtime=runtime, workspace=workspace
    )

    def _on_workspace_event(payload=None):
        card.on_workspace_event(payload)

    try:
        ctx.subscribe(EVENT_WORKSPACE_PAGE_UPDATED, _on_workspace_event)
        ctx.subscribe(EVENT_WORKSPACE_FOCUS_CHANGED, _on_workspace_event)
    except Exception:
        pass
    def _dispose_on_destroyed(*_args, _card=card):
        _card.dispose()

    try:
        card.destroyed.connect(_dispose_on_destroyed)
    except Exception:
        pass
    return card


def create_copy_curve_action(ctx):
    """canvas.context_menu · anchor:ctx.curve_ops 的复制动作（1.x 文案，无可用曲线时省略）。"""
    runtime = runtime_for_context(ctx)
    page_id = _context_menu_hit_page_id(ctx)
    if runtime is None or not runtime.can_copy_curve(page_id):
        return None
    return _action(
        ctx,
        "复制",
        "copy_curve",
        lambda rt, pid=page_id: rt.copy_curve(pid),
        tooltip="复制当前单条 1D 曲线到曲线剪贴板",
    )


def create_paste_curve_action(ctx):
    """canvas.context_menu · anchor:ctx.curve_ops 的粘贴动作（1.x 文案，无有效剪贴板时省略）。"""
    runtime = runtime_for_context(ctx)
    page_id = _context_menu_hit_page_id(ctx)
    if runtime is None or not runtime.can_paste_curve(page_id):
        return None
    return _action(
        ctx,
        "粘贴",
        "paste_curve",
        lambda rt, pid=page_id: rt.paste_curve(pid),
        tooltip="把剪贴板曲线追加到当前 1D 曲线页",
    )


def create_log_curve_action(ctx):
    return _analysis_button(
        ctx, "log_curve", "log", "取对数", "取对数（log₁₀）",
        lambda rt: rt.apply_log_curve() if rt.can_log_curve() else None,
    )


# --------------------------------------------------------------------------- 可见性纯谓词

def _edc_enabled(context: Any) -> bool:
    return can_create_edc_page(context.page_kind, context.page_params)


def _slice_dos_enabled(context: Any) -> bool:
    return can_create_slice_dos_page(context.page_kind, context.page_params, context.scan_frames)


def _energy_dos_visible(context: Any) -> bool:
    return can_create_energy_dos_page(context.page_kind, context.page_params)


def _second_derivative_visible(context: Any) -> bool:
    return can_create_second_derivative_page(context.page_kind, context.page_params)


def _curve_ops_visible(context: Any) -> bool:
    return curve_ops_view_available(context.view_kind, context.page_kind)


def _copy_curve_visible(context: Any) -> bool:
    return copy_curve_page_available(context.view_kind, context.page_kind)


def _paste_curve_visible(context: Any) -> bool:
    return paste_curve_page_available(context.view_kind, context.page_kind)


def _log_curve_visible(context: Any) -> bool:
    return log_curve_page_available(context.view_kind, context.page_kind)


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
        axis = body.get("derivative_axis")
        axis_value = str(axis).strip().upper() if axis not in (None, "") else "E"
        return _receipt_payload(
            runtime.create_second_derivative(
                _page_id(body), derivative_axis=axis_value, threshold=threshold_value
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

    def compare_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "能谱分析插件已停用。"}
        body = payload if isinstance(payload, Mapping) else {}
        receipt = runtime.compare_curves(
            body.get("page_ids") or (),
            x_match_policy=body.get("x_match_policy"),
            title=body.get("title"),
        )
        out = _receipt_payload(receipt)
        if out.get("ok") and out.get("page_id"):
            desc = runtime.describe_curves(out["page_id"])
            if desc.get("ok"):
                out["curve_count"] = desc["curve_count"]
                out["curves"] = desc["curves"]
        return out

    def describe_curves_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "能谱分析插件已停用。"}
        return runtime.describe_curves(_page_id(payload))

    def threshold_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "能谱分析插件已停用。"}
        body = payload if isinstance(payload, Mapping) else {}
        try:
            val = float(body.get("threshold", 0.0))
        except (TypeError, ValueError):
            return {"ok": False, "code": "invalid_params", "message": "threshold 必须是数值。"}
        return _receipt_payload(runtime.set_second_derivative_threshold(val, page_id=_page_id(body)))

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
                    "derivative_axis": {
                        "type": "string",
                        "enum": ["X", "Y", "E"],
                        "description": "三维来源的求导方向（省略默认 E）",
                    },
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
        AgentToolContribution(
            tool_id="builtin.spectral_analysis:compare_curves",
            title="叠绘比较两条及以上 1D 曲线",
            description_plain="按 page_ids 直接叠绘两条及以上同类型 1D 曲线（如扫描曲线 slice_dos 或 EDC），生成 curve_comparison_1d 并返回轴与峰位摘要。",
            handler=compare_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    "page_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 2,
                        "maxItems": 16,
                        "description": "要叠绘比较的 1D 曲线页 ID 列表",
                    },
                    "x_match_policy": {"type": "string", "enum": ["shared", "per_curve"]},
                    "title": {"type": "string"},
                },
                "required": ["page_ids"],
                "additionalProperties": False,
            },
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("叠绘比较两条扫描曲线",),
        ),
        AgentToolContribution(
            tool_id="builtin.spectral_analysis:describe_curves",
            title="核对 1D 曲线轴与峰位摘要",
            description_plain="只读返回单曲线页或曲线比较页中每条曲线的标签、横轴单位、范围、有效点数与主峰位置。",
            handler=describe_curves_handler,
            parameters_schema=page_schema,
            op_class=AuthorizationClass.READ,
            examples=("核对比较页中两条扫描曲线的轴范围与峰位",),
        ),
        AgentToolContribution(
            tool_id="builtin.spectral_analysis:set_second_derivative_threshold",
            title="设置二阶导曲率阈值",
            description_plain="调整二阶导页面的曲率阈值。",
            handler=threshold_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    "page_id": {"type": "string"},
                    "threshold": {"type": "number"},
                },
                "required": ["threshold"],
                "additionalProperties": False,
            },
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("将当前二阶导页阈值调整为 0.1",),
        ),
    )


class SpectralAnalysisPlugin(BandScopePlugin):
    """随附能谱分析插件：9 个 1D/2D 结果页型、锚点动作、曲线剪贴板与 Agent 工具。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._runtime: Optional[SpectralRuntime] = None
        self._curve_pages: Optional[CurvePagesService] = None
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
        from .analyses import SpectralAnalysisCatalog

        runtime.analysis_catalog = SpectralAnalysisCatalog(ctx)
        runtime.analysis_catalog.register_with_kernel(ctx)
        # 投递对象须在激活时归属宿主线程，不能由首次后台调用决定线程归属。
        runtime.analysis_tasks = AnalysisTasks(runtime)
        self._runtime = runtime
        register_runtime(ctx.instance_token, runtime)
        self._curve_pages = CurvePagesService(ctx)
        ctx.register_service(
            CURVE_PAGES_SERVICE_ID,
            self._curve_pages,
            version=CURVE_PAGES_SERVICE_VERSION,
        )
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
            provider._ctx = ctx
            ctx.contribute(EXT_PAGE_TYPES, provider)
        for contribution in _slot_contributions():
            ctx.contribute(EXT_UI_SLOTS, contribution)
        self._ensure_commands()
        try:
            ctx.subscribe(EVENT_KERNEL_PLUGIN_ACTIVATED, self._on_kernel_event)
            ctx.subscribe(EVENT_KERNEL_PLUGIN_RELOADED, self._on_kernel_event)
        except Exception:
            pass
        try:
            ctx.subscribe(CANVAS_CONTEXT_MENU_TOPIC, runtime.on_context_menu_requested)
            ctx.subscribe(CANVAS_CONTEXT_MENU_CLOSED_TOPIC, runtime.on_context_menu_closed)
            ctx.subscribe("builtin.denoise.ancestors_synced", runtime.on_denoise_ancestors_synced)
        except Exception:
            pass
        for tool in (*make_agent_tools(runtime), *analysis_tools()):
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
                    kw.get("page_id"),
                    derivative_axis=kw.get("derivative_axis"),
                    threshold=float(kw.get("threshold", 0.0) or 0.0),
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
            *((tool.command_id, tool.title, partial(runtime.analysis_command, tool.command_id.split(":")[1]))
              for tool in analysis_tools()),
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
        self._curve_pages = None
        self._providers = {}

    def export_state(self) -> Optional[Dict[str, Any]]:
        return {"schema_version": 1}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        return None


def _slot_contributions():
    """E/T 进框选次栏，取对数与二阶导按页型进入主悬浮栏。"""
    return (
        SlotContribution(
            item_id=SLOT_EDC,
            slot_id="canvas.selection_toolbar",
            anchor=AnchorSpec(relative_to="anchor:sel.edc", position="after"),
            order=10.0,
            when=VisibilityPredicate(tool_ids=(SELECTION_TOOL_ID,)),
            enabled_when=VisibilityPredicate(
                has_source=True, predicate=_edc_enabled
            ),
            action_factory=create_edc_action,
        ),
        SlotContribution(
            item_id=SLOT_SLICE_DOS,
            slot_id="canvas.selection_toolbar",
            anchor=AnchorSpec(relative_to="anchor:sel.slice_dos", position="after"),
            order=20.0,
            when=VisibilityPredicate(tool_ids=(SELECTION_TOOL_ID,)),
            enabled_when=VisibilityPredicate(
                has_source=True, min_scan_frames=2, predicate=_slice_dos_enabled
            ),
            action_factory=create_slice_dos_action,
        ),
        SlotContribution(
            item_id=SLOT_ENERGY_DOS,
            slot_id="canvas.context_menu",
            anchor=AnchorSpec(relative_to="anchor:ctx.analysis_submenu", position="after"),
            order=10.0,
            when=VisibilityPredicate(predicate=_energy_dos_visible),
            action_factory=create_energy_dos_action,
        ),
        SlotContribution(
            item_id="builtin.spectral_analysis:external_analyses",
            slot_id="canvas.context_menu",
            anchor=AnchorSpec(relative_to="anchor:ctx.analysis_submenu", position="after"),
            order=20.0,
            when=VisibilityPredicate(view_kinds=("1d", "2d", "3d", "custom")),
            action_factory=create_analysis_menu,
        ),
        SlotContribution(
            item_id=SLOT_SECOND_DERIVATIVE,
            slot_id="canvas.floating_toolbar",
            anchor=AnchorSpec(relative_to="anchor:tool.export", position="before"),
            order=40.0,
            when=VisibilityPredicate(
                view_kinds=("2d", "3d"), has_source=True, predicate=_second_derivative_visible
            ),
            action_factory=create_second_derivative_action,
        ),
        SlotContribution(
            item_id=SLOT_COPY_CURVE,
            slot_id="canvas.context_menu",
            anchor=AnchorSpec(relative_to="anchor:ctx.curve_ops", position="after"),
            order=10.0,
            when=VisibilityPredicate(predicate=_copy_curve_visible),
            action_factory=create_copy_curve_action,
        ),
        SlotContribution(
            item_id=SLOT_PASTE_CURVE,
            slot_id="canvas.context_menu",
            anchor=AnchorSpec(relative_to="anchor:ctx.curve_ops", position="after"),
            order=20.0,
            when=VisibilityPredicate(predicate=_paste_curve_visible),
            action_factory=create_paste_curve_action,
        ),
        SlotContribution(
            item_id=SLOT_LOG_CURVE,
            slot_id="canvas.floating_toolbar",
            anchor=AnchorSpec(relative_to="anchor:tool.export", position="before"),
            order=30.0,
            when=VisibilityPredicate(predicate=_log_curve_visible),
            action_factory=create_log_curve_action,
        ),
        SlotContribution(
            item_id=SLOT_SECOND_DERIVATIVE_THRESHOLD,
            slot_id="sidebar.right.cards",
            order=50.0,
            when=VisibilityPredicate(page_kinds=("builtin:second_derivative",)),
            widget_factory=create_second_derivative_card,
        ),
    )
