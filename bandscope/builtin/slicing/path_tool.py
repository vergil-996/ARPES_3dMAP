# -*- coding: utf-8 -*-
"""2D 折线路径选点工具：落点、闭合、双击改名与 2–64 点约束。"""
from __future__ import annotations

import math
from typing import Any, Mapping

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
    cursor_shape = "cross"
    context_menu_anchors = ("anchor:ctx.selection",)

    def __init__(self, runtime):
        self._runtime = runtime
        self._active_views = set()
        self._last_event = None
        self._pending_single = None
        self._pending_close = None
        self._single_timer = None

    def on_activate(self, view_id: str) -> None:
        self._active_views.add(str(view_id))
        self._runtime.on_path_tool_activated(str(view_id))

    def on_deactivate(self, view_id: str, reason: str = "preempted") -> None:
        vid = str(view_id)
        self.cancel_pending()
        self._active_views.discard(vid)
        self._runtime.on_path_tool_deactivated(vid, str(reason))

    # ------------------------------------------------------------------ 单击延迟（双击间隔）
    @staticmethod
    def _page_params(page: Any) -> dict:
        provenance = getattr(page, "provenance", None)
        if isinstance(provenance, Mapping):
            params = provenance.get("params")
            if isinstance(params, Mapping):
                return dict(params)
        return {}

    def _latest_page(self, page_id: str):
        runtime = self._runtime
        for name in ("_resolve_page", "page_for_reference"):
            resolver = getattr(runtime, name, None)
            if not callable(resolver):
                continue
            try:
                page = resolver(page_id)
            except Exception:
                try:
                    page = resolver(page_id=page_id)
                except Exception:
                    page = None
            if page is not None:
                return page
        return None

    def _double_click_interval_ms(self) -> int:
        try:
            from PyQt5.QtWidgets import QApplication

            return int(QApplication.doubleClickInterval())
        except Exception:
            return 400

    def _ensure_timer(self):
        timer = self._single_timer
        if timer is None:
            from PyQt5.QtCore import QTimer

            timer = QTimer()
            timer.setSingleShot(True)
            timer.timeout.connect(self._commit_pending_single)
            self._single_timer = timer
        return timer

    def cancel_pending(self) -> None:
        self._pending_single = None
        self._pending_close = None
        timer = self._single_timer
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass

    def _schedule_single(self, action: str, **payload) -> None:
        interval = max(1, int(self._double_click_interval_ms()))
        self._pending_single = dict(payload, action=str(action))
        timer = self._ensure_timer()
        try:
            from PyQt5.QtCore import QCoreApplication

            if QCoreApplication.instance() is None:
                return
        except Exception:
            return
        try:
            timer.start(interval)
        except Exception:
            pass

    def _commit_pending_single(self) -> None:
        pending = self._pending_single
        self._pending_single = None
        self._pending_close = None
        if not pending or pending.get("action") != "close":
            return
        page_id = str(pending.get("page_id") or "")
        view_id = str(pending.get("view_id") or "")
        if view_id and view_id not in self._active_views:
            return
        latest = self._latest_page(page_id)
        if latest is None:
            return
        nodes = list(draft_nodes(self._page_params(latest)))
        if len(nodes) < MIN_PATH_NODES or len(nodes) >= MAX_PATH_NODES:
            return
        first, last = nodes[0], nodes[-1]
        if math.hypot(last.x - first.x, last.y - first.y) <= 1e-12:
            return
        nodes.append(PathNode(first.x, first.y, f"P{len(nodes) + 1}"))
        latest_page = self._runtime.write_path_draft(latest, nodes)
        self._runtime.after_draft_changed(latest_page, view_id)

    def _rollback_auto_close(self, page: Any, hit: int, event: Any) -> None:
        self._pending_close = None

    def on_pointer_event(self, event):
        if not isinstance(event, PointerEvent2D):
            return EventAction.PASS_THROUGH
        phase = str(event.phase)
        if phase == "cancel":
            self.cancel_pending()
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
            self._cancel_pending_single()
            self._pending_close = None
            if hit is None:
                return EventAction.PASS_THROUGH
            page_id = str(getattr(page, "page_id", "") or "")
            latest = self._latest_page(page_id) or page
            latest_nodes = list(draft_nodes(self._page_params(latest)))
            if 0 <= hit < len(latest_nodes):
                self._runtime.request_node_rename(latest, hit, latest_nodes[hit].label)
            return EventAction.CONSUME
        # press（1.x 语义：单击首节点在双击间隔后闭合，单击其它节点不落重复点也不弹窗，双击任意节点改名）
        if hit is not None:
            self._cancel_pending_single()
            self._pending_close = None
            page_id = str(getattr(page, "page_id", "") or "")
            close_path = (
                hit == 0
                and len(nodes) >= MIN_PATH_NODES
                and len(nodes) < MAX_PATH_NODES
                and math.hypot(nodes[-1].x - nodes[0].x, nodes[-1].y - nodes[0].y) > 1e-12
            )
            if close_path:
                self._schedule_single(
                    "close",
                    page_id=page_id,
                    view_id=str(event.view_id),
                    index=int(hit),
                )
            return EventAction.CONSUME
        self._cancel_pending_single()
        self._pending_close = None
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

    def _cancel_pending_single(self) -> None:
        self._pending_single = None
        timer = self._single_timer
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass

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
