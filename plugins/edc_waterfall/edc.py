# -*- coding: utf-8 -*-
"""EDC 瀑布图的纯数值部分（2.0 协议）。

数值口径与 1.x 保持一致：

- **自动步长**：完整未裁剪动量轴的中位相邻间距，下限 ``1e-4``，回退 ``0.01``；
- **最近邻采样**：在裁剪后的动量轴上按物理位置落点、取最近采样点，端点必然
  入选；结果按物理 k 升序排列（降序轴会被排成升序）；
- **逐曲线归一化**：除以曲线最大值，全零/非有限曲线输出全零；
- **自动标题**：页面标题用中文，绘图与出版用 ASCII；裁剪后缀按完整轴坐标生成。

只用 NumPy，不导入 Qt、宿主或旧扩展协议。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

import numpy as np

DEFAULT_STEP = 0.01
MIN_STEP = 0.0001
MAX_STEP = 10.0
OFFSET_STEP = 1.2
XLABEL = "Intensity (normalized, arb. u.)"

MODE_AUTO = "auto"
MODE_MANUAL = "manual"
MODE_CHOICES = (MODE_AUTO, MODE_MANUAL)


def step_mode_label(mode: str) -> str:
    return "自动（完整 k 轴中位间距）" if str(mode) != MODE_MANUAL else "手动"


@dataclass(frozen=True)
class AxisView:
    """只读轴描述（替代旧协议的 DerivedAxis）。"""

    key: str
    label: str
    values: np.ndarray
    unit: str = ""
    source: str = "file"

    def __post_init__(self) -> None:
        array = np.asarray(self.values, dtype=np.float64).reshape(-1)
        readonly = array.view()
        readonly.flags.writeable = False
        object.__setattr__(self, "values", readonly)

    @property
    def has_coordinates(self) -> bool:
        return self.source == "file"

    def sample_spacing(self) -> float:
        values = np.asarray(self.values, dtype=np.float64).reshape(-1)
        if values.size < 2:
            return 0.0
        diffs = np.abs(np.diff(values))
        diffs = diffs[np.isfinite(diffs) & (diffs > 1e-12)]
        return float(np.median(diffs)) if diffs.size else 0.0


@dataclass(frozen=True)
class Source2D:
    """派生页的空间来源与当前扫描区间（可序列化，随页面参数保存）。"""

    plugin_id: str
    action_id: str
    source_page_id: str
    source_page_kind: str
    axis_index: int
    integral_low: int
    integral_up: int
    integral_mid: int
    source_mode: str = "frame"
    frame_index: int = 0
    time_low: int = 0
    time_up: int = 0
    time_interval: Optional[Mapping[str, Any]] = None
    scope_id: str = "full"
    crop_rect: Optional[Tuple[int, int, int, int]] = None
    source_title: str = ""
    data_generation: int = 0

    def to_mapping(self) -> Dict[str, Any]:
        return {
            "plugin_id": str(self.plugin_id),
            "action_id": str(self.action_id),
            "source_page_id": str(self.source_page_id),
            "source_page_kind": str(self.source_page_kind),
            "axis_index": int(self.axis_index),
            "integral_low": int(self.integral_low),
            "integral_up": int(self.integral_up),
            "integral_mid": int(self.integral_mid),
            "source_mode": str(self.source_mode),
            "frame_index": int(self.frame_index),
            "time_low": int(self.time_low),
            "time_up": int(self.time_up),
            "time_interval": dict(self.time_interval) if isinstance(self.time_interval, Mapping) else None,
            "scope_id": str(self.scope_id),
            "crop_rect": list(self.crop_rect) if self.crop_rect is not None else None,
            "source_title": str(self.source_title),
            "data_generation": int(self.data_generation),
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "Source2D":
        payload = dict(value or {})
        crop = payload.get("crop_rect")
        if isinstance(crop, Mapping):
            if all(key in crop for key in ("x_low", "x_up", "y_low", "y_up")):
                crop = [crop["x_low"], crop["x_up"], crop["y_low"], crop["y_up"]]
            else:
                crop = None
        if crop is not None:
            try:
                crop = tuple(int(v) for v in crop)[:4]
                if len(crop) != 4:
                    crop = None
            except (TypeError, ValueError):
                crop = None
        return cls(
            plugin_id=str(payload.get("plugin_id") or "edc_waterfall"),
            action_id=str(payload.get("action_id") or "create"),
            source_page_id=str(payload.get("source_page_id") or ""),
            source_page_kind=str(payload.get("source_page_kind") or ""),
            axis_index=int(payload.get("axis_index") or 0),
            integral_low=int(payload.get("integral_low") or 0),
            integral_up=int(payload.get("integral_up") or 0),
            integral_mid=int(payload.get("integral_mid") or 0),
            source_mode=str(payload.get("source_mode") or "frame"),
            frame_index=int(payload.get("frame_index") or 0),
            time_low=int(payload.get("time_low") or 0),
            time_up=int(payload.get("time_up") or 0),
            time_interval=dict(payload["time_interval"]) if isinstance(payload.get("time_interval"), Mapping) else None,
            scope_id=str(payload.get("scope_id") or "full"),
            crop_rect=crop,
            source_title=str(payload.get("source_title") or ""),
            data_generation=int(payload.get("data_generation") or 0),
        )


@dataclass(frozen=True)
class Input2D:
    """传给 compute_waterfall 的只读输入；data 顺序为 [k, E]。"""

    plugin_id: str
    source: Source2D
    params: Mapping[str, Any]
    data: np.ndarray
    k_axis: AxisView
    e_axis: AxisView
    k_axis_full: AxisView
    e_axis_full: AxisView
    integrated_axis: AxisView
    source_title: str = ""
    frame_label: str = ""
    roi_label: str = ""
    data_generation: int = 0

    def __post_init__(self) -> None:
        array = np.asarray(self.data, dtype=np.float64)
        readonly = array.view()
        readonly.flags.writeable = False
        object.__setattr__(self, "data", readonly)

    @property
    def shape(self) -> Tuple[int, int]:
        return (int(self.data.shape[0]), int(self.data.shape[1]))


@dataclass(frozen=True)
class WaterfallResult:
    k: np.ndarray
    sample_indices: np.ndarray
    energy: np.ndarray
    raw_curves: np.ndarray
    curves: np.ndarray
    curve_offsets: Optional[np.ndarray] = None
    offset_step: float = OFFSET_STEP
    title: str = ""
    plot_title: str = ""
    xlabel: str = XLABEL
    ylabel: str = "Energy"
    k_label: str = "k"
    integrated_label: str = ""
    integrated_range: Optional[Tuple[float, float]] = None
    integrated_center: Optional[float] = None
    params: Mapping[str, Any] = field(default_factory=dict)


def auto_step(full_k_axis) -> float:
    values = np.asarray(full_k_axis, dtype=np.float64).reshape(-1)
    if values.size < 2:
        return DEFAULT_STEP
    diffs = np.abs(np.diff(values))
    diffs = diffs[np.isfinite(diffs) & (diffs > 1e-12)]
    if diffs.size == 0:
        return DEFAULT_STEP
    return float(max(float(np.median(diffs)), MIN_STEP))


def resolve_step(params: Mapping[str, Any], full_k_axis) -> float:
    payload = params or {}
    mode = str(payload.get("k_step_mode") or MODE_AUTO)
    if mode == MODE_MANUAL:
        raw = payload.get("k_step")
        try:
            step = float(raw)
        except (TypeError, ValueError):
            raise ValueError("手动 k 步长必须是数值。")
        if not math.isfinite(step) or step < MIN_STEP or step > MAX_STEP:
            raise ValueError(
                f"手动 k 步长需在 {MIN_STEP}–{MAX_STEP} 之间（当前 {raw}）。"
            )
        return step
    return auto_step(full_k_axis)


def nearest_axis_indices(axis_values, step) -> np.ndarray:
    values = np.asarray(axis_values, dtype=np.float64).flatten()
    if values.size == 0:
        return np.array([], dtype=np.int64)
    if values.size == 1:
        return np.array([0], dtype=np.int64)
    safe_step = max(float(step), MIN_STEP)
    axis_min = float(np.min(values))
    axis_max = float(np.max(values))
    sampled_positions = list(np.arange(axis_min, axis_max + safe_step * 0.5, safe_step))
    sampled_positions.extend([axis_min, axis_max])
    indices = {
        int(np.argmin(np.abs(values - position)))
        for position in sampled_positions
    }
    sorted_indices = sorted(indices, key=lambda idx: float(values[idx]))
    return np.asarray(sorted_indices, dtype=np.int64)


def normalize_curve(curve) -> np.ndarray:
    values = np.asarray(curve, dtype=np.float64)
    max_value = np.max(values) if values.size else 0.0
    if not np.isfinite(max_value) or abs(max_value) < 1e-12:
        return np.zeros_like(values, dtype=np.float64)
    return values / max_value


def format_number(value) -> str:
    numeric = float(value)
    if abs(numeric) < 5e-7:
        numeric = 0.0
    text = f"{numeric:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def crop_rect_indices(input2d: Input2D) -> Optional[Tuple[int, int, int, int]]:
    rect = getattr(input2d.source, "crop_rect", None)
    if rect is None:
        return None
    try:
        return tuple(int(v) for v in rect)[:4]
    except (TypeError, ValueError):
        return None


def _safe_index(index, size: int) -> int:
    if size <= 0:
        return 0
    return int(np.clip(int(index), 0, size - 1))


def crop_suffix(input2d: Input2D) -> str:
    rect = crop_rect_indices(input2d)
    if rect is None:
        return ""
    k_values = np.asarray(input2d.k_axis_full.values, dtype=np.float64).reshape(-1)
    e_values = np.asarray(input2d.e_axis_full.values, dtype=np.float64).reshape(-1)
    if k_values.size == 0 or e_values.size == 0:
        return ""
    x_low = _safe_index(rect[0], k_values.size)
    x_up = _safe_index(rect[1], k_values.size)
    y_low = _safe_index(rect[2], e_values.size)
    y_up = _safe_index(rect[3], e_values.size)
    k_label = str(input2d.k_axis.label or "k")
    return (
        f", {k_label} {format_number(k_values[x_low])}~{format_number(k_values[x_up])}, "
        f"E {format_number(e_values[y_low])}~{format_number(e_values[y_up])}"
    )


def integrated_bounds(input2d: Input2D) -> Tuple[Optional[Tuple[float, float]], Optional[float]]:
    values = np.asarray(input2d.integrated_axis.values, dtype=np.float64).reshape(-1)
    if values.size == 0:
        return None, None
    source = input2d.source
    low = _safe_index(source.integral_low, values.size)
    up = _safe_index(source.integral_up, values.size)
    mid = _safe_index(source.integral_mid, values.size)
    return (float(values[low]), float(values[up])), float(values[mid])


def waterfall_title(input2d: Input2D, step: float, *, ascii_only: bool) -> str:
    k_label = str(input2d.k_axis.label or "k")
    integrated_label = str(input2d.integrated_axis.label or "")
    _bounds, center = integrated_bounds(input2d)
    center_text = format_number(center if center is not None else 0.0)
    step_text = f"{float(step):.3f}"
    suffix = crop_suffix(input2d)
    if ascii_only:
        return (
            f"EDC Waterfall [{k_label}, {integrated_label} center {center_text}, "
            f"step {step_text}]{suffix}"
        )
    return (
        f"EDC瀑布图 [{k_label}, {integrated_label}中心 {center_text}, "
        f"步长 {step_text}]{suffix}"
    )


def energy_label(input2d: Input2D) -> str:
    axis = input2d.e_axis
    unit = str(axis.unit or "").strip()
    if axis.has_coordinates and unit:
        return f"Energy ({unit})"
    return "Energy"


def compute_waterfall(input2d: Input2D) -> WaterfallResult:
    params = dict(input2d.params or {})
    step = resolve_step(params, input2d.k_axis_full.values)
    k_crop = np.asarray(input2d.k_axis.values, dtype=np.float64).reshape(-1)
    data = np.asarray(input2d.data, dtype=np.float64)
    if data.ndim != 2 or data.shape[0] != k_crop.size:
        raise ValueError("输入数据与动量轴长度不一致，无法采样。")
    if data.shape[0] < 2:
        raise ValueError("动量轴上的采样点不足，无法生成 EDC 瀑布图。")
    local_indices = nearest_axis_indices(k_crop, step)
    if local_indices.size < 2:
        raise ValueError("当前 k 步长过大，至少需要两条 EDC 曲线。")
    rect = crop_rect_indices(input2d)
    offset = int(rect[0]) if rect is not None else 0
    k_values = k_crop[local_indices]
    raw_curves = np.asarray(data[local_indices, :], dtype=np.float64)
    curves = np.asarray(
        [normalize_curve(curve) for curve in raw_curves], dtype=np.float64
    )
    sample_indices = (local_indices + offset).astype(np.int64)
    bounds, center = integrated_bounds(input2d)
    resolved_params: Dict[str, Any] = {
        "k_step": float(step),
        "k_step_mode": str(params.get("k_step_mode") or MODE_AUTO),
        "offset_step": OFFSET_STEP,
        "sample_count": int(local_indices.size),
        "data_generation": int(input2d.data_generation),
        "source_page": str(input2d.source.source_page_id),
    }
    return WaterfallResult(
        k=k_values,
        sample_indices=sample_indices,
        energy=np.asarray(input2d.e_axis.values, dtype=np.float64).reshape(-1),
        raw_curves=raw_curves,
        curves=curves,
        curve_offsets=None,
        offset_step=OFFSET_STEP,
        title=waterfall_title(input2d, step, ascii_only=False),
        plot_title=waterfall_title(input2d, step, ascii_only=True),
        xlabel=XLABEL,
        ylabel=energy_label(input2d),
        k_label=str(input2d.k_axis.label or "k"),
        integrated_label=str(input2d.integrated_axis.label or ""),
        integrated_range=bounds,
        integrated_center=center,
        params=resolved_params,
    )


def result_to_page_params(result: WaterfallResult, input2d: Optional[Input2D] = None) -> Dict[str, Any]:
    """把数值结果转成可 JSON 序列化、可随配方持久化的页面参数。"""
    params = dict(result.params or {})
    payload: Dict[str, Any] = {
        "schema": 1,
        "k": [float(v) for v in np.asarray(result.k, dtype=np.float64).reshape(-1)],
        "sample_indices": [int(v) for v in np.asarray(result.sample_indices).reshape(-1)],
        "energy": [float(v) for v in np.asarray(result.energy, dtype=np.float64).reshape(-1)],
        "raw_curves": np.asarray(result.raw_curves, dtype=np.float64).tolist(),
        "curves": np.asarray(result.curves, dtype=np.float64).tolist(),
        "offset_step": float(result.offset_step),
        "title": str(result.title),
        "plot_title": str(result.plot_title),
        "xlabel": str(result.xlabel),
        "ylabel": str(result.ylabel),
        "k_label": str(result.k_label),
        "integrated_label": str(result.integrated_label),
        "integrated_range": (
            [float(result.integrated_range[0]), float(result.integrated_range[1])]
            if result.integrated_range is not None
            else None
        ),
        "integrated_center": (
            float(result.integrated_center) if result.integrated_center is not None else None
        ),
        "params": params,
        "k_step_mode": str(params.get("k_step_mode") or MODE_AUTO),
        "k_step": float(params.get("k_step") or DEFAULT_STEP),
    }
    if input2d is not None:
        payload["source"] = input2d.source.to_mapping()
    return payload


def params_to_result(params: Mapping[str, Any]) -> WaterfallResult:
    """从页面参数还原数值结果（不修改输入）。"""
    payload = dict(params or {})
    k = np.asarray(payload.get("k"), dtype=np.float64).reshape(-1)
    energy = np.asarray(payload.get("energy"), dtype=np.float64).reshape(-1)
    raw_curves = np.asarray(payload.get("raw_curves"), dtype=np.float64)
    curves = np.asarray(payload.get("curves"), dtype=np.float64)
    if k.size == 0 or energy.size == 0 or curves.size == 0:
        raise ValueError("EDC 瀑布图页面缺少有效的曲线数据。")
    if raw_curves.shape != curves.shape:
        raise ValueError("EDC 瀑布图页面原始曲线与归一化曲线形状不一致。")
    if curves.ndim != 2 or curves.shape != (k.size, energy.size):
        raise ValueError(
            f"EDC 瀑布图曲线形状 {curves.shape} 与 (k={k.size}, E={energy.size}) 不一致。"
        )
    sample_indices = np.asarray(payload.get("sample_indices") or range(k.size), dtype=np.int64).reshape(-1)
    if sample_indices.size != k.size:
        sample_indices = np.arange(k.size, dtype=np.int64)
    bounds_raw = payload.get("integrated_range")
    bounds = None
    if isinstance(bounds_raw, (list, tuple)) and len(bounds_raw) == 2:
        try:
            bounds = (float(bounds_raw[0]), float(bounds_raw[1]))
        except (TypeError, ValueError):
            bounds = None
    center_raw = payload.get("integrated_center")
    try:
        center = float(center_raw) if center_raw is not None else None
    except (TypeError, ValueError):
        center = None
    return WaterfallResult(
        k=k,
        sample_indices=sample_indices,
        energy=energy,
        raw_curves=raw_curves,
        curves=curves,
        offset_step=float(payload.get("offset_step") or OFFSET_STEP),
        title=str(payload.get("title") or "EDC瀑布图"),
        plot_title=str(payload.get("plot_title") or payload.get("title") or "EDC Waterfall"),
        xlabel=str(payload.get("xlabel") or XLABEL),
        ylabel=str(payload.get("ylabel") or "Energy"),
        k_label=str(payload.get("k_label") or "k"),
        integrated_label=str(payload.get("integrated_label") or ""),
        integrated_range=bounds,
        integrated_center=center,
        params=dict(payload.get("params") or {}),
    )


__all__ = [
    "AxisView",
    "DEFAULT_STEP",
    "Input2D",
    "MAX_STEP",
    "MIN_STEP",
    "MODE_AUTO",
    "MODE_CHOICES",
    "MODE_MANUAL",
    "OFFSET_STEP",
    "Source2D",
    "WaterfallResult",
    "auto_step",
    "compute_waterfall",
    "crop_suffix",
    "energy_label",
    "format_number",
    "integrated_bounds",
    "nearest_axis_indices",
    "normalize_curve",
    "params_to_result",
    "resolve_step",
    "result_to_page_params",
    "step_mode_label",
    "waterfall_title",
];
