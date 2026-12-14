# -*- coding: utf-8 -*-
"""无弹窗定向 1D 导出入口（衔接方向 C 的目标寻址与只读来源视图）。

按 (source_id, page_id) 定向导出 1D 曲线结果页的数据文件与出版图：永不切源、
不抢焦点、不弹窗；失败一律返回带稳定错误码的 Result1DExportOutcome，成功与
失败结果都可直接 json.dumps()。
"""
from __future__ import annotations

import csv
import datetime
import os
import uuid
import tempfile
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Tuple

import numpy as np

from bandscope.app.analysis_operations import resolve_target, runtime_for
from bandscope.app.plugin_result_pages import (
    MAP_PAGE_KIND,
    export_keys,
    map_data_payload,
    map_publication_payload,
    normalize_curves,
    normalize_map,
)
from bandscope.core.result_1d import (
    CURVE_1D_PAGE_KINDS,
    LAYOUT_CURVES,
    build_1d_data_export_payload,
    build_1d_publication_payload,
)
from bandscope.exporting import tabular_export
from bandscope.processing.edc_operation import EdcOperationError

# ---------------------------------------------------------------- 稳定错误码
SOURCE_NOT_FOUND = "source_not_found"
SOURCE_CLOSING = "source_closing"
PAGE_NOT_FOUND = "page_not_found"
SOURCE_PAGE_MISMATCH = "source_page_mismatch"
UNSUPPORTED_PAGE_KIND = "unsupported_page_kind"
UNSUPPORTED_FORMAT = "unsupported_format"
EMPTY_RESULT = "empty_result"
EXPORT_NOT_ALLOWED = "export_not_allowed"
SOURCE_UNAVAILABLE = "source_unavailable"
RENDER_FAILED = "render_failed"
IO_ERROR = "io_error"

DATA_FORMATS = ("mat", "npz", "csv", "txt")
FIGURE_FORMATS = ("png", "pdf", "svg", "ai")

#: 冻结快照页：上下文不读数据源，离线后仍可导出。
_FROZEN_PAGE_KINDS = frozenset(
    {"curve_comparison_1d", "log_curve", "plugin_curve", "plugin_curves", "plugin_map"}
)


@dataclass(frozen=True)
class Result1DExportRequest:
    """一次定向 1D 导出请求。

    source_id / page_id 的寻址规则与方向 C 一致：都为空指当前源当前页，只给
    page_id 时按页面归属反查数据源。
    """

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
    """导出结果：成功带模型摘要，失败带稳定错误码；永不弹窗。"""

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
        """纯 JSON 可序列化字典，供程序调用与后续 MCP 工具直接返回。"""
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
    """一次定向二维结果导出请求；寻址规则与 Result1DExportRequest 一致。"""

    source_id: Optional[str] = None
    page_id: Optional[str] = None
    output_path: str = ""
    kind: str = "data"
    fmt: Optional[str] = None
    output_options: Optional[Any] = None


@dataclass(frozen=True)
class MapExportOutcome:
    """二维结果导出结果：成功带形状与物理量，失败带稳定错误码；永不弹窗。"""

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


