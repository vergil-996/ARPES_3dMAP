# -*- coding: utf-8 -*-
"""内置导出器（ext.exporters 贡献项）：表格、出版图、定标体与 Blender 工程。

所有导出器只依赖冻结契约与共享纯导出库，不导入 bandscope.app.* 或旧编排模块。
"""
from __future__ import annotations

import datetime
from contextlib import contextmanager
import json
import os
import tempfile
import uuid
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.contracts.data import DataKind, DataSnapshot
from bandscope.contracts.errors import BandScopeError, ContractError, ErrorCode
from bandscope.contracts.persistence import ExportReceipt
from bandscope.exporting.file_commit import publish_file


def _code(value: Any) -> str:
    return value.value if isinstance(value, ErrorCode) else str(value)


def _receipt_ok(target: str, format_id: str, message: str = "导出完成。") -> ExportReceipt:
    size = 0
    try:
        size = os.path.getsize(target)
    except OSError:
        size = 0
    return ExportReceipt(
        ok=True,
        code=ErrorCode.OK.value,
        message=message,
        path=str(target),
        format_id=str(format_id),
        bytes_written=int(size),
    )


def _receipt_fail(code: Any, message: str, format_id: str = "", path: Optional[str] = None) -> ExportReceipt:
    return ExportReceipt(
        ok=False,
        code=_code(code),
        message=str(message),
        path=str(path) if path is not None else None,
        format_id=str(format_id),
    )


def _ensure_target_allowed(target_path: str, overwrite: bool, format_id: str) -> Optional[ExportReceipt]:
    target = str(target_path or "")
    if not target.strip():
        return _receipt_fail(ErrorCode.INVALID_PARAMS, "没有给出导出路径。", format_id)
    if os.path.exists(target) and not overwrite:
        return _receipt_fail(ErrorCode.FILE_EXISTS, f"目标文件已存在：{target}", format_id, target)
    return None


def _axis_key(axis: Any, fallback: str) -> str:
    role = str(getattr(axis, "role", "") or "")
    label = str(getattr(axis, "label", "") or "")
    known = {"X": "kx", "Y": "ky", "E": "E", "K": "k", "T": "time"}
    if role in known:
        return known[role]
    if label and label.isascii() and label not in ("", "."):
        cleaned = label.replace(" ", "_").replace("-", "_")
        if cleaned and cleaned[0].isalpha() and all(ch.isalnum() or ch == "_" for ch in cleaned):
            return cleaned
    return role or fallback


def snapshot_to_export_dict(data: Any, *, allow_3d: bool = True) -> Tuple[Dict[str, Any], str]:
    """把只读 DataSnapshot 转成表格/数值导出字典，返回 (字典, 主坐标键)。"""
    if not isinstance(data, DataSnapshot):
        raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "导出器需要只读 DataSnapshot。")
    array = np.asarray(data.array)
    axes = tuple(getattr(data, "axes", ()) or ())
    if array.ndim == 1:
        x_axis = axes[0] if axes else None
        x_values = np.asarray(x_axis.values, dtype=np.float64) if x_axis is not None else np.arange(array.size, dtype=np.float64)
        if x_values.size != array.size:
            raise ContractError(ErrorCode.OUTPUT_VALIDATION_FAILED, "曲线横坐标长度与数值不一致。")
        x_key = _axis_key(x_axis, "x")
        return {"intensity": np.asarray(array), x_key: x_values}, x_key
    if array.ndim == 2:
        x_axis = axes[0] if len(axes) >= 1 else None
        y_axis = axes[1] if len(axes) >= 2 else None
        order = tuple(data.metadata.get("array_axis_order", (1, 0)))
        if order not in ((0, 1), (1, 0)):
            raise ContractError(ErrorCode.OUTPUT_VALIDATION_FAILED, "二维快照维序无效。")
        nx = int(array.shape[order[0]])
        ny = int(array.shape[order[1]])
        x_values = np.asarray(x_axis.values, dtype=np.float64) if x_axis is not None else np.arange(nx, dtype=np.float64)
        y_values = np.asarray(y_axis.values, dtype=np.float64) if y_axis is not None else np.arange(ny, dtype=np.float64)
        if x_values.size != nx or y_values.size != ny:
            raise ContractError(ErrorCode.OUTPUT_VALIDATION_FAILED, "二维坐标长度与数值不一致。")
        x_key = _axis_key(x_axis, "x")
        y_key = _axis_key(y_axis, "y")
        if y_key == x_key:
            y_key = "y"
        return {"intensity": array, x_key: x_values, y_key: y_values, "array_axis_order": order}, x_key
    if array.ndim in (3, 4) and allow_3d:
        result: Dict[str, Any] = {"intensity": np.asarray(array)}
        for index, fallback in enumerate(("X", "Y", "E")):
            axis = axes[index] if len(axes) > index else None
            key = _axis_key(axis, fallback)
            values = np.asarray(axis.values, dtype=np.float64) if axis is not None else np.arange(array.shape[index], dtype=np.float64)
            if values.size != array.shape[index]:
                raise ContractError(ErrorCode.OUTPUT_VALIDATION_FAILED, "体数据坐标长度与数值不一致。")
            result[key] = values
        if array.ndim == 4:
            scan = data.scan
            if scan is None or np.shape(scan.values) != (array.shape[3],):
                raise ContractError(ErrorCode.OUTPUT_VALIDATION_FAILED, "四维数据缺少有效的扫描坐标。")
            scan_key = "time" if scan.scan_type == "time" else "scan_coordinates"
            result.update({scan_key: scan.values, "scan_type": scan.scan_type,
                           "scan_name": scan.label, "scan_unit": scan.unit})
        return result, _axis_key(axes[0] if axes else None, "X")
    raise ContractError(ErrorCode.UNSUPPORTED_FORMAT, "该快照维度不支持表格导出。")


