# -*- coding: utf-8 -*-
"""无弹窗定向 1D/2D 导出承接：经 core.export 写出数据文件与出版图。"""
from __future__ import annotations

import csv
import os
import tempfile
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.data import DataKind
from bandscope.contracts.errors import BandScopeError, ContractError, ErrorCode
from bandscope.contracts.services import CORE_DATA, CORE_EXPORT, CORE_WORKSPACE, EXT_PAGE_TYPES
from bandscope.core.result_1d import LAYOUT_CURVES, curves_export_layout

# ---------------------------------------------------------------- 稳定错误码
#: 2.0 契约统一错误码与定向导出稳定码的兼容常量（1.x 行为断言逐条保留）。
SOURCE_NOT_FOUND = ErrorCode.SOURCE_NOT_FOUND.value
SOURCE_CLOSING = "source_closing"
PAGE_NOT_FOUND = ErrorCode.PAGE_NOT_FOUND.value
SOURCE_PAGE_MISMATCH = "source_page_mismatch"
UNSUPPORTED_PAGE_KIND = ErrorCode.UNSUPPORTED_PAGE_KIND.value
UNSUPPORTED_FORMAT = ErrorCode.UNSUPPORTED_FORMAT.value
EMPTY_RESULT = "empty_result"
EXPORT_NOT_ALLOWED = "export_not_allowed"
SOURCE_UNAVAILABLE = "source_unavailable"
RENDER_FAILED = "render_failed"
IO_ERROR = "io_error"

DATA_FORMATS = ("mat", "npz", "csv", "txt")
FIGURE_FORMATS = ("png", "pdf", "svg", "ai")


@dataclass(frozen=True)
class Result1DExportRequest:
    source_id: Optional[str] = None
    page_id: Optional[str] = None
    output_path: str = ""
    kind: str = "data"
    fmt: Optional[str] = None
    display_e_flip: Optional[bool] = None
    style_id: Optional[str] = None
    overrides: Optional[Mapping[str, Any]] = None
    output_options: Optional[Any] = None
    presentation: Optional[Any] = None
    shared_energy_csv: bool = False


@dataclass(frozen=True)
class Result1DExportOutcome:
    ok: bool
    source_id: Optional[str] = None
    page_id: Optional[str] = None
    page_kind: Optional[str] = None
    kind: str = "data"
    fmt: Optional[str] = None
    output_path: Optional[str] = None
    model_summary: Optional[dict] = None
    error_code: Optional[str] = None
    error_message: str = ""

    def to_dict(self) -> dict:
        return {
            "ok": bool(self.ok),
            "source_id": self.source_id,
            "page_id": self.page_id,
            "page_kind": self.page_kind,
            "kind": self.kind,
            "fmt": self.fmt,
            "output_path": self.output_path,
            "model_summary": self.model_summary,
            "error_code": self.error_code,
            "error_message": self.error_message,
        }


@dataclass(frozen=True)
class MapExportRequest:
    source_id: Optional[str] = None
    page_id: Optional[str] = None
    output_path: str = ""
    kind: str = "data"
    fmt: Optional[str] = None
    output_options: Optional[Any] = None


@dataclass(frozen=True)
class MapExportOutcome:
    ok: bool
    source_id: Optional[str] = None
    page_id: Optional[str] = None
    page_kind: Optional[str] = None
    kind: str = "data"
    fmt: Optional[str] = None
    output_path: Optional[str] = None
    value_label: Optional[str] = None
    shape: Optional[Tuple[int, int]] = None
    error_code: Optional[str] = None
    error_message: str = ""

    def to_dict(self) -> dict:
        return {
            "ok": bool(self.ok),
            "source_id": self.source_id,
            "page_id": self.page_id,
            "page_kind": self.page_kind,
            "kind": self.kind,
            "fmt": self.fmt,
            "output_path": self.output_path,
            "value_label": self.value_label,
            "shape": list(self.shape) if self.shape is not None else None,
            "error_code": self.error_code,
            "error_message": self.error_message,
        }


