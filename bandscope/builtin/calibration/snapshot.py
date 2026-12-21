# -*- coding: utf-8 -*-
"""builtin.calibration 的快照适配、定标计算与导出载荷（纯数据，无 Qt 副作用）。"""
from __future__ import annotations

import copy
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.data import (
    AxisSpec,
    DataSnapshot,
    NumericVolumeResult,
    ScanAxisSpec,
    Volume3D,
    Volume4D,
)
from bandscope.core.axis_mapping import AXIS_MAPPING_VERSION, interpolate_axis
from bandscope.processing.energy_calibration import (
    calibrate_axis_by_index,
    calibrate_energy_axis,
    set_energy_zero,
    shift_axis_zero_by_index,
)
from bandscope.processing.momentum_calibration import (
    calibrate_axes_uniform_by_index,
    calibrate_momentum_axes,
    set_momentum_zero,
    shift_axes_zero_by_index,
)

PLUGIN_ID = "builtin.calibration"
PLUGIN_VERSION = "2.0.0"

ROLES = ("X", "Y", "E")


def _axis_role(axis: Any, index: int) -> str:
    role = str(getattr(axis, "role", "") or "").strip().upper()
    if role in ROLES:
        return role
    return ROLES[index % 3]


def _monotonic(values: np.ndarray) -> bool:
    if values.size <= 1:
        return True
    if not np.all(np.isfinite(values)):
        return False
    steps = np.diff(values)
    return bool(np.all(steps >= 0.0) or np.all(steps <= 0.0))


def _uniform(values: np.ndarray) -> bool:
    if values.size <= 2:
        return True
    if not np.all(np.isfinite(values)):
        return False
    steps = np.diff(values)
    return bool(np.allclose(steps, steps[0], rtol=1e-9, atol=0.0))


def _make_axis(
    role: str,
    values: Any,
    *,
    label: str,
    unit: str,
    flipped: bool = False,
) -> AxisSpec:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    return AxisSpec(
        role=role,
        label=str(label or role),
        unit=str(unit or ""),
        values=arr,
        is_monotonic=_monotonic(arr),
        is_uniform=_uniform(arr),
        is_flipped_display=bool(flipped),
    )


class SnapshotCalibrationData:
    """把契约 DataSnapshot（array + axes）适配成定标对话框/计算所需的只读视图。

    保留旧 AnalyzerCore 的坐标换算口径（logical_to_physical /
    physical_to_logical，含反向轴与越界夹持/外推），不依赖任何宿主私有对象。
    """

    def __init__(self, snapshot: DataSnapshot) -> None:
        if not isinstance(snapshot, DataSnapshot):
            raise ValueError("定标需要 DataSnapshot（array 与 axes）。")
        self.snapshot = snapshot
        array = np.asarray(snapshot.array)
        if array.ndim == 3:
            self.raw_data = np.ascontiguousarray(array[..., np.newaxis])
            self._has_scan = False
        elif array.ndim == 4 and all(int(size) >= 1 for size in array.shape):
            self.raw_data = np.ascontiguousarray(array)
            self._has_scan = True
        else:
            raise ValueError("两点定标需要非空的 3 维或 canonical [X, Y, E, T] 数据体。")
        axes = tuple(getattr(snapshot, "axes", ()) or ())
        if len(axes) < 3:
            raise ValueError("定标快照缺少 X/Y/E 三条空间轴。")
        self._axes = {}
        coords: Dict[str, np.ndarray] = {}
        coord_units: Dict[str, Optional[str]] = {}
        for index, role in enumerate(ROLES):
            axis = axes[index]
            values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
            if values.size != int(self.raw_data.shape[index]) or not np.isfinite(values).all():
                raise ValueError(f"{role} 坐标与数据维度不匹配或包含非有限值。")
            self._axes[role] = axis
            coords[role] = values
            coord_units[role] = str(getattr(axis, "unit", "") or "") or None
        scan = getattr(snapshot, "scan", None)
        if scan is not None and getattr(scan, "values", None) is not None:
            scan_values = np.asarray(scan.values, dtype=np.float64).reshape(-1)
        else:
            scan_values = np.arange(int(self.raw_data.shape[3]), dtype=np.float64)
        if scan_values.size != int(self.raw_data.shape[3]):
            scan_values = np.arange(int(self.raw_data.shape[3]), dtype=np.float64)
        coords["delay"] = scan_values
        coord_units["delay"] = str(getattr(scan, "unit", "") or "") or None
        self.coords = coords
        self.coord_units = coord_units
        self.coord_sources = {"X": "file", "Y": "file", "E": "file", "delay": "file"}
        self.scan_name = str(getattr(scan, "label", "") or "扫描帧")
        self.scan_unit = None if not getattr(scan, "unit", "") else str(scan.unit)
        self.scan_kind = str(getattr(scan, "scan_type", "") or "unknown")
        self.has_time_axis = bool(self._has_scan)
        self.axis_assignment = None

    @property
    def has_scan(self) -> bool:
        return bool(self._has_scan)

    def _axis_values(self, axis_ref: Any) -> np.ndarray:
        key = str(axis_ref)
        if key in ("X", "Y", "E", "delay"):
            return np.asarray(self.coords[key], dtype=np.float64).reshape(-1)
        if isinstance(axis_ref, int):
            return np.asarray(self.coords.get(ROLES[axis_ref % 3], []), dtype=np.float64)
        return np.asarray(self.coords.get(key, []), dtype=np.float64)

    def logical_to_physical(self, axis_ref: Any, logical_value: float, *, clamp: bool = True) -> float:
        coords = self._axis_values(axis_ref)
        if coords.size == 0:
            return float(logical_value)
        if coords.size == 1:
            return float(coords[0])
        logical_axis = np.arange(coords.size, dtype=np.float64)
        return float(interpolate_axis(logical_value, logical_axis, coords, extrapolate=not clamp))

    def physical_to_logical(self, axis_ref: Any, physical_value: float, *, clamp: bool = True) -> float:
        coords = self._axis_values(axis_ref)
        if coords.size <= 1:
            return 0.0
        physical = float(physical_value)
        logical_axis = np.arange(coords.size, dtype=np.float64)
        diffs = np.diff(coords)
        if np.all(diffs >= 0):
            x_axis, y_axis = coords, logical_axis
        elif np.all(diffs <= 0):
            x_axis, y_axis = coords[::-1], logical_axis[::-1]
        else:
            nearest = int(np.argmin(np.abs(coords - physical)))
            return float(nearest)
        return float(interpolate_axis(physical, x_axis, y_axis, extrapolate=not clamp))