@contextmanager
def _output_file(page: Any, target_path: str, fmt: str, format_id: str, overwrite: bool):
    """Keep writers that choose their codec by suffix away from the final name."""
    target = os.path.abspath(str(target_path))
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".bandscope-export-", suffix="." + fmt.lower(), dir=directory)
    os.close(fd)
    try:
        yield temporary
        publish_file(temporary, target, overwrite=overwrite,
                     page_id=getattr(page, "page_id", ""), format_id=format_id)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


class TabularExporter:
    """表格与数值格式导出器：csv / txt / mat / npz。"""

    exporter_id = "builtin.export.tabular"
    display_name = "表格导出"
    supported_formats: Tuple[str, ...] = (
        "csv", "txt", "mat", "npz",
        "table_csv", "table_txt", "table_mat", "table_npz",
    )

    def export(self, page: Any, format_id: str, data: Any, target_path: str, *, overwrite: bool = False) -> ExportReceipt:
        fmt = str(format_id or "").strip().lower()
        if fmt.startswith("table_"):
            fmt = fmt[len("table_"):]
        if fmt not in ("csv", "txt", "mat", "npz"):
            return _receipt_fail(ErrorCode.UNSUPPORTED_FORMAT, f"表格导出器不支持格式：{format_id!r}", format_id)
        blocked = _ensure_target_allowed(target_path, overwrite, format_id)
        if blocked is not None:
            return blocked
        try:
            export_data, primary_key = snapshot_to_export_dict(data, allow_3d=(fmt in ("mat", "npz")))
            if fmt in ("mat", "npz"):
                export_data.update(
                    source_id=data.source_id or "", page_id=data.page_id or "",
                    data_generation=data.data_generation,
                    axis_units=[axis.unit for axis in data.axes],
                    axis_labels=[axis.label for axis in data.axes],
                    applied_transforms=np.asarray(data.metadata.get("applied_transforms", ()), dtype=str),
                )
                if data.mask is not None:
                    export_data["mask"] = data.mask
            if fmt in ("csv", "txt") and np.asarray(data.array).ndim > 2:
                return _receipt_fail(ErrorCode.UNSUPPORTED_FORMAT, "三维体不支持 csv/txt 表格导出。", format_id, target_path)
        except BandScopeError as exc:
            return _receipt_fail(exc.code, exc.message, format_id, target_path)
        except Exception as exc:
            return _receipt_fail(ErrorCode.OUTPUT_VALIDATION_FAILED, f"整理表格数据失败：{exc}", format_id, target_path)
        from bandscope.exporting import tabular_export

        try:
            with _output_file(page, target_path, fmt, format_id, overwrite) as write_target:
                tabular_export.save_dict_to_path(write_target, export_data, primary_x_key=primary_key)
        except FileExistsError:
            return _receipt_fail(ErrorCode.FILE_EXISTS, "文件已存在，未覆盖。", format_id, target_path)
        except Exception as exc:
            return _receipt_fail(ErrorCode.OUTPUT_VALIDATION_FAILED, f"写表格文件失败：{exc}", format_id, target_path)
        return _receipt_ok(str(target_path), format_id)


def _axis_label_text(axis: Any, fallback: str = "") -> str:
    if axis is None:
        return fallback
    label = str(getattr(axis, "label", "") or "")
    unit = str(getattr(axis, "unit", "") or "")
    if label and unit:
        return f"{label} ({unit})"
    return label or unit or fallback


