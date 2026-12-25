# -*- coding: utf-8 -*-
"""从冻结来源参数重建能谱分析来源上下文与 EDC 准备来源。

这里集中 2.0 结果页的「冻结来源 → 原始数据聚合 → 3D/2D 上下文」逻辑：
- 创建路径与重算路径共用同一套聚合/裁剪/旋转口径；
- 重算时以结果页自己写回的时间区间覆盖冻结来源的时间选择；
- 只经 core.data 契约抓取原始体，不反射宿主字段，不跨插件导入。
"""
from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot, as_readonly
from bandscope.core.axis_interval import AxisInterval
from bandscope.processing.edc_operation import (
    EMPTY_SOURCE,
    SOURCE_UNAVAILABLE,
    UNSUPPORTED_PAGE_KIND,
    EdcOperationError,
    EdcPreparedSource,
    build_time_metadata,
    freeze_edc_source,
    replay_axis_source_crops,
    source_scope_metadata,
    spatial_source_from_context,
)

from . import common
from .common import SPATIAL_KEYS
from .render_support import replay_crop_regions, rotate_volume_xy, rotation_valid_mask

SOURCE_SETTING_KEYS = (
    "frame_index",
    "time_range",
    "time_interval",
    "crop_bounds",
    "clip_ranges",
)

_AXIS_ROLES = ("X", "Y", "E")


def region_view(region: Any) -> str:
    if isinstance(region, Mapping):
        return str(region.get("view") or "")
    return str(getattr(region, "view", "") or "")


def merged_source_settings(params: Mapping[str, Any], frozen: Any) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    if isinstance(frozen, Mapping):
        for key in SOURCE_SETTING_KEYS:
            if key in frozen:
                result[key] = copy.deepcopy(frozen[key])
    if isinstance(params, Mapping):
        for key in SOURCE_SETTING_KEYS:
            if key in params:
                result[key] = copy.deepcopy(params[key])
    return result


def coords_from_raw_snapshot(raw_snapshot: DataSnapshot) -> Dict[str, np.ndarray]:
    coords = common.snapshot_coords(raw_snapshot)
    for role in SPATIAL_KEYS:
        coords.setdefault(role, np.arange(1, dtype=np.float64))
    scan = getattr(raw_snapshot, "scan", None)
    if scan is not None and getattr(scan, "values", None) is not None:
        coords["delay"] = np.asarray(scan.values, dtype=np.float64).reshape(-1).copy()
    return coords


def _scan_values(raw_snapshot: DataSnapshot, coords: Mapping[str, np.ndarray]) -> np.ndarray:
    scan = getattr(raw_snapshot, "scan", None)
    if scan is not None and getattr(scan, "values", None) is not None:
        return np.asarray(scan.values, dtype=np.float64).reshape(-1)
    delay = coords.get("delay")
    if delay is not None:
        return np.asarray(delay, dtype=np.float64).reshape(-1)
    return np.arange(int(np.asarray(raw_snapshot.array).shape[3]) if np.asarray(raw_snapshot.array).ndim == 4 else 1, dtype=np.float64)


def _interval_indices(scan_values: np.ndarray, raw_interval: Any) -> Tuple[int, int]:
    candidate = None
    if isinstance(raw_interval, Mapping):
        try:
            candidate = AxisInterval.from_dict(copy.deepcopy(dict(raw_interval)), default_axis_key="delay")
        except Exception:
            candidate = None
    elif isinstance(raw_interval, AxisInterval):
        candidate = raw_interval
    if candidate is not None and scan_values.size:
        low, high = candidate.to_indices(scan_values)
        return int(low), int(high)
    if isinstance(raw_interval, (list, tuple)) and not isinstance(raw_interval, (str, bytes)) and len(raw_interval) == 2:
        low_value, high_value = sorted((float(raw_interval[0]), float(raw_interval[1])))
        if scan_values.size:
            minimum = float(np.nanmin(scan_values))
            maximum = float(np.nanmax(scan_values))
            if np.isclose(minimum, maximum):
                maximum = minimum + 0.01
            fake = AxisInterval(minimum, maximum, low=low_value, up=high_value, axis_key="delay")
            low, high = fake.to_indices(scan_values)
            return int(low), int(high)
    return 0, 0


