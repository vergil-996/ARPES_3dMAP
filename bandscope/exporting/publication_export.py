# -*- coding: utf-8 -*-
"""图片导出：快照捕获与导出协调。

- ``capture_snapshot(window)`` 在 GUI 线程冻结当前页的完整科学状态：
  复用 ``_compute_render_context`` + ``_render_context_for_visual_flip``
  得到与屏幕一致的显示语义，然后复制所需数组；不从 worker 线程读取
  Qt 控件，不触碰 VisualEngine 类级共享色阶状态。
- ``render_and_save`` 用同一 renderer 生成预览与正式文件；原子写入。
- 主视图状态（相机、色阶锁定、页面、数据）在导出前后保持逐位一致。
"""
from __future__ import annotations

import datetime
import copy
import os
import re
import uuid
from types import SimpleNamespace
from typing import Any, Dict, Optional, Tuple

import numpy as np
from bandscope.exporting.curve_presentation import source_revision
from bandscope.core.crop_model import waterfall_offsets
from bandscope.core.result_1d import build_1d_publication_payload, build_result_1d_model
from bandscope.core.display_style import is_independent
from bandscope.rendering.path_slice import axis_edges, matching_colorbar, segment_rgba

from bandscope.exporting.publication_models import (
    DEFAULT_STYLE_ID,
    FAMILY_FORMATS,
    OutputOptions,
    PublicationSnapshot,
    axis_label,
    intensity_label_for,
    load_output_options,
    load_overrides,
    load_style_id,
    resolve_style,
    save_output_options,
    save_overrides,
    save_style_id,
    validate_overrides,
    view_family_for,
)
from bandscope.exporting.publication_renderers import (
    RenderError,
    compute_level_info,
    render_snapshot,
    save_figure,
)


class ExportError(Exception):
    """导出前置条件不满足（无数据/配置页/非均匀网格等）。"""


# ---------------------------------------------------------------------------
# 坐标与标签
# ---------------------------------------------------------------------------

_UNIFORM_RTOL = 1e-5


def _fits_rounded_uniform_grid(coords: np.ndarray, values: np.ndarray) -> bool:
    """检查是否存在一条直线同时落入所有原精度坐标的舍入区间。

    固定步长后，每个点给出允许的截距区间；最冲突的一对区间决定步长搜索方向。
    """
    with np.errstate(over="ignore"):
        below = values - np.nextafter(coords, coords.dtype.type(-np.inf))
        above = np.nextafter(coords, coords.dtype.type(np.inf)) - values
    center = int(np.argmin(np.abs(values)))
    indices = np.arange(values.size, dtype=np.float64) - center
    centered = values - values[center]
    lower = centered - np.where(np.isfinite(below), below, above) / 2
    upper = centered + np.where(np.isfinite(above), above, below) / 2
    span = values.size - 1
    min_step = (lower[-1] - upper[0]) / span
    max_step = (upper[-1] - lower[0]) / span
    while min_step <= max_step:
        step = min_step + (max_step - min_step) / 2
        lower_intercepts = lower - step * indices
        upper_intercepts = upper - step * indices
        lower_index = int(np.argmax(lower_intercepts))
        upper_index = int(np.argmin(upper_intercepts))
        if lower_intercepts[lower_index] <= upper_intercepts[upper_index]:
            return True
        if lower_index > upper_index:
            min_step = np.nextafter(step, np.inf)
        else:
            max_step = np.nextafter(step, -np.inf)
    return False


