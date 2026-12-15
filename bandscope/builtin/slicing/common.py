# -*- coding: utf-8 -*-
"""builtin.slicing 的纯数据工具：来源抓取、坐标换算与 Map2D 渲染快照构造。"""
from __future__ import annotations

import copy
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.core.axis_interval import AxisInterval, nearest_index

PLUGIN_ID = "builtin.slicing"
PAGE_KIND_AXIS_INTEGRAL = "builtin:axis_integral"
PAGE_KIND_AXIS_INTEGRAL_CROP = "builtin:axis_integral_crop"
PAGE_KIND_PATH_SLICE = "builtin:path_slice"
TOOL_PATH_SLICE = "builtin.slicing:path_slice_tool"
LAYER_DRAFT = "builtin.slicing:draft"
LAYER_PATH_GUIDES = "builtin.slicing:path_guides"
SLOT_SLICE_XY = "builtin.slicing:slice_xy"
SLOT_SLICE_XZ = "builtin.slicing:slice_xz"
SLOT_SLICE_YZ = "builtin.slicing:slice_yz"
SLOT_PATH_SLICE = "builtin.slicing:path_slice"
SLOT_PATH_STRIP = "builtin.slicing:path_strip"
COMMAND_SLICE_THREE = "builtin.slicing:slice_three_directions"
COMMAND_GENERATE_PATH = "builtin.slicing:generate_path_slice"
COMMAND_TOGGLE_PATH = "builtin.slicing:toggle_path_selection"
MIN_PATH_NODES = 2
MAX_PATH_NODES = 64

PLANE_AXIS_INDEX = {"xy": 2, "xz": 1, "yz": 0}
AXIS_PLANE_NAMES = {0: "YZ", 1: "XZ", 2: "XY"}
AXIS_KEYS = {0: "X", 1: "Y", 2: "E"}
SPATIAL_KEYS = ("X", "Y", "E")
DEFAULT_LABELS = {"X": "kx", "Y": "ky", "E": "E", "K": "k"}
SOURCE_SETTING_KEYS = (
    "frame_index",
    "time_range",
    "time_interval",
    "crop_bounds",
    "clip_ranges",
)
DISPLAY_SETTING_KEYS = ("rotation_deg", "e_flipped", "z_rotated")


def page_params(page) -> Dict[str, Any]:
    provenance = getattr(page, "provenance", None)
    params = None
    if isinstance(provenance, dict):
        params = provenance.get("params")
    elif provenance is not None:
        try:
            params = provenance.get("params")
        except Exception:
            params = None
    return params if isinstance(params, dict) else {}


def source_settings(params: Mapping[str, Any]) -> Dict[str, Any]:
    """合并冻结在 source_3d/path_source 里的来源设置与页面自身的覆盖项。"""
    result: Dict[str, Any] = {}
    if not isinstance(params, Mapping):
        return result
    for key_name in ("source_3d", "path_source"):
        source = params.get(key_name)
        if isinstance(source, Mapping):
            for key in SOURCE_SETTING_KEYS:
                if key in source:
                    result[key] = copy.deepcopy(source[key])
    for key in SOURCE_SETTING_KEYS:
        if key in params:
            result[key] = copy.deepcopy(params[key])
    return result


def make_axis_spec(role: str, values, *, label: Optional[str] = None, unit: Optional[str] = None,
                   flipped: bool = False) -> AxisSpec:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    diffs = np.diff(arr) if arr.size >= 2 else np.asarray([], dtype=np.float64)
    monotonic = bool(diffs.size == 0 or np.all(diffs > 0) or np.all(diffs < 0))
    uniform = bool(diffs.size == 0 or np.allclose(diffs, diffs[0], rtol=1e-9, atol=1e-12))
    return AxisSpec(
        role=str(role),
        label=str(label if label is not None else DEFAULT_LABELS.get(str(role), str(role))),
        unit=str(unit or ""),
        values=arr,
        is_monotonic=monotonic,
        is_uniform=uniform,
        is_flipped_display=bool(flipped),
    )


