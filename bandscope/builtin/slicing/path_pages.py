# -*- coding: utf-8 -*-
"""builtin:path_slice 页型提供者：2D 折线路径采样、预览叠加层与导出载荷。"""
from __future__ import annotations

import copy
import io
import logging
import re
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.contracts.canvas import Line2D, OverlayStyle, Text2D
from bandscope.contracts.persistence import ExportPayload
from bandscope.contracts.services import CORE_CANVAS
from bandscope.core.display_target import DisplayTarget
from bandscope.core.interval_binding import INTERVAL_KIND_TIME
from bandscope.core.path_slice import (
    PATH_DRAFT_KEY,
    PATH_NODES_KEY,
    PATH_SEGMENTS_KEY,
    PATH_SELECTED_KEY,
    PATH_SHOW_GUIDES_KEY,
    PATH_SHOW_LABELS_KEY,
    PATH_SLICE_PAGE_KIND,
    PATH_SOURCE_KEY,
    PATH_VIEWPORT_KEY,
    PathNode,
    PathSliceModel,
    common_segment_values,
)
from bandscope.core.slice_locator_scene import SliceLocatorScene
from bandscope.processing import display_transfer
from bandscope.processing.path_slice import MomentumCalibration, PathSliceSampler

from .common import (
    LAYER_PATH_GUIDES,
    PAGE_KIND_PATH_SLICE,
    axis_space_from_spec,
    capture_source_volume,
    crop_bounds_from_settings,
    find_axis_spec,
    locator_display,
    make_axis_spec,
    page_params,
    source_settings,
    time_interval_binding,
)
from .axis_pages import _SurfaceCompanionController, _safe_filename
from .render_support import (
    integrate_metadata,
    replay_crop_regions,
    rotate_volume_xy,
    rotation_valid_mask,
)


_PATH_TARGET_WRITABLE = ("levels", "colormap_range", "intensity_map")

_LOGGER = logging.getLogger(__name__)


def _path_display_target(page: Any, params: Mapping[str, Any]) -> DisplayTarget:
    """路径切片页的显示目标：当前选中分段的显示样式。"""

    model = PathSliceModel.from_params(params)
    page_id = str(getattr(page, "page_id", "") or "")
    target_id = f"{page_id}:segments"
    selected = list(model.selected)
    if not selected or model.segment_count <= 0:
        return DisplayTarget(
            style={},
            write=lambda _updates: {},
            editable=False,
            writable=_PATH_TARGET_WRITABLE,
            mixed=(),
            target_id=target_id,
        )
    common = common_segment_values(model.segments, selected)
    mixed = []
    levels = tuple(common.get(key) for key in ("black", "gray", "white"))
    if any(value is None for value in levels):
        mixed.extend(key for key in ("black", "gray", "white") if common.get(key) is None)
    colormap_range = (common.get("colormap_start"), common.get("colormap_end"))
    if any(value is None for value in colormap_range):
        mixed.extend(
            key for key in ("colormap_start", "colormap_end") if common.get(key) is None
        )
    intensity_map = common.get("intensity_map")
    if intensity_map is None:
        mixed.append("intensity_map")
    style: Dict[str, Any] = {
        "levels": levels,
        "colormap_range": colormap_range,
    }
    if intensity_map is not None:
        style["intensity_map"] = str(intensity_map)

    def write(updates: Mapping[str, Any], _model: PathSliceModel = model) -> Dict[str, Any]:
        if not isinstance(updates, Mapping) or not _model.selected:
            return {}
        for key, value in updates.items():
            if key == "levels":
                if isinstance(value, (list, tuple)) and len(value) == 3:
                    _model.update_selected(levels=tuple(float(item) for item in value))
            elif key == "colormap_range":
                if isinstance(value, (list, tuple)) and len(value) == 2:
                    _model.update_selected(
                        colormap_start=float(value[0]),
                        colormap_end=float(value[1]),
                    )
            elif key == "intensity_map":
                _model.update_selected(intensity_map=str(value))
        return {PATH_SEGMENTS_KEY: [segment.to_mapping() for segment in _model.segments]}

    return DisplayTarget(
        style=style,
        write=write,
        editable=True,
        writable=_PATH_TARGET_WRITABLE,
        mixed=tuple(mixed),
        target_id=target_id,
    )


def _segment_color_fields(model: PathSliceModel, sample: Any):
    """按分段样式生成 2D 画布 RGBA 协议所需的颜色坐标与不透明度通道。

    返回 ``(color, alpha)``，形状为采样方向的 ``(k, E)``；无法覆盖时返回 None。
    """

    intensity = np.asarray(getattr(sample, "intensity", ()), dtype=np.float64)
    if intensity.ndim != 2 or intensity.size == 0:
        return None
    color = np.zeros(intensity.shape, dtype=np.float64)
    alpha = np.zeros(intensity.shape, dtype=np.float64)
    covered = np.zeros(intensity.shape[0], dtype=bool)
    for item in getattr(sample, "segments", ()) or ():
        index = int(getattr(item, "index", -1))
        if not 0 <= index < len(model.segments):
            continue
        values = np.asarray(getattr(item, "intensity", ()), dtype=np.float64)
        if values.ndim != 2 or values.size == 0:
            continue
        style = model.segments[index]
        data_range = display_transfer.finite_minmax(values) or (0.0, 1.0)
        info = display_transfer.level_info(
            data_range,
            style.levels,
            colormap_range=(style.colormap_start, style.colormap_end),
        )
        normalized = display_transfer.normalized_color_samples(values, info)
        positions = display_transfer.mapped_positions(info, normalized)
        ramp = display_transfer.OPACITY_MAPS.get(
            str(style.intensity_map), display_transfer.OPACITY_MAPS["linear"]
        )
        mapped = np.interp(positions, np.linspace(0.0, 1.0, len(ramp)), ramp)
        mapped = display_transfer.colormap_positions(info, mapped)
        skip = 0 if index == 0 else 1
        mapped_use = mapped[skip:]
        finite_use = np.isfinite(values[skip:])
        column_slice = getattr(item, "column_slice", None)
        start_column = int(getattr(column_slice, "start", 0)) + skip
        stop_column = int(getattr(column_slice, "stop", 0))
        count = int(mapped_use.shape[0])
        if stop_column - start_column != count or stop_column > intensity.shape[0]:
            continue
        if stop_column <= start_column:
            continue
        color[start_column:stop_column, :] = np.where(finite_use, mapped_use, 0.0)
        alpha[start_column:stop_column, :] = finite_use.astype(np.float64)
        covered[start_column:stop_column] = True
    if not bool(covered.any()):
        return None
    return color, alpha