def aggregate_raw_volume(
    raw_snapshot: DataSnapshot,
    settings: Mapping[str, Any],
    *,
    time_override: Optional[AxisInterval] = None,
) -> Tuple[np.ndarray, Dict[str, np.ndarray], Dict[str, Any]]:
    """按冻结来源设置聚合 4D 原始体；重算时 time_override 优先于 time_range/frame_index。"""
    array = np.asarray(raw_snapshot.array)
    coords = coords_from_raw_snapshot(raw_snapshot)
    meta: Dict[str, Any] = {"time_range": None, "frame_index": None, "time_interval": None, "time_indices": None}
    settings = settings if isinstance(settings, Mapping) else {}
    if array.ndim == 4:
        frame_count = int(array.shape[3])
        scan_values = _scan_values(raw_snapshot, coords)
        if time_override is not None:
            low, high = time_override.to_indices(scan_values) if scan_values.size else (0, 0)
            low = max(0, min(frame_count - 1, int(low)))
            high = max(0, min(frame_count - 1, int(high)))
            if low == high:
                volume = np.asarray(array[..., low])
                meta["frame_index"] = int(low)
                meta["time_indices"] = (int(low), int(low))
                meta["time_interval"] = None
            else:
                volume = np.sum(array[..., low : high + 1], axis=3, dtype=np.float32)
                meta["time_range"] = (int(low), int(high))
                meta["time_indices"] = (int(low), int(high))
                meta["time_interval"] = (float(min(scan_values[low], scan_values[high])), float(max(scan_values[low], scan_values[high])))
            return volume, coords, meta
        raw_range = settings.get("time_range")
        raw_interval = settings.get("time_interval")
        frame_index_raw = settings.get("frame_index")
        if (
            raw_range is not None
            and not isinstance(raw_range, (str, bytes))
            and len(tuple(raw_range)) == 2
        ):
            low, high = sorted((int(raw_range[0]), int(raw_range[1])))
            low = max(0, min(frame_count - 1, low))
            high = max(0, min(frame_count - 1, high))
            volume = np.sum(array[..., low : high + 1], axis=3, dtype=np.float32)
            meta["time_range"] = (low, high)
            meta["time_indices"] = (low, high)
            return volume, coords, meta
        if raw_interval is not None:
            if isinstance(raw_interval, Mapping):
                low, high = _interval_indices(scan_values, raw_interval)
                low = max(0, min(frame_count - 1, int(low)))
                high = max(0, min(frame_count - 1, int(high)))
                if low == high:
                    volume = np.asarray(array[..., low])
                    meta["frame_index"] = int(low)
                    meta["time_indices"] = (int(low), int(low))
                else:
                    volume = np.sum(array[..., low : high + 1], axis=3, dtype=np.float32)
                    meta["time_range"] = (int(low), int(high))
                    meta["time_indices"] = (int(low), int(high))
                if scan_values.size:
                    meta["time_interval"] = (float(min(scan_values[low], scan_values[high])), float(max(scan_values[low], scan_values[high])))
                return volume, coords, meta
            if not isinstance(raw_interval, (str, bytes)) and len(tuple(raw_interval)) == 2:
                low_value, high_value = sorted((float(raw_interval[0]), float(raw_interval[1])))
                mask = (scan_values >= low_value) & (scan_values <= high_value)
                if not bool(np.any(mask)):
                    raise ValueError("时间区间不包含任何扫描帧。")
                indices = np.flatnonzero(mask)
                volume = np.sum(array[..., indices], axis=3, dtype=np.float32)
                low, high = int(indices[0]), int(indices[-1])
                meta["time_range"] = (low, high)
                meta["time_indices"] = (low, high)
                meta["time_interval"] = (low_value, high_value)
                return volume, coords, meta
        if frame_index_raw is not None and not isinstance(frame_index_raw, bool):
            index = max(0, min(frame_count - 1, int(frame_index_raw)))
            volume = np.asarray(array[..., index])
            meta["frame_index"] = int(index)
            meta["time_indices"] = (int(index), int(index))
            return volume, coords, meta
        volume = np.asarray(array[..., 0])
        meta["frame_index"] = 0
        meta["time_indices"] = (0, 0)
        return volume, coords, meta
    if array.ndim == 3:
        return np.asarray(array), coords, meta
    raise ValueError("来源数据既不是三维体也不是四维扫描体。")


def parse_crop_bounds(settings: Mapping[str, Any], shape: Sequence[int]) -> Optional[Tuple[Tuple[int, int], ...]]:
    raw = settings.get("crop_bounds") if isinstance(settings, Mapping) else None
    if raw is None and isinstance(settings, Mapping):
        raw = settings.get("clip_ranges")
    if raw is None or isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)) or len(raw) != 6:
        return None
    try:
        values = [int(value) for value in raw]
    except (TypeError, ValueError):
        return None
    pairs = []
    for axis in range(3):
        low, high = sorted((values[2 * axis], values[2 * axis + 1]))
        dim = int(shape[axis])
        if dim <= 0:
            return None
        low = max(0, min(dim - 1, low))
        high = max(0, min(dim - 1, high))
        if low > high:
            return None
        pairs.append((low, high))
    if all(pair == (0, int(shape[i]) - 1) for i, pair in enumerate(pairs)):
        return None
    return tuple(pairs)


def apply_crop_bounds(volume: np.ndarray, coords: Mapping[str, np.ndarray], settings: Mapping[str, Any]) -> Tuple[np.ndarray, Dict[str, np.ndarray], Tuple[int, int, int]]:
    pairs = parse_crop_bounds(settings, volume.shape)
    if pairs is None:
        copied = {role: np.asarray(coords[role], dtype=np.float64).copy() for role in SPATIAL_KEYS}
        if "delay" in coords:
            copied["delay"] = np.asarray(coords["delay"], dtype=np.float64).copy()
        return np.asarray(volume), copied, (0, 0, 0)
    (x0, x1), (y0, y1), (e0, e1) = pairs
    cropped = np.asarray(volume)[x0 : x1 + 1, y0 : y1 + 1, e0 : e1 + 1]
    copied = {role: np.asarray(coords[role], dtype=np.float64).copy() for role in SPATIAL_KEYS}
    copied["X"] = copied["X"][x0 : x1 + 1]
    copied["Y"] = copied["Y"][y0 : y1 + 1]
    copied["E"] = copied["E"][e0 : e1 + 1]
    if "delay" in coords:
        copied["delay"] = np.asarray(coords["delay"], dtype=np.float64).copy()
    return cropped, copied, (x0, y0, e0)


