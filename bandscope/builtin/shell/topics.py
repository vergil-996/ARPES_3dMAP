# -*- coding: utf-8 -*-
"""builtin.shell 订阅的外部事件主题（本插件内的单一来源）。

跨插件事件主题的长期归属是 `bandscope.contracts.services`（当前契约尚未声明这些
主题）；插件之间禁止互相私有导入，因此本模块集中定义外壳订阅侧使用的主题字符串，
待契约补入后改为从契约常量导入即可。
"""
from __future__ import annotations

#: 外壳主窗口正在关闭（builtin.shell 发布，供引导入口与附属窗口联动关闭）。
EVENT_SHELL_WINDOW_CLOSING = "shell.window_closing"
#: 工作区视图网格放大目标变化（builtin.workspace 发布）。
EVENT_WORKSPACE_VIEW_ZOOM_CHANGED = "workspace.view_zoom_changed"
#: 工作区视图网格几何变化（builtin.workspace 发布）。
EVENT_WORKSPACE_VIEW_GEOMETRY_CHANGED = "workspace.view_geometry_changed"
#: 计算后端切换（builtin.data 发布，命名空间 data.*）。
EVENT_DATA_COMPUTE_BACKEND_CHANGED = "data.compute_backend_changed"
#: 更新目录来源切换（builtin.updates 发布）。
EVENT_UPDATES_SOURCE_CHANGED = "builtin.updates.source_changed"

__all__ = [
    "EVENT_SHELL_WINDOW_CLOSING",
    "EVENT_WORKSPACE_VIEW_ZOOM_CHANGED",
    "EVENT_WORKSPACE_VIEW_GEOMETRY_CHANGED",
    "EVENT_DATA_COMPUTE_BACKEND_CHANGED",
    "EVENT_UPDATES_SOURCE_CHANGED",
]