def _apply_segment_display_fields(
    metadata: Dict[str, Any],
    model: PathSliceModel,
    sample: Any,
    array_shape: Tuple[int, ...],
    k_trim: Tuple[int, int],
    e_trim: Tuple[int, int],
) -> None:
    """把分段样式映射写入元数据增强通道，供通用 2D 画布按 RGBA 绘制。"""

    fields = _segment_color_fields(model, sample)
    if fields is None:
        return
    color_full, alpha_full = fields
    k_rows, e_cols = color_full.shape
    k_lo = max(0, min(k_rows - 1, int(k_trim[0])))
    k_hi = max(0, min(k_rows - 1, int(k_trim[1])))
    e_lo = max(0, min(e_cols - 1, int(e_trim[0])))
    e_hi = max(0, min(e_cols - 1, int(e_trim[1])))
    if k_lo > k_hi:
        k_lo, k_hi = k_hi, k_lo
    if e_lo > e_hi:
        e_lo, e_hi = e_hi, e_lo
    color_img = np.ascontiguousarray(color_full[k_lo:k_hi + 1, e_lo:e_hi + 1].T)
    alpha_img = np.ascontiguousarray(alpha_full[k_lo:k_hi + 1, e_lo:e_hi + 1].T)
    if tuple(color_img.shape) != tuple(array_shape):
        return
    existing = metadata.get("enhancement")
    owners = None
    if isinstance(existing, Mapping) and existing.get("color") is not None and existing.get("alpha") is not None:
        if existing.get("regions"):
            merged_color = np.array(existing.get("color"), dtype=np.float64, copy=True)
            merged_alpha = np.array(existing.get("alpha"), dtype=np.float64, copy=True)
            if merged_color.shape != color_img.shape or merged_alpha.shape != alpha_img.shape:
                return
            owners = existing.get("owners")
            if owners is not None and tuple(np.shape(owners)) == color_img.shape:
                mask = np.asarray(owners) == 0
                merged_color[mask] = color_img[mask]
                merged_alpha[mask] = alpha_img[mask]
            updated = dict(existing)
            updated["color"] = merged_color
            updated["alpha"] = merged_alpha
            metadata["enhancement"] = updated
            metadata["local_enhancement"] = updated
            return
    result = {
        "color": color_img,
        "alpha": alpha_img,
        "owners": np.zeros(color_img.shape, dtype=np.int32),
        "regions": [],
        "active": False,
        "include_zero": False,
    }
    metadata["enhancement"] = result
    metadata["local_enhancement"] = result


def _path_locator_volume(page: Any, data: Any, params: Mapping[str, Any]):
    """路径页来源三维体（与采样同源的聚合 / 旋转 / 裁剪口径）。"""

    source = params.get(PATH_SOURCE_KEY)
    source_map = source if isinstance(source, Mapping) else {}
    frozen_3d = params.get("source_3d") if isinstance(params.get("source_3d"), Mapping) else {}
    source_page_id = source_map.get("source_page_id") or params.get("source_page_id")
    settings = source_settings(params)
    info = capture_source_volume(data, page, settings, source_page_id=source_page_id)
    volume = np.asarray(info["volume"], dtype=np.float64)
    coords = {
        role: np.array(info["coords"][role], dtype=np.float64, copy=True)
        for role in ("X", "Y", "E")
    }
    angle_raw = params.get("rotation_deg")
    if angle_raw is None:
        angle_raw = source_map.get("rotation_deg", source_map.get("rotation_angle"))
    if angle_raw is None:
        angle_raw = frozen_3d.get("rotation_deg", frozen_3d.get("rotation_angle", 0.0))
    try:
        source_rotation = float(angle_raw or 0.0)
    except (TypeError, ValueError):
        source_rotation = 0.0
    if abs(source_rotation) >= 1e-6 and volume.ndim == 3:
        volume = np.ascontiguousarray(rotate_volume_xy(volume, source_rotation), dtype=np.float64)
    else:
        source_rotation = 0.0
    valid = np.isfinite(volume)
    if abs(source_rotation) >= 1e-6 and volume.ndim == 3:
        valid &= np.broadcast_to(
            rotation_valid_mask(volume.shape, source_rotation), volume.shape
        )
    crop = crop_bounds_from_settings(settings, volume.shape)
    if crop is not None and volume.ndim == 3:
        (x0, x1), (y0, y1), (e0, e1) = crop
        mask = np.zeros(volume.shape, dtype=bool)
        mask[x0:x1 + 1, y0:y1 + 1, e0:e1 + 1] = True
        valid &= mask

    def _view_of(region: Any) -> str:
        if isinstance(region, Mapping):
            return str(region.get("view") or "")
        return str(getattr(region, "view", "") or "")

    source_regions = list(source_map.get("crop_regions") or []) + list(
        frozen_3d.get("crop_regions") or []
    )
    page_regions = list(params.get("crop_regions") or [])
    regions_3d = [r for r in source_regions if _view_of(r) == "3d"] + [
        r for r in page_regions if _view_of(r) == "3d"
    ]
    if regions_3d and volume.ndim == 3:
        source_shape = tuple(int(size) for size in volume.shape)
        ctx_3d = {
            "view": "3d",
            "data": volume,
            "coords": {role: coords[role].copy() for role in ("X", "Y", "E")},
            "full_shape": source_shape,
            "data_bounds": (
                0, source_shape[0] - 1, 0, source_shape[1] - 1, 0, source_shape[2] - 1
            ),
            "rotation_angle": source_rotation,
            "crop_empty": not bool(np.any(valid)) if volume.size else True,
        }
        if abs(source_rotation) >= 1e-6:
            ctx_3d["spatial_valid_mask"] = np.broadcast_to(
                rotation_valid_mask(volume.shape, source_rotation), volume.shape
            ).copy()
        replayed = replay_crop_regions(ctx_3d, regions_3d, rotation_angle=source_rotation)
        if replayed.get("crop_empty"):
            return None
        if str(replayed.get("view")) == "3d":
            bounds = replayed.get("data_bounds") or ctx_3d["data_bounds"]
            data_compact = np.asarray(replayed["data"], dtype=np.float64)
            embedded = np.full(source_shape, np.nan, dtype=np.float64)
            slices = tuple(
                slice(int(bounds[2 * axis]), int(bounds[2 * axis + 1]) + 1)
                for axis in range(3)
            )
            try:
                embedded[slices] = data_compact
            except ValueError:
                embedded = np.full(source_shape, np.nan, dtype=np.float64)
            volume = embedded
            valid = np.isfinite(volume)
            if crop is not None:
                valid &= mask
    if volume.ndim != 3 or volume.size == 0:
        return None
    if abs(source_rotation) >= 1e-6 or crop is not None or regions_3d:
        volume = np.where(valid, volume, np.nan).astype(np.float64, copy=False)
    return volume, coords, info, settings, source_rotation


