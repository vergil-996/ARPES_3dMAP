# -*- coding: utf-8 -*-
"""Geometry and mode selection for slice and 1D curve calibration.

Zero Qt imports: parses a displayed 2D axis-slice ``DataSnapshot`` together with
the full ``source_raw`` snapshot, maps displayed physical coordinates back to
exact fractional sample indices in the original uncropped source volume (handling
crop bounds, non-uniform axes, descending axes, E flip, swapped display axes,
and XY rotation around the energy axis), and determines per-axis availability.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.data import DataKind, DataSnapshot
from bandscope.core.result_1d import curve_mirror_offset
from bandscope.processing.energy_calibration import (
    axis_direction,
    axis_value_at_index,
    resolve_zero_index,
)

AXIS_SLICE_PAGE_KINDS: Tuple[str, ...] = (
    "builtin:axis_integral",
    "builtin:axis_integral_crop",
)
ROLES: Tuple[str, ...] = ("X", "Y", "E")

MODE_THREE_POINT = "three_point"
MODE_THREE_LINE = "three_line"

AXIS_HORIZONTAL = "h"
AXIS_VERTICAL = "v"

DEFAULT_MOMENTUM_UNIT = "Å⁻¹"
DEFAULT_ENERGY_UNIT = "eV"


def _norm_unit(value: Any) -> str:
    return str(value or "").strip()


def _norm_role(value: Any, fallback: str = "") -> str:
    text = str(value or "").strip().upper()
    if text in ROLES:
        return text
    if text in ("KX",):
        return "X"
    if text in ("KY",):
        return "Y"
    if text in ("ENERGY",):
        return "E"
    return fallback


def default_target_unit(role: str, current_unit: str) -> str:
    """Preferred target unit: keep current unit; else Å⁻¹ for momentum, eV for energy."""
    unit = _norm_unit(current_unit)
    if unit:
        return unit
    norm = _norm_role(role)
    if norm in ("X", "Y"):
        return DEFAULT_MOMENTUM_UNIT
    if norm == "E":
        return DEFAULT_ENERGY_UNIT
    return ""


def infer_plane(h_role: str, v_role: str, metadata: Optional[Mapping[str, Any]] = None) -> str:
    meta = metadata if isinstance(metadata, Mapping) else {}
    plane = str(meta.get("plane") or "").strip().lower()
    if plane in ("xy", "xz", "yz"):
        return plane
    pair = {_norm_role(h_role), _norm_role(v_role)}
    if pair == {"X", "Y"}:
        return "xy"
    if pair == {"X", "E"}:
        return "xz"
    if pair == {"Y", "E"}:
        return "yz"
    return ""


def is_axis_slice_page(page_kind: Any) -> bool:
    return str(page_kind or "").strip() in AXIS_SLICE_PAGE_KINDS


def is_axis_slice_snapshot(snapshot: Any, *, page_kind: str = "") -> bool:
    if not isinstance(snapshot, DataSnapshot):
        return False
    if snapshot.kind is not DataKind.MAP_2D:
        return False
    if page_kind and not is_axis_slice_page(page_kind):
        return False
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    if len(axes) < 2:
        return False
    r0 = _norm_role(getattr(axes[0], "role", ""))
    r1 = _norm_role(getattr(axes[1], "role", ""))
    if r0 not in ROLES or r1 not in ROLES or r0 == r1:
        return False
    meta = getattr(snapshot, "metadata", None)
    meta = meta if isinstance(meta, Mapping) else {}
    if meta.get("path_slice") or str(meta.get("integration") or "") == "path_slice":
        return False
    if page_kind:
        return True
    plane = infer_plane(r0, r1, meta)
    return plane in ("xy", "xz", "yz")


def choose_calibration_mode(plane: str, unit_h: str, unit_v: str) -> str:
    """Select interaction mode on tool entry.

    - Both units non-empty and identical -> three-point (momentum type).
    - Units differ or only one is present -> three-line (energy type).
    - Both units empty -> XY uses three-point; XZ / YZ use three-line.
    """
    uh = _norm_unit(unit_h)
    uv = _norm_unit(unit_v)
    if uh and uv:
        return MODE_THREE_POINT if uh == uv else MODE_THREE_LINE
    if uh or uv:
        return MODE_THREE_LINE
    return MODE_THREE_POINT if str(plane or "").strip().lower() == "xy" else MODE_THREE_LINE


def _cos_sin_deg(angle_deg: float) -> Tuple[float, float]:
    rad = math.radians(float(angle_deg or 0.0))
    c = math.cos(rad)
    s = math.sin(rad)
    if abs(c) < 1e-12:
        c = 0.0
    if abs(s) < 1e-12:
        s = 0.0
    return c, s


def _fraction_in_axis(values: np.ndarray, physical: float) -> float:
    """Map physical coordinate to fractional sample index in ``values`` (extrapolates)."""
    v = np.asarray(values, dtype=np.float64).reshape(-1)
    if v.size <= 1:
        return 0.0
    return float(resolve_zero_index(v, target_value=float(physical)))


def _infer_slice_range(
    full_values: np.ndarray,
    view_values: np.ndarray,
    explicit_range: Optional[Tuple[int, int]],
) -> Tuple[int, int]:
    n_full = int(full_values.size)
    n_view = int(view_values.size)
    if explicit_range is not None and len(explicit_range) == 2:
        lo, hi = int(explicit_range[0]), int(explicit_range[1])
        if 0 <= lo <= hi < n_full and (hi - lo + 1) == n_view:
            return (lo, hi)
    if n_view == n_full:
        return (0, max(n_full - 1, 0))
    if n_view > 0 and n_full > 0:
        # Fallback: match view_values[0] and view_values[-1] inside full_values.
        start = _fraction_in_axis(full_values, float(view_values[0]))
        idx = int(round(start))
        idx = max(0, min(max(n_full - n_view, 0), idx))
        return (idx, idx + n_view - 1)
    return (0, max(n_full - 1, 0))


def _role_rotation_availability(
    plane: str,
    role: str,
    rotation_deg: float,
    rotation_applied: bool,
) -> Tuple[bool, str]:
    angle = float(rotation_deg or 0.0)
    if not rotation_applied or abs(angle % 360.0) < 1e-6 or abs((angle % 360.0) - 360.0) < 1e-6:
        return True, ""
    if role == "E":
        return True, ""
    if plane == "xy":
        # XY slice spans the full rotated XY plane, so 2D inverse rotation is exact.
        return True, ""
    _c, s = _cos_sin_deg(angle)
    if abs(s) < 1e-6:
        # 180° reverses the momentum axis without mixing kx and ky.
        return True, ""
    return (
        False,
        f"数据体绕能量轴旋转 {angle:.3g}° 后，该轴混合了原始 kx 和 ky，回正后可重新定标。",
    )


@dataclass(frozen=True)
class SliceCalibrationContext:
    """Coordinate mapping for one displayed slice or curve page."""

    source_id: str
    page_id: str
    view_id: str
    data_generation: int
    plane: str
    h_role: str
    v_role: str
    h_values: np.ndarray
    v_values: np.ndarray
    h_view_values: np.ndarray
    v_view_values: np.ndarray
    h_range: Tuple[int, int]
    v_range: Tuple[int, int]
    h_unit: str
    v_unit: str
    h_label: str
    v_label: str
    rotation_deg: float
    rotation_applied: bool
    rotation_shape: Tuple[int, int]
    e_flipped: bool
    z_rotated: bool
    h_enabled: bool
    v_enabled: bool
    h_disabled_reason: str = ""
    v_disabled_reason: str = ""
    #: 1D 曲线页的页面绑定信息（页面类型、曲线列表、同一批采样匹配结果与写回落点）。
    curve_page: Optional[Dict[str, Any]] = None

    @property
    def can_three_point(self) -> bool:
        return bool(self.h_enabled and self.v_enabled)

    def role_for(self, axis_key: str) -> str:
        return self.h_role if axis_key == AXIS_HORIZONTAL else self.v_role

    def values_for(self, axis_key: str) -> np.ndarray:
        return self.h_values if axis_key == AXIS_HORIZONTAL else self.v_values

    def view_values_for(self, axis_key: str) -> np.ndarray:
        return self.h_view_values if axis_key == AXIS_HORIZONTAL else self.v_view_values

    def unit_for(self, axis_key: str) -> str:
        return self.h_unit if axis_key == AXIS_HORIZONTAL else self.v_unit

    def label_for(self, axis_key: str) -> str:
        return self.h_label if axis_key == AXIS_HORIZONTAL else self.v_label

    def enabled_for(self, axis_key: str) -> bool:
        return bool(self.h_enabled if axis_key == AXIS_HORIZONTAL else self.v_enabled)

    def disabled_reason_for(self, axis_key: str) -> str:
        return self.h_disabled_reason if axis_key == AXIS_HORIZONTAL else self.v_disabled_reason

    def range_for(self, axis_key: str) -> Tuple[int, int]:
        return self.h_range if axis_key == AXIS_HORIZONTAL else self.v_range

    def _xy_offset_and_cs(self) -> Tuple[float, float, float, float, float, float]:
        nx, ny = float(self.rotation_shape[0]), float(self.rotation_shape[1])
        cx = (nx - 1.0) / 2.0
        cy = (ny - 1.0) / 2.0
        c, s = _cos_sin_deg(self.rotation_deg)
        ox = cx - (c * cx + s * cy)
        oy = cy - (-s * cx + c * cy)
        return c, s, cx, cy, ox, oy

    def display_data_to_source_index(self, data_x: float, data_y: float) -> Tuple[float, float]:
        """Map displayed physical ``(data_x, data_y)`` to full source fractional indices.

        Returns ``(idx_h, idx_v)`` corresponding to ``(self.h_values, self.v_values)``.
        """
        local_h = _fraction_in_axis(self.h_view_values, float(data_x))
        local_v = _fraction_in_axis(self.v_view_values, float(data_y))
        rot_h = float(self.h_range[0]) + local_h
        rot_v = float(self.v_range[0]) + local_v
        if not self.rotation_applied or abs(self.rotation_deg % 360.0) < 1e-6:
            return (rot_h, rot_v)
        c, s, _cx, _cy, ox, oy = self._xy_offset_and_cs()
        if self.plane == "xy":
            if self.h_role == "X" and self.v_role == "Y":
                u = c * rot_h + s * rot_v + ox
                v = -s * rot_h + c * rot_v + oy
                return (float(u), float(v))
            if self.h_role == "Y" and self.v_role == "X":
                u = c * rot_v + s * rot_h + ox
                v = -s * rot_v + c * rot_h + oy
                return (float(v), float(u))
        # XZ / YZ at 180° reverses only the momentum axis without mixing.
        if abs(s) < 1e-6:
            nx, ny = float(self.rotation_shape[0]), float(self.rotation_shape[1])
            src_h = ((nx - 1.0) - rot_h) if self.h_role == "X" else (
                ((ny - 1.0) - rot_h) if self.h_role == "Y" else rot_h
            )
            src_v = ((nx - 1.0) - rot_v) if self.v_role == "X" else (
                ((ny - 1.0) - rot_v) if self.v_role == "Y" else rot_v
            )
            return (float(src_h), float(src_v))
        return (rot_h, rot_v)

    def source_index_to_display_data(self, idx_h: float, idx_v: float) -> Tuple[float, float]:
        """Inverse of :meth:`display_data_to_source_index`."""
        src_h = float(idx_h)
        src_v = float(idx_v)
        if not self.rotation_applied or abs(self.rotation_deg % 360.0) < 1e-6:
            rot_h, rot_v = src_h, src_v
        else:
            c, s, cx, cy, _ox, _oy = self._xy_offset_and_cs()
            if self.plane == "xy":
                if self.h_role == "X" and self.v_role == "Y":
                    du, dv = src_h - cx, src_v - cy
                    rot_h = cx + c * du - s * dv
                    rot_v = cy + s * du + c * dv
                elif self.h_role == "Y" and self.v_role == "X":
                    du, dv = src_v - cx, src_h - cy
                    rot_x = cx + c * du - s * dv
                    rot_y = cy + s * du + c * dv
                    rot_h, rot_v = rot_y, rot_x
                else:
                    rot_h, rot_v = src_h, src_v
            elif abs(s) < 1e-6:
                nx, ny = float(self.rotation_shape[0]), float(self.rotation_shape[1])
                rot_h = ((nx - 1.0) - src_h) if self.h_role == "X" else (
                    ((ny - 1.0) - src_h) if self.h_role == "Y" else src_h
                )
                rot_v = ((nx - 1.0) - src_v) if self.v_role == "X" else (
                    ((ny - 1.0) - src_v) if self.v_role == "Y" else src_v
                )
            else:
                rot_h, rot_v = src_h, src_v
        local_h = rot_h - float(self.h_range[0])
        local_v = rot_v - float(self.v_range[0])
        return (
            axis_value_at_index(self.h_view_values, local_h),
            axis_value_at_index(self.v_view_values, local_v),
        )

    def source_index_to_physical(self, axis_key: str, idx: float) -> float:
        return axis_value_at_index(self.values_for(axis_key), float(idx))

    def physical_to_source_index(self, axis_key: str, physical: float) -> float:
        return float(resolve_zero_index(self.values_for(axis_key), target_value=float(physical)))

    def display_bounds(self) -> Tuple[float, float, float, float]:
        """Visible displayed data coordinate bounds ``(x_min, x_max, y_min, y_max)``."""
        hv = self.h_view_values
        vv = self.v_view_values
        return (
            float(min(hv[0], hv[-1])),
            float(max(hv[0], hv[-1])),
            float(min(vv[0], vv[-1])),
            float(max(vv[0], vv[-1])),
        )

    def clamp_display_point(self, data_x: float, data_y: float) -> Tuple[float, float]:
        x_min, x_max, y_min, y_max = self.display_bounds()
        return (
            min(max(float(data_x), x_min), x_max),
            min(max(float(data_y), y_min), y_max),
        )

    def effective_zero_source_index(self, axis_key: str) -> float:
        return float(resolve_zero_index(self.values_for(axis_key), target_value=0.0))

    def measure_three_point(
        self,
        p1_src: Tuple[float, float],
        p2_src: Tuple[float, float],
    ) -> Tuple[float, float]:
        """Return ``(grid_distance, physical_distance)`` for two source-index points."""
        di = float(p2_src[0]) - float(p1_src[0])
        dj = float(p2_src[1]) - float(p1_src[1])
        grid_dist = float(math.hypot(di, dj))
        ph1_h = axis_value_at_index(self.h_values, p1_src[0])
        ph1_v = axis_value_at_index(self.v_values, p1_src[1])
        ph2_h = axis_value_at_index(self.h_values, p2_src[0])
        ph2_v = axis_value_at_index(self.v_values, p2_src[1])
        phys_dist = float(math.hypot(ph2_h - ph1_h, ph2_v - ph1_v))
        return grid_dist, phys_dist

    def measure_axis_lines(self, axis_key: str, l1_src: float, l2_src: float) -> Tuple[float, float]:
        """Return ``(abs_grid_gap, abs_physical_gap)`` for two source-index lines."""
        gap = abs(float(l2_src) - float(l1_src))
        vals = self.values_for(axis_key)
        p1 = axis_value_at_index(vals, l1_src)
        p2 = axis_value_at_index(vals, l2_src)
        return gap, abs(p2 - p1)

    def direction_for(self, axis_key: str) -> float:
        return axis_direction(self.values_for(axis_key))


def build_slice_context(
    view_snapshot: DataSnapshot,
    source_snapshot: Optional[DataSnapshot] = None,
    *,
    view_id: str = "",
    page_id: str = "",
    page_kind: str = "",
) -> SliceCalibrationContext:
    """Parse view + source_raw snapshots into a :class:`SliceCalibrationContext`."""
    if not is_axis_slice_snapshot(view_snapshot, page_kind=page_kind):
        raise ValueError("当前聚焦视图不是 XY / XZ / YZ 轴切片。")
    axes = tuple(getattr(view_snapshot, "axes", ()) or ())
    h_axis, v_axis = axes[0], axes[1]
    h_role = _norm_role(getattr(h_axis, "role", ""))
    v_role = _norm_role(getattr(v_axis, "role", ""))
    meta = getattr(view_snapshot, "metadata", None)
    meta = dict(meta) if isinstance(meta, Mapping) else {}
    plane = infer_plane(h_role, v_role, meta)
    h_view_values = np.asarray(h_axis.values, dtype=np.float64).reshape(-1)
    v_view_values = np.asarray(v_axis.values, dtype=np.float64).reshape(-1)
    if h_view_values.size == 0 or v_view_values.size == 0:
        raise ValueError("切片坐标轴为空。")

    src_axes_by_role: Dict[str, Any] = {}
    if source_snapshot is not None:
        for axis in tuple(getattr(source_snapshot, "axes", ()) or ()):
            role = _norm_role(getattr(axis, "role", ""))
            if role in ROLES:
                src_axes_by_role[role] = axis

    h_src = src_axes_by_role.get(h_role, h_axis)
    v_src = src_axes_by_role.get(v_role, v_axis)
    h_values = np.asarray(h_src.values, dtype=np.float64).reshape(-1)
    v_values = np.asarray(v_src.values, dtype=np.float64).reshape(-1)

    role_ranges_raw = meta.get("slice_role_ranges")
    role_ranges: Dict[str, Tuple[int, int]] = {}
    if isinstance(role_ranges_raw, Mapping):
        for k, pair in role_ranges_raw.items():
            rk = _norm_role(k)
            if rk in ROLES and isinstance(pair, (list, tuple)) and len(pair) == 2:
                try:
                    role_ranges[rk] = (int(pair[0]), int(pair[1]))
                except (TypeError, ValueError):
                    pass

    h_range = _infer_slice_range(h_values, h_view_values, role_ranges.get(h_role))
    v_range = _infer_slice_range(v_values, v_view_values, role_ranges.get(v_role))

    rot_shape_raw = meta.get("slice_rotation_shape") or meta.get("slice_full_shape")
    if isinstance(rot_shape_raw, (list, tuple)) and len(rot_shape_raw) >= 2:
        try:
            rot_shape = (int(rot_shape_raw[0]), int(rot_shape_raw[1]))
        except (TypeError, ValueError):
            rot_shape = (
                int(src_axes_by_role["X"].values.size) if "X" in src_axes_by_role else int(h_values.size),
                int(src_axes_by_role["Y"].values.size) if "Y" in src_axes_by_role else int(v_values.size),
            )
    else:
        rot_shape = (
            int(src_axes_by_role["X"].values.size) if "X" in src_axes_by_role else int(h_values.size),
            int(src_axes_by_role["Y"].values.size) if "Y" in src_axes_by_role else int(v_values.size),
        )

    rotation_deg = float(getattr(view_snapshot, "rotation_deg", 0.0) or 0.0)
    rotation_applied = bool(meta.get("rotation_applied", False))
    h_enabled, h_reason = _role_rotation_availability(plane, h_role, rotation_deg, rotation_applied)
    v_enabled, v_reason = _role_rotation_availability(plane, v_role, rotation_deg, rotation_applied)

    source_id = str(
        getattr(source_snapshot, "source_id", "") or getattr(view_snapshot, "source_id", "") or ""
    )
    resolved_page_id = str(page_id or getattr(view_snapshot, "page_id", "") or "")
    resolved_view_id = str(view_id or getattr(view_snapshot, "view_id", "") or "")
    generation = int(
        getattr(source_snapshot, "data_generation", getattr(view_snapshot, "data_generation", 0)) or 0
    )

    return SliceCalibrationContext(
        source_id=source_id,
        page_id=resolved_page_id,
        view_id=resolved_view_id,
        data_generation=generation,
        plane=plane,
        h_role=h_role,
        v_role=v_role,
        h_values=h_values,
        v_values=v_values,
        h_view_values=h_view_values,
        v_view_values=v_view_values,
        h_range=h_range,
        v_range=v_range,
        h_unit=_norm_unit(getattr(h_src, "unit", "")),
        v_unit=_norm_unit(getattr(v_src, "unit", "")),
        h_label=str(getattr(h_src, "label", "") or h_role),
        v_label=str(getattr(v_src, "label", "") or v_role),
        rotation_deg=rotation_deg,
        rotation_applied=rotation_applied,
        rotation_shape=rot_shape,
        e_flipped=bool(getattr(view_snapshot, "e_flipped", False)),
        z_rotated=bool(getattr(view_snapshot, "z_rotated", False)),
        h_enabled=h_enabled,
        v_enabled=v_enabled,
        h_disabled_reason=h_reason,
        v_disabled_reason=v_reason,
    )


PATH_SLICE_PAGE_KIND = "builtin:path_slice"
#: 路径页横轴禁用原因：路径 k 沿用来源数据体的动量定标。
PATH_AXIS_DISABLED_REASON = "横轴是沿折线累计的路径坐标，沿用来源数据体的动量定标，不能单独定标。"


def is_path_slice_snapshot(snapshot: Any, *, page_kind: str = "") -> bool:
    """路径切片结果页：2D 快照、横轴角色 K（路径 k）、纵轴角色 E。"""
    if not isinstance(snapshot, DataSnapshot):
        return False
    if snapshot.kind is not DataKind.MAP_2D:
        return False
    if page_kind and str(page_kind or "").strip() != PATH_SLICE_PAGE_KIND:
        return False
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    if len(axes) < 2:
        return False
    h_role = str(getattr(axes[0], "role", "") or "").strip().upper()
    v_role = _norm_role(getattr(axes[1], "role", ""))
    if h_role != "K" or v_role != "E":
        return False
    meta = getattr(snapshot, "metadata", None)
    meta = meta if isinstance(meta, Mapping) else {}
    return any(
        meta.get(key) is not None
        for key in ("path_k_full", "path_e_full", "path_nodes", "path_calibrated")
    )


def build_path_slice_context(
    view_snapshot: DataSnapshot,
    source_snapshot: Optional[DataSnapshot] = None,
    *,
    view_id: str = "",
    page_id: str = "",
) -> SliceCalibrationContext:
    """路径切片结果页的定标上下文：只定纵轴能量并写回来源，横轴路径 k 禁用。

    纵轴显示值取快照 E 轴，完整值取来源快照的 E 轴（路径页能量网格是来源 E 轴的
    连续子区间）；横轴路径 k 只用于显示与拖动范围。路径 k 已含来源旋转，E 轴不受
    旋转影响，因此旋转角固定为 0 且不标记已应用。
    """
    if not is_path_slice_snapshot(view_snapshot):
        raise ValueError("当前聚焦视图不是路径切片结果页。")
    axes = tuple(getattr(view_snapshot, "axes", ()) or ())
    h_axis, v_axis = axes[0], axes[1]
    h_view_values = np.asarray(h_axis.values, dtype=np.float64).reshape(-1)
    v_view_values = np.asarray(v_axis.values, dtype=np.float64).reshape(-1)
    if h_view_values.size == 0 or v_view_values.size == 0:
        raise ValueError("路径切片坐标轴为空。")
    v_src = v_axis
    if source_snapshot is not None:
        for axis in tuple(getattr(source_snapshot, "axes", ()) or ()):
            if _norm_role(getattr(axis, "role", "")) == "E":
                v_src = axis
                break
    v_values = np.asarray(v_src.values, dtype=np.float64).reshape(-1)
    if v_values.size == 0:
        raise ValueError("来源能量轴为空。")
    v_range = _infer_slice_range(v_values, v_view_values, None)
    h_values = np.array(h_view_values, dtype=np.float64, copy=True)
    h_range = (0, max(int(h_values.size) - 1, 0))
    source_id = str(
        getattr(source_snapshot, "source_id", "") or getattr(view_snapshot, "source_id", "") or ""
    )
    resolved_page_id = str(page_id or getattr(view_snapshot, "page_id", "") or "")
    resolved_view_id = str(view_id or getattr(view_snapshot, "view_id", "") or "")
    generation = int(
        getattr(source_snapshot, "data_generation", getattr(view_snapshot, "data_generation", 0)) or 0
    )
    return SliceCalibrationContext(
        source_id=source_id,
        page_id=resolved_page_id,
        view_id=resolved_view_id,
        data_generation=generation,
        plane="path",
        h_role="K",
        v_role="E",
        h_values=h_values,
        v_values=v_values,
        h_view_values=h_view_values,
        v_view_values=v_view_values,
        h_range=h_range,
        v_range=v_range,
        h_unit=_norm_unit(getattr(h_axis, "unit", "")),
        v_unit=_norm_unit(getattr(v_src, "unit", "")),
        h_label=str(getattr(h_axis, "label", "") or "k"),
        v_label=str(getattr(v_src, "label", "") or "E"),
        rotation_deg=0.0,
        rotation_applied=False,
        rotation_shape=(int(h_values.size), int(v_values.size)),
        e_flipped=bool(getattr(view_snapshot, "e_flipped", False)),
        z_rotated=bool(getattr(view_snapshot, "z_rotated", False)),
        h_enabled=False,
        v_enabled=True,
        h_disabled_reason=PATH_AXIS_DISABLED_REASON,
        v_disabled_reason="",
    )


CURVE_PAGE_SERVICE_ID = "builtin.spectral_analysis.curve_pages"
#: 单曲线内置 1D 页型（横轴可能为 E）。
SINGLE_CURVE_PAGE_KINDS: Tuple[str, ...] = (
    "builtin:edc_curve",
    "builtin:energy_dos",
    "builtin:generic_curve",
)
#: 自定义多曲线页型（横轴可能为 E）。
CURVE_COLLECTION_PAGE_KINDS: Tuple[str, ...] = (
    "builtin:curve_comparison_1d",
    "builtin:log_curve",
    "builtin:generic_curves",
)
CURVE_1D_PAGE_KINDS: Tuple[str, ...] = SINGLE_CURVE_PAGE_KINDS + CURVE_COLLECTION_PAGE_KINDS
#: 1D 曲线页纵轴禁用原因：纵轴仅用于显示，不参与定标。
CURVE_V_AXIS_DISABLED_REASON = "1D 曲线页的纵轴仅用于显示，不参与定标。"
#: 页面横轴与来源 E 轴不是同一批采样时的提示。
CURVE_PAGE_ONLY_NOTICE = "本页横轴与来源 E 轴不是同一批采样，仅修改本页"
#: 来源提交失败后本页回滚也失败时的提示。
CURVE_PAGE_ROLLBACK_FAILED_NOTICE = "来源定标未生效，本页横轴回滚也失败，请重新进入定标核对页面横轴。"

_CURVE_COMPARISON_AXIS_KEYS: Dict[str, str] = {
    "edc_curve": "E",
    "builtin:edc_curve": "E",
    "energy_dos": "E",
    "builtin:energy_dos": "E",
    "slice_dos": "delay",
    "builtin:slice_dos": "delay",
}


def _mirror_axis_values(values: Any) -> np.ndarray:
    """按 (min + max) - x 镜像横轴（E 翻转显示）；与 E 翻转口径一致且为对合变换。"""
    arr = np.array(values, dtype=np.float64, copy=True).reshape(-1)
    if arr.size < 2:
        return arr
    finite = arr[np.isfinite(arr)]
    if finite.size == 0:
        return arr
    low, high = float(finite.min()), float(finite.max())
    return (low + high) - arr


def curve_snapshot_axis_key(snapshot: Any) -> str:
    """1D 曲线快照的横轴角色：优先 metadata['x_axis_key']，其次 axes[0].role。"""
    meta = getattr(snapshot, "metadata", None)
    meta = meta if isinstance(meta, Mapping) else {}
    key = str(meta.get("x_axis_key") or "").strip().upper()
    if key:
        return key
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    if axes:
        return str(getattr(axes[0], "role", "") or "").strip().upper()
    return ""


def is_curve_1d_snapshot(snapshot: Any, *, require_energy: bool = False) -> bool:
    """内置 1D 渲染面的曲线快照：CURVE_1D 且至少带横轴。"""
    if not isinstance(snapshot, DataSnapshot):
        return False
    if snapshot.kind is not DataKind.CURVE_1D:
        return False
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    if not axes:
        return False
    if require_energy and curve_snapshot_axis_key(snapshot) != "E":
        return False
    return True


def match_curve_axis_interval(
    page_axis: Any, full_axis: Any
) -> Optional[Tuple[int, int]]:
    """页面横轴与完整 E 轴是否为同一批连续采样（容差口径同 crop_selection.model）。

    要求页面横轴与完整轴的一个连续子区间逐点一致且顺序一致；返回 inclusive 序号区间。
    """
    values = np.asarray(page_axis, dtype=np.float64).reshape(-1)
    full = np.asarray(full_axis, dtype=np.float64).reshape(-1)
    if values.size == 0 or full.size < values.size:
        return None
    if not np.all(np.isfinite(values)) or not np.all(np.isfinite(full)):
        return None
    scale = max(float(np.max(np.abs(full))), float(np.max(np.abs(values))), 1.0)
    tolerance = max(1e-9, 1e-7 * scale)
    first = int(np.argmin(np.abs(full - values[0])))
    last = int(np.argmin(np.abs(full - values[-1])))
    if abs(float(full[first]) - float(values[0])) > tolerance:
        return None
    if abs(float(full[last]) - float(values[-1])) > tolerance:
        return None
    if first > last or (last - first + 1) != int(values.size):
        return None
    if not bool(np.all(np.abs(full[first : last + 1] - values) <= tolerance)):
        return None
    return first, last


def source_energy_axis_spec(snapshot: Any) -> Optional[Any]:
    """来源快照中角色为 E 的轴；缺失或非有限时返回 None。"""
    if not isinstance(snapshot, DataSnapshot):
        return None
    for axis in tuple(getattr(snapshot, "axes", ()) or ()):
        if _norm_role(getattr(axis, "role", "")) != "E":
            continue
        values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
        if values.size == 0 or not bool(np.all(np.isfinite(values))):
            return None
        return axis
    return None


def source_energy_axis_values(snapshot: Any) -> Optional[np.ndarray]:
    axis = source_energy_axis_spec(snapshot)
    if axis is None:
        return None
    return np.array(getattr(axis, "values", ()), dtype=np.float64, copy=True).reshape(-1)


def curve_page_from_snapshot(
    snapshot: DataSnapshot,
    *,
    page_kind: str = "",
    recomputable: bool = False,
    x_unit: str = "",
    source_id: Optional[str] = None,
    x_match_policy: str = "shared",
    base_curve_id: Optional[str] = None,
) -> Dict[str, Any]:
    """把内置 1D 曲线快照规范成曲线页绑定（x_data 为未镜像的物理值）。"""
    if not is_curve_1d_snapshot(snapshot):
        raise ValueError("当前视图不是 1D 曲线快照。")
    if curve_snapshot_axis_key(snapshot) != "E":
        raise ValueError("当前页横轴不是能量轴，无法定标。")
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    x_axis = axes[0]
    y_axis = axes[1] if len(axes) > 1 else None
    x_display = np.array(getattr(x_axis, "values", ()), dtype=np.float64, copy=True).reshape(-1)
    y_values = np.array(getattr(snapshot, "array", ()), dtype=np.float64, copy=True).reshape(-1)
    if x_display.size == 0 or x_display.size != y_values.size:
        raise ValueError("1D 曲线横纵坐标长度无效。")
    e_flipped = bool(getattr(snapshot, "e_flipped", False))
    x_physical = _mirror_axis_values(x_display) if e_flipped else np.array(x_display, copy=True)
    curve_id = str(base_curve_id or "main")
    resolved_source = str(source_id or getattr(snapshot, "source_id", "") or "")
    x_label = str(getattr(x_axis, "label", "") or "").strip() or "E"
    y_label = str(getattr(y_axis, "label", "") or "").strip() if y_axis is not None else ""
    if not y_label:
        y_label = "Intensity (a.u.)"
    return {
        "page_kind": str(page_kind or ""),
        "view": "1d",
        "origin": "snapshot",
        "single_curve": True,
        "x_axis_key": "E",
        "x_unit": str(x_unit or getattr(x_axis, "unit", "") or ""),
        "e_flipped": e_flipped,
        "recomputable": bool(recomputable),
        "x_match_policy": str(x_match_policy or "shared"),
        "base_curve_id": curve_id,
        "source_id": resolved_source,
        "x_label": x_label,
        "y_label": y_label,
        "curves": [
            {
                "curve_id": curve_id,
                "is_base": True,
                "label": str(getattr(y_axis, "label", "") or "") if y_axis is not None else "",
                "x_data": x_physical,
                "x_display": np.array(x_display, copy=True),
                "y_data": y_values,
                "source_id": resolved_source,
                "recomputable": bool(recomputable),
            }
        ],
    }


def curve_page_from_service(
    payload: Any,
    *,
    page_kind: str = "",
    single_curve: bool = False,
    x_label: str = "",
    y_label: str = "",
) -> Dict[str, Any]:
    """把曲线页服务 read_curve_axes 的返回规范成曲线页绑定。"""
    if not isinstance(payload, Mapping):
        raise ValueError("曲线页服务未返回有效结果。")
    if not bool(payload.get("ok")):
        raise ValueError(str(payload.get("message") or "无法读取曲线页横轴信息。"))
    x_axis_key = str(payload.get("x_axis_key") or "").strip().upper()
    if x_axis_key != "E":
        raise ValueError("当前页横轴不是能量轴，无法定标。")
    e_flipped = bool(payload.get("e_flipped", False))
    curves = []
    for index, item in enumerate(list(payload.get("curves") or ())):
        if not isinstance(item, Mapping):
            continue
        try:
            x_arr = np.asarray(item.get("x_data"), dtype=np.float64).reshape(-1).copy()
            y_arr = np.asarray(item.get("y_data"), dtype=np.float64).reshape(-1).copy()
        except (TypeError, ValueError):
            continue
        if x_arr.size == 0 or x_arr.size != y_arr.size:
            continue
        curve_id = str(item.get("curve_id") or f"curve-{index}")
        curves.append(
            {
                "curve_id": curve_id,
                "is_base": bool(item.get("is_base", False)),
                "label": str(item.get("label") or ""),
                "x_data": x_arr,
                "y_data": y_arr,
                "source_id": str(item.get("source_id") or ""),
                "recomputable": bool(item.get("recomputable", False)),
            }
        )
    if not curves:
        raise ValueError("曲线页没有可定标的曲线数据。")
    mirror = curve_mirror_offset(c["x_data"] for c in curves) if e_flipped else None
    for curve in curves:
        x = curve["x_data"]
        curve["x_display"] = mirror - x if mirror is not None else x.copy()
    base_id = str(payload.get("base_curve_id") or "")
    base = next((c for c in curves if c["is_base"]), None)
    if base is None and base_id:
        base = next((c for c in curves if c["curve_id"] == base_id), None)
    if base is None:
        base = curves[0]
    for curve in curves:
        curve["is_base"] = curve is base
    base_id = base_id or str(base["curve_id"])
    root_source = str(payload.get("source_id") or "")
    if not root_source:
        root_source = str(base.get("source_id") or "") if single_curve else ""
    policy = str(payload.get("x_match_policy") or "shared").strip() or "shared"
    resolved_kind = str(page_kind or payload.get("page_kind") or "")
    return {
        "page_kind": resolved_kind,
        "view": "1d" if single_curve else str(payload.get("view") or "curves"),
        "origin": "service",
        "single_curve": bool(single_curve),
        "x_axis_key": "E",
        "x_unit": str(payload.get("x_unit") or ""),
        "e_flipped": e_flipped,
        "recomputable": bool(payload.get("recomputable", False)),
        "x_match_policy": policy,
        "base_curve_id": base_id,
        "source_id": root_source,
        "x_label": str(x_label or ""),
        "y_label": str(y_label or ""),
        "curves": curves,
    }


def build_curve_context(
    curve_page: Mapping[str, Any],
    source_snapshot: Optional[DataSnapshot] = None,
    *,
    view_id: str = "",
    page_id: str = "",
    page_params: Optional[Mapping[str, Any]] = None,
) -> SliceCalibrationContext:
    """由曲线页绑定与来源快照构建 1D 定标上下文（plane='1d'，仅横轴可用）。"""
    if not isinstance(curve_page, Mapping):
        raise ValueError("缺少 1D 曲线页绑定信息。")
    binding = dict(curve_page)
    normalized: list[Dict[str, Any]] = []
    for item in list(binding.get("curves") or ()):
        if not isinstance(item, Mapping):
            continue
        x_data = np.asarray(item.get("x_data"), dtype=np.float64).reshape(-1).copy()
        y_data = np.asarray(item.get("y_data"), dtype=np.float64).reshape(-1).copy()
        x_display = np.asarray(item.get("x_display"), dtype=np.float64).reshape(-1).copy()
        if x_data.size == 0 or x_data.size != y_data.size or x_display.size != x_data.size:
            continue
        entry = dict(item)
        entry["x_data"] = x_data
        entry["y_data"] = y_data
        entry["x_display"] = x_display
        normalized.append(entry)
    if not normalized:
        raise ValueError("曲线页没有可定标的曲线数据。")
    e_flipped = bool(binding.get("e_flipped", False))
    source_axis = source_energy_axis_spec(source_snapshot) if source_snapshot is not None else None
    source_values = (
        np.array(getattr(source_axis, "values", ()), dtype=np.float64, copy=True).reshape(-1)
        if source_axis is not None
        else None
    )
    resolved_source_id = str(getattr(source_snapshot, "source_id", "") or "") if source_snapshot is not None else ""
    for curve in normalized:
        curve["matched_range"] = (
            match_curve_axis_interval(curve["x_data"], source_values)
            if source_values is not None
            else None
        )
    base = next((curve for curve in normalized if curve.get("is_base")), normalized[0])
    base_range = base.get("matched_range")
    base_matches = bool(resolved_source_id and base_range is not None and source_values is not None)
    h_view_values = np.array(base["x_display"], dtype=np.float64, copy=True)
    if base_matches:
        h_values = np.array(source_values, dtype=np.float64, copy=True)
        h_range = (int(base_range[0]), int(base_range[1]))
    else:
        h_values = np.array(base["x_data"], dtype=np.float64, copy=True)
        h_range = (0, max(int(h_values.size) - 1, 0))
    # 画布尚未提供视限时，竖线也要覆盖所有曲线，横轴仍取基准曲线。
    y_low, y_high = math.inf, -math.inf
    for curve in normalized:
        y = curve["y_data"]
        finite_y = y[np.isfinite(y)]
        if finite_y.size:
            y_low = min(y_low, float(finite_y.min()))
            y_high = max(y_high, float(finite_y.max()))
    if y_low > y_high:
        y_low, y_high = 0.0, 1.0
    elif y_low == y_high:
        pad = max(abs(y_low) * 0.05, 1.0)
        y_low, y_high = y_low - pad, y_high + pad
    v_view_values = np.array([y_low, y_high], dtype=np.float64)
    v_values = np.array(v_view_values, dtype=np.float64, copy=True)
    params = page_params if isinstance(page_params, Mapping) else {}
    base_params = params.get("base_curve")
    base_params = base_params if isinstance(base_params, Mapping) else {}
    x_label = str(binding.get("x_label") or base_params.get("xlabel") or "").strip() or "E"
    y_label = str(binding.get("y_label") or "").strip() or "Intensity (a.u.)"
    h_unit = str(binding.get("x_unit") or "").strip()
    # 页面自身的单位（回滚时按它写回，避免把来源 E 轴单位带到原本无单位的页面）。
    page_x_unit = h_unit
    if not h_unit and source_axis is not None:
        h_unit = _norm_unit(getattr(source_axis, "unit", ""))
    binding["curves"] = normalized
    binding["base_matches_source"] = bool(base_matches)
    binding["base_match_range"] = (
        (int(base_range[0]), int(base_range[1])) if base_matches else None
    )
    binding["source_id"] = str(binding.get("source_id") or resolved_source_id or "")
    binding["x_label"] = x_label
    binding["y_label"] = y_label
    binding["x_unit"] = h_unit
    binding["page_x_unit"] = page_x_unit
    binding["e_flipped"] = e_flipped
    generation = int(getattr(source_snapshot, "data_generation", 0) or 0) if source_snapshot is not None else 0
    return SliceCalibrationContext(
        source_id=resolved_source_id if source_snapshot is not None else "",
        page_id=str(page_id or ""),
        view_id=str(view_id or ""),
        data_generation=generation,
        plane="1d",
        h_role="E",
        v_role="Y",
        h_values=h_values,
        v_values=v_values,
        h_view_values=h_view_values,
        v_view_values=v_view_values,
        h_range=h_range,
        v_range=(0, 1),
        h_unit=h_unit,
        v_unit="",
        h_label=x_label,
        v_label=y_label,
        rotation_deg=0.0,
        rotation_applied=False,
        rotation_shape=(int(h_values.size), int(v_view_values.size)),
        e_flipped=e_flipped,
        z_rotated=False,
        h_enabled=True,
        v_enabled=False,
        h_disabled_reason="",
        v_disabled_reason=CURVE_V_AXIS_DISABLED_REASON,
        curve_page=binding,
    )


def page_axis_key_from_params(page_kind: Any, params: Any) -> Optional[str]:
    """从 1D 页面参数推断横轴角色；确实判断不了时返回 None（按钮保持可用，激活时再校验）。"""
    kind = str(page_kind or "").strip()
    if kind not in CURVE_1D_PAGE_KINDS:
        return None
    values = params if isinstance(params, Mapping) else {}

    def _norm(value: Any) -> Optional[str]:
        text = str(value or "").strip().upper()
        return text or None

    base = values.get("base_curve")
    if isinstance(base, Mapping):
        key = _norm(base.get("x_axis_key"))
        if key:
            return key
    key = _norm(values.get("x_axis_key"))
    if key:
        return key
    curves = values.get("curves")
    if isinstance(curves, Mapping):
        key = _norm(curves.get("x_axis_key"))
        if key:
            return key
    comparison_kind = str(values.get("comparison_kind") or "").strip()
    mapped = _CURVE_COMPARISON_AXIS_KEYS.get(comparison_kind)
    if mapped:
        return mapped.upper()
    return None


__all__ = [
    "AXIS_HORIZONTAL",
    "AXIS_SLICE_PAGE_KINDS",
    "AXIS_VERTICAL",
    "CURVE_1D_PAGE_KINDS",
    "CURVE_COLLECTION_PAGE_KINDS",
    "CURVE_PAGE_ONLY_NOTICE",
    "CURVE_PAGE_ROLLBACK_FAILED_NOTICE",
    "CURVE_PAGE_SERVICE_ID",
    "CURVE_V_AXIS_DISABLED_REASON",
    "DEFAULT_ENERGY_UNIT",
    "DEFAULT_MOMENTUM_UNIT",
    "MODE_THREE_LINE",
    "MODE_THREE_POINT",
    "PATH_AXIS_DISABLED_REASON",
    "PATH_SLICE_PAGE_KIND",
    "SINGLE_CURVE_PAGE_KINDS",
    "SliceCalibrationContext",
    "build_curve_context",
    "build_path_slice_context",
    "build_slice_context",
    "choose_calibration_mode",
    "curve_page_from_service",
    "curve_page_from_snapshot",
    "curve_snapshot_axis_key",
    "default_target_unit",
    "infer_plane",
    "is_axis_slice_page",
    "is_axis_slice_snapshot",
    "is_curve_1d_snapshot",
    "is_path_slice_snapshot",
    "match_curve_axis_interval",
    "page_axis_key_from_params",
    "source_energy_axis_spec",
    "source_energy_axis_values",
]
