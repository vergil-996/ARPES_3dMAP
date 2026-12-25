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
SLOT_CTX_GENERATE_PATH = "builtin.slicing:ctx_generate_path"
SLOT_CTX_UNDO_PATH = "builtin.slicing:ctx_undo_path"
SLOT_CTX_CLEAR_PATH = "builtin.slicing:ctx_clear_path"
SLOT_CTX_EXIT_PATH_SELECTION = "builtin.slicing:ctx_exit_path_selection"
SLOT_CTX_PATH_SHOW_GUIDES = "builtin.slicing:ctx_path_show_guides"
SLOT_CTX_PATH_SHOW_LABELS = "builtin.slicing:ctx_path_show_labels"
LAYER_DRAFT = "builtin.slicing:draft"
LAYER_PATH_GUIDES = "builtin.slicing:path_guides"
SLOT_SLICE_XY = "builtin.slicing:slice_xy"
SLOT_SLICE_XZ = "builtin.slicing:slice_xz"
SLOT_SLICE_YZ = "builtin.slicing:slice_yz"
SLOT_PATH_SLICE = "builtin.slicing:path_slice"
SLOT_PATH_STRIP = "builtin.slicing:path_strip"

#: 1.x 预设按钮完整提示（G4-024）。
SLICE_TOOLTIPS = {
    "xy": "新建 XY 切片（沿 E 轴积分）",
    "xz": "新建 XZ 切片（沿 Y 轴积分）",
    "yz": "新建 YZ 切片（沿 X 轴积分）",
}
PATH_TOOLTIP = "折线路径切片：左键加点，双击节点改名，右键生成"
PATH_BUTTON_NAME = "折线路径切片"

_HOME_PAGE_KINDS = ("builtin:home", "home")
_AXIS_INTEGRAL_KINDS = (
    "builtin:axis_integral",
    "axis_integral",
    "builtin:axis_integral_crop",
    "axis_integral_crop",
)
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
DISPLAY_SETTING_KEYS = ("rotation_deg", "e_flipped", "z_rotated", "display_smoothing")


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