def _calibration_from_info(coords, axis_specs) -> MomentumCalibration:
    x_spec = axis_specs.get("X")
    y_spec = axis_specs.get("Y")
    x_unit = getattr(x_spec, "unit", "") or None
    y_unit = getattr(y_spec, "unit", "") or None
    return MomentumCalibration.create(
        coords["X"],
        coords["Y"],
        x_source="file" if x_unit else "index",
        y_source="file" if y_unit else "index",
        x_unit=x_unit,
        y_unit=y_unit,
    )


def _path_segment_range_entries(sample: Any) -> list[dict[str, Any]]:
    """把采样段范围转换成持久化摘要；外部采样器可能不提供 start_k/end_k。"""
    k_values = np.asarray(getattr(sample, "k", ()), dtype=np.float64).reshape(-1)
    entries: list[dict[str, Any]] = []
    for item in getattr(sample, "segments", ()) or ():
        column_slice = getattr(item, "column_slice", None)
        start = int(getattr(column_slice, "start", 0) or 0)
        stop = int(getattr(column_slice, "stop", 0) or 0)
        start_k = getattr(item, "start_k", None)
        end_k = getattr(item, "end_k", None)
        if (start_k is None or end_k is None) and k_values.size:
            last = int(k_values.size - 1)
            if start_k is None:
                start_k = float(k_values[min(max(start, 0), last)])
            if end_k is None:
                end_k = float(k_values[min(max(stop - 1, 0), last)])
        entries.append(
            {
                "index": int(getattr(item, "index", len(entries))),
                "start": start,
                "stop": stop,
                "start_k": float(start_k) if start_k is not None else 0.0,
                "end_k": float(end_k) if end_k is not None else 0.0,
            }
        )
    return entries


def _normalize_path_region_axis(name: Any) -> str:
    text = str(name or "").strip()
    upper = text.upper()
    if upper in ("X", "Y", "E"):
        return upper
    if upper in ("K", "KX", "KY"):
        return "X"
    return upper or text


def _normalize_path_2d_regions(regions: Sequence[Any]) -> list:
    """把历史路径页 2D 裁剪区轴名（K,E）映射到整页上下文轴名（X,E）。"""
    normalized = []
    for region in regions or ():
        if isinstance(region, Mapping):
            payload = dict(region)
            axes = tuple(_normalize_path_region_axis(item) for item in (payload.get("axes") or ()))
            if axes:
                payload["axes"] = axes
            normalized.append(payload)
        elif hasattr(region, "axes"):
            axes = tuple(_normalize_path_region_axis(item) for item in region.axes)
            if axes != tuple(region.axes):
                from dataclasses import replace as _replace

                region = _replace(region, axes=axes)
            normalized.append(region)
        else:
            normalized.append(region)
    return normalized


def _clamp_path_region_logical_bounds(region: Any, nk: int, ne: int) -> Any:
    """把页级 2D 裁剪区的逻辑边界夹持到整页网格内并记录日志，避免子页渲染失败。"""
    is_mapping = isinstance(region, Mapping)
    axes = tuple(
        _normalize_path_region_axis(item)
        for item in (
            region.get("axes") if is_mapping else getattr(region, "axes", ())
        ) or ()
    )
    logical = region.get("logical_bounds") if is_mapping else getattr(region, "logical_bounds", None)
    if logical is None:
        return region
    try:
        values = [int(item) for item in logical]
    except (TypeError, ValueError):
        return region
    if len(values) != 2 * len(axes):
        return region
    sizes = {"X": int(nk), "Y": 1, "E": int(ne)}
    clamped = []
    changed = False
    for index, axis in enumerate(axes):
        limit = max(int(sizes.get(axis, 1)) - 1, 0)
        low = min(max(0, values[2 * index]), limit)
        high = min(max(0, values[2 * index + 1]), limit)
        if low > high:
            low, high = high, low
        if (low, high) != (values[2 * index], values[2 * index + 1]):
            changed = True
        clamped.extend((low, high))
    if not changed:
        return region
    _LOGGER.warning(
        "路径页 2D 裁剪区逻辑边界越界，已夹持到整页网格：axes=%s %s -> %s",
        axes,
        tuple(values),
        tuple(clamped),
    )
    if is_mapping:
        payload = dict(region)
        payload["logical_bounds"] = tuple(clamped)
        return payload
    if hasattr(region, "logical_bounds"):
        from dataclasses import replace as _replace

        return _replace(region, logical_bounds=tuple(clamped))
    return region


