# -*- coding: utf-8 -*-
"""builtin:axis_integral / builtin:axis_integral_crop 页型提供者与轴积分计算。"""
from __future__ import annotations

import copy
import io
import re
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.persistence import ExportPayload
from bandscope.core.axis_interval import AxisInterval, nearest_index
from bandscope.core.data_scope import DataScopeDescriptor, ScopedSpatialArray
from bandscope.core.interval_binding import INTERVAL_KIND_AXIS, INTERVAL_KIND_TIME, IntervalBinding
from bandscope.core.slice_locator_scene import SliceLocatorScene
from bandscope.rendering.rotation_grid import RotationGrid

from .common import (
    AXIS_KEYS,
    AXIS_PLANE_NAMES,
    DEFAULT_LABELS,
    PAGE_KIND_AXIS_INTEGRAL,
    PAGE_KIND_AXIS_INTEGRAL_CROP,
    PLANE_AXIS_INDEX,
    apply_axis_domain,
    axis_interval_params,
    axis_space_from_spec,
    build_map_snapshot,
    capture_source_volume,
    crop_bounds_from_settings,
    find_axis_spec,
    locator_display,
    make_axis_spec,
    page_params,
    source_settings,
    time_interval_binding,
)
from .render_support import (
    integrate_metadata,
    replay_crop_regions,
    rotate_volume_xy,
    rotation_valid_mask,
)


def _resolve_axis_index(params: Mapping[str, Any]) -> int:
    raw = params.get("axis_index")
    if raw is not None and not isinstance(raw, bool):
        try:
            index = int(raw)
            if index in (0, 1, 2):
                return index
        except (TypeError, ValueError):
            pass
    plane = params.get("plane")
    if isinstance(plane, str) and plane.strip().lower() in PLANE_AXIS_INDEX:
        return int(PLANE_AXIS_INDEX[plane.strip().lower()])
    return 2


def _resolve_axis_range(params: Mapping[str, Any], coords, axis_key: str):
    values = np.asarray(coords, dtype=np.float64).reshape(-1)
    if values.size == 0:
        raise ValueError("轴坐标为空，无法生成切片。")
    interval_dict = params.get("axis_interval")
    if "low" in params and "up" in params:
        try:
            low = int(params["low"])
            up = int(params["up"])
        except (TypeError, ValueError):
            low = up = None
        if low is not None and up is not None:
            low = max(0, min(values.size - 1, low))
            up = max(0, min(values.size - 1, up))
            if low > up:
                low, up = up, low
            interval = None
            if isinstance(interval_dict, Mapping):
                try:
                    interval = AxisInterval.from_dict(dict(interval_dict), default_axis_key=axis_key)
                except Exception:
                    interval = None
            if interval is None:
                minimum = float(np.min(values))
                maximum = float(np.max(values))
                low_value = float(min(values[low], values[up]))
                up_value = float(max(values[low], values[up]))
                interval = AxisInterval(
                    minimum, maximum, low=low_value, up=up_value,
                    locked=bool(low == up), axis_key=axis_key,
                )
            mid = int(np.clip(nearest_index(values, interval.center), low, up))
            return low, up, mid, bool(interval.locked), interval.as_dict(), {
                "minimum": float(interval.minimum),
                "maximum": float(interval.maximum),
            }
    if isinstance(interval_dict, Mapping):
        try:
            interval = AxisInterval.from_dict(dict(interval_dict), default_axis_key=axis_key)
        except Exception:
            interval = None
        if interval is not None:
            low, up = interval.to_indices(values)
            low, up = max(0, min(values.size - 1, int(low))), max(0, min(values.size - 1, int(up)))
            if low > up:
                low, up = up, low
            mid = int(np.clip(nearest_index(values, interval.center), low, up))
            return low, up, mid, bool(interval.locked), interval.as_dict(), {
                "minimum": float(interval.minimum),
                "maximum": float(interval.maximum),
            }
    derived = axis_interval_params(values, axis_key)
    return (
        int(derived["low_index"]),
        int(derived["up_index"]),
        int(derived["mid_index"]),
        bool(derived["locked"]),
        dict(derived["axis_interval"]),
        {"minimum": float(derived["minimum"]), "maximum": float(derived["maximum"])},
    )


def _axis_interval_from_params(params: Mapping[str, Any], space, axis_key: str) -> Optional[AxisInterval]:
    coords = np.asarray(getattr(space, "coords", ()), dtype=np.float64).reshape(-1)
    if coords.size == 0:
        return None
    try:
        _low, _up, _mid, _locked, interval_dict, _domain = _resolve_axis_range(
            params, coords, axis_key
        )
    except Exception:
        return None
    interval = AxisInterval.from_dict(dict(interval_dict), default_axis_key=axis_key)
    if interval is None:
        return None
    if str(interval.axis_key or axis_key) != axis_key:
        interval = AxisInterval(
            float(interval.minimum),
            float(interval.maximum),
            low=float(interval.low),
            up=float(interval.up),
            locked=bool(interval.locked),
            axis_key=axis_key,
        )
    interval.set_bounds(space.minimum, space.maximum)
    if interval.length == 0.0:
        interval.set_locked(True)
    return interval


def _axis_binding_write_params(space, axis_key: str, interval: AxisInterval) -> Dict[str, Any]:
    updates: Dict[str, Any] = {
        "axis_interval": interval.as_dict(),
        "axis_key": str(axis_key),
    }
    coords = np.asarray(getattr(space, "coords", ()), dtype=np.float64).reshape(-1)
    if coords.size:
        low_idx, up_idx = interval.to_indices(coords)
        low_idx = max(0, min(int(coords.size) - 1, int(low_idx)))
        up_idx = max(0, min(int(coords.size) - 1, int(up_idx)))
        if low_idx > up_idx:
            low_idx, up_idx = up_idx, low_idx
        mid = int(np.clip(nearest_index(coords, interval.center), low_idx, up_idx))
        updates.update({
            "low": int(low_idx),
            "up": int(up_idx),
            "mid": int(mid),
            "locked": bool(interval.locked),
        })
    return updates


