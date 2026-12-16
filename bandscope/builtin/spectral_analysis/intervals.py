# -*- coding: utf-8 -*-
"""能谱分析页的底栏区间绑定辅助：时间轴空间、区间读取/写回与 EDC 重算条件。

纯辅助模块：只依赖 contracts / core 共享纯库，不导入 Qt，无业务页型分派。
页型差异由各提供者声明是否支持以及回退来源参数，这里只处理通用协议。
"""
from __future__ import annotations

import copy
from typing import Any, Mapping, Optional, Sequence

import numpy as np

from bandscope.core.axis_interval import AxisInterval, AxisSpace
from bandscope.core.axis_units import resolve_axis_unit
from bandscope.core.interval_binding import INTERVAL_KIND_TIME, IntervalBinding

from .common import canonical_kind, PAGE_KIND_EDC

#: 结果页写回后保留的来源冻结键（比较页/对数页复制来源页参数时原样透传）。
EDC_SOURCE_PASSTHROUGH_KEYS = (
    "edc_source",
    "source_page_id",
    "source_page_kind",
    "source_view",
    "source_full_shape",
    "source_data_bounds",
    "source_scope_metadata",
    "source_rotation_angle",
    "source_coord_sources",
    "source_coord_units",
    "time_interval",
)

#: 旧 1.x EDC 冻结来源允许的来源页类型。
EDC_SOURCE_KINDS = (
    "home",
    "builtin:home",
    "axis_integral",
    "builtin:axis_integral",
    "axis_integral_crop",
    "builtin:axis_integral_crop",
)


def _looks_like_index_coords(values: Any) -> bool:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    if arr.size == 0:
        return True
    forward = np.arange(arr.size, dtype=np.float64)
    backward = forward[::-1]
    return bool(np.allclose(arr, forward) or np.allclose(arr, backward))


def axis_space_from_spec(axis: Any, *, key: str) -> AxisSpace:
    """由 AxisSpec 构造物理空间；时间轴缺省单位按 fs，索引坐标如实标注 index。"""
    values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
    label = str(getattr(axis, "label", "") or "").strip()
    unit = str(getattr(axis, "unit", "") or "").strip()
    if key == "delay":
        label = label or "时间"
        unit = resolve_axis_unit("delay", unit)
    source = "index" if _looks_like_index_coords(values) else "file"
    return AxisSpace(key, values, label=label or None, unit=unit, source=source)


def _find_axis(axes: Any, role: str) -> Optional[Any]:
    target = str(role or "").strip().upper()
    for axis in tuple(axes or ()):
        value = str(getattr(axis, "role", "") or "").strip().upper()
        if value == target:
            return axis
    return None


def time_space_from_axes(axes: Any) -> Optional[AxisSpace]:
    axis = _find_axis(axes, "T")
    if axis is None:
        return None
    return axis_space_from_spec(axis, key="delay")


def spatial_space_from_axes(axes: Any, role: str) -> Optional[AxisSpace]:
    axis = _find_axis(axes, role)
    if axis is None:
        return None
    return axis_space_from_spec(axis, key=str(role))


def _clamp_interval(interval: Optional[AxisInterval], space: AxisSpace) -> Optional[AxisInterval]:
    if interval is None:
        return None
    try:
        interval.set_bounds(space.minimum, space.maximum)
    except Exception:
        return None
    if interval.length == 0.0:
        interval.set_locked(True)
    return interval


def _interval_from_state(raw: Any, space: AxisSpace, key: str) -> Optional[AxisInterval]:
    if isinstance(raw, Mapping):
        try:
            candidate = AxisInterval.from_dict(copy.deepcopy(dict(raw)), default_axis_key=key)
        except Exception:
            candidate = None
        if candidate is None:
            return None
        if str(candidate.axis_key or key) != str(key):
            return None
        return _clamp_interval(candidate, space)
    if isinstance(raw, (list, tuple)) and not isinstance(raw, (str, bytes)) and len(raw) == 2:
        try:
            low, high = float(raw[0]), float(raw[1])
        except (TypeError, ValueError):
            return None
        if not (np.isfinite(low) and np.isfinite(high)):
            return None
        low, high = sorted((low, high))
        try:
            candidate = AxisInterval(
                space.minimum, space.maximum, low=low, up=high,
                locked=bool(np.isclose(low, high)), axis_key=key,
            )
        except (TypeError, ValueError):
            return None
        return _clamp_interval(candidate, space)
    return None


def _interval_from_params(params: Any, space: AxisSpace, key: str) -> Optional[AxisInterval]:
    if not isinstance(params, Mapping):
        return None
    coords = np.asarray(space.coords, dtype=np.float64).reshape(-1)
    raw = params.get("time_interval")
    interval = _interval_from_state(raw, space, key)
    if interval is not None:
        return interval
    range_raw = params.get("time_range")
    if (
        coords.size
        and isinstance(range_raw, (list, tuple))
        and not isinstance(range_raw, (str, bytes))
        and len(range_raw) == 2
    ):
        try:
            low, high = int(range_raw[0]), int(range_raw[1])
        except (TypeError, ValueError):
            low = high = 0
        low = max(0, min(int(coords.size) - 1, min(low, high)))
        high = max(0, min(int(coords.size) - 1, max(low, high)))
        candidate = AxisInterval.from_indices(coords, low, high, locked=(low == high), axis_key=key)
        if candidate is not None:
            return _clamp_interval(candidate, space)
    frame_raw = params.get("frame_index")
    if coords.size and frame_raw is not None and not isinstance(frame_raw, bool):
        try:
            index = int(frame_raw)
        except (TypeError, ValueError):
            index = 0
        index = max(0, min(int(coords.size) - 1, index))
        candidate = AxisInterval.from_indices(coords, index, index, locked=True, axis_key=key)
        if candidate is not None:
            return _clamp_interval(candidate, space)
    return None