def restore_volume_crop(context: Mapping[str, Any], full_shape: Tuple[int, ...], base: Mapping[str, Any]) -> Dict[str, Any]:
    """裁剪把体压成切片后恢复成三维来源上下文（与运行时口径一致）。"""
    info = dict(context.get("slice_info") or {})
    collapsed_axis = int(info.get("axis", 0))
    collapsed_index = int(info.get("index", 0))
    bounds = [0] * 6
    bounds[2 * collapsed_axis : 2 * collapsed_axis + 2] = [collapsed_index, collapsed_index]
    rect = dict(context.get("plot_logical_bounds") or {})
    plot_axes = dict(context.get("plot_axes") or {})
    for prefix in ("x", "y"):
        key = str(plot_axes.get(prefix + "_key") or "")
        if key in SPATIAL_KEYS:
            axis = SPATIAL_KEYS.index(key)
            low = int(rect.get(prefix + "_low", 0))
            high = int(rect.get(prefix + "_up", low))
            bounds[2 * axis : 2 * axis + 2] = [low, high]
    data = np.expand_dims(np.asarray(context["data"]), axis=collapsed_axis)
    restored = dict(base)
    for key in ("slice_info", "plot_axes", "plot_logical_bounds", "crop_rect"):
        restored.pop(key, None)
    restored["view"] = "3d"
    restored["data"] = data
    restored["coords"] = {
        role: np.asarray((context.get("coords") or base.get("coords") or {})[role], dtype=np.float64).copy()
        for role in SPATIAL_KEYS
    }
    if "delay" in (context.get("coords") or base.get("coords") or {}):
        restored["coords"]["delay"] = np.asarray((context.get("coords") or base.get("coords"))["delay"], dtype=np.float64).copy()
    restored["full_shape"] = tuple(int(size) for size in full_shape)
    restored["data_bounds"] = tuple(int(value) for value in bounds)
    for key in ("spatial_valid_mask", "canvas_mask"):
        if context.get(key) is not None:
            restored[key] = np.expand_dims(np.asarray(context[key], dtype=bool), axis=collapsed_axis)
    restored["crop_empty"] = not bool(np.any(np.isfinite(data))) if data.size else True
    return restored


def capture_raw_snapshot(data: Any, *page_ids: Any) -> DataSnapshot:
    if data is None:
        raise ValueError("数据服务不可用，无法读取来源体数据。")
    seen = []
    for candidate in page_ids:
        text = str(candidate or "")
        if text and text not in seen:
            seen.append(text)
    last_error = None
    for page_id in seen:
        try:
            snapshot = data.capture_view_data(page_id=page_id, scope="source_raw")
            if isinstance(snapshot, DataSnapshot):
                return snapshot
        except Exception as exc:
            last_error = exc
    try:
        snapshot = data.capture_view_data(scope="source_raw")
        if isinstance(snapshot, DataSnapshot):
            return snapshot
    except Exception as exc:
        last_error = exc
    raise ValueError(f"无法读取来源体数据：{last_error}")


def _coord_meta_from_snapshot(snapshot: Any) -> Tuple[Dict[str, str], Dict[str, str]]:
    metadata = getattr(snapshot, "metadata", None)
    metadata = metadata if isinstance(metadata, Mapping) else {}
    sources = metadata.get("coord_sources")
    sources = dict(sources) if isinstance(sources, Mapping) else {}
    units = metadata.get("coord_units")
    units = dict(units) if isinstance(units, Mapping) else {}
    for axis in tuple(getattr(snapshot, "axes", ()) or ()):
        role = str(getattr(axis, "role", "") or "").strip().upper()
        if role not in SPATIAL_KEYS:
            continue
        unit = str(getattr(axis, "unit", "") or "").strip()
        if unit and not units.get(role):
            units[role] = unit
    return sources, units


def _axis_specs_with_values(role_specs: Mapping[str, Any], values_by_role: Mapping[str, np.ndarray]) -> Tuple[AxisSpec, ...]:
    specs = []
    for role in SPATIAL_KEYS:
        base = role_specs.get(role)
        values = np.asarray(values_by_role.get(role, np.arange(1, dtype=np.float64)), dtype=np.float64)
        specs.append(
            common.make_axis_spec(
                role,
                values,
                label=getattr(base, "label", None) if base is not None else None,
                unit=getattr(base, "unit", None) if base is not None else None,
                flipped=bool(getattr(base, "is_flipped_display", False)) if base is not None else False,
            )
        )
    return tuple(specs)