def prepare_snapshot(snapshot: Any) -> SnapshotCalibrationData:
    if isinstance(snapshot, SnapshotCalibrationData):
        return snapshot
    return SnapshotCalibrationData(snapshot)


def _axis_for_volume(data: SnapshotCalibrationData, role: str, values: Any, unit: Optional[str] = None, *, preserve_unit: bool = False) -> AxisSpec:
    base = data._axes.get(role)
    label = str(getattr(base, "label", "") or {"X": "Kx", "Y": "Ky", "E": "E"}.get(role, role))
    old_unit = str(getattr(base, "unit", "") or "")
    new_unit = old_unit if preserve_unit or unit is None else str(unit)
    return _make_axis(
        role,
        values,
        label=label,
        unit=new_unit,
        flipped=bool(getattr(base, "is_flipped_display", False)),
    )


def _scan_spec(data: SnapshotCalibrationData) -> Optional[ScanAxisSpec]:
    if not data.has_scan:
        return None
    scan = getattr(data.snapshot, "scan", None)
    if isinstance(scan, ScanAxisSpec):
        return scan
    values = np.asarray(data.coords["delay"], dtype=np.float64).reshape(-1)
    return ScanAxisSpec(
        scan_type=str(data.scan_kind or "unknown"),
        label=str(data.scan_name or "扫描帧"),
        unit=str(data.scan_unit or ""),
        values=values,
        is_monotonic=_monotonic(values),
        frame_count=int(values.size),
    )


def _assemble_volume(data: SnapshotCalibrationData, axes: Tuple[AxisSpec, AxisSpec, AxisSpec], title: str):
    array = np.asarray(data.snapshot.array, dtype=np.float32)
    if array.ndim == 4:
        scan = _scan_spec(data)
        return Volume4D(array=array, axes=axes, scan=scan, name=str(title or ""))
    return Volume3D(array=array, axes=axes, name=str(title or ""))


