# -*- coding: utf-8 -*-
"""能谱分析页型的上下文计算：从紧贴契约的快照/页面参数计算曲线与二维图。"""
from __future__ import annotations

import copy
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.data import DataKind, DataSnapshot
from bandscope.core.crop_model import selections_union_mask
from bandscope.processing.edc_operation import normalize_selection_inputs
from bandscope.processing.scientific_analysis import snapshot_in_axis_order

from . import common
from .common import (
    AXIS_INDEX_BY_KEY,
    DEFAULT_LABELS,
    KIND_AXIS_KEYS,
    PAGE_KIND_CURVE_COMPARISON,
    PAGE_KIND_EDC,
    PAGE_KIND_ENERGY_DOS,
    PAGE_KIND_GENERIC_CURVES,
    PAGE_KIND_GENERIC_CURVE,
    PAGE_KIND_GENERIC_MAP2D,
    PAGE_KIND_LOG_CURVE,
    PAGE_KIND_SECOND_DERIVATIVE,
    PAGE_KIND_SLICE_DOS,
    SPATIAL_KEYS,
    canonical_kind,
    curve_x_matches,
    curves_context,
    map_context,
    normalize_curve_snapshot,
    normalize_curves,
    normalize_map,
    page_params,
)
from .render_support import (
    integrate_metadata,
    replay_crop_regions,
    rotate_volume_xy,
    rotation_valid_mask,
)


def _axis_roles(snapshot: Any) -> Tuple[str, str]:
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    roles = []
    for index, axis in enumerate(axes[:2]):
        role = str(getattr(axis, "role", "") or "").strip().upper()
        if role not in ("X", "Y", "E"):
            role = SPATIAL_KEYS[index % 3]
        roles.append(role)
    while len(roles) < 2:
        roles.append(SPATIAL_KEYS[len(roles)])
    return roles[0], roles[1]


def _finite_sum(values: np.ndarray, axes: Tuple[int, ...]) -> np.ndarray:
    selected = np.asarray(values, dtype=np.float64)
    if selected.size == 0:
        return np.asarray(0.0, dtype=np.float64)
    valid = np.isfinite(selected)
    summed = np.sum(selected, axis=axes, dtype=np.float64, where=valid)
    reduced = tuple(axis for axis in axes)
    if reduced:
        any_valid = np.any(valid, axis=reduced)
        return np.where(any_valid, summed, np.nan)
    return np.asarray(summed, dtype=np.float64)


def coords_from_snapshot(snapshot: Any) -> Dict[str, np.ndarray]:
    coords = common.snapshot_coords(snapshot)
    for role in SPATIAL_KEYS:
        coords.setdefault(role, np.arange(1, dtype=np.float64))
    return coords


def context_from_snapshot(
    snapshot: DataSnapshot,
    params: Mapping[str, Any],
    *,
    apply_page_crop: bool = True,
    skip_rotation: bool = False,
) -> Dict[str, Any]:
    """把数据快照与页面可见参数（旋转/裁剪链/翻转）转换成内部评估上下文。"""
    params = params if isinstance(params, Mapping) else {}
    if snapshot.kind is DataKind.MAP_2D and "array_axis_order" not in (snapshot.metadata or {}):
        # 旧画布快照沿用 image_order/slice 的行列约定。
        from bandscope.rendering.drawing_geometry import display_map

        image = display_map(snapshot)
        array = image.array.T
        mask = None if image.mask is None else image.mask.T
    else:
        array, mask = snapshot_in_axis_order(snapshot)
    if mask is not None:
        array = np.where(mask, array, np.nan)
    coords = coords_from_snapshot(snapshot)
    axis_meta = {
        role: {
            "label": str(getattr(axis, "label", "") or role),
            "unit": str(getattr(axis, "unit", "") or ""),
        }
        for role, axis in common.snapshot_axes_by_role(snapshot).items()
    }
    if snapshot.kind is DataKind.VOLUME_3D and array.ndim == 3:
        rotation = 0.0 if skip_rotation else float(
            params.get("rotation_deg", getattr(snapshot, "rotation_deg", 0.0)) or 0.0
        )
        volume = array
        if abs(rotation) >= 1e-6:
            volume = np.ascontiguousarray(rotate_volume_xy(volume, rotation))
        full_shape = tuple(int(size) for size in volume.shape)
        data_bounds = (0, full_shape[0] - 1, 0, full_shape[1] - 1, 0, full_shape[2] - 1)
        context: Dict[str, Any] = {
            "view": "3d",
            "data": np.asarray(volume, dtype=np.float32),
            "coords": {role: coords[role].copy() for role in SPATIAL_KEYS},
            "full_shape": full_shape,
            "data_bounds": data_bounds,
            "rotation_angle": rotation,
            "e_flip": bool(params.get("e_flipped", getattr(snapshot, "e_flipped", False))),
            "z_rotated": bool(params.get("z_rotated", getattr(snapshot, "z_rotated", False))),
            "crop_empty": not bool(np.any(np.isfinite(volume))) if volume.size else True,
            "axis_meta": axis_meta,
        }
        if abs(rotation) >= 1e-6:
            context["spatial_valid_mask"] = np.broadcast_to(
                rotation_valid_mask(full_shape, rotation), full_shape
            ).copy()
            context["crop_empty"] = not bool(
                np.any(np.isfinite(volume) & context["spatial_valid_mask"])
            ) if volume.size else True
        regions = list(params.get("crop_regions") or []) if apply_page_crop else []
        if regions:
            replayed = replay_crop_regions(context, regions, rotation_angle=rotation)
            if replayed.get("crop_empty"):
                raise ValueError("裁剪范围内没有有效数据。")
            if str(replayed.get("view")) == "3d":
                context = dict(replayed)
                context["data"] = np.asarray(replayed["data"])
            else:
                context = dict(replayed)
                info2d = dict(context.get("slice_info") or {})
                collapsed_axis = int(info2d.get("axis", 2))
                data2d = np.asarray(context["data"])
                # 3D 折叠成 2D 时保持 (x_key, y_key) 为 (nx, ny) 朝向。
                context["view"] = "2d"
                context["data"] = data2d
                context["plot_axes"] = dict(context.get("plot_axes") or {})
                context["plot_logical_bounds"] = dict(
                    context.get("plot_logical_bounds") or {}
                )
                context["slice_info"] = info2d
                context.pop("data_bounds", None)
                context["full_shape"] = tuple(
                    int(coords[role].size) for role in SPATIAL_KEYS
                )
                context["collapsed_axis"] = collapsed_axis
        if context.get("view") == "3d":
            return context
        return context
    if snapshot.kind is DataKind.MAP_2D and array.ndim == 2:
        x_key, y_key = _axis_roles(snapshot)
        data_xy = np.ascontiguousarray(array)
        missing = next(key for key in SPATIAL_KEYS if key not in (x_key, y_key))
        full_shape = tuple(int(coords[role].size) for role in SPATIAL_KEYS)
        context = {
            "view": "2d",
            "data": data_xy,
            "coords": {role: coords[role].copy() for role in SPATIAL_KEYS},
            "full_shape": full_shape,
            "data_bounds": (
                0, full_shape[0] - 1, 0, full_shape[1] - 1, 0, full_shape[2] - 1
            ),
            "plot_axes": {
                "x_key": x_key,
                "y_key": y_key,
                "x_label": DEFAULT_LABELS.get(x_key, x_key),
                "y_label": DEFAULT_LABELS.get(y_key, y_key),
            },
            "plot_logical_bounds": {
                "x_low": 0,
                "x_up": int(data_xy.shape[0]) - 1,
                "y_low": 0,
                "y_up": int(data_xy.shape[1]) - 1,
            },
            "slice_info": {
                "axis": int(AXIS_INDEX_BY_KEY.get(missing, 2)),
                "index": 0,
                "mode": "slice",
            },
            "rotation_angle": float(params.get("rotation_deg", getattr(snapshot, "rotation_deg", 0.0)) or 0.0),
            "e_flip": bool(params.get("e_flipped", getattr(snapshot, "e_flipped", False))),
            "crop_empty": not bool(np.any(np.isfinite(data_xy))) if data_xy.size else True,
            "axis_meta": axis_meta,
        }
        regions = list(params.get("crop_regions") or []) if apply_page_crop else []
        if regions:
            replayed = replay_crop_regions(
                context, regions, rotation_angle=context["rotation_angle"]
            )
            if replayed.get("crop_empty"):
                raise ValueError("裁剪范围内没有有效数据。")
            context = dict(replayed)
        return context
    raise ValueError("能谱分析不支持该数据快照形态。")


