# -*- coding: utf-8 -*-
"""出版图快照的科学状态冻结（G5-028 / G5-029）。

按页面当前状态冻结：真实相机位姿、显示样式（colormap / levels / opacity /
enhancement / 背景）、时间区间、裁剪、轴标题、增强与渲染质量。只读输入：
页面参数、页型提供者的只读 DataSnapshot、以及画布/显示控制插件的公开扩展服务。
"""
from __future__ import annotations

import copy
import datetime
import uuid
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.data import DataKind, DataSnapshot
from bandscope.contracts.errors import ContractError, ErrorCode
from bandscope.contracts.services import CORE_CANVAS, EXT_VOLUME_DISPLAY_HOOKS
from bandscope.core.result_1d import curve_mirror_offset
from bandscope.rendering.rotation_grid import rotation_grid, volume_clip

DEFAULT_LEVELS = (10.0, 50.0, 90.0)
_DEFAULT_FOCAL_POINT = (100.0, 100.0, 100.0)
_DEFAULT_POSE = {"azimuth": 45.0, "elevation": 35.264389682754654, "roll": 0.0, "distance": 300.0}

CANVAS_STATE_SERVICE = "builtin.canvas.state"
DISPLAY_STATE_SERVICE = "builtin.display_controls.state"


def page_params(page: Any) -> Dict[str, Any]:
    provenance = getattr(page, "provenance", None)
    if isinstance(provenance, Mapping):
        params = provenance.get("params")
        if isinstance(params, Mapping):
            return dict(params)
    return {}


def _as_dict(value: Any) -> Dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _axis_source(values: Any) -> str:
    try:
        arr = np.asarray(values, dtype=np.float64).reshape(-1)
    except Exception:
        return "index"
    if arr.size == 0:
        return "index"
    forward = np.arange(arr.size, dtype=np.float64)
    if np.allclose(arr, forward) or np.allclose(arr, forward[::-1]):
        return "index"
    return "file"


def _axis_role(axis: Any, index: int) -> str:
    role = str(getattr(axis, "role", "") or "").strip().upper()
    if role in ("X", "Y", "E", "T"):
        return role
    return ("X", "Y", "E")[index % 3]


def _collect_coords(
    data_service: Any,
    page_id: str,
    snapshot: Any,
    metadata: Mapping[str, Any],
) -> Tuple[Dict[str, np.ndarray], Dict[str, str], Dict[str, Optional[str]]]:
    coords: Dict[str, np.ndarray] = {}
    sources: Dict[str, str] = {}
    units: Dict[str, Optional[str]] = {}

    def ingest(snap: Any) -> None:
        if snap is None:
            return
        for index, axis in enumerate(tuple(getattr(snap, "axes", ()) or ())[:3]):
            role = _axis_role(axis, index)
            if role not in ("X", "Y", "E") or role in coords:
                continue
            try:
                values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
            except Exception:
                continue
            if values.size == 0:
                continue
            coords[role] = values.copy()
            sources[role] = _axis_source(values)
            unit = getattr(axis, "unit", None)
            units[role] = str(unit) if isinstance(unit, str) and unit else None
        scan = getattr(snap, "scan", None)
        if scan is not None and "delay" not in coords:
            try:
                values = np.asarray(getattr(scan, "values", ()), dtype=np.float64).reshape(-1)
            except Exception:
                values = np.asarray([], dtype=np.float64)
            if values.size:
                coords["delay"] = values.copy()
                sources["delay"] = "file"
                unit = getattr(scan, "unit", None)
                units["delay"] = str(unit) if isinstance(unit, str) and unit else None

    if data_service is not None and page_id:
        try:
            ingest(data_service.capture_view_data(page_id=str(page_id), scope="source_raw"))
        except Exception:
            pass
    ingest(snapshot)
    shapes = metadata.get("source_shape") if isinstance(metadata, Mapping) else None
    for index, role in enumerate(("X", "Y", "E")):
        if role in coords:
            continue
        size = None
        if isinstance(shapes, (list, tuple, np.ndarray)) and len(shapes) > index:
            try:
                size = int(shapes[index])
            except Exception:
                size = None
        if not size:
            axes = tuple(getattr(snapshot, "axes", ()) or ())
            if index < len(axes):
                try:
                    size = int(np.asarray(getattr(axes[index], "values", ()), dtype=np.float64).size)
                except Exception:
                    size = None
        coords[role] = np.arange(int(size or 1), dtype=np.float64)
        sources.setdefault(role, "index")
        units.setdefault(role, None)
    if "delay" not in coords:
        coords["delay"] = np.asarray([], dtype=np.float64)
        sources["delay"] = "index"
        units["delay"] = None
    for role in ("X", "Y", "E", "delay"):
        sources.setdefault(role, _axis_source(coords[role]))
        units.setdefault(role, None)
    return coords, sources, units


def _extension_service(ctx: Any, service_id: str) -> Any:
    if ctx is None:
        return None
    try:
        return ctx.get_service(service_id, required=False)
    except Exception:
        return None


def _page_view_id(workspace: Any, page_id: str) -> Optional[str]:
    if workspace is None or not page_id:
        return None
    try:
        views = [view for view in (workspace.list_views() or ())
                 if str(getattr(view, "page_id", "") or "") == str(page_id)]
    except Exception:
        views = []
    if not views:
        return None
    focused = next((view for view in views if bool(getattr(view, "is_focused", False))), views[0])
    return str(getattr(focused, "view_id", "") or "") or None


def curve_view_for_page(ctx: Any, workspace: Any, page: Any, snapshot: Any) -> Optional[Dict[str, Any]]:
    """冻结曲线视限及坐标框宽高比。页面未挂载或映射尚未就绪时保留自动范围。"""
    page_id = str(getattr(page, "page_id", "") or "")
    view_id = _page_view_id(workspace, page_id)
    if not view_id:
        return None
    canvas = _extension_service(ctx, CORE_CANVAS)
    state = _extension_service(ctx, CANVAS_STATE_SERVICE)
    if canvas is None or state is None:
        return None
    try:
        viewport = state.viewport_snapshot(view_id)
        if not isinstance(viewport, Mapping):
            return None
        if viewport.get("view_id", view_id) != view_id or viewport.get("page_id", page_id) != page_id:
            return None
        source_id = getattr(page, "source_id", None)
        if source_id and viewport.get("source_id", source_id) != source_id:
            return None
        limits = viewport["limits"]
        x0, x1 = map(float, limits["xlim"])
        y0, y1 = map(float, limits["ylim"])
        if x0 == x1 or y0 == y1 or not np.isfinite((x0, x1, y0, y1)).all():
            return None
        # 映射坐标框的两个对角，排除标题、刻度、留白和窗口缩放的影响。
        left, bottom = map(float, canvas.map_2d_data_to_viewport(view_id, x0, y0))
        right, top = map(float, canvas.map_2d_data_to_viewport(view_id, x1, y1))
    except Exception:
        # 可选画布服务可能已卸载，或在关闭视图时返回空映射。
        return None
    width, height = abs(right - left), abs(top - bottom)
    ratio = _positive_float(width / height) if height > 0 else None
    if ratio is None:
        return None
    x_reverse = x0 > x1
    if snapshot.payload.get("flip_axis") == "x":
        # 屏幕按显示坐标镜像，出版图保留物理横坐标并反转轴方向。
        # 反算物理范围后仍由渲染器合成 flip_axis，只记录用户额外的反向。
        curves = [snapshot.payload["curve"]] if snapshot.view == "1d" else snapshot.payload["curves"]
        mirror = curve_mirror_offset(curve["x"] for curve in curves)
        if mirror is None:
            return None
        x0, x1 = mirror - x0, mirror - x1
        if x0 == x1 or not np.isfinite((x0, x1)).all():
            return None
    return {
        "width_over_height": ratio,
        "xlim": sorted((x0, x1)),
        "ylim": sorted((y0, y1)),
        "x_reverse": x_reverse,
        "y_reverse": y0 > y1,
    }


