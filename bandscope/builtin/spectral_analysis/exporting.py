# -*- coding: utf-8 -*-
"""能谱分析页型的数值导出载荷构造（复用共享纯库 core.result_1d）。"""
from __future__ import annotations

import copy
import csv
import datetime
import io
import os
import re
import uuid
from typing import Any, Dict, List, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.errors import ContractError, ErrorCode
from bandscope.contracts.persistence import ExportPayload
from bandscope.exporting.publication_text import provider_language
from bandscope.core.result_1d import (
    CURVE_METADATA_KEYS,
    LAYOUT_CURVES,
    LAYOUT_INDEXED,
    LAYOUT_SINGLE,
    LAYOUT_UNSUPPORTED,
    CurveSeries1D,
    Result1DModel,
    ascending_xy,
    build_1d_data_export_payload,
    build_1d_publication_payload,
    should_flip_1d_x,
)

from . import common, intervals
from .common import (
    KIND_AXIS_KEYS,
    NEW_KIND_TO_LEGACY,
    PAGE_KIND_CURVE_COMPARISON,
    PAGE_KIND_EDC,
    PAGE_KIND_ENERGY_DOS,
    PAGE_KIND_GENERIC_CURVES,
    PAGE_KIND_LOG_CURVE,
    PAGE_KIND_SLICE_DOS,
    PAGE_KIND_SECOND_DERIVATIVE,
    canonical_kind,
    page_params,
)

FIGURE_FORMATS: Tuple[str, ...] = ("png", "pdf", "svg")
_FIGURE_MIME: Dict[str, str] = {
    "png": "image/png",
    "pdf": "application/pdf",
    "svg": "image/svg+xml",
}

#: 1.x 对话框标题与固定默认文件名（标题型默认名由页面标题生成，见 _dialog_title_and_name）。
DEFAULT_TITLES: Dict[str, Tuple[str, str]] = {
    "builtin:edc_curve": ("Save EDC curve result", "edc_curve.mat"),
    "builtin:curve_comparison_1d": ("Save EDC comparison result", ""),
    "builtin:log_curve": ("Save EDC log curve result", ""),
    "builtin:energy_dos": ("Save Energy-DOS result", "energy_dos.mat"),
    "builtin:slice_dos": ("Save slice-integrated intensity", "slice_dos.mat"),
    "builtin:generic_curve": ("导出分析结果", ""),
    "builtin:generic_curves": ("导出曲线组结果", ""),
    "builtin:second_derivative": ("Save second-derivative result", "second_derivative.mat"),
    "builtin:generic_map2d": ("导出二维结果", ""),
}


def _dialog_title_and_name(page: Any, kind: str, legacy_kind: str) -> Tuple[str, str]:
    entry = DEFAULT_TITLES.get(kind)
    title = entry[0] if entry else "导出 1D 曲线结果"
    if entry and entry[1]:
        return title, entry[1]
    fallback = legacy_kind or "result"
    return title, safe_filename(getattr(page, "title", "") or fallback, fallback) + ".mat"


def _raw_source_snapshot(data: Any, page: Any) -> Any:
    if data is None:
        return None
    try:
        return data.capture_view_data(
            page_id=str(getattr(page, "page_id", "") or ""), scope="source_raw"
        )
    except Exception:
        return None


def _source_time_info(data: Any, page: Any) -> Dict[str, Any]:
    snapshot = _raw_source_snapshot(data, page)
    delay = None
    scan_type = None
    scan_name = None
    scan_unit = None
    if snapshot is not None:
        scan = getattr(snapshot, "scan", None)
        if scan is not None:
            try:
                values = np.asarray(getattr(scan, "values", ()), dtype=np.float64).reshape(-1)
                if values.size:
                    delay = values
            except Exception:
                delay = None
            scan_type = str(getattr(scan, "scan_type", "") or "") or None
            scan_name = str(getattr(scan, "label", "") or "") or None
            scan_unit = str(getattr(scan, "unit", "") or "") or None
        metadata = getattr(snapshot, "metadata", None)
        if isinstance(metadata, Mapping):
            scan_type = scan_type or (str(metadata.get("scan_type") or "") or None)
            scan_name = scan_name or (str(metadata.get("scan_name") or "") or None)
        if delay is None:
            for axis in tuple(getattr(snapshot, "axes", ()) or ()):
                if str(getattr(axis, "role", "") or "").strip().upper() == "T":
                    delay = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
                    break
    return {
        "delay": delay,
        "scan_type": scan_type,
        "scan_name": scan_name,
        "scan_unit": scan_unit,
    }


