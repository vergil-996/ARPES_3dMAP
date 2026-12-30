# -*- coding: utf-8 -*-
"""切片页型共用的渲染模型辅助：裁剪链重放、显示态与局部增强元数据。"""
from __future__ import annotations

import copy
from typing import Any, Dict, Mapping, Optional, Sequence

import numpy as np

from bandscope.core.crop_model import apply_crop_regions
from bandscope.core.display_style import new_display_style, resolved_display_style
from bandscope.core.local_enhancement import adapt_regions
from bandscope.core.rotation_geometry import xy_canvas_mask
from bandscope.processing.rotation import rotate_volume_xy
from bandscope.processing.local_enhancement import resolve_display


def rotation_valid_mask(shape: Sequence[int], angle: float) -> np.ndarray:
    nx, ny = int(shape[0]), int(shape[1])
    return np.asarray(xy_canvas_mask((nx, ny), float(angle or 0.0)), dtype=bool)[:, :, None]

DISPLAY_PARAM_KEYS = ("display_style", "colormap", "camera_pose", "camera", "axis_interval")


def resolved_style(params: Mapping[str, Any]) -> Dict[str, Any]:
    raw = params.get("display_style") if isinstance(params, Mapping) else None
    try:
        if isinstance(raw, Mapping):
            return resolved_display_style(dict(raw))
    except Exception:
        pass
    return new_display_style()


def build_display_metadata(
    params: Mapping[str, Any],
    *,
    base: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    meta: Dict[str, Any] = copy.deepcopy(dict(base)) if isinstance(base, Mapping) else {}
    params = params if isinstance(params, Mapping) else {}
    meta["display_style"] = resolved_style(params)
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
    return meta


def replay_crop_regions(
    context: Mapping[str, Any],
    regions: Sequence[Any],
    *,
    rotation_angle: Optional[float] = None,
) -> Dict[str, Any]:
    if not regions:
        return dict(context)
    return apply_crop_regions(
        dict(context), list(regions), rotation_angle=rotation_angle
    )


def _range_pair(value: Any):
    try:
        low, high = float(value[0]), float(value[1])
    except (TypeError, ValueError, IndexError):
        return None
    if not (np.isfinite(low) and np.isfinite(high)) or high <= low:
        return None
    return (low, high)


def enhancement_fields(
    context: Optional[Mapping[str, Any]],
    params: Mapping[str, Any],
    style: Optional[Mapping[str, Any]] = None,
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
        return resolve_display(ctx, state, background_locked_range=locked_background)
    except Exception:
        return None


def orient_fields(
    fields: Optional[Mapping[str, Any]],
    array_shape: Sequence[int],
    *,
    transpose: Optional[bool] = None,
) -> Optional[Dict[str, Any]]:
    if not isinstance(fields, Mapping):
        return None
    shape = tuple(int(size) for size in array_shape)
    result = dict(fields)
    for key in ("color", "alpha", "owners"):
        value = result.get(key)
        if value is None:
            continue
        try:
            arr = np.asarray(value)
        except Exception:
            continue
        if transpose is True:
            if arr.ndim == 2 and (int(arr.shape[1]), int(arr.shape[0])) == shape:
                result[key] = np.ascontiguousarray(arr.T)
            continue
        if transpose is False:
            continue
        if arr.shape == shape:
            continue
        if arr.ndim == 2 and (int(arr.shape[1]), int(arr.shape[0])) == shape:
            result[key] = np.ascontiguousarray(arr.T)
        elif arr.ndim == 3 and shape == arr.shape:
            continue
    return result


def integrate_metadata(
    params: Mapping[str, Any],
    array_shape: Sequence[int],
    context: Optional[Mapping[str, Any]] = None,
    *,
    base: Optional[Mapping[str, Any]] = None,
    transpose_fields: Optional[bool] = None,
) -> Dict[str, Any]:
    style = resolved_style(params)
    meta = build_display_metadata(params, base=base)
    fields = enhancement_fields(context, params, style)
    if fields is not None:
        oriented = orient_fields(fields, array_shape, transpose=transpose_fields)
        meta["enhancement"] = oriented
        meta["local_enhancement"] = oriented
    return meta


def axis_values_sliced(values: Any, low: int, high: int) -> np.ndarray:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    low = max(0, min(arr.size - 1, int(low)))
    high = max(0, min(arr.size - 1, int(high)))
    if low > high:
        low, high = high, low
    return np.array(arr[low:high + 1], dtype=np.float64, copy=True)


__all__ = [
    "DISPLAY_PARAM_KEYS",
    "axis_values_sliced",
    "build_display_metadata",
    "enhancement_fields",
    "integrate_metadata",
    "orient_fields",
    "replay_crop_regions",
    "resolved_style",
    "rotate_volume_xy",
    "rotation_valid_mask",
]