def _write_replayed_sample_intensity(
    sample: Any,
    data_xy: Any,
    k_trim: Tuple[int, int],
    e_trim: Tuple[int, int],
) -> Any:
    """把页级 2D 裁剪/置空重放结果写回完整采样强度并重建各分段强度。

    这样置空产生的 NaN 才会进入分段 RGBA（`_apply_segment_display_fields`）。
    """
    try:
        k_lo, k_hi = sorted((int(k_trim[0]), int(k_trim[1])))
        e_lo, e_hi = sorted((int(e_trim[0]), int(e_trim[1])))
        full_int = np.array(getattr(sample, "intensity", ()), dtype=np.float64, copy=True)
        replayed = np.asarray(data_xy, dtype=np.float64)
        if full_int.ndim != 2 or full_int[k_lo:k_hi + 1, e_lo:e_hi + 1].shape != replayed.shape:
            _LOGGER.warning(
                "写回路径页 2D 裁剪/置空强度失败：形状不匹配（file_shape=%s, trim_k=%s, trim_e=%s, replay_shape=%s）",
                full_int.shape,
                k_trim,
                e_trim,
                replayed.shape,
            )
            return sample
        full_int[k_lo:k_hi + 1, e_lo:e_hi + 1] = replayed
        seg_list = []
        for seg in getattr(sample, "segments", ()) or ():
            column_slice = getattr(seg, "column_slice", None)
            seg_int = full_int[column_slice, :] if column_slice is not None else getattr(seg, "intensity", ())
            seg_list.append(
                type(seg)(**{**seg.__dict__, "intensity": seg_int})
                if hasattr(seg, "__dict__")
                else seg
            )
        if hasattr(sample, "__dict__"):
            return type(sample)(
                **{**sample.__dict__, "intensity": full_int, "segments": tuple(seg_list)}
            )
    except Exception:
        _LOGGER.warning("写回路径页 2D 裁剪/置空强度失败", exc_info=True)
    return sample


