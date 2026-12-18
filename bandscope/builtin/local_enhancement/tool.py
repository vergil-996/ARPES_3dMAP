# -*- coding: utf-8 -*-
"""局部增强区域编辑工具：经公开 CanvasTool / PointerEvent2D/3D 协议工作。

对齐 1.x 交互盒行为：
- 2D 支持九手柄（四角、四边中点、中心）+ 盒内拖动；
- 3D 支持七手柄（六面中心、盒中心，兼容旧 3-bit 角点手柄）+ 盒体拖动；
- 左键轻点（位移不超过 4px）选中区域并在指针处呼出局部增强坐标/改名/移除浮窗；
- Esc 两级退出：先收起浮窗，再取消区域选中回到背景。
"""
from __future__ import annotations

import math

import numpy as np

from bandscope.contracts.canvas import (
    DEFAULT_EXCLUSIVITY_GROUP,
    EventAction,
    PointerEvent2D,
    PointerEvent3D,
)
from bandscope.core.box_drag_3d import (
    data_to_world_3d,
    ray_axis_parameter,
    ray_plane_intersection,
    world_to_data_3d,
)
from bandscope.core.local_enhancement import (
    geometry,
    logical_bounds,
    matching_regions,
    physical_bounds,
    update_region_bounds,
)

from .state import (
    TOOL_ID,
    physical_point_to_logical,
    region_by_id,
    selected_region,
)

#: 左键按下到抬起的最大位移（逻辑像素）：不超过它算轻点，呼出浮窗。
BOX_CLICK_SLOP_PX = 4.0

_FACE_AXIS_SIDE = {
    "x0": (0, 0),
    "x1": (0, 1),
    "y0": (1, 0),
    "y1": (1, 1),
    "e0": (2, 0),
    "e1": (2, 1),
}


def _point_in_3d_bounds(point, bounds, tolerance=0.0):
    return (
        float(bounds[0]) - tolerance <= float(point[0]) <= float(bounds[1]) + tolerance
        and float(bounds[2]) - tolerance <= float(point[1]) <= float(bounds[3]) + tolerance
        and float(bounds[4]) - tolerance <= float(point[2]) <= float(bounds[5]) + tolerance
    )


def _clamp(value, low, high):
    return max(float(low), min(float(high), float(value)))


def _handle_positions_2d(bounds):
    x0, x1, y0, y1 = (float(v) for v in bounds[:4])
    xm, ym = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    return (
        ("x0y0", (x0, y0)),
        ("x1y0", (x1, y0)),
        ("x1y1", (x1, y1)),
        ("x0y1", (x0, y1)),
        ("x0", (x0, ym)),
        ("x1", (x1, ym)),
        ("y0", (xm, y0)),
        ("y1", (xm, y1)),
        ("c", (xm, ym)),
    )


def _handle_positions_3d(bounds):
    x0, x1, y0, y1, e0, e1 = (float(v) for v in bounds[:6])
    xm, ym, em = (x0 + x1) / 2.0, (y0 + y1) / 2.0, (e0 + e1) / 2.0
    return {
        "x0": (x0, ym, em),
        "x1": (x1, ym, em),
        "y0": (xm, y0, em),
        "y1": (xm, y1, em),
        "e0": (xm, ym, e0),
        "e1": (xm, ym, e1),
        "c": (xm, ym, em),
    }


def _moved_beyond_slop(press_viewport, event) -> bool:
    viewport = getattr(event, "viewport_xy", None)
    if press_viewport is None or viewport is None:
        return False
    try:
        dx = float(viewport[0]) - float(press_viewport[0])
        dy = float(viewport[1]) - float(press_viewport[1])
    except (TypeError, ValueError):
        return False
    return math.hypot(dx, dy) > BOX_CLICK_SLOP_PX


