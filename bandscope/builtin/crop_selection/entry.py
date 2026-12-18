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
    CROP_VISIBLE_VIEW_KINDS,
    NEW_REGION_ITEM_ID,
    PATH_SLICE_PAGE_KIND,
    SELECTION_ANCHOR_ID,
    SELECTION_TOOL_ID,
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
        tooltip="开启裁剪：在画布上拖动选区；浮窗里选「裁剪」或「置空」；Esc 退出裁剪模式",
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
    return str(getattr(context, "page_kind", "") or "") != PATH_SLICE_PAGE_KIND


def _crop_visible_predicate() -> VisibilityPredicate:
    return VisibilityPredicate(view_kinds=CROP_VISIBLE_VIEW_KINDS)


def _crop_enabled_predicate() -> VisibilityPredicate:
    return VisibilityPredicate(
        has_source=True,
        view_kinds=CROP_ENABLED_VIEW_KINDS,
        predicate=_croppable_page,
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
        crop_provider = CropToolProvider(manager)
        selection_provider = SelectionToolProvider(manager)
        self._providers = [crop_provider, selection_provider]
        for provider in self._providers:
            ctx.contribute(EXT_CANVAS_TOOLS, provider)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_DELETED, manager.on_workspace_page_deleted)
        ctx.subscribe(EVENT_WORKSPACE_FOCUS_CHANGED, manager.on_workspace_focus_changed)
        ctx.subscribe(EVENT_WORKSPACE_VIEW_CLOSED, manager.on_workspace_view_closed)

        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=CROP_ANCHOR_ID,
                slot_id="canvas.floating_toolbar",
                order=10.0,
                when=_crop_visible_predicate(),
                enabled_when=_crop_enabled_predicate(),
                widget_factory=crop_toolbar_widget,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SELECTION_ANCHOR_ID,
                slot_id="canvas.floating_toolbar",
                order=20.0,
                when=_crop_visible_predicate(),
                enabled_when=_crop_enabled_predicate(),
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
        for contribution in (
            AgentToolContribution(
                tool_id="builtin.crop_selection:apply_crop",
                title="裁剪当前页",
                description_plain="按裁剪工具当前的单盒范围裁剪活动页面，并打开、聚焦新的结果页。",
                command_id=COMMAND_APPLY_CROP,
                parameters_schema=view_id_schema,
                op_class=AuthorizationClass.SENSITIVE,
                examples=("裁剪当前三维页",),
            ),
            AgentToolContribution(
                tool_id="builtin.crop_selection:apply_erase",
                title="置空当前页",
                description_plain="按裁剪工具当前的单盒范围把活动页面内该区域的数据置空，并打开、聚焦新的结果页。",
                command_id=COMMAND_APPLY_ERASE,
                parameters_schema=view_id_schema,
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
                description_plain="打开框选工具并在活动页面上新建一个按页编号的选区盒框。",
                command_id=COMMAND_ADD_SELECTION,
                parameters_schema=view_id_schema,
                op_class=AuthorizationClass.SENSITIVE,
                examples=("在当前页新建一个框选",),
            ),
        ):
            ctx.contribute(EXT_AGENT_TOOLS, contribution)

    def deactivate(self) -> None:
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