def compute_path_model(
    page,
    data,
    sampler: PathSliceSampler,
    *,
    cancel: Any = None,
    sampler_catalog: Any = None,
    snapshot_resolver: Any = None,
    denoise_pipeline: Any = None,
):
    """按页面参数采样路径切片；返回 (snapshot, sample, model, meta)。"""
    params = page_params(page)
    model = PathSliceModel.from_params(params)
    model.validate()
    source = params.get(PATH_SOURCE_KEY)
    source_map = source if isinstance(source, Mapping) else {}
    frozen_3d = params.get("source_3d") if isinstance(params.get("source_3d"), Mapping) else {}
    source_page_id = source_map.get("source_page_id") or params.get("source_page_id")
    settings = source_settings(params)
    info = capture_source_volume(
        data, page, settings, source_page_id=source_page_id,
        snapshot_resolver=snapshot_resolver if "volume_recipe" in source_map else None,
    )
    volume = np.asarray(info["volume"], dtype=np.float64)
    coords = {role: np.asarray(info["coords"][role], dtype=np.float64) for role in ("X", "Y", "E")}
    axis_specs = info["axis_specs"]
    angle_raw = params.get("rotation_deg")
    if angle_raw is None:
        angle_raw = source_map.get("rotation_deg", source_map.get("rotation_angle"))
    if angle_raw is None:
        angle_raw = frozen_3d.get("rotation_deg", frozen_3d.get("rotation_angle", 0.0))
    try:
        source_rotation = float(angle_raw or 0.0)
    except (TypeError, ValueError):
        source_rotation = 0.0
    if abs(source_rotation) >= 1e-6 and volume.ndim == 3:
        volume = np.ascontiguousarray(rotate_volume_xy(volume, source_rotation), dtype=np.float64)
    valid = np.isfinite(volume)
    if abs(source_rotation) >= 1e-6 and volume.ndim == 3:
        valid &= np.broadcast_to(
            rotation_valid_mask(volume.shape, source_rotation), volume.shape
        )
    crop = crop_bounds_from_settings(settings, volume.shape)
    if crop is not None:
        (x0, x1), (y0, y1), (e0, e1) = crop
        mask = np.zeros(volume.shape, dtype=bool)
        mask[x0:x1 + 1, y0:y1 + 1, e0:e1 + 1] = True
        valid &= mask

    def _view_of(region: Any) -> str:
        if isinstance(region, Mapping):
            return str(region.get("view") or "")
        return str(getattr(region, "view", "") or "")

    source_regions = list(source_map.get("crop_regions") or []) + list(
        frozen_3d.get("crop_regions") or []
    )
    page_regions = list(params.get("crop_regions") or [])
    regions_3d = [r for r in source_regions if _view_of(r) == "3d"] + [
        r for r in page_regions if _view_of(r) == "3d"
    ]
    regions_2d = [r for r in page_regions if _view_of(r) != "3d"]
    source_shape = tuple(int(size) for size in volume.shape)
    if regions_3d and volume.ndim == 3:
        rotation_3d = source_rotation
        ctx_3d = {
            "view": "3d",
            "data": volume,
            "coords": {role: coords[role].copy() for role in ("X", "Y", "E")},
            "full_shape": source_shape,
            "data_bounds": (
                0, source_shape[0] - 1, 0, source_shape[1] - 1, 0, source_shape[2] - 1
            ),
            "rotation_angle": rotation_3d,
            "crop_empty": not bool(np.any(np.isfinite(volume))) if volume.size else True,
        }
        if abs(rotation_3d) >= 1e-6:
            ctx_3d["spatial_valid_mask"] = np.broadcast_to(
                rotation_valid_mask(volume.shape, rotation_3d), volume.shape
            ).copy()
            ctx_3d["crop_empty"] = not bool(np.any(np.isfinite(volume)))
        replayed = replay_crop_regions(ctx_3d, regions_3d, rotation_angle=rotation_3d)
        if replayed.get("crop_empty"):
            raise ValueError("裁剪范围内没有有效数据。")
        if str(replayed.get("view")) == "3d":
            bounds = replayed.get("data_bounds") or ctx_3d["data_bounds"]
            data_compact = np.asarray(replayed["data"], dtype=np.float64)
            embedded = np.full(source_shape, np.nan, dtype=np.float64)
            slices = tuple(
                slice(int(bounds[2 * axis]), int(bounds[2 * axis + 1]) + 1)
                for axis in range(3)
            )
            try:
                embedded[slices] = data_compact
            except ValueError:
                embedded = np.full(source_shape, np.nan, dtype=np.float64)
            volume = embedded
            valid = np.isfinite(volume)
            if crop is not None:
                valid &= mask
    energy_flags = valid.any(axis=(0, 1))
    energy_indices = np.flatnonzero(energy_flags)
    if energy_indices.size == 0:
        raise ValueError("来源范围内没有有效的能量数据。")
    e0, e1 = int(energy_indices[0]), int(energy_indices[-1])
    volume = volume[:, :, e0:e1 + 1]
    valid = valid[:, :, e0:e1 + 1]
    energy = coords["E"][e0:e1 + 1]
    calibration = _calibration_from_info(coords, axis_specs)
    if cancel is not None:
        try:
            cancel.raise_if_cancelled()
        except Exception:
            raise
    source_key = (
        str(source_page_id or getattr(page, "page_id", "")),
        int(info["data_generation"]),
        str(getattr(page, "page_id", "")),
        str(info["aggregation"]),
        info["frame_index"],
        tuple(info["time_range"]) if info["time_range"] is not None else None,
        crop,
        repr(regions_3d),
        repr(regions_2d),
        round(float(source_rotation), 6),
        e0,
        e1,
    )
    requested_sampler_id = str(params.get("sampler_id") or "").strip()
    if requested_sampler_id and requested_sampler_id != "builtin.slicing:linear" and sampler_catalog is not None:
        units_map = {
            role: str(getattr(axis_specs.get(role), "unit", "") or "")
            for role in ("X", "Y", "E")
        }
        req = sampler_catalog.build_request(
            volume,
            {"X": coords["X"], "Y": coords["Y"], "E": energy},
            units_map,
            model.nodes,
            thickness=float(params.get("thickness", 0.0) or 0.0),
            interval=params.get("axis_interval") if isinstance(params.get("axis_interval"), Mapping) else None,
            frame_index=info.get("frame_index"),
            time_interval=params.get("time_interval") if isinstance(params.get("time_interval"), Mapping) else None,
            params=params.get("sampler_params") if isinstance(params.get("sampler_params"), Mapping) else {},
            sampler_id=requested_sampler_id,
        )
        sample = sampler_catalog.sample(req, sampler_id=requested_sampler_id, cancel=cancel)
    else:
        sample = sampler.sample(
            volume, energy, model, calibration,
            source_key=source_key, valid_mask=valid,
        )
    intensity = np.asarray(sample.intensity, dtype=np.float64)
    base_k = np.asarray(sample.k, dtype=np.float64)
    base_e = np.asarray(sample.energy, dtype=np.float64)
    k_role = "K"
    e_role = "E"

    def _axis_spec_for(role, values, *, label, unit, flipped=False):
        return make_axis_spec(role, values, label=label, unit=unit, flipped=flipped)

    k_axis = _axis_spec_for(
        k_role, base_k,
        label="k" if calibration.calibrated else "k (index)",
        unit=calibration.unit,
    )
    e_spec = axis_specs.get("E")
    e_flipped = bool(params.get("e_flipped", False) or source_map.get("display_e_flip", False))
    rotation_deg = float(
        params.get("rotation_deg", source_rotation)
        if params.get("rotation_deg", source_rotation) is not None
        else source_rotation
    ) or 0.0
    z_rotated = bool(params.get("z_rotated", False))
    e_axis = _axis_spec_for(
        e_role, base_e,
        label=getattr(e_spec, "label", None) or "E",
        unit=getattr(e_spec, "unit", "") or "",
        flipped=e_flipped,
    )
    data_xy = np.asarray(intensity, dtype=np.float64)
    k_values = base_k
    e_values = base_e
    context_2d: Dict[str, Any] = {
        "view": "2d",
        "data": data_xy,
        "coords": {k_role: k_values.copy(), e_role: e_values.copy()},
        "full_shape": (int(k_values.size), int(e_values.size), 1),
        "data_bounds": (0, max(int(k_values.size) - 1, 0), 0, max(int(e_values.size) - 1, 0), 0, 0),
        "plot_axes": {
            "x_key": k_role,
            "y_key": e_role,
            "x_label": "k",
            "y_label": "E",
        },
        "plot_logical_bounds": {
            "x_low": 0,
            "x_up": max(int(k_values.size) - 1, 0),
            "y_low": 0,
            "y_up": max(int(e_values.size) - 1, 0),
        },
        "slice_info": {"axis": 0, "index": 0},
        "rotation_angle": rotation_deg,
        "e_flip": e_flipped,
        "crop_empty": not bool(np.any(np.isfinite(data_xy))) if data_xy.size else True,
    }
    k_full = np.array(base_k, dtype=np.float64, copy=True)
    e_full = np.array(base_e, dtype=np.float64, copy=True)
    k_trim = (0, max(int(np.asarray(sample.intensity).shape[0]) - 1, 0))
    e_trim = (0, max(int(np.asarray(sample.intensity).shape[1]) - 1, 0))
    if regions_2d:
        # 页级 2D 裁剪区以整页采样网格为坐标，重放角度固定 0.0（路径页法向 Y 轴只有 1 点）。
        full_replay_context: Dict[str, Any] = {
            "view": "2d",
            "data": np.asarray(data_xy, dtype=np.float64),
            "coords": {
                "X": k_full.copy(),
                "Y": np.zeros(1, dtype=np.float64),
                "E": e_full.copy(),
            },
            "full_shape": (int(k_full.size), 1, int(e_full.size)),
            "data_bounds": (
                0,
                max(int(k_full.size) - 1, 0),
                0,
                0,
                0,
                max(int(e_full.size) - 1, 0),
            ),
            "plot_axes": {
                "x_key": "X",
                "y_key": "E",
                "x_label": "k",
                "y_label": "E",
            },
            "plot_logical_bounds": {
                "x_low": 0,
                "x_up": max(int(k_full.size) - 1, 0),
                "y_low": 0,
                "y_up": max(int(e_full.size) - 1, 0),
            },
            "slice_info": {"axis": 1, "index": 0},
            "rotation_angle": 0.0,
            "e_flip": e_flipped,
            "crop_empty": not bool(np.any(np.isfinite(data_xy))) if data_xy.size else True,
        }
        normalized_regions = [
            _clamp_path_region_logical_bounds(region, int(k_full.size), int(e_full.size))
            for region in _normalize_path_2d_regions(regions_2d)
        ]

        def _region_operation(region: Any) -> str:
            if isinstance(region, Mapping):
                return str(region.get("operation") or "crop")
            return str(getattr(region, "operation", "crop") or "crop")

        has_erase = any(_region_operation(region) == "erase" for region in normalized_regions)
        if has_erase:
            # 先只看裁剪操作：本来就没有有效数据（而不是置空清空剩余数据）仍应报错。
            crop_only_regions = [
                region for region in normalized_regions if _region_operation(region) != "erase"
            ]
            precheck = replay_crop_regions(
                full_replay_context, crop_only_regions, rotation_angle=0.0
            )
            if precheck.get("crop_empty"):
                raise ValueError("裁剪范围内没有有效数据。")
        replayed_2d = replay_crop_regions(
            full_replay_context, normalized_regions, rotation_angle=0.0
        )
        if replayed_2d.get("crop_empty") and not has_erase:
            raise ValueError("裁剪范围内没有有效数据。")
        data_xy = np.asarray(replayed_2d["data"], dtype=np.float64)
        bounds = dict(replayed_2d.get("plot_logical_bounds") or {})
        x_lo = int(bounds.get("x_low", 0))
        x_hi = int(bounds.get("x_up", k_full.size - 1))
        y_lo = int(bounds.get("y_low", 0))
        y_hi = int(bounds.get("y_up", e_full.size - 1))
        k_trim = (int(x_lo), int(x_hi))
        e_trim = (int(y_lo), int(y_hi))
        k_values = np.array(k_full[x_lo: x_hi + 1], dtype=np.float64, copy=True)
        e_values = np.array(e_full[y_lo: y_hi + 1], dtype=np.float64, copy=True)
        # 置空/裁剪后的分段强度必须来自重放结果，NaN 才能进入分段 RGBA。
        sample = _write_replayed_sample_intensity(sample, data_xy, k_trim, e_trim)
        context_2d = dict(
            context_2d,
            data=data_xy,
            coords={k_role: k_values.copy(), e_role: e_values.copy()},
            full_shape=(int(k_values.size), int(e_values.size), 1),
            data_bounds=(0, max(int(k_values.size) - 1, 0), 0, max(int(e_values.size) - 1, 0), 0, 0),
            plot_logical_bounds={"x_low": 0, "x_up": max(int(k_values.size) - 1, 0), "y_low": 0, "y_up": max(int(e_values.size) - 1, 0)},
            crop_empty=bool(replayed_2d.get("crop_empty")) if data_xy.size else True,
        )
        k_axis = _axis_spec_for(
            k_role, k_values,
            label="k" if calibration.calibrated else "k (index)",
            unit=calibration.unit,
        )
        e_axis = _axis_spec_for(
            e_role, e_values,
            label=getattr(e_spec, "label", None) or "E",
            unit=getattr(e_spec, "unit", "") or "",
            flipped=e_flipped,
        )
    viewport = model.viewport
    display_k = np.asarray(k_values, dtype=np.float64)
    display_e = np.asarray(e_values, dtype=np.float64)
    array = np.ascontiguousarray(np.asarray(data_xy, dtype=np.float64).T)
    from bandscope.contracts.data import DataKind, DataScope, DataSnapshot
    base_metadata = {
        "path_nodes": [node.to_mapping() for node in model.nodes],
        "path_node_k": [float(v) for v in sample.node_k],
        "path_segments": [style.to_mapping() for style in model.segments],
        "path_segment_ranges": _path_segment_range_entries(sample),
        "path_k_full": [float(v) for v in k_full],
        "path_e_full": [float(v) for v in e_full],
        "path_k_trim": [int(k_trim[0]), int(k_trim[1])],
        "path_e_trim": [int(e_trim[0]), int(e_trim[1])],
        "path_selected": list(model.selected),
        "path_show_guides": bool(model.show_guides),
        "path_show_labels": bool(model.show_labels),
        "path_viewport": list(viewport) if viewport is not None else None,
        "path_calibrated": bool(calibration.calibrated),
        "path_k_unit": str(calibration.unit),
        # 1.x 路径切片通用 2D 显示提示（无数值横轴刻度、横轴下方点名、视口窗口）。
        "hide_x_ticks": True,
        "x_label_pad": 22 if model.show_labels else 8,
        "x_axis_labels": (
            [(float(pos), str(node.label)) for pos, node in zip(sample.node_k, model.nodes)]
            if model.show_labels
            else []
        ),
        "x_viewport": (
            [float(viewport[0]), float(viewport[1])]
            if viewport is not None and len(viewport) == 2
            else None
        ),
        "aggregation": info["aggregation"],
        "frame_index": info["frame_index"],
        "time_range": list(info["time_range"]) if info["time_range"] is not None else None,
        "crop_regions_applied": len(regions_3d) + len(regions_2d),
    }
    # 在色阶/局部增强/分段样式计算之前应用本页 2D 去噪，确保调色阶与导出均基于去噪后数据
    if denoise_pipeline is not None:
        apply_fn = getattr(denoise_pipeline, "apply_page_transform", None)
        pid = str(getattr(page, "page_id", "") or "")
        if callable(apply_fn) and pid:
            try:
                probe = DataSnapshot(
                    scope=DataScope.DISPLAYED_CURRENT,
                    kind=DataKind.MAP_2D,
                    source_id=str(info["source_id"] or ""),
                    array=array,
                    axes=(k_axis, e_axis),
                    data_generation=int(info["data_generation"] or 0),
                    page_id=pid,
                    e_flipped=e_flipped,
                    rotation_deg=rotation_deg,
                    z_rotated=z_rotated,
                    metadata=dict(base_metadata),
                )
                transformed = apply_fn(pid, probe)
                if transformed is not None and getattr(transformed, "array", None) is not None:
                    d_arr = np.asarray(transformed.array, dtype=np.float64)
                    if d_arr.shape == array.shape:
                        array = np.ascontiguousarray(d_arr)
                        data_xy = np.ascontiguousarray(array.T)
                        context_2d = dict(context_2d, data=data_xy)
                        t_meta = getattr(transformed, "metadata", None)
                        if isinstance(t_meta, Mapping):
                            if "page_denoise_applied_id" in t_meta:
                                base_metadata["page_denoise_applied_id"] = t_meta["page_denoise_applied_id"]
                            if "denoise_execution" in t_meta:
                                base_metadata["denoise_execution"] = copy.deepcopy(t_meta["denoise_execution"])
                        # 同步更新分段渲染用的 intensity，使分段色阶也基于去噪后数据
                        try:
                            k_lo, k_hi = sorted((int(k_trim[0]), int(k_trim[1])))
                            e_lo, e_hi = sorted((int(e_trim[0]), int(e_trim[1])))
                            full_int = np.array(getattr(sample, "intensity", ()), dtype=np.float64, copy=True)
                            if full_int.ndim == 2 and full_int[k_lo:k_hi + 1, e_lo:e_hi + 1].shape == data_xy.shape:
                                full_int[k_lo:k_hi + 1, e_lo:e_hi + 1] = data_xy
                                seg_list = []
                                for seg in getattr(sample, "segments", ()) or ():
                                    cs = getattr(seg, "column_slice", None)
                                    seg_int = full_int[cs, :] if cs is not None else getattr(seg, "intensity", ())
                                    seg_list.append(type(seg)(**{**seg.__dict__, "intensity": seg_int}) if hasattr(seg, "__dict__") else seg)
                                sample = type(sample)(**{**sample.__dict__, "intensity": full_int, "segments": tuple(seg_list)}) if hasattr(sample, "__dict__") else sample
                        except Exception:
                            pass
            except Exception:
                pass
    metadata = integrate_metadata(
        params,
        array.shape,
        context=context_2d,
        base=base_metadata,
        transpose_fields=True,
    )
    _apply_segment_display_fields(metadata, model, sample, tuple(array.shape), k_trim, e_trim)
    metadata.setdefault("rotation_deg", float(rotation_deg))
    metadata["rotation_applied"] = bool(source_rotation)
    snapshot = DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.MAP_2D,
        source_id=str(info["source_id"] or ""),
        array=array,
        axes=(k_axis, e_axis),
        data_generation=int(info["data_generation"] or 0),
        page_id=getattr(page, "page_id", None),
        e_flipped=e_flipped,
        rotation_deg=rotation_deg,
        z_rotated=z_rotated,
        metadata=metadata,
    )
    meta = {
        "source_info": info,
        "calibration": calibration,
        "k": display_k,
        "energy": display_e,
        "intensity": array,
    }
    return snapshot, sample, model, meta