def build_home_display_snapshot(
    raw_snapshot: DataSnapshot,
    params: Mapping[str, Any],
    *,
    time_override: Optional[AxisInterval] = None,
) -> DataSnapshot:
    """由原始体按主页显示口径（时间聚合/切片/裁剪）构造等价的 displayed_current 快照。"""
    params = params if isinstance(params, Mapping) else {}
    volume, coords, meta = aggregate_raw_volume(raw_snapshot, params, time_override=time_override)
    volume, coords, _offset = apply_crop_bounds(volume, coords, params)
    raw_axes = {common.axis_role(axis, index): axis for index, axis in enumerate(tuple(getattr(raw_snapshot, "axes", ()) or ())[:3])}
    slice_axis = params.get("slice_axis")
    slice_index = params.get("slice_index")
    info = params.get("slice_info")
    if isinstance(info, Mapping):
        if slice_axis is None:
            slice_axis = info.get("axis")
        if slice_index is None:
            slice_index = info.get("index")
    roles_out = list(SPATIAL_KEYS)
    range_low = params.get("integral_low")
    range_up = params.get("integral_up")
    if (range_low is None or range_up is None) and isinstance(info, Mapping):
        raw_range = info.get("range")
        if isinstance(raw_range, (list, tuple)) and len(raw_range) == 2:
            range_low, range_up = raw_range[0], raw_range[1]
    if volume.ndim == 3 and slice_axis is not None and (slice_index is not None or range_low is not None):
        try:
            if isinstance(slice_axis, str):
                axis_index = SPATIAL_KEYS.index(slice_axis.strip().upper())
            else:
                axis_index = int(slice_axis)
        except (TypeError, ValueError):
            axis_index = None
        if axis_index is not None and 0 <= axis_index <= 2:
            dim = int(volume.shape[axis_index])
            use_range = False
            low = up = 0
            if range_low is not None and range_up is not None and not isinstance(range_low, bool) and not isinstance(range_up, bool):
                try:
                    low, up = sorted((int(range_low), int(range_up)))
                    use_range = low != up
                except (TypeError, ValueError):
                    use_range = False
            if use_range:
                low = max(0, min(dim - 1, low))
                up = max(0, min(dim - 1, up))
                slicer = [slice(None)] * 3
                slicer[axis_index] = slice(low, up + 1)
                volume = np.sum(volume[tuple(slicer)], axis=axis_index, dtype=np.float32)
            else:
                try:
                    index = int(slice_index if slice_index is not None else range_low)
                except (TypeError, ValueError):
                    index = 0
                index = max(0, min(dim - 1, index))
                volume = np.take(volume, index, axis=axis_index)
            roles_out.pop(axis_index)
    e_flipped = bool(params.get("e_flipped", getattr(raw_snapshot, "e_flipped", False)))
    z_rotated = bool(params.get("z_rotated", getattr(raw_snapshot, "z_rotated", False)))
    try:
        rotation = float(params.get("rotation_deg", getattr(raw_snapshot, "rotation_deg", 0.0)) or 0.0)
    except (TypeError, ValueError):
        rotation = 0.0
    out_axes = []
    values_by_role = {role: np.asarray(coords[role], dtype=np.float64).copy() for role in roles_out}
    for role in roles_out:
        base = raw_axes.get(role)
        out_axes.append(
            common.make_axis_spec(
                role,
                values_by_role[role],
                label=getattr(base, "label", None) if base is not None else None,
                unit=getattr(base, "unit", None) if base is not None else None,
                flipped=bool(role == "E" and e_flipped),
            )
        )
    # MAP_2D 以行对应纵轴，保持与画布和切片提供者一致。
    array = as_readonly(np.asarray(volume.T if volume.ndim == 2 else volume))
    kind = DataKind.VOLUME_3D if array.ndim == 3 else DataKind.MAP_2D
    base_metadata = dict(getattr(raw_snapshot, "metadata", {}) or {})
    time_interval = meta.get("time_interval")
    base_metadata.update(
        {
            "scope": DataScope.DISPLAYED_CURRENT.value,
            "aggregation": "time_interval_sum" if meta.get("time_range") is not None else ("single_frame" if meta.get("frame_index") is not None else "single_volume"),
            "frame_index": meta.get("frame_index"),
            "time_range": list(meta["time_range"]) if meta.get("time_range") is not None else None,
            "time_interval": list(time_interval) if isinstance(time_interval, (list, tuple)) else None,
            "result_shape": tuple(int(size) for size in array.shape),
            "axes_roles": list(roles_out),
            "has_scan_axis": bool(meta.get("time_range") is not None or meta.get("frame_index") is not None or (raw_snapshot.scan is not None and getattr(raw_snapshot.scan, "values", None) is not None)),
            "e_flipped": bool(e_flipped),
            "z_rotated": bool(z_rotated),
            "rotation_deg": float(rotation),
        }
    )
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=kind,
        source_id=str(getattr(raw_snapshot, "source_id", "") or ""),
        array=array,
        axes=tuple(out_axes),
        data_generation=int(getattr(raw_snapshot, "data_generation", 0) or 0),
        scan=getattr(raw_snapshot, "scan", None),
        frame_index=meta.get("frame_index"),
        time_interval=meta.get("time_interval") if isinstance(meta.get("time_interval"), tuple) else None,
        rotation_deg=float(rotation),
        e_flipped=bool(e_flipped),
        z_rotated=bool(z_rotated),
        metadata=base_metadata,
    )