def _axis_interval_binding(params: Mapping[str, Any], axes, axis_index: int) -> Optional[IntervalBinding]:
    axis_key = AXIS_KEYS[int(axis_index)]
    spec = find_axis_spec(axes, axis_key)
    if spec is None:
        return None
    space = axis_space_from_spec(spec, key=axis_key)
    apply_axis_domain(space, params)
    if space.coords.size == 0:
        return None
    interval = _axis_interval_from_params(params, space, axis_key)
    if interval is None:
        return None

    def write(new_interval: AxisInterval, _space=space, _key=axis_key) -> Dict[str, Any]:
        return _axis_binding_write_params(_space, _key, new_interval)

    return IntervalBinding(
        kind=INTERVAL_KIND_AXIS,
        space=space,
        interval=interval,
        editable=True,
        write=write,
    )


@dataclass(frozen=True)
class _LocatorSource:
    """定位器场景的来源几何：紧凑体、有效坐标，以及它在来源网格里的位置。

    ``bounds`` 是紧凑体在来源网格（``grid_shape``）里的绝对边界。父页把裁剪后的
    体按完整域间距摆在这些边界上，缩略图必须用同一套世界坐标，不能把紧凑体
    当成完整数据域重新拉伸。
    """

    volume: np.ndarray
    coords: Dict[str, np.ndarray]
    grid_coords: Dict[str, np.ndarray]
    grid_shape: Tuple[int, int, int]
    bounds: Tuple[int, int, int, int, int, int]

    @property
    def is_cropped(self) -> bool:
        return any(
            self.bounds[2 * axis] != 0 or self.bounds[2 * axis + 1] != self.grid_shape[axis] - 1
            for axis in range(3)
        )

    def matches_volume(self) -> bool:
        """边界是否与紧凑体形状严格对应（对应不上就不能当作用域用）。"""

        return all(
            0 <= self.bounds[2 * axis] <= self.bounds[2 * axis + 1] < self.grid_shape[axis]
            and self.bounds[2 * axis + 1] - self.bounds[2 * axis] + 1
            == int(self.volume.shape[axis])
            for axis in range(3)
        )


def _locator_space(axis_key: str, coords, base_spec):
    """按给定坐标构造定位器轴空间（标签与单位沿用数据源轴规格）。"""

    values = np.asarray(coords, dtype=np.float64).reshape(-1)
    if base_spec is not None:
        spec = make_axis_spec(
            axis_key,
            values,
            label=getattr(base_spec, "label", None) or DEFAULT_LABELS.get(axis_key, axis_key),
            unit=getattr(base_spec, "unit", "") or "",
        )
    else:
        spec = make_axis_spec(axis_key, values)
    return axis_space_from_spec(spec, key=axis_key)


