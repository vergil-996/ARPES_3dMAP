# -*- coding: utf-8 -*-
"""``builtin:home`` 页面类型：主页三维体显示与独立视图控制器。"""
from __future__ import annotations

import copy
import io
from dataclasses import replace
from typing import Any, Dict, Mapping, Optional

import numpy as np

from bandscope.builtin.display_controls.render_support import (
    integrate_metadata,
    replay_crop_regions,
    resolve_render_spacing,
    rotate_volume_xy,
    rotation_valid_mask,
)
from bandscope.contracts.data import DataKind, DataSnapshot
from bandscope.contracts.errors import ContractError, ErrorCode
from bandscope.contracts.persistence import ExportPayload
from bandscope.core.axis_interval import AxisInterval, AxisSpace, nearest_index
from bandscope.core.axis_units import resolve_axis_unit
from bandscope.core.display_style import new_display_style, resolved_display_style
from bandscope.core.interval_binding import (
    INTERVAL_KIND_AXIS,
    INTERVAL_KIND_TIME,
    IntervalBinding,
)
from bandscope.core.slice_locator_scene import SliceLocatorScene
from bandscope.rendering.drawing_geometry import display_map
from bandscope.rendering.rotation_grid import RotationGrid

#: 数据服务从页面 params 读取的显示状态键（与 ``builtin.data`` 的 _KNOWN_DISPLAY_KEYS 对齐）。
_DISPLAY_KEYS = (
    "frame_index",
    "time_range",
    "slice_axis",
    "slice_index",
    "slice_info",
    "crop_bounds",
    "mask",
    "e_flipped",
    "display_smoothing",
    "z_rotated",
    "rotation_deg",
    "denoise",
    "applied_ops",
)


def _page_params(page: Any) -> Dict[str, Any]:
    provenance = getattr(page, "provenance", None)
    if isinstance(provenance, Mapping):
        params = provenance.get("params")
        if isinstance(params, Mapping):
            return dict(params)
    return {}


def _axis_role(axis: Any, index: int = 0) -> str:
    role = str(getattr(axis, "role", "") or "").strip().upper()
    if role in ("X", "Y", "E"):
        return role
    return ("X", "Y", "E")[index % 3]


def _coords_by_role(axes: Any) -> Dict[str, np.ndarray]:
    result: Dict[str, np.ndarray] = {}
    axes = tuple(axes or ())
    for index, axis in enumerate(axes[:3]):
        role = _axis_role(axis, index)
        result[role] = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
    for role in ("X", "Y", "E"):
        if role not in result:
            result[role] = np.arange(1, dtype=np.float64)
    return result


def _axis_with_values(axis: Any, values: Any) -> Any:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    diffs = np.diff(arr) if arr.size >= 2 else np.asarray([], dtype=np.float64)
    monotonic = bool(diffs.size == 0 or np.all(diffs > 0) or np.all(diffs < 0))
    uniform = bool(diffs.size == 0 or np.allclose(diffs, diffs[0], rtol=1e-9, atol=1e-12))
    return replace(axis, values=arr, is_monotonic=monotonic, is_uniform=uniform)


def _normalize_home_params(raw: Any) -> Dict[str, Any]:
    params = copy.deepcopy(dict(raw)) if isinstance(raw, Mapping) else {}
    if "frame_index" in params and params["frame_index"] is not None:
        value = params["frame_index"]
        if isinstance(value, bool):
            raise ValueError("frame_index 必须是整数。")
        try:
            params["frame_index"] = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("frame_index 必须是整数。") from exc
    if "time_range" in params and params["time_range"] is not None:
        value = params["time_range"]
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError("time_range 必须是两个帧索引的序列。")
        converted = []
        for item in value:
            if isinstance(item, bool):
                raise ValueError("time_range 只能包含整数帧索引。")
            try:
                converted.append(int(item))
            except (TypeError, ValueError) as exc:
                raise ValueError("time_range 只能包含整数帧索引。") from exc
        params["time_range"] = converted
    if params.get("frame_index") is not None and params.get("time_range") is not None:
        raise ValueError("主页参数不能同时设置 frame_index 与 time_range。")
    if "e_flipped" in params:
        params["e_flipped"] = bool(params["e_flipped"])
    if "display_smoothing" in params:
        from bandscope.core.display_style import normalize_display_smoothing

        params["display_smoothing"] = normalize_display_smoothing(params["display_smoothing"])
    if "z_rotated" in params:
        params["z_rotated"] = bool(params["z_rotated"])
    if "rotation_deg" in params and params["rotation_deg"] is not None:
        value = params["rotation_deg"]
        if isinstance(value, bool):
            raise ValueError("rotation_deg 必须是有限数值。")
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("rotation_deg 必须是有限数值。") from exc
        if number != number or abs(number) == float("inf"):
            raise ValueError("rotation_deg 必须是有限数值。")
        params["rotation_deg"] = number
    return params

#: 空间轴下标 → 角色名（与数据服务 / 切片参数口径一致）。
_SPATIAL_ROLES = ("X", "Y", "E")


def _looks_like_index_coords(values: Any) -> bool:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    if arr.size == 0:
        return True
    forward = np.arange(arr.size, dtype=np.float64)
    backward = forward[::-1]
    return bool(np.allclose(arr, forward) or np.allclose(arr, backward))


def _axis_space_from_spec(axis: Any, *, key: str) -> AxisSpace:
    values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
    label = str(getattr(axis, "label", "") or "").strip()
    unit = str(getattr(axis, "unit", "") or "").strip()
    if key == "delay":
        label = label or "时间"
        unit = resolve_axis_unit("delay", unit)
    source = "index" if _looks_like_index_coords(values) else "file"
    return AxisSpace(key, values, label=label or None, unit=unit, source=source)


def _apply_axis_domain(space: AxisSpace, params: Mapping[str, Any]) -> None:
    domain = params.get("axis_domain")
    if not isinstance(domain, Mapping):
        return
    minimum = domain.get("minimum")
    maximum = domain.get("maximum")
    if minimum is None or maximum is None:
        return
    try:
        low = max(float(space.minimum), float(minimum))
        high = min(float(space.maximum), float(maximum))
    except (TypeError, ValueError):
        return
    if high < low:
        low = high = float(minimum)
    space.minimum = low
    space.maximum = high


def _parse_slice_axis(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, np.integer)):
        index = int(value)
        return index if 0 <= index <= 2 else None
    if isinstance(value, str):
        name = value.strip().upper()
        if name in _SPATIAL_ROLES:
            return _SPATIAL_ROLES.index(name)
    return None


