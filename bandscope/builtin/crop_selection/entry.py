# -*- coding: utf-8 -*-
"""`builtin.crop_selection` 插件入口与模块级 UI 贡献工厂。"""
from __future__ import annotations

from typing import Any, Mapping, Optional

from PyQt5.QtWidgets import QAction, QToolButton, QWidget

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_SHELL,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EXT_AGENT_TOOLS,
    EXT_CANVAS_TOOLS,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import AnchorSpec, SlotContribution

from bandscope.builtin.crop_selection.manager import CropSelectionManager
from bandscope.builtin.crop_selection.model import (
    CROP_ANCHOR_ID,
    CROP_TOOL_ID,
    SELECTION_ANCHOR_ID,
    SELECTION_MENU_ANCHOR_ID,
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
    manager.user_toggled_tool(kind, bool(checked), anchor_widget=button)


def crop_toolbar_widget(parent: Optional[QWidget], ctx: PluginContext) -> QWidget:
    """模块级工厂：悬浮工具条 `anchor:tool.crop` 的裁剪开关按钮。"""
    parent_widget = parent if isinstance(parent, QWidget) else None
    button = QToolButton(parent_widget)
    button.setObjectName(CROP_BUTTON_OBJECT_NAME)
    button.setText("裁剪")
    button.setToolTip("裁剪 / 置空")
    button.setCheckable(True)
    button.setAutoRaise(True)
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
    """模块级工厂：悬浮工具条 `anchor:tool.selection` 的框选开关按钮。"""
    parent_widget = parent if isinstance(parent, QWidget) else None
    button = QToolButton(parent_widget)
    button.setObjectName(SELECTION_BUTTON_OBJECT_NAME)
    button.setText("框选")
    button.setToolTip("多选区框选")
    button.setCheckable(True)
    button.setAutoRaise(True)
    manager = _find_manager(ctx)
    if manager is not None:
        manager.register_button(SELECTION_TOOL_ID, button)
    button.toggled.connect(
        lambda checked, _ctx=ctx, _button=button: _on_toolbar_toggled(
            _ctx, "selection", bool(checked), _button
        )
    )
    return button


def _run_menu_action(ctx: PluginContext, action: str) -> None:
    manager = _find_manager(ctx)
    if manager is None:
        return
    try:
        if action in ("crop", "erase"):
            manager.menu_apply(action)
        elif action == "selection_add":
            manager.menu_add_selection()
        elif action == "selection_remove":
            manager.menu_remove_selection()
    except Exception:
        logger = getattr(ctx, "logger", None)
        if logger is not None:
            logger.exception("裁剪/框选菜单动作失败：%s", action)


def _make_menu_action(ctx: PluginContext, action: str, text: str) -> QAction:
    widget = QAction(text)
    widget.setObjectName(f"crop_selection_menu_{action}")
    widget.triggered.connect(
        lambda _checked=False, _ctx=ctx, _action=action: _run_menu_action(_ctx, _action)
    )
    return widget


def crop_menu_action_factory(ctx: PluginContext) -> QAction:
    """模块级工厂：右键选区菜单「裁剪」。"""
    return _make_menu_action(ctx, "crop", "裁剪")


def erase_menu_action_factory(ctx: PluginContext) -> QAction:
    """模块级工厂：右键选区菜单「置空」。"""
    return _make_menu_action(ctx, "erase", "置空")


def selection_add_menu_action_factory(ctx: PluginContext) -> QAction:
    """模块级工厂：右键选区菜单「新建选区」。"""
    return _make_menu_action(ctx, "selection_add", "新建选区")


def selection_remove_menu_action_factory(ctx: PluginContext) -> QAction:
    """模块级工厂：右键选区菜单「移除当前选区」。"""
    return _make_menu_action(ctx, "selection_remove", "移除当前选区")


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

        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=CROP_ANCHOR_ID,
                slot_id="canvas.floating_toolbar",
                order=10.0,
                widget_factory=crop_toolbar_widget,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SELECTION_ANCHOR_ID,
                slot_id="canvas.floating_toolbar",
                order=20.0,
                widget_factory=selection_toolbar_widget,
            ),
        )
        for item_id, order, factory in (
            ("builtin.crop_selection:menu_crop", 10.0, crop_menu_action_factory),
            ("builtin.crop_selection:menu_erase", 20.0, erase_menu_action_factory),
            ("builtin.crop_selection:menu_selection_add", 30.0, selection_add_menu_action_factory),
            ("builtin.crop_selection:menu_selection_remove", 40.0, selection_remove_menu_action_factory),
        ):
            ctx.contribute(
                EXT_UI_SLOTS,
                SlotContribution(
                    item_id=item_id,
                    slot_id="canvas.context_menu",
                    anchor=AnchorSpec(relative_to=SELECTION_MENU_ANCHOR_ID, position="after"),
                    order=order,
                    action_factory=factory,
                ),
            )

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
    "CROP_BUTTON_OBJECT_NAME",
    "CropSelectionPlugin",
    "SELECTION_BUTTON_OBJECT_NAME",
    "crop_menu_action_factory",
    "crop_toolbar_widget",
    "erase_menu_action_factory",
    "selection_add_menu_action_factory",
    "selection_remove_menu_action_factory",
    "selection_toolbar_widget",
]