class PathPageController(_SurfaceCompanionController):
    """路径切片页的伴随控制器：经公开叠加层绘制竖虚线与点名。"""

    def __init__(self, view_id: str, page: Any, ctx: Any, provider: "PathSliceProvider") -> None:
        super().__init__(view_id, page)
        self._ctx = ctx
        self._provider = provider
        self.page_id = str(getattr(page, "page_id", "") or "")
        self._layer = None
        self._disposed = False

    def _layer_handle(self):
        if self._disposed:
            return None
        if self._layer is not None:
            return self._layer
        if self._ctx is None:
            return None
        try:
            canvas = self._ctx.get_service(CORE_CANVAS, required=False)
        except Exception:
            canvas = None
        if canvas is None:
            return None
        try:
            self._layer = canvas.acquire_overlay_layer(self.view_id, LAYER_PATH_GUIDES, z_order=72)
        except Exception:
            self._layer = None
        return self._layer

    def sync_overlay(self, sample=None, model=None) -> None:
        if self._disposed:
            return
        if sample is None or model is None:
            sample, model = self._provider.latest(self.page_id)
        if sample is None or model is None:
            layer = self._layer_handle()
            if layer is not None:
                try:
                    layer.clear()
                except Exception:
                    pass
            return
        layer = self._layer_handle()
        if layer is None:
            return
        import bandscope.ui.theme as theme

        energy = np.asarray(sample.energy, dtype=np.float64)
        if energy.size == 0:
            return
        e_low = float(np.min(energy))
        e_high = float(np.max(energy))
        items = []
        line_style = OverlayStyle(
            color=str(theme.TEXT_2), alpha=0.72, line_width=0.8, line_style="dashed", z_order=72,
        )
        positions = np.asarray(sample.node_k, dtype=np.float64)
        if model.show_guides:
            for index, position in enumerate(positions):
                items.append(
                    Line2D(
                        id=f"path-guide:{index}",
                        start=(float(position), e_low),
                        end=(float(position), e_high),
                        style=line_style,
                    )
                )
        try:
            layer.set_items(items)
        except Exception:
            pass

    def on_page_updated(self, page: Any) -> None:
        self.page = page
        self.sync_overlay()

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self.disposed += 1
        layer = self._layer
        self._layer = None
        if layer is not None:
            try:
                layer.release()
            except Exception:
                pass
        try:
            self._provider.drop_controller(self.view_id)
        except Exception:
            pass


