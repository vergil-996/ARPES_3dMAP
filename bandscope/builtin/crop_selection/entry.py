# -*- coding: utf-8 -*-
"""`builtin.crop_selection` 插件入口与模块级 UI 贡献工厂。"""
from __future__ import annotations

from typing import Any, Mapping, Optional

from PyQt5.QtWidgets import QWidget

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_SHELL,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EVENT_WORKSPACE_VIEW_CLOSED,
    EXT_AGENT_TOOLS,
    EXT_CANVAS_TOOLS,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import AnchorSpec, SlotContribution, VisibilityPredicate

from bandscope.builtin.crop_selection.manager import CropSelectionManager
from bandscope.builtin.crop_selection.model import (
    CROP_ANCHOR_ID,
    CROP_ENABLED_VIEW_KINDS,
    CROP_TOOL_ID,
    CURVE_CROP_PAGE_KINDS,
    NEW_REGION_ITEM_ID,
    SELECTION_ANCHOR_ID,
    SELECTION_TOOL_ID,
)
from bandscope.builtin.crop_selection.service import (
    CROP_SELECTION_SERVICE,
    CropSelectionService,
)
from bandscope.builtin.crop_selection.tools import (
    CropToolProvider,
    SelectionToolProvider,
)

#: 注册到外壳命令表的命令 ID（也供 Agent 工具通过 command_id 调用）。
COMMAND_APPLY_CROP = "builtin.crop_selection:apply_crop"
COMMAND_APPLY_ERASE = "builtin.crop_selection:apply_erase"
COMMAND_LIST_SELECTIONS = "builtin.crop_selection:list_selections"
COMMAND_ADD_SELECTION = "builtin.crop_selection:add_selection"
COMMAND_UPDATE_SELECTION = "builtin.crop_selection:update_selection"
COMMAND_RENAME_SELECTION = "builtin.crop_selection:rename_selection"
COMMAND_REMOVE_SELECTION = "builtin.crop_selection:remove_selection"
COMMAND_CLEAR_SELECTIONS = "builtin.crop_selection:clear_selections"
COMMAND_ACTIVATE_SELECTION = "builtin.crop_selection:activate_selection"
COMMAND_DRAFT_SELECTIONS = "builtin.crop_selection:draft_selections"
COMMAND_COMMIT_DRAFT_SELECTIONS = "builtin.crop_selection:commit_draft_selections"
COMMAND_REMAP_SELECTIONS = "builtin.crop_selection:remap_selections"
COMMAND_RESTORE_SELECTIONS = "builtin.crop_selection:restore_selections"

#: 工具栏按钮对象名（离屏自测/验收用）。
CROP_BUTTON_OBJECT_NAME = "crop_selection_crop_button"
SELECTION_BUTTON_OBJECT_NAME = "crop_selection_selection_button"


def _find_manager(ctx: PluginContext) -> Optional[CropSelectionManager]:
    try:
        contributions = tuple(ctx.contributions(EXT_CANVAS_TOOLS))
    except Exception:
        return None
    for item in contributions:
        if getattr(item, "tool_id", None) in (CROP_TOOL_ID, SELECTION_TOOL_ID):
            manager = getattr(item, "manager", None)
            if manager is not None:
                return manager
    return None


def _on_toolbar_toggled(ctx: PluginContext, kind: str, checked: bool, button: Any) -> None:
    manager = _find_manager(ctx)
    if manager is None:
        try:
            blocked = button.blockSignals(True)
            try:
                button.setChecked(False)
            finally:
                button.blockSignals(blocked)
        except Exception:
            pass
        return
    try:
        manager.user_toggled_tool(kind, bool(checked), anchor_widget=button)
    except Exception:  # noqa: BLE001
        # 按钮槽里的异常会被 PyQt 升级为 qFatal：记日志并把按钮复位到工具真实状态。
        logger = getattr(ctx, "logger", None)
        if logger is not None:
            logger.exception("裁剪/框选工具条开关失败：%s", kind)
        try:
            manager._sync_buttons()
        except Exception:
            pass


