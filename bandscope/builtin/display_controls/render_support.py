# -*- coding: utf-8 -*-
"""主页页型的渲染模型辅助：裁剪链重放、显示态与局部增强元数据。"""
from __future__ import annotations

import copy
from typing import Any, Dict, Mapping, Optional, Sequence

import numpy as np

from bandscope.core.crop_model import apply_crop_regions
from bandscope.core.display_style import is_independent, new_display_style, resolved_display_style
from bandscope.core.local_enhancement import adapt_regions
from bandscope.core.rotation_geometry import xy_canvas_mask
from bandscope.processing.rotation import rotate_volume_xy
from bandscope.processing.local_enhancement import resolve_display


def rotation_valid_mask(shape: Sequence[int], angle: float) -> np.ndarray:
    """旋转画布内有效样本掩膜（形状 (nx, ny, 1)）。"""
    nx, ny = int(shape[0]), int(shape[1])
    return np.asarray(xy_canvas_mask((nx, ny), float(angle or 0.0)), dtype=bool)[:, :, None]


def resolved_style(params: Mapping[str, Any]) -> Dict[str, Any]:
    raw = params.get("display_style") if isinstance(params, Mapping) else None
    try:
        if isinstance(raw, Mapping):
            return resolved_display_style(dict(raw))
    except Exception:
        pass
    return new_display_style()


def replay_crop_regions(context: Mapping[str, Any], regions: Sequence[Any], *, rotation_angle: Optional[float] = None) -> Dict[str, Any]:
    if not regions:
        return dict(context)
    return apply_crop_regions(dict(context), list(regions), rotation_angle=rotation_angle)


def _range_pair(value: Any):
    try:
        low, high = float(value[0]), float(value[1])
    except (TypeError, ValueError, IndexError):
        return None
    if not (np.isfinite(low) and np.isfinite(high)) or high <= low:
        return None
    return (low, high)


def resolve_render_spacing(
    data_service: Any,
    source_id: Any,
    metadata: Any = None,
    fallback_shape: Any = None,
) -> Optional[tuple]:
    """与画布三维渲染同一来源的世界间距：绘制比例 × 默认长度 ÷ 完整形状。

    画布、增强通道和 opacity_unit_distance 共用完整域的长度与采样间距。
    """
    from bandscope.core.drawing_ratio import world_spacing
    from bandscope.rendering.drawing_geometry import drawing_lengths

    shape = None
    if isinstance(metadata, Mapping):
        raw = metadata.get("source_shape")
        if isinstance(raw, (list, tuple, np.ndarray)) and len(raw) >= 3:
            try:
                candidate = tuple(int(value) for value in raw[:3])
                if len(candidate) == 3 and all(size > 0 for size in candidate):
                    shape = candidate
            except (TypeError, ValueError):
                shape = None
    if shape is None and data_service is not None and source_id:
        try:
            listed = tuple(data_service.list_axes(str(source_id)) or ())
        except Exception:
            listed = ()
        coords = {}
        for axis in listed:
            role = str(getattr(axis, "role", "") or "").strip().upper()
            if role not in ("X", "Y", "E"):
                continue
            try:
                values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
            except (TypeError, ValueError):
                continue
            if values.size:
                coords[role] = values
        if all(role in coords for role in ("X", "Y", "E")):
            shape = tuple(int(coords[role].size) for role in ("X", "Y", "E"))
    if shape is None and fallback_shape is not None:
        try:
            candidate = tuple(int(value) for value in tuple(fallback_shape)[:3])
            if len(candidate) == 3 and all(size > 0 for size in candidate):
                shape = candidate
        except (TypeError, ValueError):
            shape = None
    if shape is None:
        return None
    lengths = drawing_lengths(data_service, source_id)
    if lengths is not None:
        return world_spacing(shape, lengths)
    # 拿不到绘制比例（服务代理未授权该方法等）时，与画布渲染面同口径回退：
    # 画布按 metadata 校验出的完整域形状回退历史间距。
    try:
        from bandscope.core.drawing_ratio import legacy_full_spacing
    except Exception:
        return None
    fallback_full = _canvas_render_full_shape(metadata, fallback_shape or shape)
    values = tuple(float(value) for value in legacy_full_spacing(fallback_full))
    if len(values) == 3 and all(np.isfinite(value) and value > 0.0 for value in values):
        return values
    return None