def read_time_interval(params: Mapping[str, Any], space: AxisSpace, *, fallback_params: Any = None) -> AxisInterval:
    """从页面参数恢复时间区间；缺失时按 1.x 口径回退来源冻结参数，最后落在首帧锁定。"""
    interval = _interval_from_params(params, space, "delay")
    if interval is None:
        interval = _interval_from_params(fallback_params, space, "delay")
    if interval is not None:
        return interval
    coords = np.asarray(space.coords, dtype=np.float64).reshape(-1)
    initial = float(coords[0]) if coords.size else float(space.minimum)
    if not np.isfinite(initial):
        initial = float(space.minimum)
    return space.as_interval(low=initial, up=initial, locked=True)


def time_write_params(interval: AxisInterval) -> dict:
    """把新的时间区间翻译成结果页要写回的 params（与旧 1.x 的 time_interval 同形）。"""
    state = copy.deepcopy(interval.as_dict())
    if not state.get("axis_key"):
        state["axis_key"] = "delay"
    return {"time_interval": state}


def make_time_binding(
    kind: str,
    space: AxisSpace,
    interval: AxisInterval,
    *,
    editable: bool,
) -> IntervalBinding:
    def write(new_interval: AxisInterval) -> Mapping[str, Any]:
        return time_write_params(new_interval)

    return IntervalBinding(
        kind=kind,
        space=space,
        interval=interval,
        editable=bool(editable),
        write=write,
    )


def time_override_interval(params: Mapping[str, Any]) -> Optional[AxisInterval]:
    """页面参数里由底栏写回的时间区间覆盖值（仅识别映射形态，避免误触创建期元数据）。"""
    if not isinstance(params, Mapping):
        return None
    raw = params.get("time_interval")
    if not isinstance(raw, Mapping):
        return None
    try:
        candidate = AxisInterval.from_dict(copy.deepcopy(dict(raw)), default_axis_key="delay")
    except Exception:
        return None
    if candidate is None:
        return None
    if str(candidate.axis_key or "delay") != "delay":
        return None
    return candidate


def edc_recomputable(
    params: Mapping[str, Any],
    *,
    require_edc_kind: bool = False,
    require_log10: bool = False,
) -> bool:
    """对应 1.x ``_edc_time_recomputable``：冻结 EDC 来源与逐曲线选区元数据是否完整可重算。"""
    if not isinstance(params, Mapping):
        return False
    if require_edc_kind:
        if canonical_kind(params.get("comparison_kind")) != PAGE_KIND_EDC:
            return False
    if require_log10:
        if str(params.get("log_base") or "") != "log10":
            return False
    source = params.get("edc_source")
    if not isinstance(source, Mapping):
        return False
    if str(source.get("page_kind") or "") not in EDC_SOURCE_KINDS:
        return False
    if not isinstance(source.get("params"), Mapping):
        return False
    try:
        rotation = float(source.get("rotation_angle"))
    except (TypeError, ValueError, OverflowError):
        return False
    if not np.isfinite(rotation):
        return False
    overlays = params.get("overlay_curves") or ()
    if not isinstance(overlays, (list, tuple)):
        return False
    base = params.get("base_curve")
    curves = [base, *overlays]
    metadata = params.get("curve_metadata")
    if (
        not curves
        or any(not isinstance(curve, Mapping) for curve in curves)
        or not isinstance(metadata, (list, tuple))
        or len(metadata) != len(curves)
    ):
        return False
    metadata_by_id = {
        str(item.get("curve_id")): item
        for item in metadata
        if isinstance(item, Mapping)
    }
    curve_ids = set()
    for curve in curves:
        curve_id = str(curve.get("curve_id") or "")
        item = metadata_by_id.get(curve_id)
        if (
            curve.get("recipe_id")
            or not curve_id
            or curve_id in curve_ids
            or not isinstance(item, Mapping)
            or not isinstance(item.get("selection"), Mapping)
        ):
            return False
        try:
            if len(tuple(item.get("index_bounds"))) != 6:
                return False
        except TypeError:
            return False
        curve_ids.add(curve_id)
    return True


def canonical_source_kind(raw: Any) -> Optional[str]:
    text = str(raw or "").strip()
    if text in ("home", "builtin:home"):
        return "home"
    if text in ("axis_integral", "builtin:axis_integral"):
        return "axis_integral"
    if text in ("axis_integral_crop", "builtin:axis_integral_crop"):
        return "axis_integral_crop"
    return None


__all__ = [
    "EDC_SOURCE_KINDS",
    "EDC_SOURCE_PASSTHROUGH_KEYS",
    "axis_space_from_spec",
    "canonical_source_kind",
    "edc_recomputable",
    "make_time_binding",
    "read_time_interval",
    "spatial_space_from_axes",
    "time_override_interval",
    "time_space_from_axes",
    "time_write_params",
]