def _configure_compact_button(
    button: Any,
    *,
    object_name: str,
    accessible_name: str,
    tooltip: str,
    icon_name: str,
    checkable: bool,
) -> Any:
    """1.x _configure_button：28×26、quiet、空文本、无障碍名/提示与 16px 图标。"""
    from PyQt5.QtCore import QSize, Qt
    import bandscope.ui.theme as theme

    button.setObjectName(object_name)
    button.setAccessibleName(accessible_name)
    button.setToolTip(tooltip)
    button.setProperty("compactIconButton", True)
    button.setText("")
    button.setCheckable(bool(checkable))
    button.setFocusPolicy(Qt.StrongFocus)
    theme.set_button_icon(button, icon_name, 16)
    button.setIconSize(QSize(16, 16))
    button.setFixedSize(28, 26)
    button.setCursor(Qt.PointingHandCursor)
    theme.style_push_button(button, "quiet")
    return button


def _make_compact_button(parent: Optional[QWidget], **kwargs: Any) -> Any:
    from bandscope.ui.ui_controls import ActionButton

    parent_widget = parent if isinstance(parent, QWidget) else None
    return _configure_compact_button(ActionButton(parent_widget), **kwargs)


def crop_toolbar_widget(parent: Optional[QWidget], ctx: PluginContext) -> QWidget:
    """模块级工厂：悬浮工具条 `anchor:tool.crop` 的裁剪开关按钮（1.x 28×26 quiet 图标）。"""
    button = _make_compact_button(
        parent,
        object_name=CROP_BUTTON_OBJECT_NAME,
        accessible_name="裁剪",
        tooltip="拖动曲线的两条竖线或图中的选框，在浮窗中确认裁剪。按 Esc 取消。",
        icon_name="ic_fluent_crop_regular",
        checkable=True,
    )
    button.setProperty("workspaceChecked", True)
    manager = _find_manager(ctx)
    if manager is not None:
        manager.register_button(CROP_TOOL_ID, button)
    button.toggled.connect(
        lambda checked, _ctx=ctx, _button=button: _on_toolbar_toggled(
            _ctx, "crop", bool(checked), _button
        )
    )
    return button


def selection_toolbar_widget(parent: Optional[QWidget], ctx: PluginContext) -> QWidget:
    """模块级工厂：悬浮工具条 `anchor:tool.selection` 的框选开关按钮（1.x 28×26 quiet 图标）。"""
    button = _make_compact_button(
        parent,
        object_name=SELECTION_BUTTON_OBJECT_NAME,
        accessible_name="框选范围",
        tooltip="框选范围",
        icon_name="ic_fluent_select_object_regular",
        checkable=True,
    )
    button.setProperty("workspaceChecked", True)
    manager = _find_manager(ctx)
    if manager is not None:
        manager.register_button(SELECTION_TOOL_ID, button)
    button.toggled.connect(
        lambda checked, _ctx=ctx, _button=button: _on_toolbar_toggled(
            _ctx, "selection", bool(checked), _button
        )
    )
    return button


def new_region_toolbar_widget(parent: Optional[QWidget], ctx: PluginContext) -> QWidget:
    """模块级工厂：框选次栏 `anchor:sel.new_region` 的「新增框选范围」按钮。"""
    button = _make_compact_button(
        parent,
        object_name="crop_selection_new_region_button",
        accessible_name="新增框选范围",
        tooltip="新增框选范围",
        icon_name="ic_fluent_add_regular",
        checkable=False,
    )

    def _add(_checked: bool = False, _ctx: PluginContext = ctx) -> None:
        manager = _find_manager(_ctx)
        if manager is None:
            return
        try:
            manager.menu_add_selection()
        except Exception:
            logger = getattr(_ctx, "logger", None)
            if logger is not None:
                logger.exception("新增框选范围失败")

    button.clicked.connect(_add)
    return button