def _check_uniform(coords: np.ndarray, axis_key: str) -> None:
    """保留原有步长容差，允许低精度坐标的舍入误差，不重采样网格。"""
    coords = np.asarray(coords).ravel()
    values = coords.astype(np.float64, copy=False)
    if np.isfinite(values).all():
        with np.errstate(over="ignore"):
            diffs = np.diff(values)
        if np.isfinite(diffs).all() and (np.all(diffs > 0) or np.all(diffs < 0)):
            if diffs.size < 2:
                return
            scale = max(1e-12, float(np.max(np.abs(diffs))))
            if float(np.max(np.abs(diffs - np.median(diffs)))) <= _UNIFORM_RTOL * scale + 1e-12:
                return
            if (coords.dtype.kind == "f" and coords.dtype.itemsize < values.dtype.itemsize
                    and _fits_rounded_uniform_grid(coords, values)):
                return
    raise ExportError(
        f"{axis_key} 轴坐标为非均匀网格，首版科研导出暂不支持该网格；"
        "请在主视图中确认坐标来源。"
    )


def _coord_meta(window) -> Tuple[Dict[str, np.ndarray], Dict[str, str], Dict[str, Optional[str]]]:
    core = window.core
    coords = {}
    for key in ("X", "Y", "E", "delay"):
        values = core.coords.get(key)
        if values is None:
            values = np.arange(core.raw_data.shape[{"X": 0, "Y": 1, "E": 2, "delay": 3}[key]])
        coords[key] = np.asarray(values).ravel().copy()
    sources = dict(getattr(core, "coord_sources", {}) or {})
    units = dict(getattr(core, "coord_units", {}) or {})
    for key in coords:
        sources.setdefault(key, "index")
        units.setdefault(key, None)
    return coords, sources, units


def _context_xlabel_axis_key(xlabel: str) -> Optional[str]:
    text = str(xlabel or "").lower()
    if "energy" in text or text.startswith("e"):
        return "E"
    if "delay" in text or "time" in text:
        return "delay"
    if "kx" in text:
        return "X"
    if "ky" in text:
        return "Y"
    return None


def _resolve_xlabel(xlabel: str, coords, sources, units) -> str:
    """1D 语境的横轴标签：能量/延迟轴按坐标来源重建，其余保留原样。"""
    key = _context_xlabel_axis_key(xlabel)
    if key is None:
        return str(xlabel or "")
    return axis_label(key, sources.get(key, "index"), units.get(key))


def _custom_axis_titles(window, page_id: str, view: str, context) -> Dict[str, str]:
    """主画布上的自定义轴名（没改过的轴不出现在结果里）。

    导出侧的自动轴名因此跟随主画布；截图样式的 ``xlabel_text`` /
    ``ylabel_text`` / ``zlabel_text`` 覆盖仍然优先，拖动位置不参与导出排版。
    """
    getter = getattr(window, "_axis_title_snapshot_texts", None)
    if getter is None:
        return {}
    try:
        return dict(getter(page_id, view, context))
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# 快照捕获（GUI 线程）
# ---------------------------------------------------------------------------


