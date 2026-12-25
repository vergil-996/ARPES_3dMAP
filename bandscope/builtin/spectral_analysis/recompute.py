# -*- coding: utf-8 -*-
"""结果页时间/轴区间改动后的冻结来源重算：与创建路径共用 sources 口径。"""
from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any, Dict, Mapping, Optional

import numpy as np

from bandscope.contracts.services import EXT_PAGE_TYPES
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
    return context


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
    return context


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
    return context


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


def _declares_3d_source(params: Mapping[str, Any]) -> bool:
    """页面是否声明三维二阶导来源（创建参数或冻结快照）。"""

    if str(params.get("source_view") or "") == "3d":
        return True
    snapshot = params.get("derivative_snapshot")
    return isinstance(snapshot, Mapping) and str(snapshot.get("view") or "") == "3d"


SLICE_KINDS = ("builtin:axis_integral", "builtin:axis_integral_crop", "builtin:path_slice")
_TIME_KEYS = ("time_interval", "time_range", "frame_index")


def freeze_spatial_axes(data, source_id):
    """只保存标定后的坐标与单位，不复制强度或扫描体。"""
    axes = data.list_axes(source_id)
    return {
        axis.role: {
            "values": np.asarray(axis.values, dtype=np.float64).tolist(),
            "label": axis.label, "unit": axis.unit,
        }
        for axis in axes if axis.role in SPATIAL_KEYS
    }


class _FrozenSourceData:
    """对两类取样器提供创建时的空间标定。强度始终由消费页读取，保留去噪版本。"""

    def __init__(self, data, page_id, axes):
        self._data = data
        self._page_id = page_id
        self._axes = axes

    def list_axes(self, source_id):
        return self._data.list_axes(source_id)

    def capture_view_data(self, *, scope, page_id=None):
        if scope != "source_raw" or page_id != self._page_id:
            raise ValueError("无法按结果页的来源记录取样。")
        raw = self._data.capture_view_data(page_id=page_id, scope=scope)
        axes = list(raw.axes)
        for i, role in enumerate(SPATIAL_KEYS):
            spec = self._axes.get(role)
            if not spec or len(spec["values"]) != raw.array.shape[i]:
                raise ValueError(f"已保存的 {role} 轴标定与来源数据不匹配。")
            axes[i] = common.make_axis_spec(role, **spec)
        return replace(raw, axes=tuple(axes))


def slice_source_params(page):
    """切片初始帧可能只保存在嵌套的来源记录里，优先使用本页覆盖。"""
    params = page_params(page)
    origin = params.get("path_source") or params.get("source_3d") or {}
    if isinstance(origin, Mapping) and not any(params.get(key) is not None for key in _TIME_KEYS):
        for key in _TIME_KEYS:
            if key in origin:
                params[key] = origin[key]
    return params


def apply_curve_denoise(ctx: Any, page: Any, payload: Any) -> Any:
    """渲染、数据读取与导出都在重放裁剪后应用本页已提交的去噪。"""
    pid = _page_id(page)
    if ctx is None or not pid or payload is None:
        return payload
    try:
        pipeline = ctx.get_service("builtin.denoise.pipeline", required=False)
        fn = getattr(pipeline, "apply_page_transform", None)
        if callable(fn):
            return fn(pid, payload)
    except Exception:
        pass
    return payload


def apply_ancestor_denoise(ctx, page, ancestor_id, snapshot):
    """只应用消费页所锁定的这一级处理，避免重复应用本页或父页最新的去噪。"""
    if ctx is None or not ancestor_id:
        return snapshot
    pipeline = ctx.get_service("builtin.denoise.pipeline", required=False)
    if pipeline is None:
        return snapshot
    if page.page_id == ancestor_id:
        return pipeline.apply_page_transform(ancestor_id, snapshot)
    for entry in pipeline.ancestor_chain(page.page_id)[1:]:
        if entry.get("page_id") == ancestor_id:
            return pipeline.apply_page_transform(
                ancestor_id, snapshot, override_nodes=entry.get("nodes") or ()
            )
    return snapshot


def slice_context(ctx, page, data, source_kind, source_params, source_id, cancel=None):
    """从切片提供者取样。用消费页 ID 读取其锁定的祖先体，不改父视图。"""
    provider = next(
        (item for item in ctx.contributions(EXT_PAGE_TYPES)
         if getattr(item, "page_kind", "") == source_kind), None
    )
    sample = getattr(provider, "compute_analysis_snapshot", None)
    if not callable(sample):
        raise ValueError("无法重建切片，请检查切片插件。")
    origin = source_params.get("path_source") or source_params.get("source_3d") or {}
    if not origin.get("volume_recipe") and "builtin:second_derivative" in (
        origin.get("source_page_kind"), origin.get("volume_page_kind"), source_params.get("source_page_kind")
    ):
        raise ValueError("旧切片缺少上游二阶导参数，请从三维结果重新生成切片。")
    source = replace(page, page_kind=source_kind, provenance={"params": source_params})
    snapshot = sample(source, data, cancel)
    snapshot = apply_ancestor_denoise(ctx, page, source_id, snapshot)
    context = contexts.context_from_snapshot(
        snapshot, source_params, apply_page_crop=False, skip_rotation=True
    )
    if source_kind == "builtin:path_slice":
        # 路径距离 K 不等于第一条笛卡尔轴 X。只继承几何标记，不复制原强度颜色。
        k, energy = snapshot.axes
        if (k.role, energy.role) != ("K", "E"):
            raise ValueError("路径切片缺少 K/E 坐标。")
        context["plot_axes"] = {"x_key": "K", "y_key": "E"}
        context["coords"]["K"] = np.asarray(k.values, dtype=np.float64)
        context["axis_meta"]["K"] = {"label": k.label, "unit": k.unit}
        meta = snapshot.metadata or {}
        context["path_metadata"] = {
            key: copy.deepcopy(meta[key]) for key in (
                "path_nodes", "path_node_k", "path_segment_ranges", "path_show_guides",
                "path_k_full", "path_e_full", "path_k_trim", "path_e_trim", "path_viewport",
                "path_show_labels", "path_calibrated", "path_k_unit", "hide_x_ticks",
                "x_label_pad", "x_axis_labels", "x_viewport",
            ) if key in meta
        }
    return context