def _axis_locator_volume_and_coords(page, data, params: Mapping[str, Any], *, snapshot_resolver=None):
    """按轴积分计算同一口径抽取来源三维体与有效坐标（旋转 / 裁剪重放之后）。"""

    settings = source_settings(params)
    frozen = params.get("source_3d") if isinstance(params.get("source_3d"), Mapping) else {}
    source_page_id = params.get("source_page_id") or frozen.get("source_page_id")
    info = capture_source_volume(
        data,
        page,
        settings,
        source_page_id=source_page_id,
        snapshot_resolver=snapshot_resolver,
    )
    volume = np.asarray(info["volume"])
    coords = {
        role: np.array(info["coords"][role], dtype=np.float64, copy=True)
        for role in ("X", "Y", "E")
    }
    grid_coords = {role: coords[role].copy() for role in ("X", "Y", "E")}
    rotation_raw = params.get("rotation_deg")
    if rotation_raw is None:
        rotation_raw = frozen.get("rotation_deg", 0.0)
    try:
        rotation = float(rotation_raw or 0.0)
    except (TypeError, ValueError):
        rotation = 0.0
    if abs(rotation) >= 1e-6 and volume.ndim == 3:
        volume = np.ascontiguousarray(rotate_volume_xy(volume, rotation))
    else:
        rotation = 0.0
    grid_shape = (
        tuple(int(size) for size in volume.shape[:3]) if volume.ndim == 3 else (1, 1, 1)
    )

    def _view_of(region: Any) -> str:
        if isinstance(region, Mapping):
            return str(region.get("view") or "")
        return str(getattr(region, "view", "") or "")

    frozen_regions = list(frozen.get("crop_regions") or [])
    page_regions = list(params.get("crop_regions") or [])
    regions_3d = [r for r in frozen_regions if _view_of(r) == "3d"] + [
        r for r in page_regions if _view_of(r) == "3d"
    ]
    source_bounds = (
        0, int(volume.shape[0]) - 1,
        0, int(volume.shape[1]) - 1,
        0, int(volume.shape[2]) - 1,
    ) if volume.ndim == 3 else (0, 0, 0, 0, 0, 0)
    effective_coords = {role: coords[role].copy() for role in ("X", "Y", "E")}
    if regions_3d and volume.ndim == 3:
        ctx_3d = {
            "view": "3d",
            "data": volume,
            "coords": {role: coords[role].copy() for role in ("X", "Y", "E")},
            "full_shape": tuple(int(size) for size in volume.shape[:3]),
            "data_bounds": tuple(int(value) for value in source_bounds),
            "rotation_angle": rotation,
            "crop_empty": not bool(np.any(np.isfinite(volume))) if volume.size else True,
        }
        if abs(rotation) >= 1e-6:
            ctx_3d["spatial_valid_mask"] = np.broadcast_to(
                rotation_valid_mask(volume.shape, rotation), volume.shape
            ).copy()
            ctx_3d["crop_empty"] = not bool(
                np.any(np.isfinite(volume) & ctx_3d["spatial_valid_mask"])
            ) if volume.size else True
        replayed = replay_crop_regions(ctx_3d, regions_3d, rotation_angle=rotation)
        if replayed.get("crop_empty"):
            return None
        if str(replayed.get("view")) == "3d":
            volume = np.asarray(replayed["data"])
            bounds = replayed.get("data_bounds") or source_bounds
            source_bounds = tuple(int(v) for v in bounds)
        else:
            info2d = dict(replayed.get("slice_info") or {})
            collapsed_axis = int(info2d.get("axis", 2))
            data2d = np.asarray(replayed["data"])
            volume = np.expand_dims(data2d, axis=collapsed_axis)
            plot_axes = dict(replayed.get("plot_axes") or {})
            rect = dict(replayed.get("plot_logical_bounds") or {})
            bounds_list = []
            for role_index, role in enumerate(("X", "Y", "E")):
                if role_index == collapsed_axis:
                    index = int(info2d.get("index", 0))
                    bounds_list.extend((index, index))
                else:
                    prefix = "x" if role == plot_axes.get("x_key") else "y"
                    bounds_list.extend(
                        (int(rect.get(prefix + "_low", 0)), int(rect.get(prefix + "_up", 0)))
                    )
            source_bounds = tuple(int(v) for v in bounds_list)
        for i, role in enumerate(("X", "Y", "E")):
            low = max(0, min(int(coords[role].size) - 1, source_bounds[2 * i]))
            high = max(0, min(int(coords[role].size) - 1, source_bounds[2 * i + 1]))
            if low > high:
                low, high = high, low
            effective_coords[role] = np.array(
                coords[role][low: high + 1], dtype=np.float64, copy=True
            )
    else:
        crop = crop_bounds_from_settings(settings, volume.shape)
        if crop is not None and volume.ndim == 3:
            (x0, x1), (y0, y1), (e0, e1) = crop
            volume = volume[x0:x1 + 1, y0:y1 + 1, e0:e1 + 1]
            effective_coords["X"] = np.array(coords["X"][x0:x1 + 1], dtype=np.float64, copy=True)
            effective_coords["Y"] = np.array(coords["Y"][y0:y1 + 1], dtype=np.float64, copy=True)
            effective_coords["E"] = np.array(coords["E"][e0:e1 + 1], dtype=np.float64, copy=True)
            source_bounds = (int(x0), int(x1), int(y0), int(y1), int(e0), int(e1))
    if volume.ndim != 3 or volume.size == 0:
        return None
    return _LocatorSource(
        volume=volume,
        coords=effective_coords,
        grid_coords=grid_coords,
        grid_shape=grid_shape,
        bounds=tuple(int(value) for value in source_bounds),
    )


def _axis_locator_scene(
    page, data, params: Mapping[str, Any], data_axes, *, snapshot_resolver=None
) -> Optional[SliceLocatorScene]:
    axis_index = _resolve_axis_index(params)
    source = _axis_locator_volume_and_coords(
        page, data, params, snapshot_resolver=snapshot_resolver
    )
    if source is None:
        return None
    volume = source.volume
    effective_coords = source.coords
    axis_key = AXIS_KEYS[axis_index]
    axis_coords = np.asarray(effective_coords[axis_key], dtype=np.float64).reshape(-1)
    if axis_coords.size == 0:
        return None
    base_spec = find_axis_spec(data_axes, axis_key)
    space = _locator_space(axis_key, axis_coords, base_spec)
    apply_axis_domain(space, params)
    interval = _axis_interval_from_params(params, space, axis_key)
    if interval is None:
        return None
    scene_volume = volume
    scene_space = space
    scene_interval = interval
    if source.is_cropped and source.matches_volume():
        # 父页把裁剪后的体按完整域间距摆在绝对边界上；缩略图用同一套世界坐标与
        # 取景范围，轴空间也换成完整域坐标，标记下标才能对上裁剪后的盒子。
        descriptor = DataScopeDescriptor(
            "slice_locator", (*source.grid_shape, 1), source.bounds
        )
        scene_volume = ScopedSpatialArray(volume, descriptor)
        scene_space = _locator_space(axis_key, source.grid_coords[axis_key], base_spec)
        apply_axis_domain(scene_space, params)
        scene_interval = AxisInterval(
            scene_space.minimum,
            scene_space.maximum,
            interval.low,
            interval.up,
            locked=interval.locked,
            axis_key=axis_key,
        )
    frozen = params.get("source_3d") if isinstance(params.get("source_3d"), Mapping) else {}
    settings = source_settings(params)
    source_page_id = params.get("source_page_id") or frozen.get("source_page_id")
    data_key = (
        str(getattr(page, "page_id", "") or ""),
        str(source_page_id or ""),
        tuple(int(size) for size in np.asarray(volume).shape),
        str(getattr(page, "source_id", "") or ""),
        repr(settings.get("crop_bounds")),
        repr(settings.get("clip_ranges")),
        repr(params.get("crop_regions") or ()),
        repr(frozen.get("crop_regions") or ()),
        repr(settings.get("time_range")),
        repr(settings.get("time_interval")),
        settings.get("frame_index"),
        round(float(params.get("rotation_deg", frozen.get("rotation_deg", 0.0)) or 0.0), 6),
        tuple(int(value) for value in source.bounds),
        tuple(int(value) for value in source.grid_shape),
    )
    display = locator_display(params)
    return SliceLocatorScene(
        page_id=str(getattr(page, "page_id", "") or ""),
        axis=int(axis_index),
        space=scene_space,
        interval=scene_interval,
        volume=scene_volume,
        display=display,
        include_zero=False,
        flip_desired=bool(params.get("e_flipped", False)),
        exact=True,
        data_key=data_key,
    )