def _axis_title_overrides(ctx: Any, page_id: str) -> Dict[str, Dict[str, str]]:
    """读取画布扩展服务里的自定义轴标题（只读）。"""
    canvas_state = _extension_service(ctx, CANVAS_STATE_SERVICE)
    if canvas_state is None or not page_id:
        return {}
    getter = getattr(canvas_state, "export_axis_title_state", None)
    if not callable(getter):
        return {}
    try:
        records = getter([str(page_id)]) or []
    except Exception:
        return {}
    result: Dict[str, Dict[str, str]] = {}
    for record in records:
        if not isinstance(record, Mapping):
            continue
        view = str(record.get("view") or "")
        texts = record.get("texts")
        if not isinstance(texts, Mapping) or not texts:
            continue
        bucket = result.setdefault(view, {})
        for axis, text in texts.items():
            bucket[str(axis)] = str(text)
    return result


def _display_state(ctx: Any, page: Any, metadata: Mapping[str, Any]) -> Dict[str, Any]:
    from bandscope.core.display_style import (
        legacy_render_quality,
        new_display_style,
        resolved_display_style,
    )

    params = page_params(page)
    meta = dict(metadata or {})
    page_id = str(getattr(page, "page_id", "") or "")
    display_service = _extension_service(ctx, DISPLAY_STATE_SERVICE)
    raw_style = meta.get("display_style", params.get("display_style"))
    if not isinstance(raw_style, Mapping) and display_service is not None and page_id:
        getter = getattr(display_service, "display_style", None)
        if callable(getter):
            try:
                candidate = getter(page_id)
                if isinstance(candidate, Mapping):
                    raw_style = candidate
            except Exception:
                raw_style = raw_style
    try:
        style = resolved_display_style(dict(raw_style)) if isinstance(raw_style, Mapping) else new_display_style()
    except Exception:
        style = new_display_style()
    colormap = meta.get("colormap") or params.get("colormap")
    if not colormap and display_service is not None and page_id:
        getter = getattr(display_service, "colormap", None)
        if callable(getter):
            try:
                colormap = getter(page_id)
            except Exception:
                colormap = None
    colormap = str(colormap or "magma")
    levels = tuple(float(value) for value in style.get("levels", DEFAULT_LEVELS))
    if len(levels) != 3:
        levels = DEFAULT_LEVELS
    enhancement = meta.get("enhancement")
    if not isinstance(enhancement, Mapping):
        enhancement = meta.get("local_enhancement")
    enhancement = copy.deepcopy(dict(enhancement)) if isinstance(enhancement, Mapping) else None
    background_style = None
    if enhancement is not None and isinstance(enhancement.get("background_style"), Mapping):
        background_style = copy.deepcopy(dict(enhancement["background_style"]))
    local_state = meta.get("local_enhancement")
    if background_style is None and isinstance(local_state, Mapping) and isinstance(local_state.get("background"), Mapping):
        background_style = copy.deepcopy(dict(local_state["background"]))
    if background_style is None:
        background_style = copy.deepcopy(style)
    state = params.get("local_enhancement")
    if not isinstance(state, Mapping) and isinstance(local_state, Mapping):
        state = local_state
    if not isinstance(state, Mapping) and enhancement is not None:
        state = {
            key: copy.deepcopy(value)
            for key, value in enhancement.items()
            if key not in ("color", "alpha", "layers", "owners", "region_data", "geometry_context")
        }
    resolved_range = None
    if enhancement is not None and enhancement.get("background_range") is not None:
        try:
            resolved_range = tuple(float(value) for value in enhancement["background_range"])
        except Exception:
            resolved_range = None
    locked_range = None
    candidates = [enhancement, background_style, style]
    if enhancement is not None:
        candidates.insert(1, enhancement.get("background_style"))
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        value = candidate.get("background_locked_range") or candidate.get("locked_range")
        if isinstance(value, (list, tuple)) and len(value) == 2:
            try:
                low, high = float(value[0]), float(value[1])
                if np.isfinite(low) and np.isfinite(high) and high > low:
                    locked_range = (low, high)
                    break
            except Exception:
                continue
    quality = params.get("render_quality") or meta.get("render_quality")
    canvas_state = _extension_service(ctx, CANVAS_STATE_SERVICE)
    if not isinstance(quality, Mapping) or not quality:
        getter = getattr(canvas_state, "render_quality_config", None) if canvas_state is not None else None
        if callable(getter):
            try:
                quality = getter()
            except Exception:
                quality = None
    if isinstance(quality, Mapping) and quality:
        quality = copy.deepcopy(dict(quality))
    else:
        quality = legacy_render_quality()
    display = {
        "state": copy.deepcopy(dict(state)) if isinstance(state, Mapping) else None,
        "background_style": copy.deepcopy(background_style),
        "background_level_info": (
            copy.deepcopy(enhancement.get("background_level_info"))
            if enhancement is not None else None
        ),
        "resolved_range": resolved_range,
        "resolved": enhancement is not None,
    }
    from bandscope.core.display_style import (
        DISPLAY_SMOOTHING_KEY,
        normalize_display_smoothing,
    )

    has_explicit_smoothing = (
        DISPLAY_SMOOTHING_KEY in params or DISPLAY_SMOOTHING_KEY in meta
    )
    display_smoothing = normalize_display_smoothing(
        params.get(DISPLAY_SMOOTHING_KEY, meta.get(DISPLAY_SMOOTHING_KEY))
    )
    return {
        "style": style,
        "colormap": colormap,
        "levels": levels,
        "locked_range": locked_range,
        "enhancement": enhancement,
        "display": display,
        "render_quality": quality,
        "display_smoothing": display_smoothing,
        "has_explicit_smoothing": has_explicit_smoothing,
    }