def recompute_second_derivative_context(
    page: Any,
    params: Mapping[str, Any],
    data: Any,
    cancel: Any = None,
    *, ctx=None, force=False,
) -> Optional[Dict[str, Any]]:
    """二阶导页在时间区间或轴区间覆盖后，从冻结来源重算二维或三维结果。"""
    time_override = time_override_interval(params)
    if not force and time_override is None and not _axis_override_present(params):
        return None
    if data is None:
        return None
    source_params = params.get("source_params")
    if not isinstance(source_params, Mapping):
        return None
    page_kind = params.get("source_page_kind")
    source_kind = "path_slice" if page_kind in ("path_slice", "builtin:path_slice") else canonical_source_kind(page_kind)
    if source_kind is None:
        return None
    if cancel is not None:
        checker = getattr(cancel, "raise_if_cancelled", None)
        if callable(checker):
            checker()
    effective = _apply_second_derivative_axis_overrides(source_kind, source_params, params)
    if "frozen_spatial_axes" in effective and not isinstance(data, _FrozenSourceData):
        data = _FrozenSourceData(data, _page_id(page), effective["frozen_spatial_axes"])
    rotation = _finite_float(params.get("source_rotation_angle"))
    source_3d = effective.get("source_3d")
    nested_source_page = source_3d.get("source_page_id") if isinstance(source_3d, Mapping) else None
    source_page_id = params.get("source_page_id") or effective.get("source_page_id") or nested_source_page
    if source_kind != "home":
        if ctx is None:
            raise ValueError("无法重建切片，请检查切片插件。")
        if time_override is not None:
            # 旧 time_range 的优先级高于 time_interval，覆盖时必须一并清掉。
            effective.update(time_interval=time_override.as_dict(), time_range=None, frame_index=None)
        context = slice_context(
            ctx, page, data, f"builtin:{source_kind}", effective, params.get("source_page_id"), cancel
        )
    else:
        context = sources.build_home_context(
            data,
            params=effective,
            raw_page_id=_page_id(page),
            source_page_id=source_page_id,
            time_override=time_override,
            rotation_override=rotation,
            slice_transform=lambda snapshot: apply_ancestor_denoise(ctx, page, source_page_id, snapshot),
        )
    view = str(context.get("view") or "")
    threshold = _second_derivative_threshold(params)
    axis_meta = context.get("axis_meta") or {}
    if view != "3d" and _declares_3d_source(params):
        # 三维页的重建上下文被轴区间覆盖退化成二维：回退冻结快照，不把二维数据交给三维渲染面。
        return None
    if view == "3d":
        # 与 1.x ``_build_3d_second_derivative_context`` 一致：按本页时间区间重算三维二阶导。
        axis = contexts.normalize_derivative_axis(params.get("derivative_axis"), "E")
        info_3d = contexts.compute_second_derivative_map(
            context, threshold=threshold, derivative_axis=axis
        )
        return {
            "view": "3d",
            "data": info_3d["data"],
            "coords": info_3d["coords"],
            "x_values": info_3d["x_values"],
            "y_values": info_3d["y_values"],
            "e_values": info_3d["e_values"],
            "x_label": str((axis_meta.get("X") or {}).get("label") or "Kx"),
            "x_unit": str((axis_meta.get("X") or {}).get("unit") or ""),
            "y_label": str((axis_meta.get("Y") or {}).get("label") or "Ky"),
            "y_unit": str((axis_meta.get("Y") or {}).get("unit") or ""),
            "e_label": str((axis_meta.get("E") or {}).get("label") or "E"),
            "e_unit": str((axis_meta.get("E") or {}).get("unit") or ""),
            "derivative_axis": axis,
            "threshold": float(threshold),
        }
    if view != "2d":
        return None
    info = contexts.compute_second_derivative_map(context, threshold=threshold)
    momentum_key = str((info.get("plot_axes") or {}).get("x_key") or "Y")
    output_key = str((info.get("plot_axes") or {}).get("y_key") or "E")
    x_meta = axis_meta.get(momentum_key) or {}
    y_meta = axis_meta.get(output_key) or {}
    return {
        "data_xy": info["data_xy"],
        "plot_axes": info["plot_axes"],
        "path_metadata": context.get("path_metadata"),
        "derivative_axis": "E",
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