def momentum_result(
    snapshot: Any,
    point_a: Any,
    point_b: Any,
    target_distance: float,
    *,
    unit: str = "",
    zero_point: Any = None,
    title: str = "",
) -> Tuple[NumericVolumeResult, Dict[str, Any]]:
    data = prepare_snapshot(snapshot)
    calibration = calibrate_momentum_axes(
        data.coords["X"],
        data.coords["Y"],
        point_a,
        point_b,
        target_distance,
        unit=unit,
        zero_point=zero_point,
    )
    new_unit = calibration.unit or ""
    x_axis = _axis_for_volume(data, "X", calibration.x, new_unit)
    y_axis = _axis_for_volume(data, "Y", calibration.y, new_unit)
    e_axis = _axis_for_volume(data, "E", data.coords["E"], preserve_unit=True)
    volume = _assemble_volume(data, (x_axis, y_axis, e_axis), title)
    provenance = {
        "plugin_id": PLUGIN_ID,
        "plugin_version": PLUGIN_VERSION,
        "calibration": "momentum",
        "source_id": str(getattr(getattr(data, "snapshot", None), "source_id", "") or ""),
        "point_a": [float(v) for v in calibration.point_a],
        "point_b": [float(v) for v in calibration.point_b],
        "zero_point": None if calibration.zero_point is None else [float(v) for v in calibration.zero_point],
        "target_distance": float(calibration.target_distance),
        "source_distance": float(calibration.source_distance),
        "scale": float(calibration.scale),
        "unit": str(new_unit),
    }
    result = NumericVolumeResult(
        volume=volume,
        title=str(title or "momentum_calibrated"),
        provenance=provenance,
    )
    meta = dict(provenance, kind="momentum")
    return result, meta


def momentum_zero_result(
    snapshot: Any,
    zero_point: Any,
    *,
    title: str = "",
) -> Tuple[NumericVolumeResult, Dict[str, Any]]:
    data = prepare_snapshot(snapshot)
    x, y = set_momentum_zero(data.coords["X"], data.coords["Y"], zero_point)
    x_axis = _axis_for_volume(data, "X", x, preserve_unit=True)
    y_axis = _axis_for_volume(data, "Y", y, preserve_unit=True)
    e_axis = _axis_for_volume(data, "E", data.coords["E"], preserve_unit=True)
    volume = _assemble_volume(data, (x_axis, y_axis, e_axis), title)
    provenance = {
        "plugin_id": PLUGIN_ID,
        "plugin_version": PLUGIN_VERSION,
        "calibration": "momentum_zero",
        "source_id": str(getattr(getattr(data, "snapshot", None), "source_id", "") or ""),
        "zero_point": [float(v) for v in zero_point],
    }
    result = NumericVolumeResult(
        volume=volume,
        title=str(title or "momentum_zero_calibrated"),
        provenance=provenance,
    )
    meta = dict(provenance, kind="momentum_zero")
    return result, meta


def energy_result(
    snapshot: Any,
    reference_index: float,
    second_index: float,
    target_spacing: float,
    *,
    unit: str = "",
    zero_index: Any = None,
    title: str = "",
) -> Tuple[NumericVolumeResult, Dict[str, Any]]:
    data = prepare_snapshot(snapshot)
    calibration = calibrate_energy_axis(
        data.coords["E"],
        reference_index,
        second_index,
        target_spacing,
        unit=unit,
        zero_index=zero_index,
    )
    new_unit = calibration.unit or ""
    x_axis = _axis_for_volume(data, "X", data.coords["X"], preserve_unit=True)
    y_axis = _axis_for_volume(data, "Y", data.coords["Y"], preserve_unit=True)
    e_axis = _axis_for_volume(data, "E", calibration.energy, new_unit)
    volume = _assemble_volume(data, (x_axis, y_axis, e_axis), title)
    provenance = {
        "plugin_id": PLUGIN_ID,
        "plugin_version": PLUGIN_VERSION,
        "calibration": "energy",
        "source_id": str(getattr(getattr(data, "snapshot", None), "source_id", "") or ""),
        "reference_index": float(calibration.reference_index),
        "second_index": float(calibration.second_index),
        "zero_index": None if calibration.zero_index is None else float(calibration.zero_index),
        "target_spacing": float(calibration.target_spacing),
        "source_spacing": float(calibration.source_spacing),
        "scale": float(calibration.scale),
        "unit": str(new_unit),
    }
    result = NumericVolumeResult(
        volume=volume,
        title=str(title or "energy_calibrated"),
        provenance=provenance,
    )
    meta = dict(provenance, kind="energy")
    return result, meta


