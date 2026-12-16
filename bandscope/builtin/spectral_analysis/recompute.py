# -*- coding: utf-8 -*-
"""结果页时间/轴区间改动后的冻结来源重算：与创建路径共用 sources 口径。"""
from __future__ import annotations

import copy
from typing import Any, Dict, Mapping, Optional

import numpy as np

from bandscope.processing.edc_operation import (
    integrate_source_selection,
    selection_snapshot,
)

from . import common, contexts, sources
from .common import (
    PAGE_KIND_EDC,
    PAGE_KIND_ENERGY_DOS,
    SPATIAL_KEYS,
    canonical_kind,
    log10_curve_y,
    normalize_curve_snapshot,
    page_params,
)
from .intervals import canonical_source_kind, edc_recomputable, time_override_interval


def _finite_float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not np.isfinite(number):
        return None
    return number


def _page_id(page: Any) -> str:
    return str(getattr(page, "page_id", "") or "")


def recompute_edc_curves(
    page: Any,
    params: Mapping[str, Any],
    data: Any,
    *,
    log: bool = False,
    cancel: Any = None,
) -> Optional[Dict[str, Any]]:
    """按页面 time_interval 覆盖值重建冻结 EDC 来源并重算逐曲线数据。"""
    if cancel is not None:
        checker = getattr(cancel, "raise_if_cancelled", None)
        if callable(checker):
            checker()
    override = time_override_interval(params)
    if override is None or data is None:
        return None
    frozen = params.get("edc_source")
    if not isinstance(frozen, Mapping):
        return None
    source_kind = canonical_source_kind(frozen.get("page_kind"))
    if source_kind is None:
        return None
    source_params = frozen.get("params")
    if not isinstance(source_params, Mapping):
        return None
    effective = copy.deepcopy(dict(source_params))
    effective["time_interval"] = dict(override.as_dict(), axis_key="delay")
    effective["time_range"] = None
    effective["frame_index"] = None
    result_page_id = _page_id(page)
    source_page_id = str(
        params.get("source_page_id")
        or source_params.get("source_page_id")
        or ""
    )
    rotation = _finite_float(frozen.get("rotation_angle"))
    source_title = str(params.get("source_title") or "")
    if source_kind == "home":
        prepared = sources.prepare_home_edc_source(
            data,
            effective,
            source_page_id=source_page_id or result_page_id,
            source_title=source_title,
            time_override=override,
            raw_page_id=result_page_id or source_page_id,
            rotation_override=rotation,
        )
    else:
        prepared = sources.prepare_axis_edc_source(
            data,
            effective,
            source_kind,
            source_page_id_fallback=result_page_id or source_page_id,
            source_title=source_title,
            time_override=override,
            rotation_override=rotation,
        )
    saved_curves = [params.get("base_curve"), *list(params.get("overlay_curves") or ())]
    metadata_items = params.get("curve_metadata")
    if not isinstance(metadata_items, (list, tuple)):
        return None
    metadata_by_id = {
        str(item.get("curve_id")): item
        for item in metadata_items
        if isinstance(item, Mapping)
    }
    time_metadata = dict(getattr(prepared, "time_metadata", None) or {})
    out_curves = []
    out_metadata = []
    for saved in saved_curves:
        if not isinstance(saved, Mapping):
            return None
        normalized = normalize_curve_snapshot(saved)
        if normalized is None:
            return None
        curve_id = str(normalized.get("curve_id") or "")
        meta_item = metadata_by_id.get(curve_id)
        if not isinstance(meta_item, Mapping) or not isinstance(meta_item.get("selection"), Mapping):
            return None
        selection = selection_snapshot(meta_item.get("selection"))
        curve = integrate_source_selection(prepared, selection)
        x_new = np.asarray(curve.energy, dtype=np.float64)
        saved_x = np.asarray(normalized.get("x_data"), dtype=np.float64)
        if saved_x.size and not np.array_equal(x_new, saved_x):
            return None
        y_new = np.asarray(curve.intensity, dtype=np.float64)
        if log:
            y_new = log10_curve_y(y_new)
        updated = copy.deepcopy(dict(saved))
        updated["x_data"] = x_new.astype(float).tolist()
        updated["y_data"] = np.asarray(y_new, dtype=np.float64).astype(float).tolist()
        updated_meta = copy.deepcopy(dict(meta_item))
        updated_meta["index_bounds"] = tuple(int(value) for value in curve.index_bounds)
        updated_meta.update(copy.deepcopy(time_metadata))
        out_curves.append(updated)
        out_metadata.append(updated_meta)
    return {
        "curves": out_curves,
        "curve_metadata": out_metadata,
        "source_page_kind": source_kind,
        "time_metadata": time_metadata,
    }