def prepare_home_edc_source(
    data: Any,
    params: Mapping[str, Any],
    *,
    source_page_id: str,
    source_title: str = "",
    time_override: Optional[AxisInterval] = None,
    raw_page_id: Optional[str] = None,
    rotation_override: Optional[float] = None,
) -> EdcPreparedSource:
    """主页来源 EDC 准备；创建路径用实时显示快照，重算路径按时间覆盖从原始体重建。"""
    params = dict(params or {})
    source_page_id = str(source_page_id or "")
    if time_override is None:
        snapshot = data.capture_view_data(page_id=source_page_id, scope="displayed_current")
        context_params = params
    else:
        raw = capture_raw_snapshot(data, raw_page_id, source_page_id)
        snapshot = build_home_display_snapshot(raw, params, time_override=time_override)
        context_params = dict(params)
        context_params["time_interval"] = dict(time_override.as_dict(), axis_key="delay")
    from . import contexts

    context = contexts.context_from_snapshot(snapshot, context_params, apply_page_crop=True)
    if context.get("view") != "3d":
        raise EdcOperationError(UNSUPPORTED_PAGE_KIND, "主页停在二维切片态，不能生成选区 EDC。")
    if context.get("crop_empty"):
        raise EdcOperationError(EMPTY_SOURCE, "当前裁剪链没有剩余数据。")
    source_coords = context.get("coords") or contexts.coords_from_snapshot(snapshot)
    coords = {
        role: np.asarray(source_coords.get(role, np.arange(1, dtype=np.float64)), dtype=np.float64).copy()
        for role in SPATIAL_KEYS
    }
    delay = source_coords.get("delay")
    if delay is None:
        snapshot_scan = getattr(snapshot, "scan", None)
        if snapshot_scan is not None and getattr(snapshot_scan, "values", None) is not None:
            delay = np.asarray(snapshot_scan.values, dtype=np.float64).reshape(-1)
    if delay is not None:
        coords["delay"] = np.asarray(delay, dtype=np.float64).reshape(-1).copy()
    data_array, full_shape, data_bounds, valid_mask = spatial_source_from_context(context, coords, context.get("data"))
    angle = float(
        rotation_override
        if rotation_override is not None
        else (
            context.get("rotation_angle", params.get("rotation_deg", getattr(snapshot, "rotation_deg", 0.0)))
            or 0.0
        )
    )
    metadata = getattr(snapshot, "metadata", None)
    metadata = metadata if isinstance(metadata, Mapping) else {}
    time_metadata: Dict[str, Any] = {}
    if "delay" in coords:
        time_range = metadata.get("time_range")
        frame_index = metadata.get("frame_index")
        if time_range is not None and not isinstance(time_range, (str, bytes)) and len(tuple(time_range)) == 2:
            indices = (int(time_range[0]), int(time_range[1]))
        elif frame_index is not None:
            indices = (int(frame_index), int(frame_index))
        else:
            indices = (0, 0)
        time_interval_arg = context_params.get("time_interval") or metadata.get("time_interval")
        try:
            time_metadata = build_time_metadata(coords, indices, time_interval_arg)
        except Exception:
            time_metadata = {}
    coord_sources, coord_units = _coord_meta_from_snapshot(snapshot)
    frozen_params = {k: v for k, v in params.items()}
    prepared = EdcPreparedSource(
        data=data_array,
        coords=coords,
        full_shape=tuple(int(size) for size in full_shape),
        view="3d",
        data_bounds=tuple(int(value) for value in data_bounds),
        axis_index=None,
        normal_index_bounds=None,
        valid_mask=valid_mask,
        rotation_angle=angle,
        source_page_id=source_page_id,
        source_page_kind="home",
        source_title=str(source_title or ""),
        data_scope_id="full",
        frozen_source=freeze_edc_source("home", frozen_params, data_scope_id="full", rotation_angle=angle, clip_ranges=None),
        source_scope_metadata={},
        time_metadata=time_metadata,
        coord_sources=coord_sources,
        coord_units=coord_units,
    )
    return replace(prepared, source_scope_metadata=source_scope_metadata(prepared))


