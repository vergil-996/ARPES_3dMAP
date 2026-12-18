# -*- coding: utf-8 -*-
"""局部增强页级状态、显示目标与叠加层原语的纯函数实现。

状态保存在页面参数 params[STATE_KEY] 中（与旧单体一致的绝对采样下标坐标），
几何/统计计算复用 bandscope.core.local_enhancement 与
bandscope.processing.local_enhancement 的纯库函数，不依赖 Qt/VTK。
"""
from __future__ import annotations

import copy
import uuid

import numpy as np

from bandscope.contracts.canvas import (
    Box3D,
    Handle2D,
    Handle3D,
    OverlayStyle,
    Rect2D,
    Text2D,
)
from bandscope.contracts.data import DataKind, DataSnapshot
from bandscope.core.display_style import create_display_state, new_display_style
from bandscope.core.local_enhancement import (
    EnhancementRegion,
    adapt_regions,
    defer_range_locks,
    geometry,
    logical_bounds,
    matching_regions,
    physical_bounds,
    region_slices,
    update_region_bounds,
)
from bandscope.processing.local_enhancement import (
    finite_range,
    outside_samples,
    owned_slices,
    resolve_display,
)

PLUGIN_ID = "builtin.local_enhancement"
STATE_KEY = "local_enhancement"
SHOW_ALL_REGIONS_ID = "__show_all__"
TOOL_ID = "builtin.local_enhancement:region_edit"
LAYER_ID = "builtin.local_enhancement:regions"
DISPLAY_TARGET_ITEM_ID = "anchor:card.display_target"
ACCENT = "#ff8a00"
DIM_ACCENT = "#ffb25e"
MAX_REGIONS = 32

SPATIAL_KEYS = ("X", "Y", "E")


def region_limit_reached(state) -> bool:
    """当前页是否已到达局部增强区域数量上限。"""
    return len(state.get("regions", [])) >= MAX_REGIONS if isinstance(state, dict) else False


def locked_background_range(state):
    """全局锁定时冻结的背景强度范围；无效或未锁定返回 None。"""
    raw = state.get("background_locked_range") if isinstance(state, dict) else None
    try:
        low, high = float(raw[0]), float(raw[1])
    except (TypeError, ValueError, IndexError):
        return None
    if not (np.isfinite(low) and np.isfinite(high)) or high <= low:
        return None
    return (low, high)


def _role_of(axis, fallback):
    role = str(getattr(axis, "role", "") or "").strip()
    return role or fallback


def _axis_display_label(axis, fallback):
    label = str(getattr(axis, "label", "") or "").strip()
    unit = str(getattr(axis, "unit", "") or "").strip()
    if label and unit:
        return f"{label} ({unit})"
    return label or unit or str(fallback)


def axis_labels_for_context(context):
    """返回当前上下文各轴的展示名称（2D 返回 2 项，3D 返回 3 项）。"""
    if not isinstance(context, dict):
        return ()
    if context.get("view") == "2d":
        plot_axes = context.get("plot_axes") or {}
        return (
            str(plot_axes.get("x_label") or plot_axes.get("x_key") or "X"),
            str(plot_axes.get("y_label") or plot_axes.get("y_key") or "Y"),
        )
    if context.get("view") == "3d":
        labels = context.get("axis_labels")
        if isinstance(labels, (list, tuple)) and len(labels) >= 3:
            return tuple(str(v) for v in labels[:3])
        return ("Kx", "Ky", "E")
    return ()