def _page_provider(ctx: Any, page: Any) -> Any:
    """按页型注册表查找当前页的真实提供者（只读查询，不导入其它插件）。"""
    if ctx is None or page is None:
        return None
    try:
        contributions = tuple(ctx.contributions(EXT_PAGE_TYPES) or ())
    except Exception:
        return None
    page_kind = str(getattr(page, "page_kind", "") or "")
    for provider in contributions:
        if str(getattr(provider, "page_kind", "") or "") != page_kind:
            continue
        if bool(getattr(provider, "is_missing_plugin_placeholder", False)):
            continue
        return provider
    return None


def _page_curves_layout(ctx: Any, page: Any) -> str:
    """页面模型的曲线组导出布局；提供者未声明曲线上下文时视为非曲线组布局。"""
    provider = _page_provider(ctx, page)
    compute = getattr(provider, "compute_context", None)
    if not callable(compute):
        return ""
    try:
        context = compute(page, _resolve(ctx, CORE_DATA), None)
    except Exception:
        return ""
    if not isinstance(context, Mapping):
        return ""
    return curves_export_layout(context)


def _resolve(ctx: Any, service_id: str) -> Any:
    if ctx is None:
        return None
    try:
        return ctx.get_service(service_id, required=False)
    except Exception:
        return None


def _resolve_target(ctx: Any, request: Any) -> Tuple[Any, Any, Optional[str], str]:
    workspace = _resolve(ctx, CORE_WORKSPACE)
    if workspace is None:
        return None, None, ErrorCode.INPUT_UNAVAILABLE.value, "未找到工作区服务。"
    source_id = getattr(request, "source_id", None)
    if source_id:
        try:
            known = {str(getattr(source, "source_id", "") or "") for source in (workspace.list_sources() or ())}
        except Exception:
            known = set()
        if known and str(source_id) not in known:
            return workspace, None, SOURCE_NOT_FOUND, f"数据源不存在：{source_id}"
    page = None
    page_id = getattr(request, "page_id", None)
    if page_id:
        try:
            page = workspace.get_page(str(page_id))
        except Exception:
            page = None
        if page is None:
            return workspace, None, PAGE_NOT_FOUND, f"页面不存在：{page_id}"
    else:
        try:
            page = workspace.active_page()
        except Exception:
            page = None
        if page is None:
            return workspace, None, ErrorCode.INPUT_UNAVAILABLE.value, "没有可导出的目标页面。"
    if source_id and str(getattr(page, "source_id", "") or "") != str(source_id):
        return workspace, page, SOURCE_PAGE_MISMATCH, "目标页面不属于指定数据源。"
    return workspace, page, None, ""


def _finite_range(values: np.ndarray) -> Optional[list]:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    finite = arr[np.isfinite(arr)]
    if finite.size == 0:
        return None
    return [float(np.min(finite)), float(np.max(finite))]


