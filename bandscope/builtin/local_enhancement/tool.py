# -*- coding: utf-8 -*-
"""局部增强区域编辑工具：经公开 CanvasTool / PointerEvent2D/3D 协议工作。"""
from __future__ import annotations

import numpy as np

from bandscope.contracts.canvas import (
    DEFAULT_EXCLUSIVITY_GROUP,
    EventAction,
    PointerEvent2D,
    PointerEvent3D,
)
from bandscope.core.local_enhancement import (
    geometry,
    logical_bounds,
    matching_regions,
    physical_bounds,
    update_region_bounds,
)

from .state import (
    MAX_REGIONS,
    TOOL_ID,
    physical_point_to_logical,
    region_by_id,
    selected_region,
)


def _ray_plane_point(ray, plane_point, normal):
    origin = np.asarray(ray.origin_world, dtype=np.float64)
    direction = np.asarray(ray.direction_world, dtype=np.float64)
    normal_vec = np.asarray(normal, dtype=np.float64)
    denom = float(np.dot(direction, normal_vec))
    if abs(denom) <= 1e-12:
        return None
    t = float(np.dot(np.asarray(plane_point, dtype=np.float64) - origin, normal_vec)) / denom
    point = origin + t * direction
    if not np.all(np.isfinite(point)):
        return None
    return tuple(float(v) for v in point)


def _point_in_3d_bounds(point, bounds, tolerance=0.0):
    return (
        float(bounds[0]) - tolerance <= float(point[0]) <= float(bounds[1]) + tolerance
        and float(bounds[2]) - tolerance <= float(point[1]) <= float(bounds[3]) + tolerance
        and float(bounds[4]) - tolerance <= float(point[2]) <= float(bounds[5]) + tolerance
    )


def _clamp(value, low, high):
    return max(float(low), min(float(high), float(value)))