def parse_axis_index(value: Any) -> Optional[int]:
    """把 X/Y/E 或 0/1/2 解析为轴编号；非法返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip().upper()
        if text in ("X", "Y", "E"):
            return ("X", "Y", "E").index(text)
        try:
            value = int(text)
        except ValueError:
            return None
    try:
        index = int(value)
    except (TypeError, ValueError):
        return None
    return index if index in (0, 1, 2) else None


def home_slice_axis(params: Any) -> Optional[int]:
    """主页切片态的切片轴（X=0/Y=1/E=2）；未切片返回 None，非法返回 -1。"""
    if not isinstance(params, Mapping):
        return None
    for key in ("slice_info", "home_slice_info"):
        info = params.get(key)
        if isinstance(info, Mapping) and info:
            if "axis" in info:
                axis = parse_axis_index(info.get("axis"))
                return axis if axis is not None else -1
    if params.get("slice_axis") is not None:
        axis = parse_axis_index(params.get("slice_axis"))
        return axis if axis is not None else -1
    regions = params.get("crop_regions")
    if isinstance(regions, (list, tuple)) and regions:
        for region in regions:
            if not isinstance(region, Mapping):
                return -1
            view = region.get("view")
            if view == "3d":
                bounds = region.get("bounds") or ()
                if len(bounds) != 6:
                    return -1
                try:
                    collapsed = [
                        index
                        for index in range(3)
                        if float(bounds[2 * index]) == float(bounds[2 * index + 1])
                    ]
                except (TypeError, ValueError):
                    return -1
                if len(collapsed) == 1:
                    return collapsed[0]
                continue
            if view == "2d":
                axes = set(region.get("axes") or ())
                remaining = [
                    index for index, key in enumerate(("X", "Y", "E")) if key not in axes
                ]
                return remaining[0] if len(remaining) == 1 else -1
            return -1
    return None


def is_3d_volume_state(page_kind: Any, params: Any = None) -> bool:
    """1.x 三维体积态：3D 视图且主页不处于切片态。"""
    kind = str(page_kind or "")
    if kind in _HOME_PAGE_KINDS and home_slice_axis(params) is not None:
        return False
    return True


def can_use_path_source(page_kind: Any, params: Any = None, has_source: bool = True) -> bool:
    """1.x 折线路径来源：仅 XY 平面（axis_index==2 的轴积分页，或 slice_axis==2 的主页）。"""
    if not has_source:
        return False
    kind = str(page_kind or "")
    if kind == PAGE_KIND_PATH_SLICE:
        return False
    if kind in _AXIS_INTEGRAL_KINDS:
        return parse_axis_index((params or {}).get("axis_index") if isinstance(params, Mapping) else None) == 2
    if kind in _HOME_PAGE_KINDS:
        return home_slice_axis(params) == 2
    return False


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


def capture_source_volume(
    data,
    page,
    settings: Mapping[str, Any],
    *,
    source_page_id: Optional[str] = None,
    snapshot_resolver: Any = None,
):
    """抓取来源体，并按 frame_index / time_range / time_interval 聚合。

    `snapshot_resolver(page_id)` 在来源页是派生结果页（如 3D 二阶导）时返回该页
    当前显示的结果快照；返回 None 表示来源页的数据就是原始体，走 IDataService 的
    source_raw 路径（保留源页的帧/时间聚合行为）。
    """
    if data is None:
        raise ValueError("数据服务不可用，无法读取来源体数据。")
    own_page_id = str(getattr(page, "page_id", "") or "")
    target_page_id = source_page_id or own_page_id
    # 新切片保留派生体的计算参数。不可回退到实时父页或未经处理的原始体。
    params = page_params(page)
    origin = params.get("path_source") or params.get("source_3d") or {}
    recipe = origin.get("volume_recipe") if isinstance(origin, Mapping) else None
    snapshot = None
    if recipe is not None:
        if not callable(snapshot_resolver):
            raise ValueError("无法重建切片的派生数据体：缺少计算服务。")
        snapshot = snapshot_resolver(
            target_page_id, recipe=recipe, consumer=page, data=data, settings=settings
        )
        if not isinstance(snapshot, DataSnapshot) or snapshot.kind is not DataKind.VOLUME_3D:
            raise ValueError("切片来源重算未返回三维数据。")
    elif callable(snapshot_resolver):
        try:
            candidate = snapshot_resolver(target_page_id)
        except Exception:
            candidate = None
        if isinstance(candidate, DataSnapshot):
            snapshot = candidate
    if snapshot is None:
        # 优先使用当前切片子页自身 page_id 抓 source_raw，确保源级去噪按子页锁定的祖先版本生效
        capture_pid = own_page_id or target_page_id
        try:
            snapshot = data.capture_view_data(page_id=capture_pid, scope="source_raw")
        except Exception:
            if target_page_id and target_page_id != capture_pid:
                snapshot = data.capture_view_data(page_id=target_page_id, scope="source_raw")
            else:
                raise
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
        elif isinstance(raw_interval, Mapping):
            interval = AxisInterval.from_dict(dict(raw_interval), default_axis_key="delay")
            low, high = interval.to_indices(scan_values)
            if low == high:
                volume = np.asarray(array[..., low])
                aggregation = "single_frame"
                frame_index = int(low)
            else:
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
        # 派生体已按指定区间计算。将有效时间传给路径采样缓存和导出。
        if recipe is not None:
            axes = data.list_axes(getattr(page, "source_id", None))
            binding = time_interval_binding(settings, axes)
            if binding is not None:
                span = binding.interval.to_indices(binding.space.coords)
                if span[0] == span[1]:
                    frame_index = int(span[0])
                    aggregation = "single_frame"
                else:
                    time_range = tuple(map(int, span))
                    aggregation = "time_interval_sum"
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


# --------------------------------------------------------------------------- 底栏区间绑定与定位器辅助

def find_axis_spec(axes, role: str):
    """在 ``axes`` 里按 role（X/Y/E/T）查找轴规格；缺失返回 None。"""

    wanted = str(role or "").strip().upper()
    if not wanted:
        return None
    for axis in tuple(axes or ()):
        if str(getattr(axis, "role", "") or "").strip().upper() == wanted:
            return axis
    return None


def looks_like_index_coords(values) -> bool:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    if arr.size == 0:
        return True
    forward = np.arange(arr.size, dtype=np.float64)
    backward = forward[::-1]
    return bool(np.allclose(arr, forward) or np.allclose(arr, backward))


def axis_space_from_spec(axis, *, key: str):
    """由轴规格构造 AxisSpace；时间轴按 delay 口径补默认标签与单位。"""

    from bandscope.core.axis_interval import AxisSpace
    from bandscope.core.axis_units import resolve_axis_unit

    values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
    label = str(getattr(axis, "label", "") or "").strip()
    unit = str(getattr(axis, "unit", "") or "").strip()
    if key == "delay":
        label = label or "时间"
        unit = resolve_axis_unit("delay", unit)
    source = "index" if looks_like_index_coords(values) else "file"
    return AxisSpace(key, values, label=label or None, unit=unit, source=source)


def apply_axis_domain(space, params: Mapping[str, Any]) -> None:
    """把页面 axis_domain 夹到轴空间范围上（与主页底栏绑定同一口径）。"""

    domain = params.get("axis_domain") if isinstance(params, Mapping) else None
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


def time_interval_from_settings(settings: Mapping[str, Any], space) -> Optional[AxisInterval]:
    """按来源时间聚合优先级（time_range > time_interval > frame_index）还原区间。"""

    coords = np.asarray(getattr(space, "coords", ()), dtype=np.float64).reshape(-1)
    if coords.size == 0:
        return None
    settings = settings if isinstance(settings, Mapping) else {}
    interval = None
    raw_range = settings.get("time_range")
    raw_interval = settings.get("time_interval")
    raw_frame = settings.get("frame_index")
    if raw_range is not None:
        if not isinstance(raw_range, (str, bytes)) and len(tuple(raw_range)) == 2:
            try:
                low, high = int(raw_range[0]), int(raw_range[1])
            except (TypeError, ValueError):
                low, high = 0, 0
            interval = AxisInterval.from_indices(coords, low, high, axis_key="delay")
            if interval is not None and interval.length == 0.0:
                interval.set_locked(True)
    elif isinstance(raw_interval, Mapping):
        try:
            candidate = AxisInterval.from_dict(
                copy.deepcopy(dict(raw_interval)), default_axis_key="delay"
            )
        except Exception:
            candidate = None
        if candidate is not None and str(candidate.axis_key or "delay") == "delay":
            interval = candidate
    if interval is None and raw_frame is not None:
        try:
            index = int(raw_frame)
        except (TypeError, ValueError):
            index = 0
        interval = AxisInterval.from_indices(
            coords, index, index, locked=True, axis_key="delay"
        )
    if interval is None:
        interval = AxisInterval.from_indices(
            coords, 0, 0, locked=True, axis_key="delay"
        )
    if interval is not None:
        interval.set_bounds(space.minimum, space.maximum)
        if interval.length == 0.0:
            interval.set_locked(True)
    return interval


def time_write_params(space, interval: AxisInterval) -> Dict[str, Any]:
    """时间区间 -> 页面参数（time_range/frame_index 互斥，与来源聚合口径一致）。"""

    coords = np.asarray(getattr(space, "coords", ()), dtype=np.float64).reshape(-1)
    if coords.size:
        low_idx, up_idx = interval.to_indices(coords)
        low_idx = max(0, min(int(coords.size) - 1, int(low_idx)))
        up_idx = max(0, min(int(coords.size) - 1, int(up_idx)))
    else:
        low_idx = up_idx = 0
    if low_idx == up_idx:
        return {
            "frame_index": int(low_idx),
            "time_range": None,
            "time_interval": interval.as_dict(),
        }
    return {
        "frame_index": None,
        "time_range": [int(low_idx), int(up_idx)],
        "time_interval": interval.as_dict(),
    }


def time_interval_binding(params: Mapping[str, Any], axes):
    """构造 kind="time" 的 IntervalBinding；来源没有时间轴时返回 None。"""

    from bandscope.core.interval_binding import INTERVAL_KIND_TIME, IntervalBinding

    spec = find_axis_spec(axes, "T")
    if spec is None:
        return None
    space = axis_space_from_spec(spec, key="delay")
    settings = source_settings(params)
    interval = time_interval_from_settings(settings, space)
    if interval is None:
        return None

    def write_time(new_interval: AxisInterval, _space=space) -> Dict[str, Any]:
        return time_write_params(_space, new_interval)

    return IntervalBinding(
        kind=INTERVAL_KIND_TIME,
        space=space,
        interval=interval,
        editable=True,
        write=write_time,
    )


def locator_display(params: Mapping[str, Any]):
    """定位器体渲染显示参数三元组：(levels, cmap, opacity_mode)。"""

    from .render_support import resolved_style

    style = resolved_style(params)
    raw_levels = style.get("levels", (0.0, 50.0, 100.0))
    try:
        levels = tuple(float(value) for value in raw_levels)[:3]
    except (TypeError, ValueError):
        levels = (0.0, 50.0, 100.0)
    if len(levels) != 3:
        levels = (0.0, 50.0, 100.0)
    cmap = str(params.get("colormap") or "magma") if isinstance(params, Mapping) else "magma"
    opacity_mode = str(style.get("opacity_mode") or "linear")
    return (levels, cmap, opacity_mode)