def recompute_edc_context(
    page: Any,
    params: Mapping[str, Any],
    data: Any,
    cancel: Any = None,
) -> Optional[Dict[str, Any]]:
    """EDC 单曲线页的时间重算上下文。"""
    if not edc_recomputable(params):
        return None
    result = recompute_edc_curves(page, params, data, log=False, cancel=cancel)
    if result is None or not result["curves"]:
        return None
    saved = normalize_curve_snapshot(params.get("base_curve"))
    if saved is None:
        return None
    curve = normalize_curve_snapshot(result["curves"][0])
    if curve is None:
        return None
    context = contexts._curve_context_base(
        curve["x_data"],
        curve["y_data"],
        title=str(getattr(page, "title", "") or saved.get("title") or "EDC Curve"),
        xlabel=saved.get("xlabel") or "Energy (eV)",
        ylabel="Intensity (a.u.)",
        x_axis_key=saved.get("x_axis_key") or "E",
        source_title=saved.get("source_title") or "",
        label=saved.get("label") or "",
        curve_id=saved.get("curve_id") or "main",
    )
    context["curve_metadata"] = copy.deepcopy(result["curve_metadata"])
    return contexts._replay_1d_context(context, params)


def recompute_generic_curve_context(
    page: Any,
    params: Mapping[str, Any],
    data: Any,
    cancel: Any = None,
) -> Optional[Dict[str, Any]]:
    """通用单曲线页：仅当携带可重算冻结 EDC 来源时按时间区间重算。"""
    if not edc_recomputable(params):
        return None
    result = recompute_edc_curves(page, params, data, log=False, cancel=cancel)
    if result is None or not result["curves"]:
        return None
    saved = normalize_curve_snapshot(params.get("base_curve"))
    if saved is None:
        return None
    curve = normalize_curve_snapshot(result["curves"][0])
    if curve is None:
        return None
    context = contexts._curve_context_base(
        curve["x_data"],
        curve["y_data"],
        title=str(getattr(page, "title", "") or saved.get("title") or "1D Curve"),
        xlabel=saved.get("xlabel") or "",
        ylabel="Intensity (a.u.)",
        x_axis_key=saved.get("x_axis_key") or "",
        source_title=saved.get("source_title") or "",
        label=saved.get("label") or "",
        curve_id=saved.get("curve_id") or "main",
    )
    context["curve_metadata"] = copy.deepcopy(result["curve_metadata"])
    if isinstance(params.get("plugin_analysis"), Mapping):
        context["plugin_analysis"] = copy.deepcopy(dict(params["plugin_analysis"]))
    return contexts._replay_1d_context(context, params)


