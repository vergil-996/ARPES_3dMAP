# -*- coding: utf-8 -*-
"""`ext.canvas_tools` 贡献项：2D/3D 裁剪/置空工具与多选区框选工具。"""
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

    def __init__(self, manager: Any) -> None:
        super().__init__(
            manager,
            tool_id=CROP_TOOL_ID,
            title="裁剪 / 置空",
            anchor_id=CROP_ANCHOR_ID,
        )


class SelectionTool(_CropSelectionTool):
    """多选区框选工具：按页独立编号池与删后回收。"""

    def __init__(self, manager: Any) -> None:
        super().__init__(
            manager,
            tool_id=SELECTION_TOOL_ID,
            title="框选",
            anchor_id=SELECTION_ANCHOR_ID,
        )


class CropToolProvider:
    """`ext.canvas_tools` 的裁剪工具贡献项。"""

    tool_id = CROP_TOOL_ID
    title = "裁剪 / 置空"
    anchor_id = CROP_ANCHOR_ID
    owner_plugin_id = "builtin.crop_selection"

    def __init__(self, manager: Any) -> None:
        self.manager = manager
        self.tool = CropTool(manager)


class SelectionToolProvider:
    """`ext.canvas_tools` 的框选工具贡献项。"""

    tool_id = SELECTION_TOOL_ID
    title = "框选"
    anchor_id = SELECTION_ANCHOR_ID
    owner_plugin_id = "builtin.crop_selection"

    def __init__(self, manager: Any) -> None:
        self.manager = manager
        self.tool = SelectionTool(manager)


__all__ = [
    "CropTool",
    "CropToolProvider",
    "SelectionTool",
    "SelectionToolProvider",
]
