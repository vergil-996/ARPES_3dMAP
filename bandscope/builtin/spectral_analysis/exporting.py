# -*- coding: utf-8 -*-
"""能谱分析页型的数值导出载荷构造（复用共享纯库 core.result_1d）。"""
from __future__ import annotations

import copy
import datetime
import io
import re
import uuid
from typing import Any, Dict, List, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.errors import ContractError, ErrorCode
from bandscope.contracts.persistence import ExportPayload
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

from . import common
from .common import (
    KIND_AXIS_KEYS,
    NEW_KIND_TO_LEGACY,
    PAGE_KIND_CURVE_COMPARISON,
    PAGE_KIND_EDC,
    PAGE_KIND_GENERIC_CURVES,
    PAGE_KIND_LOG_CURVE,
    canonical_kind,
    page_params,
)

FIGURE_FORMATS: Tuple[str, ...] = ("png", "pdf", "svg")
_FIGURE_MIME: Dict[str, str] = {
    "png": "image/png",
    "pdf": "application/pdf",
    "svg": "image/svg+xml",
}

DEFAULT_TITLES: Dict[str, Tuple[str, str]] = {
    "builtin:edc_curve": ("Save EDC curve result", "edc_curve.mat"),
    "builtin:curve_comparison_1d": ("Save EDC comparison result", "curve_comparison_1d.mat"),
    "builtin:log_curve": ("Save EDC log curve result", "log_curve.mat"),
    "builtin:energy_dos": ("Save Energy-DOS result", "energy_dos.mat"),
    "builtin:slice_dos": ("Save slice-integrated intensity", "slice_dos.mat"),
    "builtin:generic_curve": ("导出分析结果", "generic_curve.mat"),
    "builtin:generic_curves": ("导出曲线组结果", "generic_curves.mat"),
    "builtin:second_derivative": ("Save second-derivative result", "second_derivative.mat"),
    "builtin:generic_map2d": ("导出二维结果", "generic_map2d.mat"),
}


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


def build_1d_model(page: Any, context: Mapping[str, Any]) -> Result1DModel:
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
    xlabel = str(context.get("xlabel") or "")
    ylabel = str(context.get("ylabel") or "Intensity (a.u.)")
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
        layout = LAYOUT_CURVES if shared else LAYOUT_UNSUPPORTED
    elif kind == PAGE_KIND_LOG_CURVE:
        if view == "1d" or len(curves) == 1:
            layout = LAYOUT_SINGLE
        elif source_kind == PAGE_KIND_EDC:
            layout = LAYOUT_INDEXED
        else:
            layout = LAYOUT_UNSUPPORTED
    elif kind == PAGE_KIND_CURVE_COMPARISON:
        if source_kind == PAGE_KIND_EDC and policy == "per_curve":
            layout = LAYOUT_INDEXED
        elif source_kind == PAGE_KIND_EDC and policy == "shared":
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

    dialog_title, default_name = DEFAULT_TITLES.get(
        kind, ("导出 1D 曲线结果", f"{legacy_kind or 'result_1d'}.mat")
    )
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
    scope = params.get("source_scope_metadata")
    if scope:
        extra["source_scope_metadata"] = copy.deepcopy(dict(scope))
    if params.get("curve_metadata"):
        pass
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


def build_1d_export_data(page: Any, context: Mapping[str, Any]) -> Tuple[Dict[str, Any], Optional[str]]:
    model = build_1d_model(page, context)
    if not model.exportable_data or model.export_layout == LAYOUT_UNSUPPORTED:
        raise ContractError(
            ErrorCode.UNSUPPORTED_FORMAT,
            "该 1D 结果页不支持数值导出。",
        )
    export_data, primary = build_1d_data_export_payload(model)
    return dict(export_data), primary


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
    options = OutputOptions().with_updates(fmt=fmt)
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
                "xlabel": model.xlabel,
                "ylabel": model.ylabel,
                "x": np.asarray(model.curves[0].x_raw, dtype=np.float64),
                "curves": [
                    {
                        "label": str(curve.label or ""),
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
    }
    options = OutputOptions().with_updates(fmt=fmt)
    figure = None
    try:
        try:
            figure = render_map_figure(payload, options)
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
        text = tabular_text(data, delimiter="," if fmt == "csv" else "\t")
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


__all__ = [
    "build_1d_export_data",
    "build_1d_model",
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
