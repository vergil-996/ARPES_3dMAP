# -*- coding: utf-8 -*-
"""core.export 的随附默认实现：按页型声明格式分派导出器，零静默降级。"""
from __future__ import annotations

import os
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.persistence import ExportPayload, ExportReceipt, ExporterProvider
from bandscope.contracts.services import (
    CORE_DATA,
    CORE_WORKSPACE,
    EXT_EXPORTERS,
    EXT_PAGE_TYPES,
)

PLUGIN_ID = "builtin.export"

#: 出版图格式必须由页型提供者通过 export_payload 产出，禁止绕过提供者回退通用渲染通道。
_FIGURE_FORMATS = frozenset({"png", "pdf", "svg"})


class ExportService:
    """IExportService 的随附实现（builtin.export 注册为 core.export）。"""

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx
        self._plugin_id = str(getattr(ctx, "plugin_id", "") or PLUGIN_ID)
        self._disposed = False

    # ------------------------------------------------------------------ 基础
    def _log_warning(self, message: str) -> None:
        logger = getattr(self._ctx, "logger", None)
        if logger is not None:
            try:
                logger.warning(message)
            except Exception:
                pass

    def _get_service(self, service_id: str) -> Any:
        if self._disposed:
            return None
        try:
            return self._ctx.get_service(service_id, required=False)
        except Exception:
            return None

    def _workspace(self) -> Any:
        return self._get_service(CORE_WORKSPACE)

    def _fail(self, code: Any, message: str, *, format_id: str = "",
              path: Optional[str] = None) -> ExportReceipt:
        text = code.value if isinstance(code, ErrorCode) else str(code)
        return ExportReceipt(
            ok=False,
            code=text,
            message=str(message),
            path=str(path) if path is not None else None,
            format_id=str(format_id),
            bytes_written=0,
        )

    def _provider_for(self, page_kind: str) -> Any:
        if self._disposed:
            return None
        try:
            contributions = tuple(self._ctx.contributions(EXT_PAGE_TYPES) or ())
        except Exception:
            return None
        for provider in contributions:
            if getattr(provider, "page_kind", None) != page_kind:
                continue
            # 返回该页型首个注册的贡献项（可能是占位页型）；导出分派在
            # _page_and_provider 中会先经 _real_provider_for 选择真实提供者，
            # 本方法主要在没有真实提供者时识别占位页型并拒绝导出。
            return provider
        return None

    def _real_provider_for(self, page_kind: str) -> Any:
        if self._disposed:
            return None
        try:
            contributions = tuple(self._ctx.contributions(EXT_PAGE_TYPES) or ())
        except Exception:
            return None
        for provider in contributions:
            if getattr(provider, "page_kind", None) != page_kind:
                continue
            if bool(getattr(provider, "is_missing_plugin_placeholder", False)):
                continue
            return provider
        return None

    def _exporters(self) -> Tuple[Any, ...]:
        if self._disposed:
            return ()
        try:
            return tuple(self._ctx.contributions(EXT_EXPORTERS) or ())
        except Exception:
            return ()

    def _find_exporter(self, format_id: str) -> Any:
        for exporter in self._exporters():
            formats = tuple(getattr(exporter, "supported_formats", ()) or ())
            if format_id in formats:
                return exporter
        return None

    def _page_and_provider(self, page_id: str) -> Tuple[Any, Any, Optional[ExportReceipt]]:
        workspace = self._workspace()
        if workspace is None:
            return None, None, self._fail(ErrorCode.INPUT_UNAVAILABLE, "工作区服务不可用。")
        try:
            page = workspace.get_page(str(page_id))
        except Exception as exc:
            return None, None, self._fail(ErrorCode.PAGE_NOT_FOUND, f"读取页面失败：{exc}")
        if page is None:
            return None, None, self._fail(ErrorCode.PAGE_NOT_FOUND, f"页面不存在：{page_id}")
        page_kind = str(getattr(page, "page_kind", "") or "")
        provider = self._real_provider_for(page_kind)
        if provider is not None:
            return page, provider, None
        placeholder = self._provider_for(page_kind)
        if placeholder is not None and bool(getattr(placeholder, "is_missing_plugin_placeholder", False)):
            return page, placeholder, self._fail(
                ErrorCode.PLUGIN_PROVIDER_MISSING,
                f"页面类型 {page_kind} 的提供者插件缺失，已拒绝导出（不静默退化）。",
            )
        return page, None, self._fail(
            ErrorCode.PLUGIN_PROVIDER_MISSING,
            f"页面类型 {page_kind} 未在 ext.page_types 注册，无法导出。",
        )

    # ------------------------------------------------------------------ 契约方法
    def list_formats(self, page_id: str) -> Sequence[str]:
        if self._disposed:
            return ()
        page, provider, failure = self._page_and_provider(page_id)
        if failure is not None or provider is None or page is None:
            return ()
        formats = []
        for item in tuple(getattr(provider, "export_formats", ()) or ()):
            text = str(item or "").strip()
            if text:
                formats.append(text)
        return tuple(formats)

    def capture_page_snapshot(self, page_id: str) -> DataSnapshot:
        """抓取指定页面的只读 DataSnapshot（供插件内 Blender 编排等复用）。"""
        if self._disposed:
            raise BandScopeError(ErrorCode.STALE_INSTANCE, "导出服务已停用（stale_instance）。")
        page, provider, failure = self._page_and_provider(page_id)
        if failure is not None:
            try:
                code = ErrorCode(failure.code)
            except ValueError:
                code = ErrorCode.INPUT_UNAVAILABLE
            raise BandScopeError(code, failure.message)
        assert page is not None and provider is not None
        return self._snapshot_for_page(page, provider, self._get_service(CORE_DATA))

    def _snapshot_for_page(self, page: Any, provider: Any, data_service: Any) -> DataSnapshot:
        compute = getattr(provider, "compute_render_model", None)
        model = None
        cancel = None
        if callable(compute):
            model = compute(page, data_service, cancel)
        if isinstance(model, DataSnapshot):
            return model
        # 兼容返回 Curve / Map2D / 通用带 array+axes 的对象
        if model is not None:
            array = getattr(model, "array", None)
            axes = tuple(getattr(model, "axes", ()) or ())
            if array is not None:
                if not axes:
                    axes = tuple(getattr(model, "axes", ()) or ())
                if len(axes) >= 2:
                    xs = getattr(axes[0], "values", None)
                    ys = getattr(axes[1], "values", None)
                    if xs is not None and ys is not None:
                        return DataSnapshot(
                            scope=getattr(model, "scope", DataScope.DISPLAYED_CURRENT),
                            kind=getattr(model, "kind", None) or _snapshot_kind_for_array(array),
                            source_id=str(getattr(model, "source_id", "") or ""),
                            array=np.asarray(array),
                            axes=tuple(axes[:3]),
                            data_generation=int(getattr(model, "data_generation", 0) or 0),
                            page_id=str(getattr(page, "page_id", "") or ""),
                        )
        # 返回对象为 Curve / Map2D 契约类型
        try:
            from bandscope.contracts.data import AxisSpec, Curve, Map2D
        except Exception:
            Curve = Map2D = None
        if Curve is not None and isinstance(model, Curve):
            y = np.asarray(model.y)
            x = np.asarray(model.x)
            x_axis = AxisSpec(
                role="X", label=str(model.x_label or "x"), unit=str(model.x_unit or ""),
                values=x, is_monotonic=bool(x.size < 2 or np.all(np.diff(x) > 0) or np.all(np.diff(x) < 0)),
                is_uniform=False,
            )
            y_axis = AxisSpec(
                role="Y", label=str(model.y_label or "intensity"), unit=str(model.y_unit or ""),
                values=np.arange(y.size, dtype=np.float64), is_monotonic=True, is_uniform=True,
            )
            return DataSnapshot(
                scope=DataScope.DISPLAYED_CURRENT,
                kind=DataKind.CURVE_1D,
                source_id=str(getattr(page, "source_id", "") or ""),
                array=y,
                axes=(x_axis, y_axis),
                data_generation=0,
                page_id=str(getattr(page, "page_id", "") or ""),
            )
        if Map2D is not None and isinstance(model, Map2D):
            return DataSnapshot(
                scope=DataScope.DISPLAYED_CURRENT,
                kind=DataKind.MAP_2D,
                source_id=str(getattr(page, "source_id", "") or ""),
                array=np.asarray(model.array),
                axes=(model.x, model.y),
                data_generation=0,
                page_id=str(getattr(page, "page_id", "") or ""),
            )
        if data_service is not None:
            try:
                return data_service.capture_view_data(
                    page_id=str(getattr(page, "page_id", "") or ""),
                    scope="displayed_current",
                )
            except Exception as exc:
                self._log_warning(f"抓取页面导出快照失败：{exc}")
        raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "无法取得页面导出数据。")

    def _write_payload(self, payload: Any, target_path: str, format_id: str, overwrite: bool) -> ExportReceipt:
        data = getattr(payload, "data", None)
        text = getattr(payload, "text", None)
        if isinstance(payload, Mapping):
            data = payload.get("data")
            text = payload.get("text")
            if not format_id:
                format_id = str(payload.get("format_id") or "")
        if data is None and text is not None:
            data = str(text).encode("utf-8")
        if data is not None and not isinstance(data, (bytes, bytearray)):
            return self._fail(ErrorCode.OUTPUT_VALIDATION_FAILED, "导出载荷 data 必须是字节。", format_id=format_id, path=target_path)
        if data is None:
            return self._fail(ErrorCode.OUTPUT_VALIDATION_FAILED, "导出载荷既没有 data 也没有 text。", format_id=format_id, path=target_path)
        payload_bytes = bytes(data)
        target = str(target_path or "")
        if not target.strip():
            return self._fail(ErrorCode.INVALID_PARAMS, "没有给出导出路径。", format_id=format_id)
        if os.path.exists(target) and not overwrite:
            return self._fail(ErrorCode.FILE_EXISTS, f"目标文件已存在：{target}", format_id=format_id, path=target)
        import tempfile
        absolute = os.path.abspath(target)
        directory = os.path.dirname(absolute) or "."
        try:
            os.makedirs(directory, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".bandscope-export-", dir=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(payload_bytes)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, absolute)
            except BaseException:
                try:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
                except OSError:
                    pass
                raise
        except OSError as exc:
            return self._fail(ErrorCode.OUTPUT_VALIDATION_FAILED, f"写导出文件失败：{exc}", format_id=format_id, path=target)
        return ExportReceipt(
            ok=True,
            code=ErrorCode.OK.value,
            message="导出完成。",
            path=absolute,
            format_id=format_id,
            bytes_written=len(payload_bytes),
        )

    def export_page(
        self,
        page_id: str,
        format_id: str,
        target_path: str,
        *,
        overwrite: bool = False,
    ) -> ExportReceipt:
        if self._disposed:
            return self._fail(ErrorCode.STALE_INSTANCE, "导出服务已停用（stale_instance）。", format_id=format_id)
        fmt = str(format_id or "").strip()
        page, provider, failure = self._page_and_provider(page_id)
        if failure is not None:
            return ExportReceipt(
                ok=False,
                code=failure.code,
                message=failure.message,
                path=str(target_path) if target_path else None,
                format_id=fmt,
                bytes_written=0,
            )
        assert page is not None and provider is not None
        supported = tuple(str(item) for item in (getattr(provider, "export_formats", ()) or ()))
        if fmt not in supported:
            return self._fail(
                ErrorCode.UNSUPPORTED_FORMAT,
                f"页面类型 {page.page_kind} 未声明导出格式：{fmt!r}",
                format_id=fmt,
                path=str(target_path) if target_path else None,
            )
        target = str(target_path or "")
        if not target.strip():
            return self._fail(ErrorCode.INVALID_PARAMS, "没有给出导出路径。", format_id=fmt)
        if os.path.exists(target) and not overwrite:
            return self._fail(ErrorCode.FILE_EXISTS, f"目标文件已存在：{target}", format_id=fmt, path=target)
        data_service = self._get_service(CORE_DATA)
        publication_format = fmt in _FIGURE_FORMATS
        # 1) 页型提供者自己的 export_payload 优先（可产出专用载荷）
        payload_method = getattr(provider, "export_payload", None)
        if publication_format and not callable(payload_method):
            return self._fail(
                ErrorCode.OUTPUT_VALIDATION_FAILED,
                f"页面类型 {page.page_kind} 声明了出版图格式 {fmt!r} 但未实现 export_payload（不得绕过页型提供者）。",
                format_id=fmt,
                path=target,
            )
        if callable(payload_method):
            try:
                payload = payload_method(page, fmt, data_service)
            except NotImplementedError as exc:
                if publication_format:
                    return self._fail(
                        ErrorCode.OUTPUT_VALIDATION_FAILED,
                        f"页面类型 {page.page_kind} 声明了出版图格式 {fmt!r} 但未实现 export_payload（不得绕过页型提供者）：{exc}",
                        format_id=fmt,
                        path=target,
                    )
                # 非出版图格式：页型明确表示不实现专用载荷时，才允许回退通用导出器
                # （既有 ext.exporters 扩展点）；其余异常一律显式报错。
                payload = None
            except BandScopeError as exc:
                return self._fail(exc.code, exc.message, format_id=fmt, path=target)
            except Exception as exc:
                return self._fail(
                    ErrorCode.OUTPUT_VALIDATION_FAILED,
                    f"页型导出载荷生成失败：{exc}",
                    format_id=fmt,
                    path=target,
                )
            else:
                if isinstance(payload, ExportPayload) or (
                    isinstance(payload, Mapping) and ("data" in payload or "text" in payload)
                ):
                    return self._write_payload(payload, target, fmt, overwrite)
                if payload is not None or publication_format:
                    return self._fail(
                        ErrorCode.OUTPUT_VALIDATION_FAILED,
                        "页型 export_payload 返回了无效载荷。",
                        format_id=fmt,
                        path=target,
                    )
        # 2) 非出版图格式可回退到已贡献的通用导出器（ext.exporters）
        exporter = self._find_exporter(fmt)
        if exporter is None:
            return self._fail(
                ErrorCode.UNSUPPORTED_FORMAT,
                f"没有可处理格式 {fmt!r} 的导出器。",
                format_id=fmt,
                path=target,
            )
        try:
            snapshot = self._snapshot_for_page(page, provider, data_service)
        except BandScopeError as exc:
            return self._fail(exc.code, exc.message, format_id=fmt, path=target)
        except Exception as exc:
            return self._fail(ErrorCode.INPUT_UNAVAILABLE, f"构建导出快照失败：{exc}", format_id=fmt, path=target)
        try:
            receipt = exporter.export(page, fmt, snapshot, target, overwrite=overwrite)
        except BandScopeError as exc:
            return self._fail(exc.code, exc.message, format_id=fmt, path=target)
        except Exception as exc:
            return self._fail(ErrorCode.OUTPUT_VALIDATION_FAILED, f"导出失败：{exc}", format_id=fmt, path=target)
        if isinstance(receipt, ExportReceipt):
            return receipt
        if isinstance(receipt, Mapping):
            return ExportReceipt(
                ok=bool(receipt.get("ok", False)),
                code=str(receipt.get("code", "") or (ErrorCode.OK.value if receipt.get("ok") else ErrorCode.OUTPUT_VALIDATION_FAILED.value)),
                message=str(receipt.get("message", "") or ""),
                path=receipt.get("path"),
                format_id=str(receipt.get("format_id", fmt)),
                bytes_written=int(receipt.get("bytes_written", 0) or 0),
            )
        return self._fail(ErrorCode.OUTPUT_VALIDATION_FAILED, "导出器未返回有效回执。", format_id=fmt, path=target)

    def health_check(self) -> bool:
        if self._disposed:
            return False
        return self._workspace() is not None

    def dispose(self) -> None:
        self._disposed = True


def _snapshot_kind_for_array(array: Any) -> DataKind:
    shape = np.asarray(array).shape
    if len(shape) == 1:
        return DataKind.CURVE_1D
    if len(shape) == 2:
        return DataKind.MAP_2D
    if len(shape) == 3:
        return DataKind.VOLUME_3D
    return DataKind.VOLUME_4D


__all__ = ["ExportService"]
