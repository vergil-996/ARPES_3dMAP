# -*- coding: utf-8 -*-
"""builtin.spectral_analysis 公共纯辅助：常量、曲线/地图快照校验与数值口径。

只依赖冻结契约与共享纯库，导入无副作用。
"""
from __future__ import annotations

import copy
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.contracts.data import (
    AxisSpec,
    DataKind,
    DataScope,
    DataSnapshot,
    as_readonly,
)

PLUGIN_ID = "builtin.spectral_analysis"

PAGE_KIND_EDC = "builtin:edc_curve"
PAGE_KIND_SLICE_DOS = "builtin:slice_dos"
PAGE_KIND_ENERGY_DOS = "builtin:energy_dos"
PAGE_KIND_SECOND_DERIVATIVE = "builtin:second_derivative"
PAGE_KIND_CURVE_COMPARISON = "builtin:curve_comparison_1d"
PAGE_KIND_LOG_CURVE = "builtin:log_curve"
PAGE_KIND_GENERIC_CURVE = "builtin:generic_curve"
PAGE_KIND_GENERIC_CURVES = "builtin:generic_curves"
PAGE_KIND_GENERIC_MAP2D = "builtin:generic_map2d"

PAGE_KINDS: Tuple[str, ...] = (
    PAGE_KIND_EDC,
    PAGE_KIND_SLICE_DOS,
    PAGE_KIND_ENERGY_DOS,
    PAGE_KIND_SECOND_DERIVATIVE,
    PAGE_KIND_CURVE_COMPARISON,
    PAGE_KIND_LOG_CURVE,
    PAGE_KIND_GENERIC_CURVE,
    PAGE_KIND_GENERIC_CURVES,
    PAGE_KIND_GENERIC_MAP2D,
)

#: 旧配方页型字符串 → 2.0 新页型（仅用于参数兼容阅读与导出布局判断）。
LEGACY_KIND_TO_NEW: Dict[str, str] = {
    "edc_curve": PAGE_KIND_EDC,
    "slice_dos": PAGE_KIND_SLICE_DOS,
    "energy_dos": PAGE_KIND_ENERGY_DOS,
    "second_derivative": PAGE_KIND_SECOND_DERIVATIVE,
    "curve_comparison_1d": PAGE_KIND_CURVE_COMPARISON,
    "log_curve": PAGE_KIND_LOG_CURVE,
    "plugin_curve": PAGE_KIND_GENERIC_CURVE,
    "plugin_curves": PAGE_KIND_GENERIC_CURVES,
    "plugin_map": PAGE_KIND_GENERIC_MAP2D,
}

NEW_KIND_TO_LEGACY: Dict[str, str] = {
    value: key for key, value in LEGACY_KIND_TO_NEW.items()
}

#: 与旧版 result_1d 同口径：源曲线语义 → 横轴键。
KIND_AXIS_KEYS: Dict[str, str] = {
    PAGE_KIND_EDC: "E",
    PAGE_KIND_ENERGY_DOS: "E",
    PAGE_KIND_SLICE_DOS: "delay",
}

#: 可比较的 1D 曲线页型。
COMPARABLE_PAGE_KINDS: Tuple[str, ...] = (
    PAGE_KIND_EDC,
    PAGE_KIND_SLICE_DOS,
    PAGE_KIND_ENERGY_DOS,
)

#: 拥有 1D/1d_comparison 视图上下文的曲线页型（用于右键曲线操作显隐）。
CURVE_PAGE_KINDS: Tuple[str, ...] = (
    PAGE_KIND_EDC,
    PAGE_KIND_SLICE_DOS,
    PAGE_KIND_ENERGY_DOS,
    PAGE_KIND_GENERIC_CURVE,
    PAGE_KIND_CURVE_COMPARISON,
    PAGE_KIND_LOG_CURVE,
    PAGE_KIND_GENERIC_CURVES,
)

#: 主页与轴积分页型（同时接受旧版无前缀写法，便于纯谓词测试与兼容参数）。
_HOME_PAGE_KINDS: Tuple[str, ...] = ("builtin:home", "home")
_AXIS_INTEGRAL_KINDS: Tuple[str, ...] = (
    "builtin:axis_integral",
    "axis_integral",
    "builtin:axis_integral_crop",
    "axis_integral_crop",
)