def build_map_snapshot(data_xy, x_axis: AxisSpec, y_axis: AxisSpec, *, source_id: str,
                       data_generation: int, page_id: Optional[str] = None, rotation_deg: float = 0.0,
                       e_flipped: bool = False, z_rotated: bool = False,
                       metadata: Optional[Mapping[str, Any]] = None) -> DataSnapshot:
    """data_xy 形状为 (len(x), len(y))；返回渲染面约定的 (ny, nx) MAP_2D 快照。"""
    array = np.ascontiguousarray(np.asarray(data_xy).T)
    if array.shape != (int(y_axis.values.size), int(x_axis.values.size)):
        raise ValueError(
            f"二维结果形状 {array.shape} 与轴长度 ({y_axis.values.size}, {x_axis.values.size}) 不一致"
        )
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.MAP_2D,
        source_id=str(source_id or ""),
        array=array,
        axes=(x_axis, y_axis),
        data_generation=int(data_generation or 0),
        page_id=page_id,
        rotation_deg=float(rotation_deg or 0.0),
        e_flipped=bool(e_flipped),
        z_rotated=bool(z_rotated),
        metadata=dict(metadata or {}),
    )


def crop_bounds_from_settings(settings: Mapping[str, Any], shape) -> Optional[Tuple[Tuple[int, int], ...]]:
    """把 crop_bounds / clip_ranges 解析成三轴闭区间；非法或全范围返回 None。"""
    raw = None
    if isinstance(settings, Mapping):
        raw = settings.get("crop_bounds")
        if raw is None:
            raw = settings.get("clip_ranges")
    if raw is None:
        return None
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)) or len(raw) != 6:
        return None
    try:
        values = [int(v) for v in raw]
    except (TypeError, ValueError):
        return None
    pairs = []
    for axis in range(3):
        low, high = sorted((values[2 * axis], values[2 * axis + 1]))
        dim = int(shape[axis])
        low = max(0, min(dim - 1, low))
        high = max(0, min(dim - 1, high))
        if low > high:
            return None
        pairs.append((low, high))
    if all(pair == (0, int(shape[i]) - 1) for i, pair in enumerate(pairs)):
        return None
    return tuple(pairs)


def capture_source_volume(data, page, settings: Mapping[str, Any], *, source_page_id: Optional[str] = None):
    """经 IDataService 抓取来源原始体，并按 frame_index / time_range / time_interval 聚合。"""
    if data is None:
        raise ValueError("数据服务不可用，无法读取来源体数据。")
    target_page_id = source_page_id or str(getattr(page, "page_id", "") or "")
    snapshot = data.capture_view_data(page_id=target_page_id, scope="source_raw")
    array = np.asarray(snapshot.array)
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    if len(axes) < 3:
        raise ValueError("来源快照缺少 X/Y/E 三条空间轴。")
    coords: Dict[str, np.ndarray] = {}
    axis_specs: Dict[str, Any] = {}
    for index, role in enumerate(SPATIAL_KEYS):
        axis = axes[index]
        coords[role] = np.asarray(axis.values, dtype=np.float64).reshape(-1)
        axis_specs[role] = axis
    aggregation = "single_volume"
    frame_index: Optional[int] = None
    time_range: Optional[Tuple[int, int]] = None
    if array.ndim == 4:
        frame_count = int(array.shape[3])
        scan = getattr(snapshot, "scan", None)
        if scan is not None and getattr(scan, "values", None) is not None:
            scan_values = np.asarray(scan.values, dtype=np.float64).reshape(-1)
        else:
            scan_values = np.arange(frame_count, dtype=np.float64)
        raw_range = settings.get("time_range") if isinstance(settings, Mapping) else None
        raw_interval = settings.get("time_interval") if isinstance(settings, Mapping) else None
        raw_frame = settings.get("frame_index") if isinstance(settings, Mapping) else None
        if raw_range is not None:
            if isinstance(raw_range, (str, bytes)) or len(tuple(raw_range)) != 2:
                raise ValueError("time_range 必须包含两个帧索引。")
            low, high = sorted((int(raw_range[0]), int(raw_range[1])))
            low = max(0, min(frame_count - 1, low))
            high = max(0, min(frame_count - 1, high))
            volume = np.sum(array[..., low:high + 1], axis=3, dtype=np.float32)
            aggregation = "time_interval_sum"
            time_range = (int(low), int(high))
        elif raw_interval is not None and len(tuple(raw_interval)) == 2:
            lo, hi = sorted((float(raw_interval[0]), float(raw_interval[1])))
            mask = (scan_values >= lo) & (scan_values <= hi)
            if not bool(mask.any()):
                raise ValueError("时间区间不包含任何扫描帧。")
            indices = np.flatnonzero(mask)
            volume = np.sum(array[..., indices], axis=3, dtype=np.float32)
            aggregation = "time_interval_sum"
            time_range = (int(indices[0]), int(indices[-1]))
        elif raw_frame is not None:
            index = max(0, min(frame_count - 1, int(raw_frame)))
            volume = np.asarray(array[..., index])
            aggregation = "single_frame"
            frame_index = int(index)
        else:
            volume = np.asarray(array[..., 0])
            aggregation = "single_frame"
            frame_index = 0
    elif array.ndim == 3:
        volume = np.asarray(array)
    else:
        raise ValueError("来源数据既不是三维体也不是四维扫描体。")
    return {
        "snapshot": snapshot,
        "volume": volume,
        "coords": coords,
        "axis_specs": axis_specs,
        "aggregation": aggregation,
        "frame_index": frame_index,
        "time_range": time_range,
        "data_generation": int(getattr(snapshot, "data_generation", 0) or 0),
        "source_id": str(getattr(snapshot, "source_id", "") or ""),
    }