class PublicationExporter:
    """出版图导出器：png / pdf / svg。"""

    exporter_id = "builtin.export.publication"
    display_name = "出版图导出"
    supported_formats: Tuple[str, ...] = ("png", "pdf", "svg")

    def __init__(self, ctx: Any = None) -> None:
        self._ctx = ctx

    def export(self, page: Any, format_id: str, data: Any, target_path: str, *, overwrite: bool = False) -> ExportReceipt:
        fmt = str(format_id or "").strip().lower()
        if fmt not in self.supported_formats:
            return _receipt_fail(ErrorCode.UNSUPPORTED_FORMAT, f"出版图导出器不支持格式：{format_id!r}", format_id)
        blocked = _ensure_target_allowed(target_path, overwrite, format_id)
        if blocked is not None:
            return blocked
        if not isinstance(data, DataSnapshot):
            return _receipt_fail(ErrorCode.INPUT_UNAVAILABLE, "出版图导出需要只读 DataSnapshot。", format_id, target_path)
        kind = getattr(data, "kind", None)
        try:
            if kind is DataKind.CURVE_1D:
                snapshot = self._snapshot_1d(page, data)
            elif kind is DataKind.MAP_2D:
                snapshot = self._snapshot_2d(page, data)
            else:
                return _receipt_fail(ErrorCode.UNSUPPORTED_FORMAT, "出版图暂只支持 1D / 2D 页面数据。", format_id, target_path)
            from bandscope.exporting.publication_models import (
                DEFAULT_STYLE_ID,
                OutputOptions,
                resolve_style,
            )
            from bandscope.exporting.publication_renderers import render_snapshot, save_figure
            from bandscope.exporting.publication_text import resolve_language, restored_publication

            restored = restored_publication(self._ctx, snapshot.source_page_id)
            options = OutputOptions(fmt=fmt, dpi=200, language=resolve_language(restored=restored))
            style = resolve_style(snapshot.view_family, DEFAULT_STYLE_ID[snapshot.view_family])
            figure = render_snapshot(snapshot, style, {}, options, dpi=options.dpi)
            try:
                with _output_file(page, target_path, fmt, format_id, overwrite) as write_target:
                    save_figure(figure, write_target, options)
            finally:
                try:
                    figure.clear()
                except Exception:
                    pass
        except BandScopeError as exc:
            return _receipt_fail(exc.code, exc.message, format_id, target_path)
        except FileExistsError:
            return _receipt_fail(ErrorCode.FILE_EXISTS, "文件已存在，未覆盖。", format_id, target_path)
        except Exception as exc:
            return _receipt_fail(ErrorCode.OUTPUT_VALIDATION_FAILED, f"出版图渲染失败：{exc}", format_id, target_path)
        return _receipt_ok(str(target_path), format_id)

    @staticmethod
    def _base_snapshot(page: Any, data: Any, view: str, family: str) -> Any:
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
            levels_params=(10.0, 50.0, 90.0),
            locked_range=None,
            coords={},
            coord_sources={},
            coord_units={},
            source_desc="",
            source_session_id=str(getattr(data, "source_id", "") or "") or None,
        )

    def _snapshot_1d(self, page: Any, data: Any) -> Any:
        snapshot = self._base_snapshot(page, data, "1d", "1d")
        array = np.asarray(data.array, dtype=np.float64)
        axes = tuple(getattr(data, "axes", ()) or ())
        x_axis = axes[0] if axes else None
        y_axis = axes[1] if len(axes) > 1 else None
        x_values = np.asarray(x_axis.values, dtype=np.float64) if x_axis is not None else np.arange(array.size, dtype=np.float64)
        if x_values.size != array.size:
            x_values = np.arange(array.size, dtype=np.float64)
        title = str(getattr(page, "title", "") or "")
        snapshot.payload = {
            "curve": {"x": x_values, "y": array, "label": title},
            "title": title,
            "xlabel": _axis_label_text(x_axis, ""),
            "ylabel": _axis_label_text(y_axis, "Intensity (a.u.)") or "Intensity (a.u.)",
            "automatic_labels": ("ylabel",) if y_axis is None else (),
        }
        return snapshot

    def _snapshot_2d(self, page: Any, data: Any) -> Any:
        from bandscope.contracts.services import CORE_DATA
        from .publication_state import publication_snapshot_from_data

        data_service = self._ctx.get_service(CORE_DATA, required=False) if self._ctx is not None else None
        return publication_snapshot_from_data(page, data, data_service=data_service, ctx=self._ctx)


