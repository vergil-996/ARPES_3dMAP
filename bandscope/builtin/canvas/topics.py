# -*- coding: utf-8 -*-
"""builtin.canvas 事件主题的单一来源（画布内部模块统一从此导入）。

跨插件订阅方（builtin.workspace / builtin.display_controls）不能私有导入画布模块；
这些主题的跨插件单一来源应在 `bandscope.contracts.services` 声明后由各处导入（见交付
说明）。`builtin.canvas.service` 与 `builtin.canvas.context_menu` 仍重导出下列常量，
保持既有导入路径兼容。
"""
from __future__ import annotations

#: 画布右键菜单请求 / 关闭事件主题（契约外插件间事件协作，非冻结契约事件）。
CANVAS_CONTEXT_MENU_TOPIC = "builtin.canvas.context_menu_requested"
CANVAS_CONTEXT_MENU_CLOSED_TOPIC = "builtin.canvas.context_menu_closed"
#: 画布视图渲染完成 / 相机变化主题。
CANVAS_VIEW_RENDERED_TOPIC = "builtin.canvas.view_rendered"
CANVAS_CAMERA_CHANGED_TOPIC = "builtin.canvas.camera_changed"
#: 3D 坐标轴显示开关变化主题（工具栏按钮 / 右键菜单共享同一状态源，G3-009）。
#: 按视图切换时载荷带 ``view_id``；全局默认值变化时只有 ``show``。
CANVAS_SHOW_AXES_CHANGED_TOPIC = "builtin.canvas.show_3d_axes_changed"
#: 聚焦视图变化主题（载荷 ``view_id``；没有聚焦视图时为空串）。
CANVAS_FOCUSED_VIEW_CHANGED_TOPIC = "builtin.canvas.focused_view_changed"
#: 曲线页缩放 / 平移状态变化主题（载荷 ``view_id`` 与状态快照）。
CANVAS_CURVE_ZOOM_CHANGED_TOPIC = "builtin.canvas.curve_zoom_changed"

__all__ = [
    "CANVAS_CONTEXT_MENU_TOPIC",
    "CANVAS_CONTEXT_MENU_CLOSED_TOPIC",
    "CANVAS_VIEW_RENDERED_TOPIC",
    "CANVAS_CAMERA_CHANGED_TOPIC",
    "CANVAS_SHOW_AXES_CHANGED_TOPIC",
    "CANVAS_FOCUSED_VIEW_CHANGED_TOPIC",
    "CANVAS_CURVE_ZOOM_CHANGED_TOPIC",
]