def axis_interval_params(coords, axis_key: str, *, low_bound: Optional[int] = None,
                         up_bound: Optional[int] = None) -> Dict[str, Any]:
    """由有效坐标生成 25%..75% 物理四分位区间（单点/同值自动锁定）。"""
    values = np.asarray(coords, dtype=np.float64).reshape(-1)
    if values.size == 0:
        raise ValueError("轴坐标为空，无法生成切片。")
    low_idx = 0 if low_bound is None else max(0, min(values.size - 1, int(low_bound)))
    up_idx = values.size - 1 if up_bound is None else max(0, min(values.size - 1, int(up_bound)))
    if low_idx > up_idx:
        low_idx, up_idx = up_idx, low_idx
    effective = values[low_idx: up_idx + 1]
    minimum = float(np.min(effective))
    maximum = float(np.max(effective))
    single = bool(effective.size == 1 or minimum == maximum)
    if single:
        low = minimum
        up = minimum
    else:
        low = minimum + (maximum - minimum) * 0.25
        up = minimum + (maximum - minimum) * 0.75
    interval = AxisInterval(minimum, maximum, low=low, up=up, locked=single, axis_key=axis_key)
    low_nearest, up_nearest = interval.to_indices(values)
    low_nearest = max(low_idx, min(up_idx, int(low_nearest)))
    up_nearest = max(low_idx, min(up_idx, int(up_nearest)))
    if low_nearest > up_nearest:
        low_nearest, up_nearest = up_nearest, low_nearest
    mid_index = int(np.clip(nearest_index(values, interval.center), low_nearest, up_nearest))
    return {
        "axis_key": axis_key,
        "minimum": minimum,
        "maximum": maximum,
        "low": low,
        "up": up,
        "locked": single,
        "axis_interval": interval.as_dict(),
        "low_index": int(low_nearest),
        "up_index": int(up_nearest),
        "mid_index": mid_index,
    }


def physical_to_index(values, physical: float) -> float:
    """物理坐标 -> 连续采样下标（支持非均匀与降序轴，越界按端段夹持）。"""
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


def index_to_physical(values, index: float) -> float:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    if arr.size == 0:
        raise ValueError("轴坐标不能为空。")
    if arr.size == 1:
        return float(arr[0])
    return float(np.interp(float(index), np.arange(arr.size, dtype=np.float64), arr))