def _fallback_time_params(params: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    source_params = params.get("source_params")
    if isinstance(source_params, Mapping):
        return source_params
    source = params.get("edc_source")
    if isinstance(source, Mapping) and isinstance(source.get("params"), Mapping):
        return source["params"]
    slice_source = params.get("slice_source")
    if isinstance(slice_source, Mapping) and isinstance(slice_source.get("source_params"), Mapping):
        return slice_source["source_params"]
    return None


def _time_indices_for_params(params: Mapping[str, Any], delay: np.ndarray) -> Tuple[int, int]:
    from bandscope.core.axis_interval import AxisSpace

    coords = np.asarray(delay, dtype=np.float64).reshape(-1)
    if coords.size == 0:
        return 0, 0
    space = AxisSpace("delay", coords, label="时间", unit="fs", source="file")
    fallback = _fallback_time_params(params)
    try:
        interval = intervals.read_time_interval(params, space, fallback_params=fallback)
        low, up = interval.to_indices(coords)
    except Exception:
        low, up = 0, 0
    low_i = max(0, min(int(coords.size) - 1, min(int(low), int(up))))
    up_i = max(low_i, min(int(coords.size) - 1, max(int(low), int(up))))
    return low_i, up_i


def time_metadata_for_page(
    page: Any, context: Optional[Mapping[str, Any]] = None, data: Any = None
) -> Dict[str, Any]:
    """按 1.x 口径生成 1D/2D 结果页的时间/扫描导出元数据。"""
    params = page_params(page)
    info = _source_time_info(data, page)
    delay = info["delay"]
    if delay is None or np.asarray(delay).size == 0:
        return {}
    delay = np.asarray(delay, dtype=np.float64).reshape(-1)
    low, up = _time_indices_for_params(params, delay)
    kind = canonical_kind(getattr(page, "page_kind", ""))
    scan_type = info["scan_type"]
    if scan_type and str(scan_type).strip().lower() != "time":
        return {
            "scan_coordinates": delay.copy(),
            "scan_type": np.asarray([str(scan_type)]),
            "scan_name": np.asarray([str(info["scan_name"] or scan_type)]),
            "scan_unit": np.asarray([str(info["scan_unit"] or "")]),
            "scan_range": np.asarray(
                sorted((float(delay[low]), float(delay[up]))), dtype=np.float64
            ),
            "scan_indices": np.asarray([low, up], dtype=np.int32),
        }
    x_axis_key = str((context or {}).get("x_axis_key") or "") or _axis_key_for_context(
        kind, context or {}
    )
    if x_axis_key == "delay":
        return {}
    if kind == PAGE_KIND_ENERGY_DOS:
        if up > low:
            return {
                "time_range": np.asarray(
                    [float(delay[low]), float(delay[up])], dtype=np.float64
                )
            }
        return {"time": np.asarray([float(delay[low])], dtype=np.float64)}
    if up > low:
        return {
            "source_t_indices": np.asarray([low, up], dtype=np.int32),
            "source_t_range": np.asarray(
                [float(delay[low]), float(delay[up])], dtype=np.float64
            ),
        }
    return {
        "source_t_index": np.asarray([low], dtype=np.int32),
        "time": np.asarray([float(delay[low])], dtype=np.float64),
    }


def _normalize_scope_value(value: Any) -> Any:
    if isinstance(value, np.ndarray):
        return value
    if isinstance(value, Mapping):
        return np.asarray([str(value)])
    if isinstance(value, (list, tuple)):
        try:
            arr = np.asarray(value)
            if arr.dtype.kind in "biufSU":
                return arr
        except Exception:
            pass
        return np.asarray([str(item) for item in value])
    if isinstance(value, (str, bytes)):
        text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
        return np.asarray([text])
    if isinstance(value, (int, float, np.integer, np.floating, bool, np.bool_)):
        return np.asarray([value])
    return np.asarray([str(value)])


def scope_metadata_for_page(page: Any) -> Dict[str, Any]:
    params = page_params(page)
    scope = params.get("source_scope_metadata")
    result = {}
    if isinstance(scope, Mapping) and scope:
        result = {
            str(key): _normalize_scope_value(value)
            for key, value in scope.items()
            if value is not None
        }
    if not result:
        result = {
            "data_scope_id": np.asarray(["full"]),
            "data_scope_label": np.asarray(["完整数据"]),
        }
    # 身份随配方重开重新绑定。无源页保留空来源，绝不引用活动源。
    for key in ("source_id", "page_id"):
        result[key] = np.asarray([str(getattr(page, key, "") or "")])
    return result


def safe_filename(title: Any, fallback: str = "result") -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(title or "").strip())
    text = text.strip(" .")[:80]
    return text or fallback


def _axis_key_for_context(page_kind: str, context: Mapping[str, Any]) -> str:
    explicit = context.get("x_axis_key")
    if explicit:
        return str(explicit)
    source_kind = canonical_kind(
        context.get("source_curve_kind") or context.get("comparison_kind") or page_kind
    )
    return KIND_AXIS_KEYS.get(source_kind, "")


def _metadata_for_curve(
    context: Mapping[str, Any], curve: Mapping[str, Any], *, single: bool
) -> Dict[str, Any]:
    metadata: Dict[str, Any] = {}
    if single:
        for key in CURVE_METADATA_KEYS:
            if context.get(key) is not None:
                metadata[key] = context[key]
    items = context.get("curve_metadata") or ()
    for item in items:
        if isinstance(item, Mapping) and str(item.get("curve_id")) == str(curve.get("curve_id")):
            for key in CURVE_METADATA_KEYS:
                if item.get(key) is not None:
                    metadata[key] = item[key]
            break
    return metadata


def build_1d_model(
    page: Any, context: Mapping[str, Any], data: Any = None
) -> Result1DModel:
    params = page_params(page)
    kind = canonical_kind(getattr(page, "page_kind", ""))
    legacy_kind = NEW_KIND_TO_LEGACY.get(kind, kind)
    view = str(context.get("view") or "1d")
    source_kind = canonical_kind(
        context.get("source_curve_kind")
        or context.get("comparison_kind")
        or (legacy_kind if legacy_kind in common.COMPARABLE_PAGE_KINDS else "")
    )
    x_axis_key = _axis_key_for_context(kind, context)
    xlabel = common.label_with_unit(str(context.get("xlabel") or ""), str(context.get("x_unit") or ""))
    ylabel = common.label_with_unit(str(context.get("ylabel") or "Intensity (a.u.)"),
                                    str(context.get("y_unit") or ""))
    title = str(context.get("title") or getattr(page, "title", "") or "")
    curves_source = [context] if view == "1d" else list(context.get("curves") or ())
    curves: List[CurveSeries1D] = []
    for index, curve in enumerate(curves_source):
        if not isinstance(curve, Mapping):
            continue
        curves.append(
            CurveSeries1D(
                curve_id=str(curve.get("curve_id") or ("main" if view == "1d" else f"legacy:{index}")),
                label=str(curve.get("label") or ("" if view == "1d" else curve.get("source_title") or f"Curve {index + 1}")),
                source_title=str(curve.get("source_title") or title),
                x_raw=np.asarray(curve.get("x_data"), dtype=np.float64).ravel(),
                y_raw=np.asarray(curve.get("y_data"), dtype=np.float64).ravel(),
                palette_slot=int(curve.get("palette_slot", index) or 0),
                is_base=bool(curve.get("is_base", index == 0)),
                metadata=_metadata_for_curve(
                    context, curve, single=(view == "1d" and index == 0)
                ),
            )
        )
    policy = str(context.get("x_match_policy") or params.get("x_match_policy") or "shared")
    if not curves:
        layout = LAYOUT_UNSUPPORTED
    elif kind == PAGE_KIND_GENERIC_CURVES or legacy_kind == "plugin_curves":
        first_x = curves[0].x_raw
        shared = all(
            curve.x_raw.size == first_x.size
            and bool(np.allclose(curve.x_raw, first_x, rtol=1e-9, atol=1e-12))
            for curve in curves
        )
        if policy == "per_curve":
            layout = LAYOUT_INDEXED
        else:
            layout = LAYOUT_CURVES if shared else LAYOUT_UNSUPPORTED
    elif kind == PAGE_KIND_LOG_CURVE:
        if view == "1d" or len(curves) == 1:
            layout = LAYOUT_SINGLE
        elif source_kind == PAGE_KIND_EDC:
            layout = LAYOUT_INDEXED
        else:
            layout = LAYOUT_UNSUPPORTED
    elif kind == PAGE_KIND_CURVE_COMPARISON:
        # A comparison can contain time traces or momentum profiles as well
        # as EDCs. Keep per-curve axes separate and never resample to fit CSV.
        if policy == "per_curve":
            layout = LAYOUT_INDEXED
        elif policy == "shared":
            first_x = curves[0].x_raw
            shared = all(
                curve.x_raw.size == first_x.size
                and bool(np.array_equal(curve.x_raw, first_x))
                for curve in curves
            )
            layout = LAYOUT_CURVES if shared else LAYOUT_UNSUPPORTED
        elif view == "1d":
            layout = LAYOUT_SINGLE
        else:
            layout = LAYOUT_UNSUPPORTED
    else:
        layout = LAYOUT_SINGLE if view == "1d" else LAYOUT_UNSUPPORTED
    if layout == LAYOUT_UNSUPPORTED and params.get("curve_x_crops") and curves:
        # 非 EDC 比较页和对数曲线组也可导出裁剪数据。各线独立采样时不插值对齐。
        shared = all(np.array_equal(curve.x_raw, curves[0].x_raw) for curve in curves[1:])
        layout = LAYOUT_CURVES if shared else LAYOUT_INDEXED

    dialog_title, default_name = _dialog_title_and_name(page, kind, legacy_kind)
    flip_x = should_flip_1d_x(
        x_axis_key, display_e_flip=bool(params.get("e_flipped", False))
    )
    extra: Dict[str, Any] = {}
    rotation = params.get("source_rotation_angle", context.get("source_rotation_angle"))
    if rotation is not None:
        try:
            extra["source_rotation_angle"] = float(rotation)
        except (TypeError, ValueError):
            pass
    for key, context_key in (("crop_range", "crop_bounds"), ("erase_range", "erase_bounds")):
        if context.get(context_key) is not None:
            extra[key] = np.asarray(context[context_key], dtype=np.float64).reshape(-1)
    extra["source_scope_metadata"] = scope_metadata_for_page(page)
    time_metadata = time_metadata_for_page(page, context, data)
    if time_metadata:
        extra["time_metadata"] = time_metadata
    analysis = params.get("plugin_analysis")
    if isinstance(analysis, Mapping):
        export_extras: Dict[str, Any] = {
            "x_label": np.asarray([str(context.get("xlabel") or "")]),
            "source_title": np.asarray([str(context.get("source_title") or context.get("title") or "")]),
        }
        for key in ("plugin_id", "plugin_version", "snapshot_id", "data_generation", "scope_id"):
            if key in analysis and analysis.get(key) is not None:
                export_extras[key] = np.asarray([str(analysis.get(key))])
        extra["export_extras"] = export_extras
    return Result1DModel(
        page_id=str(getattr(page, "page_id", "") or ""),
        page_kind=kind,
        view=view if view in ("1d", "1d_comparison") else "1d",
        title=title,
        source_curve_kind=source_kind or None,
        x_axis_key=x_axis_key or None,
        x_export_key=_export_key(x_axis_key, xlabel),
        xlabel=xlabel,
        ylabel=ylabel,
        flip_x=flip_x,
        curves=tuple(curves),
        exportable_data=layout != LAYOUT_UNSUPPORTED,
        allow_tabular=layout in (LAYOUT_SINGLE, LAYOUT_CURVES),
        export_layout=layout,
        export_dialog_title=dialog_title,
        default_export_name=str(default_name),
        extra_metadata=extra,
    )


