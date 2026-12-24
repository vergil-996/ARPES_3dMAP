# -*- coding: utf-8 -*-
"""builtin.slicing 插件入口：页型、路径工具、工具条动作、底条与命令。"""
from __future__ import annotations

import math
from typing import Any, Dict, Mapping, Optional

from PyQt5.QtWidgets import QAction

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_COMPUTE,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_SHELL_THEME_CHANGED,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_CREATED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EVENT_WORKSPACE_VIEW_CLOSED,
    EXT_AGENT_TOOLS,
    EXT_CANVAS_TOOLS,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import AnchorSpec, SlotContribution, VisibilityPredicate
from bandscope.core.path_slice import PathSliceModel, draft_nodes

from .common import (
    COMMAND_GENERATE_PATH,
    COMMAND_SLICE_THREE,
    COMMAND_TOGGLE_PATH,
    MAX_PATH_NODES,
    MIN_PATH_NODES,
    PAGE_KIND_PATH_SLICE,
    PATH_BUTTON_NAME,
    PATH_TOOLTIP,
    SLICE_TOOLTIPS,
    SLOT_CTX_CLEAR_PATH,
    SLOT_CTX_EXIT_PATH_SELECTION,
    SLOT_CTX_GENERATE_PATH,
    SLOT_CTX_PATH_SHOW_GUIDES,
    SLOT_CTX_PATH_SHOW_LABELS,
    SLOT_CTX_UNDO_PATH,
    SLOT_PATH_SLICE,
    SLOT_PATH_STRIP,
    SLOT_SLICE_XY,
    SLOT_SLICE_XZ,
    SLOT_SLICE_YZ,
    can_use_path_source,
    is_3d_volume_state,
)
from .path_tool import PathToolProvider
from .registry import register_runtime, unregister_runtime, runtime_for_context
from .runtime import SlicingRuntime
from .strip import create_path_strip

__all__ = [
    "SlicingPlugin",
    "create_slice_xy_action",
    "create_slice_xz_action",
    "create_slice_yz_action",
    "create_path_slice_action",
    "create_path_strip",
]


def _compact_icon_button(parent, *, name: str, tooltip: str):
    """1.x 28×26 图标按钮：空文本、quiet 样式、无障碍名与 16px 图标。"""
    from PyQt5.QtCore import QSize, Qt
    from bandscope.ui.ui_controls import ActionButton
    import bandscope.ui.theme as theme

    button = ActionButton(parent)
    button.setProperty("compactIconButton", True)
    button.setText("")
    button.setAccessibleName(name)
    button.setToolTip(tooltip)
    button.setIconSize(QSize(16, 16))
    button.setFixedSize(28, 26)
    button.setCursor(Qt.PointingHandCursor)
    button.setFocusPolicy(Qt.StrongFocus)
    theme.style_push_button(button, "quiet")
    return button


def _preset_button(parent, *, text: str, tooltip: str):
    """XY、XZ、YZ 切片使用与普通工具相同的紧凑圆角按钮。"""
    from PyQt5.QtCore import Qt
    from bandscope.ui.ui_controls import ActionButton
    import bandscope.ui.theme as theme

    button = ActionButton(parent)
    button.setText(text)
    button.setAccessibleName(text)
    button.setToolTip(tooltip)
    button.setFixedSize(28, 26)
    button.setCursor(Qt.PointingHandCursor)
    button.setFocusPolicy(Qt.StrongFocus)
    button.setProperty("compactIconButton", True)
    theme.style_push_button(button, "quiet")
    return button


def _axis_action(ctx: Any, axis_index: int, text: str, tooltip: str):
    runtime = runtime_for_context(ctx)
    if runtime is None:
        return None
    button = _preset_button(None, text=text, tooltip=tooltip)
    button.setProperty("slicing_role", "slice")
    button.setObjectName(f"slicing_slice_{text.lower()}_button")
    button.clicked.connect(
        lambda _checked=False, idx=int(axis_index), rt=runtime: rt.create_axis_slice_from_action(idx)
    )
    return button


def create_slice_xy_action(ctx):
    """canvas.floating_toolbar · anchor:tool.slice_xy 的模块级按钮工厂（28×26 quiet）。"""
    return _axis_action(ctx, 2, "XY", SLICE_TOOLTIPS["xy"])