def capture_snapshot(window) -> PublicationSnapshot:
    """冻结当前页的完整科学显示状态。必须在 GUI 线程调用。"""
    workspace = getattr(window, "left_workspace", None)
    spec = None
    current_getter = getattr(workspace, "current_spec", None)
    home_getter = getattr(workspace, "home_spec", None)
    if callable(current_getter):
        spec = current_getter()
    if spec is None and callable(home_getter):
        spec = home_getter()
    if spec is None or window.core.raw_data is None:
        raise ExportError("尚未加载数据，无法导出图片。")

    prepare_recipe = getattr(window, "_prepare_recipe_capture", None)
    if prepare_recipe is not None:
        prepare_recipe()
    context_getter = getattr(window, "_context_for_publication_capture", None)
    context = (context_getter(spec) if context_getter is not None
               else window._compute_render_context(spec))
    if context is None:
        raise ExportError("当前页没有可导出的完整结果。")
    if context.get("crop_empty"):
        raise ExportError("当前裁剪范围内没有有效数据。")
    render_context = window._render_context_for_visual_flip(context)
    if render_context is None:
        raise ExportError("当前页没有可导出的完整结果。")

    view = str(render_context.get("view"))
    family = view_family_for(view)
    if family is None or view == "config":
        raise ExportError("配置页不是科学结果，不支持图片导出。")

    coords, sources, units = _coord_meta(window)
    levels = tuple(float(v) for v in window._get_display_levels())
    cmap_name = str(window.page_render.get_selected_cmap())
    locked = None
    try:
        from bandscope.rendering.render_core import VisualEngine

        locked_range = VisualEngine.locked_data_range()
        locked = (
            (float(locked_range[0]), float(locked_range[1]))
            if locked_range is not None
            else None
        )
    except Exception:
        locked = None

    snapshot = PublicationSnapshot(
        snapshot_id=uuid.uuid4().hex,
        source_page_id=spec.page_id,
        source_page_title=str(spec.title),
        page_kind=str(spec.page_kind),
        view=view,
        view_family=family,
        captured_at=datetime.datetime.now().isoformat(timespec="seconds"),
        cmap_name=cmap_name,
        levels_params=levels,
        locked_range=locked,
        coords=coords,
        coord_sources=sources,
        coord_units=units,
        source_desc=_build_source_desc(window, spec, render_context),
        source_revision=source_revision(window, spec),
        source_session_id=(
            window.__dict__.get("source_manager").active_id
            if window.__dict__.get("source_manager") is not None else None
        ),
    )
    try:
        home_spec = home_getter() if callable(home_getter) else None
    except Exception:
        home_spec = None
    if home_spec is spec and bool(getattr(getattr(window, "core", None), "has_time_axis", False)):
        try:
            snapshot.home_frame_index = int(window.timeline_bar.slider_time.value())
        except Exception:
            snapshot.home_frame_index = None

    display_fields = None
    if view in {"2d", "3d"}:
        state_getter = getattr(window, "_enhancement_state", None)
        state = state_getter(spec) if state_getter is not None else None
        prepare = getattr(window, "_prepare_display_statistics", None)
        if prepare is not None and prepare(context, spec, state):
            raise ExportError("强度范围仍在后台统计，请等待精确结果完成后导出。")
        getter = getattr(window, "_enhancement_display", None)
        display_fields = getter(context, spec) if getter is not None else None
        background_style = (
            display_fields["background_style"] if display_fields is not None
            else window._enhancement_background_style()
        )
        snapshot.payload["display"] = {
            "state": copy.deepcopy(state),
            "background_style": copy.deepcopy(background_style),
            "background_level_info": (
                copy.deepcopy(display_fields["background_level_info"])
                if display_fields is not None else None
            ),
            "resolved_range": (
                tuple(display_fields["background_range"])
                if display_fields is not None else None
            ),
            "resolved": display_fields is not None,
        }

    if view == "3d":
        _freeze_3d(window, snapshot, render_context)
    elif view == "2d":
        _freeze_2d(window, snapshot, render_context)
    elif view == "path_slice":
        _freeze_path_slice(window, snapshot, render_context)
    elif view == "1d":
        _freeze_1d(window, snapshot, render_context, spec)
    elif view == "1d_comparison":
        _freeze_1d_comparison(window, snapshot, render_context, spec)
    elif view == "waterfall":
        _freeze_waterfall(window, snapshot, render_context)
    else:
        raise ExportError(f"暂不支持导出的视图类型：{view}")
    snapshot.payload["render_quality"] = dict(window.render_quality)
    _freeze_enhancement(
        window, snapshot, spec, context, render_context, display_fields=display_fields,
    )
    capture_recipe = getattr(window, "_capture_view_recipe", None)
    if capture_recipe is not None:
        try:
            snapshot.view_recipe = capture_recipe(snapshot, context)
        except Exception as exc:
            snapshot.recipe_error = str(exc)
    return snapshot


