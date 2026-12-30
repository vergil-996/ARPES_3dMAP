# -*- coding: utf-8 -*-
"""core.export 的随附默认实现：按页型声明格式分派导出器，零静默降级。"""
from __future__ import annotations

import copy
import os
from dataclasses import replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.persistence import ExportPayload, ExportReceipt, ExporterProvider
from bandscope.core.data_scope import page_input_scope
from bandscope.exporting.file_commit import publish_file
from bandscope.exporting.publication_text import provider_language_scope, resolve_language, restored_publication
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
#: 全部支持的导出数据口径（与阶段 4D 联合验收口径一一对应）。
ALL_EXPORT_SCOPES: Tuple[str, ...] = (
    "displayed_current",
    "page_raw",
    "source_processed",
    "source_raw",
)
#: 内置保留格式名（禁止外部导出器按同名覆盖内置格式）。
_BUILTIN_RESERVED_FORMATS = frozenset({"png", "pdf", "svg", "csv", "txt", "npz", "mat", "blender_project"})
SERVICE_DENOISE_PIPELINE = "builtin.denoise.pipeline"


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

    @staticmethod
    def _is_builtin_exporter(exporter: Any) -> bool:
        eid = str(getattr(exporter, "exporter_id", "") or "")
        return eid.startswith("builtin.")

    def _find_exporter(self, format_id: str, exporter_id: str = "") -> Any:
        # 优先内置导出器，禁止外部导出器覆盖内置保留格式名。
        external_match = None
        for exporter in self._exporters():
            if exporter_id and getattr(exporter, "exporter_id", None) != exporter_id:
                continue
            formats = tuple(getattr(exporter, "supported_formats", ()) or ())
            if format_id not in formats:
                continue
            if self._is_builtin_exporter(exporter):
                return exporter
            if format_id in _BUILTIN_RESERVED_FORMATS:
                continue
            if external_match is None:
                external_match = exporter
        return external_match

    def _page_semantics(self, page: Any, provider: Any) -> Dict[str, Any]:
        workspace = self._workspace()
        pid = str(getattr(page, "page_id", "") or "")
        if workspace is not None and pid and hasattr(workspace, "describe_page_semantics"):
            try:
                sem = workspace.describe_page_semantics(pid)
                if isinstance(sem, Mapping):
                    return dict(sem)
            except Exception:
                pass
        surface_kind = str(getattr(provider, "surface_kind", "2d") or "2d")
        default_kinds = {"1d": ["1d"], "2d": ["2d"], "3d": ["3d", "4d"]}.get(surface_kind, ["2d"])
        has_source = bool(getattr(page, "source_id", None))
        return {
            "page_id": pid,
            "page_kind": str(getattr(page, "page_kind", "") or ""),
            "data_kinds": default_kinds,
            "export_scopes": list(ALL_EXPORT_SCOPES) if has_source else ["displayed_current", "page_raw"],
            "allow_external_exporters": True,
        }

    @staticmethod
    def _exporter_scopes(exporter: Any) -> Tuple[str, ...]:
        raw = getattr(exporter, "supported_scopes", None)
        if raw is None:
            return ("displayed_current", "page_raw")
        scopes = [str(s) for s in raw if str(s) in ALL_EXPORT_SCOPES]
        return tuple(scopes)

    @staticmethod
    def _exporter_data_kinds(exporter: Any) -> Tuple[str, ...]:
        raw = getattr(exporter, "applicable_data_kinds", None)
        if not raw:
            return ()
        return tuple(str(k).lower() for k in raw if str(k).strip())

    def _resolve_format_entries(self, page: Any, provider: Any) -> Tuple[Dict[str, Any], ...]:
        """统一解析当前页可用的全部导出格式与各自允许的导出口径（供 list/dialog/export/Agent 共用）。"""
        semantics = self._page_semantics(page, provider)
        page_scopes = [s for s in (semantics.get("export_scopes") or ALL_EXPORT_SCOPES) if s in ALL_EXPORT_SCOPES]
        if not page_scopes:
            page_scopes = ["displayed_current", "page_raw"]
        page_kinds = {str(k).lower() for k in (semantics.get("data_kinds") or ())}
        allow_external = bool(semantics.get("allow_external_exporters", True))
        source_kind = ""
        if not getattr(page, "source_id", None):
            page_scopes = [s for s in page_scopes if s in ("displayed_current", "page_raw")]
        else:
            workspace = self._workspace()
            if workspace is not None:
                sources = workspace.list_sources()
                source = next((s for s in sources if s.source_id == page.source_id), None)
                if source is not None and source.shape:
                    source_kind = f"{len(source.shape)}d"
        if getattr(provider, "uses_source_snapshot", False):
            # 页面只包含当前帧或切片，4D 仅能显式从完整扫描序列取得。
            page_kinds.discard("4d")

        entries: List[Dict[str, Any]] = []
        seen: set = set()
        # 1) 页型与轴积分内置声明格式
        base_formats = list(self._provider_formats(provider, page))
        try:
            from . import axis_integral

            for item in axis_integral.supported_formats(page):
                if item not in base_formats:
                    base_formats.append(item)
        except Exception:
            pass
        for fmt in base_formats:
            if fmt in seen:
                continue
            seen.add(fmt)
            exporter = self._find_exporter(fmt)
            if fmt in _FIGURE_FORMATS:
                allowed_scopes = ["displayed_current"]
            elif fmt in ("csv", "txt"):
                allowed_scopes = [s for s in page_scopes if s in ("displayed_current", "page_raw")]
            elif exporter is not None and getattr(exporter, "supported_scopes", None) is not None:
                exp_scopes = self._exporter_scopes(exporter)
                allowed_scopes = [s for s in page_scopes if s in exp_scopes]
            else:
                allowed_scopes = list(page_scopes)
            entries.append(
                {
                    "format_id": fmt,
                    "display_name": str(getattr(exporter, "display_name", "") or fmt) if exporter is not None else fmt,
                    "exporter_id": str(getattr(exporter, "exporter_id", "") or "") if exporter is not None else "",
                    "is_builtin": True,
                    "supported_scopes": allowed_scopes,
                }
            )

        # 2) 外部扩展导出器（与页面数据维度和口径求交集，禁止覆盖内置保留格式）
        if allow_external:
            page_kind_str = str(getattr(page, "page_kind", "") or "")
            for exporter in self._exporters():
                if self._is_builtin_exporter(exporter):
                    continue
                req_pages = tuple(getattr(exporter, "applicable_page_kinds", ()) or ())
                if req_pages and page_kind_str not in req_pages:
                    continue
                req_kinds = self._exporter_data_kinds(exporter)
                exp_scopes = self._exporter_scopes(exporter)
                intersect_scopes = []
                for sc in page_scopes:
                    if sc not in exp_scopes:
                        continue
                    kinds = {source_kind} if sc in ("source_raw", "source_processed") else page_kinds
                    if not req_kinds or not kinds or kinds.intersection(req_kinds):
                        intersect_scopes.append(sc)
                if not intersect_scopes:
                    continue
                for raw_fmt in tuple(getattr(exporter, "supported_formats", ()) or ()):
                    fmt = str(raw_fmt or "").strip()
                    if not fmt or fmt in seen or fmt in _BUILTIN_RESERVED_FORMATS:
                        continue
                    seen.add(fmt)
                    entries.append(
                        {
                            "format_id": fmt,
                            "display_name": str(getattr(exporter, "display_name", "") or fmt),
                            "exporter_id": str(getattr(exporter, "exporter_id", "") or ""),
                            "is_builtin": False,
                            "supported_scopes": intersect_scopes,
                        }
                    )
        return tuple(entries)

    def _formats_for_page(self, page: Any, provider: Any) -> Tuple[str, ...]:
        return tuple(item["format_id"] for item in self._resolve_format_entries(page, provider))

    def describe_formats(self, page_id: str) -> Tuple[Dict[str, Any], ...]:
        """返回当前页所有可用导出格式及各自允许的导出范围（界面、服务与 Agent 共用）。"""
        if self._disposed:
            return ()
        page, provider, failure = self._page_and_provider(page_id)
        if failure is not None or provider is None or page is None:
            return ()
        return self._resolve_format_entries(page, provider)

    def _capture_snapshot_for_scope(
        self,
        page: Any,
        provider: Any,
        data_service: Any,
        scope: Optional[str],
    ) -> DataSnapshot:
        """按四大用户导出口径抓取一致快照：displayed_current / page_raw / source_processed / source_raw。"""
        if scope is None:
            return self._snapshot_for_page(page, provider, data_service)
        pid = str(getattr(page, "page_id", "") or "")
        scope_key = str(scope).strip()
        if scope_key not in ALL_EXPORT_SCOPES:
            raise BandScopeError(
                ErrorCode.INVALID_PARAMS,
                f"不支持的导出范围：{scope_key!r}（应为 {', '.join(ALL_EXPORT_SCOPES)}）。",
            )
        if data_service is None:
            raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "数据服务不可用，无法抓取导出数据。")
        if scope_key in ("displayed_current", "page_raw"):
            if scope_key == "displayed_current" and getattr(provider, "uses_source_snapshot", False):
                return self._snapshot_for_page(page, provider, data_service)
            snap = data_service.capture_view_data(page_id=pid, scope=scope_key, include_source_transforms=True)
            if (snap.scope != scope_key or snap.page_id != pid
                    or (snap.source_id or "") != (page.source_id or "")):
                raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "数据服务没有返回请求的页面快照。")
            return self._apply_page_denoise(page, snap)
        if not page.source_id:
            raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "无源页无法导出完整数据源。")
        return data_service.capture_view_data(
            page_id=pid, scope="source_raw", include_source_transforms=scope_key == "source_processed"
        )

    def _missing_denoise_steps_for_scope(
        self, scope: Optional[str], *, page_id: Optional[str] = None
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """检查目标页面去噪管线是否存在未确认跳过的缺失启用步骤。"""
        if scope == "source_raw":
            return [], []
        pipeline = self._get_service(SERVICE_DENOISE_PIPELINE)
        if pipeline is None:
            return [], []
        missing_enabled: List[Dict[str, Any]] = []
        skipped_steps: List[Dict[str, Any]] = []
        try:
            exec_fn = getattr(pipeline, "execution_record", None)
            if callable(exec_fn):
                try:
                    exec_rec = exec_fn(page_id=page_id) if page_id else exec_fn()
                except TypeError:
                    exec_rec = exec_fn()
            else:
                exec_rec = None
            if isinstance(exec_rec, Mapping):
                skipped_steps = list(exec_rec.get("skipped_steps") or ())
            unconfirmed_fn = getattr(pipeline, "has_unconfirmed_missing_steps", None)
            missing_fn = getattr(pipeline, "missing_enabled_nodes", None)
            if callable(unconfirmed_fn) and callable(missing_fn):
                try:
                    has_unconfirmed = unconfirmed_fn(page_id=page_id) if page_id else unconfirmed_fn()
                except TypeError:
                    has_unconfirmed = unconfirmed_fn()
                if has_unconfirmed:
                    try:
                        missing_enabled = list((missing_fn(page_id=page_id) if page_id else missing_fn()) or ())
                    except TypeError:
                        missing_enabled = list(missing_fn() or ())
                return missing_enabled, skipped_steps
            snap = pipeline.state_snapshot()
        except Exception:
            return [], []
        if not isinstance(snap, Mapping):
            return [], []
        exec_rec = snap.get("execution_record")
        if isinstance(exec_rec, Mapping):
            skipped_steps = list(exec_rec.get("skipped_steps") or ())
        for node in snap.get("nodes") or ():
            if not isinstance(node, Mapping):
                continue
            if bool(node.get("enabled", True)) and bool(node.get("missing", False)):
                missing_enabled.append(
                    {
                        "id": str(node.get("id") or ""),
                        "method": str(node.get("method_id") or node.get("method") or ""),
                    }
                )
        return missing_enabled, skipped_steps

    def pre_export_summary(
        self,
        page_id: str,
        format_id: str,
        *,
        scope: Optional[str] = None,
    ) -> Dict[str, Any]:
        """导出前摘要：展示实际形状、帧区间、已应用处理步骤与跳过/缺失步骤。"""
        if self._disposed:
            return {"ok": False, "code": ErrorCode.STALE_INSTANCE.value, "message": "导出服务已停用。"}
        page, provider, failure = self._page_and_provider(page_id)
        if failure is not None or provider is None or page is None:
            return {
                "ok": False,
                "code": failure.code if failure is not None else ErrorCode.PAGE_NOT_FOUND.value,
                "message": failure.message if failure is not None else "页面不存在。",
            }
        entries = {item["format_id"]: item for item in self._resolve_format_entries(page, provider)}
        fmt = str(format_id or "").strip()
        if fmt not in entries:
            return {
                "ok": False,
                "code": ErrorCode.UNSUPPORTED_FORMAT.value,
                "message": f"页面不支持导出格式：{fmt!r}",
            }
        allowed_scopes = list(entries[fmt]["supported_scopes"])
        resolved_scope = str(scope) if scope is not None else (allowed_scopes[0] if allowed_scopes else "displayed_current")
        if resolved_scope not in allowed_scopes:
            return {
                "ok": False,
                "code": ErrorCode.UNSUPPORTED_FORMAT.value,
                "message": f"格式 {fmt!r} 在当前页面不支持导出范围 {resolved_scope!r}（仅支持：{', '.join(allowed_scopes)}）。",
                "allowed_scopes": allowed_scopes,
            }
        # Self-rendered pages can have a declarative payload but no data array.
        summarize = getattr(provider, "export_content_summary", None)
        if callable(summarize) and entries[fmt]["is_builtin"] and resolved_scope == "displayed_current":
            try:
                content = dict(summarize(page))
            except Exception as exc:
                return {"ok": False, "code": ErrorCode.INPUT_UNAVAILABLE.value, "message": str(exc)}
            missing, skipped = self._missing_denoise_steps_for_scope(resolved_scope, page_id=str(page_id))
            return {
                "ok": True, "code": ErrorCode.OK.value, "page_id": str(page_id),
                "format_id": fmt, "scope": resolved_scope, "source_id": page.source_id,
                "allowed_scopes": allowed_scopes, "content": content,
                "shape": [], "axes": [], "array_axis_order": [], "applied_transforms": [],
                "data_generation": None, "frame_index": None, "time_range": None,
                "missing_denoise_steps": missing, "skipped_steps": skipped,
                "requires_confirmation": bool(missing),
            }
        data_service = self._get_service(CORE_DATA)
        try:
            snap = self._capture_snapshot_for_scope(page, provider, data_service, resolved_scope)
        except Exception as exc:
            code = exc.code.value if isinstance(exc, BandScopeError) else ErrorCode.INPUT_UNAVAILABLE.value
            return {"ok": False, "code": code, "message": str(exc)}
        meta = dict(getattr(snap, "metadata", None) or {})
        missing_enabled, skipped_steps = self._missing_denoise_steps_for_scope(
            resolved_scope, page_id=str(page_id)
        )
        return {
            "ok": True,
            "code": ErrorCode.OK.value,
            "page_id": str(page_id),
            "format_id": fmt,
            "scope": resolved_scope,
            "source_id": snap.source_id,
            "data_generation": snap.data_generation,
            "array_axis_order": list(meta.get("array_axis_order", ())),
            "allowed_scopes": allowed_scopes,
            "shape": [int(v) for v in np.asarray(snap.array).shape],
            "axes": [
                {"role": str(a.role), "label": str(a.label), "unit": str(a.unit), "length": int(len(a.values))}
                for a in (getattr(snap, "axes", ()) or ())
            ],
            "frame_index": meta.get("frame_index"),
            "time_range": meta.get("time_range"),
            "applied_transforms": list(meta.get("applied_transforms") or ()),
            "skipped_steps": skipped_steps,
            "missing_denoise_steps": missing_enabled,
            "requires_confirmation": bool(missing_enabled),
        }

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
        # Providers can reuse snapshots. Restored options belong only to this page.
        snapshot = copy.copy(self._publication_snapshot_for_page(page, provider, data_service))
        snapshot.restored_publication = restored_publication(self._ctx, page_id)
        if snapshot.view_family == "1d" and snapshot.view in ("1d", "1d_comparison"):
            from .publication_state import curve_view_for_page

            curve_view = curve_view_for_page(self._ctx, self._workspace(), page, snapshot)
            if curve_view is not None:
                # 提供者可复用科学数据；当前视图仅属于本次冻结。
                snapshot.payload = {**snapshot.payload, "curve_view": curve_view}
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

    def _apply_page_denoise(self, page: Any, snapshot: Any) -> Any:
        pid = str(getattr(page, "page_id", "") or "")
        if not pid or not isinstance(snapshot, DataSnapshot):
            return snapshot
        pipeline = self._get_service(SERVICE_DENOISE_PIPELINE)
        if pipeline is None:
            return snapshot
        fn = getattr(pipeline, "apply_page_transform", None)
        if callable(fn):
            try:
                out = fn(pid, snapshot)
                if isinstance(out, DataSnapshot):
                    return out
            except Exception:
                pass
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
            with page_input_scope(page.page_id):
                model = compute(page, data_service, None)
        if isinstance(model, Mapping) or (model is not None and not isinstance(model, DataSnapshot)
                                          and not hasattr(model, "array")
                                          and not hasattr(model, "y")):
            # 多曲线/比较/对数等页型必须由提供者显式提供出版快照契约，禁止回退到来源原始数据。
            raise BandScopeError(
                ErrorCode.INPUT_UNAVAILABLE,
                f"页型 {getattr(page, 'page_kind', '')} 的结果不是只读快照，且提供者未实现公开出版快照契约。",
            )
        data = self._apply_page_denoise(page, self._snapshot_from_model(page, model, data_service))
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
            with page_input_scope(page.page_id):
                model = compute(page, data_service, cancel)
        return self._apply_page_denoise(page, self._snapshot_from_model(page, model, data_service))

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

    def _write_payload(self, payload: Any, target_path: str, format_id: str, overwrite: bool,
                       *, page_id: str = "") -> ExportReceipt:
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
                publish_file(temporary, absolute, overwrite=overwrite, page_id=page_id, format_id=format_id)
            except BaseException:
                try:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
                except OSError:
                    pass
                raise
        except FileExistsError:
            return self._fail(ErrorCode.FILE_EXISTS, "目标已存在，未覆盖。", format_id=format_id, path=target)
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
        scope: Optional[str] = None,
        allow_skip_missing: bool = False,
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
        # 执行前复查当前页与导出格式/范围的交集，禁止静默换范围
        format_entries = {item["format_id"]: item for item in self._resolve_format_entries(page, provider)}
        if fmt not in format_entries:
            return self._fail(
                ErrorCode.UNSUPPORTED_FORMAT,
                f"页面类型 {page.page_kind} 未声明导出格式：{fmt!r}",
                format_id=fmt,
                path=str(target_path) if target_path else None,
            )
        entry_info = format_entries[fmt]
        allowed_scopes = list(entry_info["supported_scopes"])
        if scope is not None:
            scope_str = str(scope).strip()
            if scope_str not in ALL_EXPORT_SCOPES or scope_str not in allowed_scopes:
                return self._fail(
                    ErrorCode.UNSUPPORTED_FORMAT,
                    f"格式 {fmt!r} 不支持导出范围 {scope_str!r}（当前页允许：{', '.join(allowed_scopes)}）。",
                    format_id=fmt,
                    path=str(target_path) if target_path else None,
                )
        # 存在启用的缺失去噪步骤时，在用户明确确认跳过前阻止导出
        effective_scope = str(scope).strip() if scope is not None else None
        missing_steps, _skipped = self._missing_denoise_steps_for_scope(
            effective_scope, page_id=str(page_id)
        )
        if missing_steps and not allow_skip_missing:
            return self._fail(
                ErrorCode.MISSING_STEP_CONFIRMATION,
                f"当前去噪管线包含 {len(missing_steps)} 个缺失算法的启用步骤，需用户确认跳过后才能导出。",
                format_id=fmt,
                path=str(target_path) if target_path else None,
            )
        target = str(target_path or "")
        if not target.strip():
            return self._fail(ErrorCode.INVALID_PARAMS, "没有给出导出路径。", format_id=fmt)
        if os.path.exists(target) and not overwrite:
            return self._fail(ErrorCode.FILE_EXISTS, f"目标文件已存在：{target}", format_id=fmt, path=target)
        data_service = self._get_service(CORE_DATA)
        # 结果页的专用载荷拥有坐标、单位、值名及文件维序，显式页范围也必须走此路径。
        # 直接源视图的默认载荷可含所有帧，显式指定页范围时才改为当前帧或区间。
        source_scope = effective_scope in ("source_raw", "source_processed")
        source_view = effective_scope is not None and getattr(provider, "uses_source_snapshot", False)
        if source_scope or source_view or not entry_info["is_builtin"]:
            exporter = self._find_exporter(fmt, entry_info["exporter_id"])
            if exporter is None:
                return self._fail(
                    ErrorCode.UNSUPPORTED_FORMAT,
                    f"没有可处理格式 {fmt!r} 的导出器。",
                    format_id=fmt,
                    path=target,
                )
            chosen_scope = effective_scope or (allowed_scopes[0] if allowed_scopes else "displayed_current")
            try:
                snapshot = self._capture_snapshot_for_scope(page, provider, data_service, chosen_scope)
                kinds = self._exporter_data_kinds(exporter)
                if kinds and snapshot.kind.value not in kinds:
                    raise BandScopeError(ErrorCode.UNSUPPORTED_FORMAT, "导出器不支持所选范围的实际数据维数。")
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
        if effective_scope == "page_raw":
            params = dict(page.provenance.get("params") or {})
            if params.get("e_flipped"):
                page = replace(page, provenance=dict(page.provenance, params=dict(params, e_flipped=False)))
        try:
            from . import axis_integral

            if axis_integral.handles(page, fmt):
                payload = axis_integral.build_payload(
                    page, fmt, data_service, self._workspace(), provider
                )
                if payload is not None:
                    return self._write_payload(payload, target, fmt, overwrite, page_id=page_id)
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
                if publication_format:
                    language = resolve_language(restored=restored_publication(self._ctx, page_id))
                    with provider_language_scope(language):
                        payload = payload_method(page, fmt, data_service)
                else:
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
                    return self._write_payload(payload, target, fmt, overwrite, page_id=page_id)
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
            snapshot = self._capture_snapshot_for_scope(page, provider, data_service, effective_scope)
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
        entries = self._resolve_format_entries(page, provider)
        formats = tuple(item["format_id"] for item in entries)
        data_formats = [fmt for fmt in ("mat", "npz", "txt", "csv") if fmt in formats]
        # A self-rendered page can offer a direct image alongside its description.
        for fmt in ("json", "png"):
            if fmt in formats and fmt in (info.get("data_formats") or ()):
                data_formats.append(fmt)
        for item in entries:
            if not item["is_builtin"] and item["format_id"] not in data_formats:
                data_formats.append(item["format_id"])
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
            "format_details": [copy.deepcopy(item) for item in entries],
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