def create_slice_xz_action(ctx):
    """canvas.floating_toolbar · anchor:tool.slice_xz 的模块级按钮工厂（28×26 quiet）。"""
    return _axis_action(ctx, 1, "XZ", SLICE_TOOLTIPS["xz"])


def create_slice_yz_action(ctx):
    """canvas.floating_toolbar · anchor:tool.slice_yz 的模块级按钮工厂（28×26 quiet）。"""
    return _axis_action(ctx, 0, "YZ", SLICE_TOOLTIPS["yz"])



def create_path_slice_action(ctx):
    """canvas.floating_toolbar · anchor:tool.path_slice 的模块级路径按钮工厂（1.x 折线图标）。"""
    runtime = runtime_for_context(ctx)
    if runtime is None:
        return None
    import bandscope.ui.theme as theme

    button = _compact_icon_button(None, name=PATH_BUTTON_NAME, tooltip=PATH_TOOLTIP)
    button.setObjectName("slicing_path_button")
    button.setProperty("slicing_role", "path_toggle")
    button.setProperty("workspaceChecked", True)
    button.setCheckable(True)
    theme.set_button_icon(button, "ic_fluent_bezier_curve_square_regular", 16)
    button.clicked.connect(lambda _checked=False, rt=runtime: rt.toggle_path_tool())
    runtime.register_action(button)
    return button


# --------------------------------------------------------------------------- 画布右键菜单（canvas.context_menu）

def _valid_path_draft(nodes) -> bool:
    if len(nodes) < MIN_PATH_NODES or len(nodes) > MAX_PATH_NODES:
        return False
    return all(
        math.hypot(end.x - start.x, end.y - start.y) > 1e-12
        for start, end in zip(nodes, nodes[1:])
    )


def _draft_menu_state(ctx):
    runtime = runtime_for_context(ctx)
    if runtime is None:
        return None
    view_id = str(getattr(runtime, "context_menu_view_id", "") or "")
    if not view_id:
        view = runtime.active_view()
        view_id = str(getattr(view, "view_id", "") or "") if view is not None else ""
    if not view_id or not runtime.path_tool_active(view_id):
        return None
    page = runtime.page_for_reference(view_id=view_id)
    if page is None:
        return None
    if str(getattr(page, "page_kind", "") or "") == PAGE_KIND_PATH_SLICE:
        return None
    return runtime, page, list(draft_nodes(runtime.params_for(page)))


def _path_page_menu_state(ctx):
    runtime = runtime_for_context(ctx)
    if runtime is None:
        return None
    page = None
    pid = str(getattr(runtime, "context_menu_page_id", "") or "")
    vid = str(getattr(runtime, "context_menu_view_id", "") or "")
    if pid or vid:
        page = runtime.page_for_reference(page_id=pid or None, view_id=vid or None)
    if page is None:
        page = runtime.active_page()
    if page is None or str(getattr(page, "page_kind", "") or "") != PAGE_KIND_PATH_SLICE:
        return None
    return runtime, page, PathSliceModel.from_params(runtime.params_for(page))


def create_ctx_generate_path_action(ctx):
    """canvas.context_menu · anchor:ctx.selection 的「生成路径切片」动作。"""

    state = _draft_menu_state(ctx)
    if state is None:
        return None
    runtime, _page, nodes = state
    action = QAction("生成路径切片")
    action.setObjectName(SLOT_CTX_GENERATE_PATH)
    action.setProperty("slicing_role", "ctx_generate_path")
    action.setEnabled(bool(_valid_path_draft(nodes)))
    action.triggered.connect(lambda _checked=False, rt=runtime: rt.generate_path_slice())
    return action


def create_ctx_undo_path_action(ctx):
    """canvas.context_menu · anchor:ctx.selection 的「撤销上一点」动作。"""

    state = _draft_menu_state(ctx)
    if state is None:
        return None
    runtime, _page, nodes = state
    action = QAction("撤销上一点")
    action.setObjectName(SLOT_CTX_UNDO_PATH)
    action.setProperty("slicing_role", "ctx_undo_path")
    action.setEnabled(bool(nodes))
    action.triggered.connect(lambda _checked=False, rt=runtime: rt.undo_last())
    return action


