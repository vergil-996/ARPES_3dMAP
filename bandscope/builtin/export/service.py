# -*- coding: utf-8 -*-
"""core.export 的随附默认实现：按页型声明格式分派导出器，零静默降级。"""
from __future__ import annotations

import copy
import os
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.persistence import ExportPayload, ExportReceipt, ExporterProvider
from bandscope.contracts.services import (
    CORE_DATA,
    CORE_PERSISTENCE,
    CORE_WORKSPACE,
    EXT_EXPORTERS,
    EXT_PAGE_TYPES,
)

PLUGIN_ID = "builtin.export"


def page_params_for_recipe(page: Any) -> Dict[str, Any]:
    from .publication_state import page_params

    return page_params(page)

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
    def _provider_formats(self, provider: Any, page: Any) -> Tuple[str, ...]:
        getter = getattr(provider, "export_formats_for", None)
        if callable(getter):
            try:
                declared = getter(page)
                if declared is not None:
                    return tuple(
                        str(item) for item in declared if str(item or "").strip()
                    )
            except Exception:
                pass
        return tuple(
            str(item) for item in (getattr(provider, "export_formats", ()) or ())
            if str(item or "").strip()
        )

    def _formats_for_page(self, page: Any, provider: Any) -> Tuple[str, ...]:
        formats = list(self._provider_formats(provider, page))
        try:
            from . import axis_integral

            for item in axis_integral.supported_formats(page):
                if item not in formats:
                    formats.append(item)
        except Exception:
            pass
        return tuple(formats)

    def list_formats(self, page_id: str) -> Sequence[str]:
        if self._disposed:
            return ()
        page, provider, failure = self._page_and_provider(page_id)
        if failure is not None or provider is None or page is None:
            return ()
        return self._formats_for_page(page, provider)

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

    def capture_publication_snapshot(self, page_id: str) -> Any:
        """抓取指定页面的 PublicationSnapshot（供出版图样式面板预览与导出）。"""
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
        data_service = self._get_service(CORE_DATA)
        snapshot = self._publication_snapshot_for_page(page, provider, data_service)
        snapshot.source_page_id = str(getattr(page, "page_id", "") or "") or snapshot.source_page_id
        if not snapshot.source_page_title:
            snapshot.source_page_title = str(getattr(page, "title", "") or "")
        if not snapshot.source_session_id:
            snapshot.source_session_id = str(getattr(page, "source_id", "") or "") or None
        recipe, error = self._capture_view_recipe(str(page_id))
        if recipe is not None:
            snapshot.view_recipe = recipe
            snapshot.recipe_error = ""
        else:
            snapshot.view_recipe = None
            snapshot.recipe_error = str(error or "missing scientific state")
        return snapshot

    def _publication_snapshot_for_page(self, page: Any, provider: Any, data_service: Any) -> Any:
        from bandscope.exporting.publication_models import PublicationSnapshot

        hook = getattr(provider, "publication_snapshot", None)
        result = None
        if callable(hook):
            result = hook(page, data_service)
            if isinstance(result, PublicationSnapshot):
                return result
            if isinstance(result, Mapping):
                result = None
            elif result is not None:
                return result
        model = None
        compute = getattr(provider, "compute_render_model", None)
        if callable(compute):
            model = compute(page, data_service, None)
        if isinstance(model, Mapping) or (model is not None and not isinstance(model, DataSnapshot)
                                          and not hasattr(model, "array")
                                          and not hasattr(model, "y")):
            # 多曲线/比较/对数等页型必须由提供者显式提供出版快照契约，禁止回退到来源原始数据。
            raise BandScopeError(
                ErrorCode.INPUT_UNAVAILABLE,
                f"页型 {getattr(page, 'page_kind', '')} 的结果不是只读快照，且提供者未实现公开出版快照契约。",
            )
        data = self._snapshot_from_model(page, model, data_service)
        from .publication_state import publication_snapshot_from_data as _freeze

        snapshot = _freeze(
            page,
            data,
            source_session_id=str(getattr(page, "source_id", "") or "") or None,
            data_service=data_service,
            ctx=self._ctx,
            workspace=self._workspace(),
        )
        return snapshot

    def _snapshot_for_page(self, page: Any, provider: Any, data_service: Any) -> DataSnapshot:
        compute = getattr(provider, "compute_render_model", None)
        model = None
        cancel = None
        if callable(compute):
            model = compute(page, data_service, cancel)
        return self._snapshot_from_model(page, model, data_service)

    def _snapshot_from_model(self, page: Any, model: Any, data_service: Any) -> DataSnapshot:
        if isinstance(model, DataSnapshot):
            return model
        if model is None or isinstance(model, Mapping):
            # 禁止把结果上下文（比较/对数/曲线组 dict）静默回退为来源原始数据。
            raise BandScopeError(
                ErrorCode.INPUT_UNAVAILABLE,
                "页型提供者未返回只读 DataSnapshot；请由提供者实现公开快照/载荷契约。",
            )
        # 兼容返回 Curve / Map2D / 通用带 array+axes 的对象
        array = getattr(model, "array", None)
        axes = tuple(getattr(model, "axes", ()) or ())
        if array is not None and len(axes) >= 2:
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
        supported = self._formats_for_page(page, provider)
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
        try:
            from . import axis_integral

            if axis_integral.handles(page, fmt):
                payload = axis_integral.build_payload(
                    page, fmt, data_service, self._workspace(), provider
                )
                if payload is not None:
                    return self._write_payload(payload, target, fmt, overwrite)
        except BandScopeError as exc:
            return self._fail(exc.code, exc.message, format_id=fmt, path=target)
        except Exception as exc:
            return self._fail(
                ErrorCode.OUTPUT_VALIDATION_FAILED,
                f"轴积分页导出载荷生成失败：{exc}",
                format_id=fmt,
                path=target,
            )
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

    # ------------------------------------------------------------------ 复现配方
    def _recipe_plain(self, value: Any) -> Any:
        from bandscope.core.view_recipe import RecipeError, plain

        try:
            return plain(value)
        except RecipeError:
            if isinstance(value, Mapping):
                return {str(k): self._recipe_plain(v) for k, v in value.items()}
            if isinstance(value, (list, tuple)):
                return [self._recipe_plain(v) for v in value]
            if isinstance(value, float) and not np.isfinite(value):
                return None
            return str(value)

    def _unwrap_recipe_result(self, result: Any) -> Optional[Dict[str, Any]]:
        from bandscope.core.view_recipe import (
            RECIPE_SCHEMA_VERSION,
            migrate_document_to_schema8,
            validate_recipe_schema8,
        )

        if result is None:
            return None
        doc = result
        if isinstance(result, Mapping):
            if result.get("ok") is False or (
                "code" in result and "schema_version" not in result and "pages" not in result
            ):
                return None
            if isinstance(result.get("document"), Mapping):
                doc = result["document"]
            elif "pages" not in result and isinstance(result.get("data"), Mapping):
                doc = result["data"]
        elif not isinstance(doc, Mapping):
            candidate = getattr(result, "document", None) or getattr(result, "data", None)
            if isinstance(candidate, Mapping):
                doc = candidate
        if not isinstance(doc, Mapping):
            return None
        version = doc.get("schema_version")
        if isinstance(version, str) and version.strip().isdigit():
            version = int(version.strip())
        try:
            normalized = None
            if version == RECIPE_SCHEMA_VERSION:
                normalized = validate_recipe_schema8(copy.deepcopy(dict(doc)))
            elif isinstance(version, int) and 1 <= version < RECIPE_SCHEMA_VERSION and "pages" in doc:
                normalized = migrate_document_to_schema8(copy.deepcopy(dict(doc)))
            if normalized is None:
                return None
            # 复现文件不写机器绝对路径（G2-027）；来源以 SHA-256 / 身份字段重定位。
            sources = normalized.get("sources")
            if isinstance(sources, list):
                for source in sources:
                    if isinstance(source, dict):
                        source.pop("path", None)
                        source.pop("file_path", None)
            return normalized
        except Exception:
            return None
        return None

    def _recipe_denial_text(self, result: Any) -> str:
        if result is None:
            return ""
        code = getattr(result, "code", None)
        message = getattr(result, "message", None)
        if isinstance(result, Mapping):
            code = result.get("code", code)
            message = result.get("message", message)
        if code or message:
            return str(message or code)
        return ""

    def _local_view_recipe(self, page_id: str) -> Optional[Dict[str, Any]]:
        """本地 Schema 8 单图配方（仅持久化服务无公开冻结方法时的显式回退）。"""
        import hashlib
        import json

        from bandscope.core.view_recipe import FORMAT, RECIPE_SCHEMA_VERSION, validate_recipe_schema8

        workspace = self._workspace()
        if workspace is None:
            return None
        target = workspace.get_page(str(page_id))
        if target is None:
            return None
        # 单图复现语义（G2-026）：目标页 + 祖先链及其依赖来源页面。
        ordered: list = []
        seen = set()
        queue = [target]
        while queue:
            current = queue.pop(0)
            current_id = str(getattr(current, "page_id", "") or "")
            if not current_id or current_id in seen:
                continue
            seen.add(current_id)
            ordered.append(current)
            parent_id = getattr(current, "parent_page_id", None)
            if parent_id:
                try:
                    parent = workspace.get_page(str(parent_id))
                except Exception:
                    parent = None
                if parent is not None:
                    queue.append(parent)
            params = page_params_for_recipe(current)
            refs = [params.get("source_page_id")]
            for nested_key in ("edc_source", "slice_source", "source_3d"):
                nested = params.get(nested_key)
                if isinstance(nested, Mapping):
                    refs.append(nested.get("source_page_id"))
                    nested_params = nested.get("params")
                    if isinstance(nested_params, Mapping):
                        refs.append(nested_params.get("source_page_id"))
            for ref in refs:
                if not ref or str(ref) in seen:
                    continue
                try:
                    ref_page = workspace.get_page(str(ref))
                except Exception:
                    ref_page = None
                if ref_page is not None:
                    queue.append(ref_page)
        kept_ids = {str(getattr(page, "page_id", "") or "") for page in ordered}
        app_version = ""
        try:
            from bandscope.app_metadata import APP_VERSION

            app_version = str(APP_VERSION)
        except Exception:
            app_version = ""
        pages_payload = []
        source_ids = []
        for page in ordered:
            kind = str(getattr(page, "page_kind", "") or "")
            provider = self._real_provider_for(kind)
            params = page_params_for_recipe(page)
            payload = None
            serializer = getattr(provider, "serialize_page", None) if provider is not None else None
            if callable(serializer):
                try:
                    serialized = serializer(page)
                    if isinstance(serialized, Mapping):
                        payload = serialized
                except Exception:
                    payload = None
            if payload is None:
                payload = params
            payload = {
                str(key): value for key, value in dict(payload).items()
                if not str(key).startswith("__bandscope_")
            }
            provenance = getattr(page, "provenance", None)
            provenance = provenance if isinstance(provenance, Mapping) else {}
            display_state = provenance.get("display_state")
            display_state = dict(display_state) if isinstance(display_state, Mapping) else {}
            extra_provenance = {
                str(key): self._recipe_plain(value)
                for key, value in provenance.items()
                if key not in ("params", "display_state")
            }
            source_id = getattr(page, "source_id", None)
            if source_id is not None:
                extra_provenance.setdefault("source_id", str(source_id))
                if str(source_id) not in source_ids:
                    source_ids.append(str(source_id))
            parent_id = getattr(page, "parent_page_id", None)
            mapped_parent = str(parent_id) if parent_id and str(parent_id) in kept_ids else None
            pages_payload.append(
                {
                    "page_id": str(getattr(page, "page_id", "") or ""),
                    "parent_page_id": mapped_parent,
                    "page_kind": kind,
                    "owner_plugin_id": str(getattr(page, "owner_plugin_id", "") or ""),
                    "plugin_version": str(getattr(provider, "plugin_version", "") or "") if provider is not None else "",
                    "plugin_schema_version": int(getattr(provider, "page_schema_version", 1) or 1) if provider is not None else 1,
                    "title": str(getattr(page, "title", "") or ""),
                    "display_state": self._recipe_plain(display_state),
                    "payload": self._recipe_plain(payload),
                    "provenance": extra_provenance,
                }
            )
        sources_payload = []
        try:
            sources = list(workspace.list_sources() or ())
        except Exception:
            sources = []
        for source in sources:
            sid = str(getattr(source, "source_id", "") or "")
            if sid not in source_ids:
                continue
            record: Dict[str, Any] = {
                "source_id": sid,
                "source_id_kind": "source",
                "display_name": str(getattr(source, "display_name", "") or ""),
                "shape": [int(value) for value in (getattr(source, "shape", ()) or ())],
                "dims": [str(value) for value in (getattr(source, "dims", ()) or ())],
                "is_active": bool(getattr(source, "is_active", False)),
                "data_generation": int(getattr(source, "data_generation", 0) or 0),
                "layout": {},
            }
            path = getattr(source, "file_path", None)
            if path and os.path.isfile(str(path)):
                try:
                    digest = hashlib.sha256()
                    with open(str(path), "rb") as stream:
                        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                            digest.update(chunk)
                    record["sha256"] = digest.hexdigest()
                    record["size"] = int(os.path.getsize(str(path)))
                except OSError:
                    pass
            sources_payload.append(record)
        views_payload = []
        try:
            views = list(workspace.list_views() or ())
        except Exception:
            views = []
        for view in views:
            page_ref = getattr(view, "page_id", None)
            if not page_ref or str(page_ref) not in kept_ids:
                continue
            state = getattr(view, "view_state", None)
            state_value = getattr(state, "value", state)
            if str(state_value) == "empty":
                continue
            views_payload.append(
                {
                    "view_id": str(getattr(view, "view_id", "") or ""),
                    "slot_index": int(getattr(view, "slot_index", 0) or 0),
                    "view_state": "bound",
                    "page_id": str(page_ref),
                    "source_id": getattr(view, "source_id", None),
                    "is_focused": bool(getattr(view, "is_focused", False)),
                    "is_zoomed": bool(getattr(view, "is_zoomed", False)),
                }
            )
        document = {
            "format": FORMAT,
            "schema_version": RECIPE_SCHEMA_VERSION,
            "app_version": app_version,
            "pages": pages_payload,
            "sources": sources_payload,
            "views": views_payload,
            "extra": {"target_page_id": str(page_id)},
        }
        try:
            return validate_recipe_schema8(document)
        except Exception:
            return None

    def _capture_view_recipe(self, page_id: str) -> Tuple[Optional[Dict[str, Any]], str]:
        """同一时刻配方：优先持久化服务的公开冻结方法，其次本地 Schema 8 回退。"""
        errors: List[str] = []
        persistence = self._get_service(CORE_PERSISTENCE)
        if persistence is not None:
            for name in (
                "capture_view_recipe",
                "freeze_view_recipe",
                "capture_recipe_document",
                "build_view_recipe",
                "capture_page_recipe",
                "freeze_page_recipe",
                "page_recipe_document",
                "create_view_recipe",
            ):
                method = getattr(persistence, name, None)
                if not callable(method):
                    continue
                result = None
                try:
                    result = method(str(page_id))
                except TypeError:
                    try:
                        result = method(page_id=str(page_id))
                    except Exception as exc:
                        errors.append(str(exc))
                        continue
                except Exception as exc:
                    errors.append(str(exc))
                    continue
                doc = self._unwrap_recipe_result(result)
                if doc is not None:
                    return doc, ""
                text = self._recipe_denial_text(result)
                if text:
                    errors.append(text)
        try:
            document = self._local_view_recipe(str(page_id))
            if document is not None:
                return document, ""
        except Exception as exc:
            errors.append(str(exc))
        message = "；".join(item for item in errors if item) or "无法冻结当前页复现配方。"
        return None, message

    def capture_view_recipe(self, page_id: str) -> Dict[str, Any]:
        """公开辅助：抓取当前页同一时刻 Schema 8 复现配方（不含路径）。"""
        recipe, error = self._capture_view_recipe(str(page_id))
        if recipe is None:
            raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, error or "无法冻结复现配方。")
        return recipe

    def dialog_spec(self, page_id: str) -> Dict[str, Any]:
        """数据导出对话框的按页标题 / 默认名 / 过滤器信息（G5-025）。"""
        page, provider, failure = self._page_and_provider(page_id)
        if failure is not None or provider is None or page is None:
            return {
                "ok": False,
                "code": failure.code if failure is not None else ErrorCode.PAGE_NOT_FOUND.value,
                "message": failure.message if failure is not None else "页面不存在。",
                "title": "导出数据",
                "default_name": "",
                "formats": (),
                "data_formats": (),
                "allow_tabular": False,
            }
        try:
            from . import axis_integral

            axis_info = axis_integral.dialog_info(
                page, self._workspace(), provider, self._get_service(CORE_DATA)
            )
        except Exception:
            axis_info = None
        info: Dict[str, Any] = {}
        getter = getattr(provider, "export_dialog_info", None)
        if callable(getter):
            try:
                candidate = getter(page, self._get_service(CORE_DATA))
                if isinstance(candidate, Mapping):
                    info = dict(candidate)
            except Exception:
                info = {}
        if axis_info:
            info = {**info, **axis_info}
        formats = self._formats_for_page(page, provider)
        data_formats = [fmt for fmt in ("mat", "npz", "txt", "csv") if fmt in formats]
        allow_tabular = bool(info.get("allow_tabular", any(fmt in data_formats for fmt in ("txt", "csv"))))
        if not allow_tabular:
            data_formats = [fmt for fmt in data_formats if fmt not in ("txt", "csv")]
        title = str(info.get("title") or "")
        default_name = str(info.get("default_name") or "")
        if not title:
            display_name = str(getattr(provider, "display_name", "") or "当前页面")
            title = f"导出{display_name}结果"
        if not default_name:
            fallback = str(getattr(page, "title", "") or getattr(page, "page_kind", "") or "result")
            cleaned = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in fallback).strip("._")
            default_name = f"{cleaned or 'result'}.mat"
        return {
            "ok": True,
            "code": ErrorCode.OK.value,
            "message": "",
            "title": title,
            "default_name": default_name,
            "formats": tuple(formats),
            "data_formats": tuple(data_formats),
            "allow_tabular": allow_tabular,
        }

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


def publication_snapshot_from_data(
    page: Any,
    data: Any,
    *,
    source_session_id: Optional[str] = None,
) -> Any:
    """兼容入口：把只读 DataSnapshot 适配为 PublicationSnapshot（1D/2D/3D）。"""
    from .publication_state import publication_snapshot_from_data as _impl

    return _impl(
        page,
        data,
        source_session_id=source_session_id,
    )


__all__ = ["ExportService", "publication_snapshot_from_data"]