def _export_key(x_axis_key: str, xlabel: Any) -> str:
    key = str(x_axis_key or "")
    if key == "delay":
        return "time"
    if key == "E":
        return "E"
    if key == "X":
        return "kx"
    if key == "Y":
        return "ky"
    token = str(xlabel or "").strip().split(" ")[0]
    token = re.sub(r"[^0-9A-Za-z_]+", "_", token).strip("_")
    if not token or token[0].isdigit():
        return "x"
    return token


def build_1d_export_data(
    page: Any, context: Mapping[str, Any], data: Any = None
) -> Tuple[Dict[str, Any], Optional[str]]:
    model = build_1d_model(page, context, data)
    if not model.exportable_data or model.export_layout == LAYOUT_UNSUPPORTED:
        raise ContractError(
            ErrorCode.UNSUPPORTED_FORMAT,
            "该 1D 结果页不支持数值导出。",
        )
    export_data, primary = build_1d_data_export_payload(model)
    payload = dict(export_data)
    if model.export_layout == LAYOUT_INDEXED and (
            context.get("curve_group") or model.page_kind == PAGE_KIND_CURVE_COMPARISON):
        payload["curve_labels"] = np.asarray([str(curve.label) for curve in model.curves])
    for key in ("x_unit", "y_unit"):
        if context.get(key):
            payload[key] = np.asarray([str(context[key])])
    return payload, primary


def build_map_export_data(context: Mapping[str, Any]) -> Dict[str, Any]:
    """二维导出：sample 以 (x, y) 朝向写出，并带坐标与标签。"""
    data_xy = np.asarray(context.get("data_xy"), dtype=np.float64)
    x_values = np.asarray(context.get("x_values"), dtype=np.float64).reshape(-1)
    y_values = np.asarray(context.get("y_values"), dtype=np.float64).reshape(-1)
    if data_xy.ndim != 2 or data_xy.shape != (x_values.size, y_values.size):
        raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "二维结果数据形状与坐标不一致。")
    payload: Dict[str, Any] = {
        "sample": data_xy,
        "x": x_values,
        "y": y_values,
        "xlabel": np.asarray([str(context.get("xlabel") or "")]),
        "ylabel": np.asarray([str(context.get("ylabel") or "")]),
    }
    for key in ("x_unit", "y_unit", "value_label", "value_unit", "derivative_axis"):
        value = context.get(key)
        if value is not None and str(value) != "":
            payload[key] = np.asarray([str(value)])
    if context.get("threshold") is not None:
        payload["threshold"] = np.asarray([float(context.get("threshold"))], dtype=np.float64)
    return payload


def map_data_payload_from_snapshot(snapshot_params: Mapping[str, Any]) -> Tuple[Dict[str, Any], Optional[str]]:
    """通用二维结果页按旧 plugin_result_pages.map_data_payload 同口径导出。"""
    x = np.asarray(snapshot_params.get("x"), dtype=np.float64)
    y = np.asarray(snapshot_params.get("y"), dtype=np.float64)
    data = np.asarray(snapshot_params.get("data"), dtype=np.float64)
    x_key = common.export_key(snapshot_params.get("xlabel"), "x")
    y_key = common.export_key(snapshot_params.get("ylabel"), "y")
    if y_key == x_key:
        y_key = "y" if x_key != "y" else "y_axis"
    payload: Dict[str, Any] = {
        x_key: x,
        y_key: y,
        "intensity": data,
        "value_label": np.asarray([str(snapshot_params.get("value_label") or "")]),
    }
    for key in ("value_unit", "xlabel", "ylabel", "x_unit", "y_unit"):
        text = str(snapshot_params.get(key) or "")
        if text:
            payload[key] = np.asarray([text])
    return payload, None


# ---------------------------------------------------------------------------
# 出版图载荷（经共享纯库 publication_renderers / plugin_result_figures）
# ---------------------------------------------------------------------------