def _slice_bounds_for_role(context: Mapping[str, Any], role: str) -> Tuple[int, int]:
    if context.get("view") == "3d":
        bounds = context.get("data_bounds") or ()
        if len(bounds) == 6:
            index = AXIS_INDEX_BY_KEY[role]
            return int(bounds[2 * index]), int(bounds[2 * index + 1])
        return 0, int(np.asarray(context["coords"][role]).size) - 1
    plot_axes = context.get("plot_axes") or {}
    rect = context.get("plot_logical_bounds") or {}
    if role == plot_axes.get("x_key"):
        return int(rect.get("x_low", 0)), int(rect.get("x_up", 0))
    if role == plot_axes.get("y_key"):
        return int(rect.get("y_low", 0)), int(rect.get("y_up", 0))
    return 0, -1


# ---------------------------------------------------------------------------
# EDC / Energy DOS / Slice DOS 曲线计算
# ---------------------------------------------------------------------------


def compute_energy_dos_curve(
    context: Mapping[str, Any],
) -> Tuple[np.ndarray, np.ndarray, str]:
    """从 3D 或含 E 的 2D 上下文计算 Energy-DOS；返回 (energy, intensity, xlabel)。"""
    coords = context["coords"]
    unit = str(((context.get("axis_meta") or {}).get("E") or {}).get("unit") or "").strip()
    xlabel = f"Energy ({unit})" if unit else "Energy"
    view = context.get("view")
    if view == "3d":
        data = np.asarray(context["data"])
        e_low, e_up = _slice_bounds_for_role(context, "E")
        energy = np.asarray(coords["E"], dtype=np.float64)[e_low : e_up + 1]
        intensity = _finite_sum(data, (0, 1))
        return energy, np.asarray(intensity, dtype=np.float64), xlabel
    if view == "2d":
        plot_axes = context.get("plot_axes") or {}
        x_key = str(plot_axes.get("x_key") or "")
        y_key = str(plot_axes.get("y_key") or "")
        data = np.asarray(context["data"])
        if y_key == "E":
            y_low, y_up = _slice_bounds_for_role(context, "E")
            energy = np.asarray(coords["E"], dtype=np.float64)[y_low : y_up + 1]
            intensity = _finite_sum(data, (0,))
            return energy, np.asarray(intensity, dtype=np.float64), xlabel
        if x_key == "E":
            x_low, x_up = _slice_bounds_for_role(context, "E")
            energy = np.asarray(coords["E"], dtype=np.float64)[x_low : x_up + 1]
            intensity = _finite_sum(data, (1,))
            return energy, np.asarray(intensity, dtype=np.float64), xlabel
        raise ValueError("当前二维切面不包含能量轴。")
    raise ValueError("当前页面无法计算 Energy-DOS。")


def _has_erasure(regions: Any) -> bool:
    for region in regions or ():
        if isinstance(region, Mapping):
            if str(region.get("operation") or "crop") == "erase":
                return True
        elif str(getattr(region, "operation", "crop") or "crop") == "erase":
            return True
    return False


def _frame_3d_context(
    frame: np.ndarray,
    coords: Mapping[str, np.ndarray],
    *,
    rotation_angle: float,
    e_flip: bool,
) -> Dict[str, Any]:
    full_shape = tuple(int(size) for size in frame.shape)
    data = np.asarray(frame, dtype=np.float32)
    if abs(rotation_angle) >= 1e-6:
        data = np.ascontiguousarray(rotate_volume_xy(data, rotation_angle))
    context: Dict[str, Any] = {
        "view": "3d",
        "data": data,
        "coords": {role: np.asarray(coords[role], dtype=np.float64).copy() for role in SPATIAL_KEYS},
        "full_shape": full_shape,
        "data_bounds": (
            0, full_shape[0] - 1, 0, full_shape[1] - 1, 0, full_shape[2] - 1
        ),
        "rotation_angle": float(rotation_angle),
        "e_flip": bool(e_flip),
        "crop_empty": not bool(np.any(np.isfinite(data))) if data.size else True,
    }
    if abs(rotation_angle) >= 1e-6:
        context["spatial_valid_mask"] = np.broadcast_to(
            rotation_valid_mask(full_shape, rotation_angle), full_shape
        ).copy()
        context["crop_empty"] = not bool(
            np.any(np.isfinite(data) & context["spatial_valid_mask"])
        ) if data.size else True
    return context


def _selection_boxes(selections: Any) -> list:
    return [box for box, _active in _selection_entries(selections)]


def _selection_entries(selections: Any) -> list:
    """返回 (CropSelection, active) 列表；映射条目带 active 标志时按其值，否则视为激活。"""
    if not selections:
        return []
    entries = []
    for item in selections:
        active = True
        if isinstance(item, Mapping) and "active" in item:
            active = bool(item.get("active"))
        try:
            parsed = normalize_selection_inputs([item])
        except Exception:
            continue
        for selection in parsed:
            entries.append((selection.selection, active))
    return entries


def _matching_boxes(context: Mapping[str, Any], boxes: list) -> list:
    view = str(context.get("view") or "")
    if view == "3d":
        return [box for box in boxes if str(box.view) == "3d"]
    if view == "2d":
        plot_axes = context.get("plot_axes") or {}
        expected = (
            str(plot_axes.get("x_key") or ""),
            str(plot_axes.get("y_key") or ""),
        )
        return [
            box
            for box in boxes
            if str(box.view) == "2d" and tuple(box.axes) == expected
        ]
    return []


def _frame_intensity(
    context: Mapping[str, Any],
    boxes: list,
    *,
    has_erasure: bool,
    allow_full_fallback: bool = True,
) -> float:
    matched = _matching_boxes(context, boxes)
    if matched:
        mask = selections_union_mask(
            dict(context), matched, rotation_angle=context.get("rotation_angle")
        )
        if mask is None or not bool(np.any(mask)):
            if not allow_full_fallback:
                raise ValueError("请在当前二维切片页建立并激活有效框选范围。")
            return float("nan")
        data = np.asarray(context["data"])[mask]
    else:
        if not allow_full_fallback:
            raise ValueError("请在当前二维切片页建立并激活有效框选范围。")
        data = np.asarray(context["data"])
    if has_erasure:
        return float(np.nansum(data, dtype=np.float64))
    return float(np.sum(data, dtype=np.float64))