def energy_zero_result(
    snapshot: Any,
    zero_index: float,
    *,
    title: str = "",
) -> Tuple[NumericVolumeResult, Dict[str, Any]]:
    data = prepare_snapshot(snapshot)
    energy = set_energy_zero(data.coords["E"], zero_index)
    x_axis = _axis_for_volume(data, "X", data.coords["X"], preserve_unit=True)
    y_axis = _axis_for_volume(data, "Y", data.coords["Y"], preserve_unit=True)
    e_axis = _axis_for_volume(data, "E", energy, preserve_unit=True)
    volume = _assemble_volume(data, (x_axis, y_axis, e_axis), title)
    provenance = {
        "plugin_id": PLUGIN_ID,
        "plugin_version": PLUGIN_VERSION,
        "calibration": "energy_zero",
        "source_id": str(getattr(getattr(data, "snapshot", None), "source_id", "") or ""),
        "zero_index": float(zero_index),
    }
    result = NumericVolumeResult(
        volume=volume,
        title=str(title or "energy_zero_calibrated"),
        provenance=provenance,
    )
    meta = dict(provenance, kind="energy_zero")
    return result, meta


def _scan_key_for(data: SnapshotCalibrationData) -> str:
    kind = str(data.scan_kind or "").lower()
    if kind == "time":
        return "time"
    if kind == "angle":
        return "angle"
    if kind == "temperature":
        return "temperature"
    return "scan"


def build_calibrated_payload(snapshot: Any) -> Dict[str, Any]:
    """按既有 calibrated_source 载荷字段构造 NPZ/MAT 字典（含 2.0 回读字段）。"""
    if isinstance(snapshot, SnapshotCalibrationData):
        data = snapshot
        raw_snapshot = snapshot.snapshot
    else:
        data = SnapshotCalibrationData(snapshot)
        raw_snapshot = snapshot
    array = np.asarray(getattr(raw_snapshot, "array", data.raw_data))
    if array.ndim not in (3, 4):
        raise ValueError("定标导出需要三维或四维完整数据体。")
    has_scan = array.ndim == 4
    scan_key = _scan_key_for(data) if has_scan else ""
    axis_order = ["X", "Y", "E"] + (["T"] if has_scan else [])
    axis_keys = ["kx", "ky", "E", scan_key]
    payload: Dict[str, Any] = {
        "sample": np.asarray(array, dtype=np.float32),
        "axis_order": np.asarray(axis_order),
        "axis_mapping_version": np.asarray([AXIS_MAPPING_VERSION]),
        "axis_coordinate_keys": np.asarray(axis_keys),
        "kx": np.asarray(data.coords["X"], dtype=np.float64).reshape(-1),
        "ky": np.asarray(data.coords["Y"], dtype=np.float64).reshape(-1),
        "E": np.asarray(data.coords["E"], dtype=np.float64).reshape(-1),
    }
    labels = []
    for role in ROLES:
        axis = data._axes.get(role)
        labels.append(str(getattr(axis, "label", "") or role))
    if has_scan:
        payload[scan_key] = np.asarray(data.coords["delay"], dtype=np.float64).reshape(-1)
        scan = getattr(raw_snapshot, "scan", None)
        scan_type = str(getattr(scan, "scan_type", "") or data.scan_kind or "custom")
        scan_name = str(getattr(scan, "label", "") or data.scan_name or scan_key)
        payload["scan_type"] = np.asarray([str(data.scan_kind or scan_type or "custom")])
        payload["scan_name"] = np.asarray([scan_name])
        if data.scan_unit:
            payload["scan_unit"] = np.asarray([str(data.scan_unit)])
        labels.append(scan_name)
    payload["axis_labels"] = np.asarray(labels)
    for role, key in (("X", "kx"), ("Y", "ky"), ("E", "E")):
        unit = data.coord_units.get(role)
        if unit:
            payload[f"{key}_unit"] = np.asarray([str(unit)])
    return payload


def save_calibrated_payload(path: str, snapshot: Any) -> Dict[str, Any]:
    from pathlib import Path

    target = Path(str(path))
    suffix = target.suffix.lower()
    if suffix not in {".npz", ".mat"}:
        raise ValueError("定标数据体仅支持保存为 .npz 或 .mat 文件。")
    payload = build_calibrated_payload(snapshot)
    if suffix == ".npz":
        with target.open("wb") as stream:
            np.savez(stream, **payload)
    else:
        from scipy.io import savemat

        savemat(str(target), payload)
    return {"ok": True, "path": str(target), "format": suffix[1:]}


