# -*- coding: utf-8 -*-
"""Agent 2.0 界面贡献入口：顶栏按钮、状态栏灯珠、设置页与富对话窗口（模块级工厂）。

旧轻量面板升级为等价覆盖旧 `ui/agent_*.py` 的富界面组件：
- `pet.py`：五态状态指示灯；
- `settings.py`：并入总设置窗口的多提供商/限额/三档授权/Skill/MCP 设置页；
- `dialog.py` + `cards.py`：左会话列表、右工具历史、模式切换、交互卡片与导出。
界面名称统一为「Agent」。
"""
from __future__ import annotations

from typing import Any

from PyQt5 import QtCore, QtWidgets

from bandscope.ui.ui_controls import ActionButton

from .registry import runtime_for_context

AGENT_TOOLBAR_OBJECT = "bandscope_agent_toolbar_button"
AGENT_BUOY_OBJECT = "bandscope_agent_buoy"
AGENT_PET_OBJECT = AGENT_BUOY_OBJECT
AGENT_SETTINGS_OBJECT = "bandscope_agent_settings_page"
AGENT_LEVEL_COMBO_OBJECT = "bandscope_agent_authorization_level"
AGENT_ROLLBACK_BUTTON_OBJECT = "bandscope_agent_rollback_button"
AGENT_RISK_BANNER_OBJECT = "bandscope_agent_risk_banner"


class _AgentToolbarButton(ActionButton):
    def sizeHint(self):
        # 换肤时 Qt 会按样式表重算最小尺寸，保留旧版顶栏的布局尺寸。
        return QtCore.QSize(74, 32)


def create_agent_toolbar_button(parent, ctx):
    """top_toolbar.right · anchor:tb.agent 的模块级控件工厂。"""
    from bandscope.ui import theme

    runtime = runtime_for_context(ctx)
    button = _AgentToolbarButton(parent if isinstance(parent, QtWidgets.QWidget) else None)
    button.setText("Agent")
    button.setFixedSize(button.sizeHint())
    theme.style_push_button(button, "quiet")
    button.setObjectName(AGENT_TOOLBAR_OBJECT)
    button.setToolTip("打开 BandScope Agent（多会话并行、插件制作与离屏自测）")
    if runtime is not None:
        if hasattr(runtime, "register_host_widget"):
            runtime.register_host_widget(button)
        button.clicked.connect(
            lambda _checked=False, rt=runtime, btn=button: rt.open_panel(parent=btn.window())
        )
    return button


def create_agent_buoy(runtime: Any, *, owner: Any = None):
    """创建 Agent 最小化悬浮浮标并挂接到运行时状态更新。"""
    from .pet import AgentBuoy

    owner_widget = owner if isinstance(owner, QtWidgets.QWidget) else None
    buoy = AgentBuoy(
        owner_widget,
        open_callback=(lambda rt=runtime: rt.open_panel(focus_attention=True)) if runtime is not None else None,
        waiting_callback=(lambda rt=runtime: rt.waiting_session_count()) if runtime is not None else None,
        hide_callback=(lambda rt=runtime: rt.hide_buoy()) if runtime is not None else None,
        settings=getattr(runtime, "settings", None) if runtime is not None else None,
    )
    buoy.setObjectName(AGENT_BUOY_OBJECT)
    if runtime is not None:
        runtime.attach_pet_label(buoy)
    return buoy


def create_agent_pet_widget(parent, ctx):
    """兼容旧工厂：返回浮标实例（不再注册到底部状态栏）。"""
    runtime = runtime_for_context(ctx)
    owner_widget = parent.window() if isinstance(parent, QtWidgets.QWidget) else None
    return create_agent_buoy(runtime, owner=owner_widget)


def create_agent_settings_page(parent, ctx):
    """settings.categories · anchor:settings.agent 的模块级设置页工厂。"""
    from .settings import create_agent_settings_page as _create

    return _create(parent, ctx)


def create_agent_panel(runtime: Any, *, parent: Any = None):
    """富对话窗口：由 runtime.open_panel() 创建并缓存。"""
    from .dialog import create_agent_panel as _create

    return _create(runtime, parent=parent)


__all__ = [
    "AGENT_TOOLBAR_OBJECT", "AGENT_BUOY_OBJECT", "AGENT_PET_OBJECT", "AGENT_SETTINGS_OBJECT",
    "AGENT_LEVEL_COMBO_OBJECT", "AGENT_ROLLBACK_BUTTON_OBJECT", "AGENT_RISK_BANNER_OBJECT",
    "create_agent_toolbar_button", "create_agent_buoy", "create_agent_pet_widget",
    "create_agent_settings_page", "create_agent_panel",
]