class CalibratedSourceExporter:
    """定标后数据体导出器：calibrated_npz / calibrated_mat。"""

    exporter_id = "builtin.export.calibrated"
    display_name = "定标数据体导出"
    supported_formats: Tuple[str, ...] = ("calibrated_npz", "calibrated_mat")

    def export(self, page: Any, format_id: str, data: Any, target_path: str, *, overwrite: bool = False) -> ExportReceipt:
        fmt = str(format_id or "").strip().lower()
        if fmt not in self.supported_formats:
            return _receipt_fail(ErrorCode.UNSUPPORTED_FORMAT, f"定标导出器不支持格式：{format_id!r}", format_id)
        blocked = _ensure_target_allowed(target_path, overwrite, format_id)
        if blocked is not None:
            return blocked
        if not isinstance(data, DataSnapshot):
            return _receipt_fail(ErrorCode.INPUT_UNAVAILABLE, "定标导出需要只读 DataSnapshot。", format_id, target_path)
        try:
            export_data, _primary = snapshot_to_export_dict(data, allow_3d=True)
            export_data["sample"] = export_data.pop("intensity")
            axes = tuple(getattr(data, "axes", ()) or ())
            for index, fallback in enumerate(("X", "Y", "E")):
                axis = axes[index] if len(axes) > index else None
                if axis is None:
                    continue
                key = _axis_key(axis, fallback)
                export_data[key] = np.asarray(axis.values, dtype=np.float64)
                export_data.setdefault(key + "_label", np.asarray([str(getattr(axis, "label", "") or "")]))
                export_data.setdefault(key + "_unit", np.asarray([str(getattr(axis, "unit", "") or "")]))
            target_fmt = "npz" if fmt.endswith("npz") else "mat"
            from bandscope.exporting import tabular_export
            with _output_file(page, target_path, target_fmt, format_id, overwrite) as write_target:
                tabular_export.save_dict_to_path(write_target, export_data)
        except FileExistsError:
            return _receipt_fail(ErrorCode.FILE_EXISTS, "文件已存在，未覆盖。", format_id, target_path)
        except BandScopeError as exc:
            return _receipt_fail(exc.code, exc.message, format_id, target_path)
        except Exception as exc:
            return _receipt_fail(ErrorCode.OUTPUT_VALIDATION_FAILED, f"定标数据体导出失败：{exc}", format_id, target_path)
        return _receipt_ok(str(target_path), format_id)


class BlenderProjectExporter:
    """Blender 工程导出器：调用旧 BlenderProjectExportJob 生成真实 .blend 工程。"""

    exporter_id = "builtin.export.blender_project"
    display_name = "Blender 工程导出"
    supported_formats: Tuple[str, ...] = ("blender_project",)

    def __init__(self, ctx: Any = None) -> None:
        self._ctx = ctx

    def export(self, page: Any, format_id: str, data: Any, target_path: str, *, overwrite: bool = False) -> ExportReceipt:
        fmt = str(format_id or "").strip().lower()
        if fmt != "blender_project":
            return _receipt_fail(ErrorCode.UNSUPPORTED_FORMAT, f"Blender 工程导出器不支持格式：{format_id!r}", format_id)
        blocked = _ensure_target_allowed(target_path, overwrite, format_id)
        if blocked is not None:
            return blocked
        if not str(target_path).lower().endswith(".blend"):
            return _receipt_fail(
                ErrorCode.INVALID_PARAMS,
                "Blender 工程输出文件必须使用 .blend 扩展名。",
                format_id,
                target_path,
            )
        from . import blender as blender_support
        try:
            snapshot = blender_support.publication_snapshot_from_data(
                page,
                data,
                source_session_id=str(getattr(data, "source_id", "") or "") or None,
                ctx=self._ctx,
            )
            result = blender_support.export_blender_project_from_snapshots(
                self._ctx,
                [snapshot],
                target_path=str(target_path),
                overwrite=bool(overwrite),
            )
        except BandScopeError as exc:
            return _receipt_fail(exc.code, exc.message, format_id, target_path)
        except Exception as exc:
            code = blender_support.error_code_for(exc)
            return _receipt_fail(code, str(exc), format_id, target_path)
        blend_path = str(result.blend_path)
        size = 0
        try:
            size = os.path.getsize(blend_path)
        except OSError:
            size = 0
        return ExportReceipt(
            ok=True,
            code=ErrorCode.OK.value,
            message=f"Blender 工程已导出：{blend_path}",
            path=blend_path,
            format_id="blender_project",
            bytes_written=int(size),
        )


__all__ = [
    "BlenderProjectExporter",
    "CalibratedSourceExporter",
    "PublicationExporter",
    "TabularExporter",
    "snapshot_to_export_dict",
]