class _ExportFailure(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ------------------------------------------------------------------ 统一入口
def export_1d_result(host, request: Optional[Result1DExportRequest] = None):
    """对指定数据源与页面的 1D 结果页执行无弹窗导出。"""
    request = request or Result1DExportRequest()
    target = None
    try:
        target = resolve_target(host, request)
        spec = target.spec
        page_kind = str(getattr(spec, "page_kind", "") or "")
        if page_kind not in CURVE_1D_PAGE_KINDS:
            raise _ExportFailure(
                UNSUPPORTED_PAGE_KIND, f"页面类型 {page_kind} 不是 1D 曲线结果页。"
            )
        fmt = _resolve_format(request)
        path = str(request.output_path or "")
        if not path:
            raise _ExportFailure(IO_ERROR, "没有给出导出路径。")

        runtime = runtime_for(host, target)
        context = _compute_context(runtime, spec)
        if context is None:
            raise _ExportFailure(SOURCE_UNAVAILABLE, "目标页的 1D 上下文不可用。")
        if context.get("crop_empty"):
            raise _ExportFailure(EMPTY_RESULT, "当前裁剪范围内没有有效数据。")

        model = _build_model(host, runtime, target, context, request)
        if request.kind == "data":
            if (request.shared_energy_csv and fmt == "csv" and model.source_curve_kind == "edc_curve"
                    and model.page_kind == "curve_comparison_1d"
                    and len(model.curves) > 1):
                _write_shared_energy_csv(model, path)
            else:
                _write_data(model, fmt, path)
        else:
            _write_figure(target, model, fmt, path, request)
        return Result1DExportOutcome(
            ok=True,
            source_id=target.source_id,
            page_id=str(spec.page_id),
            page_kind=page_kind,
            kind=request.kind,
            fmt=fmt,
            output_path=path,
            model_summary=model.to_summary_dict(),
        )
    except EdcOperationError as exc:
        return _failed(target, request, exc.code, exc.message)
    except _ExportFailure as exc:
        return _failed(target, request, exc.code, exc.message)
    except OSError as exc:
        return _failed(target, request, IO_ERROR, str(exc) or "写文件失败。")
    except Exception as exc:  # 兜底：永不弹窗，转成稳定错误码
        code = RENDER_FAILED if request.kind == "figure" else SOURCE_UNAVAILABLE
        return _failed(target, request, code, str(exc) or "导出失败。")


def _failed(target, request, code, message) -> Result1DExportOutcome:
    spec = getattr(target, "spec", None)
    return Result1DExportOutcome(
        ok=False,
        source_id=getattr(target, "source_id", None),
        page_id=str(spec.page_id) if spec is not None else None,
        page_kind=str(getattr(spec, "page_kind", "") or "") or None,
        kind=str(request.kind or "data"),
        fmt=request.fmt,
        output_path=request.output_path or None,
        error_code=code,
        error_message=str(message or ""),
    )


# ------------------------------------------------------------------ 目标与上下文
def _resolve_format(request) -> str:
    kind = str(request.kind or "").lower()
    if kind not in {"data", "figure"}:
        raise _ExportFailure(UNSUPPORTED_FORMAT, f"不支持的导出种类：{request.kind}")
    fmt = str(request.fmt or "").lower().lstrip(".")
    if not fmt:
        fmt = os.path.splitext(str(request.output_path or ""))[1].lstrip(".").lower()
    allowed = DATA_FORMATS if kind == "data" else FIGURE_FORMATS
    if fmt not in allowed:
        raise _ExportFailure(
            UNSUPPORTED_FORMAT, f"{kind} 导出不支持 {fmt or '未知'} 格式。"
        )
    return fmt


def _compute_context(runtime, spec):
    try:
        return runtime._compute_render_context(spec)
    except Exception as exc:
        raise _ExportFailure(
            SOURCE_UNAVAILABLE, str(exc) or "目标页的 1D 上下文不可用。"
        ) from exc


def _is_frozen_page(spec) -> bool:
    kind = str(getattr(spec, "page_kind", "") or "")
    params = getattr(spec, "params", None) or {}
    if kind in _FROZEN_PAGE_KINDS:
        return True
    return kind == "edc_curve" and params.get("base_curve") is not None


def _coords_for(runtime) -> dict:
    core = getattr(runtime, "core", None)
    coords = getattr(core, "coords", None)
    return dict(coords) if isinstance(coords, Mapping) else {}


def _call(runtime, name, *args):
    method = getattr(runtime, name, None)
    if not callable(method):
        return None
    try:
        return method(*args)
    except Exception:
        return None


def _persisted_flip(spec) -> bool:
    """该页落盘的翻转态；没有落盘记录时缺省 False。"""
    params = getattr(spec, "params", None) or {}
    control_state = params.get("control_state")
    if not isinstance(control_state, Mapping):
        return False
    for holder in (
        control_state,
        control_state.get("image"),
        control_state.get("timeline"),
    ):
        if not isinstance(holder, Mapping):
            continue
        for key in ("e_flip", "switch_flip", "display_e_flip"):
            if key in holder:
                try:
                    return bool(holder[key])
                except (TypeError, ValueError):
                    continue
    return False


def _resolve_flip(host, target, request) -> bool:
    if request.display_e_flip is not None:
        return bool(request.display_e_flip)
    return display_flip_for_target(host, target)


def display_flip_for_target(host, target) -> bool:
    if target.session is None or (target.is_active_source and target.is_current_page):
        bar = host.__dict__.get("timeline_bar")
        switch = getattr(bar, "switch_flip", None)
        if switch is not None:
            try:
                return bool(switch.isChecked())
            except Exception:
                return False
        return False
    return _persisted_flip(target.spec)


def _build_model(host, runtime, target, context, request):
    spec = target.spec
    params = dict(getattr(spec, "params", None) or {})
    frozen = _is_frozen_page(spec)
    coords = {} if frozen else _coords_for(runtime)
    time_metadata = (
        {} if frozen else (_call(runtime, "_1d_time_metadata", spec, coords) or {})
    )
    scope = params.get("source_scope_metadata")
    if scope is None and not frozen:
        scope = _call(
            runtime,
            "_scope_export_metadata",
            _call(runtime, "_scope_for_spec", spec),
            coords,
        )
    builder = getattr(runtime, "_result_1d_model_for_context", None)
    if builder is None:
        raise _ExportFailure(SOURCE_UNAVAILABLE, "宿主不支持 1D 结果模型。")
    try:
        return builder(
            context,
            spec,
            display_e_flip=_resolve_flip(host, target, request),
            time_metadata=time_metadata,
            scope_metadata=scope,
        )
    except (TypeError, ValueError) as exc:
        raise _ExportFailure(
            SOURCE_UNAVAILABLE, str(exc) or "1D 结果模型不可用。"
        ) from exc


# ------------------------------------------------------------------ 落盘
def _write_shared_energy_csv(model, path):
    """One intensity column per box, without interpolation or display flipping."""
    curves = model.curves
    energy = curves[0].x_raw
    if not model.exportable_data or not all(np.array_equal(c.x_raw, energy) for c in curves):
        raise _ExportFailure(UNSUPPORTED_FORMAT, "多条 EDC 的能量轴不一致。")
    header = ["E"] + [f"intensity_{i+1}" for i in range(len(curves))]
    dest = Path(path)
    with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
        candidate = Path(folder) / "edc.csv"
        np.savetxt(candidate, np.column_stack([energy, *(c.y_raw for c in curves)]),
                   delimiter=",", header=",".join(header), comments="")
        os.replace(candidate, dest)


def _write_data(model, fmt, path) -> None:
    if not model.exportable_data:
        raise _ExportFailure(EXPORT_NOT_ALLOWED, "该页面不允许导出叠加曲线数据。")
    if fmt in {"csv", "txt"} and not model.allow_tabular:
        raise _ExportFailure(UNSUPPORTED_FORMAT, "多曲线页不支持文本／表格导出。")
    if model.export_layout == LAYOUT_CURVES and fmt in {"csv", "txt"}:
        # 通用曲线组：首列横坐标，其后每条曲线一列（标签即表头）。
        _write_columns(
            model.curves[0].x_raw,
            [(curve.label, curve.y_raw) for curve in model.curves],
            path,
            delimiter="," if fmt == "csv" else "\t",
            first_header=str(model.x_export_key or "x"),
        )
        return
    export_data, primary_x_key = build_1d_data_export_payload(model)
    try:
        tabular_export.save_dict_to_path(path, export_data, primary_x_key=primary_x_key)
    except OSError as exc:
        raise _ExportFailure(IO_ERROR, str(exc) or "写文件失败。") from exc
    except ValueError as exc:
        raise _ExportFailure(UNSUPPORTED_FORMAT, str(exc)) from exc


def _write_columns(x_values, columns, path, *, delimiter, first_header) -> None:
    """首列坐标，其后每条曲线一列；NaN 写成 nan，保持声明过的缺失点。"""
    x = np.asarray(x_values, dtype=np.float64).ravel()
    rows = [(str(label), np.asarray(values, dtype=np.float64).ravel()) for label, values in columns]
    for label, values in rows:
        if values.size != x.size:
            raise _ExportFailure(UNSUPPORTED_FORMAT, "曲线组的坐标与数值点数不一致。")
    dest = Path(path)
    header = [str(first_header or "x")] + [label or f"Curve {index + 1}"
                                           for index, (label, _values) in enumerate(rows)]
    with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
        candidate = Path(folder) / "curves.csv"
        with open(candidate, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, delimiter=delimiter, lineterminator="\n")
            writer.writerow(header)
            for index in range(x.size):
                writer.writerow(
                    [_number_cell(x[index])]
                    + [_number_cell(values[index]) for _label, values in rows]
                )
        os.replace(candidate, dest)


def _write_map_grid(snapshot, path, *, delimiter=",") -> None:
    """二维网格：首行 y 坐标、首列 x 坐标、单元格为数值。"""
    x = np.asarray(snapshot["x"], dtype=np.float64)
    y = np.asarray(snapshot["y"], dtype=np.float64)
    data = np.asarray(snapshot["data"], dtype=np.float64)
    if data.shape != (x.size, y.size):
        raise _ExportFailure(UNSUPPORTED_FORMAT, "二维结果的形状与坐标不一致。")
    x_key, y_key = export_keys(snapshot)
    dest = Path(path)
    with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
        candidate = Path(folder) / "map.csv"
        with open(candidate, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, delimiter=delimiter, lineterminator="\n")
            writer.writerow([f"{x_key} / {y_key}"] + [_number_cell(value) for value in y])
            for index in range(x.size):
                writer.writerow(
                    [_number_cell(x[index])]
                    + [_number_cell(value) for value in data[index]]
                )
        os.replace(candidate, dest)


def _number_cell(value) -> str:
    """逐点精确写回：最短可往返表示；NaN 仍然是 nan，不当作 0。"""
    return repr(float(value))


def write_snapshot_table(spec, path) -> None:
    """冻结快照页（曲线组 / 二维图）的精确表格写出，供界面导出复用。"""
    from bandscope.app.plugin_result_pages import CURVES_PAGE_KIND, export_keys

    kind = str(getattr(spec, "page_kind", "") or "")
    params = dict(getattr(spec, "params", None) or {})
    delimiter = "," if str(path).lower().endswith(".csv") else "\t"
    if kind == MAP_PAGE_KIND:
        snapshot = normalize_map(params)
        if snapshot is None:
            raise _ExportFailure(EMPTY_RESULT, "二维结果页没有可导出的快照。")
        _write_map_grid(snapshot, path, delimiter=delimiter)
        return
    if kind == CURVES_PAGE_KIND:
        snapshot = normalize_curves(params)
        if snapshot is None:
            raise _ExportFailure(EMPTY_RESULT, "曲线组结果页没有可导出的快照。")
        x = np.asarray(snapshot["x"], dtype=np.float64)
        columns = [
            (item["label"], np.asarray(item["y_data"], dtype=np.float64))
            for item in snapshot["series"]
        ]
        x_key, _y_key = export_keys(snapshot)
        _write_columns(x, columns, path, delimiter=delimiter, first_header=x_key)
        return
    raise _ExportFailure(UNSUPPORTED_PAGE_KIND, f"页面类型 {kind} 没有冻结快照表格。")


def _write_figure(target, model, fmt, path, request) -> None:
    from bandscope.exporting.publication_models import (
        DEFAULT_STYLE_ID,
        OutputOptions,
        PublicationSnapshot,
        resolve_style,
    )
    from bandscope.exporting.publication_export import render_and_save

    if model.export_layout == LAYOUT_CURVES:
        # 通用曲线组用自己的出版渲染：每条曲线保留声明过的标签，
        # 不套比较页的「基准」前缀。
        _write_curve_group_figure(model, fmt, path, request)
        return
    try:
        payload = build_1d_publication_payload(model)
    except ValueError as exc:
        raise _ExportFailure(EMPTY_RESULT, str(exc)) from exc

    spec = target.spec
    snapshot = PublicationSnapshot(
        snapshot_id=uuid.uuid4().hex,
        source_page_id=str(spec.page_id),
        source_page_title=str(spec.title),
        page_kind=str(spec.page_kind),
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
        source_session_id=target.source_id,
    )
    snapshot.payload = payload
    options = request.output_options or OutputOptions()
    options = options.with_updates(fmt=fmt)
    style = resolve_style("1d", request.style_id or DEFAULT_STYLE_ID["1d"])
    try:
        render_and_save(
            snapshot,
            style,
            dict(request.overrides or {}),
            options,
            path,
            presentation=request.presentation,
        )
    except OSError as exc:
        raise _ExportFailure(IO_ERROR, str(exc) or "写文件失败。") from exc
    except Exception as exc:
        raise _ExportFailure(RENDER_FAILED, str(exc) or "出版图渲染失败。") from exc


def _write_curve_group_figure(model, fmt, path, request) -> None:
    from bandscope.exporting.plugin_result_figures import render_curve_group_figure
    from bandscope.exporting.publication_models import OutputOptions
    from bandscope.exporting.publication_renderers import save_figure

    payload = {
        "title": model.title,
        "xlabel": model.xlabel,
        "ylabel": model.ylabel,
        "x": model.curves[0].x_raw,
        "curves": [
            {"label": curve.label, "y": curve.y_raw} for curve in model.curves
        ],
    }
    options = (request.output_options or OutputOptions()).with_updates(fmt=fmt)
    try:
        figure = render_curve_group_figure(payload, options)
    except ValueError as exc:
        raise _ExportFailure(EMPTY_RESULT, str(exc) or "曲线组为空。") from exc
    except Exception as exc:
        raise _ExportFailure(RENDER_FAILED, str(exc) or "出版图渲染失败。") from exc
    try:
        save_figure(figure, path, options)
    except OSError as exc:
        raise _ExportFailure(IO_ERROR, str(exc) or "写文件失败。") from exc
    except Exception as exc:
        raise _ExportFailure(RENDER_FAILED, str(exc) or "写文件失败。") from exc
    finally:
        try:
            figure.clear()
        except Exception:
            pass


# ------------------------------------------------------------------ 二维结果
def export_map_result(host, request: Optional[MapExportRequest] = None):
    """对指定数据源与页面的二维结果页执行无弹窗导出。

    数据文件是首行 y 坐标、首列 x 坐标的网格；出版图带自己的坐标轴与色条
    （物理量及其单位）。只读登记时的快照，不依赖当前数据源。
    """
    request = request or MapExportRequest()
    target = None
    try:
        target = resolve_target(host, request)
        spec = target.spec
        page_kind = str(getattr(spec, "page_kind", "") or "")
        if page_kind != MAP_PAGE_KIND:
            raise _ExportFailure(
                UNSUPPORTED_PAGE_KIND, f"页面类型 {page_kind} 不是二维结果页。"
            )
        fmt = _resolve_format(request)
        path = str(request.output_path or "")
        if not path:
            raise _ExportFailure(IO_ERROR, "没有给出导出路径。")
        snapshot = normalize_map(dict(getattr(spec, "params", None) or {}))
        if snapshot is None:
            raise _ExportFailure(EMPTY_RESULT, "二维结果页没有可导出的快照。")
        if request.kind == "data":
            payload, _primary = map_data_payload(snapshot)
            if fmt in {"csv", "txt"}:
                _write_map_grid(snapshot, path, delimiter="," if fmt == "csv" else "\t")
            else:
                try:
                    tabular_export.save_dict_to_path(path, payload)
                except ValueError as exc:
                    raise _ExportFailure(UNSUPPORTED_FORMAT, str(exc)) from exc
        else:
            _write_map_figure(snapshot, fmt, path, request)
        return MapExportOutcome(
            ok=True,
            source_id=target.source_id,
            page_id=str(spec.page_id),
            page_kind=page_kind,
            kind=request.kind,
            fmt=fmt,
            output_path=path,
            value_label=str(snapshot["value_label"]),
            shape=(int(snapshot["point_count"][0]), int(snapshot["point_count"][1])),
        )
    except EdcOperationError as exc:
        return _map_failed(target, request, exc.code, exc.message)
    except _ExportFailure as exc:
        return _map_failed(target, request, exc.code, exc.message)
    except OSError as exc:
        return _map_failed(target, request, IO_ERROR, str(exc) or "写文件失败。")
    except Exception as exc:  # 兜底：永不弹窗，转成稳定错误码
        code = RENDER_FAILED if request.kind == "figure" else SOURCE_UNAVAILABLE
        return _map_failed(target, request, code, str(exc) or "导出失败。")


def _map_failed(target, request, code, message) -> MapExportOutcome:
    spec = getattr(target, "spec", None)
    return MapExportOutcome(
        ok=False,
        source_id=getattr(target, "source_id", None),
        page_id=str(spec.page_id) if spec is not None else None,
        page_kind=str(getattr(spec, "page_kind", "") or "") or None,
        kind=str(request.kind or "data"),
        fmt=request.fmt,
        output_path=request.output_path or None,
        error_code=code,
        error_message=str(message or ""),
    )


def _write_map_figure(snapshot, fmt, path, request) -> None:
    from bandscope.exporting.plugin_result_figures import render_map_figure
    from bandscope.exporting.publication_models import OutputOptions
    from bandscope.exporting.publication_renderers import save_figure

    options = (request.output_options or OutputOptions()).with_updates(fmt=fmt)
    try:
        figure = render_map_figure(map_publication_payload(snapshot), options)
    except ValueError as exc:
        raise _ExportFailure(EMPTY_RESULT, str(exc) or "二维结果为空。") from exc
    except Exception as exc:
        raise _ExportFailure(RENDER_FAILED, str(exc) or "出版图渲染失败。") from exc
    try:
        save_figure(figure, path, options)
    except OSError as exc:
        raise _ExportFailure(IO_ERROR, str(exc) or "写文件失败。") from exc
    except Exception as exc:
        raise _ExportFailure(RENDER_FAILED, str(exc) or "写文件失败。") from exc
    finally:
        try:
            figure.clear()
        except Exception:
            pass