def create_ctx_clear_path_action(ctx):
    """canvas.context_menu · anchor:ctx.selection 的「清除所有选点」动作。"""

    state = _draft_menu_state(ctx)
    if state is None:
        return None
    runtime, _page, nodes = state
    action = QAction("清除所有选点")
    action.setObjectName(SLOT_CTX_CLEAR_PATH)
    action.setProperty("slicing_role", "ctx_clear_path")
    action.setEnabled(bool(nodes))
    action.triggered.connect(lambda _checked=False, rt=runtime: rt.clear_all())
    return action


def create_ctx_exit_path_selection_action(ctx):
    """canvas.context_menu · anchor:ctx.selection 的「退出选点」动作。"""

    state = _draft_menu_state(ctx)
    if state is None:
        return None
    runtime, _page, _nodes = state
    action = QAction("退出选点")
    action.setObjectName(SLOT_CTX_EXIT_PATH_SELECTION)
    action.setProperty("slicing_role", "ctx_exit_path_selection")
    action.setProperty("bandscopeSeparatorBefore", True)
    action.triggered.connect(lambda _checked=False, rt=runtime: rt.toggle_path_tool())
    return action


def create_ctx_path_show_guides_action(ctx):
    """canvas.context_menu · anchor:ctx.selection 的「显示竖虚线」开关。"""

    state = _path_page_menu_state(ctx)
    if state is None:
        return None
    runtime, page, model = state
    action = QAction("显示竖虚线")
    action.setObjectName(SLOT_CTX_PATH_SHOW_GUIDES)
    action.setProperty("slicing_role", "ctx_path_show_guides")
    action.setCheckable(True)
    action.setChecked(bool(model.show_guides))
    action.triggered.connect(
        lambda checked=False, rt=runtime, pg=page: rt.set_path_annotations(
            show_guides=bool(checked), page=pg
        )
    )
    return action


def create_ctx_path_show_labels_action(ctx):
    """canvas.context_menu · anchor:ctx.selection 的「显示点名」开关。"""

    state = _path_page_menu_state(ctx)
    if state is None:
        return None
    runtime, page, model = state
    action = QAction("显示点名")
    action.setObjectName(SLOT_CTX_PATH_SHOW_LABELS)
    action.setProperty("slicing_role", "ctx_path_show_labels")
    action.setCheckable(True)
    action.setChecked(bool(model.show_labels))
    action.triggered.connect(
        lambda checked=False, rt=runtime, pg=page: rt.set_path_annotations(
            show_labels=bool(checked), page=pg
        )
    )
    return action


def build_path_context_menu_contributions():
    """路径选点草稿与路径页标注的右键菜单贡献（挂 anchor:ctx.selection）。"""

    from .common import TOOL_PATH_SLICE

    anchor = AnchorSpec(relative_to="anchor:ctx.selection", position="after")
    draft_when = VisibilityPredicate(has_source=True, tool_ids=(TOOL_PATH_SLICE,))
    path_page_when = VisibilityPredicate(page_kinds=(PAGE_KIND_PATH_SLICE,))
    return (
        SlotContribution(
            item_id=SLOT_CTX_GENERATE_PATH,
            slot_id="canvas.context_menu",
            anchor=anchor,
            order=10.0,
            when=draft_when,
            action_factory=create_ctx_generate_path_action,
        ),
        SlotContribution(
            item_id=SLOT_CTX_UNDO_PATH,
            slot_id="canvas.context_menu",
            anchor=anchor,
            order=20.0,
            when=draft_when,
            action_factory=create_ctx_undo_path_action,
        ),
        SlotContribution(
            item_id=SLOT_CTX_CLEAR_PATH,
            slot_id="canvas.context_menu",
            anchor=anchor,
            order=30.0,
            when=draft_when,
            action_factory=create_ctx_clear_path_action,
        ),
        SlotContribution(
            item_id=SLOT_CTX_EXIT_PATH_SELECTION,
            slot_id="canvas.context_menu",
            anchor=anchor,
            order=40.0,
            when=draft_when,
            action_factory=create_ctx_exit_path_selection_action,
        ),
        SlotContribution(
            item_id=SLOT_CTX_PATH_SHOW_GUIDES,
            slot_id="canvas.context_menu",
            anchor=anchor,
            order=50.0,
            when=path_page_when,
            action_factory=create_ctx_path_show_guides_action,
        ),
        SlotContribution(
            item_id=SLOT_CTX_PATH_SHOW_LABELS,
            slot_id="canvas.context_menu",
            anchor=anchor,
            order=60.0,
            when=path_page_when,
            action_factory=create_ctx_path_show_labels_action,
        ),
    )