def _snapshot_summary(snapshot: Any, page: Any = None) -> Optional[dict]:
    if snapshot is None:
        return None
    try:
        array = np.asarray(getattr(snapshot, "array"))
    except Exception:
        array = None
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    metadata = getattr(snapshot, "metadata", None)
    meta = dict(metadata) if isinstance(metadata, Mapping) else {}
    kind = getattr(snapshot, "kind", None)
    kind_value = getattr(kind, "value", kind)
    axis_records = []
    for axis in axes:
        try:
            values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
        except Exception:
            values = np.asarray([], dtype=np.float64)
        axis_records.append({
            "role": str(getattr(axis, "role", "") or ""),
            "label": str(getattr(axis, "label", "") or ""),
            "unit": str(getattr(axis, "unit", "") or ""),
            "size": int(values.size),
            "is_flipped_display": bool(getattr(axis, "is_flipped_display", False)),
        })
    xlabel = str(meta.get("xlabel") or (axis_records[0]["label"] if axis_records else ""))
    ylabel = str(meta.get("ylabel") or (axis_records[-1]["label"] if axis_records else ""))
    is_curve = kind is DataKind.CURVE_1D
    flipped = bool(getattr(snapshot, "e_flipped", False))
    page_id = getattr(snapshot, "page_id", None) or (
        getattr(page, "page_id", None) if page is not None else None
    )
    curves = []
    if is_curve and array is not None and array.ndim == 1:
        curves.append({
            "label": str(meta.get("title") or (getattr(page, "title", "") if page is not None else "")),
            "point_count": int(array.size),
            "x_range": _finite_range(axes[0].values) if axes else None,
            "y_range": _finite_range(array),
        })
    result = {
        "page_id": page_id,
        "page_kind": str(getattr(page, "page_kind", "") or "") if page is not None else "",
        "source_id": str(getattr(snapshot, "source_id", "") or ""),
        "kind": str(kind_value or ""),
        "view": "1d" if is_curve else ("2d" if kind is DataKind.MAP_2D else ""),
        "shape": [int(size) for size in array.shape] if array is not None else [],
        "xlabel": xlabel,
        "ylabel": ylabel,
        "x_axis_key": str(meta.get("x_axis_key") or (axis_records[0]["role"] if axis_records else "")),
        "e_flipped": flipped,
        "flip_x": flipped,
        "exportable_data": bool(array is not None and array.size > 0),
        "allow_tabular": bool(is_curve and array is not None and array.ndim == 1),
        "export_layout": "single" if is_curve else ("map" if kind is DataKind.MAP_2D else "unsupported"),
        "curve_count": len(curves),
        "curves": curves,
        "axes": axis_records,
    }
    for key in ("title", "value_label"):
        if meta.get(key) is not None:
            result[key] = str(meta.get(key))
    return result


def _map_summary(snapshot: Any) -> Tuple[Optional[str], Optional[Tuple[int, int]]]:
    if snapshot is None:
        return None, None
    metadata = getattr(snapshot, "metadata", None)
    meta = dict(metadata) if isinstance(metadata, Mapping) else {}
    value_label = meta.get("value_label")
    value_label = str(value_label) if value_label not in (None, "") else None
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    shape = None
    if len(axes) >= 2:
        try:
            shape = (
                int(len(np.asarray(getattr(axes[0], "values", ()), dtype=np.float64).reshape(-1))),
                int(len(np.asarray(getattr(axes[1], "values", ()), dtype=np.float64).reshape(-1))),
            )
        except Exception:
            shape = None
    if shape is None:
        try:
            array = np.asarray(getattr(snapshot, "array"))
            if array.ndim == 2:
                shape = (int(array.shape[1]), int(array.shape[0]))
        except Exception:
            shape = None
    return value_label, shape


def _capture_snapshot(service: Any, page_id: str) -> Any:
    capture = getattr(service, "capture_page_snapshot", None)
    if not callable(capture):
        return None
    try:
        return capture(str(page_id))
    except Exception:
        return None


def display_flip_for_target(ctx: Any, target: Any) -> bool:
    """读取目标页只读快照中的显示翻转态（2.0 页面参数 e_flipped 的公开观察面）。"""
    try:
        page_id = target if isinstance(target, str) else str(getattr(target, "page_id", "") or "")
        if not page_id and target is not None:
            spec = getattr(target, "spec", None)
            page_id = str(getattr(spec, "page_id", "") or "")
        if not page_id:
            return False
        service = _resolve(ctx, CORE_EXPORT)
        capture = getattr(service, "capture_page_snapshot", None)
        if not callable(capture):
            return False
        snapshot = capture(str(page_id))
        if bool(getattr(snapshot, "e_flipped", False)):
            return True
        for axis in tuple(getattr(snapshot, "axes", ()) or ()):
            if bool(getattr(axis, "is_flipped_display", False)):
                return True
        return False
    except Exception:
        return False