def recompute_energy_dos_context(
    page: Any,
    params: Mapping[str, Any],
    data: Any,
    cancel: Any = None,
) -> Optional[Dict[str, Any]]:
    """Energy-DOS 页按 time_interval 覆盖值从冻结来源重新计算能谱曲线。"""
    override = time_override_interval(params)
    if override is None or data is None:
        return None
    source_kind = canonical_source_kind(params.get("source_page_kind"))
    source_params = params.get("source_params")
    if source_kind is None or not isinstance(source_params, Mapping):
        return None
    if cancel is not None:
        checker = getattr(cancel, "raise_if_cancelled", None)
        if callable(checker):
            checker()
    rotation = _finite_float(params.get("source_rotation_angle"))
    context_source = sources.build_source_context(
        data,
        source_kind=source_kind,
        params=source_params,
        raw_page_id=_page_id(page),
        source_page_id=params.get("source_page_id") or source_params.get("source_page_id"),
        time_override=override,
        rotation_override=rotation,
    )
    energy, intensity, xlabel = contexts.compute_energy_dos_curve(context_source)
    saved = normalize_curve_snapshot(params.get("base_curve")) or {}
    title = str(getattr(page, "title", "") or saved.get("title") or "Energy-DOS")
    source_title = str(saved.get("source_title") or params.get("source_title") or getattr(page, "title", "") or "")
    label = str(saved.get("label") or source_title or title)
    context = contexts._curve_context_base(
        energy,
        intensity,
        title=title,
        xlabel=saved.get("xlabel") or xlabel,
        ylabel="Intensity (a.u.)",
        x_axis_key=saved.get("x_axis_key") or "E",
        source_title=source_title,
        label=label,
        curve_id=saved.get("curve_id") or "main",
    )
    metadata_items = params.get("curve_metadata")
    if isinstance(metadata_items, (list, tuple)):
        context["curve_metadata"] = copy.deepcopy(list(metadata_items))
    return contexts._replay_1d_context(context, params)