def _not_home_sliced(context: Any) -> bool:
    return is_3d_volume_state(context.page_kind, context.page_params)


def _path_source_available(context: Any) -> bool:
    return can_use_path_source(
        context.page_kind, context.page_params, bool(context.has_source)
    )


class SlicingPlugin(BandScopePlugin):
    """随附切片插件：轴积分/路径切片页型、路径工具、工具条动作与底条。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._runtime: Optional[SlicingRuntime] = None

    @property
    def runtime(self) -> Optional[SlicingRuntime]:
        return self._runtime

    @property
    def tool(self):
        return self._runtime.tool if self._runtime is not None else None

    @property
    def axis_provider(self):
        return self._runtime.axis_provider if self._runtime is not None else None

    @property
    def axis_crop_provider(self):
        return self._runtime.axis_crop_provider if self._runtime is not None else None

    @property
    def path_provider(self):
        return self._runtime.path_provider if self._runtime is not None else None

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        workspace = ctx.get_service(CORE_WORKSPACE, required=False)
        data = ctx.get_service(CORE_DATA, required=False)
        canvas = ctx.get_service(CORE_CANVAS, required=False)
        shell = ctx.get_service(CORE_SHELL, required=False)
        compute = ctx.get_service(CORE_COMPUTE, required=False)
        runtime = SlicingRuntime(
            ctx,
            workspace=workspace,
            data=data,
            canvas=canvas,
            shell=shell,
            compute=compute,
        )
        self._runtime = runtime
        runtime.sampler_catalog.register_with_kernel(ctx)
        register_runtime(ctx.instance_token, runtime)
        for provider in (runtime.axis_provider, runtime.axis_crop_provider, runtime.path_provider):
            ctx.contribute(EXT_PAGE_TYPES, provider)
        ctx.contribute(EXT_CANVAS_TOOLS, PathToolProvider(runtime))
        for item_id, anchor_id, factory in (
            (SLOT_SLICE_XY, "anchor:tool.slice_xy", create_slice_xy_action),
            (SLOT_SLICE_XZ, "anchor:tool.slice_xz", create_slice_xz_action),
            (SLOT_SLICE_YZ, "anchor:tool.slice_yz", create_slice_yz_action),
        ):
            ctx.contribute(
                EXT_UI_SLOTS,
                SlotContribution(
                    item_id=item_id,
                    slot_id="canvas.floating_toolbar",
                    anchor=AnchorSpec(relative_to=anchor_id, position="after"),
                    order=10.0,
                    when=VisibilityPredicate(
                        view_kinds=("3d",), predicate=_not_home_sliced
                    ),
                    enabled_when=VisibilityPredicate(
                        view_kinds=("3d",), predicate=_not_home_sliced
                    ),
                    action_factory=factory,
                ),
            )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_PATH_SLICE,
                slot_id="canvas.floating_toolbar",
                anchor=AnchorSpec(relative_to="anchor:tool.path_slice", position="after"),
                order=20.0,
                when=VisibilityPredicate(
                    view_kinds=("2d", "3d"), predicate=_path_source_available
                ),
                enabled_when=VisibilityPredicate(
                    view_kinds=("2d", "3d"), predicate=_path_source_available
                ),
                action_factory=create_path_slice_action,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_PATH_STRIP,
                slot_id="canvas.bottom_bar",
                anchor=AnchorSpec(relative_to="anchor:bottom.path_strip", position="after"),
                order=10.0,
                when=VisibilityPredicate(page_kinds=("builtin:path_slice",)),
                widget_factory=create_path_strip,
            ),
        )
        for contribution in build_path_context_menu_contributions():
            ctx.contribute(EXT_UI_SLOTS, contribution)
        if shell is not None:
            def _slice_three(**kwargs):
                page = None
                source_page_id = kwargs.get("source_page_id")
                if source_page_id and runtime.workspace is not None:
                    page = runtime.workspace.get_page(str(source_page_id))
                return runtime.create_axis_slice((2, 1, 0), source_page=page)

            def _slice_axis(**kwargs):
                axis_name = str(kwargs.get("axis") or "XY").strip().upper()
                axis_map = {"XY": 2, "XZ": 1, "YZ": 0}
                if axis_name not in axis_map:
                    return {"ok": False, "code": "invalid_params", "message": "axis 必须是 XY、XZ 或 YZ。"}
                page = None
                source_page_id = kwargs.get("source_page_id")
                if source_page_id and runtime.workspace is not None:
                    page = runtime.workspace.get_page(str(source_page_id))
                receipts = runtime.create_axis_slice((axis_map[axis_name],), source_page=page)
                first = receipts[0] if isinstance(receipts, (list, tuple)) and receipts else receipts
                if first is None:
                    return {"ok": False, "code": "action_failed", "message": "无法生成单轴切片。"}
                out = first.to_dict() if hasattr(first, "to_dict") else {"ok": bool(getattr(first, "ok", False)), "page_id": getattr(first, "page_id", None)}
                out["axis"] = axis_name
                return out

            def _generate_path(**kwargs):
                page = None
                source_page_id = kwargs.get("source_page_id")
                if source_page_id and runtime.workspace is not None:
                    page = runtime.workspace.get_page(str(source_page_id))
                nodes = kwargs.get("nodes")
                receipt = runtime.generate_path_slice(
                    source_page=page,
                    nodes=nodes,
                    thickness=kwargs.get("thickness", 0.0),
                    show_guides=kwargs.get("show_guides", True),
                    show_labels=kwargs.get("show_labels", True),
                    title=kwargs.get("title"),
                )
                if receipt is None:
                    return {"ok": False, "code": "invalid_params", "message": "无法生成路径切片，请核对来源 XY 页与节点坐标。"}
                out = receipt.to_dict() if hasattr(receipt, "to_dict") else {"ok": bool(getattr(receipt, "ok", False)), "page_id": getattr(receipt, "page_id", None)}
                resolved_source = page if page is not None else runtime.active_page()
                if out.get("ok") and out.get("page_id") and runtime.workspace is not None:
                    created_page = runtime.workspace.get_page(str(out["page_id"]))
                    params = dict(getattr(created_page, "provenance", {}).get("params") or {}) if created_page is not None else {}
                    raw_nodes = params.get("path_nodes") or params.get("nodes") or []
                    endpoints = [
                        {"x": float(n["x"]), "y": float(n["y"]), "label": str(n.get("label") or "")}
                        for n in raw_nodes
                        if isinstance(n, dict) and "x" in n and "y" in n
                    ]
                    if not endpoints and isinstance(nodes, list):
                        for idx, n in enumerate(nodes, 1):
                            if isinstance(n, dict) and "x" in n and "y" in n:
                                endpoints.append({"x": float(n["x"]), "y": float(n["y"]), "label": str(n.get("label") or f"P{idx}")})
                            elif isinstance(n, (list, tuple)) and len(n) >= 2:
                                endpoints.append({"x": float(n[0]), "y": float(n[1]), "label": f"P{idx}"})
                    direction = None
                    if len(endpoints) >= 2:
                        dx = endpoints[-1]["x"] - endpoints[0]["x"]
                        dy = endpoints[-1]["y"] - endpoints[0]["y"]
                        import math
                        length = math.hypot(dx, dy)
                        direction = {
                            "dx": dx, "dy": dy, "length": length,
                            "unit_vector": [dx / length, dy / length] if length > 0 else [0.0, 0.0],
                            "angle_deg": math.degrees(math.atan2(dy, dx)),
                        }
                    out.update({
                        "source_page_id": str(getattr(resolved_source, "page_id", "") or source_page_id or ""),
                        "endpoints": endpoints,
                        "direction": direction,
                        "result_axes": ["k_path", "E"],
                    })
                return out

            def _toggle_path(**_kwargs):
                return runtime.toggle_path_tool()

            for command_id, title, handler in (
                (COMMAND_SLICE_THREE, "生成 XY/XZ/YZ 三向切片", _slice_three),
                ("builtin.slicing:create_axis_slice", "生成单轴切片", _slice_axis),
                (COMMAND_GENERATE_PATH, "由折线选点生成路径切片", _generate_path),
                (COMMAND_TOGGLE_PATH, "开启/退出折线路径选点", _toggle_path),
            ):
                try:
                    disposable = shell.register_command(command_id, title, handler)
                    ctx.track(disposable)
                except Exception:
                    pass
        path_schema = {
            "type": "object",
            "properties": {
                "source_page_id": {
                    "type": "string",
                    "description": "三维来源页 ID（省略时取活动页）",
                }
            },
            "additionalProperties": False,
        }
        for tool in (
            AgentToolContribution(
                tool_id="builtin.slicing:slice_three_directions",
                title="生成 XY/XZ/YZ 三向切片",
                description_plain="按当前三维来源页一次性生成 XY、XZ、YZ 三个轴积分切片页。",
                command_id=COMMAND_SLICE_THREE,
                parameters_schema=path_schema,
                op_class=AuthorizationClass.PROJECT_EDIT,
                examples=("为当前三维页生成三向切片",),
            ),
            AgentToolContribution(
                tool_id="builtin.slicing:create_axis_slice",
                title="生成单轴切片",
                description_plain="按三维来源页生成指定方向（XY、XZ 或 YZ）的单个轴积分切片页。",
                command_id="builtin.slicing:create_axis_slice",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "axis": {"type": "string", "enum": ["XY", "XZ", "YZ"], "description": "切片方向：XY/XZ/YZ"},
                        "source_page_id": {"type": "string", "description": "三维来源页 ID（省略时取活动页）"},
                    },
                    "required": ["axis"],
                    "additionalProperties": False,
                },
                op_class=AuthorizationClass.PROJECT_EDIT,
                examples=("为当前三维页生成 XY 切片",),
            ),
            AgentToolContribution(
                tool_id="builtin.slicing:generate_path_slice",
                title="由物理坐标或草稿生成 E–k 路径切片",
                description_plain="传入两个及以上物理坐标 nodes（或使用当前 XY 二维页草稿）直接生成 E–k 路径切片页，并返回源页、端点、方向与结果轴。",
                command_id=COMMAND_GENERATE_PATH,
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "source_page_id": {"type": "string", "description": "XY 二维来源页 ID（省略时取活动页）"},
                        "nodes": {
                            "type": "array",
                            "minItems": 2,
                            "maxItems": 64,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "x": {"type": "number"},
                                    "y": {"type": "number"},
                                    "label": {"type": "string"},
                                },
                                "required": ["x", "y"],
                                "additionalProperties": False,
                            },
                            "description": "物理坐标节点列表 [{x, y, label?}, ...]，空白草稿也可直接生成。",
                        },
                        "thickness": {"type": "number", "minimum": 0, "description": "积分厚度（物理单位，默认 0）"},
                        "show_guides": {"type": "boolean"},
                        "show_labels": {"type": "boolean"},
                        "title": {"type": "string"},
                    },
                    "required": [],
                    "additionalProperties": False,
                },
                op_class=AuthorizationClass.PROJECT_EDIT,
                examples=("在 XY 切片上按两个物理坐标生成 E–k 路径切片",),
            ),
            AgentToolContribution(
                tool_id="builtin.slicing:toggle_path_selection",
                title="开启或退出折线路径选点",
                description_plain="在当前二维视图上切换折线路径选点工具的激活状态。",
                command_id=COMMAND_TOGGLE_PATH,
                parameters_schema={"type": "object", "properties": {}, "required": []},
                op_class=AuthorizationClass.PROJECT_EDIT,
                examples=("开启当前页的路径选点",),
            ),
        ):
            ctx.contribute(EXT_AGENT_TOOLS, tool)
        ctx.subscribe(EVENT_WORKSPACE_FOCUS_CHANGED, runtime._on_workspace_focus)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_CREATED, runtime._on_workspace_page_created)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_UPDATED, runtime._on_workspace_page_updated)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_DELETED, runtime._on_workspace_page_deleted)
        ctx.subscribe(EVENT_WORKSPACE_VIEW_CLOSED, runtime._on_workspace_view_closed)
        ctx.subscribe(EVENT_SHELL_THEME_CHANGED, runtime._on_theme_changed)
        ctx.subscribe("builtin.canvas.context_menu_requested", runtime._on_context_menu_requested)
        ctx.subscribe("builtin.canvas.context_menu_closed", runtime._on_context_menu_closed)
        ctx.subscribe("builtin.denoise.ancestors_synced", runtime._on_denoise_ancestors_synced)

    def deactivate(self) -> None:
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