def _freeze_enhancement(window, snapshot, spec, context, render_context, *, display_fields=None):
    getter = getattr(window, "_enhancement_display", None)
    fields = display_fields if display_fields is not None else (
        getter(context, spec) if getter is not None else None
    )
    if fields is None:
        return
    from bandscope.core.local_enhancement import physical_bounds
    from bandscope.processing.local_enhancement import orient_2d

    frozen = {"color": np.array(fields["color"], copy=True),
              "alpha": np.array(fields["alpha"], copy=True),
              "background_level_info": dict(fields["background_level_info"]),
              "background_style": copy.deepcopy(fields["background_style"]),
              "background_range": tuple(fields["background_range"]),
              "independent": bool(fields.get("independent")),
              "opacity_unit_distance": float(fields["opacity_unit_distance"]),
              "common": fields["common"], "active": fields["active"],
              "revision": fields["revision"], "regions": []}
    frozen["color_rules"] = copy.deepcopy(fields.get("color_rules"))
    for region in fields["regions"]:
        record = copy.deepcopy({key: value for key, value in region.items() if key != "slices"})
        if snapshot.view == "2d":
            record["display_bounds"] = physical_bounds(context, region["bounds"])
        else:
            record["render_bounds"] = window.core.logical_to_render_bounds(region["bounds"], snapshot.payload["full_shape"], clamp=False)
        frozen["regions"].append(record)
    if snapshot.view == "2d":
        from bandscope.rendering.local_enhancement import region_layers_2d
        frozen["layers"] = copy.deepcopy(region_layers_2d(fields, context["data"],
                                                        render_context["slice_info"], context["coords"]))
        info = render_context["slice_info"]
        frozen["color"] = orient_2d(frozen["color"], info).copy()
        frozen["alpha"] = orient_2d(frozen["alpha"], info).copy()
    snapshot.payload["enhancement"] = frozen
    snapshot.payload["level_info"] = frozen["background_level_info"]
    if frozen["active"]:
        snapshot.payload["intensity_label"] = "Background intensity (a.u.)"


def _build_source_desc(window, spec, render_context) -> str:
    """面板顶部展示的来源信息（位于预览图片之外）。"""
    parts = [str(spec.title)]
    time_page_editable = getattr(window, "_time_page_editable", None)
    if callable(time_page_editable):
        time_enabled = bool(time_page_editable(spec))
    else:
        time_enabled = spec.page_kind in getattr(window, "TIME_INTERVAL_PAGE_KINDS", ())
    if time_enabled and window.core.has_time_axis:
        t_low, t_up = window._time_indices_for_spec(spec)
        delay_coords = window.core.coords.get("delay")
        delays = np.asarray([] if delay_coords is None else delay_coords, dtype=np.float64).ravel()
        if delays.size <= max(t_low, t_up):
            return " · ".join(parts)
        describe = getattr(window, "_scan_interval_description", None)
        if callable(describe):
            parts.append(describe(t_low, t_up))
        elif t_up > t_low:
            parts.append(f"时间积分 {t_low}~{t_up}（delay {delays[t_low]:.4g}~{delays[t_up]:.4g}）")
        else:
            parts.append(f"帧 {t_low}（delay {delays[t_low]:.4g}）")
    return " · ".join(parts)