def _figure_bytes(figure: Any, fmt: str, options: Any) -> bytes:
    import matplotlib
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    from bandscope.exporting.publication_renderers import background_kwargs

    if fmt not in FIGURE_FORMATS:
        raise ContractError(
            ErrorCode.UNSUPPORTED_FORMAT, f"不支持的出版图格式：{fmt!r}"
        )
    FigureCanvasAgg(figure)
    buffer = io.BytesIO()
    kwargs = background_kwargs(options, figure)
    if fmt == "pdf":
        with matplotlib.rc_context({"pdf.fonttype": 42}):
            figure.savefig(buffer, format="pdf", **kwargs)
    elif fmt == "svg":
        with matplotlib.rc_context({"svg.fonttype": "none"}):
            figure.savefig(buffer, format="svg", **kwargs)
    else:
        figure.savefig(buffer, format="png", dpi=int(options.dpi), **kwargs)
    data = buffer.getvalue()
    if not data:
        raise ContractError(
            ErrorCode.OUTPUT_VALIDATION_FAILED, "出版图渲染结果为空。"
        )
    return data


def figure_export_payload(
    data_bytes: bytes,
    page: Any,
    format_id: str,
    *,
    fallback: str = "figure",
) -> ExportPayload:
    fmt = str(format_id or "").strip().lower()
    if fmt not in FIGURE_FORMATS:
        raise ContractError(
            ErrorCode.UNSUPPORTED_FORMAT, f"不支持的出版图格式：{format_id!r}"
        )
    title = safe_filename(getattr(page, "title", "") or fallback, fallback)
    return ExportPayload(
        format_id=fmt,
        suggested_filename=f"{title}.{fmt}",
        mime_type=_FIGURE_MIME[fmt],
        data=bytes(data_bytes),
    )


def _automatic_1d_labels(page: Any, context: Mapping[str, Any]) -> Tuple[str, ...]:
    """Foreign analysis results can declare arbitrary names, even 'Intensity'."""
    if context.get("declared_axis_labels"):
        return ()
    kind = canonical_kind(getattr(page, "page_kind", ""))
    if kind in (PAGE_KIND_EDC, PAGE_KIND_SLICE_DOS, PAGE_KIND_ENERGY_DOS):
        return ("xlabel", "ylabel")
    if kind in (PAGE_KIND_CURVE_COMPARISON, PAGE_KIND_LOG_CURVE):
        source = canonical_kind(context.get("source_curve_kind") or context.get("comparison_kind"))
        if source in (PAGE_KIND_EDC, PAGE_KIND_SLICE_DOS, PAGE_KIND_ENERGY_DOS):
            return ("xlabel", "ylabel")
        return ("ylabel",)
    return ()


def render_1d_figure_bytes(
    page: Any,
    context: Mapping[str, Any],
    format_id: str,
) -> bytes:
    from bandscope.core.result_1d import build_1d_publication_payload
    from bandscope.exporting.plugin_result_figures import render_curve_group_figure
    from bandscope.exporting.publication_models import (
        DEFAULT_STYLE_ID,
        OutputOptions,
        PublicationSnapshot,
        resolve_style,
    )
    from bandscope.exporting.publication_renderers import render_snapshot

    fmt = str(format_id or "").strip().lower()
    if fmt not in FIGURE_FORMATS:
        raise ContractError(
            ErrorCode.UNSUPPORTED_FORMAT, f"不支持的出版图格式：{format_id!r}"
        )
    model = build_1d_model(page, context)
    options = OutputOptions(fmt=fmt, language=provider_language())
    page_title = str(getattr(page, "title", "") or "")
    page_kind = canonical_kind(getattr(page, "page_kind", ""))
    figure = None
    try:
        if model.export_layout == LAYOUT_CURVES:
            if not model.curves:
                raise ContractError(
                    ErrorCode.OUTPUT_VALIDATION_FAILED, "曲线组没有可导出的曲线。"
                )
            payload = {
                "title": model.title or page_title,
                "automatic_labels": _automatic_1d_labels(page, context),
                "automatic_curve_labels": context.get("automatic_curve_labels", ()),
                "xlabel": model.xlabel,
                "ylabel": model.ylabel,
                "x": np.asarray(model.curves[0].x_raw, dtype=np.float64),
                "curves": [
                    {
                        "label": str(curve.label or ""),
                        "x": np.asarray(curve.x_raw, dtype=np.float64),
                        "y": np.asarray(curve.y_raw, dtype=np.float64),
                    }
                    for curve in model.curves
                ],
            }
            try:
                figure = render_curve_group_figure(payload, options)
            except ValueError as exc:
                raise ContractError(
                    ErrorCode.OUTPUT_VALIDATION_FAILED, str(exc) or "曲线组为空。"
                ) from exc
        else:
            try:
                payload = build_1d_publication_payload(model)
                payload["automatic_labels"] = _automatic_1d_labels(page, context)
                payload["automatic_curve_labels"] = context.get("automatic_curve_labels", ())
            except ValueError as exc:
                raise ContractError(
                    ErrorCode.OUTPUT_VALIDATION_FAILED, str(exc) or "曲线数据为空。"
                ) from exc
            snapshot = PublicationSnapshot(
                snapshot_id=uuid.uuid4().hex,
                source_page_id=str(getattr(page, "page_id", "") or ""),
                source_page_title=str(model.title or page_title),
                page_kind=str(page_kind),
                view=model.view,
                view_family="1d",
                captured_at=datetime.datetime.now().isoformat(timespec="seconds"),
                cmap_name="magma",
                levels_params=(10.0, 50.0, 90.0),
                locked_range=None,
                coords={},
                coord_sources={},
                coord_units={},
                source_desc="",
                source_session_id=None,
            )
            snapshot.payload = payload
            style = resolve_style("1d", DEFAULT_STYLE_ID["1d"])
            try:
                figure = render_snapshot(snapshot, style, {}, options)
            except Exception as exc:
                raise ContractError(
                    ErrorCode.OUTPUT_VALIDATION_FAILED, str(exc) or "出版图渲染失败。"
                ) from exc
        return _figure_bytes(figure, fmt, options)
    finally:
        if figure is not None:
            try:
                figure.clear()
            except Exception:
                pass


