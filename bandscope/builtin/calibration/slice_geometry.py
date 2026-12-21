# -*- coding: utf-8 -*-
"""Pure geometry and mode-selection logic for 2D slice calibration.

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
    """Resolved coordinate mapping for one displayed 2D axis slice."""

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


__all__ = [
    "AXIS_HORIZONTAL",
    "AXIS_SLICE_PAGE_KINDS",
    "AXIS_VERTICAL",
    "DEFAULT_ENERGY_UNIT",
    "DEFAULT_MOMENTUM_UNIT",
    "MODE_THREE_LINE",
    "MODE_THREE_POINT",
    "SliceCalibrationContext",
    "build_slice_context",
    "choose_calibration_mode",
    "default_target_unit",
    "infer_plane",
    "is_axis_slice_page",
    "is_axis_slice_snapshot",
]