def _freeze_3d(window, snapshot: PublicationSnapshot, render_context) -> None:
    data = np.array(render_context["data"], dtype=np.float32, copy=True)
    if data.ndim != 3:
        raise ExportError("3D 导出需要三维体数据。")
    full_shape = tuple(int(v) for v in render_context.get("full_shape", data.shape))
    data_bounds = render_context.get("data_bounds")
    if data_bounds is None:
        data_bounds = (0, data.shape[0] - 1, 0, data.shape[1] - 1, 0, data.shape[2] - 1)
    data_bounds = tuple(int(v) for v in data_bounds)

    # 绘制比例给出的世界间距：导出必须与屏幕同一份，否则出图与画面对不上。
    spacing_hook = getattr(window, "_drawing_spacing", None)
    world_spacing = spacing_hook(full_shape) if callable(spacing_hook) else None
    if world_spacing is None:
        from bandscope.core.drawing_ratio import legacy_full_spacing

        world_spacing = legacy_full_spacing(full_shape)

    clip_ranges = render_context.get("clip_ranges")
    clip_render = None
    if clip_ranges is not None:
        clip_shape = render_context.get("full_shape", data.shape)
        clip_render = window.core.logical_to_render_bounds(
            clip_ranges, clip_shape, spacing=world_spacing)
        clip_render = [float(v) for v in clip_render]

    include_zero = bool(render_context.get("include_zero", False))
    display = snapshot.payload.get("display") or {}
    style = display.get("background_style")
    cached_info = None if is_independent(style) else display.get("background_level_info")
    level_info = cached_info or compute_level_info(
        data, snapshot.levels_params, include_zero=include_zero,
        locked_range=snapshot.locked_range,
        style=display.get("background_style"),
        resolved_range=display.get("resolved_range"),
    )

    # 扩展效果：与主视图共用同一份对齐逻辑，把已解析到体素的一维倍率冻结进
    # 快照。离屏渲染不再读实时控件，参数改动也不会让已捕获的图片跟着变。
    frozen_multiplier = getattr(window, "_recipe_frozen_multiplier", None)
    opacity_multiplier = frozen_multiplier(render_context) if frozen_multiplier is not None else None
    session = window.__dict__.get("plugin_session")
    if opacity_multiplier is None and session is not None and session.manager.records:
        try:
            context = session.build_context(window, render_context)
            opacity_multiplier = session.voxel_multiplier(context, render_context)
        except Exception:
            opacity_multiplier = None

    for key in ("X", "Y", "E"):
        _check_uniform(snapshot.coords[key], key)

    camera = _capture_camera(window)
    plotter = window.plotter
    viewport_aspect = max(plotter.width(), 1) / max(plotter.height(), 1)
    restored_view = window.__dict__.get("_restored_recipe_views", {}).get(snapshot.source_page_id, {})
    if restored_view.get("viewport_aspect"):
        viewport_aspect = restored_view["viewport_aspect"]
    custom_3d = _custom_axis_titles(
        window, snapshot.source_page_id, "3d", render_context
    )

    snapshot.camera = camera
    background_style = display.get("background_style") or window._enhancement_background_style()
    show_axes = True
    show_3d_axes = getattr(window, "show_3d_axes", None)
    if callable(show_3d_axes):
        show_axes = bool(show_3d_axes())
    else:
        legacy_switch = getattr(getattr(window, "timeline_bar", None), "switch_axes", None)
        if legacy_switch is not None:
            show_axes = bool(legacy_switch.isChecked())
    snapshot.payload.update({
        "volume": data,
        "data_bounds": data_bounds,
        "full_shape": full_shape,
        "spacing": tuple(float(value) for value in world_spacing),
        "clip_render_bounds": clip_render,
        "include_zero": include_zero,
        "opacity_mode": background_style["opacity_mode"],
        "opacity_multiplier": opacity_multiplier,
        "show_axes": show_axes,
        "viewport_aspect": float(viewport_aspect),
        "automatic_labels": ("intensity_label",),
        "level_info": level_info,
        "intensity_label": intensity_label_for(
            derivative=render_context.get("derivative_axis") is not None
        ),
        "axis_titles": [
            custom_3d.get(key, snapshot.axis_label(key)) for key in ("X", "Y", "E")
        ],
    })


def _capture_camera(window) -> Dict[str, Any]:
    """复制相机完整状态（position/focal/view-up/投影/裁剪范围）。"""
    camera = window.plotter.camera
    payload: Dict[str, Any] = {
        "position": tuple(float(v) for v in camera.position),
        "focal_point": tuple(float(v) for v in camera.focal_point),
        # pyvista 0.47 的 Camera 没有 view_up 属性（VTK 侧才是 GetViewUp），
        # 误用会抛 PyVistaAttributeError；在 Qt 槽里未捕获异常会 qFatal 崩溃。
        "view_up": tuple(float(v) for v in camera.up),
        "parallel_projection": False,
    }
    try:
        payload["parallel_projection"] = bool(camera.GetParallelProjection())
        payload["parallel_scale"] = float(camera.GetParallelScale())
        payload["view_angle"] = float(camera.GetViewAngle())
        payload["clipping_range"] = tuple(float(v) for v in camera.clipping_range)
    except Exception:
        pass
    return payload