def _second_derivative_threshold(params: Mapping[str, Any]) -> float:
    nested = params.get("second_derivative_params")
    raw = None
    if isinstance(nested, Mapping) and nested.get("threshold") is not None:
        raw = nested.get("threshold")
    elif params.get("threshold") is not None:
        raw = params.get("threshold")
    try:
        return float(raw or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _axis_override_present(params: Mapping[str, Any]) -> bool:
    return any(
        key in params
        for key in ("integral_low", "integral_up", "integral_mid", "slice_index", "axis_interval")
    )


def _apply_second_derivative_axis_overrides(
    source_kind: str,
    source_params: Mapping[str, Any],
    params: Mapping[str, Any],
) -> Dict[str, Any]:
    effective = copy.deepcopy(dict(source_params))
    if source_kind in ("axis_integral", "axis_integral_crop"):
        if "integral_low" in params or "integral_up" in params:
            try:
                low = int(params.get("integral_low", effective.get("low", 0)))
                up = int(params.get("integral_up", params.get("integral_low", effective.get("up", 0))))
                mid = int(params.get("integral_mid", params.get("mid", round((low + up) / 2))))
            except (TypeError, ValueError):
                return effective
            effective["low"] = int(low)
            effective["up"] = int(up)
            effective["mid"] = int(mid)
        if isinstance(params.get("axis_interval"), Mapping):
            effective["axis_interval"] = copy.deepcopy(dict(params.get("axis_interval")))
        return effective
    if source_kind == "home":
        axis_index = None
        slice_axis = effective.get("slice_axis")
        info = effective.get("slice_info")
        if slice_axis is None and isinstance(info, Mapping):
            slice_axis = info.get("axis")
        if slice_axis is not None:
            try:
                if isinstance(slice_axis, str):
                    axis_index = SPATIAL_KEYS.index(slice_axis.strip().upper())
                else:
                    axis_index = int(slice_axis)
            except (TypeError, ValueError):
                axis_index = None
        if axis_index is None:
            interval = params.get("axis_interval")
            if isinstance(interval, Mapping):
                key = str(interval.get("axis_key") or "").strip().upper()
                if key in SPATIAL_KEYS:
                    axis_index = SPATIAL_KEYS.index(key)
        if axis_index is None or axis_index not in (0, 1):
            return effective
        if "integral_low" in params or "integral_up" in params or "slice_index" in params:
            try:
                low = int(params.get("integral_low", params.get("slice_index", effective.get("integral_low", effective.get("slice_index", 0)))))
                up = int(params.get("integral_up", params.get("slice_index", params.get("integral_low", effective.get("integral_up", low)))))
                mid = int(params.get("integral_mid", params.get("slice_index", round((low + up) / 2))))
            except (TypeError, ValueError):
                return effective
            low, up = sorted((low, up))
            effective["slice_axis"] = int(axis_index)
            effective["slice_index"] = int(mid)
            effective["integral_low"] = int(low)
            effective["integral_up"] = int(up)
            effective["integral_mid"] = int(mid)
            existing_info = effective.get("slice_info")
            if isinstance(existing_info, Mapping):
                new_info = copy.deepcopy(dict(existing_info))
                new_info["axis"] = int(axis_index)
                new_info["index"] = int(mid)
                new_info["range"] = [int(low), int(up)]
                new_info["mode"] = "integral" if int(low) != int(up) else "slice"
                effective["slice_info"] = new_info
        if isinstance(params.get("axis_interval"), Mapping):
            effective["axis_interval"] = copy.deepcopy(dict(params.get("axis_interval")))
            role = SPATIAL_KEYS[axis_index]
            effective["slice_info"] = {
                "axis": int(axis_index),
                "index": int(effective.get("slice_index", 0)),
                "mode": "slice",
            }
            effective.setdefault("slice_axis", int(axis_index))
        return effective
    return effective


def recompute_second_derivative_context(
    page: Any,
    params: Mapping[str, Any],
    data: Any,
    cancel: Any = None,
) -> Optional[Dict[str, Any]]:
    """二阶导页在时间区间或轴区间覆盖后，从冻结来源重算二维结果。"""
    time_override = time_override_interval(params)
    if time_override is None and not _axis_override_present(params):
        return None
    if data is None:
        return None
    source_params = params.get("source_params")
    if not isinstance(source_params, Mapping):
        return None
    source_kind = canonical_source_kind(params.get("source_page_kind"))
    if source_kind is None:
        return None
    if cancel is not None:
        checker = getattr(cancel, "raise_if_cancelled", None)
        if callable(checker):
            checker()
    effective = _apply_second_derivative_axis_overrides(source_kind, source_params, params)
    rotation = _finite_float(params.get("source_rotation_angle"))
    source_3d = effective.get("source_3d")
    nested_source_page = source_3d.get("source_page_id") if isinstance(source_3d, Mapping) else None
    source_page_id = params.get("source_page_id") or effective.get("source_page_id") or nested_source_page
    context = sources.build_source_context(
        data,
        source_kind=source_kind,
        params=effective,
        raw_page_id=_page_id(page),
        source_page_id=source_page_id,
        time_override=time_override,
        rotation_override=rotation,
    )
    if context.get("view") != "2d":
        return None
    threshold = _second_derivative_threshold(params)
    info = contexts.compute_second_derivative_map(context, threshold=threshold)
    momentum_key = str((info.get("plot_axes") or {}).get("x_key") or "Y")
    output_key = str((info.get("plot_axes") or {}).get("y_key") or "E")
    axis_meta = context.get("axis_meta") or {}
    x_meta = axis_meta.get(momentum_key) or {}
    y_meta = axis_meta.get(output_key) or {}
    return {
        "data_xy": info["data_xy"],
        "x_values": info["x_values"],
        "y_values": info["y_values"],
        "x_label": str(x_meta.get("label") or momentum_key),
        "x_unit": str(x_meta.get("unit") or ""),
        "y_label": str(y_meta.get("label") or "E"),
        "y_unit": str(y_meta.get("unit") or ""),
        "threshold": float(threshold),
    }


__all__ = [
    "recompute_edc_context",
    "recompute_edc_curves",
    "recompute_energy_dos_context",
    "recompute_generic_curve_context",
    "recompute_second_derivative_context",
]