def compute_slice_dos_curve(
    source_snapshot: DataSnapshot,
    display_context: Mapping[str, Any],
    page_params_map: Mapping[str, Any],
    *,
    selections: Any = None,
) -> Tuple[np.ndarray, np.ndarray, str, str]:
    """逐帧积分切片内强度：返回 (scan_values, intensity, xlabel, ylabel)。

    有选区盒框时按旧版 ``selections_union_mask`` 对盒框并集积分（重叠处只算一次）。
    """
    array = np.asarray(source_snapshot.array)
    if array.ndim != 4:
        raise ValueError("当前数据不包含扫描轴，无法计算切片内强度积分。")
    frame_count = int(array.shape[3])
    if frame_count <= 1:
        raise ValueError(
            f"切片内强度积分至少需要两个扫描帧，当前数据只有 {frame_count} 帧。"
        )
    scan = getattr(source_snapshot, "scan", None)
    if scan is not None and getattr(scan, "values", None) is not None:
        scan_values = np.asarray(scan.values, dtype=np.float64).reshape(-1)
        xlabel = common.scan_label_text(scan, "Delay")
    else:
        scan_values = np.arange(frame_count, dtype=np.float64)
        xlabel = "Delay"
    coords = coords_from_snapshot(source_snapshot)
    params = page_params_map if isinstance(page_params_map, Mapping) else {}
    rotation = float(params.get("rotation_deg", 0.0) or 0.0)
    e_flip = bool(params.get("e_flipped", False))
    regions = list(params.get("crop_regions") or [])
    has_erasure = _has_erasure(regions)
    selection_entries = _selection_entries(selections)
    boxes = [box for box, _active in selection_entries]
    view = display_context.get("view")
    intensities = []

    if view == "3d":
        for t_index in range(frame_count):
            frame = np.asarray(array[..., t_index])
            context = _frame_3d_context(
                frame, coords, rotation_angle=rotation, e_flip=e_flip
            )
            if regions:
                context = replay_crop_regions(
                    context, regions, rotation_angle=rotation
                )
                if context.get("crop_empty"):
                    intensities.append(np.nan)
                    continue
            intensities.append(
                _frame_intensity(context, boxes, has_erasure=has_erasure)
            )
        return scan_values, np.asarray(intensities, dtype=np.float64), xlabel, "Intensity (a.u.)"

    if view == "2d":
        plot_axes = dict(display_context.get("plot_axes") or {})
        x_key = str(plot_axes.get("x_key") or "")
        y_key = str(plot_axes.get("y_key") or "")
        remaining = [x_key, y_key] if x_key and y_key else list(display_context.get("_remaining_roles") or ())
        remaining = [key for key in remaining if key in SPATIAL_KEYS]
        if display_context.get("_remaining_roles"):
            remaining = list(display_context.get("_remaining_roles"))
            x_key, y_key = remaining[0], remaining[1]
        axis_index_raw = params.get("axis_index")
        if axis_index_raw is not None and len(remaining) == 2:
            try:
                axis_index = int(axis_index_raw)
            except (TypeError, ValueError):
                raise ValueError("轴积分页缺少有效的积分轴编号。")
            if axis_index not in (0, 1, 2):
                raise ValueError("轴积分页缺少有效的积分轴编号。")
            axis_key = SPATIAL_KEYS[axis_index]
            expected = [key for key in SPATIAL_KEYS if key != axis_key]
            if tuple(expected) != tuple(remaining):
                remaining = expected
            low = int(params.get("low", 0))
            up = int(params.get("up", low))
            if low > up:
                low, up = up, low
            rect = params.get("crop_rect")
            expected_axes = (remaining[0], remaining[1])
            active_boxes = [
                box
                for box, active in selection_entries
                if active
                and str(box.view) == "2d"
                and tuple(box.axes) == expected_axes
            ]
            if not active_boxes:
                raise ValueError(
                    "请在当前二维切片页建立并激活有效框选范围（选区轴需与当前绘图轴一致）。"
                )
            rect_tuple = None
            if isinstance(rect, Mapping):
                try:
                    rect_tuple = (
                        int(rect.get("x_low", 0)),
                        int(rect.get("x_up", 0)),
                        int(rect.get("y_low", 0)),
                        int(rect.get("y_up", 0)),
                    )
                except (TypeError, ValueError):
                    rect_tuple = None
            for t_index in range(frame_count):
                frame = np.asarray(array[..., t_index])
                data3d = frame
                if abs(rotation) >= 1e-6:
                    data3d = np.ascontiguousarray(rotate_volume_xy(data3d, rotation))
                slicer = [slice(None)] * 3
                low_c = max(0, min(int(data3d.shape[axis_index]) - 1, low))
                up_c = max(low_c, min(int(data3d.shape[axis_index]) - 1, up))
                slicer[axis_index] = slice(low_c, up_c + 1)
                base_map = np.sum(
                    data3d[tuple(slicer)], axis=axis_index, dtype=np.float32
                )
                if rect_tuple is not None:
                    x_low, x_up, y_low, y_up = rect_tuple
                    x_low = max(0, min(base_map.shape[0] - 1, x_low))
                    x_up = max(x_low, min(base_map.shape[0] - 1, x_up))
                    y_low = max(0, min(base_map.shape[1] - 1, y_low))
                    y_up = max(y_low, min(base_map.shape[1] - 1, y_up))
                    base_map = base_map[x_low : x_up + 1, y_low : y_up + 1]
                else:
                    x_low = 0
                    x_up = int(base_map.shape[0]) - 1
                    y_low = 0
                    y_up = int(base_map.shape[1]) - 1
                full_shape = tuple(int(coords[r].size) for r in SPATIAL_KEYS)
                context_2d = {
                    "view": "2d",
                    "data": np.asarray(base_map, dtype=np.float32),
                    "coords": {r: coords[r].copy() for r in SPATIAL_KEYS},
                    "full_shape": full_shape,
                    "data_bounds": (
                        0, full_shape[0] - 1, 0, full_shape[1] - 1,
                        0, full_shape[2] - 1,
                    ),
                    "plot_axes": {
                        "x_key": remaining[0],
                        "y_key": remaining[1],
                        "x_label": DEFAULT_LABELS.get(remaining[0], remaining[0]),
                        "y_label": DEFAULT_LABELS.get(remaining[1], remaining[1]),
                    },
                    "plot_logical_bounds": {
                        "x_low": int(x_low),
                        "x_up": int(x_up),
                        "y_low": int(y_low),
                        "y_up": int(y_up),
                    },
                    "slice_info": {
                        "axis": int(axis_index),
                        "index": int(params.get("mid", (low_c + up_c) // 2)),
                        "mode": "integral",
                        "range": (int(low_c), int(up_c)),
                    },
                    "rotation_angle": rotation,
                    "e_flip": e_flip,
                    "crop_empty": not bool(np.any(np.isfinite(base_map))),
                }
                if regions:
                    context_2d = replay_crop_regions(
                        context_2d, regions, rotation_angle=rotation
                    )
                    if context_2d.get("crop_empty"):
                        intensities.append(np.nan)
                        continue
                    base_map = np.asarray(context_2d["data"])
                intensity_context = dict(context_2d)
                intensity_context["data"] = np.asarray(base_map, dtype=np.float32)
                intensities.append(
                    _frame_intensity(
                        intensity_context,
                        active_boxes,
                        has_erasure=has_erasure,
                        allow_full_fallback=False,
                    )
                )
            return scan_values, np.asarray(intensities, dtype=np.float64), xlabel, "Intensity (a.u.)"
    raise ValueError("当前页面不支持切片内强度积分。")


# ---------------------------------------------------------------------------
# 二阶导（2D 能量轴）
# ---------------------------------------------------------------------------


def normalize_derivative_axis(value: Any, default: str = "E") -> str:
    """把二阶导方向规整为 X/Y/E（接受 0/1/2、小写或带方向前缀的文字）。"""
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError("二阶导方向必须是 X、Y 或 E。")
    if isinstance(value, (int, np.integer)):
        index = int(value)
        if index in (0, 1, 2):
            return SPATIAL_KEYS[index]
        raise ValueError("二阶导方向必须是 X、Y 或 E。")
    text = str(value).strip().upper()
    if text in ("0", "1", "2"):
        return SPATIAL_KEYS[int(text)]
    if text[:1] in ("X", "Y", "E") and (len(text) == 1 or not text[1:2].isalpha()):
        return text[:1]
    raise ValueError("二阶导方向必须是 X、Y 或 E。")


def compute_second_derivative_map(
    context: Mapping[str, Any],
    *,
    threshold: float = 0.0,
    derivative_axis: Any = "E",
) -> Dict[str, Any]:
    view = str(context.get("view") or "")
    coords = context["coords"]
    data = np.asarray(context.get("data"), dtype=np.float64)
    if view == "3d":
        axis_key = normalize_derivative_axis(derivative_axis, "E")
        axis_index = AXIS_INDEX_BY_KEY[axis_key]
        bounds = context.get("data_bounds") or ()
        if len(bounds) != 6:
            bounds = (
                0, data.shape[0] - 1,
                0, data.shape[1] - 1,
                0, data.shape[2] - 1,
            )
        coords_out: Dict[str, np.ndarray] = {}
        for index, role in enumerate(SPATIAL_KEYS):
            values = np.asarray(coords[role], dtype=np.float64).reshape(-1)
            low = max(0, min(int(bounds[2 * index]), max(int(values.size) - 1, 0)))
            high = max(low, min(int(bounds[2 * index + 1]), max(int(values.size) - 1, 0)))
            sliced = values[low : high + 1]
            if sliced.size != int(data.shape[index]):
                sliced = (
                    values
                    if values.size == int(data.shape[index])
                    else np.arange(int(data.shape[index]), dtype=np.float64)
                )
            coords_out[role] = np.asarray(sliced, dtype=np.float64)
        derivative = common.compute_axis_second_derivative(
            data,
            coordinate_axis=coords_out[axis_key],
            derivative_axis=axis_index,
            threshold=threshold,
        )
        return {
            "view": "3d",
            "data": np.asarray(derivative, dtype=np.float64),
            "plot_axes": {"x_key": "X", "y_key": "Y"},
            "coords": coords_out,
            "x_values": coords_out["X"].copy(),
            "y_values": coords_out["Y"].copy(),
            "e_values": coords_out["E"].copy(),
            "derivative_axis": axis_key,
            "source_context": dict(context),
        }
    if view != "2d":
        raise ValueError("二阶导仅支持三维主页或二维（动量-能量）图来源。")
    plot_axes = dict(context.get("plot_axes") or {})
    x_key = str(plot_axes.get("x_key") or "")
    y_key = str(plot_axes.get("y_key") or "")
    if y_key == "E":
        y_low, y_up = _slice_bounds_for_role(context, "E")
        energy_axis = np.asarray(coords["E"], dtype=np.float64)[y_low : y_up + 1]
        derivative = common.compute_axis_second_derivative(
            data, coordinate_axis=energy_axis, derivative_axis=1, threshold=threshold
        )
        x_values = np.asarray(coords[x_key], dtype=np.float64)
        rect = context.get("plot_logical_bounds") or {}
        x_low = int(rect.get("x_low", 0))
        x_up = int(rect.get("x_up", x_values.size - 1))
        x_values = x_values[x_low : x_up + 1]
        energy_axis = energy_axis
        x_key_out, y_key_out = x_key, "E"
    elif x_key == "E":
        x_low, x_up = _slice_bounds_for_role(context, "E")
        energy_axis = np.asarray(coords["E"], dtype=np.float64)[x_low : x_up + 1]
        derivative = common.compute_axis_second_derivative(
            data, coordinate_axis=energy_axis, derivative_axis=0, threshold=threshold
        )
        rect = context.get("plot_logical_bounds") or {}
        y_low = int(rect.get("y_low", 0))
        y_up = int(rect.get("y_up", 0))
        x_values = np.asarray(coords[y_key], dtype=np.float64)[y_low : y_up + 1]
        x_key_out, y_key_out = y_key, "E"
    else:
        raise ValueError("二阶导需要包含能量轴的二维切面。")
    return {
        "data_xy": np.asarray(derivative, dtype=np.float64),
        "plot_axes": {"x_key": x_key_out, "y_key": y_key_out},
        "coords": {role: np.asarray(coords[role], dtype=np.float64).copy() for role in SPATIAL_KEYS if role in coords},
        "x_values": np.asarray(x_values, dtype=np.float64),
        "y_values": np.asarray(energy_axis, dtype=np.float64),
        "source_context": dict(context),
    }


# ---------------------------------------------------------------------------
# 1D 曲线页（EDC / Slice DOS / Energy DOS / 通用单曲线）
# ---------------------------------------------------------------------------


def _curve_context_base(
    x_values: Any,
    y_values: Any,
    *,
    title: str,
    xlabel: str,
    ylabel: str = "Intensity (a.u.)",
    x_axis_key: str,
    source_title: str = "",
    label: str = "",
    curve_id: str = "main",
) -> Dict[str, Any]:
    return {
        "view": "1d",
        "x_data": np.asarray(x_values, dtype=np.float64).reshape(-1),
        "y_data": np.asarray(y_values, dtype=np.float64).reshape(-1),
        "title": str(title or ""),
        "source_title": str(source_title or title or ""),
        "label": str(label or source_title or title or ""),
        "xlabel": str(xlabel or ""),
        "ylabel": str(ylabel or "Intensity (a.u.)"),
        "x_axis_key": str(x_axis_key or ""),
        "curve_id": str(curve_id or "main"),
        "_source_recomputed": False,
    }


def _replay_1d_context(
    context: Dict[str, Any], params: Mapping[str, Any], *, page: Any, ctx: Any
) -> Dict[str, Any]:
    """按原操作顺序重放曲线处理，每次先用父页的完整采样去噪，再截取 X。"""
    result = common.apply_1d_crop_regions(context, params)
    crops = params.get("curve_x_crops")
    if not crops:
        return result
    from bandscope.core.crop_model import crop_curve_interval
    from .recompute import apply_ancestor_denoise

    for step in crops:
        if not isinstance(step, Mapping) or not step.get("source_page_id"):
            raise ValueError("曲线裁剪缺少来源页信息。")
        result = apply_ancestor_denoise(ctx, page, step["source_page_id"], result)
        result = crop_curve_interval(result, step["bounds"])
        if result.get("crop_empty"):
            raise ValueError("裁剪范围内没有有效数据。")
    return result


def build_edc_context(page: Any, data: Any, cancel: Any = None, *, ctx=None) -> Dict[str, Any]:
    params = page_params(page)
    if data is not None:
        from .intervals import time_override_interval

        if time_override_interval(params) is not None:
            from . import recompute

            try:
                recomputed = recompute.recompute_edc_context(page, params, data, cancel)
            except Exception:
                recomputed = None
            if recomputed is not None:
                marked = dict(recomputed)
                marked["_source_recomputed"] = True
                return _replay_1d_context(marked, params, page=page, ctx=ctx)
    saved = normalize_curve_snapshot(params.get("base_curve"))
    if saved is not None:
        context = _curve_context_base(
            saved["x_data"],
            saved["y_data"],
            title=str(getattr(page, "title", "") or saved.get("title") or "EDC Curve"),
            xlabel=saved.get("xlabel") or "Energy (eV)",
            ylabel="Intensity (a.u.)",
            x_axis_key=saved.get("x_axis_key") or "E",
            source_title=saved.get("source_title") or "",
            label=saved.get("label") or "",
            curve_id=saved.get("curve_id") or "main",
        )
        metadata_items = params.get("curve_metadata")
        if isinstance(metadata_items, (list, tuple)):
            context["curve_metadata"] = copy.deepcopy(list(metadata_items))
        return _replay_1d_context(context, params, page=page, ctx=ctx)
    raise ValueError("EDC 页面缺少冻结的选区曲线快照（base_curve）。")


def _frozen_slice_selections(slice_source: Mapping[str, Any]) -> list:
    raw = slice_source.get("selections")
    entries = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            if "selection" in item:
                entries.append(
                    {"selection": copy.deepcopy(item.get("selection")), "active": True}
                )
            else:
                entries.append({"selection": copy.deepcopy(dict(item)), "active": True})
    return entries


def recompute_slice_dos_frozen(
    page: Any,
    params: Mapping[str, Any],
    slice_source: Mapping[str, Any],
    data: Any,
) -> Optional[Dict[str, Any]]:
    """按页面参数冻结的来源（选区 / 法向范围 / 裁剪链 / 扫描轴）重算 1D 曲线。"""
    if data is None or not isinstance(slice_source, Mapping):
        return None
    own_page_id = str(getattr(page, "page_id", "") or "")
    source_page_id = slice_source.get("source_page_id") or params.get("source_page_id")
    if not source_page_id and not own_page_id:
        return None
    capture_pid = own_page_id or str(source_page_id)
    try:
        raw_snapshot = data.capture_view_data(page_id=capture_pid, scope="source_raw")
    except Exception:
        if source_page_id and str(source_page_id) != capture_pid:
            raw_snapshot = data.capture_view_data(page_id=str(source_page_id), scope="source_raw")
        else:
            raise
    template = slice_source.get("display_template")
    template = dict(template) if isinstance(template, Mapping) else {}
    template.setdefault("view", "3d")
    frozen_params = slice_source.get("source_params")
    frozen_params = copy.deepcopy(dict(frozen_params)) if isinstance(frozen_params, Mapping) else {}
    for key in ("axis_index", "low", "up", "mid", "crop_rect", "rotation_deg", "e_flipped"):
        if key in slice_source and slice_source.get(key) is not None:
            frozen_params[key] = copy.deepcopy(slice_source.get(key))
    normal = slice_source.get("normal_range")
    if isinstance(normal, Mapping):
        for key in ("axis_index", "low", "up", "mid"):
            if normal.get(key) is not None:
                frozen_params[key] = copy.deepcopy(normal.get(key))
    if "crop_regions" in slice_source:
        frozen_params["crop_regions"] = copy.deepcopy(list(slice_source.get("crop_regions") or []))
    frozen_params.setdefault("rotation_deg", slice_source.get("rotation_deg", 0.0))
    frozen_params.setdefault("e_flipped", slice_source.get("e_flipped", False))
    entries = _frozen_slice_selections(slice_source)
    scan, intensity, xlabel, _ylabel = compute_slice_dos_curve(
        raw_snapshot, template, frozen_params, selections=entries
    )
    context = _curve_context_base(
        scan,
        intensity,
        title=str(getattr(page, "title", "") or "Slice Integrated Intensity"),
        xlabel=str(params.get("xlabel") or xlabel or "Delay"),
        ylabel="Intensity (a.u.)",
        x_axis_key="delay",
        source_title=str(params.get("source_title") or ""),
    )
    metadata_items = params.get("curve_metadata")
    if isinstance(metadata_items, (list, tuple)):
        context["curve_metadata"] = copy.deepcopy(list(metadata_items))
    return context


def build_slice_dos_context(page: Any, data: Any, cancel: Any = None, *, ctx=None) -> Dict[str, Any]:
    params = page_params(page)
    slice_source = params.get("slice_source")
    if data is not None and isinstance(slice_source, Mapping):
        try:
            recomputed = recompute_slice_dos_frozen(page, params, slice_source, data)
        except Exception:
            recomputed = None
        if recomputed is not None:
            marked = dict(recomputed)
            marked["_source_recomputed"] = True
            return _replay_1d_context(marked, params, page=page, ctx=ctx)
    measured = params.get("measured_scan")
    if isinstance(measured, Mapping) and measured.get("x") is not None and measured.get("y") is not None:
        context = _curve_context_base(
            measured.get("x"),
            measured.get("y"),
            title=str(getattr(page, "title", "") or "Slice Integrated Intensity"),
            xlabel=str(params.get("xlabel") or measured.get("xlabel") or "Delay"),
            ylabel="Intensity (a.u.)",
            x_axis_key="delay",
            source_title=str(params.get("source_title") or ""),
        )
        metadata_items = params.get("curve_metadata")
        if isinstance(metadata_items, (list, tuple)):
            context["curve_metadata"] = copy.deepcopy(list(metadata_items))
        return _replay_1d_context(context, params, page=page, ctx=ctx)
    source_page_id = params.get("source_page_id")
    if source_page_id and data is not None:
        source_page = None
        snapshot = data.capture_view_data(page_id=str(source_page_id), scope="displayed_current")
        display_context = context_from_snapshot(snapshot, params, apply_page_crop=False)
        raw_snapshot = data.capture_view_data(page_id=str(source_page_id), scope="source_raw")
        scan, intensity, xlabel, _ylabel = compute_slice_dos_curve(
            raw_snapshot, display_context, params
        )
        context = _curve_context_base(
            scan,
            intensity,
            title=str(getattr(page, "title", "") or "Slice Integrated Intensity"),
            xlabel=xlabel,
            x_axis_key="delay",
            source_title=str(params.get("source_title") or ""),
        )
        context["_source_recomputed"] = True
        return _replay_1d_context(context, params, page=page, ctx=ctx)
    raise ValueError("Slice-DOS 页面缺少冻结曲线与来源页信息。")


def build_energy_dos_context(page: Any, data: Any, cancel: Any = None, *, ctx=None) -> Dict[str, Any]:
    params = page_params(page)
    if data is not None:
        from .intervals import time_override_interval

        if time_override_interval(params) is not None:
            from . import recompute

            try:
                recomputed = recompute.recompute_energy_dos_context(page, params, data, cancel)
            except Exception:
                recomputed = None
            if recomputed is not None:
                marked = dict(recomputed)
                marked["_source_recomputed"] = True
                return _replay_1d_context(marked, params, page=page, ctx=ctx)
    saved = normalize_curve_snapshot(params.get("base_curve"))
    if saved is not None:
        context = _curve_context_base(
            saved["x_data"],
            saved["y_data"],
            title=str(getattr(page, "title", "") or saved.get("title") or "Energy-DOS"),
            xlabel=saved.get("xlabel") or "Energy (eV)",
            ylabel="Intensity (a.u.)",
            x_axis_key=saved.get("x_axis_key") or "E",
            source_title=saved.get("source_title") or "",
            label=saved.get("label") or "",
            curve_id=saved.get("curve_id") or "main",
        )
        metadata_items = params.get("curve_metadata")
        if isinstance(metadata_items, (list, tuple)):
            context["curve_metadata"] = copy.deepcopy(list(metadata_items))
        return _replay_1d_context(context, params, page=page, ctx=ctx)
    source_page_id = params.get("source_page_id")
    if source_page_id and data is not None:
        snapshot = data.capture_view_data(page_id=str(source_page_id), scope="displayed_current")
        source_context = context_from_snapshot(snapshot, params, apply_page_crop=False)
        energy, intensity, xlabel = compute_energy_dos_curve(source_context)
        context = _curve_context_base(
            energy,
            intensity,
            title=str(getattr(page, "title", "") or "Energy-DOS"),
            xlabel=xlabel,
            x_axis_key="E",
            source_title=str(params.get("source_title") or ""),
        )
        context["_source_recomputed"] = True
        return _replay_1d_context(context, params, page=page, ctx=ctx)
    raise ValueError("Energy-DOS 页面缺少冻结曲线与来源页信息。")


def build_generic_curve_context(page: Any, data: Any = None, *, ctx=None) -> Dict[str, Any]:
    params = page_params(page)
    if data is not None:
        from .intervals import edc_recomputable, time_override_interval

        if time_override_interval(params) is not None and edc_recomputable(params):
            from . import recompute

            try:
                recomputed = recompute.recompute_generic_curve_context(page, params, data, None)
            except Exception:
                recomputed = None
            if recomputed is not None:
                marked = dict(recomputed)
                marked["_source_recomputed"] = True
                return _replay_1d_context(marked, params, page=page, ctx=ctx)
    snapshot = normalize_curve_snapshot(params.get("base_curve"))
    if snapshot is None:
        raise ValueError("通用曲线结果页缺少有效的曲线快照。")
    context = _curve_context_base(
        snapshot["x_data"],
        snapshot["y_data"],
        title=str(getattr(page, "title", "") or snapshot.get("title") or "1D Curve"),
        xlabel=snapshot.get("xlabel") or "",
        ylabel=snapshot.get("ylabel") or "Intensity (a.u.)",
        x_axis_key=snapshot.get("x_axis_key") or "",
        source_title=snapshot.get("source_title") or "",
        label=snapshot.get("label") or "",
        curve_id=snapshot.get("curve_id") or "main",
    )
    for key in ("x_unit", "y_unit"):
        if key in snapshot:
            context[key] = snapshot[key]
    if isinstance(params.get("plugin_analysis"), Mapping):
        context["plugin_analysis"] = copy.deepcopy(dict(params["plugin_analysis"]))
    return _replay_1d_context(context, params, page=page, ctx=ctx)


def build_generic_curves_context(page: Any, *, ctx=None) -> Dict[str, Any]:
    params = page_params(page)
    snapshot = normalize_curves(params)
    if snapshot is None:
        raise ValueError("通用曲线组结果页缺少有效的曲线组快照。")
    context = curves_context(str(getattr(page, "title", "") or ""), snapshot)
    context["automatic_curve_labels"] = tuple(
        index for index, series in enumerate(params["curves"]["series"]) if series.get("label") is None
    )
    if isinstance(params.get("plugin_analysis"), Mapping):
        context["plugin_analysis"] = copy.deepcopy(dict(params["plugin_analysis"]))
    return _replay_1d_context(context, params, page=page, ctx=ctx)


def build_generic_map_context(page: Any) -> Dict[str, Any]:
    params = page_params(page)
    snapshot = normalize_map(params)
    if snapshot is None:
        raise ValueError("通用二维结果页缺少有效的二维快照。")
    context = map_context(str(getattr(page, "title", "") or ""), snapshot)
    if isinstance(params.get("plugin_analysis"), Mapping):
        context["plugin_analysis"] = copy.deepcopy(dict(params["plugin_analysis"]))
    return _replay_2d_result_context(context, params)


# ---------------------------------------------------------------------------
# 曲线比较 / 对数曲线
# ---------------------------------------------------------------------------


def _comparison_kind_for_page(page: Any, params: Mapping[str, Any]) -> str:
    kind = canonical_kind(getattr(page, "page_kind", ""))
    if kind == PAGE_KIND_CURVE_COMPARISON:
        return canonical_kind(params.get("comparison_kind"))
    if kind == PAGE_KIND_LOG_CURVE:
        return canonical_kind(params.get("comparison_kind"))
    return kind


def build_curve_comparison_context(
    page: Any, cancel: Any = None, *, data: Any = None, ctx=None
) -> Dict[str, Any]:
    params = page_params(page)
    recomputed_used = False
    if data is not None:
        from .intervals import edc_recomputable, time_override_interval

        if time_override_interval(params) is not None and edc_recomputable(params, require_edc_kind=True):
            from . import recompute

            try:
                recomputed = recompute.recompute_edc_curves(page, params, data, log=False, cancel=cancel)
            except Exception:
                recomputed = None
            if recomputed is not None and recomputed["curves"]:
                updated_params = dict(params)
                updated_params["base_curve"] = recomputed["curves"][0]
                updated_params["overlay_curves"] = list(recomputed["curves"][1:])
                updated_params["curve_metadata"] = recomputed["curve_metadata"]
                params = updated_params
                recomputed_used = True
    comparison_kind = canonical_kind(params.get("comparison_kind"))
    if comparison_kind not in common.COMPARABLE_PAGE_KINDS:
        raise ValueError("比较页缺少可比较的源曲线类型。")
    saved_curves = [params.get("base_curve"), *(params.get("overlay_curves") or ())]
    base_curve = normalize_curve_snapshot(saved_curves[0] if saved_curves else None)
    if base_curve is None:
        raise ValueError("比较页缺少有效的基础曲线。")
    base_curve["curve_kind"] = comparison_kind
    base_curve.update(
        curve_id=base_curve.get("curve_id") or "legacy:base",
        is_base=True,
        palette_slot=base_curve.get("palette_slot", 0),
    )
    curves = [base_curve]
    policy = str(params.get("x_match_policy") or "shared")
    for index, curve in enumerate(saved_curves[1:], 1):
        normalized = normalize_curve_snapshot(curve)
        if normalized is None:
            continue
        curve_kind = normalized.get("curve_kind")
        if curve_kind and canonical_kind(curve_kind) != comparison_kind:
            continue
        if policy != "per_curve" and not curve_x_matches(base_curve, normalized):
            continue
        normalized["curve_kind"] = comparison_kind
        normalized.update(
            curve_id=normalized.get("curve_id") or f"legacy:overlay:{index - 1}",
            is_base=False,
            palette_slot=normalized.get("palette_slot", index),
        )
        curves.append(normalized)
    context: Dict[str, Any] = {
        "view": "1d_comparison",
        "title": str(getattr(page, "title", "") or base_curve.get("title") or ""),
        "xlabel": base_curve.get("xlabel") or "",
        "ylabel": "Intensity (a.u.)",
        "comparison_kind": comparison_kind,
        "x_match_policy": policy,
        "curves": curves,
    }
    if base_curve.get("x_axis_key"):
        context["x_axis_key"] = str(base_curve["x_axis_key"])
    elif comparison_kind in KIND_AXIS_KEYS:
        context["x_axis_key"] = KIND_AXIS_KEYS[comparison_kind]
    metadata_items = params.get("curve_metadata")
    if isinstance(metadata_items, (list, tuple)):
        context["curve_metadata"] = copy.deepcopy(list(metadata_items))
    context["_source_recomputed"] = bool(recomputed_used)
    return _replay_1d_context(context, params, page=page, ctx=ctx)


def build_log_curve_context(
    page: Any, cancel: Any = None, *, data: Any = None, ctx=None
) -> Dict[str, Any]:
    params = page_params(page)
    recomputed_used = False
    if data is not None:
        from .intervals import edc_recomputable, time_override_interval

        if time_override_interval(params) is not None and edc_recomputable(params, require_edc_kind=True, require_log10=True):
            from . import recompute

            try:
                recomputed = recompute.recompute_edc_curves(page, params, data, log=True, cancel=cancel)
            except Exception:
                recomputed = None
            if recomputed is not None and recomputed["curves"]:
                updated_params = dict(params)
                updated_params["base_curve"] = recomputed["curves"][0]
                updated_params["overlay_curves"] = list(recomputed["curves"][1:])
                updated_params["curve_metadata"] = recomputed["curve_metadata"]
                params = updated_params
                recomputed_used = True
    saved_curves = [params.get("base_curve"), *(params.get("overlay_curves") or ())]
    base_curve = normalize_curve_snapshot(saved_curves[0] if saved_curves else None)
    if base_curve is None:
        raise ValueError("对数曲线页缺少有效的基础曲线。")
    source_kind = canonical_kind(params.get("comparison_kind"))
    base_curve["curve_kind"] = PAGE_KIND_LOG_CURVE
    base_curve.update(
        curve_id=base_curve.get("curve_id") or "legacy:base",
        is_base=True,
        palette_slot=base_curve.get("palette_slot", 0),
    )
    curves = [base_curve]
    policy = str(params.get("x_match_policy") or "shared")
    for index, curve in enumerate(saved_curves[1:], 1):
        normalized = normalize_curve_snapshot(curve)
        if normalized is None:
            continue
        if policy != "per_curve" and not curve_x_matches(base_curve, normalized):
            continue
        normalized["curve_kind"] = PAGE_KIND_LOG_CURVE
        normalized.update(
            curve_id=normalized.get("curve_id") or f"legacy:overlay:{index - 1}",
            is_base=False,
            palette_slot=normalized.get("palette_slot", index),
        )
        curves.append(normalized)
    x_axis_key = base_curve.get("x_axis_key") or KIND_AXIS_KEYS.get(source_kind)
    if len(curves) == 1:
        curve = curves[0]
        context: Dict[str, Any] = {
            "view": "1d",
            "title": str(getattr(page, "title", "") or curve.get("title") or ""),
            "xlabel": curve.get("xlabel") or "",
            "ylabel": "log10(Intensity) (a.u.)",
            "x_data": curve.get("x_data"),
            "y_data": curve.get("y_data"),
            "curve_id": curve.get("curve_id"),
            "source_title": curve.get("source_title") or "",
            "label": curve.get("label") or "",
            "x_match_policy": policy,
        }
    else:
        context = {
            "view": "1d_comparison",
            "title": str(getattr(page, "title", "") or ""),
            "xlabel": base_curve.get("xlabel") or "",
            "ylabel": "log10(Intensity) (a.u.)",
            "comparison_kind": source_kind or PAGE_KIND_LOG_CURVE,
            "x_match_policy": policy,
            "curves": curves,
        }
    if source_kind:
        context["source_curve_kind"] = source_kind
    if x_axis_key:
        context["x_axis_key"] = str(x_axis_key)
    metadata_items = params.get("curve_metadata")
    if isinstance(metadata_items, (list, tuple)):
        context["curve_metadata"] = copy.deepcopy(list(metadata_items))
    context["_source_recomputed"] = bool(recomputed_used)
    return _replay_1d_context(context, params, page=page, ctx=ctx)


# ---------------------------------------------------------------------------
# 2D 结果页渲染
# ---------------------------------------------------------------------------


def _replay_2d_result_context(context: Mapping[str, Any], params: Mapping[str, Any]) -> Dict[str, Any]:
    result = dict(context)
    regions = list(params.get("crop_regions") or [])
    if not regions:
        return result
    x_key = "X"
    y_key = "Y"
    data = np.asarray(context["data"], dtype=np.float64)
    coords = dict(context.get("coords") or {})
    x_values = np.asarray(context.get("x"), dtype=np.float64)
    y_values = np.asarray(context.get("y"), dtype=np.float64)
    full_coords = {
        "X": np.asarray(x_values, dtype=np.float64),
        "Y": np.asarray(y_values, dtype=np.float64),
        "E": np.arange(1, dtype=np.float64),
    }
    full_coords.update(coords)
    full_shape = (
        int(full_coords["X"].size),
        int(full_coords["Y"].size),
        int(full_coords["E"].size),
    )
    crop_context = {
        "view": "2d",
        "data": data,
        "coords": {role: full_coords[role].copy() for role in SPATIAL_KEYS},
        "full_shape": full_shape,
        "data_bounds": (0, full_shape[0] - 1, 0, full_shape[1] - 1, 0, full_shape[2] - 1),
        "plot_axes": {
            "x_key": x_key,
            "y_key": y_key,
            "x_label": str(context.get("xlabel") or "x"),
            "y_label": str(context.get("ylabel") or "y"),
        },
        "plot_logical_bounds": {
            "x_low": 0,
            "x_up": int(data.shape[0]) - 1,
            "y_low": 0,
            "y_up": int(data.shape[1]) - 1,
        },
        "slice_info": {"axis": 2, "index": 0, "mode": "slice"},
        "rotation_angle": float(params.get("rotation_deg", 0.0) or 0.0),
        "e_flip": bool(params.get("e_flipped", False)),
        "crop_empty": not bool(np.any(np.isfinite(data))) if data.size else True,
    }
    replayed = replay_crop_regions(
        crop_context, regions, rotation_angle=crop_context["rotation_angle"]
    )
    if replayed.get("crop_empty"):
        raise ValueError("裁剪范围内没有有效数据。")
    rect = dict(replayed.get("plot_logical_bounds") or crop_context["plot_logical_bounds"])
    x_low, x_up = int(rect.get("x_low", 0)), int(rect.get("x_up", 0))
    y_low, y_up = int(rect.get("y_low", 0)), int(rect.get("y_up", 0))
    new_data = np.asarray(replayed["data"], dtype=np.float64)
    result = dict(context)
    result["data"] = new_data
    result["x"] = np.asarray(x_values[x_low : x_up + 1], dtype=np.float64)
    result["y"] = np.asarray(y_values[y_low : y_up + 1], dtype=np.float64)
    result["_crop_context"] = dict(replayed)
    return result


def _map_context_for_crop(
    data_xy: Any,
    coords: Mapping[str, np.ndarray],
    *,
    x_key: str,
    y_key: str,
    x_label: str,
    y_label: str,
    params: Mapping[str, Any],
    rotation_angle: float = 0.0,
) -> Dict[str, Any]:
    data = np.asarray(data_xy, dtype=np.float64)
    coords_full = {role: np.asarray(coords.get(role, np.arange(1, dtype=np.float64)), dtype=np.float64).copy() for role in SPATIAL_KEYS}
    # 确保 coords 与数据维数对齐：x_key/y_key 的紧致坐标由调用方传入。
    full_shape = tuple(int(coords_full[role].size) for role in SPATIAL_KEYS)
    missing = next(key for key in SPATIAL_KEYS if key not in (x_key, y_key))
    context = {
        "view": "2d",
        "data": data,
        "coords": coords_full,
        "full_shape": full_shape,
        "data_bounds": (0, full_shape[0] - 1, 0, full_shape[1] - 1, 0, full_shape[2] - 1),
        "plot_axes": {
            "x_key": x_key,
            "y_key": y_key,
            "x_label": x_label,
            "y_label": y_label,
        },
        "plot_logical_bounds": {
            "x_low": 0,
            "x_up": int(data.shape[0]) - 1,
            "y_low": 0,
            "y_up": int(data.shape[1]) - 1,
        },
        "slice_info": {
            "axis": int(AXIS_INDEX_BY_KEY.get(missing, 2)),
            "index": 0,
            "mode": "slice",
        },
        "rotation_angle": float(rotation_angle or 0.0),
        "e_flip": bool(params.get("e_flipped", False)),
        "crop_empty": not bool(np.any(np.isfinite(data))) if data.size else True,
    }
    return context


def render_map_from_context(
    page: Any,
    data_xy: Any,
    *,
    coords: Mapping[str, np.ndarray],
    x_key: str,
    y_key: str,
    x_label: str,
    x_unit: str,
    y_label: str,
    y_unit: str,
    x_role: Optional[str] = None,
    y_role: Optional[str] = None,
    source_id: str = "",
    data_generation: int = 0,
    base_metadata: Optional[Mapping[str, Any]] = None,
    rotation_angle: float = 0.0,
) -> Any:
    """按页型参数重放裁剪链与局部增强后构造 2D MAP_2D 渲染快照。"""
    params = page_params(page)
    context = _map_context_for_crop(
        data_xy,
        coords,
        x_key=x_key,
        y_key=y_key,
        x_label=x_label,
        y_label=y_label,
        params=params,
        rotation_angle=rotation_angle,
    )
    regions = list(params.get("crop_regions") or [])
    if regions:
        replayed = replay_crop_regions(context, regions, rotation_angle=rotation_angle)
        if replayed.get("crop_empty"):
            raise ValueError("裁剪范围内没有有效数据。")
        context = dict(replayed)
    data_after = np.asarray(context["data"], dtype=np.float64)
    rect = dict(context.get("plot_logical_bounds") or {})
    x_low = int(rect.get("x_low", 0))
    x_up = int(rect.get("x_up", data_after.shape[0] - 1))
    y_low = int(rect.get("y_low", 0))
    y_up = int(rect.get("y_up", data_after.shape[1] - 1))
    x_values = np.asarray(context["coords"][x_key], dtype=np.float64)[x_low : x_up + 1]
    y_values = np.asarray(context["coords"][y_key], dtype=np.float64)[y_low : y_up + 1]
    if x_values.size != data_after.shape[0] or y_values.size != data_after.shape[1]:
        # 裁剪上下文返回的坐标可能是完整长度；按紧致量截取最后一段。
        x_values = np.asarray(context["coords"][x_key], dtype=np.float64)[: data_after.shape[0]] if x_values.size != data_after.shape[0] else x_values
        y_values = np.asarray(context["coords"][y_key], dtype=np.float64)[: data_after.shape[1]] if y_values.size != data_after.shape[1] else y_values
    meta_context = dict(context)
    meta_context["data"] = data_after
    normalised_coords = {
        role: np.asarray(context["coords"].get(role, np.arange(1, dtype=np.float64)), dtype=np.float64).copy()
        for role in SPATIAL_KEYS
    }
    normalised_coords[x_key] = x_values.copy()
    normalised_coords[y_key] = y_values.copy()
    meta_context["coords"] = normalised_coords
    meta_context["full_shape"] = tuple(
        int(normalised_coords[role].size) for role in SPATIAL_KEYS
    )
    meta_context["data_bounds"] = (
        0, int(normalised_coords["X"].size) - 1,
        0, int(normalised_coords["Y"].size) - 1,
        0, int(normalised_coords["E"].size) - 1,
    )
    x_role_final = x_role or (x_key if x_key in SPATIAL_KEYS else "X")
    y_role_final = y_role or (y_key if y_key in SPATIAL_KEYS else "Y")
    x_axis = common.make_axis_spec(
        x_role_final,
        x_values,
        label=x_label,
        unit=x_unit,
        flipped=bool(params.get("e_flipped", False)) if x_key == "E" else False,
    )
    y_axis = common.make_axis_spec(
        y_role_final,
        y_values,
        label=y_label,
        unit=y_unit,
        flipped=bool(params.get("e_flipped", False)) if y_key == "E" else False,
    )
    rotation = float(params.get("rotation_deg", rotation_angle) or 0.0)
    probe = common.build_map_snapshot(
        data_after,
        x_axis,
        y_axis,
        source_id=source_id,
        data_generation=data_generation,
        page_id=getattr(page, "page_id", None),
        rotation_deg=rotation,
        e_flipped=bool(params.get("e_flipped", False)),
        z_rotated=bool(params.get("z_rotated", False)),
        metadata=base_metadata,
    )
    metadata = integrate_metadata(
        params,
        probe.array.shape,
        context=meta_context,
        base=base_metadata,
        transpose_fields=True,
    )
    metadata.setdefault("source_plot_axes", {"x_key": x_key, "y_key": y_key})
    return common.build_map_snapshot(
        data_after,
        x_axis,
        y_axis,
        source_id=source_id,
        data_generation=data_generation,
        page_id=getattr(page, "page_id", None),
        rotation_deg=rotation,
        e_flipped=bool(params.get("e_flipped", False)),
        z_rotated=bool(params.get("z_rotated", False)),
        metadata=metadata,
    )


__all__ = [
    "build_curve_comparison_context",
    "build_edc_context",
    "build_energy_dos_context",
    "build_generic_curve_context",
    "build_generic_curves_context",
    "build_generic_map_context",
    "build_log_curve_context",
    "build_slice_dos_context",
    "compute_energy_dos_curve",
    "compute_second_derivative_map",
    "compute_slice_dos_curve",
    "context_from_snapshot",
    "normalize_derivative_axis",
    "recompute_slice_dos_frozen",
    "coords_from_snapshot",
    "render_map_from_context",
]