def _parse_axis_index(value: Any) -> Optional[int]:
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


def axis_index_of(params: Any) -> Optional[int]:
    """读取轴积分页的 axis_index（非法/缺失返回 None）。"""
    if not isinstance(params, Mapping):
        return None
    return _parse_axis_index(params.get("axis_index"))


def home_slice_axis(params: Any) -> Optional[int]:
    """主页切片态的单层轴（X=0/Y=1/E=2）；未切片返回 None，非法返回 -1。"""
    if not isinstance(params, Mapping):
        return None
    for key in ("slice_info", "home_slice_info"):
        info = params.get(key)
        if isinstance(info, Mapping) and info:
            if "axis" in info:
                axis = _parse_axis_index(info.get("axis"))
                return axis if axis is not None else -1
    if params.get("slice_axis") is not None:
        axis = _parse_axis_index(params.get("slice_axis"))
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


def can_create_edc_page(page_kind: Any, params: Any = None) -> bool:
    """1.x：主页或任一带合法 axis_index 的轴积分页。"""
    kind = str(page_kind or "")
    if kind in _HOME_PAGE_KINDS:
        return True
    if kind in _AXIS_INTEGRAL_KINDS:
        return axis_index_of(params) in (0, 1, 2)
    return False


def can_create_slice_dos_page(
    page_kind: Any, params: Any = None, scan_frames: Any = 0
) -> bool:
    """1.x：至少两个扫描帧，且主页或带合法 axis_index 的轴积分页。"""
    try:
        if int(scan_frames or 0) < 2:
            return False
    except (TypeError, ValueError):
        return False
    kind = str(page_kind or "")
    if kind in _HOME_PAGE_KINDS:
        return True
    if kind in _AXIS_INTEGRAL_KINDS:
        return axis_index_of(params) is not None
    return False


def can_create_energy_dos_page(page_kind: Any, params: Any = None) -> bool:
    """1.x：主页，或沿 X/Y 积分（axis_index∈(0,1)）的轴积分页。"""
    kind = str(page_kind or "")
    if kind in _HOME_PAGE_KINDS:
        return True
    if kind in _AXIS_INTEGRAL_KINDS:
        return axis_index_of(params) in (0, 1)
    return False


def can_create_second_derivative_page(page_kind: Any, params: Any = None) -> bool:
    """只判断当前页。三维结果的下游切片仍可沿 E 求导。"""
    kind = str(page_kind or "")
    if kind in ("builtin:path_slice", "path_slice"):
        return True
    if kind in _AXIS_INTEGRAL_KINDS:
        return axis_index_of(params) in (0, 1)
    if kind in _HOME_PAGE_KINDS:
        return home_slice_axis(params) in (None, 0, 1)
    return False


def curve_ops_view_available(view_kind: Any, page_kind: Any = "") -> bool:
    """1.x：曲线操作只在 1d / 1d_comparison 视图出现。"""
    kind = str(view_kind or "")
    if kind in ("1d", "1d_comparison"):
        return True
    if kind == "custom":
        return canonical_kind(page_kind) in CURVE_PAGE_KINDS
    return False


def copy_curve_page_available(view_kind: Any, page_kind: Any) -> bool:
    if not curve_ops_view_available(view_kind, page_kind):
        return False
    return canonical_kind(page_kind) in COMPARABLE_PAGE_KINDS


def paste_curve_page_available(view_kind: Any, page_kind: Any) -> bool:
    if not curve_ops_view_available(view_kind, page_kind):
        return False
    kind = canonical_kind(page_kind)
    return kind in COMPARABLE_PAGE_KINDS or kind == PAGE_KIND_CURVE_COMPARISON


def log_curve_page_available(view_kind: Any, page_kind: Any) -> bool:
    kind = canonical_kind(page_kind)
    return (
        curve_ops_view_available(view_kind, kind)
        and kind in CURVE_PAGE_KINDS
        and kind != PAGE_KIND_LOG_CURVE
    )

SPATIAL_KEYS: Tuple[str, ...] = ("X", "Y", "E")
AXIS_INDEX_BY_KEY = {"X": 0, "Y": 1, "E": 2}
DEFAULT_LABELS = {"X": "Kx", "Y": "Ky", "E": "E", "delay": "Delay"}