def _coerce_crop_bounds(raw: Any) -> Optional[list]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)) or len(raw) != 6:
        return None
    result = []
    for item in raw:
        if isinstance(item, bool):
            return None
        try:
            result.append(int(item))
        except (TypeError, ValueError):
            return None
    return result


def _home_slice_axis(params: Mapping[str, Any]) -> Optional[int]:
    """主页呈现单层切片时返回被塌缩的空间轴下标，否则返回 None。"""
    info = params.get("slice_info")
    if isinstance(info, Mapping) and info.get("axis") is not None:
        axis = _parse_slice_axis(info.get("axis"))
        if axis is not None:
            return axis
    if params.get("slice_axis") is not None:
        axis = _parse_slice_axis(params.get("slice_axis"))
        if axis is not None:
            return axis
    crop = _coerce_crop_bounds(params.get("crop_bounds"))
    if crop is not None:
        collapsed = []
        for index in range(3):
            low, high = crop[2 * index], crop[2 * index + 1]
            low, high = min(low, high), max(low, high)
            if low == high:
                collapsed.append(index)
        return collapsed[0] if len(collapsed) == 1 else None
    regions = params.get("crop_regions")
    if isinstance(regions, (list, tuple)) and regions:
        first = regions[0]
        if isinstance(first, Mapping) and str(first.get("view") or "") == "3d":
            axes = list(first.get("axes") or [])
            bounds = list(first.get("bounds") or [])
            if len(axes) == 3 and len(bounds) == 6:
                flat = [index for index in range(3) if bounds[2 * index] == bounds[2 * index + 1]]
                return flat[0] if len(flat) == 1 else None
    return None


def _home_slice_is_2d(params: Mapping[str, Any]) -> bool:
    """数据服务会按单层切片返回 ``MAP_2D`` 的主页参数（``slice_axis`` / ``slice_info``）。

    与 ``core.data.capture_view_data`` 的解析同口径：显式 ``slice_axis`` 优先，其次
    ``slice_info.axis``。3D 裁剪塌缩一根轴（``crop_regions`` / ``crop_bounds``）仍返回
    三维薄片，不在此列。
    """
    if params.get("slice_axis") is not None:
        return True
    info = params.get("slice_info")
    return isinstance(info, Mapping) and info.get("axis") is not None


def _slice_2d_regions(params: Mapping[str, Any]) -> list:
    """主页单层切片页上的二维裁剪区域（``view == "2d"``）。"""
    regions = params.get("crop_regions")
    if not isinstance(regions, (list, tuple)):
        return []
    return [
        region for region in regions
        if isinstance(region, Mapping) and str(region.get("view") or "") == "2d"
    ]


def _slice_2d_context(snapshot: Any, page: Any, data: Any) -> Dict[str, Any]:
    """主页单层切片结果的二维裁剪上下文（与裁剪工具的上下文同口径）。

    坐标取完整源坐标，``plot_logical_bounds`` 记录当前显示范围在完整网格里的位置，
    选区的 ``logical_bounds`` 因此能与裁剪工具写入的索引对齐。
    """
    axes = tuple(getattr(snapshot, "axes", ()) or ())[:2]
    if len(axes) < 2:
        raise ValueError("主页单层切片页缺少二维坐标轴。")
    x_axis, y_axis = axes[0], axes[1]
    x_key, y_key = _axis_role(x_axis, 0), _axis_role(y_axis, 1)
    if x_key == y_key or x_key not in _SPATIAL_ROLES or y_key not in _SPATIAL_ROLES:
        raise ValueError("主页单层切片页的坐标轴角色无效。")
    normal_role = next(role for role in _SPATIAL_ROLES if role not in (x_key, y_key))
    normal_position = _SPATIAL_ROLES.index(normal_role)
    array = np.asarray(snapshot.array)
    source_id = str(
        getattr(page, "source_id", None) or getattr(snapshot, "source_id", "") or ""
    )
    full_axes: Dict[str, Any] = {}
    if data is not None and source_id:
        try:
            for axis in tuple(data.list_axes(source_id) or ()):
                role = str(getattr(axis, "role", "") or "").strip().upper()
                if role in _SPATIAL_ROLES:
                    full_axes[role] = axis
        except Exception:
            full_axes = {}
    coords: Dict[str, np.ndarray] = {}
    for role in _SPATIAL_ROLES:
        axis = full_axes.get(role)
        if axis is None:
            axis = x_axis if role == x_key else y_axis if role == y_key else None
        values = (
            np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
            if axis is not None else np.asarray([], dtype=np.float64)
        )
        if not values.size:
            raise ValueError(f"主页单层切片页缺少 {role} 轴坐标。")
        coords[role] = values
    full_shape = tuple(int(coords[role].size) for role in _SPATIAL_ROLES)
    x_low, x_up = HomePageProvider._match_axis_bounds(
        coords[x_key], np.asarray(x_axis.values, dtype=np.float64).reshape(-1),
        full_shape[_SPATIAL_ROLES.index(x_key)],
    )
    y_low, y_up = HomePageProvider._match_axis_bounds(
        coords[y_key], np.asarray(y_axis.values, dtype=np.float64).reshape(-1),
        full_shape[_SPATIAL_ROLES.index(y_key)],
    )
    if (x_up - x_low + 1, y_up - y_low + 1) != tuple(array.shape):
        raise ValueError("主页单层切片页的显示范围与完整网格不一致。")
    metadata = getattr(snapshot, "metadata", None)
    slice_meta = metadata.get("slice") if isinstance(metadata, Mapping) else None
    index = 0
    if isinstance(slice_meta, Mapping) and str(slice_meta.get("axis", "")).strip().upper() == normal_role:
        try:
            index = max(0, int(slice_meta.get("index", 0) or 0))
        except (TypeError, ValueError):
            index = 0
    index = min(index, full_shape[normal_position] - 1)
    data_bounds = [0] * 6
    for role, (low, high) in (
        (x_key, (x_low, x_up)), (y_key, (y_low, y_up)), (normal_role, (index, index)),
    ):
        position = _SPATIAL_ROLES.index(role)
        data_bounds[2 * position] = int(low)
        data_bounds[2 * position + 1] = int(high)
    context: Dict[str, Any] = {
        "view": "2d",
        "data": array,
        "coords": coords,
        "full_shape": full_shape,
        "data_bounds": tuple(data_bounds),
        "plot_axes": {
            "x_key": x_key,
            "y_key": y_key,
            "x_label": str(getattr(x_axis, "label", "") or x_key),
            "y_label": str(getattr(y_axis, "label", "") or y_key),
        },
        "plot_logical_bounds": {
            "x_low": int(x_low), "x_up": int(x_up), "y_low": int(y_low), "y_up": int(y_up),
        },
        "slice_info": {"axis": normal_position, "index": int(index)},
        "rotation_angle": float(getattr(snapshot, "rotation_deg", 0.0) or 0.0),
        "e_flip": bool(getattr(snapshot, "e_flipped", False)),
        "crop_empty": not bool(np.any(np.isfinite(array))) if array.size else True,
    }
    mask = getattr(snapshot, "mask", None)
    if mask is not None and np.asarray(mask).shape == array.shape:
        context["spatial_valid_mask"] = np.asarray(mask, dtype=bool)
    return context