def _rect_tuple(raw, shape) -> Optional[Tuple[int, int, int, int]]:
    if not isinstance(raw, Mapping):
        return None
    try:
        x_low = int(raw.get("x_low", 0))
        x_up = int(raw.get("x_up", int(shape[0]) - 1))
        y_low = int(raw.get("y_low", 0))
        y_up = int(raw.get("y_up", int(shape[1]) - 1))
    except (TypeError, ValueError):
        return None
    x_low, x_up = sorted((x_low, x_up))
    y_low, y_up = sorted((y_low, y_up))
    x_low = max(0, min(int(shape[0]) - 1, x_low))
    x_up = max(0, min(int(shape[0]) - 1, x_up))
    y_low = max(0, min(int(shape[1]) - 1, y_low))
    y_up = max(0, min(int(shape[1]) - 1, y_up))
    if x_low > x_up or y_low > y_up:
        return None
    return x_low, x_up, y_low, y_up


def compute_axis_slice_model(
    page,
    data,
    *,
    crop_page: bool = False,
    cancel: Any = None,
    workspace: Any = None,
    snapshot_resolver: Any = None,
    denoise_pipeline: Any = None,
    for_display: bool = True,
):
    """计算轴积分结果快照与摘要；供提供者、导出与测试共用。"""
    params = page_params(page)
    axis_index = _resolve_axis_index(params)
    settings = source_settings(params)
    frozen = params.get("source_3d") if isinstance(params.get("source_3d"), Mapping) else {}
    source_page_id = params.get("source_page_id") or frozen.get("source_page_id")
    info = capture_source_volume(
        data,
        page,
        settings,
        source_page_id=source_page_id,
        snapshot_resolver=snapshot_resolver,
    )
    volume = np.asarray(info["volume"])
    coords = {role: np.array(info["coords"][role], dtype=np.float64, copy=True) for role in ("X", "Y", "E")}
    base_specs = info["axis_specs"]
    rotation_raw = params.get("rotation_deg")
    if rotation_raw is None:
        rotation_raw = frozen.get("rotation_deg", 0.0)
    try:
        rotation_effective = float(rotation_raw or 0.0)
    except (TypeError, ValueError):
        rotation_effective = 0.0
    if abs(rotation_effective) < 1e-6 or volume.ndim != 3:
        rotation_effective = 0.0

    def _view_of(region: Any) -> str:
        if isinstance(region, Mapping):
            return str(region.get("view") or "")
        return str(getattr(region, "view", "") or "")

    frozen_regions = list(frozen.get("crop_regions") or [])
    page_regions = list(params.get("crop_regions") or [])
    regions_3d = [r for r in frozen_regions if _view_of(r) == "3d"] + [
        r for r in page_regions if _view_of(r) == "3d"
    ]
    regions_2d = [r for r in frozen_regions if _view_of(r) != "3d"] + [
        r for r in page_regions if _view_of(r) != "3d"
    ]

    original_full_shape = tuple(int(size) for size in volume.shape[:3]) if volume.ndim == 3 else (1, 1, 1)
    volume_valid = None
    source_bounds = (
        0, int(volume.shape[0]) - 1,
        0, int(volume.shape[1]) - 1,
        0, int(volume.shape[2]) - 1,
    ) if volume.ndim == 3 else (0, 0, 0, 0, 0, 0)
    # Crop replay needs the complete rotated grid. Otherwise defer sampling
    # until the integration interval is known.
    deferred = bool(rotation_effective and not regions_3d
                    and crop_bounds_from_settings(settings, volume.shape) is None)
    if rotation_effective and not deferred:
        volume = rotate_volume_xy(volume, rotation_effective)
    if regions_3d:
        rotation_3d = rotation_effective
        ctx_3d = {
            "view": "3d",
            "data": volume,
            "coords": {role: coords[role].copy() for role in ("X", "Y", "E")},
            "full_shape": tuple(int(size) for size in volume.shape[:3]),
            "data_bounds": tuple(int(v) for v in source_bounds),
            "rotation_angle": rotation_3d,
            "crop_empty": not bool(np.any(np.isfinite(volume))) if volume.size else True,
        }
        if abs(rotation_3d) >= 1e-6:
            ctx_3d["spatial_valid_mask"] = np.broadcast_to(
                rotation_valid_mask(volume.shape, rotation_3d), volume.shape
            ).copy()
            ctx_3d["crop_empty"] = not bool(
                np.any(np.isfinite(volume) & ctx_3d["spatial_valid_mask"])
            ) if volume.size else True
        replayed = replay_crop_regions(ctx_3d, regions_3d, rotation_angle=rotation_3d)
        if replayed.get("crop_empty"):
            raise ValueError("裁剪范围内没有有效数据。")
        volume_valid = replayed.get("spatial_valid_mask")
        if str(replayed.get("view")) == "3d":
            volume = np.asarray(replayed["data"])
            bounds = replayed.get("data_bounds") or source_bounds
            source_bounds = tuple(int(v) for v in bounds)
        else:
            info2d = dict(replayed.get("slice_info") or {})
            collapsed_axis = int(info2d.get("axis", 2))
            data2d = np.asarray(replayed["data"])
            volume = np.expand_dims(data2d, axis=collapsed_axis)
            if volume_valid is not None:
                volume_valid = np.expand_dims(volume_valid, axis=collapsed_axis)
            plot_axes = dict(replayed.get("plot_axes") or {})
            rect = dict(replayed.get("plot_logical_bounds") or {})
            bounds_list = []
            for role_index, role in enumerate(("X", "Y", "E")):
                if role_index == collapsed_axis:
                    index = int(info2d.get("index", 0))
                    bounds_list.extend((index, index))
                else:
                    prefix = "x" if role == plot_axes.get("x_key") else "y"
                    bounds_list.extend((int(rect.get(prefix + "_low", 0)), int(rect.get(prefix + "_up", 0))))
            source_bounds = tuple(int(v) for v in bounds_list)
        effective_coords = {
            role: np.array(
                coords[role][source_bounds[2 * i] : source_bounds[2 * i + 1] + 1],
                dtype=np.float64,
                copy=True,
            )
            for i, role in enumerate(("X", "Y", "E"))
        }
    else:
        crop = crop_bounds_from_settings(settings, volume.shape)
        if crop is not None:
            (x0, x1), (y0, y1), (e0, e1) = crop
            volume = volume[x0:x1 + 1, y0:y1 + 1, e0:e1 + 1]
            coords["X"] = coords["X"][x0:x1 + 1]
            coords["Y"] = coords["Y"][y0:y1 + 1]
            coords["E"] = coords["E"][e0:e1 + 1]
            source_bounds = (int(x0), int(x1), int(y0), int(y1), int(e0), int(e1))
        else:
            source_bounds = (
                0, int(volume.shape[0]) - 1,
                0, int(volume.shape[1]) - 1,
                0, int(volume.shape[2]) - 1,
            ) if volume.ndim == 3 else (0, 0, 0, 0, 0, 0)
        effective_coords = {role: coords[role].copy() for role in ("X", "Y", "E")}

    axis_key = AXIS_KEYS[axis_index]
    low_full, up_full, mid_full, locked, interval_dict, axis_domain = _resolve_axis_range(
        params, coords[axis_key], axis_key
    )
    offset = 0 if (not regions_3d and crop is not None) else int(source_bounds[2 * axis_index])
    local_dim = int(volume.shape[axis_index]) if volume.ndim == 3 else 1
    low = max(0, min(local_dim - 1, int(low_full) - offset))
    up = max(0, min(local_dim - 1, int(up_full) - offset))
    if low > up:
        low, up = up, low
    local_axis_coords = np.asarray(coords[axis_key], dtype=np.float64).reshape(-1)[offset: offset + local_dim]
    mid = int(np.clip(int(mid_full) - offset, low, up))
    try:
        centre_interval = AxisInterval.from_dict(dict(interval_dict), default_axis_key=axis_key)
        if centre_interval is not None and local_axis_coords.size:
            mid = int(np.clip(nearest_index(local_axis_coords, centre_interval.center), low, up))
    except Exception:
        pass
    if cancel is not None:
        try:
            cancel.raise_if_cancelled()
        except Exception:
            raise
    slicer = [slice(None)] * 3
    slicer[axis_index] = slice(low, up + 1)
    if deferred:
        slab = rotate_volume_xy(volume, rotation_effective, region=tuple(slicer))
    else:
        slab = volume[tuple(slicer)]
    result = np.sum(slab, axis=axis_index, dtype=np.float32)
    remaining = [AXIS_KEYS[i] for i in range(3) if i != axis_index]
    result_coords = {role: np.array(effective_coords[role], dtype=np.float64, copy=True) for role in remaining}
    role_ranges: Dict[str, Tuple[int, int]] = {
        role: (int(source_bounds[2 * ("X", "Y", "E").index(role)]), int(source_bounds[2 * ("X", "Y", "E").index(role) + 1]))
        for role in ("X", "Y", "E")
    }
    rect = _rect_tuple(params.get("crop_rect"), result.shape)
    if rect is None and crop_page:
        rect = _rect_tuple(params.get("crop_base_rect"), result.shape)
    if rect is not None:
        x_low, x_up, y_low, y_up = rect
        result = result[x_low:x_up + 1, y_low:y_up + 1]
        result_coords[remaining[0]] = result_coords[remaining[0]][x_low:x_up + 1]
        result_coords[remaining[1]] = result_coords[remaining[1]][y_low:y_up + 1]
        r0_base = role_ranges[remaining[0]][0]
        r1_base = role_ranges[remaining[1]][0]
        role_ranges[remaining[0]] = (r0_base + int(x_low), r0_base + int(x_up))
        role_ranges[remaining[1]] = (r1_base + int(y_low), r1_base + int(y_up))
    e_flipped = bool(params.get("e_flipped", False))
    rotation_deg = float(rotation_effective)
    z_rotated = bool(params.get("z_rotated", False))

    context_coords: Dict[str, np.ndarray] = {}
    for role_index, role in enumerate(("X", "Y", "E")):
        if role in result_coords:
            context_coords[role] = np.array(result_coords[role], dtype=np.float64, copy=True)
        else:
            context_coords[role] = np.array(effective_coords[role], dtype=np.float64, copy=True)
    full_shape_ctx = tuple(int(context_coords[role].size) for role in ("X", "Y", "E"))
    plot_bounds = {
        "x_low": 0,
        "x_up": max(int(result_coords[remaining[0]].size) - 1, 0),
        "y_low": 0,
        "y_up": max(int(result_coords[remaining[1]].size) - 1, 0),
    }
    context_2d: Dict[str, Any] = {
        "view": "2d",
        "data": result,
        "coords": context_coords,
        "full_shape": full_shape_ctx,
        "plot_axes": {
            "x_key": remaining[0],
            "y_key": remaining[1],
            "x_label": DEFAULT_LABELS.get(remaining[0], remaining[0]),
            "y_label": DEFAULT_LABELS.get(remaining[1], remaining[1]),
        },
        "plot_logical_bounds": plot_bounds,
        "slice_info": {
            "axis": int(axis_index),
            "index": int(mid),
            "mode": "integral",
            "range": (int(low), int(up)),
        },
        "rotation_angle": rotation_deg,
        "e_flip": e_flipped,
        "crop_empty": not bool(np.any(np.isfinite(result))) if result.size else True,
    }
    context_2d["data_bounds"] = (
        0, max(full_shape_ctx[0] - 1, 0),
        0, max(full_shape_ctx[1] - 1, 0),
        0, max(full_shape_ctx[2] - 1, 0),
    )
    if regions_2d:
        replayed_2d = replay_crop_regions(context_2d, regions_2d, rotation_angle=rotation_deg)
        if replayed_2d.get("crop_empty"):
            raise ValueError("裁剪范围内没有有效数据。")
        result = np.asarray(replayed_2d["data"])
        context_2d = replayed_2d
        bounds_2d = dict(replayed_2d.get("plot_logical_bounds") or plot_bounds)
        x_key = str((replayed_2d.get("plot_axes") or context_2d["plot_axes"]).get("x_key", remaining[0]))
        y_key = str((replayed_2d.get("plot_axes") or context_2d["plot_axes"]).get("y_key", remaining[1]))
        x_lo = int(bounds_2d.get("x_low", 0))
        x_hi = int(bounds_2d.get("x_up", context_coords[x_key].size - 1))
        y_lo = int(bounds_2d.get("y_low", 0))
        y_hi = int(bounds_2d.get("y_up", context_coords[y_key].size - 1))
        result_coords = {
            x_key: np.array(context_coords[x_key][x_lo: x_hi + 1], dtype=np.float64, copy=True),
            y_key: np.array(context_coords[y_key][y_lo: y_hi + 1], dtype=np.float64, copy=True),
        }
        r_x_base = role_ranges[x_key][0]
        r_y_base = role_ranges[y_key][0]
        role_ranges[x_key] = (r_x_base + int(x_lo), r_x_base + int(x_hi))
        role_ranges[y_key] = (r_y_base + int(y_lo), r_y_base + int(y_hi))
        remaining = [x_key, y_key]
        # 2D 裁剪后的渲染上下文使用当前显示域的紧凑坐标与逻辑边界，与交互工具快照一致。
        normalized_coords = dict(context_2d.get("coords") or context_coords)
        normalized_coords[x_key] = result_coords[x_key].copy()
        normalized_coords[y_key] = result_coords[y_key].copy()
        size_x = max(int(result_coords[x_key].size), 1)
        size_y = max(int(result_coords[y_key].size), 1)
        context_2d = dict(
            context_2d,
            data=result,
            coords=normalized_coords,
            plot_axes={
                "x_key": x_key,
                "y_key": y_key,
                "x_label": DEFAULT_LABELS.get(x_key, x_key),
                "y_label": DEFAULT_LABELS.get(y_key, y_key),
            },
            plot_logical_bounds={"x_low": 0, "x_up": size_x - 1, "y_low": 0, "y_up": size_y - 1},
            full_shape=(size_x, size_y, 1),
            data_bounds=(0, size_x - 1, 0, size_y - 1, 0, 0),
            rotation_angle=rotation_deg,
            crop_empty=not bool(np.any(np.isfinite(result))) if result.size else True,
        )

    def _spec(role):
        base = base_specs.get(role)
        values = result_coords.get(role, context_coords.get(role, np.zeros(0, dtype=np.float64)))
        label = getattr(base, "label", None) if base is not None else None
        unit = getattr(base, "unit", None) if base is not None else None
        return make_axis_spec(
            role,
            values,
            label=label or DEFAULT_LABELS.get(role, role),
            unit=unit,
            flipped=bool(role == "E" and e_flipped),
        )

    x_axis = _spec(remaining[0])
    y_axis = _spec(remaining[1])
    base_metadata = {
        "integration": "axis_sum",
        "rotation_applied": bool(rotation_deg),
        "plane": AXIS_PLANE_NAMES[axis_index].lower(),
        "axis_index": int(axis_index),
        "low": int(low),
        "up": int(up),
        "mid": int(mid),
        "aggregation": info["aggregation"],
        "frame_index": info["frame_index"],
        "time_range": list(info["time_range"]) if info["time_range"] is not None else None,
        "crop_regions_applied": len(regions_3d) + len(regions_2d),
        "slice_full_shape": list(original_full_shape),
        "slice_axis_roles": [remaining[0], remaining[1]],
        "slice_role_ranges": {k: [int(v[0]), int(v[1])] for k, v in role_ranges.items()},
        "slice_crop_bounds": [int(v) for v in source_bounds],
        "slice_rotation_shape": [int(original_full_shape[0]), int(original_full_shape[1])],
    }
    snapshot_probe = build_map_snapshot(
        result, x_axis, y_axis,
        source_id=info["source_id"], data_generation=info["data_generation"],
        page_id=getattr(page, "page_id", None),
        rotation_deg=rotation_deg, e_flipped=e_flipped, z_rotated=z_rotated,
        metadata=base_metadata,
    )
    # 在色阶/局部增强（integrate_metadata）之前真正应用本页 2D 去噪，确保调色阶与导出均基于去噪后数据
    if denoise_pipeline is not None:
        apply_fn = getattr(denoise_pipeline, "apply_page_transform", None)
        pid = str(getattr(page, "page_id", "") or "")
        if callable(apply_fn) and pid:
            try:
                transformed = apply_fn(pid, snapshot_probe)
                if transformed is not None and getattr(transformed, "array", None) is not None:
                    denoised_arr = np.asarray(transformed.array)
                    if denoised_arr.shape == snapshot_probe.array.shape:
                        snapshot_probe = transformed
                        result = np.ascontiguousarray(denoised_arr.T)
                        context_2d = dict(context_2d, data=result)
                        t_meta = getattr(transformed, "metadata", None)
                        if isinstance(t_meta, Mapping):
                            if "page_denoise_applied_id" in t_meta:
                                base_metadata["page_denoise_applied_id"] = t_meta["page_denoise_applied_id"]
                            if "denoise_execution" in t_meta:
                                base_metadata["denoise_execution"] = copy.deepcopy(t_meta["denoise_execution"])
            except Exception:
                pass
    metadata = integrate_metadata(
        params,
        snapshot_probe.array.shape,
        context=context_2d,
        base=base_metadata,
        transpose_fields=True,
    )
    if for_display and rotation_deg and axis_index == 2 and not metadata.get("page_denoise_applied_id"):
        # E integration commutes with XY geometry. Sum the original samples,
        # keeping the fixed-grid result above for analysis and tabular export.
        start = source_bounds[4] + low
        native = info["volume"][:, :, start:start + up - low + 1]
        origin = (source_bounds[0], source_bounds[2])
        if volume_valid is not None:
            window = RotationGrid(native, rotation_deg, origin, volume.shape[:2])
            keep = window.project_labels(volume_valid[:, :, low:up + 1])
            image = np.sum(native, axis=2, dtype=np.float32, where=keep)
            image[~np.any(keep, axis=2)] = np.nan
        else:
            image = np.sum(native, axis=2, dtype=np.float32)
        grid = RotationGrid(image, rotation_deg, (role_ranges["X"][0], role_ranges["Y"][0]),
                            result.shape)
        valid = context_2d.get("spatial_valid_mask")
        if regions_2d or regions_3d:
            finite = np.isfinite(result)
            valid = finite if valid is None else valid & finite
        metadata["rotation_grid"] = grid.masked(valid)
    snapshot = build_map_snapshot(
        result,
        x_axis,
        y_axis,
        source_id=info["source_id"],
        data_generation=info["data_generation"],
        page_id=getattr(page, "page_id", None),
        rotation_deg=rotation_deg,
        e_flipped=e_flipped,
        z_rotated=z_rotated,
        metadata=metadata,
    )
    # 规范化参数经公开工作区契约写回，绝不就地改写 PageRecord.provenance 的活字典。
    normalized_updates: Dict[str, Any] = {
        "axis_index": int(axis_index),
        "plane": AXIS_PLANE_NAMES[axis_index].lower(),
        "axis_name": ["X轴", "Y轴", "Z轴"][axis_index],
        "low": int(low),
        "up": int(up),
        "mid": int(mid),
        "locked": bool(locked),
    }
    if "axis_interval" not in params:
        normalized_updates["axis_interval"] = dict(interval_dict)
    if "axis_domain" not in params:
        normalized_updates["axis_domain"] = dict(axis_domain)
    if rect is not None and "crop_rect" not in params:
        normalized_updates["crop_rect"] = {
            "x_low": rect[0],
            "x_up": rect[1],
            "y_low": rect[2],
            "y_up": rect[3],
        }
    changed_updates = {
        key: value for key, value in normalized_updates.items() if params.get(key) != value
    }
    if changed_updates and workspace is not None:
        updater = getattr(workspace, "update_page_params", None)
        if callable(updater):
            page_id = str(getattr(page, "page_id", "") or "")
            if page_id:
                try:
                    updater(page_id, changed_updates, recompute=False)
                except Exception:
                    pass
    summary = {
        "axis_index": int(axis_index),
        "low": int(low),
        "up": int(up),
        "mid": int(mid),
        "locked": bool(locked),
        "result": result,
        "x_values": x_axis.values,
        "y_values": y_axis.values,
        "remaining_roles": tuple(remaining),
        "source_info": info,
        "crop_rect": rect,
    }
    return snapshot, summary