MAX_CURVES = 12
MAX_POINTS = 200_000
MAX_CELLS = 4_000_000

SUPPORTED_FORMATS_1D: Tuple[str, ...] = ("npz", "mat", "csv", "txt", "png", "pdf", "svg")
SUPPORTED_FORMATS_2D: Tuple[str, ...] = ("npz", "mat", "csv", "txt", "png", "pdf", "svg")


def canonical_kind(kind: Any) -> str:
    text = str(kind or "").strip()
    if text in PAGE_KINDS:
        return text
    return LEGACY_KIND_TO_NEW.get(text, text)


def page_params(page: Any) -> Dict[str, Any]:
    provenance = getattr(page, "provenance", None)
    if isinstance(provenance, Mapping):
        params = provenance.get("params")
        if isinstance(params, Mapping):
            return dict(params)
    return {}


def axis_label_text(axis: Any, fallback: str = "") -> str:
    label = str(getattr(axis, "label", "") or "").strip()
    unit = str(getattr(axis, "unit", "") or "").strip()
    if label and unit:
        return f"{label} ({unit})"
    return label or unit or fallback


def scan_label_text(scan: Any, fallback: str = "Delay") -> str:
    if scan is None:
        return fallback
    label = str(getattr(scan, "label", "") or "").strip()
    # The host's built-in scan names are Chinese in the assignment metadata.
    # A custom coordinate, even one with the same text, belongs to the user.
    default_name = {
        "time": ("时间", "Delay"),
        "temperature": ("温度", "Temperature"),
        "angle": ("角度", "Angle"),
    }.get(getattr(scan, "scan_type", None))
    if default_name and label == default_name[0]:
        label = default_name[1]
    unit = str(getattr(scan, "unit", "") or "").strip()
    if label and unit:
        return f"{label} ({unit})"
    return label or unit or fallback


def axis_role(axis: Any, index: int) -> str:
    role = str(getattr(axis, "role", "") or "").strip().upper()
    if role in ("X", "Y", "E"):
        return role
    return SPATIAL_KEYS[index % 3]


def make_axis_spec(
    role: str,
    values: Any,
    *,
    label: Optional[str] = None,
    unit: Optional[str] = None,
    flipped: bool = False,
) -> AxisSpec:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    diffs = np.diff(arr) if arr.size >= 2 else np.asarray([], dtype=np.float64)
    monotonic = bool(diffs.size == 0 or np.all(diffs > 0) or np.all(diffs < 0))
    uniform = bool(diffs.size == 0 or np.allclose(diffs, diffs[0], rtol=1e-9, atol=1e-12))
    return AxisSpec(
        role=str(role),
        label=str(label if label is not None else DEFAULT_LABELS.get(role, role)),
        unit=str(unit or ""),
        values=arr,
        is_monotonic=monotonic,
        is_uniform=uniform,
        is_flipped_display=bool(flipped),
    )


def snapshot_axes_by_role(snapshot: Any) -> Dict[str, Any]:
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    result: Dict[str, Any] = {}
    for index, axis in enumerate(axes[:3]):
        result[axis_role(axis, index)] = axis
    return result


def snapshot_coords(snapshot: Any) -> Dict[str, np.ndarray]:
    result: Dict[str, np.ndarray] = {}
    for role, axis in snapshot_axes_by_role(snapshot).items():
        result[role] = np.asarray(axis.values, dtype=np.float64).reshape(-1)
    for role in SPATIAL_KEYS:
        result.setdefault(role, np.arange(1, dtype=np.float64))
    scan = getattr(snapshot, "scan", None)
    if scan is not None and getattr(scan, "values", None) is not None:
        result["delay"] = np.asarray(scan.values, dtype=np.float64).reshape(-1)
    return result


# ---------------------------------------------------------------------------
# 1D 曲线快照校验（与旧 plugin_result_pages 同口径）
# ---------------------------------------------------------------------------