def render_map_figure_bytes(
    context: Mapping[str, Any],
    format_id: str,
) -> bytes:
    from bandscope.exporting.plugin_result_figures import render_map_figure
    from bandscope.exporting.publication_models import OutputOptions

    fmt = str(format_id or "").strip().lower()
    if fmt not in FIGURE_FORMATS:
        raise ContractError(
            ErrorCode.UNSUPPORTED_FORMAT, f"不支持的出版图格式：{format_id!r}"
        )
    x_values = np.asarray(context.get("x"), dtype=np.float64).reshape(-1)
    y_values = np.asarray(context.get("y"), dtype=np.float64).reshape(-1)
    data_xy = np.asarray(context.get("data"), dtype=np.float64)
    if data_xy.ndim != 2 or data_xy.shape != (x_values.size, y_values.size):
        raise ContractError(
            ErrorCode.INPUT_UNAVAILABLE, "二维结果数据形状与坐标不一致。"
        )
    payload = {
        "x": x_values,
        "y": y_values,
        "data": data_xy,
        "xlabel": str(context.get("xlabel") or ""),
        "ylabel": str(context.get("ylabel") or ""),
        "colorbar_label": common.value_label_text(context),
        "automatic_labels": ("colorbar_label",) if context.get("auto_value_label") else (),
    }
    options = OutputOptions(fmt=fmt, language=provider_language())
    figure = None
    try:
        try:
            figure = render_map_figure(payload, options)
            path = context.get("path_metadata") or {}
            if path:
                axes = figure.axes[0]
                lo, hi = sorted(axes.get_xlim())
                ticks = [(k, label) for k, label in path.get("x_axis_labels", ()) if lo <= k <= hi]
                axes.set_xticks([k for k, _ in ticks], [label for _, label in ticks])
                if path.get("path_show_guides"):
                    for k in path.get("path_node_k", ()):
                        if lo < k < hi:
                            axes.axvline(k, color="0.6", lw=0.8, ls="--")
        except ValueError as exc:
            raise ContractError(
                ErrorCode.OUTPUT_VALIDATION_FAILED, str(exc) or "二维结果为空。"
            ) from exc
        return _figure_bytes(figure, fmt, options)
    finally:
        if figure is not None:
            try:
                figure.clear()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 文件编码
# ---------------------------------------------------------------------------


def export_suggested_filename(default_name: Any, fmt: str) -> str:
    """把模型默认名（.mat）按目标格式换扩展名，保留 1.x 默认文件名语义。"""
    text = str(default_name or "result.mat")
    stem, ext = os.path.splitext(text)
    if not ext:
        return f"{text}.{fmt}"
    return f"{stem}.{fmt}"


def _exact_number_cell(value: Any) -> str:
    return repr(float(value))


def _exact_columns_text(
    x_values: Any,
    columns: Any,
    *,
    delimiter: str,
    first_header: str,
) -> str:
    """共享横轴曲线组的逐点精确列写出（NaN 仍写 nan，不当作 0）。"""
    x = np.asarray(x_values, dtype=np.float64).ravel()
    rows = [(str(label), np.asarray(values, dtype=np.float64).ravel()) for label, values in columns]
    for _label, values in rows:
        if values.size != x.size:
            raise ContractError(ErrorCode.UNSUPPORTED_FORMAT, "曲线组的坐标与数值点数不一致。")
    header = [str(first_header or "x")] + [
        label or f"Curve {index + 1}" for index, (label, _values) in enumerate(rows)
    ]
    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter=delimiter, lineterminator="\n")
    writer.writerow(header)
    for index in range(x.size):
        writer.writerow([_exact_number_cell(x[index])]
                        + [_exact_number_cell(values[index]) for _label, values in rows])
    return output.getvalue()


def _curves_table_text(data: Mapping[str, Any], *, delimiter: str) -> str:
    curves = np.asarray(data.get("curves"), dtype=np.float64)
    if curves.ndim != 2:
        raise ContractError(ErrorCode.UNSUPPORTED_FORMAT, "曲线组数据必须是二维数组。")
    x_key = "x"
    for key, value in data.items():
        if key in ("curves", "curve_labels"):
            continue
        try:
            arr = np.asarray(value)
        except Exception:
            continue
        if arr.ndim == 1 and arr.size == curves.shape[1]:
            x_key = str(key)
            break
    x_values = np.asarray(data.get(x_key), dtype=np.float64).ravel()
    labels = np.asarray(data.get("curve_labels", [])).reshape(-1)
    columns = [
        (
            str(labels[index]) if index < labels.size else f"curve_{index + 1}",
            curves[index],
        )
        for index in range(curves.shape[0])
    ]
    return _exact_columns_text(
        x_values, columns, delimiter=delimiter, first_header=x_key
    )


def tabular_export_text(data: Mapping[str, Any], *, format_id: str) -> str:
    """TXT/CSV 统一经 bandscope.exporting.tabular_export 生成（网格/注释/NaN/8g）。"""
    from bandscope.exporting import tabular_export

    fmt = str(format_id or "").strip().lower()
    delimiter = "," if fmt == "csv" else "\t"
    if "curves" in data and np.asarray(data.get("curves")).ndim == 2:
        return _curves_table_text(data, delimiter=delimiter)
    return tabular_export.format_tabular_text(data, format_id=fmt)


def build_second_derivative_export_data(
    page: Any, info: Mapping[str, Any], data: Any = None
) -> Tuple[str, str, Dict[str, Any]]:
    """二阶导数据导出载荷：恢复 1.x 键名 / 轴序 / 阈值与时间元数据。"""
    threshold = float(info.get("threshold") or 0.0)
    if str(info.get("view") or "") == "3d":
        coords = info.get("coords") or {}
        derivative_axis = str(info.get("derivative_axis") or "E")
        x_values = np.asarray(info.get("x_values", coords.get("X")), dtype=np.float32)
        y_values = np.asarray(info.get("y_values", coords.get("Y")), dtype=np.float32)
        e_values = np.asarray(info.get("e_values", coords.get("E")), dtype=np.float32)
        payload: Dict[str, Any] = {
            "sample": np.asarray(info.get("data"), dtype=np.float32),
            "kx": x_values,
            "ky": y_values,
            "E": e_values,
            "derivative_axis": np.asarray([derivative_axis]),
            "threshold": np.asarray(threshold, dtype=np.float64),
            # 2.x 兼容别名
            "x": x_values,
            "y": y_values,
            "z": e_values,
        }
        title = "Save 3D second-derivative result"
        default_name = f"second_derivative_3d_{derivative_axis}.mat"
        context: Mapping[str, Any] = {}
    else:
        plot_axes = dict(info.get("plot_axes") or {})
        x_key = str(plot_axes.get("x_key") or "")
        y_key = str(plot_axes.get("y_key") or "")
        if y_key == "E":
            momentum_role = x_key or "Y"
        elif x_key == "E":
            momentum_role = y_key or "X"
        else:
            momentum_role = x_key or "Y"
        momentum_key = {"X": "kx", "Y": "ky"}.get(momentum_role, "k")
        x_values = np.asarray(info.get("x_values"), dtype=np.float32)
        y_values = np.asarray(info.get("y_values"), dtype=np.float32)
        payload = {
            "sample": np.asarray(info.get("data_xy"), dtype=np.float32),
            "E": y_values,
            momentum_key: x_values,
            "derivative_axis": np.asarray(["E"]),
            "threshold": np.asarray(threshold, dtype=np.float64),
        }
        path = info.get("path_metadata") or {}
        if momentum_role == "K" and path.get("path_nodes"):
            nodes = path["path_nodes"]
            segments = (page_params(page).get("source_params") or {}).get("path_segments") or ()
            payload.update(
                path_nodes=np.asarray([[node["x"], node["y"]] for node in nodes], dtype=np.float64),
                path_node_names=np.asarray([node["label"] for node in nodes]),
                path_node_k=np.asarray(path["path_node_k"], dtype=np.float64),
                path_thickness=np.asarray([s.get("thickness", 0.) for s in segments], dtype=np.float64),
                path_k_unit=np.asarray([path.get("path_k_unit", "")]),
                path_coordinate_mode=np.asarray(["physical" if path.get("path_calibrated") else "index"]),
            )
        title = "Save second-derivative result"
        default_name = "second_derivative.mat"
        context = {"x_axis_key": ""}
    payload.update(scope_metadata_for_page(page))
    payload.update(time_metadata_for_page(page, context, data))
    return title, default_name, payload


