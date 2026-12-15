"""Derived-volume validation, atomic NPZ persistence and read-back verification.

A derived volume result only becomes a new independent source after it passes
three barriers: declaration and arrays must agree (rank, shape, strictly
monotonic coordinates, unit types), the temporary NPZ just written must read back
through the real loader with identical values/coordinates/units, and the file must
be committed under a fresh name without ever overwriting an existing one.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.builtin.data.loader import load_npz_core
from bandscope.builtin.data.model import DataError
from bandscope.contracts.data import (
    AxisSpec,
    NumericVolumeResult,
    ScanAxisSpec,
    Volume3D,
    Volume4D,
)
from bandscope.core.axis_assignment import ROLES, SCAN_CUSTOM, scalar_text
from bandscope.core.axis_mapping import AXIS_MAPPING_VERSION

VOLUME_ROLES = {
    "volume_3d": ("X", "Y", "E"),
    "volume_4d": ("X", "Y", "E", "T"),
}
COORD_KEYS = {"X": "kx", "Y": "ky", "E": "E", "T": "scan"}
CANONICAL_ORDER = ("X", "Y", "E", "T")
_RESERVED_WINDOWS_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


@dataclass(frozen=True)
class NormalizedAxis:
    role: str
    values: np.ndarray
    unit: str
    label: str


@dataclass(frozen=True)
class NormalizedVolume:
    kind: str
    data: np.ndarray
    axes: Tuple[NormalizedAxis, ...]
    title: str
    provenance: Mapping[str, Any]
    name: str
    label: str
    unit: str


def _text(value) -> np.ndarray:
    return np.asarray([str(value)])


def _coordinate_array(values, role: str, code: str = "output_validation_failed") -> np.ndarray:
    if values is None:
        raise DataError(code, f"轴 {role} 缺少坐标值。")
    try:
        array = np.array(values, dtype=np.float64, copy=True).reshape(-1)
    except (TypeError, ValueError) as exc:
        raise DataError(code, f"轴 {role} 的坐标不是数值数组：{exc}") from exc
    if array.size == 0:
        raise DataError(code, f"轴 {role} 的坐标为空。")
    if not np.isfinite(array).all():
        raise DataError(code, f"轴 {role} 的坐标包含非有限值。")
    if array.size > 1:
        steps = np.diff(array)
        if not (np.all(steps > 0) or np.all(steps < 0)):
            raise DataError(code, f"轴 {role} 的坐标必须严格单调。")
    return array


def _entry_from_item(item: Any, code: str) -> NormalizedAxis:
    if isinstance(item, AxisSpec):
        return NormalizedAxis(
            role=str(item.role),
            values=_coordinate_array(item.values, str(item.role), code),
            unit=str(item.unit or ""),
            label=str(item.label or ""),
        )
    if isinstance(item, Mapping):
        role = str(item.get("role") or "")
        unit = item.get("unit", "")
        label = item.get("label", "")
        if not isinstance(unit, str) or not isinstance(label, str):
            raise DataError(code, f"轴 {role or '?'} 的单位或标签类型无效。")
        return NormalizedAxis(
            role=role,
            values=_coordinate_array(item.get("values"), role or "?", code),
            unit=unit,
            label=label,
        )
    raise DataError(code, f"不支持的轴描述：{type(item).__name__}")


def _scan_entry(scan: Any, code: str) -> NormalizedAxis:
    if isinstance(scan, ScanAxisSpec):
        return NormalizedAxis(
            role="T",
            values=_coordinate_array(scan.values, "T", code),
            unit=str(scan.unit or ""),
            label=str(scan.label or ""),
        )
    if isinstance(scan, Mapping):
        unit = scan.get("unit", "")
        label = scan.get("label", scan.get("name", ""))
        if not isinstance(unit, str) or not isinstance(label, str):
            raise DataError(code, "扫描轴的单位或标签类型无效。")
        return NormalizedAxis(
            role="T",
            values=_coordinate_array(scan.get("values"), "T", code),
            unit=unit,
            label=label,
        )
    raise DataError(code, f"不支持的扫描轴描述：{type(scan).__name__}")


def _normalize_mapping(volume: Mapping[str, Any], result: NumericVolumeResult, code: str) -> NormalizedVolume:
    data = volume.get("data")
    if data is None and isinstance(volume.get("arrays"), Mapping):
        data = volume["arrays"].get("data")
    if data is None:
        data = volume.get("array")
    if data is None:
        raise DataError(code, "派生体缺少数据数组。")
    axes_raw = volume.get("axes")
    if not isinstance(axes_raw, (list, tuple)) or not axes_raw:
        raise DataError(code, "派生体缺少轴描述列表。")
    entries = [_entry_from_item(item, code) for item in axes_raw]
    scan = volume.get("scan")
    if scan is not None and not any(entry.role == "T" for entry in entries):
        entries.append(_scan_entry(scan, code))
    kind = volume.get("kind")
    name = volume.get("name", "")
    label = volume.get("label", "")
    unit = volume.get("unit", "")
    for field, value in (("name", name), ("label", label), ("unit", unit)):
        if not isinstance(value, str):
            raise DataError(code, f"派生体字段 {field} 必须是字符串。")
    declared = str(kind) if kind else ("volume_4d" if len(entries) == 4 else "volume_3d")
    return _assemble(declared, data, entries, result, name=name, label=label, unit=unit, code=code)


def _assemble(
    declared_kind: str,
    data: Any,
    entries: Sequence[NormalizedAxis],
    result: NumericVolumeResult,
    *,
    name: str,
    label: str,
    unit: str,
    code: str,
) -> NormalizedVolume:
    roles = [entry.role for entry in entries]
    if len(roles) == 3 and set(roles) == {"X", "Y", "E"}:
        kind = "volume_3d"
    elif len(roles) == 4 and set(roles) == {"X", "Y", "E", "T"}:
        kind = "volume_4d"
    else:
        raise DataError(code, f"派生体轴角色无效：{roles}")
    if declared_kind and str(declared_kind) != kind:
        raise DataError(code, f"派生体声明的类型 {declared_kind} 与轴角色 {roles} 不一致。")
    try:
        array = np.array(data, dtype=np.float32, copy=True, order="C")
    except (TypeError, ValueError) as exc:
        raise DataError(code, f"派生体数据无法转换为 float32：{exc}") from exc
    if array.ndim != len(roles):
        raise DataError(code, f"派生体数组维度 {array.ndim} 与轴数量 {len(roles)} 不一致。")
    for index, entry in enumerate(entries):
        if int(entry.values.size) != int(array.shape[index]):
            raise DataError(
                code,
                f"轴 {entry.role} 的坐标长度 {entry.values.size} 与数据形状 {array.shape[index]} 不一致。",
            )
    order = [roles.index(role) for role in VOLUME_ROLES[kind]]
    if order != list(range(len(order))):
        array = np.ascontiguousarray(np.transpose(array, order), dtype=np.float32)
    ordered_entries = tuple(
        next(entry for entry in entries if entry.role == role)
        for role in VOLUME_ROLES[kind]
    )
    title = str(result.title or "") if isinstance(getattr(result, "title", ""), str) else str(result.title or "")
    provenance = getattr(result, "provenance", None)
    if provenance is None:
        provenance = {}
    if not isinstance(provenance, Mapping):
        raise DataError(code, "派生体 provenance 必须是映射。")
    return NormalizedVolume(
        kind=kind,
        data=array,
        axes=ordered_entries,
        title=title,
        provenance=dict(provenance),
        name=str(name or ""),
        label=str(label or ""),
        unit=str(unit or ""),
    )


def normalize_volume_result(result: Any) -> NormalizedVolume:
    if not isinstance(result, NumericVolumeResult):
        raise DataError("invalid_params", "register_derived_volume 需要 NumericVolumeResult。")
    code = "output_validation_failed"
    volume = result.volume
    if isinstance(volume, Volume3D):
        entries = [_entry_from_item(item, code) for item in volume.axes]
        return _assemble(
            "volume_3d",
            volume.array,
            entries,
            result,
            name=str(volume.name or ""),
            label="",
            unit="",
            code=code,
        )
    if isinstance(volume, Volume4D):
        entries = [_entry_from_item(item, code) for item in volume.axes]
        entries.append(_scan_entry(volume.scan, code))
        return _assemble(
            "volume_4d",
            volume.array,
            entries,
            result,
            name=str(volume.name or ""),
            label="",
            unit="",
            code=code,
        )
    if isinstance(volume, Mapping):
        return _normalize_mapping(volume, result, code)
    raise DataError("invalid_params", "NumericVolumeResult.volume 必须是 Volume3D/Volume4D 或映射描述。")


def _provenance_text(provenance: Mapping[str, Any]) -> str:
    try:
        return json.dumps(dict(provenance), ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return "{}"


def _scan_points_text(provenance: Mapping[str, Any]) -> str:
    points = provenance.get("scan_points", [])
    if not isinstance(points, (list, tuple)):
        return "[]"
    values: List[float] = []
    for item in points:
        if isinstance(item, bool) or not isinstance(item, (int, float, np.integer, np.floating)):
            return "[]"
        number = float(item)
        if not math.isfinite(number):
            return "[]"
        values.append(number)
    return json.dumps(values)


def build_payload(
    volume: NormalizedVolume,
    created_at: str,
    *,
    plugin_id: str = "builtin.data",
    plugin_version: str = "2.0.0",
) -> Dict[str, Any]:
    data = np.ascontiguousarray(volume.data, dtype=np.float32)
    payload: Dict[str, Any] = {"sample": data}
    labels = {axis.role: axis.label for axis in volume.axes}
    roles = [axis.role for axis in volume.axes]
    for axis in volume.axes:
        key = COORD_KEYS[axis.role]
        payload[key] = np.asarray(axis.values, dtype=np.float64).reshape(-1)
        payload[key + "_unit"] = _text(axis.unit)
    if "T" in roles:
        payload["scan_type"] = _text(SCAN_CUSTOM)
        payload["scan_name"] = _text(labels.get("T") or "扫描轴")
    payload["axis_order"] = np.asarray(roles)
    payload["axis_coordinate_keys"] = np.asarray([COORD_KEYS[role] for role in CANONICAL_ORDER])
    payload["axis_labels"] = np.asarray([labels.get(role, "") for role in CANONICAL_ORDER])
    payload["axis_mapping_version"] = _text(AXIS_MAPPING_VERSION)
    provenance = _provenance_text(volume.provenance)
    meta = {
        "volume_kind": volume.kind,
        "volume_name": volume.title or volume.name,
        "quantity": volume.label,
        "quantity_unit": volume.unit,
        "plugin_id": str(volume.provenance.get("plugin_id") or plugin_id),
        "plugin_version": str(volume.provenance.get("plugin_version") or plugin_version),
        "analysis_title": volume.title,
        "analysis_params": provenance,
        "origin_source_id": str(volume.provenance.get("source_id") or ""),
        "scan_points": _scan_points_text(volume.provenance),
        "created_at": created_at,
    }
    for key, value in meta.items():
        payload[key] = _text(value)
    payload["derived_provenance"] = _text(provenance)
    valid_points = np.isfinite(data)
    if not valid_points.all():
        payload["valid_mask"] = valid_points.reshape(-1).astype(np.uint8)
        payload["valid_mask_shape"] = np.asarray(data.shape, dtype=np.int64)
    return payload


def _verify_written(path: Path, volume: NormalizedVolume) -> None:
    """Re-open the temporary file through the real loader and compare every axis."""
    try:
        core = load_npz_core(path)
    except DataError as exc:
        raise DataError("output_validation_failed", f"派生的 NPZ 无法回读：{exc.message}") from exc
    has_scan = volume.kind == "volume_4d"
    if core.has_scan_axis != has_scan:
        raise DataError("output_validation_failed", "回读的 NPZ 扫描轴语义与派生体不一致。")
    expected = volume.data if has_scan else volume.data[..., np.newaxis]
    if tuple(core.raw_data.shape) != tuple(expected.shape):
        raise DataError("output_validation_failed", "回读的 NPZ 形状与派生体不一致。")
    if not np.array_equal(core.raw_data, expected, equal_nan=True):
        raise DataError("output_validation_failed", "回读的 NPZ 数值与派生体不一致。")
    for axis in volume.axes:
        key = "delay" if axis.role == "T" else axis.role
        coordinates = np.asarray(core.coords.get(key), dtype=np.float64).reshape(-1)
        if not np.array_equal(coordinates, axis.values):
            raise DataError("output_validation_failed", f"回读的 NPZ 轴 {axis.role} 坐标不一致。")
        unit = str(core.coord_units.get(key) or "")
        if unit != axis.unit:
            raise DataError(
                "output_validation_failed",
                f"回读的 NPZ 轴 {axis.role} 单位不一致（期望 {axis.unit!r}，实际 {unit!r}）。",
            )


def _discard(path) -> None:
    if path is None:
        return
    try:
        os.unlink(str(path))
    except OSError:
        pass


def _safe_stem(title: str) -> str:
    text = str(title or "").strip()
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", text)
    text = text.strip(" .")
    if text.lower().endswith(".npz"):
        text = text[:-4]
    text = text[:80].strip(" .")
    if not text:
        text = "derived_volume"
    if text.upper() in _RESERVED_WINDOWS_NAMES:
        text = "derived_" + text
    return text


def _copy_exclusive(temporary: Path, target: Path) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    try:
        handle = os.open(str(target), flags)
    except FileExistsError:
        raise
    except OSError as exc:
        raise DataError("output_validation_failed", f"无法创建派生体文件：{exc}") from exc
    try:
        with os.fdopen(handle, "wb") as output, open(str(temporary), "rb") as source:
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
    except OSError as exc:
        _discard(target)
        raise DataError("output_validation_failed", f"写入派生体文件失败：{exc}") from exc


def _commit_exclusive(temporary: Path, target: Path) -> None:
    """Publish the temporary file under the target name, never overwriting."""
    try:
        os.link(str(temporary), str(target))
        return
    except FileExistsError:
        raise
    except OSError:
        _copy_exclusive(temporary, target)


def _commit_with_unique_name(temporary: Path, folder: Path, base: str) -> Optional[Path]:
    for index in range(1, 1000):
        name = f"{base}.npz" if index == 1 else f"{base}-{index}.npz"
        target = folder / name
        if target.exists():
            continue
        try:
            _commit_exclusive(temporary, target)
            return target
        except FileExistsError:
            continue
    return None


def write_derived_volume(
    volume: NormalizedVolume,
    derived_root: Path,
    *,
    plugin_id: str = "builtin.data",
    plugin_version: str = "2.0.0",
) -> Path:
    folder = Path(derived_root)
    try:
        if folder.exists() and not folder.is_dir():
            raise DataError("output_validation_failed", f"派生体保存目录不是文件夹：{folder}")
        folder.mkdir(parents=True, exist_ok=True)
    except DataError:
        raise
    except OSError as exc:
        raise DataError("output_validation_failed", f"无法创建派生体保存目录：{exc}") from exc
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    payload = build_payload(volume, created_at, plugin_id=plugin_id, plugin_version=plugin_version)
    temporary: Optional[Path] = None
    try:
        try:
            handle, temporary_name = tempfile.mkstemp(
                prefix=".bandscope-volume-", suffix=".npz", dir=str(folder)
            )
            os.close(handle)
            temporary = Path(temporary_name)
        except OSError as exc:
            raise DataError("output_validation_failed", f"无法创建派生体临时文件：{exc}") from exc
        try:
            with open(temporary, "wb") as stream:
                np.savez(stream, **payload)
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as exc:
            raise DataError("output_validation_failed", f"写入派生体文件失败：{exc}") from exc
        _verify_written(temporary, volume)
        base = _safe_stem(volume.title or volume.name or "derived_volume")
        committed = _commit_with_unique_name(temporary, folder, base)
        if committed is None:
            raise DataError("output_validation_failed", "无法为派生体分配不覆盖的 NPZ 文件名。")
        return committed
    finally:
        _discard(temporary)