def prepare_axis_edc_source(
    data: Any,
    params: Mapping[str, Any],
    legacy_kind: str,
    *,
    source_page_id_fallback: Optional[str] = None,
    source_title: str = "",
    time_override: Optional[AxisInterval] = None,
    rotation_override: Optional[float] = None,
) -> EdcPreparedSource:
    """轴积分二维来源 EDC 准备；支持在重算时以时间区间覆盖冻结来源的时间聚合。"""
    params = dict(params or {})
    if time_override is not None:
        params["time_interval"] = dict(time_override.as_dict(), axis_key="delay")
        params["time_range"] = None
        params["frame_index"] = None
    try:
        axis_index = int(params.get("axis_index"))
    except (TypeError, ValueError):
        raise EdcOperationError(UNSUPPORTED_PAGE_KIND, "EDC 需要 X、Y 或 E 轴积分页。")
    if axis_index not in (0, 1, 2):
        raise EdcOperationError(UNSUPPORTED_PAGE_KIND, "EDC 需要 X、Y 或 E 轴积分页。")
    frozen = params.get("source_3d")
    frozen = frozen if isinstance(frozen, Mapping) else {}
    source_page_id = str(params.get("source_page_id") or frozen.get("source_page_id") or "")
    raw_snapshot = capture_raw_snapshot(data, source_page_id, source_page_id_fallback)
    settings = merged_source_settings(params, frozen)
    if time_override is not None:
        settings["time_interval"] = dict(time_override.as_dict(), axis_key="delay")
        settings["time_range"] = None
        settings["frame_index"] = None
    volume, coords, aggregate_meta = aggregate_raw_volume(raw_snapshot, settings)
    volume, coords, _offset = apply_crop_bounds(volume, coords, settings)
    remaining = [key for index, key in enumerate(SPATIAL_KEYS) if index != axis_index]
    plot_axes = {"x_key": remaining[0], "y_key": remaining[1]}
    if rotation_override is not None:
        angle = float(rotation_override or 0.0)
    else:
        try:
            angle = float(params.get("rotation_deg", frozen.get("rotation_deg", 0.0)) or 0.0)
        except (TypeError, ValueError):
            angle = 0.0
    full_shape = tuple(int(np.asarray(coords[role], dtype=np.float64).size) for role in SPATIAL_KEYS)
    volume = np.asarray(volume, dtype=np.float32)
    context_coords = {role: np.asarray(coords[role], dtype=np.float64).copy() for role in SPATIAL_KEYS}
    if "delay" in coords:
        context_coords["delay"] = np.asarray(coords["delay"], dtype=np.float64).copy()
    context_3d: Dict[str, Any] = {
        "view": "3d",
        "data": volume,
        "coords": context_coords,
        "full_shape": full_shape,
        "data_bounds": (0, max(full_shape[0] - 1, 0), 0, max(full_shape[1] - 1, 0), 0, max(full_shape[2] - 1, 0)),
        "rotation_angle": angle,
        "crop_empty": not bool(np.any(np.isfinite(volume))) if volume.size else True,
    }
    if abs(angle) >= 1e-6:
        rotated = np.ascontiguousarray(rotate_volume_xy(volume, angle))
        valid = rotation_valid_mask(full_shape, angle)
        context_3d["data"] = rotated
        context_3d["spatial_valid_mask"] = np.broadcast_to(valid, full_shape).copy()
        context_3d["crop_empty"] = not bool(np.any(np.isfinite(rotated) & context_3d["spatial_valid_mask"])) if rotated.size else True
    frozen_regions = [region for region in (frozen.get("crop_regions") or ()) if region_view(region) == "3d"]
    if frozen_regions:
        replayed = replay_crop_regions(context_3d, frozen_regions, rotation_angle=angle)
        if replayed.get("crop_empty"):
            raise EdcOperationError(EMPTY_SOURCE, "当前裁剪链没有剩余数据。")
        if str(replayed.get("view")) == "3d":
            context_3d = dict(replayed)
            context_3d["data"] = np.asarray(replayed["data"])
        else:
            context_3d = restore_volume_crop(replayed, full_shape, context_3d)
    if axis_index == 2:
        normal_bounds = (0, max(full_shape[2] - 1, 0))
    else:
        try:
            low = int(params.get("low", params.get("integral_low", 0)))
            up = int(params.get("up", params.get("integral_up", low)))
        except (TypeError, ValueError):
            low, up = 0, max(full_shape[axis_index] - 1, 0)
        low, up = sorted((low, up))
        low = max(0, min(full_shape[axis_index] - 1, low))
        up = max(0, min(full_shape[axis_index] - 1, up))
        normal_bounds = (low, up)
    replay_params = dict(params)
    replay_params["crop_regions"] = [region for region in (params.get("crop_regions") or ()) if region_view(region) != "3d"]
    try:
        data_array, full_shape_out, data_bounds, valid_mask = replay_axis_source_crops(
            page_kind=legacy_kind,
            params=replay_params,
            source_context=context_3d,
            coords=context_coords,
            raw_data=volume,
            plot_axes=plot_axes,
            normal_index_bounds=normal_bounds,
            rotation_angle=angle,
        )
    except EdcOperationError:
        raise
    except Exception as exc:
        raise EdcOperationError(SOURCE_UNAVAILABLE, str(exc) or "EDC 来源不可用。")
    time_metadata: Dict[str, Any] = {}
    if "delay" in context_coords:
        time_range = aggregate_meta.get("time_range")
        frame_index = aggregate_meta.get("frame_index")
        if time_range is not None:
            indices = (int(time_range[0]), int(time_range[1]))
        elif frame_index is not None:
            indices = (int(frame_index), int(frame_index))
        else:
            indices = (0, 0)
        try:
            time_metadata = build_time_metadata(context_coords, indices, settings.get("time_interval"))
        except Exception:
            time_metadata = {}
    coord_sources, coord_units = _coord_meta_from_snapshot(raw_snapshot)
    resolved = {
        "axis_index": int(axis_index),
        "low": int(normal_bounds[0] if axis_index != 2 else params.get("low", 0) or 0),
        "up": int(normal_bounds[1] if axis_index != 2 else params.get("up", 0) or 0),
        "mid": int(params.get("mid", round((int(params.get("low", 0) or 0) + int(params.get("up", 0) or 0)) / 2))),
    }
    prepared = EdcPreparedSource(
        data=data_array,
        coords=context_coords,
        full_shape=tuple(int(size) for size in full_shape_out),
        view="2d",
        data_bounds=tuple(int(value) for value in data_bounds),
        axis_index=int(axis_index),
        normal_index_bounds=tuple(int(value) for value in normal_bounds),
        valid_mask=valid_mask,
        rotation_angle=angle,
        source_page_id=source_page_id,
        source_page_kind=legacy_kind,
        source_title=str(source_title or ""),
        data_scope_id="full",
        frozen_source=freeze_edc_source(legacy_kind, params, data_scope_id="full", rotation_angle=angle, resolved_axis_params=resolved),
        source_scope_metadata={},
        time_metadata=time_metadata,
        coord_sources=coord_sources,
        coord_units=coord_units,
    )
    return replace(prepared, source_scope_metadata=source_scope_metadata(prepared))


def build_home_context(
    data: Any,
    params: Mapping[str, Any],
    *,
    raw_page_id: Optional[str] = None,
    source_page_id: Optional[str] = None,
    time_override: Optional[AxisInterval] = None,
    rotation_override: Optional[float] = None,
    slice_transform=None,
) -> Dict[str, Any]:
    """按冻结主页参数重建 3D/2D 上下文；用于 Energy-DOS 与二阶导的时间重算。"""
    params = dict(params or {})
    raw = capture_raw_snapshot(data, raw_page_id, source_page_id, params.get("source_page_id"))
    snapshot = build_home_display_snapshot(raw, params, time_override=time_override)
    if snapshot.kind is DataKind.MAP_2D and slice_transform is not None:
        snapshot = slice_transform(snapshot)
    context_params = dict(params)
    if time_override is not None:
        context_params["time_interval"] = dict(time_override.as_dict(), axis_key="delay")
    if rotation_override is not None:
        context_params["rotation_deg"] = float(rotation_override or 0.0)
    from . import contexts

    context = contexts.context_from_snapshot(snapshot, context_params, apply_page_crop=True)
    return context