def slice_spacing_three_point(
    h_values: Any,
    v_values: Any,
    point_a: Any,
    point_b: Any,
    target_distance: float,
    *,
    unit: str = "",
    h_role: str = "X",
    v_role: str = "Y",
    zero_point: Any = None,
) -> Tuple[Dict[str, np.ndarray], Dict[str, Optional[str]], Dict[str, Any]]:
    """Compute equal-step uniform coordinates for two slice axes without jumping zero."""
    result = calibrate_axes_uniform_by_index(
        h_values,
        v_values,
        point_a,
        point_b,
        target_distance,
        unit=str(unit or ""),
        zero_point=zero_point,
    )
    hr = str(h_role or "X").upper()
    vr = str(v_role or "Y").upper()
    new_unit = str(result.unit or "") or None
    coords = {hr: np.asarray(result.x, dtype=np.float64), vr: np.asarray(result.y, dtype=np.float64)}
    units = {hr: new_unit, vr: new_unit}
    meta = {
        "kind": "slice_spacing",
        "mode": "three_point",
        "roles": [hr, vr],
        "point_a": [float(v) for v in result.point_a],
        "point_b": [float(v) for v in result.point_b],
        "zero_point": None if result.zero_point is None else [float(v) for v in result.zero_point],
        "grid_distance": float(result.source_distance),
        "target_distance": float(result.target_distance),
        "step": float(result.scale),
        "unit": str(result.unit or ""),
    }
    return coords, units, meta


def slice_zero_three_point(
    h_values: Any,
    v_values: Any,
    zero_point: Any,
    *,
    h_role: str = "X",
    v_role: str = "Y",
    h_unit: str = "",
    v_unit: str = "",
) -> Tuple[Dict[str, np.ndarray], Dict[str, Optional[str]], Dict[str, Any]]:
    """Translate two slice axes so ``zero_point`` becomes (0, 0), keeping step and units."""
    x_shifted, y_shifted = shift_axes_zero_by_index(h_values, v_values, zero_point)
    hr = str(h_role or "X").upper()
    vr = str(v_role or "Y").upper()
    coords = {hr: np.asarray(x_shifted, dtype=np.float64), vr: np.asarray(y_shifted, dtype=np.float64)}
    units = {hr: str(h_unit or "") or None, vr: str(v_unit or "") or None}
    meta = {
        "kind": "slice_zero",
        "mode": "three_point",
        "roles": [hr, vr],
        "zero_point": [float(zero_point[0]), float(zero_point[1])],
    }
    return coords, units, meta


def slice_spacing_single_axis(
    values: Any,
    first_index: float,
    second_index: float,
    target_spacing: float,
    *,
    unit: str = "",
    role: str = "E",
    zero_index: Optional[float] = None,
) -> Tuple[Dict[str, np.ndarray], Dict[str, Optional[str]], Dict[str, Any]]:
    """Compute uniform coordinates for one selected slice axis without jumping zero."""
    result = calibrate_axis_by_index(
        values,
        first_index,
        second_index,
        target_spacing,
        unit=str(unit or ""),
        zero_index=zero_index,
    )
    r = str(role or "E").upper()
    new_unit = str(result.unit or "") or None
    coords = {r: np.asarray(result.energy, dtype=np.float64)}
    units = {r: new_unit}
    meta = {
        "kind": "slice_spacing",
        "mode": "three_line",
        "roles": [r],
        "first_index": float(result.reference_index),
        "second_index": float(result.second_index),
        "zero_index": None if result.zero_index is None else float(result.zero_index),
        "grid_gap": float(result.source_spacing),
        "target_spacing": float(result.target_spacing),
        "step": float(result.scale),
        "unit": str(result.unit or ""),
    }
    return coords, units, meta


def slice_zero_single_axis(
    values: Any,
    zero_index: float,
    *,
    role: str = "E",
    unit: str = "",
) -> Tuple[Dict[str, np.ndarray], Dict[str, Optional[str]], Dict[str, Any]]:
    """Translate one selected slice axis so ``zero_index`` becomes zero."""
    shifted = shift_axis_zero_by_index(values, zero_index)
    r = str(role or "E").upper()
    coords = {r: np.asarray(shifted, dtype=np.float64)}
    units = {r: str(unit or "") or None}
    meta = {
        "kind": "slice_zero",
        "mode": "three_line",
        "roles": [r],
        "zero_index": float(zero_index),
    }
    return coords, units, meta


__all__ = [
    "PLUGIN_ID",
    "SnapshotCalibrationData",
    "build_calibrated_payload",
    "energy_result",
    "energy_zero_result",
    "momentum_result",
    "momentum_zero_result",
    "prepare_snapshot",
    "save_calibrated_payload",
    "slice_spacing_single_axis",
    "slice_spacing_three_point",
    "slice_zero_single_axis",
    "slice_zero_three_point",
]