def _render_styled_publication(service: Any, page: Any, fmt: str, path: str,
                               request: Any) -> Tuple[bool, Optional[str], str]:
    """按请求的 style/overrides/output_options/presentation 渲染出版图（含 ai）。"""
    from bandscope.exporting.publication_export import render_and_save
    from bandscope.exporting.publication_models import DEFAULT_STYLE_ID, OutputOptions, resolve_style
    from bandscope.exporting.publication_text import resolve_language

    capture = getattr(service, "capture_publication_snapshot", None)
    if not callable(capture):
        return False, SOURCE_UNAVAILABLE, "导出服务不支持出版图快照。"
    try:
        snapshot = capture(str(getattr(page, "page_id", "") or ""))
    except BandScopeError as exc:
        return False, exc.code.value, exc.message
    except Exception as exc:
        return False, SOURCE_UNAVAILABLE, str(exc) or "无法抓取出版图快照。"
    raw_options = getattr(request, "output_options", None)
    options = raw_options if raw_options is not None else OutputOptions()
    try:
        if hasattr(options, "with_updates"):
            options = options.with_updates(fmt=fmt)
        else:
            options = OutputOptions(fmt=fmt)
    except Exception:
        options = OutputOptions(fmt=fmt)
    options = options.with_updates(language=resolve_language(
        getattr(options, "language", None), getattr(snapshot, "restored_publication", None)
    ))
    style = resolve_style(
        snapshot.view_family,
        getattr(request, "style_id", None) or DEFAULT_STYLE_ID[snapshot.view_family],
    )
    kwargs = {}
    presentation = getattr(request, "presentation", None)
    if presentation is not None:
        kwargs["presentation"] = presentation
    try:
        render_and_save(
            snapshot,
            style,
            dict(getattr(request, "overrides", None) or {}),
            options,
            str(path),
            **kwargs,
        )
    except OSError as exc:
        return False, IO_ERROR, str(exc) or "写文件失败。"
    except ValueError as exc:
        return False, EMPTY_RESULT, str(exc) or "导出结果为空。"
    except Exception as exc:
        return False, RENDER_FAILED, str(exc) or "出版图渲染失败。"
    return True, None, "导出完成。"