def snapshot_context(snapshot):
    """把 DataSnapshot 转成局部增强纯库约定的显示上下文。"""
    if not isinstance(snapshot, DataSnapshot):
        raise TypeError("snapshot 必须是 DataSnapshot")
    array = np.asarray(snapshot.array)
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    kind = getattr(snapshot, "kind", None)
    common = {
        "include_zero": False,
        "data_generation": int(getattr(snapshot, "data_generation", 0) or 0),
        "source_id": str(getattr(snapshot, "source_id", "") or ""),
        "page_id": getattr(snapshot, "page_id", None),
        "e_flipped": bool(getattr(snapshot, "e_flipped", False)),
        "z_rotated": bool(getattr(snapshot, "z_rotated", False)),
        "rotation_deg": float(getattr(snapshot, "rotation_deg", 0.0) or 0.0),
    }
    if kind is DataKind.VOLUME_3D:
        if array.ndim != 3:
            raise ValueError("三维局部增强需要 (nx, ny, nE) 体数据。")
        if len(axes) < 3:
            raise ValueError("三维快照需要 X/Y/E 三条轴。")
        coords = {}
        axis_labels = []
        for index, fallback in enumerate(SPATIAL_KEYS):
            coords[fallback] = np.asarray(axes[index].values, dtype=np.float64).reshape(-1)
            axis_labels.append(_axis_display_label(axes[index], fallback))
        full_shape = (int(array.shape[0]), int(array.shape[1]), int(array.shape[2]))
        context = dict(common)
        context.update(
            view="3d",
            data=array,
            coords=coords,
            axis_labels=tuple(axis_labels),
            full_shape=full_shape,
            data_bounds=tuple(float(v) for size in full_shape for v in (0, size - 1)),
            spacing=None,
        )
        return context
    if kind is DataKind.MAP_2D:
        if array.ndim != 2:
            raise ValueError("二维局部增强需要二维数组。")
        if len(axes) < 2:
            raise ValueError("二维快照需要两条轴。")
        x_values = np.asarray(axes[0].values, dtype=np.float64).reshape(-1)
        y_values = np.asarray(axes[1].values, dtype=np.float64).reshape(-1)
        x_role = _role_of(axes[0], "X")
        y_role = _role_of(axes[1], "Y")
        present = {x_role, y_role}
        missing = [i for i, role in enumerate(SPATIAL_KEYS) if role not in present]
        slice_axis = int(missing[0]) if missing else 2
        keys = [role for i, role in enumerate(SPATIAL_KEYS) if i != slice_axis]
        # DataSnapshot 的 MAP_2D 既可能是 (len(axis0), len(axis1))（数据服务），
        # 也可能是 (len(axis1), len(axis0))（渲染面约定）；按形状归一为 [axis0, axis1]。
        if array.shape == (x_values.size, y_values.size):
            ordered = array
        elif array.shape == (y_values.size, x_values.size):
            ordered = array.T
        else:
            raise ValueError("二维数组形状与两条轴长度不匹配。")
        if (x_role, y_role) == (keys[0], keys[1]):
            data = np.ascontiguousarray(ordered)
            coords = {keys[0]: x_values, keys[1]: y_values}
        elif (x_role, y_role) == (keys[1], keys[0]):
            data = np.ascontiguousarray(ordered.T)
            coords = {keys[0]: y_values, keys[1]: x_values}
        else:
            data = np.ascontiguousarray(ordered)
            coords = {x_role: x_values, y_role: y_values}
            keys = [x_role, y_role]
            plot_axes_labels = (
                str(getattr(axes[0], "label", "") or x_role),
                str(getattr(axes[1], "label", "") or y_role),
            )
        if (x_role, y_role) == (keys[0], keys[1]) or (x_role, y_role) == (keys[1], keys[0]):
            label_by_key = {x_role: str(getattr(axes[0], "label", "") or x_role)}
            label_by_key[y_role] = str(getattr(axes[1], "label", "") or y_role)
            x_label = label_by_key.get(keys[0], keys[0])
            y_label = label_by_key.get(keys[1], keys[1])
        else:
            x_label = plot_axes_labels[0]
            y_label = plot_axes_labels[1]
        plot_axes = {
            "x_key": keys[0],
            "y_key": keys[1],
            "x_label": x_label,
            "y_label": y_label,
        }
        rect = {
            "x_low": 0,
            "x_up": int(data.shape[0] - 1),
            "y_low": 0,
            "y_up": int(data.shape[1] - 1),
        }
        context = dict(common)
        context.update(
            view="2d",
            data=data,
            coords=coords,
            plot_axes=plot_axes,
            plot_logical_bounds=rect,
            slice_info={"axis": slice_axis, "index": 0},
            full_shape=(int(data.shape[0]), int(data.shape[1])),
        )
        return context
    raise ValueError("局部增强仅支持 MAP_2D 与 VOLUME_3D 快照。")


def create_state():
    state = create_display_state(legacy=False)
    state["selected_id"] = None
    state["show_all_regions"] = False
    return state