def _finite_float(value: Any) -> Optional[float]:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if np.isfinite(numeric) else None


def _positive_float(value: Any) -> Optional[float]:
    numeric = _finite_float(value)
    if numeric is None or numeric <= 0.0:
        return None
    return numeric


def _clipping_range_value(value: Any) -> Optional[Tuple[float, float]]:
    try:
        values = tuple(float(item) for item in value)
    except (TypeError, ValueError):
        return None
    if len(values) != 2 or not all(np.isfinite(item) for item in values):
        return None
    if values[0] < 0.0 or values[1] <= values[0]:
        return None
    return values


def _validated_pose(value: Any) -> Optional[Dict[str, float]]:
    if not isinstance(value, Mapping):
        return None
    pose: Dict[str, float] = {}
    for key in ("azimuth", "elevation", "roll", "distance"):
        numeric = _finite_float(value.get(key))
        if numeric is None:
            return None
        pose[key] = numeric
    return pose


def _lens_from_mapping(mapping: Any) -> Tuple[Optional[float], Optional[Tuple[float, float]]]:
    if not isinstance(mapping, Mapping):
        return None, None
    return (
        _positive_float(mapping.get("view_angle")),
        _clipping_range_value(mapping.get("clipping_range")),
    )


def _pose_from_vectors(
    position: Any, focal_point: Any, view_up: Any
) -> Optional[Dict[str, float]]:
    try:
        from bandscope.core.camera_pose import pose_from_vectors

        pose = pose_from_vectors(position, focal_point, view_up)
    except Exception:
        return None
    if pose is None:
        return None
    return {
        "azimuth": float(pose.azimuth),
        "elevation": float(pose.elevation),
        "roll": float(pose.roll),
        "distance": float(pose.distance),
    }


def _camera_for_page(
    ctx: Any,
    workspace: Any,
    page: Any,
    params: Mapping[str, Any],
    metadata: Mapping[str, Any],
) -> Dict[str, Any]:
    page_id = str(getattr(page, "page_id", "") or "")
    view_id = _page_view_id(workspace, page_id)
    canvas_state = _extension_service(ctx, CANVAS_STATE_SERVICE)
    if canvas_state is not None and view_id:
        capturer = getattr(canvas_state, "capture_camera_snapshot", None)
        if callable(capturer):
            try:
                snap = capturer(view_id)
            except Exception:
                snap = None
            if isinstance(snap, Mapping):
                try:
                    pos = snap.get("position")
                    focal = snap.get("focal_point")
                    up = snap.get("view_up") or snap.get("up")
                    if pos is not None and focal is not None and up is not None:
                        position = tuple(float(value) for value in pos)
                        focal_point = tuple(float(value) for value in focal)
                        view_up = tuple(float(value) for value in up)
                        camera: Dict[str, Any] = {
                            "position": position,
                            "focal_point": focal_point,
                            "view_up": view_up,
                            "parallel_projection": bool(snap.get("parallel_projection", False)),
                            "camera_source": "live",
                        }
                        parallel_scale = _positive_float(snap.get("parallel_scale"))
                        if parallel_scale is not None:
                            camera["parallel_scale"] = parallel_scale
                        view_angle = _positive_float(snap.get("view_angle"))
                        clipping_range = _clipping_range_value(snap.get("clipping_range"))
                        if view_angle is None or clipping_range is None:
                            lens_getter = getattr(canvas_state, "view_camera_lens", None)
                            lens = None
                            if callable(lens_getter):
                                try:
                                    lens = lens_getter(view_id)
                                except Exception:
                                    lens = None
                            if isinstance(lens, Mapping):
                                if view_angle is None:
                                    view_angle = _positive_float(lens.get("view_angle"))
                                if clipping_range is None:
                                    clipping_range = _clipping_range_value(lens.get("clipping_range"))
                        camera["view_angle"] = view_angle
                        camera["clipping_range"] = clipping_range
                        camera["lens_source"] = (
                            "live"
                            if view_angle is not None or clipping_range is not None
                            else "unavailable"
                        )
                        pose = None
                        pose_getter = getattr(canvas_state, "view_camera_pose", None)
                        if callable(pose_getter):
                            try:
                                pose = _validated_pose(pose_getter(view_id))
                            except Exception:
                                pose = None
                        if pose is None:
                            pose = _pose_from_vectors(position, focal_point, view_up)
                        camera["pose"] = pose
                        return camera
                except Exception:
                    pass
    pose_mapping = None
    if canvas_state is not None and view_id:
        getter = getattr(canvas_state, "view_camera_pose", None)
        if callable(getter):
            try:
                pose_mapping = getter(view_id)
            except Exception:
                pose_mapping = None
    if not isinstance(pose_mapping, Mapping):
        pose_mapping = metadata.get("camera_pose") or params.get("camera_pose") or params.get("camera")
    if not isinstance(pose_mapping, Mapping):
        pose_mapping = _DEFAULT_POSE
    merged = dict(_DEFAULT_POSE)
    for key in ("azimuth", "elevation", "roll", "distance"):
        if pose_mapping.get(key) is not None:
            try:
                merged[key] = float(pose_mapping[key])
            except Exception:
                pass
    try:
        from bandscope.core.camera_pose import vectors_from_pose

        position, view_up = vectors_from_pose(
            merged["azimuth"], merged["elevation"], merged["roll"], merged["distance"],
            _DEFAULT_FOCAL_POINT,
        )
        camera = {
            "position": tuple(float(value) for value in position),
            "focal_point": tuple(float(value) for value in _DEFAULT_FOCAL_POINT),
            "view_up": tuple(float(value) for value in view_up),
            "parallel_projection": False,
            "pose": {key: float(merged[key]) for key in ("azimuth", "elevation", "roll", "distance")},
            "camera_source": "page_pose",
        }
        view_angle = None
        clipping_range = None
        for source in (
            pose_mapping,
            params,
            metadata,
            metadata.get("camera_lens"),
            params.get("camera_lens"),
        ):
            candidate_angle, candidate_clip = _lens_from_mapping(source)
            if view_angle is None and candidate_angle is not None:
                view_angle = candidate_angle
            if clipping_range is None and candidate_clip is not None:
                clipping_range = candidate_clip
        camera["view_angle"] = view_angle
        camera["clipping_range"] = clipping_range
        camera["lens_source"] = (
            "page_state"
            if view_angle is not None or clipping_range is not None
            else "unavailable"
        )
        return camera
    except Exception:
        return {
            "position": (-260.0, -350.0, 280.0),
            "focal_point": (100.0, 100.0, 100.0),
            "view_up": (0.0, 0.0, -1.0),
            "parallel_projection": False,
            "parallel_scale": 120.0,
            "view_angle": None,
            "clipping_range": None,
            "lens_source": "unavailable",
            "camera_source": "default",
            "pose": None,
        }