def _direct_export(ctx: Any, request: Any, outcome_cls: Any) -> Any:
    if ctx is None:
        return outcome_cls(
            False, error_code=ErrorCode.INPUT_UNAVAILABLE.value, error_message="缺少插件上下文。"
        )
    workspace, page, error_code, error_message = _resolve_target(ctx, request)
    kind_name = str(getattr(request, "kind", "data") or "data").strip().lower()
    path = str(getattr(request, "output_path", "") or "")
    if error_code is not None or page is None:
        source_id = getattr(page, "source_id", None) if page is not None else getattr(request, "source_id", None)
        page_id = str(getattr(page, "page_id", "") or "") if page is not None else getattr(request, "page_id", None)
        page_kind = str(getattr(page, "page_kind", "") or "") if page is not None else None
        return outcome_cls(
            False,
            source_id=source_id,
            page_id=page_id,
            page_kind=page_kind,
            kind=kind_name,
            fmt=getattr(request, "fmt", None),
            output_path=path or None,
            error_code=error_code or ErrorCode.INPUT_UNAVAILABLE.value,
            error_message=str(error_message or "没有可导出的目标页面。"),
        )
    page_id = str(getattr(page, "page_id", "") or "")
    page_kind = str(getattr(page, "page_kind", "") or "")
    source_id = getattr(page, "source_id", None)
    if kind_name not in ("data", "figure"):
        return outcome_cls(
            False, source_id=source_id, page_id=page_id, page_kind=page_kind,
            kind=kind_name, fmt=getattr(request, "fmt", None), output_path=path or None,
            error_code=UNSUPPORTED_FORMAT, error_message=f"不支持的导出种类：{kind_name}",
        )
    requested_fmt = str(getattr(request, "fmt", None) or "").strip().lower().lstrip(".")
    if not requested_fmt:
        extension = os.path.splitext(path)[1].lstrip(".").lower()
        requested_fmt = extension or ("png" if kind_name == "figure" else "csv")
    fmt = requested_fmt
    allowed = FIGURE_FORMATS if kind_name == "figure" else DATA_FORMATS
    if fmt not in allowed:
        return outcome_cls(
            False, source_id=source_id, page_id=page_id, page_kind=page_kind,
            kind=kind_name, fmt=fmt, output_path=path or None,
            error_code=UNSUPPORTED_FORMAT,
            error_message=f"{kind_name} 导出不支持 {fmt or '未知'} 格式。",
        )
    if not path:
        return outcome_cls(
            False, source_id=source_id, page_id=page_id, page_kind=page_kind,
            kind=kind_name, fmt=fmt,
            error_code=ErrorCode.INVALID_PARAMS.value, error_message="没有给出导出路径。",
        )
    display_e_flip = getattr(request, "display_e_flip", None)
    if display_e_flip is not None:
        current = display_flip_for_target(ctx, page)
        if bool(display_e_flip) != current:
            return outcome_cls(
                False, source_id=source_id, page_id=page_id, page_kind=page_kind,
                kind=kind_name, fmt=fmt, output_path=path,
                error_code=ErrorCode.INVALID_PARAMS.value,
                error_message="2.0 导出以页面显示状态为准；请切换页面 e_flipped 后再导出。",
            )
    if kind_name == "data" and fmt == "csv" and bool(getattr(request, "shared_energy_csv", False)):
        # 共享能量列 CSV 只对页面模型布局为 LAYOUT_CURVES 的曲线组开放；
        # 其他布局仍显式 unsupported_format，不静默降级为单曲线/索引布局。
        if _page_curves_layout(ctx, page) != LAYOUT_CURVES:
            return outcome_cls(
                False, source_id=source_id, page_id=page_id, page_kind=page_kind,
                kind=kind_name, fmt=fmt, output_path=path,
                error_code=UNSUPPORTED_FORMAT,
                error_message="shared_energy_csv 仅支持页面模型布局为 LAYOUT_CURVES 的共享横轴曲线页。",
            )
    service = _resolve(ctx, CORE_EXPORT)
    if service is None:
        return outcome_cls(
            False, source_id=source_id, page_id=page_id, page_kind=page_kind,
            kind=kind_name, fmt=fmt, output_path=path,
            error_code=ErrorCode.INPUT_UNAVAILABLE.value, error_message="导出服务不可用。",
        )
    styled = kind_name == "figure" and (
        fmt == "ai"
        or getattr(request, "style_id", None) is not None
        or getattr(request, "overrides", None) is not None
        or getattr(request, "output_options", None) is not None
        or getattr(request, "presentation", None) is not None
    )
    if styled:
        ok, error_code, error_message = _render_styled_publication(service, page, fmt, path, request)
    else:
        # 与 list_formats 一致：页型未声明该格式时必须显式 unsupported_format，
        # 不得绕过页型提供者另起渲染通道。
        try:
            declared = tuple(str(item) for item in (service.list_formats(page_id) or ()))
        except Exception:
            declared = ()
        if fmt not in declared:
            return outcome_cls(
                False, source_id=source_id, page_id=page_id, page_kind=page_kind,
                kind=kind_name, fmt=fmt, output_path=path,
                error_code=UNSUPPORTED_FORMAT,
                error_message=f"页面类型 {page_kind} 未声明导出格式：{fmt!r}",
            )
        try:
            receipt = service.export_page(page_id, fmt, path)
        except Exception as exc:
            return outcome_cls(
                False, source_id=source_id, page_id=page_id, page_kind=page_kind,
                kind=kind_name, fmt=fmt, output_path=path,
                error_code="export_failed", error_message=str(exc),
            )
        ok = bool(getattr(receipt, "ok", False))
        error_code = None if ok else str(getattr(receipt, "code", "") or "export_failed")
        error_message = "" if ok else str(getattr(receipt, "message", "") or "导出失败。")
    if not ok:
        return outcome_cls(
            False, source_id=source_id, page_id=page_id, page_kind=page_kind,
            kind=kind_name, fmt=fmt, output_path=path,
            error_code=error_code or "export_failed",
            error_message=error_message or "导出失败。",
        )
    snapshot = _capture_snapshot(service, page_id)
    if outcome_cls is Result1DExportOutcome:
        return outcome_cls(
            ok=True, source_id=source_id, page_id=page_id, page_kind=page_kind,
            kind=kind_name, fmt=fmt, output_path=path,
            model_summary=_snapshot_summary(snapshot, page),
        )
    value_label, shape = _map_summary(snapshot)
    return outcome_cls(
        ok=True, source_id=source_id, page_id=page_id, page_kind=page_kind,
        kind=kind_name, fmt=fmt, output_path=path,
        value_label=value_label, shape=shape,
    )