def encode_export_payload(
    data: Mapping[str, Any],
    *,
    format_id: str,
    suggested_filename: str,
) -> ExportPayload:
    fmt = str(format_id or "").strip().lower()
    if fmt == "npz":
        buffer = io.BytesIO()
        np.savez(buffer, **{str(key): _np_value(value) for key, value in data.items()})
        return ExportPayload(
            format_id="npz",
            suggested_filename=suggested_filename,
            mime_type="application/octet-stream",
            data=buffer.getvalue(),
        )
    if fmt == "mat":
        try:
            from scipy.io import savemat

            buffer = io.BytesIO()
            savemat(buffer, {str(key): _np_value(value) for key, value in data.items()})
            return ExportPayload(
                format_id="mat",
                suggested_filename=suggested_filename,
                mime_type="application/octet-stream",
                data=buffer.getvalue(),
            )
        except Exception as exc:
            raise ContractError(
                ErrorCode.OUTPUT_VALIDATION_FAILED,
                f"MAT 导出失败：{exc}",
            ) from exc
    if fmt in ("csv", "txt"):
        text = tabular_export_text(data, format_id=fmt)
        return ExportPayload(
            format_id=fmt,
            suggested_filename=suggested_filename,
            mime_type="text/csv" if fmt == "csv" else "text/plain",
            text=text,
        )
    raise ContractError(
        ErrorCode.UNSUPPORTED_FORMAT,
        f"不支持的导出格式：{format_id!r}",
    )


def _np_value(value: Any) -> Any:
    if isinstance(value, np.ndarray):
        return value
    if isinstance(value, (str, bytes)):
        return np.asarray([value if isinstance(value, str) else value.decode("utf-8", "replace")])
    try:
        return np.asarray(value)
    except Exception:
        return np.asarray([str(value)])


def tabular_text(data: Mapping[str, Any], *, delimiter: str = ",") -> str:
    """把导出字典写成简单表格：1D 曲线按列，2D 矩阵按长表。"""
    if "intensity" in data and np.asarray(data["intensity"]).ndim == 2:
        matrix = np.asarray(data["intensity"], dtype=np.float64)
        x_key = next(
            (key for key in data if key not in ("intensity", "value_label", "value_unit", "xlabel", "ylabel", "x_unit", "y_unit")),
            "x",
        )
        x_values = np.asarray(data.get(x_key, np.arange(matrix.shape[0])), dtype=np.float64).reshape(-1)
        y_key = next(
            (key for key in data if key not in ("intensity", x_key, "value_label", "value_unit", "xlabel", "ylabel", "x_unit", "y_unit")),
            "y",
        )
        y_values = np.asarray(data.get(y_key, np.arange(matrix.shape[1])), dtype=np.float64).reshape(-1)
        lines = [delimiter.join([str(x_key), str(y_key), "intensity"])]
        for i in range(matrix.shape[0]):
            for j in range(matrix.shape[1]):
                lines.append(
                    delimiter.join(
                        [
                            f"{x_values[i]:.12g}" if i < x_values.size else str(i),
                            f"{y_values[j]:.12g}" if j < y_values.size else str(j),
                            f"{matrix[i, j]:.12g}",
                        ]
                    )
                )
        return "\n".join(lines) + "\n"
    if "sample" in data and np.asarray(data["sample"]).ndim == 2:
        matrix = np.asarray(data["sample"], dtype=np.float64)
        x_values = np.asarray(data.get("x", np.arange(matrix.shape[0])), dtype=np.float64).reshape(-1)
        y_values = np.asarray(data.get("y", np.arange(matrix.shape[1])), dtype=np.float64).reshape(-1)
        lines = [delimiter.join(["x", "y", "sample"])]
        for i in range(matrix.shape[0]):
            for j in range(matrix.shape[1]):
                lines.append(
                    delimiter.join(
                        [
                            f"{x_values[i]:.12g}" if i < x_values.size else str(i),
                            f"{y_values[j]:.12g}" if j < y_values.size else str(j),
                            f"{matrix[i, j]:.12g}",
                        ]
                    )
                )
        return "\n".join(lines) + "\n"
    if "curves" in data:
        curves = np.asarray(data["curves"], dtype=np.float64)
        x_key = "x"
        for key, value in data.items():
            if key in ("curves", "curve_labels"):
                continue
            arr = np.asarray(value)
            if arr.ndim == 1 and arr.size == curves.shape[1]:
                x_key = str(key)
                break
        x_values = np.asarray(data.get(x_key), dtype=np.float64).reshape(-1)
        labels = np.asarray(data.get("curve_labels", [])).reshape(-1)
        header = [str(x_key)] + [
            str(labels[i]) if i < labels.size else f"curve_{i + 1}" for i in range(curves.shape[0])
        ]
        lines = [delimiter.join(header)]
        for row_index in range(curves.shape[1]):
            row = [f"{x_values[row_index]:.12g}"] + [
                f"{curves[curve_index, row_index]:.12g}" for curve_index in range(curves.shape[0])
            ]
            lines.append(delimiter.join(row))
        return "\n".join(lines) + "\n"
    # 单曲线：取最长的两个等长数值数组
    candidates = []
    for key, value in data.items():
        try:
            arr = np.asarray(value, dtype=np.float64)
        except Exception:
            continue
        if arr.ndim == 1 and arr.size >= 2:
            candidates.append((str(key), arr))
    if len(candidates) >= 2:
        (x_key, x_arr), (y_key, y_arr) = candidates[0], candidates[1]
        size = min(x_arr.size, y_arr.size)
        lines = [delimiter.join([x_key, y_key])]
        for index in range(size):
            lines.append(delimiter.join([f"{x_arr[index]:.12g}", f"{y_arr[index]:.12g}"]))
        return "\n".join(lines) + "\n"
    return ""