def build_axis_context(
    data: Any,
    params: Mapping[str, Any],
    legacy_kind: str,
    *,
    raw_page_id: Optional[str] = None,
    source_page_id: Optional[str] = None,
    time_override: Optional[AxisInterval] = None,
    rotation_override: Optional[float] = None,
) -> Dict[str, Any]:
    """按冻结轴积分页参数重建 2D 上下文（与轴积分页呈现口径一致）。"""
    params = dict(params or {})
    frozen = params.get("source_3d")
    frozen = frozen if isinstance(frozen, Mapping) else {}
    target_page_id = str(params.get("source_page_id") or frozen.get("source_page_id") or "")
    raw = capture_raw_snapshot(data, target_page_id, raw_page_id, source_page_id)
    settings = merged_source_settings(params, frozen)
    if time_override is not None:
        settings["time_interval"] = dict(time_override.as_dict(), axis_key="delay")
        settings["time_range"] = None
        settings["frame_index"] = None
    try:
        axis_index = int(params.get("axis_index"))
    except (TypeError, ValueError):
        axis_index = 2
    if axis_index not in (0, 1, 2):
        axis_index = 2
    volume, coords, _meta = aggregate_raw_volume(raw, settings)
    volume = np.asarray(volume, dtype=np.float32)
    volume, coords, offsets = apply_crop_bounds(volume, coords, settings)
    raw_axes = {common.axis_role(axis, index): axis for index, axis in enumerate(tuple(getattr(raw, "axes", ()) or ())[:3])}
    full_coords = {role: np.asarray(coords[role], dtype=np.float64).copy() for role in SPATIAL_KEYS}
    if "delay" in coords:
        full_coords["delay"] = np.asarray(coords["delay"], dtype=np.float64).copy()
    if rotation_override is not None:
        rotation = float(rotation_override or 0.0)
    else:
        try:
            rotation = float(params.get("rotation_deg", frozen.get("rotation_deg", 0.0)) or 0.0)
        except (TypeError, ValueError):
            rotation = 0.0
    if abs(rotation) >= 1e-6 and volume.ndim == 3:
        volume = np.ascontiguousarray(rotate_volume_xy(volume, rotation))
    else:
        rotation = 0.0
    context_full_shape = tuple(int(full_coords[role].size) for role in SPATIAL_KEYS)
    regions_3d = [region for region in list(frozen.get("crop_regions") or ()) + list(params.get("crop_regions") or ()) if region_view(region) == "3d"]
    if regions_3d:
        ctx_3d = {
            "view": "3d", "data": volume,
            "coords": {role: full_coords[role].copy() for role in SPATIAL_KEYS},
            "full_shape": context_full_shape,
            "data_bounds": (0, max(context_full_shape[0] - 1, 0), 0, max(context_full_shape[1] - 1, 0), 0, max(context_full_shape[2] - 1, 0)),
            "rotation_angle": rotation,
            "crop_empty": not bool(np.any(np.isfinite(volume))) if volume.size else True,
        }
        if abs(rotation) >= 1e-6:
            ctx_3d["spatial_valid_mask"] = np.broadcast_to(rotation_valid_mask(volume.shape, rotation), volume.shape).copy()
        replayed = replay_crop_regions(ctx_3d, regions_3d, rotation_angle=rotation)
        if replayed.get("crop_empty"):
            raise ValueError("裁剪范围内没有有效数据。")
        if str(replayed.get("view")) == "3d":
            volume = np.asarray(replayed["data"], dtype=np.float32)
        else:
            restored = restore_volume_crop(replayed, volume.shape, ctx_3d)
            volume = np.asarray(restored["data"], dtype=np.float32)
    axis_key = SPATIAL_KEYS[axis_index]
    raw_dim = int(volume.shape[axis_index])
    low = None
    up = None
    if "low" in params and "up" in params:
        try:
            low = int(params.get("low"))
            up = int(params.get("up"))
        except (TypeError, ValueError):
            low = up = None
    elif isinstance(params.get("axis_interval"), Mapping):
        try:
            interval = AxisInterval.from_dict(dict(params.get("axis_interval")), default_axis_key=axis_key)
        except Exception:
            interval = None
        if interval is not None:
            low, up = interval.to_indices(full_coords[axis_key])
    if low is None or up is None:
        low, up = 0, max(raw_dim - 1, 0)
    offset = int(offsets[axis_index])
    low = max(0, min(raw_dim - 1, int(low) - offset))
    up = max(0, min(raw_dim - 1, int(up) - offset))
    if low > up:
        low, up = up, low
    slicer = [slice(None)] * 3
    slicer[axis_index] = slice(low, up + 1)
    result = np.sum(volume[tuple(slicer)], axis=axis_index, dtype=np.float32)
    remaining = [SPATIAL_KEYS[index] for index in range(3) if index != axis_index]
    result_coords = {role: full_coords[role].copy() for role in remaining}
    e_flipped = bool(params.get("e_flipped", False))
    plot_bounds = {
        "x_low": 0, "x_up": max(int(result_coords[remaining[0]].size) - 1, 0),
        "y_low": 0, "y_up": max(int(result_coords[remaining[1]].size) - 1, 0),
    }
    context_coords: Dict[str, np.ndarray] = {}
    for role in SPATIAL_KEYS:
        base_values = result_coords.get(role, full_coords[role])
        context_coords[role] = np.asarray(base_values, dtype=np.float64).copy()
    if "delay" in full_coords:
        context_coords["delay"] = full_coords["delay"].copy()
    context_2d: Dict[str, Any] = {
        "view": "2d",
        "data": result,
        "coords": context_coords,
        "full_shape": tuple(int(context_coords[role].size) for role in SPATIAL_KEYS),
        "plot_axes": {"x_key": remaining[0], "y_key": remaining[1], "x_label": getattr(raw_axes.get(remaining[0]), "label", None) or common.DEFAULT_LABELS.get(remaining[0], remaining[0]), "y_label": getattr(raw_axes.get(remaining[1]), "label", None) or common.DEFAULT_LABELS.get(remaining[1], remaining[1])},
        "plot_logical_bounds": plot_bounds,
        "slice_info": {"axis": int(axis_index), "index": int(low), "mode": "integral", "range": (int(low), int(up))},
        "rotation_angle": float(rotation),
        "e_flip": e_flipped,
        "crop_empty": not bool(np.any(np.isfinite(result))) if result.size else True,
        "axis_meta": {role: {"label": str(getattr(raw_axes.get(role), "label", "") or role), "unit": str(getattr(raw_axes.get(role), "unit", "") or "")} for role in SPATIAL_KEYS},
    }
    context_2d["data_bounds"] = (0, max(context_2d["full_shape"][0] - 1, 0), 0, max(context_2d["full_shape"][1] - 1, 0), 0, max(context_2d["full_shape"][2] - 1, 0))
    regions_2d = [region for region in list(frozen.get("crop_regions") or ()) + list(params.get("crop_regions") or ()) if region_view(region) != "3d"]
    if regions_2d:
        replayed_2d = replay_crop_regions(context_2d, regions_2d, rotation_angle=rotation)
        if replayed_2d.get("crop_empty"):
            raise ValueError("裁剪范围内没有有效数据。")
        result = np.asarray(replayed_2d["data"], dtype=np.float32)
        context_2d = dict(replayed_2d)
        context_2d["data"] = result
        bounds_2d = dict(replayed_2d.get("plot_logical_bounds") or plot_bounds)
        x_key = str((replayed_2d.get("plot_axes") or context_2d.get("plot_axes") or {}).get("x_key") or remaining[0])
        y_key = str((replayed_2d.get("plot_axes") or context_2d.get("plot_axes") or {}).get("y_key") or remaining[1])
        x_lo = int(bounds_2d.get("x_low", 0))
        x_hi = int(bounds_2d.get("x_up", context_coords[x_key].size - 1))
        y_lo = int(bounds_2d.get("y_low", 0))
        y_hi = int(bounds_2d.get("y_up", context_coords[y_key].size - 1))
        normalized = dict(context_coords)
        normalized[x_key] = context_coords[x_key][x_lo : x_hi + 1].copy()
        normalized[y_key] = context_coords[y_key][y_lo : y_hi + 1].copy()
        size_x = max(int(normalized[x_key].size), 1)
        size_y = max(int(normalized[y_key].size), 1)
        context_2d.update(
            {
                "data": result,
                "coords": normalized,
                "plot_axes": {"x_key": x_key, "y_key": y_key, "x_label": common.DEFAULT_LABELS.get(x_key, x_key), "y_label": common.DEFAULT_LABELS.get(y_key, y_key)},
                "plot_logical_bounds": {"x_low": 0, "x_up": size_x - 1, "y_low": 0, "y_up": size_y - 1},
                "full_shape": (size_x, size_y, 1),
                "data_bounds": (0, size_x - 1, 0, size_y - 1, 0, 0),
                "rotation_angle": rotation,
                "crop_empty": not bool(np.any(np.isfinite(result))) if result.size else True,
            }
        )
    return context_2d


def build_source_context(
    data: Any,
    *,
    source_kind: str,
    params: Mapping[str, Any],
    raw_page_id: Optional[str] = None,
    source_page_id: Optional[str] = None,
    time_override: Optional[AxisInterval] = None,
    rotation_override: Optional[float] = None,
) -> Dict[str, Any]:
    if source_kind == "home":
        return build_home_context(
            data, params, raw_page_id=raw_page_id, source_page_id=source_page_id,
            time_override=time_override, rotation_override=rotation_override,
        )
    if source_kind in ("axis_integral", "axis_integral_crop"):
        return build_axis_context(
            data, params, source_kind, raw_page_id=raw_page_id, source_page_id=source_page_id,
            time_override=time_override, rotation_override=rotation_override,
        )
    raise ValueError("冻结来源类型不支持重算。")


__all__ = [
    "SOURCE_SETTING_KEYS",
    "aggregate_raw_volume",
    "apply_crop_bounds",
    "build_axis_context",
    "build_home_context",
    "build_home_display_snapshot",
    "build_source_context",
    "capture_raw_snapshot",
    "merged_source_settings",
    "parse_crop_bounds",
    "prepare_axis_edc_source",
    "prepare_home_edc_source",
    "region_view",
    "restore_volume_crop",
]