class _SurfaceCompanionController:
    """内置 2D 渲染面的伴随页控制器（无自建控件，只满足 PageViewController 协议）。"""

    def __init__(self, view_id: str, page: Any) -> None:
        self.view_id = str(view_id)
        self.page = page
        self.disposed = 0

    def widget(self):
        return None

    def export_view_state(self):
        return {"schema_version": 1}

    def restore_view_state(self, state) -> None:
        return None

    def dispose(self) -> None:
        self.disposed += 1


def _safe_filename(title: str) -> str:
    name = re.sub(r"[\\/:*?\"<>|]+", "_", str(title or "").strip()) or "slice"
    return name[:80]


class _AxisIntegralBase:
    """轴积分页型公共实现；子类声明具体 page_kind 与裁剪行为。"""

    page_kind = PAGE_KIND_AXIS_INTEGRAL
    display_name = "轴积分切片"
    requires_source = True
    can_duplicate = True
    surface_kind = "2d"
    export_formats = ("npz",)
    owner_plugin_id = "builtin.slicing"
    crop_page = False

    def __init__(
        self,
        workspace: Any = None,
        snapshot_resolver: Any = None,
        denoise_provider: Any = None,
    ) -> None:
        self.compute_calls = []
        self.summaries: Dict[str, Any] = {}
        self._workspace = workspace
        #: 派生结果页的来源快照解析器（返回 None 时按原始体抓取）。
        self._snapshot_resolver = snapshot_resolver
        self._denoise_provider = denoise_provider

    def _denoise_service(self) -> Any:
        provider = self._denoise_provider
        if callable(provider):
            try:
                return provider()
            except Exception:
                return None
        return provider

    def _workspace_service(self) -> Any:
        workspace = self._workspace
        if callable(workspace):
            try:
                workspace = workspace()
            except Exception:
                workspace = None
        return workspace

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: Any) -> Dict[str, Any]:
        params = copy.deepcopy(dict(init_args.get("params") or {}))
        plane = params.get("plane")
        if "axis_index" not in params and isinstance(plane, str) and plane.strip().lower() in PLANE_AXIS_INDEX:
            params["axis_index"] = int(PLANE_AXIS_INDEX[plane.strip().lower()])
        if "axis_index" not in params:
            params["axis_index"] = 2
        params["axis_index"] = _resolve_axis_index(params)
        params.setdefault("plane", AXIS_PLANE_NAMES[params["axis_index"]].lower())
        if "source_page_id" not in params and init_args.get("parent_page_id"):
            params["source_page_id"] = str(init_args.get("parent_page_id"))
        if not isinstance(params.get("source_3d"), dict) and "source_page_id" in params:
            params["source_3d"] = {"source_page_id": str(params["source_page_id"])}
        return params

    def compute_analysis_snapshot(self, page, data, cancel=None):
        """按下游保存的参数重新取样；不写视图缓存，去噪由消费页按锁定版本处理。"""
        snapshot, _ = compute_axis_slice_model(
            page, data, crop_page=self.crop_page, cancel=cancel,
            workspace=self._workspace_service(), snapshot_resolver=self._snapshot_resolver,
            for_display=False,
        )
        return snapshot

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> Any:
        self.compute_calls.append(str(getattr(page, "page_id", "")))
        snapshot, summary = compute_axis_slice_model(
            page,
            data,
            crop_page=self.crop_page,
            cancel=cancel,
            workspace=self._workspace_service(),
            snapshot_resolver=self._snapshot_resolver,
            denoise_pipeline=self._denoise_service(),
        )
        self.summaries[str(getattr(page, "page_id", ""))] = summary
        return snapshot

    def create_view_controller(self, view_id: str, page: Any, parent_widget: Any, ctx: Any):
        return _SurfaceCompanionController(view_id, page)

    def serialize_page(self, page: Any) -> Dict[str, Any]:
        return copy.deepcopy(page_params(page))

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        return copy.deepcopy(dict(payload or {}))

    def interval_binding(self, page: Any, axes: Any, *, kind: str):
        """可选协议：轴积分页的轴积分区间与来源时间轴区间绑定。"""

        params = page_params(page)
        axes = tuple(axes or ())
        if kind == INTERVAL_KIND_AXIS:
            try:
                axis_index = _resolve_axis_index(params)
            except Exception:
                return None
            return _axis_interval_binding(params, axes, axis_index)
        if kind == INTERVAL_KIND_TIME:
            return time_interval_binding(params, axes)
        return None

    def slice_locator_scene(self, page: Any, data: Any) -> Optional[SliceLocatorScene]:
        """可选协议：与 2D 轴积分结果同源的三维体定位器场景。"""

        if data is None:
            return None
        params = page_params(page)
        data_axes = None
        source_id = getattr(page, "source_id", None)
        if source_id:
            try:
                data_axes = data.list_axes(str(source_id))
            except Exception:
                data_axes = None
        try:
            return _axis_locator_scene(
                page, data, params, data_axes, snapshot_resolver=self._snapshot_resolver
            )
        except Exception:
            return None

    def export_payload(self, page: Any, format_id: str, data: Any) -> ExportPayload:
        if str(format_id) != "npz":
            raise ValueError(f"不支持的导出格式：{format_id!r}")
        snapshot, summary = compute_axis_slice_model(
            page,
            data,
            crop_page=self.crop_page,
            workspace=self._workspace_service(),
            snapshot_resolver=self._snapshot_resolver,
            denoise_pipeline=self._denoise_service(),
            for_display=False,
        )
        buffer = io.BytesIO()
        np.savez(
            buffer,
            intensity=np.asarray(snapshot.array),
            x=np.asarray(snapshot.axes[0].values),
            y=np.asarray(snapshot.axes[1].values),
            x_label=np.asarray([snapshot.axes[0].label]),
            x_unit=np.asarray([snapshot.axes[0].unit]),
            y_label=np.asarray([snapshot.axes[1].label]),
            y_unit=np.asarray([snapshot.axes[1].unit]),
            axis_index=np.asarray([summary["axis_index"]], dtype=np.int64),
            low=np.asarray([summary["low"]], dtype=np.int64),
            up=np.asarray([summary["up"]], dtype=np.int64),
        )
        title = _safe_filename(getattr(page, "title", "") or self.display_name)
        return ExportPayload(
            format_id="npz",
            suggested_filename=f"{title}.npz",
            mime_type="application/octet-stream",
            data=buffer.getvalue(),
        )


class AxisIntegralProvider(_AxisIntegralBase):
    page_kind = PAGE_KIND_AXIS_INTEGRAL
    display_name = "轴积分切片"
    crop_page = False


class AxisIntegralCropProvider(_AxisIntegralBase):
    page_kind = PAGE_KIND_AXIS_INTEGRAL_CROP
    display_name = "轴积分裁剪切片"
    crop_page = True