def _rotate_single_slice(snapshot, data, page_id):
    """Resample before extracting the plane, preserving raw capture semantics."""
    meta = snapshot.metadata or {}
    plane = meta.get("slice")
    angle = snapshot.rotation_deg
    if not plane or meta.get("rotation_applied") or abs(angle) < 1e-6:
        return snapshot
    source = data.capture_view_data(page_id=page_id, scope="source_raw")
    volume = np.asarray(source.array)
    if volume.ndim == 4:
        if meta.get("time_range") and meta.get("aggregation") == "time_interval_sum":
            low, high = meta["time_range"]
            volume = volume[..., low:high + 1].sum(axis=3, dtype=np.float32)
        else:
            volume = volume[..., int(meta.get("frame_index") or 0)]
    axis = _SPATIAL_ROLES.index(plane["axis"])
    index = int(plane["index"])
    bounds = meta.get("crop_bounds")
    region = [slice(None)] * 3
    if bounds:
        region = [slice(bounds[i], bounds[i + 1] + 1) for i in (0, 2, 4)]
    region[axis] = slice(index, index + 1)
    slab = rotate_volume_xy(volume, angle, region=tuple(region))
    metadata = {**meta, "rotation_applied": True}
    if axis == 2:
        origin = (region[0].start or 0, region[1].start or 0)
        metadata["rotation_grid"] = RotationGrid(
            np.ascontiguousarray(volume[:, :, index]), angle, origin, slab.shape[:2]
        ).masked()
    return replace(snapshot, array=slab.squeeze(axis), metadata=metadata)


def _apply_slice_2d_regions(snapshot: Any, params: Mapping[str, Any], page: Any, data: Any) -> Any:
    """按页参数重放二维裁剪 / 置空区域，返回裁剪后的单层切片快照（仍按横纵轴顺序）。"""
    regions = _slice_2d_regions(params)
    if not regions:
        return snapshot
    context = _slice_2d_context(snapshot, page, data)
    rotation_angle = float(context.get("rotation_angle") or 0.0)
    replayed = replay_crop_regions(context, regions, rotation_angle=rotation_angle)
    if replayed.get("crop_empty"):
        raise ValueError("裁剪范围内没有有效数据。")
    data_out = np.asarray(replayed["data"])
    bounds = dict(replayed.get("plot_logical_bounds") or context["plot_logical_bounds"])
    plot_axes = dict(replayed.get("plot_axes") or context["plot_axes"])
    x_key, y_key = str(plot_axes.get("x_key")), str(plot_axes.get("y_key"))
    coords = context["coords"]
    x_values = np.asarray(coords[x_key], dtype=np.float64).reshape(-1)[
        int(bounds["x_low"]): int(bounds["x_up"]) + 1
    ]
    y_values = np.asarray(coords[y_key], dtype=np.float64).reshape(-1)[
        int(bounds["y_low"]): int(bounds["y_up"]) + 1
    ]
    if tuple(data_out.shape) != (x_values.size, y_values.size):
        raise ValueError("主页单层切片页的裁剪结果与坐标范围不一致。")
    axes = tuple(getattr(snapshot, "axes", ()) or ())[:2]
    new_axes = (_axis_with_values(axes[0], x_values), _axis_with_values(axes[1], y_values))
    normal_role = next(role for role in _SPATIAL_ROLES if role not in (x_key, y_key))
    index = int(context["slice_info"]["index"])
    crop_bounds = [0] * 6
    for role, (low, high) in (
        (x_key, (int(bounds["x_low"]), int(bounds["x_up"]))),
        (y_key, (int(bounds["y_low"]), int(bounds["y_up"]))),
        (normal_role, (index, index)),
    ):
        position = _SPATIAL_ROLES.index(role)
        crop_bounds[2 * position] = low
        crop_bounds[2 * position + 1] = high
    metadata = dict(getattr(snapshot, "metadata", None) or {})
    metadata["crop_bounds"] = tuple(crop_bounds)
    metadata["crop_regions_applied"] = len(regions)
    metadata["result_shape"] = tuple(int(size) for size in data_out.shape)
    grid = metadata.get("rotation_grid")
    if isinstance(grid, RotationGrid):
        valid = replayed.get("spatial_valid_mask")
        metadata["rotation_grid"] = replace(
            grid, origin=(crop_bounds[0], crop_bounds[2]), size=data_out.shape,
        ).masked(valid if valid is not None else np.isfinite(data_out))
    mask = getattr(snapshot, "mask", None)
    new_mask = None
    if mask is not None and np.asarray(mask).shape == np.asarray(snapshot.array).shape:
        mask_context = dict(
            context,
            data=np.asarray(mask, dtype=np.float32),
            spatial_valid_mask=None,
            crop_empty=False,
        )
        try:
            mask_replayed = replay_crop_regions(mask_context, regions, rotation_angle=rotation_angle)
            mask_data = np.asarray(mask_replayed["data"])
            new_mask = np.isfinite(mask_data) & (mask_data > 0)
        except Exception:
            new_mask = None
    return replace(
        snapshot,
        array=np.ascontiguousarray(data_out),
        axes=new_axes,
        mask=new_mask,
        metadata=metadata,
    )


def _home_slice_index(params: Mapping[str, Any], axis_index: int, space: AxisSpace) -> Optional[int]:
    info = params.get("slice_info")
    if isinstance(info, Mapping) and _parse_slice_axis(info.get("axis")) == axis_index:
        if info.get("index") is not None:
            try:
                return int(info.get("index"))
            except (TypeError, ValueError):
                pass
    if params.get("slice_axis") is not None and _parse_slice_axis(params.get("slice_axis")) == axis_index:
        if params.get("slice_index") is not None:
            try:
                return int(params.get("slice_index"))
            except (TypeError, ValueError):
                pass
    crop = _coerce_crop_bounds(params.get("crop_bounds"))
    if crop is not None:
        low, high = crop[2 * axis_index], crop[2 * axis_index + 1]
        low, high = min(low, high), max(low, high)
        if low == high:
            return int(low)
    regions = params.get("crop_regions")
    if isinstance(regions, (list, tuple)) and regions:
        first = regions[0]
        if isinstance(first, Mapping) and str(first.get("view") or "") == "3d":
            bounds = list(first.get("bounds") or [])
            if len(bounds) == 6 and bounds[2 * axis_index] == bounds[2 * axis_index + 1]:
                if space.coords.size:
                    return int(nearest_index(space.coords, float(bounds[2 * axis_index])))
    return None