def _canvas_render_full_shape(metadata: Any, render_shape: Any) -> tuple:
    """复刻画布渲染面从 metadata 校验出的 full_shape（失败回退紧凑形状）。"""
    try:
        shape = tuple(int(value) for value in tuple(render_shape)[:3])
    except (TypeError, ValueError):
        return ()
    if len(shape) != 3:
        return shape
    metadata_full = None
    if isinstance(metadata, Mapping):
        raw = metadata.get("source_shape")
        if isinstance(raw, (list, tuple, np.ndarray)) and len(raw) >= 3:
            try:
                candidate = tuple(int(value) for value in raw[:3])
                if len(candidate) == 3 and all(size > 0 for size in candidate):
                    metadata_full = candidate
            except (TypeError, ValueError):
                metadata_full = None
    if metadata_full is None:
        return shape
    bounds = None
    if isinstance(metadata, Mapping):
        raw_bounds = metadata.get("crop_bounds")
        if isinstance(raw_bounds, (list, tuple, np.ndarray)) and len(raw_bounds) == 6:
            try:
                bounds = tuple(int(value) for value in raw_bounds)
            except (TypeError, ValueError):
                bounds = None
    if bounds is None:
        bounds = tuple(value for size in metadata_full for value in (0, size - 1))
    else:
        if any(
            bounds[2 * axis] < 0
            or bounds[2 * axis + 1] < bounds[2 * axis]
            or bounds[2 * axis + 1] >= metadata_full[axis]
            for axis in range(3)
        ):
            return shape
    expected = tuple(bounds[2 * axis + 1] - bounds[2 * axis] + 1 for axis in range(3))
    return metadata_full if expected == shape else shape


def enhancement_fields(
    context: Optional[Mapping[str, Any]], params: Mapping[str, Any],
    style: Optional[Mapping[str, Any]] = None, *, previous=None,
) -> Optional[Dict[str, Any]]:
    if context is None or not isinstance(context.get("data"), np.ndarray):
        return None
    params = params if isinstance(params, Mapping) else {}
    background = copy.deepcopy(dict(style)) if isinstance(style, Mapping) else resolved_style(params)
    raw_state = params.get("local_enhancement")
    if isinstance(raw_state, Mapping):
        state = copy.deepcopy(dict(raw_state))
        state.setdefault("regions", [])
        state.setdefault("revision", 0)
        if "display_style" in params:
            state["background"] = background
        else:
            state.setdefault("background", background)
    elif "display_style" in params:
        state = {"background": background, "regions": [], "revision": 0}
    else:
        return None
    ctx = dict(context)
    ctx.setdefault("include_zero", False)
    ctx.setdefault("e_flipped", False)
    ctx.setdefault("z_rotated", False)
    try:
        adapt_regions(ctx, state)
    except Exception:
        pass
    try:
        locked_background = _range_pair(state.get("background_locked_range"))
        if locked_background is not None:
            ctx["background_locked_range"] = locked_background
        if previous is not None and is_independent(background):
            old = previous.get("background_style", {})
            geometry = previous.get("geometry_context", {})
            if (is_independent(old) and not previous.get("regions") and not state.get("regions")
                    and old.get("normalization") == background.get("normalization")
                    and geometry.get("spacing") == ctx.get("spacing")
                    and geometry.get("background_locked_range") == locked_background):
                update = set()
                if any(old.get(k) != background.get(k) for k in ("levels", "colormap_range")):
                    update.add("color")
                if old.get("opacity") != background.get("opacity"):
                    update.add("alpha")
                return resolve_display(
                    ctx, state, background_locked_range=previous["background_range"],
                    previous=previous, update=update,
                )
        return resolve_display(ctx, state, background_locked_range=locked_background)
    except Exception:
        return None


def integrate_metadata(
    params: Mapping[str, Any],
    array_shape: Sequence[int],
    context: Optional[Mapping[str, Any]] = None,
    *,
    base: Optional[Mapping[str, Any]] = None,
    previous=None,
    transpose_fields: Optional[bool] = None,
) -> Dict[str, Any]:
    params = params if isinstance(params, Mapping) else {}
    style = resolved_style(params)
    meta: Dict[str, Any] = copy.deepcopy(dict(base)) if isinstance(base, Mapping) else {}
    meta["display_style"] = style
    meta["colormap"] = str(params.get("colormap") or "magma")
    pose = params.get("camera_pose", params.get("camera"))
    if isinstance(pose, Mapping):
        meta["camera_pose"] = copy.deepcopy(dict(pose))
    interval = params.get("axis_interval")
    if isinstance(interval, Mapping):
        meta["axis_interval"] = copy.deepcopy(dict(interval))
    if "rotation_deg" in params and params.get("rotation_deg") is not None:
        try:
            meta["rotation_deg"] = float(params.get("rotation_deg") or 0.0)
        except (TypeError, ValueError):
            pass
    fields = enhancement_fields(context, params, style, previous=previous)
    if fields is not None:
        result = dict(fields)
        shape = tuple(int(size) for size in array_shape)
        for key in ("color", "alpha", "owners"):
            value = result.get(key)
            if value is None:
                continue
            try:
                arr = np.asarray(value)
            except Exception:
                continue
            if transpose_fields is True:
                if arr.ndim == 2 and (int(arr.shape[1]), int(arr.shape[0])) == shape:
                    result[key] = np.ascontiguousarray(arr.T)
                continue
            if transpose_fields is False:
                continue
            if arr.shape == shape:
                continue
            if arr.ndim == 2 and (int(arr.shape[1]), int(arr.shape[0])) == shape:
                result[key] = np.ascontiguousarray(arr.T)
        meta["enhancement"] = result
        meta["local_enhancement"] = result
    return meta


__all__ = [
    "enhancement_fields",
    "integrate_metadata",
    "replay_crop_regions",
    "resolve_render_spacing",
    "resolved_style",
]