def export_1d_result(ctx: Any, request: Optional[Result1DExportRequest] = None) -> Result1DExportOutcome:
    return _direct_export(ctx, request or Result1DExportRequest(), Result1DExportOutcome)


def export_map_result(ctx: Any, request: Optional[MapExportRequest] = None) -> MapExportOutcome:
    return _direct_export(ctx, request or MapExportRequest(), MapExportOutcome)


# ------------------------------------------------------------------ 精确快照表
def _number_cell(value: Any) -> str:
    """逐点精确写回：最短可往返表示；NaN 仍然是 nan，不当作 0。"""
    return repr(float(value))


def _axis_key(axis: Any, metadata: Mapping[str, Any], fallback: str) -> str:
    explicit = metadata.get("x_export_key")
    if explicit:
        return str(explicit)
    from .exporters import _axis_key as exporter_axis_key
    return exporter_axis_key(axis, fallback)


def _write_exact_columns(x_values: Any, columns: Any, path: str, *,
                         delimiter: str, first_header: str) -> None:
    x = np.asarray(x_values, dtype=np.float64).ravel()
    rows = [(str(label), np.asarray(values, dtype=np.float64).ravel()) for label, values in columns]
    for _label, values in rows:
        if values.size != x.size:
            raise ContractError(ErrorCode.UNSUPPORTED_FORMAT, "曲线组的坐标与数值点数不一致。")
    header = [str(first_header or "x")] + [
        label or f"Curve {index + 1}" for index, (label, _values) in enumerate(rows)
    ]
    dest = os.path.abspath(str(path))
    directory = os.path.dirname(dest) or "."
    os.makedirs(directory, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as folder:
        candidate = os.path.join(folder, "curves.csv")
        with open(candidate, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, delimiter=delimiter, lineterminator="\n")
            writer.writerow(header)
            for index in range(x.size):
                writer.writerow(
                    [_number_cell(x[index])]
                    + [_number_cell(values[index]) for _label, values in rows]
                )
        os.replace(candidate, dest)


def _write_exact_map_grid(x_values: Any, y_values: Any, data: Any, path: str, *,
                          delimiter: str, x_key: str, y_key: str) -> None:
    x = np.asarray(x_values, dtype=np.float64).ravel()
    y = np.asarray(y_values, dtype=np.float64).ravel()
    matrix = np.asarray(data, dtype=np.float64)
    if matrix.shape != (x.size, y.size):
        raise ContractError(ErrorCode.UNSUPPORTED_FORMAT, "二维结果的形状与坐标不一致。")
    dest = os.path.abspath(str(path))
    directory = os.path.dirname(dest) or "."
    os.makedirs(directory, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as folder:
        candidate = os.path.join(folder, "map.csv")
        with open(candidate, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, delimiter=delimiter, lineterminator="\n")
            writer.writerow([f"{x_key} / {y_key}"] + [_number_cell(value) for value in y])
            for index in range(x.size):
                writer.writerow(
                    [_number_cell(x[index])]
                    + [_number_cell(value) for value in matrix[index]]
                )
        os.replace(candidate, dest)


def write_snapshot_table(ctx: Any, page_id: str, path: str) -> None:
    """冻结结果页（曲线 / 二维图）的精确表格写出：从只读 DataSnapshot 取数。"""
    if ctx is None:
        raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "缺少插件上下文。")
    service = _resolve(ctx, CORE_EXPORT)
    capture = getattr(service, "capture_page_snapshot", None)
    if not callable(capture):
        raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "导出服务不可用。")
    try:
        snapshot = capture(str(page_id))
    except BandScopeError:
        raise
    except Exception as exc:
        raise ContractError(ErrorCode.INPUT_UNAVAILABLE, f"无法抓取页面导出快照：{exc}") from exc
    if snapshot is None:
        raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "无法抓取页面导出快照。")
    delimiter = "," if str(path).lower().endswith(".csv") else "\t"
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    metadata = getattr(snapshot, "metadata", None)
    meta = dict(metadata) if isinstance(metadata, Mapping) else {}
    kind = getattr(snapshot, "kind", None)
    if kind is DataKind.CURVE_1D:
        array = np.asarray(snapshot.array, dtype=np.float64)
        x_axis = axes[0] if axes else None
        x_values = (
            np.asarray(getattr(x_axis, "values", ()), dtype=np.float64)
            if x_axis is not None else np.arange(array.size, dtype=np.float64)
        )
        if x_values.size != array.size:
            x_values = np.arange(array.size, dtype=np.float64)
        _write_exact_columns(
            x_values,
            [("intensity", array)],
            path,
            delimiter=delimiter,
            first_header=_axis_key(x_axis, meta, "x"),
        )
        return
    if kind is DataKind.MAP_2D:
        if len(axes) < 2:
            raise ContractError(ErrorCode.UNSUPPORTED_FORMAT, "二维结果页缺少坐标轴。")
        x_axis, y_axis = axes[0], axes[1]
        x_values = np.asarray(getattr(x_axis, "values", ()), dtype=np.float64).reshape(-1)
        y_values = np.asarray(getattr(y_axis, "values", ()), dtype=np.float64).reshape(-1)
        array = np.asarray(snapshot.array, dtype=np.float64)
        if array.shape == (y_values.size, x_values.size):
            data = array.T
        elif array.shape == (x_values.size, y_values.size):
            data = array
        else:
            raise ContractError(ErrorCode.UNSUPPORTED_FORMAT, "二维结果的形状与坐标不一致。")
        _write_exact_map_grid(
            x_values, y_values, data, path,
            delimiter=delimiter,
            x_key=_axis_key(x_axis, {"x_export_key": meta.get("x_export_key")}, "x"),
            y_key=_axis_key(y_axis, {"x_export_key": meta.get("y_export_key")}, "y"),
        )
        return
    raise ContractError(ErrorCode.UNSUPPORTED_FORMAT, "该页面没有可写出的冻结快照表格。")


__all__ = [
    "DATA_FORMATS",
    "EMPTY_RESULT",
    "EXPORT_NOT_ALLOWED",
    "FIGURE_FORMATS",
    "IO_ERROR",
    "MapExportOutcome",
    "MapExportRequest",
    "PAGE_NOT_FOUND",
    "RENDER_FAILED",
    "Result1DExportOutcome",
    "Result1DExportRequest",
    "SOURCE_CLOSING",
    "SOURCE_NOT_FOUND",
    "SOURCE_PAGE_MISMATCH",
    "SOURCE_UNAVAILABLE",
    "UNSUPPORTED_FORMAT",
    "UNSUPPORTED_PAGE_KIND",
    "display_flip_for_target",
    "export_1d_result",
    "export_map_result",
    "write_snapshot_table",
]
