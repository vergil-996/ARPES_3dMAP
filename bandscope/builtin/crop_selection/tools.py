# -*- coding: utf-8 -*-
"""`ext.canvas_tools` 贡献项：曲线区间裁剪、2D/3D 裁剪/置空与多选区框选工具。"""
from __future__ import annotations

from typing import Any

from bandscope.contracts.canvas import (
    DEFAULT_EXCLUSIVITY_GROUP,
    EventAction,
)

from bandscope.builtin.crop_selection.model import (
    CROP_ANCHOR_ID,
    CROP_TOOL_ID,
    SELECTION_ANCHOR_ID,
    SELECTION_TOOL_ID,
)


class _CropSelectionTool:
    """`CanvasTool` 协议实现：只转发到插件管理器，不持有服务绑定。"""

    def __init__(self, manager: Any, *, tool_id: str, title: str, anchor_id: str) -> None:
        self.manager = manager
        self.tool_id = tool_id
        self.title = title
        self.anchor_id = anchor_id
        self.exclusivity_group = DEFAULT_EXCLUSIVITY_GROUP
        self.owner_plugin_id = "builtin.crop_selection"

    def on_activate(self, view_id: str) -> None:
        self.manager.tool_activated(self.tool_id, view_id)

    def on_deactivate(self, view_id: str, reason: str = "preempted") -> None:
        self.manager.tool_deactivated(self.tool_id, view_id, reason)

    def on_pointer_event(self, event: Any) -> EventAction:
        return self.manager.handle_pointer(self.tool_id, event)


class CropTool(_CropSelectionTool):
    """单盒无编号裁剪/置空工具。"""

    cursor_shape = "cross"
    context_menu_anchors = (
        "anchor:ctx.analysis_submenu",
        "anchor:ctx.axis_title",
        "anchor:ctx.enhancement",
    )
    context_menu_suppress_band_and_delete = True

    def __init__(self, manager: Any) -> None:
        super().__init__(
            manager,
            tool_id=CROP_TOOL_ID,
            title="裁剪 / 置空",
            anchor_id=CROP_ANCHOR_ID,
        )


class SelectionTool(_CropSelectionTool):
    """多选区框选工具：按页独立编号池与删后回收。"""

    cursor_shape = "cross"

    def __init__(self, manager: Any) -> None:
        super().__init__(
            manager,
            tool_id=SELECTION_TOOL_ID,
            title="框选",
            anchor_id=SELECTION_ANCHOR_ID,
        )


class _CropToolProviderBase:
    """提供方基类：当前聚焦页不支持裁剪/框选时不给出工具，画布激活直接返回 False。"""

    tool_cls: Any = None
    tool_id = ""
    title = ""
    anchor_id = ""
    owner_plugin_id = "builtin.crop_selection"

    def __init__(self, manager: Any) -> None:
        self.manager = manager
        self._tool = self.tool_cls(manager)

    @property
    def tool(self):
        manager = self.manager
        try:
            view_id = manager.active_view_id()
            if view_id:
                page = manager._page_for_view(view_id)
                if not manager._page_can_crop(page, self.tool_id):
                    return None
        except Exception:
            pass
        return self._tool


class CropToolProvider(_CropToolProviderBase):
    """`ext.canvas_tools` 的裁剪工具贡献项。"""

    tool_cls = CropTool
    tool_id = CROP_TOOL_ID
    title = "裁剪 / 置空"
    anchor_id = CROP_ANCHOR_ID


class SelectionToolProvider(_CropToolProviderBase):
    """`ext.canvas_tools` 的框选工具贡献项。"""

    tool_cls = SelectionTool
    tool_id = SELECTION_TOOL_ID
    title = "框选"
    anchor_id = SELECTION_ANCHOR_ID


__all__ = [
    "CropTool",
    "CropToolProvider",
    "SelectionTool",
    "SelectionToolProvider",
]