def _home_time_interval(params: Mapping[str, Any], space: AxisSpace) -> Optional[AxisInterval]:
    coords = space.coords
    if coords.size == 0:
        return None
    interval = None
    frame_raw = params.get("frame_index")
    range_raw = params.get("time_range")
    if frame_raw is not None:
        try:
            index = int(frame_raw)
        except (TypeError, ValueError):
            index = 0
        interval = AxisInterval.from_indices(coords, index, index, locked=True, axis_key="delay")
    elif range_raw is not None:
        if not isinstance(range_raw, (str, bytes)) and isinstance(range_raw, (list, tuple)) and len(range_raw) == 2:
            try:
                low, high = int(range_raw[0]), int(range_raw[1])
            except (TypeError, ValueError):
                low, high = 0, 0
            interval = AxisInterval.from_indices(coords, low, high, axis_key="delay")
            if interval is not None and interval.length == 0.0:
                interval.set_locked(True)
    else:
        state = params.get("time_interval")
        if isinstance(state, Mapping):
            candidate = AxisInterval.from_dict(copy.deepcopy(dict(state)), default_axis_key="delay")
            if candidate is not None and str(candidate.axis_key or "delay") == "delay":
                interval = candidate
        if interval is None:
            interval = AxisInterval.from_indices(coords, 0, 0, locked=True, axis_key="delay")
    if interval is not None:
        interval.set_bounds(space.minimum, space.maximum)
        if interval.length == 0.0:
            interval.set_locked(True)
    return interval


def _home_locator_display(params: Mapping[str, Any]):
    raw = params.get("display_style") if isinstance(params, Mapping) else None
    try:
        style = resolved_display_style(dict(raw)) if isinstance(raw, Mapping) else new_display_style()
    except Exception:
        style = new_display_style()
    try:
        levels = tuple(float(value) for value in style.get("levels", (0.0, 50.0, 100.0)))[:3]
    except (TypeError, ValueError):
        levels = (0.0, 50.0, 100.0)
    if len(levels) != 3:
        levels = (0.0, 50.0, 100.0)
    cmap = str(params.get("colormap") or "magma") if isinstance(params, Mapping) else "magma"
    opacity_mode = str(style.get("opacity_mode") or "linear")
    return (levels, cmap, opacity_mode)


def _home_axis_interval(params: Mapping[str, Any], space: AxisSpace, axis_index: int) -> Optional[AxisInterval]:
    interval = None
    state = params.get("axis_interval")
    if isinstance(state, Mapping):
        candidate = AxisInterval.from_dict(copy.deepcopy(dict(state)), default_axis_key=space.key)
        if candidate is not None and str(candidate.axis_key or space.key) == space.key:
            interval = candidate
    if interval is None:
        index = _home_slice_index(params, axis_index, space)
        if index is not None and space.coords.size:
            index = max(0, min(int(space.coords.size) - 1, int(index)))
            position = float(space.coords[index])
            position = min(max(position, space.minimum), space.maximum)
            interval = AxisInterval(
                space.minimum, space.maximum, low=position, up=position,
                locked=True, axis_key=space.key,
            )
    if interval is None and params.get("low") is not None:
        try:
            low = int(params.get("low"))
            up = int(params.get("up", low))
        except (TypeError, ValueError):
            low = up = 0
        interval = AxisInterval.from_indices(space.coords, low, up, axis_key=space.key)
    if interval is None:
        interval = space.as_interval()
    else:
        interval.set_bounds(space.minimum, space.maximum)
    return interval


def _home_time_write_params(space: AxisSpace, interval: AxisInterval) -> Dict[str, Any]:
    low_idx, up_idx = interval.to_indices(space.coords)
    low_idx, up_idx = int(low_idx), int(up_idx)
    if low_idx == up_idx:
        return {
            "frame_index": low_idx,
            "time_range": None,
            "time_interval": interval.as_dict(),
        }
    return {
        "frame_index": None,
        "time_range": [low_idx, up_idx],
        "time_interval": interval.as_dict(),
    }


def _home_axis_write_params(
    params: Mapping[str, Any],
    space: AxisSpace,
    axis_index: int,
    interval: AxisInterval,
) -> Dict[str, Any]:
    updates: Dict[str, Any] = {
        "axis_interval": interval.as_dict(),
        "axis_key": space.key,
    }
    low_idx = up_idx = mid = 0
    if space.coords.size:
        low_idx, up_idx = interval.to_indices(space.coords)
        low_idx, up_idx = int(low_idx), int(up_idx)
        mid = int(np.clip(nearest_index(space.coords, interval.center), low_idx, up_idx))
        updates.update({"low": low_idx, "up": up_idx, "mid": mid})
    info = params.get("slice_info")
    if isinstance(info, Mapping):
        new_info = copy.deepcopy(dict(info))
        new_info["axis"] = int(axis_index)
        new_info["index"] = int(mid)
        if low_idx != up_idx:
            new_info["range"] = [int(low_idx), int(up_idx)]
            new_info["mode"] = "integral"
        elif "range" in new_info:
            new_info["range"] = [int(low_idx), int(up_idx)]
            if str(new_info.get("mode") or "") == "integral":
                new_info["mode"] = "slice"
        updates["slice_info"] = new_info
    if params.get("slice_axis") is not None:
        updates["slice_axis"] = params.get("slice_axis")
        updates["slice_index"] = int(mid)
    elif params.get("slice_index") is not None:
        updates["slice_index"] = int(mid)
    crop = _coerce_crop_bounds(params.get("crop_bounds"))
    if crop is not None:
        low, high = crop[2 * axis_index], crop[2 * axis_index + 1]
        if min(low, high) == max(low, high):
            crop[2 * axis_index] = int(mid)
            crop[2 * axis_index + 1] = int(mid)
        updates["crop_bounds"] = crop
    return updates