def _volume_display_energy(data: Any) -> Tuple[np.ndarray, Dict[str, Any]]:
    axes = tuple(getattr(data, "axes", ()) or ())
    energy_axis = axes[2] if len(axes) >= 3 else None
    meta_axis = None
    for candidate in axes:
        role = str(getattr(candidate, "role", "") or "").strip().upper()
        if role == "E":
            meta_axis = candidate
            break
    if meta_axis is None:
        meta_axis = energy_axis
    try:
        energy = np.asarray(getattr(energy_axis, "values", ()), dtype=np.float64).reshape(-1)
    except Exception:
        energy = np.asarray([], dtype=np.float64)
    if energy.size == 0 or not bool(np.all(np.isfinite(energy))):
        return np.asarray([], dtype=np.float64), {}
    unit = str(getattr(meta_axis, "unit", "") or "") if meta_axis is not None else ""
    label = str(getattr(meta_axis, "label", "") or "") if meta_axis is not None else ""
    meta_values = getattr(meta_axis, "values", None) if meta_axis is not None else None
    return energy, {
        "unit": unit,
        "label": label,
        "source": _axis_source(meta_values if meta_values is not None else energy),
        "roi": (float(np.min(energy)), float(np.max(energy))),
    }


def volume_opacity_multiplier(
    ctx: Any, page_id: str, view_id: str, data: Any
) -> Optional[np.ndarray]:
    """按屏幕同口径合并 ``ext.volume_display_hooks`` 的不透明度倍率（只读）。"""
    if ctx is None:
        return None
    try:
        hooks = tuple(ctx.contributions(EXT_VOLUME_DISPLAY_HOOKS) or ())
    except Exception:
        hooks = ()
    if not hooks:
        return None
    energy, axis_metadata = _volume_display_energy(data)
    if energy.size == 0:
        return None
    display_range = (float(np.min(energy)), float(np.max(energy)))
    product = np.ones((int(energy.size),), dtype=np.float64)
    used = False
    for hook in hooks:
        result = None
        rich_callback = getattr(hook, "energy_opacity_multiplier_for", None)
        if callable(rich_callback):
            try:
                result = rich_callback(
                    energy.copy(),
                    display_range,
                    page_id=str(page_id or ""),
                    view_id=str(view_id or ""),
                    axis=dict(axis_metadata),
                )
            except Exception:
                result = None
        if result is None:
            callback = getattr(hook, "energy_opacity_multiplier", None)
            if not callable(callback):
                continue
            try:
                result = callback(energy.copy(), display_range)
            except Exception:
                continue
        try:
            multiplier = np.asarray(result, dtype=np.float64).reshape(-1)
        except Exception:
            continue
        if multiplier.size != int(energy.size):
            continue
        if not bool(np.all(np.isfinite(multiplier))):
            continue
        product *= np.clip(multiplier, 0.0, None)
        used = True
    if not used:
        return None
    return product


def volume_opacity_multiplier_for_page(
    ctx: Any, workspace: Any, page_id: str, data: Any
) -> Optional[np.ndarray]:
    view_id = _page_view_id(workspace, page_id) or ""
    return volume_opacity_multiplier(ctx, str(page_id or ""), view_id, data)


def _source_desc(page: Any, metadata: Mapping[str, Any], coords: Mapping[str, np.ndarray]) -> str:
    title = str(getattr(page, "title", "") or "")
    parts = [title] if title else []
    delay = np.asarray(coords.get("delay", ()), dtype=np.float64).reshape(-1)
    time_range = metadata.get("time_range")
    frame_index = metadata.get("frame_index")
    if delay.size and isinstance(time_range, (list, tuple)) and len(time_range) == 2:
        try:
            low = max(0, min(delay.size - 1, int(time_range[0])))
            high = max(low, min(delay.size - 1, int(time_range[1])))
            if high > low:
                parts.append(f"时间积分 {low}~{high}（delay {delay[low]:.4g}~{delay[high]:.4g}）")
            else:
                parts.append(f"帧 {low}（delay {delay[low]:.4g}）")
        except Exception:
            pass
    elif delay.size and frame_index is not None:
        try:
            index = max(0, min(delay.size - 1, int(frame_index)))
            parts.append(f"帧 {index}（delay {delay[index]:.4g}）")
        except Exception:
            pass
    return " · ".join(parts)


def _level_info(
    array: np.ndarray,
    state: Dict[str, Any],
    *,
    include_zero: bool = False,
) -> Dict[str, Any]:
    from bandscope.core.display_style import is_independent
    from bandscope.exporting.publication_renderers import compute_level_info

    display = state["display"]
    background_style = display.get("background_style")
    cached = display.get("background_level_info")
    if isinstance(cached, Mapping) and (state.get("native_grid") or not is_independent(background_style)):
        return copy.deepcopy(dict(cached))
    try:
        return compute_level_info(
            array,
            state["levels"],
            include_zero=include_zero,
            locked_range=state["locked_range"],
            style=background_style,
            resolved_range=display.get("resolved_range"),
        )
    except Exception:
        return compute_level_info(array, state["levels"], include_zero=include_zero)