class RegionEditTool:
    """2D/3D 局部增强区域的选中、拖动、缩放与轻点呼出浮窗。"""

    tool_id = TOOL_ID
    exclusivity_group = DEFAULT_EXCLUSIVITY_GROUP
    owner_plugin_id = "builtin.local_enhancement"

    def __init__(self, runtime):
        self._runtime = runtime
        self._active_views = set()
        self._drag = None

    # ------------------------------------------------------------------ 工具生命周期
    def on_activate(self, view_id: str) -> None:
        self._active_views.add(str(view_id))
        self._runtime.on_tool_activated(str(view_id))

    def on_deactivate(self, view_id: str, reason: str = "preempted") -> None:
        view_key = str(view_id)
        self._active_views.discard(view_key)
        if self._drag is not None and self._drag.get("view_id") == view_key:
            self._drag = None
        self._runtime.on_tool_deactivated(view_key, str(reason))

    def handle_escape(self, view_id: str = "") -> bool:
        return bool(self._runtime.handle_escape(str(view_id or "")))

    def on_pointer_event(self, event):
        if isinstance(event, PointerEvent2D):
            return self._on_pointer_2d(event)
        if isinstance(event, PointerEvent3D):
            return self._on_pointer_3d(event)
        return EventAction.PASS_THROUGH

    # ------------------------------------------------------------------ 命中辅助
    def _active_drag(self, view_id: str):
        drag = self._drag
        if drag is not None and drag.get("view_id") == str(view_id):
            return drag
        return None

    def _handle_hit_2d(self, event, context, state, point):
        handle = getattr(event, "hit_handle_id", None) or ""
        if handle.startswith("handle:"):
            parts = handle.split(":", 2)
            if len(parts) == 3:
                return parts[1], parts[2]
        if point is None or state.get("show_all_regions"):
            return None
        region = selected_region(state)
        if region is None:
            return None
        bounds = physical_bounds(context, region["bounds"])
        tol = tuple(float(v) for v in (getattr(event, "pixel_tolerance_data", (0.0, 0.0)) or (0.0, 0.0)))
        tol_x = max(24.0 * tol[0], 1e-12)
        tol_y = max(24.0 * tol[1], 1e-12)
        best = None
        for name, (hx, hy) in _handle_positions_2d(bounds):
            dx = abs(float(point[0]) - float(hx))
            dy = abs(float(point[1]) - float(hy))
            if dx <= tol_x and dy <= tol_y:
                score = (dx / tol_x) ** 2 + (dy / tol_y) ** 2
                if best is None or score < best[0]:
                    best = (score, region.get("region_id"), name)
        return (best[1], best[2]) if best is not None else None

    def _region_hit_2d(self, event, context, state, point):
        overlay = getattr(event, "hit_overlay_id", None) or ""
        if overlay.startswith("region:") or overlay.startswith("label:"):
            region = region_by_id(state, overlay.split(":", 1)[1])
            if region is not None:
                return region
        if point is None:
            return None
        tol = tuple(float(v) for v in (getattr(event, "pixel_tolerance_data", (0.0, 0.0)) or (0.0, 0.0)))
        tol_x = max(24.0 * tol[0], 0.0)
        tol_y = max(24.0 * tol[1], 0.0)
        regions = matching_regions(context, state.get("regions", []))
        if not state.get("show_all_regions"):
            selected_id = state.get("selected_id")
            regions = [r for r in regions if r.get("region_id") == selected_id]
        for region in reversed(regions):
            bounds = physical_bounds(context, region["bounds"])
            if (
                float(bounds[0]) - tol_x <= float(point[0]) <= float(bounds[1]) + tol_x
                and float(bounds[2]) - tol_y <= float(point[1]) <= float(bounds[3]) + tol_y
            ):
                return region
        return None

    # ------------------------------------------------------------------ 2D
    def _on_pointer_2d(self, event: PointerEvent2D) -> EventAction:
        phase = str(event.phase)
        if phase == "cancel":
            self._drag = None
            return EventAction.PASS_THROUGH
        if phase == "wheel":
            return EventAction.PASS_THROUGH
        drag = self._active_drag(event.view_id)
        if phase in ("move", "release"):
            if drag is None or drag.get("kind") != "2d":
                return EventAction.PASS_THROUGH
            drag["moved"] = bool(drag.get("moved")) or _moved_beyond_slop(
                drag.get("press_viewport"), event
            )
            if phase == "release":
                self._drag = None
                page = drag.get("page")
                changed = bool(drag.get("changed"))
                if changed and page is not None:
                    self._runtime.finalize_geometry_change(page)
                elif not drag.get("moved"):
                    self._runtime.show_popup_at_cursor(view_id=str(event.view_id))
                return EventAction.CONSUME
            if event.data_xy is None:
                return EventAction.CONSUME
            info = self._runtime.editing_context(
                page_id=drag["page_id"], view_id=drag["view_id"], create=False
            )
            if info is None:
                return EventAction.CONSUME
            context = info["context"]
            state = info["state"]
            region = region_by_id(state, drag["region_id"])
            if region is None:
                self._drag = None
                return EventAction.CONSUME
            try:
                logical = physical_point_to_logical(context, event.data_xy)
            except Exception:
                return EventAction.CONSUME
            domain = geometry(context)[1]
            x0, x1, y0, y1 = (float(v) for v in drag["origin_bounds"])
            dom_x0, dom_x1, dom_y0, dom_y1 = (float(v) for v in domain[:4])
            grab_x, grab_y = drag["grab"]
            new_bounds = None
            if drag["mode"] == "move2d":
                dx = float(logical[0]) - float(grab_x)
                dy = float(logical[1]) - float(grab_y)
                dx = _clamp(dx, dom_x0 - x0, dom_x1 - x1)
                dy = _clamp(dy, dom_y0 - y0, dom_y1 - y1)
                new_bounds = (x0 + dx, x1 + dx, y0 + dy, y1 + dy)
            else:
                handle_name = str(drag.get("handle") or "")
                lx = _clamp(logical[0], dom_x0, dom_x1)
                ly = _clamp(logical[1], dom_y0, dom_y1)
                nx0, nx1, ny0, ny1 = x0, x1, y0, y1
                if "x0" in handle_name:
                    nx0, nx1 = sorted((lx, x1))
                elif "x1" in handle_name:
                    nx0, nx1 = sorted((x0, lx))
                if "y0" in handle_name:
                    ny0, ny1 = sorted((ly, y1))
                elif "y1" in handle_name:
                    ny0, ny1 = sorted((y0, ly))
                new_bounds = (nx0, nx1, ny0, ny1)
            if new_bounds is not None and tuple(new_bounds) != tuple(region.get("bounds") or ()):
                update_region_bounds(region, tuple(float(v) for v in new_bounds))
                state["revision"] = int(state.get("revision", 0)) + 1
                drag["changed"] = True
                self._runtime.after_geometry_changed(
                    drag.get("page"), drag.get("view_id"), state=state
                )
            return EventAction.CONSUME
        # press / double_click
        if event.button != "left":
            return EventAction.PASS_THROUGH
        has_handle_hit = bool((getattr(event, "hit_handle_id", None) or "").startswith("handle:"))
        if not has_handle_hit and (not event.in_axes or event.data_xy is None):
            return EventAction.PASS_THROUGH
        info = self._runtime.editing_context(
            page_id=event.page_id or None, view_id=event.view_id, create=True
        )
        if info is None:
            return EventAction.PASS_THROUGH
        page = info["page"]
        context = info["context"]
        state = info["state"]
        if context.get("view") != "2d" or not state.get("regions"):
            return EventAction.PASS_THROUGH
        point = tuple(float(v) for v in event.data_xy) if event.data_xy is not None else None
        if phase == "double_click":
            region = self._region_hit_2d(event, context, state, point)
            if region is None:
                return EventAction.PASS_THROUGH
            self._runtime.select_for_edit(page, context, state, region["region_id"])
            return EventAction.CONSUME
        handle = self._handle_hit_2d(event, context, state, point)
        if handle is not None:
            rid, handle_name = handle
            region = region_by_id(state, rid)
            if region is None:
                return EventAction.PASS_THROUGH
            self._runtime.select_for_edit(page, context, state, rid)
            if point is None:
                handle_map = dict(_handle_positions_2d(physical_bounds(context, region["bounds"])))
                point = handle_map.get(handle_name) or handle_map.get("c")
            if point is None:
                return EventAction.PASS_THROUGH
            try:
                grab = physical_point_to_logical(context, point)
            except Exception:
                return EventAction.PASS_THROUGH
            mode = "move2d" if handle_name == "c" else "resize2d"
            self._drag = {
                "kind": "2d",
                "mode": mode,
                "view_id": str(event.view_id),
                "page_id": str(page.page_id),
                "page": page,
                "region_id": rid,
                "handle": handle_name,
                "origin_bounds": tuple(region.get("bounds") or ()),
                "grab": grab,
                "press_viewport": (float(event.viewport_xy[0]), float(event.viewport_xy[1])),
                "moved": False,
                "changed": False,
            }
            return EventAction.CONSUME
        region = self._region_hit_2d(event, context, state, point)
        if region is None:
            return EventAction.PASS_THROUGH
        rid = str(region["region_id"])
        self._runtime.select_for_edit(page, context, state, rid)
        if point is None:
            return EventAction.PASS_THROUGH
        try:
            grab = physical_point_to_logical(context, point)
        except Exception:
            return EventAction.PASS_THROUGH
        self._drag = {
            "kind": "2d",
            "mode": "move2d",
            "view_id": str(event.view_id),
            "page_id": str(page.page_id),
            "page": page,
            "region_id": rid,
            "handle": "c",
            "origin_bounds": tuple(region.get("bounds") or ()),
            "grab": grab,
            "press_viewport": (float(event.viewport_xy[0]), float(event.viewport_xy[1])),
            "moved": False,
            "changed": False,
        }
        return EventAction.CONSUME

    # ------------------------------------------------------------------ 3D
    def _region_hit_3d(self, event, context, state):
        handle = getattr(event, "hit_handle_id", None) or ""
        if handle.startswith("handle3d:"):
            parts = handle.split(":", 2)
            if len(parts) == 3 and region_by_id(state, parts[1]) is not None:
                return parts[1], parts[2]
        overlay = getattr(event, "hit_overlay_id", None) or ""
        if overlay.startswith("region:") or overlay.startswith("label:"):
            rid = overlay.split(":", 1)[1]
            if region_by_id(state, rid) is not None:
                return rid, None
        canvas = self._runtime.canvas
        hit_world = getattr(event, "hit_world_xyz", None)
        if canvas is not None and hit_world is not None:
            data_point = world_to_data_3d(context.get("coords") or {}, hit_world)
            if data_point is None:
                try:
                    data_point = canvas.map_3d_world_to_data(str(event.view_id), tuple(hit_world))
                except Exception:
                    data_point = None
            if data_point is not None:
                regions = matching_regions(context, state.get("regions", []))
                if not state.get("show_all_regions"):
                    selected_id = state.get("selected_id")
                    regions = [r for r in regions if r.get("region_id") == selected_id]
                for region in reversed(regions):
                    bounds = physical_bounds(context, region["bounds"])
                    if _point_in_3d_bounds(data_point, bounds):
                        return region.get("region_id"), None
        return None, None

    def _data_bounds_3d(self, context):
        coords = context["coords"]
        result = []
        for key in geometry(context)[0]:
            values = np.asarray(coords[key], dtype=np.float64)
            result.extend((float(np.min(values)), float(np.max(values))))
        return tuple(result)

    def _pointer_data_3d_plane(self, drag, context, event):
        world = ray_plane_intersection(
            event.ray.origin_world,
            event.ray.direction_world,
            drag["plane_point"],
            drag["plane_normal"],
        )
        if world is None:
            return None
        mapped = world_to_data_3d(context.get("coords") or {}, world)
        if mapped is not None:
            return mapped
        canvas = self._runtime.canvas
        if canvas is None:
            return None
        try:
            return canvas.map_3d_world_to_data(str(event.view_id), world)
        except Exception:
            return None

    def _on_pointer_3d(self, event: PointerEvent3D) -> EventAction:
        phase = str(event.phase)
        if phase == "cancel":
            self._drag = None
            return EventAction.PASS_THROUGH
        if phase == "wheel":
            return EventAction.PASS_THROUGH
        drag = self._active_drag(event.view_id)
        if phase in ("move", "release"):
            if drag is None or drag.get("kind") != "3d":
                return EventAction.PASS_THROUGH
            drag["moved"] = bool(drag.get("moved")) or _moved_beyond_slop(
                drag.get("press_viewport"), event
            )
            if phase == "release":
                self._drag = None
                page = drag.get("page")
                changed = bool(drag.get("changed"))
                if changed and page is not None:
                    self._runtime.finalize_geometry_change(page)
                elif not drag.get("moved"):
                    self._runtime.show_popup_at_cursor(view_id=str(event.view_id))
                return EventAction.CONSUME
            info = self._runtime.editing_context(
                page_id=drag["page_id"], view_id=drag["view_id"], create=False
            )
            if info is None:
                return EventAction.CONSUME
            context = info["context"]
            state = info["state"]
            region = region_by_id(state, drag["region_id"])
            if region is None:
                self._drag = None
                return EventAction.CONSUME
            domain = self._data_bounds_3d(context)
            origin = drag["origin_physical"]
            physical = list(origin)
            mode = drag["mode"]

            if mode == "resize3d_face":
                axis_idx = int(drag["axis_idx"])
                side = int(drag["side"])
                s_cur = ray_axis_parameter(
                    event.ray.origin_world,
                    event.ray.direction_world,
                    drag["handle_world"],
                    axis_idx,
                )
                if s_cur is None or drag.get("axis_press_s") is None:
                    return EventAction.CONSUME
                new_world = list(drag["handle_world"])
                new_world[axis_idx] = float(new_world[axis_idx]) + (
                    float(s_cur) - float(drag["axis_press_s"])
                )
                mapped = world_to_data_3d(context.get("coords") or {}, new_world)
                if mapped is None:
                    return EventAction.CONSUME
                low, high = origin[2 * axis_idx], origin[2 * axis_idx + 1]
                target = _clamp(
                    float(mapped[axis_idx]), domain[2 * axis_idx], domain[2 * axis_idx + 1]
                )
                if side == 0:
                    low, high = sorted((target, high))
                else:
                    low, high = sorted((low, target))
                physical[2 * axis_idx] = low
                physical[2 * axis_idx + 1] = high
            else:
                data_point = self._pointer_data_3d_plane(drag, context, event)
                if data_point is None:
                    return EventAction.CONSUME
                grab = drag["grab"]
                if mode == "move3d":
                    for axis in range(3):
                        low, high = origin[2 * axis], origin[2 * axis + 1]
                        shift = float(data_point[axis]) - float(grab[axis])
                        shift = _clamp(shift, domain[2 * axis] - low, domain[2 * axis + 1] - high)
                        physical[2 * axis] = low + shift
                        physical[2 * axis + 1] = high + shift
                else:
                    # 兼容旧 3-bit 角点手柄（例如 "111"）。
                    corner = str(drag.get("handle") or "111")
                    for axis in range(3):
                        bit = corner[axis] if axis < len(corner) else "1"
                        low, high = origin[2 * axis], origin[2 * axis + 1]
                        current = origin[2 * axis + (0 if bit == "0" else 1)]
                        target = float(current) + (float(data_point[axis]) - float(grab[axis]))
                        if bit == "0":
                            low = _clamp(target, domain[2 * axis], high)
                        else:
                            high = _clamp(target, low, domain[2 * axis + 1])
                        physical[2 * axis] = low
                        physical[2 * axis + 1] = high

            logical = tuple(float(v) for v in logical_bounds(context, tuple(physical)))
            if logical != tuple(float(v) for v in (region.get("bounds") or ())):
                update_region_bounds(region, logical)
                if context.get("view") == "3d":
                    region["volume_bounds"] = tuple(region.get("bounds") or ())
                state["revision"] = int(state.get("revision", 0)) + 1
                drag["changed"] = True
                self._runtime.after_geometry_changed(
                    drag.get("page"), drag.get("view_id"), state=state
                )
            return EventAction.CONSUME

        # press / double_click
        if event.button != "left":
            return EventAction.PASS_THROUGH
        info = self._runtime.editing_context(
            page_id=event.page_id or None, view_id=event.view_id, create=True
        )
        if info is None:
            return EventAction.PASS_THROUGH
        page = info["page"]
        context = info["context"]
        state = info["state"]
        if context.get("view") != "3d" or not state.get("regions"):
            return EventAction.PASS_THROUGH
        rid, handle_name = self._region_hit_3d(event, context, state)
        if rid is None:
            return EventAction.PASS_THROUGH
        region = region_by_id(state, rid)
        if region is None:
            return EventAction.PASS_THROUGH
        self._runtime.select_for_edit(page, context, state, rid)
        if phase == "double_click":
            return EventAction.CONSUME

        coords = context.get("coords") or {}
        origin_physical = tuple(float(v) for v in physical_bounds(context, region["bounds"]))
        handles_3d = _handle_positions_3d(origin_physical)
        center_data = handles_3d["c"]

        if handle_name in _FACE_AXIS_SIDE:
            axis_idx, side = _FACE_AXIS_SIDE[handle_name]
            handle_data = handles_3d[handle_name]
            handle_world = data_to_world_3d(coords, handle_data)
            axis_press_s = (
                ray_axis_parameter(
                    event.ray.origin_world,
                    event.ray.direction_world,
                    handle_world,
                    axis_idx,
                )
                if handle_world is not None
                else None
            )
            self._drag = {
                "kind": "3d",
                "mode": "resize3d_face",
                "view_id": str(event.view_id),
                "page_id": str(page.page_id),
                "page": page,
                "region_id": rid,
                "handle": handle_name,
                "axis_idx": axis_idx,
                "side": side,
                "handle_world": handle_world,
                "axis_press_s": axis_press_s,
                "origin_bounds": tuple(region.get("bounds") or ()),
                "origin_physical": origin_physical,
                "press_viewport": (float(event.viewport_xy[0]), float(event.viewport_xy[1])),
                "moved": False,
                "changed": False,
            }
            return EventAction.CONSUME

        center_world = data_to_world_3d(coords, center_data)
        if center_world is None and self._runtime.canvas is not None:
            try:
                center_world = self._runtime.canvas.map_3d_data_to_world(
                    str(event.view_id), center_data
                )
            except Exception:
                center_world = None
        origin_world = tuple(float(v) for v in event.ray.origin_world)
        direction = np.asarray(event.ray.direction_world, dtype=np.float64)
        norm = float(np.linalg.norm(direction))
        if norm > 1e-15:
            direction = direction / norm
        normal = tuple(float(v) for v in direction)
        plane_point = center_world if center_world is not None else origin_world
        grab = center_data
        world = ray_plane_intersection(
            event.ray.origin_world, event.ray.direction_world, plane_point, normal
        )
        if world is not None:
            mapped = world_to_data_3d(coords, world)
            if mapped is None and self._runtime.canvas is not None:
                try:
                    mapped = self._runtime.canvas.map_3d_world_to_data(str(event.view_id), world)
                except Exception:
                    mapped = None
            if mapped is not None:
                grab = tuple(float(v) for v in mapped)
        if handle_name is not None and handle_name != "c":
            mode = "resize3d_corner"
        else:
            mode = "move3d"
        self._drag = {
            "kind": "3d",
            "mode": mode,
            "view_id": str(event.view_id),
            "page_id": str(page.page_id),
            "page": page,
            "region_id": rid,
            "handle": handle_name or "c",
            "origin_bounds": tuple(region.get("bounds") or ()),
            "origin_physical": origin_physical,
            "grab": grab,
            "plane_point": plane_point,
            "plane_normal": normal,
            "press_viewport": (float(event.viewport_xy[0]), float(event.viewport_xy[1])),
            "moved": False,
            "changed": False,
        }
        return EventAction.CONSUME


class RegionToolProvider:
    """ext.canvas_tools 贡献项。"""

    title = "局部增强区域"
    anchor_id = None

    def __init__(self, runtime):
        self.tool_id = TOOL_ID
        self.tool = runtime.tool
        self.owner_plugin_id = "builtin.local_enhancement"