class HomeViewController:
    """主页的三维渲染面由 ``core.canvas`` 宿主，本控制器只保留可迁移的轻量视图状态。"""

    def __init__(self, view_id: str, page: Any, ctx: Any = None) -> None:
        self.view_id = str(view_id or "")
        self.page_id = str(getattr(page, "page_id", "") or "")
        self._ctx = ctx
        self._state: Dict[str, Any] = {"schema_version": 1, "display_state": {}}
        self._focused = False
        self._theme = ""
        self.disposed = 0

    def widget(self) -> Any:
        return None

    def export_view_state(self) -> Optional[Dict[str, Any]]:
        return {
            "schema_version": 1,
            "view_id": self.view_id,
            "page_id": self.page_id,
            "display_state": copy.deepcopy(self._state.get("display_state") or {}),
        }

    def restore_view_state(self, state: Mapping[str, Any]) -> None:
        if not isinstance(state, Mapping):
            return
        if int(state.get("schema_version", 0) or 0) != 1:
            return
        display_state = state.get("display_state")
        if isinstance(display_state, Mapping):
            self._state["display_state"] = copy.deepcopy(dict(display_state))

    def on_theme_changed(self, theme_name: str) -> None:
        self._theme = str(theme_name or "")

    def on_view_focus_changed(self, focused: bool) -> None:
        self._focused = bool(focused)

    def on_page_updated(self, page: Any) -> None:
        if page is not None:
            self.page_id = str(getattr(page, "page_id", "") or self.page_id)

    def dispose(self) -> None:
        if self.disposed:
            return
        self.disposed += 1
        self._ctx = None