class PathSliceProvider:
    """builtin:path_slice 页型提供者。"""

    page_kind = PAGE_KIND_PATH_SLICE
    display_name = "路径切片"
    requires_source = True
    can_duplicate = True
    surface_kind = "2d"
    export_formats = ("npz",)
    owner_plugin_id = "builtin.slicing"
    context_menu_anchors = ("anchor:ctx.selection",)

    def __init__(self, *, sampler_catalog=None, denoise_provider=None, snapshot_resolver=None) -> None:
        self._snapshot_resolver = snapshot_resolver
        self.sampler = PathSliceSampler()
        self.sampler_catalog = sampler_catalog
        self._denoise_provider = denoise_provider
        self.compute_calls = []
        self._samples: Dict[str, Tuple[Any, Any]] = {}
        self._controllers: Dict[str, PathPageController] = {}

    def _denoise_service(self) -> Any:
        provider = self._denoise_provider
        if callable(provider):
            try:
                return provider()
            except Exception:
                return None
        return provider

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: Any) -> Dict[str, Any]:
        params = copy.deepcopy(dict(init_args.get("params") or {}))
        model = PathSliceModel.from_params(params)
        model.write_params(params)
        params.setdefault(PATH_DRAFT_KEY, [])
        if not isinstance(params.get(PATH_SOURCE_KEY), Mapping):
            params[PATH_SOURCE_KEY] = {
                "source_page_id": str(init_args.get("parent_page_id") or ""),
            }
        return params

    def compute_analysis_snapshot(self, page, data, cancel=None):
        """重放冻结的路径，不更新父页的采样缓存、分段控件和标记。"""
        snapshot, _, _, _ = compute_path_model(
            page, data, PathSliceSampler(), cancel=cancel, sampler_catalog=self.sampler_catalog,
            snapshot_resolver=self._snapshot_resolver,
        )
        return snapshot

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> Any:
        page_id = str(getattr(page, "page_id", "") or "")
        self.compute_calls.append(page_id)
        snapshot, sample, model, _meta = compute_path_model(
            page,
            data,
            self.sampler,
            cancel=cancel,
            sampler_catalog=self.sampler_catalog,
            snapshot_resolver=self._snapshot_resolver,
            denoise_pipeline=self._denoise_service(),
        )
        self._samples[page_id] = (sample, model)
        for controller in list(self._controllers.values()):
            if getattr(controller, "page_id", "") == page_id:
                try:
                    controller.sync_overlay(sample, model)
                except Exception:
                    pass
        return snapshot

    def latest(self, page_id: str):
        entry = self._samples.get(str(page_id or ""))
        if entry is None:
            return None, None
        return entry

    def create_view_controller(self, view_id: str, page: Any, parent_widget: Any, ctx: Any):
        controller = PathPageController(view_id, page, ctx, self)
        self._controllers[str(view_id)] = controller
        sample, model = self.latest(str(getattr(page, "page_id", "") or ""))
        if sample is not None:
            controller.sync_overlay(sample, model)
        return controller

    def drop_controller(self, view_id: str) -> None:
        self._controllers.pop(str(view_id), None)

    def clear(self) -> None:
        self.sampler.clear()
        self._samples.clear()
        self._controllers.clear()

    def display_target(self, page: Any) -> Optional[DisplayTarget]:
        """可选协议：路径页当前选中分段的显示样式读写目标。"""

        return _path_display_target(page, page_params(page))

    def interval_binding(self, page: Any, axes: Any, *, kind: str):
        """可选协议：路径页只绑定来源时间轴（无轴积分区间）。"""

        if kind == INTERVAL_KIND_TIME:
            return time_interval_binding(page_params(page), tuple(axes or ()))
        return None

    def slice_locator_scene(self, page: Any, data: Any) -> Optional[SliceLocatorScene]:
        """可选协议：路径切片页与 1.x 一致，不显示三维缩略定位器。"""

        return None

    def serialize_page(self, page: Any) -> Dict[str, Any]:
        return copy.deepcopy(page_params(page))

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        return copy.deepcopy(dict(payload or {}))

    def export_payload(self, page: Any, format_id: str, data: Any) -> ExportPayload:
        if str(format_id) != "npz":
            raise ValueError(f"不支持的导出格式：{format_id!r}")
        snapshot, sample, model, meta = compute_path_model(
            page, data, self.sampler, sampler_catalog=self.sampler_catalog,
            snapshot_resolver=self._snapshot_resolver,
            denoise_pipeline=self._denoise_service(),
        )
        calibration = meta["calibration"]
        buffer = io.BytesIO()
        np.savez(
            buffer,
            k=np.asarray(snapshot.axes[0].values, dtype=np.float64),
            E=np.asarray(snapshot.axes[1].values, dtype=np.float64),
            intensity=np.asarray(snapshot.array.T, dtype=np.float32),
            source_id=np.asarray([snapshot.source_id]),
            page_id=np.asarray([snapshot.page_id]),
            data_generation=np.asarray([snapshot.data_generation]),
            E_unit=np.asarray([snapshot.axes[1].unit]),
            path_k_trim=np.asarray(snapshot.metadata["path_k_trim"], dtype=np.int32),
            path_e_trim=np.asarray(snapshot.metadata["path_e_trim"], dtype=np.int32),
            path_nodes=np.asarray([[node.x, node.y] for node in model.nodes], dtype=np.float64),
            path_node_names=np.asarray([node.label for node in model.nodes]),
            path_node_k=np.asarray(sample.node_k, dtype=np.float64),
            path_thickness=np.asarray([style.thickness for style in model.segments], dtype=np.float64),
            path_segment_ranges=np.asarray(
                [(row["start"], row["stop"]) for row in _path_segment_range_entries(sample)], dtype=np.int32
            ),
            path_show_guides=np.asarray([bool(model.show_guides)]),
            path_show_labels=np.asarray([bool(model.show_labels)]),
            path_coordinate_mode=np.asarray(["physical" if calibration.calibrated else "index"]),
            path_k_unit=np.asarray([calibration.unit]),
        )
        title = _safe_filename(getattr(page, "title", "") or self.display_name)
        return ExportPayload(
            format_id="npz",
            suggested_filename=f"{title}.npz",
            mime_type="application/octet-stream",
            data=buffer.getvalue(),
        )

