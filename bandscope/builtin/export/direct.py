# -*- coding: utf-8 -*-
"""无弹窗定向 1D/2D 导出承接：经 core.export 写出数据文件与出版图。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Tuple

from bandscope.contracts.services import CORE_EXPORT, CORE_WORKSPACE

DATA_FORMATS = ("mat", "npz", "csv", "txt")
FIGURE_FORMATS = ("png", "pdf", "svg")


@dataclass(frozen=True)
class Result1DExportRequest:
    source_id: Optional[str] = None
    page_id: Optional[str] = None
    output_path: str = ""
    kind: str = "data"
    fmt: Optional[str] = None


@dataclass(frozen=True)
class Result1DExportOutcome:
    ok: bool
    source_id: Optional[str] = None
    page_id: Optional[str] = None
    page_kind: Optional[str] = None
    kind: str = "data"
    fmt: Optional[str] = None
    output_path: Optional[str] = None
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


@dataclass(frozen=True)
class MapExportOutcome:
    ok: bool
    source_id: Optional[str] = None
    page_id: Optional[str] = None
    page_kind: Optional[str] = None
    kind: str = "data"
    fmt: Optional[str] = None
    output_path: Optional[str] = None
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
            "error_code": self.error_code,
            "error_message": self.error_message,
        }


def _resolve_target(ctx: Any, request: Any) -> Tuple[Any, Any, Optional[str]]:
    workspace = None
    try:
        workspace = ctx.get_service(CORE_WORKSPACE, required=False)
    except Exception:
        workspace = None
    if workspace is None:
        return None, None, "未找到工作区服务。"
    page = None
    page_id = getattr(request, "page_id", None)
    if page_id:
        page = workspace.get_page(str(page_id))
        if page is None:
            return workspace, None, f"页面不存在：{page_id}"
    else:
        try:
            page = workspace.active_page()
        except Exception:
            page = None
    if page is None:
        return workspace, None, "没有可导出的目标页面。"
    source_id = getattr(request, "source_id", None)
    if source_id and str(getattr(page, "source_id", "") or "") != str(source_id):
        return workspace, page, "目标页面不属于指定数据源。"
    return workspace, page, None


def _direct_export(ctx: Any, request: Any, outcome_cls: Any) -> Any:
    if ctx is None:
        return outcome_cls(False, error_code="input_unavailable", error_message="缺少插件上下文。")
    workspace, page, error = _resolve_target(ctx, request)
    if error is not None or page is None:
        return outcome_cls(
            False,
            source_id=getattr(request, "source_id", None),
            page_id=getattr(request, "page_id", None),
            kind=str(getattr(request, "kind", "data") or "data"),
            fmt=getattr(request, "fmt", None),
            output_path=getattr(request, "output_path", None) or None,
            error_code="page_not_found" if page is None and error and "不存在" in error else "input_unavailable",
            error_message=str(error or "没有可导出的目标页面。"),
        )
    kind_name = str(getattr(request, "kind", "data") or "data").strip().lower()
    path = str(getattr(request, "output_path", "") or "")
    if kind_name not in ("data", "figure"):
        return outcome_cls(
            False,
            source_id=getattr(page, "source_id", None),
            page_id=str(getattr(page, "page_id", "") or ""),
            page_kind=str(getattr(page, "page_kind", "") or ""),
            kind=kind_name,
            fmt=getattr(request, "fmt", None),
            output_path=path or None,
            error_code="unsupported_format",
            error_message=f"不支持的导出种类：{kind_name}",
        )
    requested_fmt = str(getattr(request, "fmt", None) or "").strip().lower().lstrip(".")
    if not requested_fmt:
        extension = os.path.splitext(path)[1].lstrip(".").lower()
        requested_fmt = extension or ("png" if kind_name == "figure" else "csv")
    fmt = requested_fmt
    allowed = FIGURE_FORMATS if kind_name == "figure" else DATA_FORMATS
    if fmt not in allowed:
        return outcome_cls(
            False,
            source_id=getattr(page, "source_id", None),
            page_id=str(getattr(page, "page_id", "") or ""),
            page_kind=str(getattr(page, "page_kind", "") or ""),
            kind=kind_name,
            fmt=fmt,
            output_path=path or None,
            error_code="unsupported_format",
            error_message=f"{kind_name} 导出不支持 {fmt or '未知'} 格式。",
        )
    if not path:
        return outcome_cls(
            False,
            source_id=getattr(page, "source_id", None),
            page_id=str(getattr(page, "page_id", "") or ""),
            page_kind=str(getattr(page, "page_kind", "") or ""),
            kind=kind_name,
            fmt=fmt,
            error_code="invalid_params",
            error_message="没有给出导出路径。",
        )
    service = None
    try:
        service = ctx.get_service(CORE_EXPORT, required=False)
    except Exception:
        service = None
    if service is None:
        return outcome_cls(
            False,
            source_id=getattr(page, "source_id", None),
            page_id=str(getattr(page, "page_id", "") or ""),
            page_kind=str(getattr(page, "page_kind", "") or ""),
            kind=kind_name,
            fmt=fmt,
            output_path=path,
            error_code="input_unavailable",
            error_message="导出服务不可用。",
        )
    # 与 list_formats 一致：页型未声明该格式时必须显式 unsupported_format，
    # 不得绕过页型提供者另起渲染通道。
    try:
        declared = tuple(str(item) for item in (service.list_formats(str(page.page_id)) or ()))
    except Exception:
        declared = ()
    if fmt not in declared:
        return outcome_cls(
            False,
            source_id=getattr(page, "source_id", None),
            page_id=str(getattr(page, "page_id", "") or ""),
            page_kind=str(getattr(page, "page_kind", "") or ""),
            kind=kind_name,
            fmt=fmt,
            output_path=path,
            error_code="unsupported_format",
            error_message=f"页面类型 {getattr(page, 'page_kind', '')} 未声明导出格式：{fmt!r}",
        )
    try:
        receipt = service.export_page(str(page.page_id), fmt, path)
    except Exception as exc:
        return outcome_cls(
            False,
            source_id=getattr(page, "source_id", None),
            page_id=str(getattr(page, "page_id", "") or ""),
            page_kind=str(getattr(page, "page_kind", "") or ""),
            kind=kind_name,
            fmt=fmt,
            output_path=path,
            error_code="export_failed",
            error_message=str(exc),
        )
    ok = bool(getattr(receipt, "ok", False))
    return outcome_cls(
        ok=ok,
        source_id=getattr(page, "source_id", None),
        page_id=str(getattr(page, "page_id", "") or ""),
        page_kind=str(getattr(page, "page_kind", "") or ""),
        kind=kind_name,
        fmt=fmt,
        output_path=path if ok else None,
        error_code=None if ok else str(getattr(receipt, "code", "") or "export_failed"),
        error_message="" if ok else str(getattr(receipt, "message", "") or "导出失败。"),
    )


def export_1d_result(ctx: Any, request: Optional[Result1DExportRequest] = None) -> Result1DExportOutcome:
    return _direct_export(ctx, request or Result1DExportRequest(), Result1DExportOutcome)


def export_map_result(ctx: Any, request: Optional[MapExportRequest] = None) -> MapExportOutcome:
    return _direct_export(ctx, request or MapExportRequest(), MapExportOutcome)


__all__ = [
    "DATA_FORMATS",
    "FIGURE_FORMATS",
    "MapExportOutcome",
    "MapExportRequest",
    "Result1DExportOutcome",
    "Result1DExportRequest",
    "export_1d_result",
    "export_map_result",
]