# ---------------------------------------------------------------------------
# 出版图快照显式契约（G5-029：页型提供者提供，不从 DataSnapshot 推断）
# ---------------------------------------------------------------------------


def _publication_style_state(page: Any):
    from bandscope.core.display_style import (
        legacy_render_quality,
        new_display_style,
        resolved_display_style,
    )

    params = page_params(page)
    raw = params.get("display_style")
    try:
        style = resolved_display_style(dict(raw)) if isinstance(raw, Mapping) else new_display_style()
    except Exception:
        style = new_display_style()
    colormap = str(params.get("colormap") or "magma")
    levels = tuple(float(value) for value in style.get("levels", (10.0, 50.0, 90.0)))
    if len(levels) != 3:
        levels = (10.0, 50.0, 90.0)
    quality = params.get("render_quality")
    if isinstance(quality, Mapping) and quality:
        quality = copy.deepcopy(dict(quality))
    else:
        quality = legacy_render_quality()
    return style, colormap, levels, quality


def _publication_coords_for_page(page: Any, data: Any) -> Tuple[Dict[str, Any], Dict[str, str], Dict[str, Any]]:
    coords: Dict[str, Any] = {}
    sources: Dict[str, str] = {}
    units: Dict[str, Any] = {}
    raw = _raw_source_snapshot(data, page)
    if raw is not None:
        for index, axis in enumerate(tuple(getattr(raw, "axes", ()) or ())[:3]):
            role = str(getattr(axis, "role", "") or "").strip().upper()
            if role not in ("X", "Y", "E"):
                role = ("X", "Y", "E")[index % 3]
            try:
                values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
            except Exception:
                continue
            if values.size == 0:
                continue
            coords[role] = values.copy()
            sources[role] = "index" if (
                np.allclose(values, np.arange(values.size))
                or np.allclose(values, np.arange(values.size)[::-1])
            ) else "file"
            unit = getattr(axis, "unit", None)
            units[role] = str(unit) if isinstance(unit, str) and unit else None
    delay_info = _source_time_info(data, page)
    delay = delay_info.get("delay")
    if delay is not None and np.asarray(delay).size:
        coords["delay"] = np.asarray(delay, dtype=np.float64).reshape(-1).copy()
        sources["delay"] = "file"
        units["delay"] = delay_info.get("scan_unit") or None
    for role in ("X", "Y", "E"):
        if role not in coords:
            coords[role] = np.arange(1, dtype=np.float64)
            sources[role] = "index"
            units[role] = None
    if "delay" not in coords:
        coords["delay"] = np.asarray([], dtype=np.float64)
        sources["delay"] = "index"
        units["delay"] = None
    return coords, sources, units


def _publication_metadata_blob(model: Result1DModel) -> Dict[str, Any]:
    metadata: Dict[str, Any] = {}
    for key, value in (model.extra_metadata or {}).items():
        if key == "source_scope_metadata" and isinstance(value, Mapping):
            for scope_key, scope_value in value.items():
                try:
                    metadata[str(scope_key)] = np.asarray(scope_value)
                except Exception:
                    metadata[str(scope_key)] = scope_value
        elif key == "time_metadata" and isinstance(value, Mapping):
            for time_key, time_value in value.items():
                metadata[str(time_key)] = time_value
        elif key == "crop_range" and value is not None:
            metadata["crop_range"] = np.asarray(value, dtype=np.float64).reshape(-1)
        elif key == "erase_range" and value is not None:
            metadata["erase_range"] = np.asarray(value, dtype=np.float64).reshape(-1)
    return metadata


def build_1d_publication_snapshot(
    page: Any,
    context: Mapping[str, Any],
    data: Any = None,
    model: Optional[Result1DModel] = None,
):
    from bandscope.exporting.publication_models import PublicationSnapshot

    if model is None:
        model = build_1d_model(page, context, data)
    payload = dict(build_1d_publication_payload(model))
    payload["automatic_labels"] = _automatic_1d_labels(page, context)
    payload["automatic_curve_labels"] = context.get("automatic_curve_labels", ())
    try:
        metadata_blob = _publication_metadata_blob(model)
        if metadata_blob:
            payload["metadata"] = metadata_blob
    except Exception:
        pass
    style, colormap, levels, quality = _publication_style_state(page)
    coords, sources, units = _publication_coords_for_page(page, data)
    title = str(model.title or getattr(page, "title", "") or "")
    view = model.view if model.view in ("1d", "1d_comparison") else "1d"
    payload["render_quality"] = quality
    payload["display"] = {
        "state": None,
        "background_style": copy.deepcopy(style),
        "background_level_info": None,
        "resolved_range": None,
        "resolved": False,
    }
    snapshot = PublicationSnapshot(
        snapshot_id=uuid.uuid4().hex,
        source_page_id=str(getattr(page, "page_id", "") or ""),
        source_page_title=title,
        page_kind=canonical_kind(getattr(page, "page_kind", "")),
        view=view,
        view_family="1d",
        captured_at=datetime.datetime.now().isoformat(timespec="seconds"),
        cmap_name=colormap,
        levels_params=levels,
        locked_range=None,
        coords=coords,
        coord_sources=sources,
        coord_units=units,
        source_desc=title,
        source_revision=(str(getattr(page, "page_id", "") or ""), 0),
        source_session_id=str(getattr(page, "source_id", "") or "") or None,
    )
    snapshot.payload = payload
    return snapshot


def _freeze_publication_2d_enhancement(
    enhancement: Any, image: np.ndarray, metadata: Mapping[str, Any]
) -> Any:
    if not isinstance(enhancement, Mapping):
        return None
    frozen = copy.deepcopy(dict(enhancement))
    if not frozen.get("active") or frozen.get("layers") is not None:
        return frozen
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
        raw_data = np.asarray(image, dtype=np.float64).T
        frozen["layers"] = copy.deepcopy(region_layers_2d(frozen, raw_data, slice_info, coords))
    except Exception:
        frozen["layers"] = []
    return frozen