def ensure_state(params, context=None):
    """读取或创建页面局域增强状态；存在时顺带修复启用标记与投影几何。"""
    if not isinstance(params, dict):
        raise TypeError("页面参数必须是可变字典。")
    raw = params.get(STATE_KEY)
    if not isinstance(raw, dict):
        state = create_state()
        params[STATE_KEY] = state
    else:
        state = raw
        changed = False
        for region in state.get("regions", []):
            if not region.get("enabled", True):
                region["enabled"] = True
                changed = True
        state.setdefault("background", new_display_style())
        state.setdefault("regions", [])
        state.setdefault("revision", 0)
        state.setdefault("next_label", len(state.get("regions", [])) + 1)
        state.setdefault("common", False)
        state.setdefault("selected_id", None)
        state.setdefault("show_all_regions", False)
        state.setdefault("state_version", 2)
        if changed:
            state["revision"] = int(state.get("revision", 0)) + 1
    if context is not None:
        adapt_regions(context, state)
    return state


def regions_for(context, state):
    return matching_regions(context, state.get("regions", []))


def region_by_id(state, region_id):
    for region in state.get("regions", []):
        if region.get("region_id") == region_id:
            return region
    return None


def selected_region(state):
    region_id = state.get("selected_id") if isinstance(state, dict) else None
    return region_by_id(state, region_id) if region_id else None


def add_region(state, context, style=None):
    """在当前视图域中心创建一个占 1/3 跨度的新区域（R1、R2……）。"""
    _axes, domain = geometry(context)
    bounds = []
    for low, high in zip(domain[::2], domain[1::2]):
        center = (float(low) + float(high)) / 2.0
        half = max((float(high) - float(low)) / 6.0, 1e-6)
        bounds.extend((center - half, center + half))
    number = int(state.get("next_label", len(state.get("regions", [])) + 1) or 1)
    state["next_label"] = number + 1
    region = EnhancementRegion(
        uuid.uuid4().hex,
        f"R{number}",
        context["view"],
        tuple(geometry(context)[0]),
        tuple(bounds),
    ).to_dict()
    region["style"] = copy.deepcopy(style if style is not None else state.get("background") or new_display_style())
    region["label"] = f"R{number}"
    region["default_name"] = f"R{number}"
    region["projection_visible"] = True
    if context["view"] == "3d":
        region["volume_bounds"] = tuple(bounds)
    state.setdefault("regions", []).append(region)
    state["selected_id"] = region["region_id"]
    state["show_all_regions"] = False
    state["revision"] = int(state.get("revision", 0)) + 1
    return region


def delete_region(state, region_id):
    regions = state.get("regions", [])
    index = next((i for i, r in enumerate(regions) if r.get("region_id") == region_id), None)
    if index is None:
        return False
    regions.pop(index)
    if state.get("selected_id") == region_id:
        if regions:
            state["selected_id"] = regions[min(index, len(regions) - 1)].get("region_id")
        else:
            state["selected_id"] = None
    # 删除区域会改变背景归属：解除区域锁定与全局锁定意图（含背景冻结）。
    state.pop("background_locked_range", None)
    state.pop("background_lock_pending", None)
    state.pop("common_locked_range", None)
    state.pop("common_lock_pending", None)
    for region in regions:
        region.pop("locked_range", None)
        region.pop("lock_pending", None)
    state["revision"] = int(state.get("revision", 0)) + 1
    return True


def rename_region(state, region_id, name):
    region = region_by_id(state, region_id)
    name = str(name or "").strip()
    if region is None or not name or name == region.get("name"):
        return False
    region["name"] = name
    region["label"] = name
    state["revision"] = int(state.get("revision", 0)) + 1
    return True


def select_target(state, target_id):
    target = str(target_id or "")
    if target == SHOW_ALL_REGIONS_ID:
        state["show_all_regions"] = True
        return True
    state["show_all_regions"] = False
    if target and region_by_id(state, target) is None:
        return False
    state["selected_id"] = target or None
    return True


def _valid_range(value):
    try:
        low, high = float(value[0]), float(value[1])
    except (TypeError, ValueError, IndexError):
        return None
    if not (np.isfinite(low) and np.isfinite(high)) or high <= low:
        return None
    return (low, high)