def _freeze_2d(window, snapshot: PublicationSnapshot, render_context) -> None:
    """冻结 2D 显示图：精确复刻 render_2d_slice 的显示变换（一次且仅一次）。"""
    data = np.asarray(render_context["data"], dtype=np.float64)
    slice_info = dict(render_context["slice_info"])
    coords = snapshot.coords
    xp, yp, zp = coords["X"], coords["Y"], coords["E"]

    idx = int(slice_info["axis"])
    axis_views = {
        0: ("X", "Y", "E", [yp[0], yp[-1], zp[0], zp[-1]]),
        1: ("Y", "X", "E", [xp[0], xp[-1], zp[0], zp[-1]]),
        2: ("E", "X", "Y", [xp[0], xp[-1], yp[0], yp[-1]]),
    }
    sliced_label, x_key, y_key, ext = axis_views.get(idx, axis_views[2])

    img = np.array(data.T, dtype=np.float64, copy=True)

    mode = slice_info.get("mode")
    if mode == "integral":
        low, up = slice_info["range"]
        title = f"{sliced_label}-Integral ({low}~{up})"
    else:
        title = f"{sliced_label}-Slice ({slice_info.get('index')})"
    title = slice_info.get("title_override", title)
    ext = slice_info.get("extent_override", ext)
    ext = [float(value) for value in ext]

    # 与主视图一致：E 轴翻转是画面镜像，像素与 E 轴刻度一起反向，ext 交给
    # render_2d 的 set_ylim 后自然成为降序刻度。
    if slice_info.get("display_e_flip") and idx in (0, 1):
        img = np.flip(img, axis=0)
        ext[2], ext[3] = ext[3], ext[2]

    plot_axes = render_context.get("plot_axes")
    if plot_axes:
        x_key = plot_axes.get("x_key", x_key)
        y_key = plot_axes.get("y_key", y_key)

    _check_uniform(snapshot.coords[x_key], x_key)
    _check_uniform(snapshot.coords[y_key], y_key)

    display = snapshot.payload.get("display") or {}
    style = display.get("background_style")
    cached_info = None if is_independent(style) else display.get("background_level_info")
    level_info = cached_info or compute_level_info(
        img, snapshot.levels_params, locked_range=snapshot.locked_range,
        style=display.get("background_style"), resolved_range=display.get("resolved_range"),
    )
    aspect = None
    aspect_hook = getattr(window, "_drawing_aspect", None)
    if callable(aspect_hook):
        try:
            aspect = aspect_hook(idx)
        except Exception:
            aspect = None
    custom = _custom_axis_titles(window, snapshot.source_page_id, "2d", render_context)
    snapshot.payload.update({
        "image": img,
        "extent": ext,
        "aspect": aspect,
        "title": str(title),
        "automatic_labels": (("intensity_label",) if "title_override" in slice_info
                             else ("title", "intensity_label")),
        "xlabel": custom.get(
            "x",
            axis_label(
                x_key, snapshot.coord_sources.get(x_key, "index"),
                snapshot.coord_units.get(x_key),
            ),
        ),
        "ylabel": custom.get(
            "y",
            axis_label(
                y_key, snapshot.coord_sources.get(y_key, "index"),
                snapshot.coord_units.get(y_key),
            ),
        ),
        "level_info": level_info,
        "intensity_label": intensity_label_for(
            derivative=render_context.get("derivative_axis") is not None
        ),
    })