# --------------------------------------------------------------------------- 可用性谓词

def _croppable_page(context: Any) -> bool:
    # 2.0 起路径切片页同样支持裁剪/框选；仍要求页面有数据源。
    return bool(getattr(context, "has_source", False))


def _crop_visible(context: Any) -> bool:
    return context.view_kind in CROP_ENABLED_VIEW_KINDS or context.page_kind in CURVE_CROP_PAGE_KINDS


def _crop_enabled(context: Any) -> bool:
    # 通用曲线快照可以独立存在，无需绑定体数据源。
    return context.page_kind in CURVE_CROP_PAGE_KINDS or (
        context.view_kind in CROP_ENABLED_VIEW_KINDS and _croppable_page(context)
    )


class CropSelectionPlugin(BandScopePlugin):
    """随附插件：注册裁剪/框选工具、工具条按钮、右键选区菜单、命令与 Agent 工具。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._manager: Optional[CropSelectionManager] = None
        self._providers: list = []

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        manager = CropSelectionManager(ctx, plugin_id=ctx.plugin_id)
        self._manager = manager
        self._service = CropSelectionService(manager, ctx)
        ctx.register_service(CROP_SELECTION_SERVICE, self._service, version="2.0")
        crop_provider = CropToolProvider(manager)
        selection_provider = SelectionToolProvider(manager)
        self._providers = [crop_provider, selection_provider]
        for provider in self._providers:
            ctx.contribute(EXT_CANVAS_TOOLS, provider)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_DELETED, manager.on_workspace_page_deleted)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_UPDATED, manager.on_workspace_page_updated)
        ctx.subscribe(EVENT_WORKSPACE_FOCUS_CHANGED, manager.on_workspace_focus_changed)
        ctx.subscribe(EVENT_WORKSPACE_VIEW_CLOSED, manager.on_workspace_view_closed)

        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=CROP_ANCHOR_ID,
                slot_id="canvas.floating_toolbar",
                order=10.0,
                when=VisibilityPredicate(predicate=_crop_visible),
                enabled_when=VisibilityPredicate(predicate=_crop_enabled),
                widget_factory=crop_toolbar_widget,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SELECTION_ANCHOR_ID,
                slot_id="canvas.floating_toolbar",
                order=20.0,
                when=VisibilityPredicate(view_kinds=CROP_ENABLED_VIEW_KINDS),
                enabled_when=VisibilityPredicate(view_kinds=CROP_ENABLED_VIEW_KINDS, has_source=True),
                widget_factory=selection_toolbar_widget,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=NEW_REGION_ITEM_ID,
                slot_id="canvas.selection_toolbar",
                anchor=AnchorSpec(relative_to="anchor:sel.new_region", position="after"),
                order=30.0,
                when=VisibilityPredicate(
                    tool_ids=(SELECTION_TOOL_ID,),
                    has_source=True,
                    view_kinds=CROP_ENABLED_VIEW_KINDS,
                    predicate=_croppable_page,
                ),
                enabled_when=VisibilityPredicate(
                    tool_ids=(SELECTION_TOOL_ID,),
                    has_source=True,
                    view_kinds=CROP_ENABLED_VIEW_KINDS,
                    predicate=_croppable_page,
                ),
                widget_factory=new_region_toolbar_widget,
            ),
        )
        # 1.x 右键不再呼出范围浮窗，也不常驻「裁剪 / 置空 / 新建选区 / 移除当前选区」
        # （G4-007）：裁剪 / 置空只在裁剪浮窗，「移除选区」只在框选浮窗，新增范围在次栏。
        # 因此本插件不向 canvas.context_menu 贡献任何动作。

        shell = None
        try:
            shell = ctx.get_service(CORE_SHELL, required=False)
        except Exception:
            shell = None
        if shell is not None:
            for command_id, title, handler in (
                (COMMAND_APPLY_CROP, "裁剪当前页", manager.command_apply_crop),
                (COMMAND_APPLY_ERASE, "置空当前页", manager.command_apply_erase),
                (COMMAND_LIST_SELECTIONS, "列出当前页框选", manager.command_list_selections),
                (COMMAND_ADD_SELECTION, "新建框选", manager.command_add_selection),
                (COMMAND_UPDATE_SELECTION, "修改框选", manager.command_update_selection),
                (COMMAND_RENAME_SELECTION, "重命名框选", manager.command_rename_selection),
                (COMMAND_REMOVE_SELECTION, "删除框选", manager.command_remove_selection),
                (COMMAND_CLEAR_SELECTIONS, "清空页面框选", manager.command_clear_selections),
                (COMMAND_ACTIVATE_SELECTION, "激活框选", manager.command_activate_selection),
                (COMMAND_DRAFT_SELECTIONS, "临时框选草稿", manager.command_draft_selections),
                (COMMAND_COMMIT_DRAFT_SELECTIONS, "提交临时框选草稿", manager.command_commit_draft_selections),
                (COMMAND_REMAP_SELECTIONS, "换算页面框选几何", manager.command_remap_selections),
                (COMMAND_RESTORE_SELECTIONS, "恢复页面框选几何", manager.command_restore_selections),
            ):
                try:
                    disposable = shell.register_command(command_id, title, handler)
                    ctx.track(disposable)
                except Exception:
                    logger = getattr(ctx, "logger", None)
                    if logger is not None:
                        logger.exception("注册裁剪/框选命令失败：%s", command_id)

        view_id_schema = {
            "type": "object",
            "properties": {"view_id": {"type": "string", "description": "目标视图 ID（省略时取活动视图）"}},
            "additionalProperties": False,
        }
        crop_bounds_schema = {
            "type": "object",
            "properties": {
                "view_id": {"type": "string", "description": "目标视图 ID（省略时取活动视图）"},
                "bounds": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 6,
                           "description": "可选显式裁剪/置空边界（2D 为 4 值，3D 为 6 值或搭配 full_axes）"},
                "full_axes": {"type": "array", "items": {"type": "string", "enum": ["X", "Y", "E"]}},
            },
            "additionalProperties": False,
        }
        for contribution in (
            AgentToolContribution(
                tool_id="builtin.crop_selection:apply_crop",
                title="裁剪当前页",
                description_plain="按当前范围或显式 bounds 裁剪页面，打开新的结果页。曲线页的所有曲线共用横轴区间。",
                command_id=COMMAND_APPLY_CROP,
                parameters_schema={
                    **crop_bounds_schema,
                    "properties": {
                        **crop_bounds_schema["properties"],
                        "bounds": {
                            **crop_bounds_schema["properties"]["bounds"],
                            "minItems": 2,
                            "description": "1D 为原始横轴 [下限,上限]，2D 为 4 值，3D 为 6 值或搭配 full_axes。",
                        },
                    },
                },
                op_class=AuthorizationClass.SENSITIVE,
                examples=("裁剪当前三维页",),
            ),
            AgentToolContribution(
                tool_id="builtin.crop_selection:apply_erase",
                title="置空当前页",
                description_plain="按裁剪工具当前的单盒范围（或显式 bounds）把活动页面内该区域的数据置空，并打开、聚焦新的结果页。",
                command_id=COMMAND_APPLY_ERASE,
                parameters_schema=crop_bounds_schema,
                op_class=AuthorizationClass.SENSITIVE,
                examples=("置空当前页中的噪声区域",),
            ),
            AgentToolContribution(
                tool_id="builtin.crop_selection:list_selections",
                title="列出当前页框选",
                description_plain="读取活动页面（或指定视图页面）的全部框选条目、编号、名称与几何。",
                command_id=COMMAND_LIST_SELECTIONS,
                parameters_schema=view_id_schema,
                op_class=AuthorizationClass.READ,
                examples=("查看当前页有哪些 Z 编号框选",),
            ),
            AgentToolContribution(
                tool_id="builtin.crop_selection:add_selection",
                title="新建框选",
                description_plain="新建一个或多个可编辑框选。须显式提供 bounds 或 batch_bounds；三维页须传完整 6 边界或显式 full_axes=['E']。不会裁剪数据。",
                command_id=COMMAND_ADD_SELECTION,
                parameters_schema={
                    **view_id_schema,
                    "properties": {
                        **view_id_schema["properties"],
                        "page_id": {"type": "string", "description": "批量时必填，须与视图一致"},
                        "revision": {"type": "string", "description": "批量时必填，取自 describe_page"},
                        "name": {"type": "string", "description": "单个框选的可选名称"},
                        "names": {
                            "type": "array", "items": {"type": "string"},
                            "description": "批量框选时与 batch_bounds 等长的可选名称列表",
                        },
                        "full_axes": {
                            "type": "array", "items": {"type": "string", "enum": ["X", "Y", "E"]},
                            "description": "显式声明取全范围的轴（例如三维页传 4 值 XY 边界时须显式传 ['E']）。",
                        },
                        "batch_bounds": {
                            "type": "array", "minItems": 1, "maxItems": 16,
                            "items": {"type": "array", "items": {"type": "number"},
                                      "minItems": 4, "maxItems": 6},
                            "description": "一次提交多个 bounds，须提供 view_id、page_id、revision，不与 bounds 混用。",
                        },
                        "bounds": {
                            "type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 6,
                            "description": "页面轴物理坐标：2D 为 4 值，3D 为 6 值 [X0,X1,Y0,Y1,E0,E1]（仅当 full_axes 含 'E' 时允许 4 值）。",
                        },
                    },
                },
                op_class=AuthorizationClass.SENSITIVE,
                examples=("在当前页新建一个显式三维框选",),
            ),
            AgentToolContribution(
                tool_id="builtin.crop_selection:draft_selections",
                title="临时框选预览草稿",
                description_plain="在临时草稿中增删改查、命名或激活选区（不修改正式页面选区与焦点），供叠图核对后再提交。",
                command_id=COMMAND_DRAFT_SELECTIONS,
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "op": {
                            "type": "string",
                            "enum": ["list", "add", "batch_add", "update", "rename", "remove", "activate", "clear"],
                            "description": "草稿操作类型，默认 list",
                        },
                        "view_id": {"type": "string", "description": "目标视图 ID"},
                        "page_id": {"type": "string", "description": "目标页面 ID"},
                        "selection_id": {"type": "integer", "minimum": 1, "description": "草稿选区编号"},
                        "name": {"type": "string", "description": "草稿选区名称"},
                        "names": {"type": "array", "items": {"type": "string"}},
                        "full_axes": {"type": "array", "items": {"type": "string", "enum": ["X", "Y", "E"]}},
                        "bounds": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 6},
                        "batch_bounds": {
                            "type": "array", "minItems": 1, "maxItems": 16,
                            "items": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 6},
                        },
                    },
                    "additionalProperties": False,
                },
                op_class=AuthorizationClass.READ,
                examples=("在临时草稿中试放三维选区并核对",),
            ),
            AgentToolContribution(
                tool_id="builtin.crop_selection:commit_draft_selections",
                title="提交临时框选草稿",
                description_plain="核对版本后将当前页全部临时选区草稿原子提交为正式选区（失败整批回滚）。",
                command_id=COMMAND_COMMIT_DRAFT_SELECTIONS,
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "view_id": {"type": "string", "description": "目标视图 ID"},
                        "page_id": {"type": "string", "description": "目标页面 ID"},
                        "revision": {"type": "string", "description": "取自 describe_page 的当前 revision"},
                    },
                    "required": ["view_id", "page_id", "revision"],
                    "additionalProperties": False,
                },
                op_class=AuthorizationClass.SENSITIVE,
                examples=("将已核对的临时框选草稿提交到正式页面",),
            ),
            AgentToolContribution(
                tool_id="builtin.crop_selection:update_selection",
                title="按编号修改框选",
                description_plain="按选区编号修改已有框选的边界与/或名称（支持 2D/3D 与 full_axes）。",
                command_id=COMMAND_UPDATE_SELECTION,
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "view_id": {"type": "string"},
                        "page_id": {"type": "string"},
                        "selection_id": {"type": "integer", "minimum": 1},
                        "bounds": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 6},
                        "full_axes": {"type": "array", "items": {"type": "string", "enum": ["X", "Y", "E"]}},
                        "name": {"type": "string"},
                    },
                    "required": ["selection_id"],
                    "additionalProperties": False,
                },
                op_class=AuthorizationClass.SENSITIVE,
                examples=("把 Z1 的能量范围调整为 95–120",),
            ),
            AgentToolContribution(
                tool_id="builtin.crop_selection:rename_selection",
                title="重命名框选",
                description_plain="按选区编号修改已有框选的名称。",
                command_id=COMMAND_RENAME_SELECTION,
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "view_id": {"type": "string"},
                        "page_id": {"type": "string"},
                        "selection_id": {"type": "integer", "minimum": 1},
                        "name": {"type": "string"},
                    },
                    "required": ["selection_id", "name"],
                    "additionalProperties": False,
                },
                op_class=AuthorizationClass.SENSITIVE,
                examples=("将 Z1 重命名为 K1",),
            ),
            AgentToolContribution(
                tool_id="builtin.crop_selection:remove_selection",
                title="删除框选",
                description_plain="按选区编号删除页面上的指定框选。",
                command_id=COMMAND_REMOVE_SELECTION,
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "view_id": {"type": "string"},
                        "page_id": {"type": "string"},
                        "selection_id": {"type": "integer", "minimum": 1},
                    },
                    "required": ["selection_id"],
                    "additionalProperties": False,
                },
                op_class=AuthorizationClass.SENSITIVE,
                examples=("删除多余的 Z7 框选",),
            ),
            AgentToolContribution(
                tool_id="builtin.crop_selection:clear_selections",
                title="清空页面框选",
                description_plain="清空指定页面的全部正式框选。",
                command_id=COMMAND_CLEAR_SELECTIONS,
                parameters_schema={
                    "type": "object",
                    "properties": {"view_id": {"type": "string"}, "page_id": {"type": "string"}},
                    "additionalProperties": False,
                },
                op_class=AuthorizationClass.SENSITIVE,
                examples=("清空当前页框选",),
            ),
            AgentToolContribution(
                tool_id="builtin.crop_selection:activate_selection",
                title="激活指定框选",
                description_plain="将页面上指定编号的框选设为活动框。",
                command_id=COMMAND_ACTIVATE_SELECTION,
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "view_id": {"type": "string"},
                        "page_id": {"type": "string"},
                        "selection_id": {"type": "integer", "minimum": 1},
                    },
                    "required": ["selection_id"],
                    "additionalProperties": False,
                },
                op_class=AuthorizationClass.SENSITIVE,
                examples=("激活 Z2 框选",),
            ),
        ):
            ctx.contribute(EXT_AGENT_TOOLS, contribution)

    def deactivate(self) -> None:
        service = getattr(self, "_service", None)
        self._service = None
        if service is not None:
            service.close()
        manager = self._manager
        self._manager = None
        self._ctx = None
        self._providers = []
        if manager is not None:
            manager.dispose()


__all__ = [
    "COMMAND_ADD_SELECTION",
    "COMMAND_APPLY_CROP",
    "COMMAND_APPLY_ERASE",
    "COMMAND_LIST_SELECTIONS",
    "COMMAND_REMAP_SELECTIONS",
    "COMMAND_RESTORE_SELECTIONS",
    "CROP_BUTTON_OBJECT_NAME",
    "CropSelectionPlugin",
    "SELECTION_BUTTON_OBJECT_NAME",
    "crop_toolbar_widget",
    "new_region_toolbar_widget",
    "selection_toolbar_widget",
]