def normalize_curve_snapshot(snapshot: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(snapshot, Mapping):
        return None
    if snapshot.get("x_data") is None or snapshot.get("y_data") is None:
        return None
    try:
        x_data = np.asarray(snapshot.get("x_data"), dtype=np.float64).ravel()
        y_data = np.asarray(snapshot.get("y_data"), dtype=np.float64).ravel()
    except (TypeError, ValueError):
        return None
    if x_data.size == 0 or x_data.size != y_data.size:
        return None
    curve_kind = snapshot.get("curve_kind")
    if curve_kind is not None:
        curve_kind = canonical_kind(curve_kind)
    title = str(snapshot.get("title") or snapshot.get("source_title") or "1D Curve")
    source_title = str(snapshot.get("source_title") or title)
    label = str(snapshot.get("label") or source_title)
    xlabel = str(snapshot.get("xlabel") or "")
    result: Dict[str, Any] = {
        "curve_kind": curve_kind,
        "curve_id": str(snapshot.get("curve_id") or ""),
        "title": title,
        "source_title": source_title,
        "label": label,
        "xlabel": xlabel,
        "x_data": x_data.astype(float).tolist(),
        "y_data": y_data.astype(float).tolist(),
    }
    if isinstance(snapshot.get("palette_slot"), (int, np.integer)):
        result["palette_slot"] = int(snapshot["palette_slot"])
    if isinstance(snapshot.get("is_base"), bool):
        result["is_base"] = snapshot["is_base"]
    if snapshot.get("x_axis_key"):
        result["x_axis_key"] = str(snapshot["x_axis_key"])
    if snapshot.get("recipe_id"):
        result["recipe_id"] = str(snapshot["recipe_id"])
    for key in ("provenance_error", "source_path", "ylabel", "x_unit", "y_unit"):
        if key in snapshot:
            result[key] = str(snapshot[key] or "")
    return result


def log10_curve_y(y_data: Any) -> np.ndarray:
    values = np.asarray(y_data, dtype=np.float64)
    result = np.full(values.shape, np.nan, dtype=np.float64)
    positive = np.isfinite(values) & (values > 0)
    with np.errstate(divide="ignore", invalid="ignore"):
        result[positive] = np.log10(values[positive])
    return result


def curve_x_matches(reference: Mapping[str, Any], candidate: Mapping[str, Any]) -> bool:
    ref_x = np.asarray(reference.get("x_data"), dtype=np.float64).ravel()
    candidate_x = np.asarray(candidate.get("x_data"), dtype=np.float64).ravel()
    return ref_x.size == candidate_x.size and bool(
        np.allclose(ref_x, candidate_x, rtol=1e-6, atol=1e-8)
    )


# ---------------------------------------------------------------------------
# 通用曲线组 / 二维结果页校验（与旧 plugin_result_pages 同口径）
# ---------------------------------------------------------------------------


def normalize_curves(params: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(params, Mapping):
        return None
    spec = params.get("curves")
    if not isinstance(spec, Mapping):
        return None
    xlabel = _text(spec.get("xlabel"))
    ylabel = _text(spec.get("ylabel"))
    if xlabel is None or ylabel is None:
        return None
    series = spec.get("series")
    if not isinstance(series, (list, tuple)) or not 1 <= len(series) <= MAX_CURVES:
        return None
    policy = spec.get("x_match_policy", params.get("x_match_policy", "shared"))
    if policy not in ("shared", "per_curve"):
        return None
    units = {}
    for key in ("x_unit", "y_unit"):
        declared = _text(spec.get(key))
        if declared is None:
            return None
        units[key] = declared
    shared = None
    curves: List[Dict[str, Any]] = []
    for index, item in enumerate(series):
        if not isinstance(item, Mapping):
            return None
        x = _vector(item.get("x_data"))
        y = _vector(item.get("y_data"))
        if x is None or y is None or x.size != y.size:
            return None
        if x.size < 2 or x.size > MAX_POINTS:
            return None
        if not _strict_monotonic(x):
            return None
        if not _finite_or_missing(y):
            return None
        # Preserve the historical data-export label. Plotting determines
        # separately whether this text came from the user.
        label = _text(item.get("label"), default=f"曲线 {index + 1}")
        if label is None:
            return None
        if any(key in item and item[key] != value for key, value in units.items()):
            return None
        if shared is None:
            shared = x
        elif policy == "shared" and not np.array_equal(shared, x):
            return None
        curve = {"label": label, "y_data": y.tolist()}
        if policy == "per_curve":
            curve["x_data"] = x.tolist()
        curves.append(curve)
    return {
        **units,
        "xlabel": xlabel,
        "ylabel": ylabel,
        "x_axis_key": str(spec.get("x_axis_key") or ""),
        "x_match_policy": policy,
        "x": shared.tolist() if policy == "shared" else None,
        "series": curves,
        "point_count": int(shared.size) if policy == "shared" else None,
        "point_counts": [len(curve["y_data"]) for curve in curves],
        "curve_count": len(curves),
    }


def normalize_map(params: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(params, Mapping):
        return None
    spec = params.get("map")
    if not isinstance(spec, Mapping):
        return None
    texts: Dict[str, str] = {}
    for key, default in (
        ("xlabel", ""),
        ("ylabel", ""),
        ("value_label", ""),
        ("value_unit", ""),
        ("x_unit", ""),
        ("y_unit", ""),
    ):
        value = _text(spec.get(key), default=default)
        if value is None:
            return None
        texts[key] = value
    if not texts["value_label"].strip():
        return None
    x = _vector(spec.get("x"))
    y = _vector(spec.get("y"))
    if x is None or y is None or x.size < 2 or y.size < 2:
        return None
    if not _strict_monotonic(x) or not _strict_monotonic(y):
        return None
    values = spec.get("data")
    if values is None or isinstance(values, (str, bytes, Mapping)):
        return None
    try:
        data = np.asarray(values, dtype=np.float64)
    except (TypeError, ValueError):
        return None
    if data.ndim != 2 or data.shape != (x.size, y.size):
        return None
    if data.size > MAX_CELLS:
        return None
    if not _finite_or_missing(data):
        return None
    result: Dict[str, Any] = {
        "x": [float(value) for value in x],
        "y": [float(value) for value in y],
        "data": data,
        "point_count": [int(x.size), int(y.size)],
    }
    result.update(texts)
    return result


def label_with_unit(label: str, unit: str) -> str:
    if not unit or label.endswith((f"({unit})", f"（{unit}）")):
        return label
    return f"{label} ({unit})" if label else unit


def curves_context(title: str, snapshot: Mapping[str, Any]) -> Dict[str, Any]:
    curves = [
        {
            "curve_id": f"plugin:{index + 1}",
            "label": str(item["label"]),
            "source_title": str(title or ""),
            "x_data": list(item.get("x_data", snapshot["x"])),
            "y_data": list(item["y_data"]),
            "palette_slot": index,
            "is_base": index == 0,
        }
        for index, item in enumerate(snapshot["series"])
    ]
    return {
        "view": "1d_comparison",
        "title": str(title or ""),
        "xlabel": label_with_unit(snapshot["xlabel"], snapshot.get("x_unit", "")),
        "ylabel": label_with_unit(snapshot["ylabel"], snapshot.get("y_unit", "")),
        "x_unit": snapshot.get("x_unit", ""),
        "y_unit": snapshot.get("y_unit", ""),
        "x_axis_key": snapshot.get("x_axis_key", ""),
        "x_match_policy": snapshot.get("x_match_policy", "shared"),
        "declared_axis_labels": True,
        "curve_group": True,
        "curves": curves,
    }


def map_context(title: str, snapshot: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "view": "2d",
        "title": str(title or ""),
        "data": np.asarray(snapshot["data"], dtype=np.float64),
        "x": np.asarray(snapshot["x"], dtype=np.float64),
        "y": np.asarray(snapshot["y"], dtype=np.float64),
        "xlabel": str(snapshot["xlabel"]),
        "ylabel": str(snapshot["ylabel"]),
        "value_label": str(snapshot["value_label"]),
        "value_unit": str(snapshot["value_unit"]),
        "x_unit": str(snapshot["x_unit"]),
        "y_unit": str(snapshot["y_unit"]),
        "declared_axis_labels": True,
    }


def value_label_text(snapshot: Mapping[str, Any]) -> str:
    label = str(snapshot.get("value_label") or "").strip() or "Value"
    unit = str(snapshot.get("value_unit") or "").strip()
    return f"{label}（{unit}）" if unit else label


def export_key(label: Any, fallback: str) -> str:
    token = str(label or "").strip().split(" ")[0]
    token = re.sub(r"[^0-9A-Za-z_]+", "_", token).strip("_")
    if not token or token[0].isdigit():
        return fallback
    return token


# ---------------------------------------------------------------------------
# 二阶导（与旧 My3DAnalyzer._compute_axis_second_derivative 完全同式）
# ---------------------------------------------------------------------------


def compute_axis_second_derivative(
    data: Any,
    coordinate_axis: Any = None,
    derivative_axis: int = -1,
    threshold: float = 0.0,
) -> np.ndarray:
    """Return max(0, -d2I/dq2) along one selected array axis."""
    input_data = np.asarray(data)
    compute_dtype = (
        np.float32
        if input_data.dtype.kind == "f" and input_data.dtype.itemsize <= 4
        else np.float64
    )
    source = np.asarray(input_data, dtype=compute_dtype)
    if source.ndim == 0 or source.size == 0:
        return source.copy()

    axis_index = int(derivative_axis)
    if axis_index < 0:
        axis_index += source.ndim
    if axis_index < 0 or axis_index >= source.ndim:
        raise ValueError("Derivative axis is outside the source-data dimensions.")
    if source.shape[axis_index] < 3:
        return np.zeros_like(source)

    coordinate_values = (
        np.asarray(coordinate_axis, dtype=np.float64)
        if coordinate_axis is not None
        else None
    )
    if coordinate_values is not None:
        coordinate_values = np.ravel(coordinate_values)
    if (
        coordinate_values is None
        or coordinate_values.size != source.shape[axis_index]
        or not np.all(np.isfinite(coordinate_values))
    ):
        coordinate_values = np.arange(source.shape[axis_index], dtype=np.float64)
    else:
        coordinate_steps = np.diff(coordinate_values)
        if not (np.all(coordinate_steps > 0) or np.all(coordinate_steps < 0)):
            coordinate_values = np.arange(source.shape[axis_index], dtype=np.float64)

    first_derivative = np.gradient(
        source, coordinate_values, axis=axis_index, edge_order=2
    )
    curvature = -np.gradient(
        first_derivative, coordinate_values, axis=axis_index, edge_order=2
    )
    curvature[curvature < float(threshold)] = 0
    return curvature


# ---------------------------------------------------------------------------
# 阈值 / 校验工具
# ---------------------------------------------------------------------------


def _text(value: Any, *, default: str = "") -> Optional[str]:
    if value is None:
        return default
    return value if isinstance(value, str) else None


def _vector(value: Any) -> Optional[np.ndarray]:
    if value is None or isinstance(value, (str, bytes, Mapping)):
        return None
    try:
        array = np.asarray(value, dtype=np.float64)
    except (TypeError, ValueError):
        return None
    if array.ndim != 1 or array.size == 0:
        return None
    return array


def _strict_monotonic(values: np.ndarray) -> bool:
    if values.size < 2 or not np.all(np.isfinite(values)):
        return False
    steps = np.diff(values)
    return bool(np.all(steps > 0) or np.all(steps < 0))


def _finite_or_missing(values: Any) -> bool:
    array = np.asarray(values, dtype=np.float64)
    return bool(np.all(np.isfinite(array) | np.isnan(array)))


# ---------------------------------------------------------------------------
# 1D 上下文 / 裁剪链重放 / 快照构造
# ---------------------------------------------------------------------------


def apply_1d_crop_regions(context: Mapping[str, Any], params: Mapping[str, Any]) -> Dict[str, Any]:
    from bandscope.core.crop_model import apply_crop_regions

    regions = list((params or {}).get("crop_regions") or [])
    result = dict(context)
    if not regions:
        return result
    replayed = apply_crop_regions(result, regions)
    if replayed.get("crop_empty"):
        raise ValueError("裁剪范围内没有有效数据。")
    return dict(replayed)


def mirror_x_for_display(x_values: Any, *, flip_x: bool) -> np.ndarray:
    arr = np.array(x_values, dtype=np.float64, copy=True).reshape(-1)
    if not flip_x or arr.size < 2:
        return arr
    finite = arr[np.isfinite(arr)]
    if finite.size == 0:
        return arr
    low, high = float(finite.min()), float(finite.max())
    return (low + high) - arr


def build_curve_snapshot(
    x_values: Any,
    y_values: Any,
    *,
    x_role: str,
    x_label: str,
    x_unit: str,
    y_label: str = "Intensity",
    y_unit: str = "a.u.",
    source_id: str = "",
    data_generation: int = 0,
    page_id: Optional[str] = None,
    metadata: Optional[Mapping[str, Any]] = None,
    e_flipped: bool = False,
    flip_x: bool = False,
) -> DataSnapshot:
    x_arr = mirror_x_for_display(x_values, flip_x=flip_x)
    y_arr = np.asarray(y_values, dtype=np.float64).reshape(-1)
    if x_arr.size != y_arr.size:
        raise ValueError("1D 曲线横纵坐标长度不一致。")
    x_axis = make_axis_spec(x_role, x_arr, label=x_label, unit=x_unit, flipped=bool(e_flipped))
    y_axis = make_axis_spec("Intensity", np.arange(y_arr.size, dtype=np.float64), label=y_label, unit=y_unit)
    meta = copy.deepcopy(dict(metadata or {}))
    meta.setdefault("x_axis_key", x_role)
    meta.setdefault("xlabel", axis_label_text(x_axis))
    meta.setdefault("ylabel", axis_label_text(y_axis))
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.CURVE_1D,
        source_id=str(source_id or ""),
        array=y_arr,
        axes=(x_axis, y_axis),
        data_generation=int(data_generation or 0),
        page_id=page_id,
        e_flipped=bool(e_flipped),
        metadata=meta,
    )


def build_map_snapshot(
    data_xy: Any,
    x_axis: AxisSpec,
    y_axis: AxisSpec,
    *,
    source_id: str,
    data_generation: int,
    page_id: Optional[str] = None,
    rotation_deg: float = 0.0,
    e_flipped: bool = False,
    z_rotated: bool = False,
    metadata: Optional[Mapping[str, Any]] = None,
) -> DataSnapshot:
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
        metadata={**dict(metadata or {}), "array_axis_order": (1, 0)},
    )


__all__ = [
    "AXIS_INDEX_BY_KEY",
    "COMPARABLE_PAGE_KINDS",
    "CURVE_PAGE_KINDS",
    "DEFAULT_LABELS",
    "KIND_AXIS_KEYS",
    "LEGACY_KIND_TO_NEW",
    "NEW_KIND_TO_LEGACY",
    "PAGE_KINDS",
    "PAGE_KIND_CURVE_COMPARISON",
    "PAGE_KIND_EDC",
    "PAGE_KIND_ENERGY_DOS",
    "PAGE_KIND_GENERIC_CURVE",
    "PAGE_KIND_GENERIC_CURVES",
    "PAGE_KIND_GENERIC_MAP2D",
    "PAGE_KIND_LOG_CURVE",
    "PAGE_KIND_SECOND_DERIVATIVE",
    "PAGE_KIND_SLICE_DOS",
    "PLUGIN_ID",
    "SPATIAL_KEYS",
    "SUPPORTED_FORMATS_1D",
    "SUPPORTED_FORMATS_2D",
    "apply_1d_crop_regions",
    "as_readonly",
    "axis_label_text",
    "axis_role",
    "build_curve_snapshot",
    "axis_index_of",
    "build_map_snapshot",
    "can_create_edc_page",
    "can_create_energy_dos_page",
    "can_create_second_derivative_page",
    "can_create_slice_dos_page",
    "canonical_kind",
    "compute_axis_second_derivative",
    "copy_curve_page_available",
    "curve_ops_view_available",
    "curve_x_matches",
    "curves_context",
    "export_key",
    "home_slice_axis",
    "log_curve_page_available",
    "paste_curve_page_available",
    "log10_curve_y",
    "make_axis_spec",
    "map_context",
    "mirror_x_for_display",
    "normalize_curve_snapshot",
    "normalize_curves",
    "normalize_map",
    "page_params",
    "scan_label_text",
    "snapshot_axes_by_role",
    "snapshot_coords",
    "value_label_text",
]