def set_regions_locked(state, locked, context=None, fields=None, *, lock_background=True):
    """全局锁定/解锁：每个区域各自锁定自己的实测强度范围，并冻结背景范围。"""
    if locked and fields is None and context is not None:
        fields = resolve_display_fields(context, state, background_range=None)
    resolved = {}
    if isinstance(fields, dict):
        resolved = {r["region_id"]: r for r in fields.get("regions", [])}
    background = None
    if locked and lock_background:
        if isinstance(fields, dict):
            background = _valid_range(fields.get("background_range"))
        if background is None and context is not None:
            background = _valid_range(background_range(context, state))
    for region in state.get("regions", []):
        if locked:
            region.pop("lock_pending", None)
            record = resolved.get(region.get("region_id"))
            data_range = record.get("data_range") if record is not None else None
            if data_range is None and context is not None:
                slices = region_slices(context, region)
                if slices is not None:
                    source = np.asarray(context["data"])
                    style = state.get("common_style") if state.get("common") else region.get("style")
                    data_range = finite_range(source[slices], style)
            region["locked_range"] = _valid_range(data_range)
        else:
            region.pop("locked_range", None)
            region.pop("lock_pending", None)
    if locked:
        if lock_background:
            state["background_locked_range"] = background
            state.pop("background_lock_pending", None)
            if state.get("common"):
                shared = next(
                    (r.get("data_range") for r in resolved.values() if r.get("data_range")),
                    None,
                )
                if shared is None and state.get("regions"):
                    shared = state["regions"][0].get("locked_range")
                state["common_locked_range"] = _valid_range(shared)
                state.pop("common_lock_pending", None)
    else:
        state.pop("background_locked_range", None)
        state.pop("background_lock_pending", None)
        state.pop("common_locked_range", None)
        state.pop("common_lock_pending", None)
    state["revision"] = int(state.get("revision", 0)) + 1
    return True


def lock_active(state, context=None, fields=None):
    """切换当前选中区域的锁定状态；显示全部时不可单区锁定。"""
    if state.get("show_all_regions"):
        return False
    region = selected_region(state)
    if region is None:
        return False
    if region.get("locked_range") is not None:
        region.pop("locked_range", None)
        region.pop("lock_pending", None)
        state["revision"] = int(state.get("revision", 0)) + 1
        return True
    record = None
    if fields is not None:
        record = next((r for r in fields.get("regions", []) if r.get("region_id") == region.get("region_id")), None)
    data_range = record.get("data_range") if record is not None else None
    if data_range is None and context is not None:
        slices = region_slices(context, region)
        if slices is not None:
            source = np.asarray(context["data"])
            data_range = finite_range(source[slices], region.get("style"))
    region["locked_range"] = (
        (float(data_range[0]), float(data_range[1]))
        if data_range is not None and float(data_range[1]) > float(data_range[0])
        else None
    )
    region.pop("lock_pending", None)
    state["revision"] = int(state.get("revision", 0)) + 1
    return True


def unlock_active(state):
    region = selected_region(state)
    if region is None:
        state.pop("common_locked_range", None)
        state.pop("common_lock_pending", None)
    else:
        region.pop("locked_range", None)
        region.pop("lock_pending", None)
    state["revision"] = int(state.get("revision", 0)) + 1
    return True


def any_locked(state):
    if not isinstance(state, dict):
        return False
    if state.get("background_locked_range") is not None or state.get("background_lock_pending"):
        return True
    if state.get("common_locked_range") or state.get("common_lock_pending"):
        return True
    return any(
        region.get("locked_range") is not None or region.get("lock_pending")
        for region in state.get("regions", [])
    )


def _axis_index_coordinates(values, physical):
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    if arr.size == 0:
        raise ValueError("轴坐标不能为空。")
    if arr.size == 1:
        return 0.0
    indices = np.arange(arr.size, dtype=np.float64)
    if arr[0] > arr[-1]:
        arr = arr[::-1]
        indices = indices[::-1]
    return float(np.interp(float(physical), arr, indices))


def physical_point_to_logical(context, point):
    """物理数据坐标 -> 区域逻辑（采样下标）坐标；用于 2D/3D 指针落点。"""
    axes, _domain = geometry(context)
    if len(tuple(point)) != len(axes):
        raise ValueError("坐标维数与当前视图不一致。")
    result = []
    for value, key in zip(point, axes):
        result.append(_axis_index_coordinates(context["coords"][key], value))
    return tuple(result)