def _freeze_2d_enhancement(
    enhancement: Optional[Dict[str, Any]],
    image: np.ndarray,
    metadata: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    if enhancement is None:
        return None
    if not enhancement.get("active") or enhancement.get("layers") is not None:
        return enhancement
    frozen = copy.deepcopy(enhancement)
    try:
        from bandscope.rendering.local_enhancement import region_layers_2d

        geometry = frozen.get("geometry_context")
        geometry = dict(geometry) if isinstance(geometry, Mapping) else {}
        coords = geometry.get("coords")
        if not isinstance(coords, Mapping):
            frozen["layers"] = []
            return frozen
        slice_info = dict(geometry.get("slice_info") or {})
        if bool(metadata.get("e_flipped", False)):
            slice_info.setdefault("display_e_flip", True)
        if "axis" not in slice_info:
            for key, role in enumerate(("X", "Y", "E")):
                if role not in (str(geometry.get("plot_axes", {}).get("x_key", "")), str(geometry.get("plot_axes", {}).get("y_key", ""))):
                    slice_info["axis"] = key
                    break
        raw_data = np.asarray(image, dtype=np.float64).T
        frozen["layers"] = copy.deepcopy(region_layers_2d(frozen, raw_data, slice_info, coords))
    except Exception:
        frozen["layers"] = []
    return frozen


def _resolve_3d_spacing(
    data_service: Any, source_id: Optional[str], full_shape: Tuple[int, ...]
) -> Tuple[float, float, float]:
    """与画布 3D 渲染同口径的世界间距：绘制比例 × 默认长度 ÷ 完整形状。"""
    from bandscope.core.drawing_ratio import legacy_full_spacing, world_spacing
    from bandscope.rendering.drawing_geometry import drawing_lengths

    shape = tuple(int(size) for size in tuple(full_shape)[:3])
    if len(shape) != 3 or min(shape) < 1:
        return (1.0, 1.0, 1.0)
    lengths = drawing_lengths(data_service, source_id)
    return world_spacing(shape, lengths) if lengths is not None else legacy_full_spacing(shape)


def _path_slice_publication_snapshot(
    page: Any,
    data: Any,
    *,
    metadata: Mapping[str, Any],
    params: Mapping[str, Any],
    coords: Dict[str, np.ndarray],
    coord_sources: Dict[str, str],
    coord_units: Dict[str, Optional[str]],
    state: Dict[str, Any],
    overrides: Mapping[str, Mapping[str, str]],
    source_session: Optional[str],
    revision: Tuple[Any, ...],
    data_service: Any,
) -> Any:
    """把路径切片页的只读 DataSnapshot 冻结为 PublicationSnapshot(view='path_slice')。"""
    from bandscope.core.path_slice import (
        PATH_NODES_KEY,
        PATH_SEGMENTS_KEY,
        PATH_SELECTED_KEY,
        PATH_SHOW_GUIDES_KEY,
        PATH_SHOW_LABELS_KEY,
        PathSegmentStyle,
        PathSliceModel,
    )
    from bandscope.exporting.publication_models import intensity_label_for
    from bandscope.rendering.drawing_geometry import path_slice_aspect
    from bandscope.rendering.path_slice import axis_edges, segment_rgba

    model_params = dict(params)
    for param_key, meta_key in (
        (PATH_NODES_KEY, "path_nodes"),
        (PATH_SEGMENTS_KEY, "path_segments"),
        (PATH_SELECTED_KEY, "path_selected"),
        (PATH_SHOW_GUIDES_KEY, "path_show_guides"),
        (PATH_SHOW_LABELS_KEY, "path_show_labels"),
    ):
        if param_key not in model_params and meta_key in metadata:
            model_params[param_key] = copy.deepcopy(metadata[meta_key])
    model = PathSliceModel.from_params(model_params)

    image = np.asarray(data.array, dtype=np.float64)
    if image.ndim != 2:
        raise ContractError(ErrorCode.UNSUPPORTED_FORMAT, "路径切片出版导出需要二维数组。")
    axes = tuple(getattr(data, "axes", ()) or ())
    x_axis = axes[0] if len(axes) >= 1 else None
    y_axis = axes[1] if len(axes) >= 2 else None
    nx = int(image.shape[1])
    ny = int(image.shape[0])
    k_values = (
        np.asarray(getattr(x_axis, "values", ()), dtype=np.float64).reshape(-1)
        if x_axis is not None else np.arange(nx, dtype=np.float64)
    )
    e_values = (
        np.asarray(getattr(y_axis, "values", ()), dtype=np.float64).reshape(-1)
        if y_axis is not None else np.arange(ny, dtype=np.float64)
    )
    if k_values.size != nx:
        k_values = np.arange(nx, dtype=np.float64)
    if e_values.size != ny:
        e_values = np.arange(ny, dtype=np.float64)

    if e_values.size > 1 and e_values[0] > e_values[-1]:
        e_values = e_values[::-1].copy()
        image = np.flip(image, axis=0).copy()

    cmap_name = str(state["colormap"] or "magma")
    locked_range = state["locked_range"]
    raw_ranges = metadata.get("path_segment_ranges")
    k_trim = metadata.get("path_k_trim")
    k_lo = int(k_trim[0]) if isinstance(k_trim, (list, tuple)) and len(k_trim) == 2 else 0

    segments = []
    segment_infos: Dict[int, Tuple[Dict[str, float], PathSegmentStyle]] = {}
    first_info = None
    if isinstance(raw_ranges, (list, tuple)) and raw_ranges:
        for entry in raw_ranges:
            if not isinstance(entry, Mapping):
                continue
            seg_idx = int(entry.get("index", 0))
            seg_start = int(entry.get("start", 0))
            seg_stop = int(entry.get("stop", 0))
            ov_start = max(seg_start, k_lo)
            ov_stop = min(seg_stop, k_lo + nx)
            if ov_stop <= ov_start:
                continue
            local_start = ov_start - k_lo
            local_stop = ov_stop - k_lo
            k_seg = k_values[local_start:local_stop]
            values_seg = image[:, local_start:local_stop].T
            style = (
                model.segments[seg_idx]
                if 0 <= seg_idx < len(model.segments)
                else PathSegmentStyle()
            )
            rgba, info = segment_rgba(values_seg, style, cmap_name, locked_range=locked_range)
            if seg_idx > 0 and ov_start == seg_start and rgba.shape[0]:
                rgba[0, :, 3] = 0.0
            first_info = first_info or info
            segment_infos[seg_idx] = (info, style)
            segments.append({"k": k_seg.copy(), "rgba": np.transpose(rgba, (1, 0, 2)).copy()})
    if not segments:
        style = model.segments[0] if model.segments else PathSegmentStyle()
        rgba, info = segment_rgba(image.T, style, cmap_name, locked_range=locked_range)
        first_info = info
        segment_infos[0] = (info, style)
        segments.append({"k": k_values.copy(), "rgba": np.transpose(rgba, (1, 0, 2)).copy()})

    colorbar_payload = None
    selected_indices = [idx for idx in model.selected if idx in segment_infos]
    if selected_indices:
        reference_sig = None
        reference_pair = None
        matched = True
        for idx in selected_indices:
            info, style = segment_infos[idx]
            sig = (
                style.intensity_map,
                tuple(
                    round(float(info[key]), 12)
                    for key in (
                        "black_value",
                        "gray_value",
                        "white_value",
                        "gamma_power",
                        "colormap_start",
                        "colormap_end",
                    )
                ),
            )
            if reference_sig is None:
                reference_sig = sig
                reference_pair = (info, style)
            elif sig != reference_sig:
                matched = False
                break
        if matched and reference_pair is not None:
            info, style = reference_pair
            colorbar_payload = {
                "level_info": dict(info),
                "intensity_map": str(style.intensity_map),
            }

    e_edges = axis_edges(e_values)
    y_edges = [float(e_edges[0]), float(e_edges[-1])]
    e_flipped = bool(metadata.get("e_flipped", data.e_flipped))
    if e_flipped:
        y_edges.reverse()
    if k_values.size == 1:
        k_edges = axis_edges(k_values)
        x_extent = [float(k_edges[0]), float(k_edges[-1])]
    elif k_values.size > 1:
        x_extent = [float(k_values[0]), float(k_values[-1])]
    else:
        x_extent = [0.0, 1.0]

    node_k_raw = metadata.get("path_node_k")
    if isinstance(node_k_raw, (list, tuple, np.ndarray)) and len(node_k_raw) == len(model.nodes):
        node_k = np.asarray(node_k_raw, dtype=np.float64).copy()
    else:
        node_k = np.linspace(x_extent[0], x_extent[1], len(model.nodes), dtype=np.float64) if model.nodes else np.asarray([], dtype=np.float64)

    title = str(metadata.get("title") or getattr(page, "title", "") or (model.path_name() if model.nodes else ""))
    xlabel = str(metadata.get("xlabel") or _axis_label_text(x_axis, "k"))
    ylabel = str(metadata.get("ylabel") or _axis_label_text(y_axis, "E"))
    custom = overrides.get("2d") or {}
    if "x" in custom:
        xlabel = str(custom["x"])
    if "y" in custom:
        ylabel = str(custom["y"])

    source_id = getattr(page, "source_id", None) or data.source_id
    aspect = path_slice_aspect(data_service, source_id)
    if aspect is None:
        aspect = metadata.get("drawing_aspect")

    first_style = (
        model.segments[model.selected[0]]
        if model.selected and 0 <= model.selected[0] < len(model.segments)
        else (model.segments[0] if model.segments else PathSegmentStyle())
    )
    snapshot = _new_snapshot(page, view="path_slice", family="2d", source_session_id=source_session)
    snapshot.cmap_name = cmap_name
    snapshot.levels_params = tuple(float(v) for v in first_style.levels)
    snapshot.locked_range = locked_range
    snapshot.coords = coords
    snapshot.coord_sources = coord_sources
    snapshot.coord_units = coord_units
    snapshot.source_desc = _source_desc(page, metadata, coords)
    snapshot.source_revision = revision
    snapshot.source_page_title = title or snapshot.source_page_title
    snapshot.payload = {
        "path_segments": segments,
        "energy": np.array(e_values, dtype=np.float64, copy=True),
        "node_k": node_k,
        "node_names": [node.label for node in model.nodes],
        "show_guides": bool(model.show_guides),
        "show_labels": bool(model.show_labels),
        "extent": [x_extent[0], x_extent[1], y_edges[0], y_edges[1]],
        "aspect": aspect,
        "title": title,
        "xlabel": xlabel,
        "ylabel": ylabel,
        "path_colorbar": colorbar_payload,
        "level_info": colorbar_payload["level_info"] if colorbar_payload else first_info,
        "automatic_labels": ("intensity_label",),
        "intensity_label": (
            f"Intensity · {model.segment_name(model.selected[0])}"
            if len(model.selected) == 1 and model.nodes else intensity_label_for()
        ),
        "display": copy.deepcopy(state["display"]),
        "render_quality": copy.deepcopy(state["render_quality"]),
        "display_smoothing": state["display_smoothing"],
    }
    return snapshot


def _new_snapshot(page: Any, *, view: str, family: str, source_session_id: Optional[str]) -> Any:
    from bandscope.exporting.publication_models import PublicationSnapshot

    return PublicationSnapshot(
        snapshot_id=uuid.uuid4().hex,
        source_page_id=str(getattr(page, "page_id", "") or ""),
        source_page_title=str(getattr(page, "title", "") or ""),
        page_kind=str(getattr(page, "page_kind", "") or ""),
        view=view,
        view_family=family,
        captured_at=datetime.datetime.now().isoformat(timespec="seconds"),
        cmap_name="magma",
        levels_params=DEFAULT_LEVELS,
        locked_range=None,
        coords={},
        coord_sources={},
        coord_units={},
        source_desc="",
        source_revision=(str(getattr(page, "page_id", "") or ""), 0),
        source_session_id=source_session_id,
    )


def publication_snapshot_from_data(
    page: Any,
    data: Any,
    *,
    source_session_id: Optional[str] = None,
    data_service: Any = None,
    ctx: Any = None,
    workspace: Any = None,
) -> Any:
    """把只读 DataSnapshot 适配为 PublicationSnapshot（1D/2D/3D），冻结完整状态。"""
    if not isinstance(data, DataSnapshot):
        raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "出版图快照需要只读 DataSnapshot。")
    kind = getattr(data, "kind", None)
    metadata = _as_dict(getattr(data, "metadata", None))
    params = page_params(page)
    page_id = str(getattr(page, "page_id", "") or "") or str(getattr(data, "page_id", "") or "")
    coords, coord_sources, coord_units = _collect_coords(data_service, page_id, data, metadata)
    state = _display_state(ctx, page, metadata)
    grid = rotation_grid(metadata)
    if grid is not None:
        fields = grid.display_fields(state["enhancement"])
        state["enhancement"] = fields
        if fields is not None:
            state["native_grid"] = True
            state["display"]["background_level_info"] = fields["background_level_info"]
            state["display"]["resolved_range"] = fields["background_range"]
    overrides = _axis_title_overrides(ctx, page_id)
    source_session = source_session_id or str(getattr(data, "source_id", "") or "") or None
    revision = (page_id, str(getattr(data, "data_generation", 0) or 0))

    if kind is DataKind.CURVE_1D:
        snapshot = _new_snapshot(page, view="1d", family="1d", source_session_id=source_session)
        snapshot.cmap_name = state["colormap"]
        snapshot.levels_params = state["levels"]
        snapshot.locked_range = state["locked_range"]
        snapshot.coords = coords
        snapshot.coord_sources = coord_sources
        snapshot.coord_units = coord_units
        snapshot.source_desc = _source_desc(page, metadata, coords)
        snapshot.source_revision = revision
        array = np.asarray(data.array, dtype=np.float64)
        axes = tuple(getattr(data, "axes", ()) or ())
        x_axis = axes[0] if axes else None
        y_axis = axes[1] if len(axes) > 1 else None
        x_values = (
            np.asarray(getattr(x_axis, "values", ()), dtype=np.float64).reshape(-1)
            if x_axis is not None else np.arange(array.size, dtype=np.float64)
        )
        if x_values.size != array.size:
            x_values = np.arange(array.size, dtype=np.float64)
        title = str(metadata.get("title") or getattr(page, "title", "") or "")
        xlabel = str(metadata.get("xlabel") or _axis_label_text(x_axis, ""))
        ylabel = str(metadata.get("ylabel") or _axis_label_text(y_axis, "Intensity (a.u.)")) or "Intensity (a.u.)"
        snapshot.source_page_title = title or snapshot.source_page_title
        snapshot.payload = {
            "curve": {"x": x_values, "y": array, "label": title},
            "automatic_labels": ("ylabel",) if y_axis is None and not metadata.get("ylabel") else (),
            "title": title,
            "xlabel": xlabel,
            "ylabel": ylabel,
            "display": copy.deepcopy(state["display"]),
            "render_quality": copy.deepcopy(state["render_quality"]),
        }
        if state["enhancement"] is not None:
            snapshot.payload["enhancement"] = copy.deepcopy(state["enhancement"])
        return snapshot

    if kind is DataKind.MAP_2D:
        if bool(metadata.get("path_nodes")) or bool(params.get("path_nodes")):
            return _path_slice_publication_snapshot(
                page,
                data,
                metadata=metadata,
                params=params,
                coords=coords,
                coord_sources=coord_sources,
                coord_units=coord_units,
                state=state,
                overrides=overrides,
                source_session=source_session,
                revision=revision,
                data_service=data_service,
            )
        from bandscope.rendering.drawing_geometry import display_map, map_aspect

        data = display_map(data)
        snapshot = _new_snapshot(page, view="2d", family="2d", source_session_id=source_session)
        snapshot.cmap_name = state["colormap"]
        snapshot.levels_params = state["levels"]
        snapshot.locked_range = state["locked_range"]
        snapshot.coords = coords
        snapshot.coord_sources = coord_sources
        snapshot.coord_units = coord_units
        snapshot.source_desc = _source_desc(page, metadata, coords)
        snapshot.source_revision = revision
        image = np.asarray(data.array, dtype=np.float64)
        if image.ndim != 2:
            raise ContractError(ErrorCode.UNSUPPORTED_FORMAT, "二维出版导出需要二维数组。")
        axes = tuple(getattr(data, "axes", ()) or ())
        x_axis = axes[0] if len(axes) >= 1 else None
        y_axis = axes[1] if len(axes) >= 2 else None
        nx = int(image.shape[1])
        ny = int(image.shape[0])
        x_values = (
            np.asarray(getattr(x_axis, "values", ()), dtype=np.float64).reshape(-1)
            if x_axis is not None else np.arange(nx, dtype=np.float64)
        )
        y_values = (
            np.asarray(getattr(y_axis, "values", ()), dtype=np.float64).reshape(-1)
            if y_axis is not None else np.arange(ny, dtype=np.float64)
        )
        if x_values.size != nx:
            x_values = np.arange(nx, dtype=np.float64)
        if y_values.size != ny:
            y_values = np.arange(ny, dtype=np.float64)
        # 与 v1.28.0 的 _freeze_2d 一致，按采样顺序保留轴的方向，再应用 E 翻转。
        extent = []
        for values in (x_values, y_values):
            start, end = (float(values[0]), float(values[-1])) if values.size else (0.0, 1.0)
            extent.extend((start, end if end != start else start + 1.0))
        x_role = _axis_role(x_axis, 0) if x_axis is not None else "X"
        y_role = _axis_role(y_axis, 1) if y_axis is not None else "Y"
        e_flipped = bool(metadata.get("e_flipped", data.e_flipped))
        if e_flipped and y_role == "E":
            image = np.flip(image, axis=0).copy()
            extent[2], extent[3] = extent[3], extent[2]
        elif e_flipped and x_role == "E":
            image = np.flip(image, axis=1).copy()
            extent[0], extent[1] = extent[1], extent[0]
        title = str(metadata.get("title") or getattr(page, "title", "") or "")
        xlabel = str(metadata.get("xlabel") or _axis_label_text(x_axis, ""))
        ylabel = str(metadata.get("ylabel") or _axis_label_text(y_axis, ""))
        custom = overrides.get("2d") or {}
        if "x" in custom:
            xlabel = str(custom["x"])
        if "y" in custom:
            ylabel = str(custom["y"])
        value_label = str(metadata.get("value_label") or "").strip()
        value_unit = str(metadata.get("value_unit") or "").strip()
        intensity_label = (
            f"{value_label} ({value_unit})" if value_label and value_unit
            else value_label or "Intensity (a.u.)"
        )
        enhancement = state["enhancement"] if grid is not None else _freeze_2d_enhancement(
            state["enhancement"], image, metadata
        )
        aspect = map_aspect(data_service, getattr(page, "source_id", None) or data.source_id, axes)
        snapshot.payload = {
            "image": image,
            "extent": tuple(extent),
            "aspect": aspect if aspect is not None else metadata.get("drawing_aspect"),
            "title": title,
            "xlabel": xlabel,
            "ylabel": ylabel,
            "level_info": _level_info(grid.samples if grid is not None else image, state),
            "intensity_label": intensity_label,
            "automatic_labels": ("intensity_label",) if not value_label else (),
            "display": copy.deepcopy(state["display"]),
            "render_quality": copy.deepcopy(state["render_quality"]),
            "display_smoothing": state["display_smoothing"],
        }
        if grid is not None:
            snapshot.payload["rotation_grid"] = grid
            if e_flipped:
                snapshot.payload["flip_grid_y"] = True
                snapshot.payload["extent"] = (*extent[:2], extent[3], extent[2])
        if enhancement is not None:
            snapshot.payload["enhancement"] = enhancement
            if enhancement.get("active"):
                snapshot.payload["intensity_label"] = "Background intensity (a.u.)"
                snapshot.payload["automatic_labels"] = ("intensity_label",)
        snapshot.source_page_title = title or snapshot.source_page_title
        return snapshot

    if kind is not DataKind.VOLUME_3D:
        raise ContractError(ErrorCode.UNSUPPORTED_FORMAT, "出版图快照只支持 1D / 2D / 3D 页面数据。")
    snapshot = _new_snapshot(page, view="3d", family="3d", source_session_id=source_session)
    snapshot.cmap_name = state["colormap"]
    snapshot.levels_params = state["levels"]
    snapshot.locked_range = state["locked_range"]
    snapshot.coords = coords
    snapshot.coord_sources = coord_sources
    snapshot.coord_units = coord_units
    snapshot.source_desc = _source_desc(page, metadata, coords)
    snapshot.source_revision = revision
    volume = np.asarray(data.array, dtype=np.float32)
    if volume.ndim != 3 or volume.size == 0:
        raise ContractError(ErrorCode.UNSUPPORTED_FORMAT, "3D 出版图快照需要非空三维体数据。")
    full_shape_raw = metadata.get("source_shape")
    full_shape = volume.shape
    if isinstance(full_shape_raw, (list, tuple, np.ndarray)) and len(full_shape_raw) >= 3:
        try:
            candidate = tuple(int(value) for value in full_shape_raw[:3])
            if all(size > 0 for size in candidate):
                full_shape = candidate
        except Exception:
            full_shape = volume.shape
    snapshot_axes = tuple(getattr(data, "axes", ()) or ())
    computed_bounds = []
    for index, role in enumerate(("X", "Y", "E")):
        full_values = np.asarray(coords.get(role, ()), dtype=np.float64).reshape(-1)
        axis = snapshot_axes[index] if index < len(snapshot_axes) else None
        shown = (
            np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
            if axis is not None else np.asarray([], dtype=np.float64)
        )
        if full_values.size and shown.size:
            def nearest(value: float) -> int:
                hits = np.nonzero(np.isclose(full_values, float(value), rtol=1e-7, atol=1e-9))[0]
                return int(hits[0]) if hits.size else int(np.argmin(np.abs(full_values - float(value))))
            low_index, high_index = nearest(shown[0]), nearest(shown[-1])
            computed_bounds.extend(sorted((low_index, high_index)))
        else:
            computed_bounds.extend([0, int(volume.shape[index]) - 1])
    data_bounds = tuple(int(value) for value in computed_bounds)
    if tuple(data_bounds[2 * i + 1] - data_bounds[2 * i] + 1 for i in range(3)) != tuple(volume.shape):
        data_bounds = (0, volume.shape[0] - 1, 0, volume.shape[1] - 1, 0, volume.shape[2] - 1)
    if tuple(full_shape) == tuple(volume.shape):
        candidate_shape = tuple(
            int(np.asarray(coords.get(role, ()), dtype=np.float64).size) for role in ("X", "Y", "E")
        )
        if all(
            candidate_shape[i] >= int(volume.shape[i]) and candidate_shape[i] > 0
            for i in range(3)
        ) and all(
            data_bounds[2 * i + 1] < candidate_shape[i] for i in range(3)
        ):
            full_shape = candidate_shape
    crop = metadata.get("crop_bounds")
    if isinstance(crop, (list, tuple, np.ndarray)) and len(crop) == 6:
        try:
            candidate = tuple(int(value) for value in crop)
            if tuple(candidate[2 * i + 1] - candidate[2 * i] + 1 for i in range(3)) == tuple(volume.shape):
                data_bounds = candidate
        except Exception:
            pass
    cropped = data_bounds != (0, volume.shape[0] - 1, 0, volume.shape[1] - 1, 0, volume.shape[2] - 1)
    spacing_source_id = (
        str(getattr(page, "source_id", "") or "")
        or str(getattr(data, "source_id", "") or "")
        or str(source_session_id or "")
        or None
    )
    spacing = _resolve_3d_spacing(data_service, spacing_source_id, full_shape)
    enhancement = state["enhancement"]
    level_info = _level_info(grid.samples if grid is not None else volume, state)
    axis_titles = []
    snapshot_axes = tuple(getattr(data, "axes", ()) or ())
    for index, key in enumerate(("X", "Y", "E")):
        axis = snapshot_axes[index] if index < len(snapshot_axes) else None
        label = str(getattr(axis, "label", "") or key) if axis is not None else key
        unit = coord_units.get(key)
        default_title = f"{label} ({unit})" if unit else label
        axis_titles.append(default_title)
    custom_3d = overrides.get("3d") or {}
    for index, key in enumerate(("X", "Y", "E")):
        override = custom_3d.get(key, custom_3d.get(key.lower()))
        if override is not None:
            axis_titles[index] = str(override)
    camera = _camera_for_page(ctx, workspace, page, params, metadata)
    opacity_multiplier = volume_opacity_multiplier_for_page(ctx, workspace, page_id, data)
    show_axes = True
    canvas_state = _extension_service(ctx, CANVAS_STATE_SERVICE)
    if canvas_state is not None:
        # 显示坐标是每视图状态：按「该页所在视图」取值，页面未打开视图时回落全局默认值。
        view_getter = getattr(canvas_state, "show_view_axes", None)
        getter = getattr(canvas_state, "show_3d_axes", None)
        view_id = _page_view_id(workspace, str(getattr(page, "page_id", "") or ""))
        try:
            if view_id and callable(view_getter):
                show_axes = bool(view_getter(view_id))
            elif callable(getter):
                show_axes = bool(getter())
        except Exception:
            show_axes = True
    elif "show_3d_axes" in params:
        show_axes = bool(params.get("show_3d_axes"))
    background_style = state["display"].get("background_style") or {}
    snapshot.camera = camera
    snapshot.home_frame_index = metadata.get("frame_index")
    if snapshot.home_frame_index is None and params.get("frame_index") is not None:
        try:
            snapshot.home_frame_index = int(params.get("frame_index"))
        except Exception:
            snapshot.home_frame_index = None
    render_quality_payload = copy.deepcopy(state["render_quality"])
    if state.get("has_explicit_smoothing"):
        from bandscope.core.display_style import effective_volume_quality

        render_quality_payload = effective_volume_quality(
            render_quality_payload, state["display_smoothing"]
        )
    payload = {
        "volume": volume,
        "data_bounds": data_bounds,
        "full_shape": tuple(int(size) for size in full_shape),
        "spacing": spacing,
        "clip_render_bounds": None,
        "include_zero": False,
        "opacity_mode": str(background_style.get("opacity_mode") or "linear"),
        "opacity_multiplier": opacity_multiplier,
        "show_axes": show_axes,
        "viewport_aspect": 1.0,
        "level_info": level_info,
        "intensity_label": "Background intensity (a.u.)" if enhancement is not None and enhancement.get("active") else "Intensity (a.u.)",
        "automatic_labels": ("intensity_label",),
        "axis_titles": axis_titles,
        "enhancement": copy.deepcopy(enhancement) if enhancement is not None else None,
        "display": copy.deepcopy(state["display"]),
        "render_quality": render_quality_payload,
        "display_smoothing": state["display_smoothing"],
        "time_range": metadata.get("time_range"),
        "time_interval": metadata.get("time_interval"),
        "frame_index": metadata.get("frame_index"),
        "crop_bounds": list(data_bounds) if cropped else metadata.get("crop_bounds"),
        "rotation_deg": float(metadata.get("rotation_deg", data.rotation_deg) or 0.0),
        "e_flipped": bool(metadata.get("e_flipped", data.e_flipped)),
    }
    if grid is not None:
        payload["rotation_grid"] = grid
        payload["clip_render_bounds"] = volume_clip(data_bounds, spacing)
    snapshot.payload = payload
    return snapshot


def _axis_label_text(axis: Any, fallback: str = "") -> str:
    if axis is None:
        return fallback
    label = str(getattr(axis, "label", "") or "")
    unit = str(getattr(axis, "unit", "") or "")
    if label and unit:
        return f"{label} ({unit})"
    return label or unit or fallback


__all__ = [
    "CANVAS_STATE_SERVICE",
    "DISPLAY_STATE_SERVICE",
    "curve_view_for_page",
    "page_params",
    "publication_snapshot_from_data",
    "volume_opacity_multiplier",
    "volume_opacity_multiplier_for_page",
]