def _freeze_path_slice(window, snapshot: PublicationSnapshot, render_context) -> None:
    sample = render_context["path_sample"]
    model = render_context["path_model"]
    energy = np.asarray(sample.energy, dtype=np.float64)
    descending = energy.size > 1 and energy[0] > energy[-1]
    segments = []
    first_info = None
    for item in sample.segments:
        values = np.asarray(item.intensity, dtype=np.float64)
        k = np.linspace(item.start_k, item.end_k, values.shape[0])
        if descending:
            values = np.flip(values, axis=1)
        rgba, info = segment_rgba(
            values, model.segments[item.index], snapshot.cmap_name,
            locked_range=snapshot.locked_range,
        )
        if item.index and rgba.shape[0]:
            rgba[0, :, 3] = 0.0
        first_info = first_info or info
        segments.append({"k": k.copy(), "rgba": np.transpose(rgba, (1, 0, 2)).copy()})
    colorbar = matching_colorbar(model, sample, snapshot.locked_range)
    colorbar_payload = None
    if colorbar is not None:
        info, style = colorbar
        colorbar_payload = {
            "level_info": dict(info),
            "intensity_map": str(style.intensity_map),
        }
    edges = axis_edges(energy)
    y_edges = [float(edges[0]), float(edges[-1])]
    if bool(render_context.get("display_e_flip")):
        y_edges.reverse()
    snapshot.payload.update({
        "path_segments": segments,
        "energy": np.array(energy, copy=True),
        "node_k": np.asarray(sample.node_k, dtype=np.float64).copy(),
        "node_names": [node.label for node in model.nodes],
        "show_guides": bool(model.show_guides),
        "show_labels": bool(model.show_labels),
        "extent": [float(sample.k[0]), float(sample.k[-1]), *y_edges],
        "title": str(render_context.get("title") or model.path_name()),
        "xlabel": sample.calibration.label,
        "ylabel": window._axis_label_text("E"),
        "path_colorbar": colorbar_payload,
        "automatic_labels": ("intensity_label",),
        "level_info": colorbar_payload["level_info"] if colorbar_payload else first_info,
        "intensity_label": (
            f"Intensity · {model.segment_name(model.selected[0])}"
            if len(model.selected) == 1 else intensity_label_for()
        ),
    })


def _ascending_xy(x_data, y_data):
    """与主视图 _ascending_curve_data 一致：降序横轴翻为升序显示。"""
    x = np.asarray(x_data, dtype=np.float64).ravel().copy()
    y = np.asarray(y_data, dtype=np.float64).ravel().copy()
    if x.size > 1 and x.size == y.size and x[0] > x[-1]:
        x = np.flip(x, axis=0)
        y = np.flip(y, axis=0)
    return x, y


def _result_1d_model(window, snapshot: PublicationSnapshot, render_context, spec=None):
    """1D 结果页的唯一模型：优先用该页冻结的坐标来源，否则用当前快照的坐标元数据。"""
    if spec is None:
        spec = SimpleNamespace(
            page_id=snapshot.source_page_id,
            title=snapshot.source_page_title,
            page_kind=snapshot.page_kind,
            params={},
        )
    core = getattr(window, "core", None)
    return build_result_1d_model(
        spec,
        render_context,
        coord_sources=render_context.get("source_coord_sources") or snapshot.coord_sources,
        coord_units=render_context.get("source_coord_units") or snapshot.coord_units,
        axis_assignment=getattr(core, "axis_assignment", None),
        display_e_flip=bool(render_context.get("display_e_flip")),
    )


def _freeze_1d(window, snapshot: PublicationSnapshot, render_context, spec=None) -> None:
    context = (
        render_context if render_context.get("view") == "1d"
        else dict(render_context, view="1d")
    )
    model = _result_1d_model(window, snapshot, context, spec)
    try:
        snapshot.payload = build_1d_publication_payload(model)
    except ValueError as exc:
        raise ExportError(str(exc)) from exc


def _freeze_1d_comparison(
    window, snapshot: PublicationSnapshot, render_context, spec=None
) -> None:
    context = (
        render_context if render_context.get("view") == "1d_comparison"
        else dict(render_context, view="1d_comparison")
    )
    model = _result_1d_model(window, snapshot, context, spec)
    try:
        snapshot.payload = build_1d_publication_payload(model)
    except ValueError as exc:
        raise ExportError(str(exc)) from exc