class RegionEditTool:
    """2D/3D 局部增强区域的选中、拖动与缩放（指针路由与相机仲裁由画布服务持有）。"""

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
            _, rid, corner = handle.split(":", 2)
            return rid, corner
        region = selected_region(state)
        if region is None:
            return None
        bounds = physical_bounds(context, region["bounds"])
        tol = tuple(float(v) for v in (getattr(event, "pixel_tolerance_data", (0.0, 0.0)) or (0.0, 0.0)))
        tol_x = max(24.0 * tol[0], 1e-12)
        tol_y = max(24.0 * tol[1], 1e-12)
        corners = (
            ("x0y0", (bounds[0], bounds[2])),
            ("x1y0", (bounds[1], bounds[2])),
            ("x0y1", (bounds[0], bounds[3])),
            ("x1y1", (bounds[1], bounds[3])),
        )
        for corner, (cx, cy) in corners:
            if abs(float(point[0]) - float(cx)) <= tol_x and abs(float(point[1]) - float(cy)) <= tol_y:
                return region.get("region_id"), corner
        return None

    def _region_hit_2d(self, event, context, state, point):
        overlay = getattr(event, "hit_overlay_id", None) or ""
        if overlay.startswith("region:"):
            region = region_by_id(state, overlay.split(":", 1)[1])
            if region is not None:
                return region
        tol = tuple(float(v) for v in (getattr(event, "pixel_tolerance_data", (0.0, 0.0)) or (0.0, 0.0)))
        tol_x = max(24.0 * tol[0], 0.0)
        tol_y = max(24.0 * tol[1], 0.0)
        regions = matching_regions(context, state.get("regions", []))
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
        drag = self._active_drag(event.view_id) if phase in ("move", "release") else self._active_drag(event.view_id)
        if phase in ("move", "release"):
            if drag is None or drag.get("kind") != "2d":
                return EventAction.PASS_THROUGH
            if phase == "release":
                self._drag = None
                page = drag.get("page")
                if page is not None:
                    self._runtime.finalize_geometry_change(page)
                return EventAction.CONSUME
            if event.data_xy is None:
                return EventAction.CONSUME
            info = self._runtime.editing_context(page_id=drag["page_id"], create=False)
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
                corner = str(drag.get("corner") or "")
                lx = _clamp(logical[0], dom_x0, dom_x1)
                ly = _clamp(logical[1], dom_y0, dom_y1)
                if corner.startswith("x0"):
                    nx0 = min(lx, x1)
                    nx1 = x1
                else:
                    nx0 = x0
                    nx1 = max(lx, x0)
                if corner.endswith("y0"):
                    ny0 = min(ly, y1)
                    ny1 = y1
                else:
                    ny0 = y0
                    ny1 = max(ly, y0)
                new_bounds = (nx0, nx1, ny0, ny1)
            if new_bounds is not None and tuple(new_bounds) != tuple(region.get("bounds") or ()):
                update_region_bounds(region, tuple(float(v) for v in new_bounds))
                state["revision"] = int(state.get("revision", 0)) + 1
                self._runtime.after_geometry_changed(
                    drag.get("page"), drag.get("view_id"), state=state
                )
            return EventAction.CONSUME
        # press / double_click
        if event.button != "left" or not event.in_axes or event.data_xy is None:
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
        point = tuple(float(v) for v in event.data_xy)
        if phase == "double_click":
            region = self._region_hit_2d(event, context, state, point)
            if region is None:
                return EventAction.PASS_THROUGH
            self._runtime.select_for_edit(page, context, state, region["region_id"])
            return EventAction.CONSUME
        handle = self._handle_hit_2d(event, context, state, point)
        if handle is not None:
            rid, corner = handle
            region = region_by_id(state, rid)
            if region is None:
                return EventAction.PASS_THROUGH
            self._runtime.select_for_edit(page, context, state, rid)
            try:
                grab = physical_point_to_logical(context, point)
            except Exception:
                return EventAction.PASS_THROUGH
            self._drag = {
                "kind": "2d",
                "mode": "resize2d",
                "view_id": str(event.view_id),
                "page_id": str(page.page_id),
                "page": page,
                "region_id": rid,
                "corner": corner,
                "origin_bounds": tuple(region.get("bounds") or ()),
                "grab": grab,
            }
            return EventAction.CONSUME
        region = self._region_hit_2d(event, context, state, point)
        if region is None:
            return EventAction.PASS_THROUGH
        rid = str(region["region_id"])
        self._runtime.select_for_edit(page, context, state, rid)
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
            "corner": "",
            "origin_bounds": tuple(region.get("bounds") or ()),
            "grab": grab,
        }
        return EventAction.CONSUME

    # ------------------------------------------------------------------ 3D
    def _region_hit_3d(self, event, context, state):
        handle = getattr(event, "hit_handle_id", None) or ""
        if handle.startswith("handle3d:"):
            _, rid, corner = handle.split(":", 2)
            if region_by_id(state, rid) is not None:
                return rid, corner
        overlay = getattr(event, "hit_overlay_id", None) or ""
        if overlay.startswith("region:"):
            rid = overlay.split(":", 1)[1]
            if region_by_id(state, rid) is not None:
                return rid, None
        canvas = self._runtime.canvas
        hit_world = getattr(event, "hit_world_xyz", None)
        if canvas is not None and hit_world is not None:
            try:
                data_point = canvas.map_3d_world_to_data(str(event.view_id), tuple(hit_world))
            except Exception:
                data_point = None
            if data_point is not None:
                regions = matching_regions(context, state.get("regions", []))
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

    def _pointer_data_3d(self, drag, event):
        canvas = self._runtime.canvas
        if canvas is None:
            return None
        world = _ray_plane_point(event.ray, drag["plane_point"], drag["plane_normal"])
        if world is None:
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
            if phase == "release":
                self._drag = None
                page = drag.get("page")
                if page is not None:
                    self._runtime.finalize_geometry_change(page)
                return EventAction.CONSUME
            data_point = self._pointer_data_3d(drag, event)
            if data_point is None:
                return EventAction.CONSUME
            info = self._runtime.editing_context(page_id=drag["page_id"], create=False)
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
            grab = drag["grab"]
            physical = list(origin)
            if drag["mode"] == "move3d":
                for axis in range(3):
                    low, high = origin[2 * axis], origin[2 * axis + 1]
                    shift = float(data_point[axis]) - float(grab[axis])
                    shift = _clamp(shift, domain[2 * axis] - low, domain[2 * axis + 1] - high)
                    physical[2 * axis] = low + shift
                    physical[2 * axis + 1] = high + shift
            else:
                corner = str(drag.get("corner") or "111")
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
        rid, corner = self._region_hit_3d(event, context, state)
        if rid is None:
            return EventAction.PASS_THROUGH
        region = region_by_id(state, rid)
        if region is None:
            return EventAction.PASS_THROUGH
        self._runtime.select_for_edit(page, context, state, rid)
        if phase == "double_click":
            return EventAction.CONSUME
        canvas = self._runtime.canvas
        origin_physical = tuple(float(v) for v in physical_bounds(context, region["bounds"]))
        center_data = (
            (origin_physical[0] + origin_physical[1]) / 2.0,
            (origin_physical[2] + origin_physical[3]) / 2.0,
            (origin_physical[4] + origin_physical[5]) / 2.0,
        )
        center_world = None
        if canvas is not None:
            try:
                center_world = canvas.map_3d_data_to_world(str(event.view_id), center_data)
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
        if canvas is not None:
            world = _ray_plane_point(event.ray, plane_point, normal)
            if world is not None:
                try:
                    mapped = canvas.map_3d_world_to_data(str(event.view_id), world)
                except Exception:
                    mapped = None
                if mapped is not None:
                    grab = tuple(float(v) for v in mapped)
        mode = "resize3d" if corner is not None else "move3d"
        self._drag = {
            "kind": "3d",
            "mode": mode,
            "view_id": str(event.view_id),
            "page_id": str(page.page_id),
            "page": page,
            "region_id": rid,
            "corner": corner or "111",
            "origin_bounds": tuple(region.get("bounds") or ()),
            "origin_physical": origin_physical,
            "grab": grab,
            "plane_point": plane_point,
            "plane_normal": normal,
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