def data_bounds_logical(context):
    """当前显示域的绝对逻辑边界 (x0, x1, y0, y1[, e0, e1])。"""
    return tuple(float(v) for v in geometry(context)[1])


def _region_physical_bounds(context, region):
    return tuple(float(v) for v in physical_bounds(context, region["bounds"]))


def _point_in_physical_bounds(point, bounds, tolerance=(0.0, 0.0)):
    tol_x, tol_y = float(tolerance[0]), float(tolerance[1])
    return (
        float(bounds[0]) - tol_x <= float(point[0]) <= float(bounds[1]) + tol_x
        and float(bounds[2]) - tol_y <= float(point[1]) <= float(bounds[3]) + tol_y
    )


def _theme_accent_and_bg():
    try:
        import bandscope.ui.theme as theme

        return str(getattr(theme, "ACCENT", ACCENT) or ACCENT), str(
            getattr(theme, "BG_2", "") or ""
        )
    except Exception:
        return ACCENT, ""


def _handle_cursor_2d(name: str) -> str:
    if name == "c":
        return "size_all"
    has_x0 = "x0" in name
    has_x1 = "x1" in name
    has_y0 = "y0" in name
    has_y1 = "y1" in name
    if (has_x0 or has_x1) and (has_y0 or has_y1):
        return "size_fdiag" if (has_x0 == has_y0) else "size_bdiag"
    if has_x0 or has_x1:
        return "size_horizontal"
    return "size_vertical"


def _handle_cursor_3d(name: str) -> str:
    if name == "c":
        return "size_all"
    if name.startswith("x"):
        return "size_horizontal"
    return "size_vertical"


def _overlay_style(selected, enabled, label="", *, outline_color=""):
    accent, _bg = _theme_accent_and_bg()
    return OverlayStyle(
        color=accent if selected else DIM_ACCENT,
        alpha=1.0 if enabled else 0.45,
        line_width=2.0 if selected else 1.2,
        fill=False,
        z_order=80 if selected else 70,
        visible=True,
        label=str(label or ""),
        outline_color=outline_color,
        dim_volume=False,
    )