def _freeze_waterfall(window, snapshot: PublicationSnapshot, render_context) -> None:
    energy = np.asarray(render_context["energy_axis"], dtype=np.float64).ravel().copy()
    curves = np.array(render_context["curves"], dtype=np.float64, copy=True)
    if curves.ndim != 2 or curves.size == 0:
        raise ExportError("瀑布图没有可导出的曲线。")
    # 与 _render_waterfall_plot 一致：能量轴升序显示
    if energy.size > 1 and energy[0] > energy[-1]:
        energy = np.flip(energy, axis=0)
        curves = np.flip(curves, axis=1)
    k_values = np.asarray(render_context["k_values"], dtype=np.float64).ravel().copy()

    ylabel = axis_label(
        "E", snapshot.coord_sources.get("E", "index"), snapshot.coord_units.get("E")
    )
    snapshot.payload = {
        "energy_axis": energy,
        "curves": curves,
        "k_values": k_values,
        "offset_step": float(render_context.get("offset_step", 1.2)),
        "curve_offsets": waterfall_offsets(render_context).copy(),
        "curve_ids": [f"{render_context.get('k_axis_key', 'k')}:{int(i)}" for i in
                      render_context.get("sample_indices", np.arange(len(curves)))],
        "palette_slots": np.asarray(render_context.get("sample_indices", np.arange(len(curves)))).copy(),
        "palette_span": len(snapshot.coords.get(render_context.get("k_axis_key", ""), k_values)),
        "title": str(render_context.get("title") or snapshot.source_page_title),
        "xlabel": str(render_context.get("xlabel") or "Intensity (normalized, arb. u.)"),
        "automatic_labels": () if render_context.get("xlabel") else ("xlabel",),
        "ylabel": ylabel,
        "flip_axis": "y" if bool(render_context.get("display_e_flip")) else None,
    }


# ---------------------------------------------------------------------------
# 样式/输出偏好解析
# ---------------------------------------------------------------------------


def committed_style_for(settings, family: str):
    style_id = load_style_id(settings, family) or DEFAULT_STYLE_ID[family]
    style = resolve_style(family, style_id)
    overrides = load_overrides(settings, family, style.style_id)
    return style, overrides


def commit_style(settings, family: str, style_id: str, overrides) -> None:
    save_style_id(settings, family, style_id)
    save_overrides(settings, family, style_id, validate_overrides(family, overrides))


def output_options_for(settings, family: str) -> OutputOptions:
    options = load_output_options(settings)
    if options.fmt not in FAMILY_FORMATS.get(family, ("png",)):
        options = options.with_updates(fmt="png")
    return options


def persist_output_options(settings, options: OutputOptions) -> None:
    save_output_options(settings, options)


# ---------------------------------------------------------------------------
# 渲染与保存
# ---------------------------------------------------------------------------


def safe_filename(text: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", str(text or "").strip())
    return cleaned.strip("_") or "figure"


def default_filename(snapshot, style, options: OutputOptions) -> str:
    return f"{safe_filename(snapshot.source_page_title)}_{style.style_id}.{options.fmt}"


def render_and_save(snapshot, style, overrides, options: OutputOptions, path: str, *, presentation=None) -> None:
    """同一 renderer 生成正式文件；原子写入；失败不损坏旧文件。"""
    if options.fmt not in FAMILY_FORMATS.get(snapshot.view_family, ("png",)):
        raise ExportError(f"当前视图族不支持 {options.fmt.upper()} 输出。")
    kwargs = {"presentation": presentation} if presentation is not None else {}
    fig = render_snapshot(snapshot, style, overrides, options, dpi=int(options.dpi), **kwargs)
    try:
        save_figure(fig, path, options)
    finally:
        fig.clear()