def build_2d_publication_snapshot(page: Any, snapshot: Any, data: Any = None):
    """由页型提供者的 MAP_2D 只读快照冻结完整 2D 出版快照（G5-028/029）。"""
    from bandscope.contracts.data import DataKind
    from bandscope.exporting.publication_models import PublicationSnapshot
    from bandscope.exporting.publication_renderers import compute_level_info

    if snapshot is None or getattr(snapshot, "kind", None) is not DataKind.MAP_2D:
        return None
    metadata = dict(getattr(snapshot, "metadata", None) or {})
    params = page_params(page)
    style, colormap, levels, quality = _publication_style_state(page)
    meta_style = metadata.get("display_style")
    if isinstance(meta_style, Mapping):
        try:
            from bandscope.core.display_style import resolved_display_style

            style = resolved_display_style(dict(meta_style))
        except Exception:
            pass
    colormap = str(metadata.get("colormap") or colormap)
    coords, sources, units = _publication_coords_for_page(page, data)
    image = np.asarray(snapshot.array, dtype=np.float64)
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    x_axis = axes[0] if len(axes) >= 1 else None
    y_axis = axes[1] if len(axes) >= 2 else None
    nx, ny = int(image.shape[1]), int(image.shape[0])
    x_values = np.asarray(getattr(x_axis, "values", np.arange(nx)), dtype=np.float64).reshape(-1)
    y_values = np.asarray(getattr(y_axis, "values", np.arange(ny)), dtype=np.float64).reshape(-1)
    if x_values.size != nx:
        x_values = np.arange(nx, dtype=np.float64)
    if y_values.size != ny:
        y_values = np.arange(ny, dtype=np.float64)
    xmin, xmax = (float(np.min(x_values)), float(np.max(x_values))) if x_values.size else (0.0, float(max(nx - 1, 1)))
    ymin, ymax = (float(np.min(y_values)), float(np.max(y_values))) if y_values.size else (0.0, float(max(ny - 1, 1)))
    if xmax <= xmin:
        xmax = xmin + 1.0
    if ymax <= ymin:
        ymax = ymin + 1.0
    extent = [xmin, xmax, ymin, ymax]
    x_role = str(getattr(x_axis, "role", "") or "X").upper()
    y_role = str(getattr(y_axis, "role", "") or "Y").upper()
    e_flipped = bool(metadata.get("e_flipped", getattr(snapshot, "e_flipped", False)))
    if e_flipped and y_role == "E":
        image = np.flip(image, axis=0).copy()
        extent[2], extent[3] = extent[3], extent[2]
    elif e_flipped and x_role == "E":
        image = np.flip(image, axis=1).copy()
        extent[0], extent[1] = extent[1], extent[0]
    enhancement = metadata.get("enhancement")
    if not isinstance(enhancement, Mapping):
        enhancement = metadata.get("local_enhancement")
    enhancement = _freeze_publication_2d_enhancement(enhancement, image, metadata)
    background_style = None
    if enhancement is not None and isinstance(enhancement.get("background_style"), Mapping):
        background_style = copy.deepcopy(dict(enhancement["background_style"]))
    elif isinstance(params.get("local_enhancement"), Mapping):
        background_style = copy.deepcopy(dict(params["local_enhancement"].get("background") or {}))
    if background_style is None:
        background_style = copy.deepcopy(style)
    background_info = enhancement.get("background_level_info") if enhancement is not None else None
    from bandscope.core.display_style import is_independent

    if isinstance(background_info, Mapping) and not is_independent(background_style):
        level_info = copy.deepcopy(dict(background_info))
    else:
        resolved_range = None
        if enhancement is not None and enhancement.get("background_range") is not None:
            try:
                resolved_range = tuple(float(value) for value in enhancement["background_range"])
            except Exception:
                resolved_range = None
        try:
            level_info = compute_level_info(
                image, levels, locked_range=None, style=background_style, resolved_range=resolved_range
            )
        except Exception:
            level_info = compute_level_info(image, levels)
    title = str(metadata.get("title") or getattr(page, "title", "") or "")
    xlabel = str(metadata.get("xlabel") or axis_label_text(type("_A", (), {"label": str(getattr(x_axis, "label", "") or ""), "unit": str(getattr(x_axis, "unit", "") or "")})()))
    ylabel = str(metadata.get("ylabel") or axis_label_text(type("_A", (), {"label": str(getattr(y_axis, "label", "") or ""), "unit": str(getattr(y_axis, "unit", "") or "")})()))
    x_unit_text = str(metadata.get("x_unit") or getattr(x_axis, "unit", "") or "")
    y_unit_text = str(metadata.get("y_unit") or getattr(y_axis, "unit", "") or "")
    if x_unit_text and "(" not in xlabel:
        xlabel = f"{xlabel} ({x_unit_text})"
    if y_unit_text and "(" not in ylabel:
        ylabel = f"{ylabel} ({y_unit_text})"
    value_label = str(metadata.get("value_label") or "").strip()
    value_unit = str(metadata.get("value_unit") or "").strip()
    auto_value_label = not value_label or canonical_kind(getattr(page, "page_kind", "")) == PAGE_KIND_SECOND_DERIVATIVE
    intensity_label = (
        f"{value_label} ({value_unit})" if value_label and value_unit
        else value_label or "Intensity (a.u.)"
    )
    if enhancement is not None and enhancement.get("active"):
        if isinstance(background_info, Mapping):
            intensity_label = "Background intensity (a.u.)"
            auto_value_label = True
    payload = {
        "image": image,
        "extent": tuple(extent),
        "aspect": None,
        "title": title,
        "xlabel": xlabel,
        "ylabel": ylabel,
        "level_info": level_info,
        "intensity_label": intensity_label,
        "automatic_labels": ("intensity_label",) if auto_value_label else (),
        "display": {
            "state": copy.deepcopy(params.get("local_enhancement")),
            "background_style": background_style,
            "background_level_info": copy.deepcopy(background_info) if isinstance(background_info, Mapping) else None,
            "resolved_range": None,
            "resolved": enhancement is not None,
        },
        "render_quality": quality,
    }
    if enhancement is not None:
        payload["enhancement"] = enhancement
    snapshot_out = PublicationSnapshot(
        snapshot_id=uuid.uuid4().hex,
        source_page_id=str(getattr(page, "page_id", "") or ""),
        source_page_title=title or str(getattr(page, "title", "") or ""),
        page_kind=canonical_kind(getattr(page, "page_kind", "")),
        view="2d",
        view_family="2d",
        captured_at=datetime.datetime.now().isoformat(timespec="seconds"),
        cmap_name=colormap,
        levels_params=levels,
        locked_range=None,
        coords=coords,
        coord_sources=sources,
        coord_units=units,
        source_desc=title,
        source_revision=(str(getattr(page, "page_id", "") or ""), int(getattr(snapshot, "data_generation", 0) or 0)),
        source_session_id=str(getattr(snapshot, "source_id", "") or "") or None,
    )
    snapshot_out.payload = payload
    return snapshot_out


__all__ = [
    "build_1d_export_data",
    "build_1d_model",
    "build_1d_publication_snapshot",
    "build_2d_publication_snapshot",
    "FIGURE_FORMATS",
    "build_map_export_data",
    "encode_export_payload",
    "figure_export_payload",
    "map_data_payload_from_snapshot",
    "render_1d_figure_bytes",
    "render_map_figure_bytes",
    "safe_filename",
    "tabular_text",
]