def build_overlay_items(context, state, *, editing=False):
    """生成 2D Rect2D/Handle2D 或 3D Box3D/Handle3D 叠加层原语（对齐 1.x 交互盒）。

    - 轮廓可见性与 1.x `_enhancement_outline_regions` 一致：
      * 「全部显示」：展示全部匹配区域轮廓与标号（无手柄）；
      * 单选某区域：只展示该选中区域的轮廓、标号与交互手柄（2D 九手柄 / 3D 七手柄）；
      * 选中「背景」：不绘制区域轮廓与手柄。
    """
    items = []
    if context is None or not isinstance(state, dict):
        return items
    view = context["view"]
    show_all = bool(state.get("show_all_regions"))
    selected_id = None if show_all else state.get("selected_id")
    regions = regions_for(context, state)
    if show_all:
        ordered = list(regions)
    elif selected_id is not None:
        ordered = [r for r in regions if r.get("region_id") == selected_id]
    else:
        ordered = []
    accent, bg_outline = _theme_accent_and_bg()
    for region in ordered:
        if not region.get("projection_visible", True):
            continue
        rid = str(region.get("region_id") or "")
        if not rid:
            continue
        selected = rid == selected_id
        enabled = bool(region.get("enabled", True))
        label = str(region.get("label", region.get("name", rid)))
        bounds = _region_physical_bounds(context, region)
        if view == "2d":
            x0, x1, y0, y1 = bounds[0], bounds[1], bounds[2], bounds[3]
            xm, ym = (x0 + x1) / 2.0, (y0 + y1) / 2.0
            style = _overlay_style(selected, enabled, label, outline_color=bg_outline if selected else "")
            items.append(Rect2D(id=f"region:{rid}", x0=x0, y0=y0, x1=x1, y1=y1, style=style))
            items.append(
                Text2D(
                    id=f"label:{rid}",
                    data_xy=(x0, y1),
                    text=label,
                    style=OverlayStyle(
                        color=style.color,
                        alpha=style.alpha,
                        line_width=1.0,
                        z_order=85,
                        label=label,
                        outline_color=bg_outline,
                    ),
                )
            )
            if selected and editing:
                handles_2d = (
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
                for name, point in handles_2d:
                    items.append(
                        Handle2D(
                            hit_id=f"handle:{rid}:{name}",
                            data_xy=point,
                            hit_radius_px=10.0,
                            cursor=_handle_cursor_2d(name),
                            style=OverlayStyle(
                                color=accent,
                                alpha=1.0,
                                line_width=1.0,
                                fill=True,
                                z_order=90,
                                outline_color=bg_outline,
                                square_handle=len(name) <= 2,
                            ),
                        )
                    )
        else:
            x0, x1, y0, y1, e0, e1 = bounds[0], bounds[1], bounds[2], bounds[3], bounds[4], bounds[5]
            xm, ym, em = (x0 + x1) / 2.0, (y0 + y1) / 2.0, (e0 + e1) / 2.0
            style = _overlay_style(selected, enabled, label)
            items.append(
                Box3D(
                    hit_id=f"region:{rid}",
                    bounds_data=((x0, x1), (y0, y1), (e0, e1)),
                    selectable_faces=True,
                    style=style,
                )
            )
            # 3D 视图不绘制区域标记（R1 等）：盒框只保留线框与手柄，标号仍在浮窗与列表里。
            if selected and editing:
                # 1.x vtkBoxWidget 七手柄：六面中心 + 盒中心。
                handles_3d = (
                    ("x0", (x0, ym, em)),
                    ("x1", (x1, ym, em)),
                    ("y0", (xm, y0, em)),
                    ("y1", (xm, y1, em)),
                    ("e0", (xm, ym, e0)),
                    ("e1", (xm, ym, e1)),
                    ("c", (xm, ym, em)),
                )
                for name, point in handles_3d:
                    items.append(
                        Handle3D(
                            hit_id=f"handle3d:{rid}:{name}",
                            data_xyz=point,
                            radius_px=12.0,
                            cursor=_handle_cursor_3d(name),
                            style=OverlayStyle(
                                color=accent,
                                alpha=1.0,
                                line_width=1.0,
                                fill=True,
                                z_order=90,
                                outline_color=bg_outline,
                            ),
                        )
                    )
    return items


def enhancement_arrays(context, state):
    """返回 (source, owned_slices, outside_samples) 供背景排除统计使用。"""
    source = np.asarray(context["data"])
    owned = owned_slices(context, state)
    outside = outside_samples(source, owned)
    return source, owned, outside


def background_range(context, state, *, style=None, include_zero=False):
    """只统计增强区域之外的样本，区域内的极值不参与背景归一化。"""
    _source, _owned, outside = enhancement_arrays(context, state)
    if style is None:
        style = state.get("background") if isinstance(state, dict) else None
    return finite_range(outside, style, include_zero=bool(include_zero))


def resolve_display_fields(context, state, *, background_range=None, update=("color", "alpha")):
    """解析区域与背景的独立颜色/透明度通道（背景排除区域样本）。"""
    if context is None or not isinstance(state, dict):
        return None
    if background_range is None:
        background_range = locked_background_range(state)
    return resolve_display(
        context,
        state,
        background_locked_range=background_range,
        update=tuple(update),
    )


def describe_enhancement(context, state, *, background_locked_range=None):
    """返回背景/区域统计摘要，便于卡片状态与测试断言。"""
    if context is None or not isinstance(state, dict):
        return None
    source, owned, outside = enhancement_arrays(context, state)
    background_style = state.get("background")
    background = (
        background_locked_range
        or locked_background_range(state)
        or finite_range(outside, background_style)
    )
    records = []
    for region in regions_for(context, state):
        slices = region_slices(context, region)
        values = source[slices] if slices is not None else None
        style = state.get("common_style") if state.get("common") else region.get("style")
        data_range = None
        if values is not None and values.size:
            data_range = region.get("locked_range") or finite_range(values, style)
        records.append(
            {
                "region_id": region.get("region_id"),
                "name": region.get("name"),
                "bounds": tuple(region.get("bounds") or ()),
                "data_range": tuple(data_range) if data_range is not None else None,
                "sample_count": int(values.size) if values is not None else 0,
            }
        )
    return {
        "background_range": tuple(background) if background is not None else None,
        "total_samples": int(source.size),
        "owned_sample_count": int(source.size - outside.size),
        "outside_sample_count": int(outside.size),
        "owned_slice_count": len(owned),
        "regions": records,
    }