class HomePageProvider:
    """``ext.page_types`` 贡献项：``builtin:home``。"""

    page_kind = "builtin:home"
    display_name = "主页"
    requires_source = True
    # 页内原始帧和单层切片由数据服务解析，本提供者再将其映射到显示网格。
    uses_source_snapshot = True
    can_duplicate = True
    surface_kind = "3d"
    export_formats: tuple = ("npz", "mat")

    def __init__(self, ctx: Any = None) -> None:
        self._ctx = ctx

    def _apply_page_denoise(self, page_id: str, snapshot: Any) -> Any:
        if not page_id or snapshot is None or self._ctx is None:
            return snapshot
        try:
            pipeline = self._ctx.get_service("builtin.denoise.pipeline", required=False)
            fn = getattr(pipeline, "apply_page_transform", None)
            if callable(fn):
                return fn(page_id, snapshot)
        except Exception:
            pass
        return snapshot

    def surface_kind_for(self, page: Any) -> str:
        """按页面解析渲染面：主页停在单层切片态时按二维出图（与 1.x 主页切片页同口径）。

        只有显式切片参数会让数据服务返回 ``MAP_2D``；3D 裁剪塌缩一根轴仍返回三维薄片，
        保持 3D 渲染面与 3D 工具栏。
        """
        params = _page_params(page)
        return "2d" if _home_slice_is_2d(params) else "3d"

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: Any) -> Dict[str, Any]:
        raw = init_args.get("params") if isinstance(init_args, Mapping) else {}
        return _normalize_home_params(raw)

    def apply_page_regions(self, page, data, snapshot):
        """仅重放页内选取范围，保留物理数值与坐标顺序。"""
        params = _page_params(page)
        if not params.get("crop_regions"):
            return snapshot
        if snapshot.kind is DataKind.MAP_2D:
            return _apply_slice_2d_regions(snapshot, params, page, data)
        return self._volume_model(page, data, snapshot, dict(params, rotation_deg=0.0))

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> Any:
        if cancel is not None:
            checker = getattr(cancel, "raise_if_cancelled", None)
            if callable(checker):
                checker()
        page_id = str(getattr(page, "page_id", "") or "")
        if data is None:
            raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "主页渲染需要 core.data 服务。")
        snapshot = data.capture_view_data(page_id=page_id, scope="displayed_current")
        params = _page_params(page)
        xy_context = None
        if isinstance(snapshot, DataSnapshot) and snapshot.kind is DataKind.MAP_2D:
            # 单层切片页上的二维裁剪 / 置空必须落到渲染结果里，不能只登记参数。
            snapshot = _rotate_single_slice(snapshot, data, page_id)
            snapshot = _apply_slice_2d_regions(snapshot, params, page, data)
            snapshot = self._apply_page_denoise(page_id, snapshot)
            plane = (snapshot.metadata or {}).get("slice") or {}
            if (isinstance(plane, Mapping) and plane.get("axis") == "E"
                    and (params.get("local_enhancement") or params.get("display_style"))):
                xy_context = _slice_2d_context(snapshot, page, data)
        if isinstance(snapshot, DataSnapshot):
            snapshot = display_map(snapshot)
        keys = (
            "crop_regions",
            "local_enhancement",
            "display_style",
            "colormap",
            "camera_pose",
            "camera",
            "rotation_deg",
        )
        if not isinstance(snapshot, DataSnapshot) or not any(key in params for key in keys):
            return snapshot
        array = np.asarray(snapshot.array)
        if snapshot.kind is not DataKind.VOLUME_3D or array.ndim != 3:
            metadata = integrate_metadata(
                params, array.shape, context=xy_context, base=snapshot.metadata,
                transpose_fields=xy_context is not None,
            )
            return replace(snapshot, metadata=metadata)
        return self._volume_model(page, data, snapshot, params)

    def prepare_volume_preview(self, page, data, snapshot, *, previous=None):
        """在 UI 线程解析服务依赖，只把大体数据的 CPU 显示映射交给工作线程。"""
        if (not isinstance(snapshot, DataSnapshot) or snapshot.kind is not DataKind.VOLUME_3D
                or snapshot.array.ndim != 3 or snapshot.array.size < 500_000):
            return None
        from bandscope.core.display_style import is_independent
        from bandscope.processing import gpu_display

        params = _page_params(page)
        enhancement = params.get("local_enhancement") or {}
        if (gpu_display.enabled() or not is_independent(params.get("display_style"))
                or not isinstance(enhancement, Mapping) or enhancement.get("regions")):
            return None
        return self._volume_model(
            page, data, snapshot, copy.deepcopy(params), defer=True, previous=previous
        )

    @staticmethod
    def _volume_model(page, data, snapshot, params, *, defer=False, previous=None):
        array = np.asarray(snapshot.array)
        role_coords = _coords_by_role(snapshot.axes)
        full_shape = tuple(int(size) for size in array.shape)
        source_id = str(
            getattr(page, "source_id", None) or getattr(snapshot, "source_id", "") or ""
        )
        rotation_angle = float(
            params.get("rotation_deg", getattr(snapshot, "rotation_deg", 0.0)) or 0.0
        )
        rotated = abs(rotation_angle) >= 1e-6
        if rotated:
            array = np.ascontiguousarray(rotate_volume_xy(array, rotation_angle))
        base_context = {
            "view": "3d",
            "data": array,
            "coords": {role: role_coords[role].copy() for role in ("X", "Y", "E")},
            "full_shape": full_shape,
            "data_bounds": (
                0, full_shape[0] - 1, 0, full_shape[1] - 1, 0, full_shape[2] - 1
            ),
            "rotation_angle": rotation_angle,
            "e_flip": bool(getattr(snapshot, "e_flipped", False)),
            "crop_empty": not bool(np.any(np.isfinite(array))) if array.size else True,
        }
        if snapshot.mask is not None:
            valid = np.asarray(snapshot.mask, dtype=bool)
            if rotated:
                valid = rotate_volume_xy(valid.astype(np.float32), rotation_angle) >= 1.0 - 1e-6
            base_context["spatial_valid_mask"] = valid
        if rotated:
            base_context["spatial_valid_mask"] = np.broadcast_to(
                rotation_valid_mask(full_shape, rotation_angle), full_shape
            ).copy()
            if snapshot.mask is not None:
                base_context["spatial_valid_mask"] &= valid
            base_context["crop_empty"] = not bool(
                np.any(np.isfinite(array) & base_context["spatial_valid_mask"])
            ) if array.size else True
        regions = list(params.get("crop_regions") or [])
        context = base_context
        data_out = array
        bounds = base_context["data_bounds"]
        if regions:
            # 早期配方在降序轴上可能按首尾索引保存边界；重放时转换为物理下限、上限。
            for index, region in enumerate(regions):
                if not isinstance(region, Mapping) or region.get("view") != "3d":
                    continue
                limits = list(region.get("bounds", ()))
                for i, role in enumerate(region.get("axes", ())):
                    axis = role_coords.get(role)
                    if axis is not None and axis[0] > axis[-1]:
                        limits[2*i:2*i+2] = sorted(limits[2*i:2*i+2])
                regions[index] = dict(region, bounds=limits)
            replayed = replay_crop_regions(base_context, regions, rotation_angle=rotation_angle)
            if replayed.get("crop_empty"):
                raise ValueError("裁剪范围内没有有效数据。")
            replayed_bounds = tuple(int(v) for v in (replayed.get("data_bounds") or bounds))
            if str(replayed.get("view")) == "3d":
                data_out = np.asarray(replayed["data"])
                bounds = replayed_bounds
                context = dict(replayed)
            else:
                info = dict(replayed.get("slice_info") or {})
                collapsed_axis = int(info.get("axis", 2))
                data_out = np.expand_dims(np.asarray(replayed["data"]), axis=collapsed_axis)
                plot_axes = dict(replayed.get("plot_axes") or {})
                rect = dict(replayed.get("plot_logical_bounds") or {})
                bounds_list = []
                for role_index, role in enumerate(("X", "Y", "E")):
                    if role_index == collapsed_axis:
                        index = int(info.get("index", 0))
                        bounds_list.extend((index, index))
                    else:
                        prefix = "x" if role == plot_axes.get("x_key") else "y"
                        bounds_list.extend((int(rect.get(prefix + "_low", 0)), int(rect.get(prefix + "_up", 0))))
                bounds = tuple(int(v) for v in bounds_list)
                context = dict(base_context, data=data_out, crop_empty=False)
                if replayed.get("spatial_valid_mask") is not None:
                    context["spatial_valid_mask"] = np.expand_dims(replayed["spatial_valid_mask"], axis=collapsed_axis)
            # 显示页上下文统一采用当前显示域的紧凑坐标与边界，使工具上下文与渲染一致。
            context["coords"] = {
                role: np.array(
                    role_coords[role][bounds[2 * i] : bounds[2 * i + 1] + 1],
                    dtype=np.float64,
                    copy=True,
                )
                for i, role in enumerate(("X", "Y", "E"))
            }
            context["full_shape"] = tuple(int(size) for size in np.asarray(data_out).shape)
            context["data_bounds"] = tuple(
                int(value) for size in np.asarray(data_out).shape for value in (0, size - 1)
            )
        coords_new = {
            role: np.array(
                role_coords[role][bounds[2 * i] : bounds[2 * i + 1] + 1],
                dtype=np.float64,
                copy=True,
            )
            for i, role in enumerate(("X", "Y", "E"))
        }
        new_axes = tuple(
            _axis_with_values(axis, coords_new[_axis_role(axis, index)])
            for index, axis in enumerate(snapshot.axes[:3])
        )
        # 重放使用局部索引，网格与坐标轴需要完整源中的绝对边界。
        render_meta = dict(snapshot.metadata or {})
        if rotated and regions and render_meta.get("source_shape") is None:
            render_meta["source_shape"] = full_shape
        if regions and render_meta.get("source_shape") is not None:
            prior = render_meta.get("crop_bounds")
            offsets = (0, 0, 0)
            if isinstance(prior, (list, tuple, np.ndarray)) and len(prior) == 6:
                offsets = tuple(int(prior[i]) for i in (0, 2, 4))
            render_meta["crop_bounds"] = tuple(
                int(value) + offsets[i // 2] for i, value in enumerate(bounds)
            )
        # 增强通道和画布按同一完整域计算间距。
        render_spacing = resolve_render_spacing(
            data,
            source_id,
            render_meta,
            tuple(int(size) for size in np.asarray(data_out).shape),
        )
        context = dict(context)
        context["spacing"] = render_spacing

        def finish():
            metadata = integrate_metadata(
                params, data_out.shape, context=context, base=render_meta,
                previous=previous if data_out is snapshot.array else None,
            )
            metadata["rotation_deg"] = float(rotation_angle)
            metadata["crop_regions_applied"] = len(regions)
            metadata["result_shape"] = tuple(data_out.shape)
            if rotated:
                metadata["rotation_applied"] = True
                # Keep the original rotation center when the crop moves off axis.
                source = snapshot.array[:, :, bounds[4]:bounds[5] + 1]
                grid = RotationGrid(source, rotation_angle, (bounds[0], bounds[2]), data_out.shape[:2])
                valid = context.get("spatial_valid_mask") if regions or snapshot.mask is not None else None
                metadata["rotation_grid"] = grid.masked(valid)
            return replace(
                snapshot,
                array=np.ascontiguousarray(data_out),
                axes=new_axes,
                # 旋转时的画布边角由渲染器处理，不能把填零背景改成缺测数据。
                mask=context.get("spatial_valid_mask") if snapshot.mask is not None else None,
                rotation_deg=rotation_angle,
                metadata=metadata,
            )

        return finish if defer else finish()

    def create_view_controller(self, view_id: str, page: Any, parent_widget: Any, ctx: Any) -> HomeViewController:
        return HomeViewController(view_id, page, ctx)

    def serialize_page(self, page: Any) -> Dict[str, Any]:
        provenance = getattr(page, "provenance", None)
        if isinstance(provenance, Mapping):
            params = provenance.get("params")
            if isinstance(params, Mapping):
                return copy.deepcopy(dict(params))
        return {}

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        return _normalize_home_params(payload if isinstance(payload, Mapping) else {})

    def export_dialog_info(self, page: Any, data: Any = None) -> Dict[str, Any]:
        return {
            "title": "Save current slice cube",
            "default_name": "slice_cube.mat",
            "allow_tabular": False,
        }

    @staticmethod
    def _axis_by_role(snapshot: Any) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        for index, axis in enumerate(tuple(getattr(snapshot, "axes", ()) or ())[:3]):
            role = str(getattr(axis, "role", "") or "").strip().upper()
            if role not in ("X", "Y", "E"):
                role = ("X", "Y", "E")[index % 3]
            result[role] = axis
        return result

    @staticmethod
    def _match_axis_bounds(raw_values: np.ndarray, shown_values: np.ndarray, size: int) -> tuple:
        raw = np.asarray(raw_values, dtype=np.float64).reshape(-1)
        shown = np.asarray(shown_values, dtype=np.float64).reshape(-1)
        if raw.size == 0 or shown.size == 0:
            return 0, max(int(size) - 1, 0)
        def nearest(value: float) -> Optional[int]:
            hits = np.nonzero(np.isclose(raw, float(value), rtol=1e-7, atol=1e-9))[0]
            return int(hits[0]) if hits.size else None
        low = nearest(shown[0])
        high = nearest(shown[-1])
        if low is None and shown.size:
            low = int(np.argmin(np.abs(raw - float(shown[0]))))
        if high is None and shown.size:
            high = int(np.argmin(np.abs(raw - float(shown[-1]))))
        low = max(0, min(int(size) - 1, int(low if low is not None else 0)))
        high = max(0, min(int(size) - 1, int(high if high is not None else int(size) - 1)))
        return min(low, high), max(low, high)

    def export_payload(self, page: Any, format_id: str, data: Any) -> ExportPayload:
        fmt = str(format_id or "").strip().lower()
        if fmt not in self.export_formats:
            raise ContractError(
                ErrorCode.UNSUPPORTED_FORMAT,
                f"{self.page_kind} 不支持导出格式：{format_id!r}",
            )
        if data is None:
            raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "主页导出需要 core.data 服务。")
        page_id = str(getattr(page, "page_id", "") or "")
        try:
            raw = data.capture_view_data(page_id=page_id, scope="source_raw")
        except Exception as exc:
            raise ContractError(ErrorCode.INPUT_UNAVAILABLE, f"无法读取主页来源数据：{exc}") from exc
        raw_array = np.asarray(getattr(raw, "array"))
        if raw_array.ndim == 4:
            sample_source = raw_array
            has_time = True
        elif raw_array.ndim == 3:
            sample_source = raw_array
            has_time = False
        else:
            raise ContractError(ErrorCode.UNSUPPORTED_FORMAT, "主页来源数据必须是 3D 或 4D 体。")
        raw_axes_by_role = self._axis_by_role(raw)
        raw_coords = {}
        for role in ("X", "Y", "E"):
            axis = raw_axes_by_role.get(role)
            raw_coords[role] = (
                np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
                if axis is not None else np.arange(sample_source.shape[("X", "Y", "E").index(role)], dtype=np.float64)
            )
        bounds = [(0, int(sample_source.shape[i]) - 1) for i in range(3)]
        params = _page_params(page)
        explicit_crop = params.get("crop_bounds")
        if isinstance(explicit_crop, (list, tuple, np.ndarray)) and len(explicit_crop) == 6:
            try:
                for i in range(3):
                    low = max(0, min(int(sample_source.shape[i]) - 1, int(explicit_crop[2 * i])))
                    high = max(low, min(int(sample_source.shape[i]) - 1, int(explicit_crop[2 * i + 1])))
                    bounds[i] = (min(low, high), max(low, high))
            except (TypeError, ValueError):
                pass
        if params.get("crop_regions"):
            try:
                displayed = self.compute_render_model(page, data, None)
                shown_axes = self._axis_by_role(displayed)
                for i, role in enumerate(("X", "Y", "E")):
                    shown = np.asarray(
                        getattr(shown_axes.get(role), "values", ()), dtype=np.float64
                    ).reshape(-1)
                    if shown.size:
                        bounds[i] = self._match_axis_bounds(
                            raw_coords[role], shown, int(sample_source.shape[i])
                        )
            except Exception as exc:
                raise ContractError(ErrorCode.INPUT_UNAVAILABLE, f"无法重放主页裁剪：{exc}") from exc
        x_low, x_high = bounds[0]
        y_low, y_high = bounds[1]
        e_low, e_high = bounds[2]
        sliced = sample_source[x_low:x_high + 1, y_low:y_high + 1, e_low:e_high + 1]
        payload: Dict[str, Any] = {
            "sample": np.asarray(sliced, dtype=np.float32),
            "kx": np.asarray(raw_coords["X"][x_low:x_high + 1], dtype=np.float32),
            "ky": np.asarray(raw_coords["Y"][y_low:y_high + 1], dtype=np.float32),
            "E": np.asarray(raw_coords["E"][e_low:e_high + 1], dtype=np.float32),
        }
        scan = getattr(raw, "scan", None)
        delay = None
        scan_type = None
        scan_name = None
        scan_unit = None
        if scan is not None:
            try:
                values = np.asarray(getattr(scan, "values", ()), dtype=np.float64).reshape(-1)
                if values.size:
                    delay = values
            except Exception:
                delay = None
            scan_type = str(getattr(scan, "scan_type", "") or "") or None
            scan_name = str(getattr(scan, "label", "") or "") or None
            scan_unit = str(getattr(scan, "unit", "") or "") or None
        if delay is None:
            delay = np.asarray([], dtype=np.float64)
        low_t, high_t = 0, max(int(delay.size) - 1, 0)
        for key in ("time_range",):
            raw_range = params.get(key)
            if isinstance(raw_range, (list, tuple)) and len(raw_range) == 2:
                try:
                    a, b = sorted((int(raw_range[0]), int(raw_range[1])))
                    low_t = max(0, min(max(int(delay.size) - 1, 0), a))
                    high_t = max(low_t, min(max(int(delay.size) - 1, 0), b))
                except (TypeError, ValueError):
                    pass
        if params.get("frame_index") is not None:
            try:
                frame = max(0, min(max(int(delay.size) - 1, 0), int(params.get("frame_index"))))
                low_t = high_t = frame
            except (TypeError, ValueError):
                pass
        non_time_scan = bool(scan_type and str(scan_type).strip().lower() != "time")
        if non_time_scan and delay.size:
            payload.update(
                {
                    "scan_coordinates": delay.copy(),
                    "scan_type": np.asarray([str(scan_type)]),
                    "scan_name": np.asarray([str(scan_name or scan_type)]),
                    "scan_unit": np.asarray([str(scan_unit or "")]),
                    "scan_range": np.asarray(
                        sorted((float(delay[low_t]), float(delay[high_t]))), dtype=np.float64
                    ),
                    "scan_indices": np.asarray([low_t, high_t], dtype=np.int32),
                }
            )
        else:
            payload["time"] = np.asarray(delay, dtype=np.float32) if has_time or delay.size else np.asarray(delay, dtype=np.float32)
        cropped = (
            x_low != 0 or x_high != int(sample_source.shape[0]) - 1
            or y_low != 0 or y_high != int(sample_source.shape[1]) - 1
            or e_low != 0 or e_high != int(sample_source.shape[2]) - 1
        )
        payload["data_scope_id"] = np.asarray(["full"])
        payload["data_scope_label"] = np.asarray(["完整数据"])
        if cropped:
            payload["crop_bounds"] = np.asarray(
                [x_low, x_high, y_low, y_high, e_low, e_high], dtype=np.int32
            )
        if fmt == "npz":
            buffer = io.BytesIO()
            np.savez(buffer, **{str(key): np.asarray(value) for key, value in payload.items()})
            return ExportPayload(
                format_id="npz",
                suggested_filename="slice_cube.npz",
                mime_type="application/octet-stream",
                data=buffer.getvalue(),
            )
        from scipy.io import savemat

        buffer = io.BytesIO()
        savemat(buffer, {str(key): np.asarray(value) for key, value in payload.items()})
        return ExportPayload(
            format_id="mat",
            suggested_filename="slice_cube.mat",
            mime_type="application/octet-stream",
            data=buffer.getvalue(),
        )

    def interval_binding(self, page: Any, axes: Any, *, kind: str) -> Optional[IntervalBinding]:
        """可选协议：主页的时间轴 / 单层切片轴区间绑定。"""
        params = _page_params(page)
        axes = tuple(axes or ())
        if kind == INTERVAL_KIND_TIME:
            spec = next(
                (axis for axis in axes if str(getattr(axis, "role", "") or "").strip().upper() == "T"),
                None,
            )
            if spec is None:
                return None
            space = _axis_space_from_spec(spec, key="delay")
            interval = _home_time_interval(params, space)
            if interval is None:
                return None

            def write_time(new_interval: AxisInterval, _space: AxisSpace = space) -> Dict[str, Any]:
                return _home_time_write_params(_space, new_interval)

            return IntervalBinding(
                kind=INTERVAL_KIND_TIME,
                space=space,
                interval=interval,
                editable=True,
                write=write_time,
            )
        if kind == INTERVAL_KIND_AXIS:
            axis_index = _home_slice_axis(params)
            if axis_index is None:
                return None
            role = _SPATIAL_ROLES[axis_index]
            spec = next(
                (
                    axis
                    for axis in axes
                    if str(getattr(axis, "role", "") or "").strip().upper() == role
                ),
                None,
            )
            if spec is None:
                return None
            space = _axis_space_from_spec(spec, key=role)
            _apply_axis_domain(space, params)
            interval = _home_axis_interval(params, space, axis_index)
            if interval is None:
                return None

            def write_axis(
                new_interval: AxisInterval,
                _params: Mapping[str, Any] = params,
                _space: AxisSpace = space,
                _axis_index: int = axis_index,
            ) -> Dict[str, Any]:
                return _home_axis_write_params(_params, _space, _axis_index, new_interval)

            return IntervalBinding(
                kind=INTERVAL_KIND_AXIS,
                space=space,
                interval=interval,
                editable=True,
                write=write_axis,
            )
        return None

    def slice_locator_scene(self, page: Any, data: Any) -> Optional[SliceLocatorScene]:
        """可选协议：主页单层切片（3D 裁剪/切片参数塌缩一根轴）的定位器场景。"""

        if data is None:
            return None
        params = _page_params(page)
        axis_index = _home_slice_axis(params)
        if axis_index is None:
            return None
        page_id = str(getattr(page, "page_id", "") or "")
        try:
            snapshot = data.capture_view_data(page_id=page_id, scope="displayed_current")
        except Exception:
            return None
        if not isinstance(snapshot, DataSnapshot) or snapshot.kind is not DataKind.VOLUME_3D:
            return None
        array = np.asarray(snapshot.array)
        if array.ndim != 3 or array.size == 0:
            return None
        axes = tuple(getattr(snapshot, "axes", ()) or ())
        if len(axes) < 3:
            return None
        role = _SPATIAL_ROLES[axis_index]
        spec = None
        for index, axis in enumerate(axes[:3]):
            if _axis_role(axis, index) == role:
                spec = axis
                break
        if spec is None:
            return None
        space = _axis_space_from_spec(spec, key=role)
        _apply_axis_domain(space, params)
        if space.coords.size == 0:
            return None
        interval = _home_axis_interval(params, space, axis_index)
        if interval is None:
            return None
        rotation_value = params.get(
            "rotation_deg", getattr(snapshot, "rotation_deg", 0.0)
        )
        try:
            rotation_angle = float(rotation_value or 0.0)
        except (TypeError, ValueError):
            rotation_angle = 0.0
        volume = np.array(array, dtype=np.float32, copy=True)
        if abs(rotation_angle) >= 1e-6:
            volume = rotate_volume_xy(volume, rotation_angle)
        data_key = (
            page_id,
            str(getattr(page, "source_id", "") or ""),
            int(getattr(snapshot, "data_generation", 0) or 0),
            tuple(int(size) for size in volume.shape),
            int(axis_index),
            repr(params.get("crop_regions") or ()),
            repr(params.get("crop_bounds")),
            round(float(rotation_angle), 6),
        )
        return SliceLocatorScene(
            page_id=page_id,
            axis=int(axis_index),
            space=space,
            interval=interval,
            volume=volume,
            display=_home_locator_display(params),
            include_zero=False,
            flip_desired=bool(
                params.get("e_flipped", False) or getattr(snapshot, "e_flipped", False)
            ),
            exact=True,
            data_key=data_key,
        )



__all__ = ["HomePageProvider", "HomeViewController"]
