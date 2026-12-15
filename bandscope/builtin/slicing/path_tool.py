# -*- coding: utf-8 -*-
"""2D 折线路径选点工具：落点、闭合、双击改名与 2–64 点约束。"""
from __future__ import annotations

import math

import numpy as np

from bandscope.contracts.canvas import (
    DEFAULT_EXCLUSIVITY_GROUP,
    EventAction,
    PointerEvent2D,
)
from bandscope.core.path_slice import PathNode, draft_nodes

from .common import (
    MAX_PATH_NODES,
    MIN_PATH_NODES,
    TOOL_PATH_SLICE,
    index_to_physical,
    physical_to_index,
)


class PathSliceTool:
    """折线路径落点工具；互斥与相机仲裁由画布服务统一持有。"""

    tool_id = TOOL_PATH_SLICE
    exclusivity_group = DEFAULT_EXCLUSIVITY_GROUP
    owner_plugin_id = "builtin.slicing"

    def __init__(self, runtime):
        self._runtime = runtime
        self._active_views = set()
        self._last_event = None

    def on_activate(self, view_id: str) -> None:
        self._active_views.add(str(view_id))
        self._runtime.on_path_tool_activated(str(view_id))

    def on_deactivate(self, view_id: str, reason: str = "preempted") -> None:
        vid = str(view_id)
        self._active_views.discard(vid)
        self._runtime.on_path_tool_deactivated(vid, str(reason))

    def on_pointer_event(self, event):
        if not isinstance(event, PointerEvent2D):
            return EventAction.PASS_THROUGH
        phase = str(event.phase)
        if phase == "cancel":
            self._last_event = None
            self._runtime.clear_preview(str(event.view_id))
            return EventAction.PASS_THROUGH
        if phase == "wheel":
            return EventAction.PASS_THROUGH
        if event.button != "left" or not event.in_axes or event.data_xy is None:
            return EventAction.PASS_THROUGH
        if phase not in ("press", "double_click"):
            return EventAction.PASS_THROUGH
        context = self._runtime.path_context_for_event(
            page_id=event.page_id or None, view_id=event.view_id
        )
        if context is None:
            return EventAction.PASS_THROUGH
        page = context["page"]
        params = context["params"]
        x_values = context["x_values"]
        y_values = context["y_values"]
        nodes = list(draft_nodes(params))
        point = (float(event.data_xy[0]), float(event.data_xy[1]))
        tolerance = tuple(
            float(v) for v in (getattr(event, "pixel_tolerance_data", (0.0, 0.0)) or (0.0, 0.0))
        )
        hit = self._hit_node(event, nodes, point, tolerance, x_values, y_values)
        if phase == "double_click":
            if hit is None:
                return EventAction.PASS_THROUGH
            self._runtime.record_rename_request(page, hit, nodes[hit].label)
            return EventAction.CONSUME
        # press
        if hit is not None:
            if hit == 0 and len(nodes) >= MIN_PATH_NODES:
                first = nodes[0]
                last = nodes[-1]
                if (
                    len(nodes) < MAX_PATH_NODES
                    and math.hypot(last.x - first.x, last.y - first.y) > 1e-12
                ):
                    nodes.append(PathNode(first.x, first.y, f"P{len(nodes) + 1}"))
                    latest_page = self._runtime.write_path_draft(page, nodes)
                    self._runtime.after_draft_changed(latest_page, str(event.view_id))
            return EventAction.CONSUME
        if len(nodes) >= MAX_PATH_NODES:
            self._runtime.publish_draft_limit(page)
            return EventAction.CONSUME
        lx = physical_to_index(x_values, point[0])
        ly = physical_to_index(y_values, point[1])
        nodes.append(PathNode(lx, ly, f"P{len(nodes) + 1}"))
        latest_page = self._runtime.write_path_draft(page, nodes)
        self._runtime.after_draft_changed(latest_page, str(event.view_id))
        self._last_event = event
        return EventAction.CONSUME

    def _hit_node(self, event, nodes, point, tolerance, x_values, y_values):
        if not nodes:
            return None
        handle = getattr(event, "hit_handle_id", None) or ""
        if handle.startswith("path-node-"):
            try:
                index = int(handle.rsplit("-", 1)[1])
            except (TypeError, ValueError):
                index = -1
            if 0 <= index < len(nodes):
                return index
        tol_x = max(24.0 * float(tolerance[0]), 1e-12)
        tol_y = max(24.0 * float(tolerance[1]), 1e-12)
        best = None
        for index, node in enumerate(nodes):
            px = index_to_physical(x_values, node.x)
            py = index_to_physical(y_values, node.y)
            dx = abs(px - float(point[0])) / tol_x
            dy = abs(py - float(point[1])) / tol_y
            if dx <= 1.0 and dy <= 1.0:
                distance = math.hypot(dx, dy)
                if best is None or distance < best[0]:
                    best = (distance, index)
        return None if best is None else int(best[1])

    def _reject_if_mismatch(self, event) -> bool:
        return not isinstance(event, PointerEvent2D)


class PathToolProvider:
    """ext.canvas_tools 贡献项。"""

    tool_id = TOOL_PATH_SLICE
    title = "折线路径选点"
    anchor_id = "anchor:tool.path_slice"

    def __init__(self, runtime):
        self.tool = runtime.tool
        self.owner_plugin_id = "builtin.slicing"
