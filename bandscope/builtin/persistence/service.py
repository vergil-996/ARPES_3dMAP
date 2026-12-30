# -*- coding: utf-8 -*-
"""core.persistence 的随附默认实现：Recipe Schema 8 存取与缺失插件无损占位。

状态归属
--------
本服务持有动态占位页型注册表（page_kind -> Disposable/Provider）与最近一次
占位页 ID；不缓存页面科学状态（页面记录由 core.workspace 持有）。停用时由
dispose() 释放全部占位页型贡献并使所有方法返回 stale_instance。
"""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.persistence import (
    PageStateEnvelope,
    PersistenceReceipt,
    RECIPE_SCHEMA_VERSION,
)
from bandscope.core.view_recipe import (
    RecipeError,
    digest as recipe_digest,
    file_digest,
    plain,
    recipe_view_slots,
    sidecar_path,
)
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_DEACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EXT_PAGE_TYPES,
    WorkspaceReceipt,
)

from .codec import (
    ENVELOPE_META_KEY,
    MISSING_ENVELOPE_KEY,
    RECIPE_FORMAT,
    RecipeLoadError,
    envelope_from_dict,
    envelope_to_dict,
    has_legacy_inline_paths,
    read_recipe_file,
    schema8_state_digest,
    stable_digest,
    strip_reserved_params,
    stored_envelope_dict,
    validate_publication,
    write_recipe_file,
)
from .placeholder import MissingPluginPlaceholderProvider

#: 经外壳命令表暴露的持久化命令。
COMMAND_SAVE_RECIPE = "builtin.persistence:save_recipe"
COMMAND_LOAD_RECIPE = "builtin.persistence:load_recipe"

_UNSET = object()


def _receipt_field(item: Any, name: str, default: Any = None) -> Any:
    """读取契约回执对象或普通映射字段（保持对回执形态的容错）。"""
    if item is None:
        return default
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


class PersistenceService:
    """IPersistenceService 的随附实现（builtin.persistence 注册为 core.persistence）。"""

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx
        self._plugin_id = str(getattr(ctx, "plugin_id", "") or "builtin.persistence")
        self._disposed = False
        self._placeholders: Dict[str, Any] = {}
        self._placeholder_providers: Dict[str, MissingPluginPlaceholderProvider] = {}
        self._last_recipe_path: Optional[str] = None
        self._digest_cache: Dict[Tuple[str, int, int], str] = {}
        self._restored_publication: Dict[str, Dict[str, Any]] = {}
        self._last_publication_ids: Tuple[str, ...] = ()
        self._restored_results: Dict[str, Dict[str, Any]] = {}
        self._restored_view_state: Dict[str, Dict[str, Any]] = {}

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

    def _fail(self, code: Any, message: str, *, path: Optional[str] = None,
              migrated_from: Optional[int] = None,
              placeholder_page_ids: Sequence[str] = ()) -> PersistenceReceipt:
        text = code.value if isinstance(code, ErrorCode) else str(code)
        return PersistenceReceipt(
            ok=False,
            code=text,
            message=str(message),
            path=path,
            schema_version=RECIPE_SCHEMA_VERSION,
            migrated_from=migrated_from,
            placeholder_page_ids=tuple(placeholder_page_ids),
        )

    # ------------------------------------------------------------------ 页型解析
    def _providers(self) -> Tuple[Any, ...]:
        if self._disposed:
            return ()
        try:
            return tuple(self._ctx.contributions(EXT_PAGE_TYPES) or ())
        except Exception:
            return ()

    def _find_real_provider(self, page_kind: str) -> Any:
        for provider in self._providers():
            if getattr(provider, "page_kind", None) != page_kind:
                continue
            if bool(getattr(provider, "is_missing_plugin_placeholder", False)):
                continue
            return provider
        return None

    def _find_placeholder_provider(self, page_kind: str) -> Any:
        return self._placeholder_providers.get(page_kind)

    def _find_any_provider(self, page_kind: str) -> Any:
        real = self._find_real_provider(page_kind)
        if real is not None:
            return real
        return self._placeholder_providers.get(page_kind)

    @staticmethod
    def _is_placeholder(provider: Any) -> bool:
        return bool(provider is not None and getattr(provider, "is_missing_plugin_placeholder", False))

    # ------------------------------------------------------------------ 占位页型
    def ensure_placeholder(
        self,
        page_kind: str,
        *,
        owner_plugin_id: str = "",
        required_version: str = "",
    ) -> bool:
        """为缺失提供者的页型登记同名只读占位页型（同一 page_kind 至多一个）。"""
        if self._disposed or not page_kind:
            return False
        if self._find_real_provider(page_kind) is not None:
            self.remove_placeholder(page_kind)
            return False
        existing = self._placeholder_providers.get(page_kind)
        if existing is not None:
            existing.update_metadata(owner_plugin_id, required_version)
            return False
        provider = MissingPluginPlaceholderProvider(
            page_kind,
            owner_plugin_id=owner_plugin_id,
            required_version=required_version,
            ctx=self._ctx,
        )
        try:
            disposable = self._ctx.contribute(EXT_PAGE_TYPES, provider)
        except Exception as exc:
            self._log_warning(f"注册缺失插件占位页型失败 {page_kind}: {exc}")
            return False
        try:
            self._ctx.track(disposable)
        except Exception:
            pass
        self._placeholders[page_kind] = disposable
        self._placeholder_providers[page_kind] = provider
        return True

    def remove_placeholder(self, page_kind: str) -> bool:
        provider = self._placeholder_providers.pop(page_kind, None)
        disposable = self._placeholders.pop(page_kind, None)
        if disposable is not None:
            try:
                disposable.release()
            except Exception as exc:
                self._log_warning(f"释放占位页型失败 {page_kind}: {exc}")
        return provider is not None

    def placeholder_kinds(self) -> Tuple[str, ...]:
        return tuple(self._placeholder_providers.keys())

    # ------------------------------------------------------------------ 内核事件
    @staticmethod
    def _placeholder_metadata(page: Any) -> Tuple[str, str]:
        owner = str(getattr(page, "owner_plugin_id", "") or "")
        provenance = getattr(page, "provenance", None)
        params = provenance.get("params") if isinstance(provenance, Mapping) else {}
        stored = stored_envelope_dict(params)
        version = ""
        if isinstance(stored, Mapping):
            version = str(stored.get("plugin_version") or "")
        return owner, version

    def on_plugin_deactivated(self, payload: Any) -> None:
        if self._disposed or not isinstance(payload, Mapping):
            return
        plugin_id = str(payload.get("plugin_id") or "")
        if not plugin_id or plugin_id == self._plugin_id:
            return
        workspace = self._workspace()
        if workspace is None:
            return
        try:
            pages = tuple(workspace.list_pages() or ())
        except Exception:
            return
        for page in pages:
            kind = str(getattr(page, "page_kind", "") or "")
            if not kind:
                continue
            if self._find_real_provider(kind) is not None:
                continue
            owner, version = self._placeholder_metadata(page)
            self.ensure_placeholder(
                kind,
                owner_plugin_id=owner or plugin_id,
                required_version=version or "2.0.0",
            )

    def on_plugin_activated(self, payload: Any) -> None:
        if self._disposed or not isinstance(payload, Mapping):
            return
        # 无论激活/重载的是哪个插件（包括 builtin.persistence 自身），都先撤掉已有
        # 真实提供者对应的占位，再扫描工作区为仍缺提供者的页型重建占位。
        self._reconcile_placeholders()
        created = self._ensure_placeholders_for_pages()
        if created:
            self._remount_pages_for_kinds(created)

    def on_plugin_reloaded(self, payload: Any) -> None:
        self.on_plugin_activated(payload)

    def _ensure_placeholders_for_pages(self) -> List[str]:
        """扫描工作区现有页面，为缺提供者的页型登记占位；返回本次新建的页型列表。"""
        workspace = self._workspace()
        if self._disposed or workspace is None:
            return []
        try:
            pages = tuple(workspace.list_pages() or ())
        except Exception:
            return []
        created: List[str] = []
        for page in pages:
            kind = str(getattr(page, "page_kind", "") or "")
            if not kind or self._find_real_provider(kind) is not None:
                continue
            owner, version = self._placeholder_metadata(page)
            existing = self._placeholder_providers.get(kind)
            if existing is not None:
                existing.update_metadata(owner, version)
                continue
            if self.ensure_placeholder(
                kind,
                owner_plugin_id=owner,
                required_version=version or "2.0.0",
            ):
                created.append(kind)
        return created

    def _reconcile_placeholders(self) -> None:
        removed: List[str] = []
        for kind in list(self._placeholder_providers):
            if self._find_real_provider(kind) is not None:
                if self.remove_placeholder(kind):
                    removed.append(kind)
        if removed:
            self._remount_pages_for_kinds(removed)

    def _remount_pages_for_kinds(self, kinds: Sequence[str]) -> None:
        """页型提供者变化后按契约重挂视图，并保持原 slot、缩放与焦点。"""
        target_kinds = set(str(item) for item in kinds)
        workspace = self._workspace()
        if workspace is None or not target_kinds or self._disposed:
            return
        try:
            pages = tuple(workspace.list_pages() or ())
            views = list(workspace.list_views() or ())
        except Exception:
            return
        affected_page_ids = {
            str(getattr(page, "page_id", "") or "")
            for page in pages
            if str(getattr(page, "page_kind", "") or "") in target_kinds
        }
        affected = [
            view for view in views
            if getattr(view, "page_id", None) is not None
            and str(getattr(view, "page_id", "")) in affected_page_ids
        ]
        if not affected:
            return
        original_order = [str(getattr(view, "view_id", "") or "") for view in views]
        affected_ids = [str(getattr(view, "view_id", "") or "") for view in affected]
        old_to_new: Dict[str, str] = {}
        zoomed_old = next(
            (str(view.view_id) for view in views if bool(getattr(view, "is_zoomed", False))),
            None,
        )
        focused_old = next(
            (str(view.view_id) for view in views if bool(getattr(view, "is_focused", False))),
            None,
        )
        if focused_old is None:
            try:
                active = workspace.active_view()
            except Exception:
                active = None
            if active is not None:
                focused_old = str(getattr(active, "view_id", "") or "") or None
        for view_id in affected_ids:
            try:
                workspace.close_view(view_id)
            except Exception as exc:
                self._log_warning(f"重新挂载前关闭视图失败 {view_id}: {exc}")
        reopened_pages: set = set()
        for view in affected:
            page_id = str(getattr(view, "page_id", "") or "")
            if not page_id or page_id in reopened_pages:
                continue
            reopened_pages.add(page_id)
            try:
                receipt = workspace.open_page_in_new_view(page_id, activate=False)
            except Exception as exc:
                self._log_warning(f"重新挂载视图失败 {page_id}: {exc}")
                continue
            new_view_id = str(getattr(receipt, "view_id", "") or "")
            if not new_view_id:
                continue
            for old_view in affected:
                if str(getattr(old_view, "page_id", "") or "") == page_id:
                    old_to_new[str(getattr(old_view, "view_id", "") or "")] = new_view_id
                    break
        desired_order: List[str] = []
        for old_id in original_order:
            if old_id in old_to_new:
                desired_order.append(old_to_new[old_id])
            elif old_id not in affected_ids:
                desired_order.append(old_id)
        try:
            current = [
                str(getattr(view, "view_id", "") or "")
                for view in (workspace.list_views() or ())
            ]
        except Exception:
            current = []
        if len(desired_order) == len(current):
            for index, desired in enumerate(desired_order):
                if current[index] == desired:
                    continue
                try:
                    position = current.index(desired)
                except ValueError:
                    continue
                try:
                    workspace.swap_views(current[index], desired)
                except Exception as exc:
                    self._log_warning(f"恢复视图槽顺序失败 {desired}: {exc}")
                    break
                current[index], current[position] = current[position], current[index]
        if zoomed_old is not None:
            new_zoom = old_to_new.get(zoomed_old, zoomed_old)
            try:
                workspace.set_view_zoomed(new_zoom, True)
            except Exception as exc:
                self._log_warning(f"恢复视图放大状态失败 {new_zoom}: {exc}")
        else:
            try:
                current_views = list(workspace.list_views() or ())
            except Exception:
                current_views = []
            for view in current_views:
                if bool(getattr(view, "is_zoomed", False)):
                    try:
                        workspace.set_view_zoomed(str(view.view_id), False)
                    except Exception:
                        pass
        if focused_old is not None:
            new_focus = old_to_new.get(focused_old, focused_old)
            if new_focus:
                try:
                    workspace.activate_view(new_focus)
                except Exception as exc:
                    self._log_warning(f"恢复视图焦点失败 {new_focus}: {exc}")

    # ------------------------------------------------------------------ 信封构造
    def _capture_envelope_for(
        self,
        page: Any,
        provider: Any,
        *,
        page_id: Optional[str] = None,
        parent_page_id: Any = _UNSET,
    ) -> PageStateEnvelope:
        provenance = getattr(page, "provenance", None)
        provenance = provenance if isinstance(provenance, Mapping) else {}
        params = provenance.get("params") if isinstance(provenance.get("params"), Mapping) else {}
        stored = stored_envelope_dict(params)
        placeholder = self._is_placeholder(provider) or provider is None
        if stored is not None:
            header = dict(stored)
            if page_id is not None:
                header["page_id"] = str(page_id)
            elif not isinstance(header.get("page_id"), str) or not header.get("page_id"):
                header["page_id"] = str(getattr(page, "page_id", "") or "")
            if parent_page_id is not _UNSET:
                header["parent_page_id"] = parent_page_id
            if not placeholder and provider is not None:
                payload = self._serialize_payload(provider, page, params, fallback=stored.get("payload", {}))
                header["payload"] = payload
            return envelope_from_dict(header)
        if not placeholder and provider is not None:
            payload = self._serialize_payload(provider, page, params, fallback=strip_reserved_params(params))
        else:
            payload = strip_reserved_params(params)
        display_state = provenance.get("display_state")
        display_state = dict(display_state) if isinstance(display_state, Mapping) else {}
        extra_provenance = {
            str(key): copy.deepcopy(value)
            for key, value in provenance.items()
            if key not in ("params", "display_state")
        }
        source_id = getattr(page, "source_id", None)
        if source_id is not None and "source_id" not in extra_provenance:
            extra_provenance["source_id"] = str(source_id)
        resolved_page_id = str(page_id) if page_id is not None else str(getattr(page, "page_id", "") or "")
        if parent_page_id is _UNSET:
            resolved_parent = getattr(page, "parent_page_id", None)
        else:
            resolved_parent = parent_page_id
        header = {
            "page_id": resolved_page_id,
            "parent_page_id": resolved_parent,
            "page_kind": str(getattr(page, "page_kind", "") or ""),
            "owner_plugin_id": str(getattr(page, "owner_plugin_id", "") or ""),
            "plugin_version": str(getattr(provider, "plugin_version", "") or "") if provider is not None else "",
            "plugin_schema_version": int(getattr(provider, "page_schema_version", 1) or 1) if provider is not None else 1,
            "title": str(getattr(page, "title", "") or ""),
            "display_state": display_state,
            "payload": payload,
            "provenance": extra_provenance,
        }
        return envelope_from_dict(header)

    def _serialize_payload(self, provider: Any, page: Any, params: Mapping[str, Any], *, fallback: Any) -> Dict[str, Any]:
        serializer = getattr(provider, "serialize_page", None)
        if callable(serializer):
            try:
                serialized = serializer(page)
                if isinstance(serialized, Mapping):
                    return strip_reserved_params(serialized)
            except Exception as exc:
                self._log_warning(f"页型序列化失败 {getattr(page, 'page_id', '')}: {exc}")
        if isinstance(fallback, Mapping):
            return strip_reserved_params(fallback)
        return {}

    # ------------------------------------------------------------------ 契约方法
    def schema_version(self) -> int:
        return int(RECIPE_SCHEMA_VERSION)

    def capture_page_state(self, page_id: str) -> PageStateEnvelope:
        if self._disposed:
            raise BandScopeError(ErrorCode.STALE_INSTANCE, "持久化服务已停用（stale_instance）。")
        workspace = self._workspace()
        if workspace is None:
            raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "工作区服务不可用。")
        page = workspace.get_page(str(page_id))
        if page is None:
            raise BandScopeError(ErrorCode.PAGE_NOT_FOUND, f"页面不存在：{page_id}")
        kind = str(getattr(page, "page_kind", "") or "")
        provider = self._find_real_provider(kind) or self._find_placeholder_provider(kind)
        if provider is None:
            self.ensure_placeholder(kind, owner_plugin_id=str(getattr(page, "owner_plugin_id", "") or ""))
            provider = self._find_placeholder_provider(kind)
        return self._capture_envelope_for(
            page,
            provider,
            page_id=str(page_id),
            parent_page_id=getattr(page, "parent_page_id", None),
        )

    def restore_page_state(self, envelope: PageStateEnvelope) -> WorkspaceReceipt:
        if self._disposed:
            return WorkspaceReceipt(
                ok=False, code=ErrorCode.STALE_INSTANCE.value, message="持久化服务已停用（stale_instance）。"
            )
        try:
            env = envelope if isinstance(envelope, PageStateEnvelope) else envelope_from_dict(envelope)
        except RecipeLoadError as exc:
            return WorkspaceReceipt(ok=False, code=exc.code, message=exc.message)
        workspace = self._workspace()
        if workspace is None:
            return WorkspaceReceipt(
                ok=False, code=ErrorCode.INPUT_UNAVAILABLE.value, message="工作区服务不可用。"
            )
        source_id = None
        if isinstance(env.provenance, Mapping):
            raw_source = env.provenance.get("source_id")
            if isinstance(raw_source, str) and raw_source.strip():
                source_id = raw_source.strip()
        return self._restore_envelope(
            env,
            workspace,
            source_id=source_id,
            parent_page_id=env.parent_page_id,
        )

    @staticmethod
    def _remap_page_references(payload: Mapping[str, Any], page_ids: Mapping[str, str]) -> None:
        """仅改写已知来源字段，插件自定义参数及缺失页的原始载荷保持原样。"""
        analysis = payload.get("external_analysis")
        if isinstance(analysis, dict):
            ref = str(analysis.get("source_page_id") or "")
            if ref in page_ids:
                analysis["source_page_id"] = page_ids[ref]
        steps = payload.get("curve_x_crops")
        if not isinstance(steps, (list, tuple)):
            return
        for step in steps:
            if isinstance(step, dict):
                ref = str(step.get("source_page_id") or "")
                if ref in page_ids:
                    step["source_page_id"] = page_ids[ref]

    def _restore_envelope(
        self,
        env: PageStateEnvelope,
        workspace: Any,
        *,
        source_id: Optional[str],
        parent_page_id: Optional[str],
        provider: Any = None,
        page_ids: Optional[Mapping[str, str]] = None,
    ) -> WorkspaceReceipt:
        kind = str(env.page_kind)
        provider = provider or self._find_real_provider(kind) or self._find_placeholder_provider(kind)
        if provider is None:
            self.ensure_placeholder(
                kind,
                owner_plugin_id=env.owner_plugin_id,
                required_version=env.plugin_version,
            )
            provider = self._find_placeholder_provider(kind)
        if provider is None:
            return WorkspaceReceipt(
                ok=False,
                code=ErrorCode.NOT_AUTHORIZED.value,
                message="无法为页面类型建立占位页型。",
            )
        payload = copy.deepcopy(dict(env.payload))
        if self._is_placeholder(provider):
            params = copy.deepcopy(payload)
            params[MISSING_ENVELOPE_KEY] = {
                "envelope": envelope_to_dict(env),
                "source_id": source_id,
                "payload_digest": stable_digest(payload),
            }
        else:
            if page_ids:
                self._remap_page_references(payload, page_ids)
            deserialized: Any = payload
            deserializer = getattr(provider, "deserialize_page", None)
            if callable(deserializer):
                try:
                    deserialized = deserializer(copy.deepcopy(payload), int(env.plugin_schema_version))
                except Exception as exc:
                    self._log_warning(f"页型反序列化失败 {kind}: {exc}")
                    deserialized = payload
            params = copy.deepcopy(dict(deserialized)) if isinstance(deserialized, Mapping) else copy.deepcopy(payload)
            params[ENVELOPE_META_KEY] = {
                "envelope": envelope_to_dict(env),
                "source_id": source_id,
            }
        if source_id is not None:
            try:
                known = {str(item.source_id) for item in (workspace.list_sources() or ())}
            except Exception:
                known = set()
            if source_id not in known:
                source_id = None
        if parent_page_id is not None:
            try:
                parent = workspace.get_page(str(parent_page_id))
            except Exception:
                parent = None
            if parent is None or str(parent.source_id) != str(source_id):
                parent_page_id = None
        parent_page_id = str(parent_page_id) if parent_page_id is not None else None
        return workspace.create_page(
            kind,
            source_id=source_id,
            parent_page_id=parent_page_id,
            params=params,
            title=str(env.title or ""),
            open_view=False,
            activate=False,
        )

    # ------------------------------------------------------------------ 保存
    # ------------------------------------------------------------------ 可选服务与身份辅助
    @staticmethod
    def _is_denial(value: Any) -> bool:
        if not isinstance(value, Mapping) or value.get("ok") is not False:
            return False
        code = str(value.get("code") or "")
        if code in ("not_authorized", "stale_instance", "command_failed"):
            return True
        return "details" in value and "message" in value and code != "ok"

    def _call_optional(self, service: Any, method: str, *args: Any, **kwargs: Any) -> Any:
        if service is None:
            return None
        fn = getattr(service, method, None)
        if not callable(fn):
            return None
        try:
            result = fn(*args, **kwargs)
        except Exception:
            return None
        if self._is_denial(result):
            return None
        return result

    def _display_state(self) -> Any:
        return self._get_service("builtin.display_controls.state")

    def _denoise_pipeline(self) -> Any:
        return self._get_service("builtin.denoise.pipeline")

    def _canvas_state(self) -> Any:
        ext = self._get_service("builtin.canvas.state")
        if ext is not None:
            return ext
        return self._get_service(CORE_CANVAS)

    def _file_sha(self, path: str) -> Optional[str]:
        target = os.path.abspath(str(path))
        try:
            stat = os.stat(target)
            key = (target, int(stat.st_size), int(getattr(stat, "st_mtime_ns", 0) or 0))
        except Exception:
            return None
        cached = self._digest_cache.get(key)
        if cached is not None:
            return cached
        try:
            digest = file_digest(target)
        except Exception:
            return None
        self._digest_cache[key] = digest
        return digest

    def _source_file_sha(self, source: Any) -> Optional[str]:
        path = getattr(source, "file_path", None)
        if not isinstance(path, str) or not path.strip():
            return None
        return self._file_sha(path)

    @staticmethod
    def _drawing_ratio_mapping(raw: Any) -> Optional[Dict[str, float]]:
        if raw is None:
            return None
        if isinstance(raw, Mapping) and raw.get("ok") is False and "x" not in raw:
            return None
        as_mapping = getattr(raw, "as_mapping", None)
        if callable(as_mapping):
            try:
                value = as_mapping()
                if isinstance(value, Mapping):
                    return {key: float(value.get(key, 1.0)) for key in ("x", "y", "e")}
            except Exception:
                pass
        if isinstance(raw, Mapping) and all(key in raw for key in ("x", "y", "e")):
            try:
                return {key: float(raw[key]) for key in ("x", "y", "e")}
            except Exception:
                return None
        if isinstance(raw, (list, tuple)) and len(raw) == 3:
            try:
                return {"x": float(raw[0]), "y": float(raw[1]), "e": float(raw[2])}
            except Exception:
                return None
        if all(hasattr(raw, key) for key in ("x", "y", "e")):
            try:
                return {key: float(getattr(raw, key)) for key in ("x", "y", "e")}
            except Exception:
                return None
        return None

    def _drawing_spacing(
        self,
        data_service: Any,
        source_id: Optional[str],
        source_record: Any,
        ratio: Optional[Mapping[str, Any]],
    ) -> Optional[Tuple[float, float, float]]:
        shape = tuple(int(value) for value in (getattr(source_record, "shape", ()) or ()))
        if len(shape) < 3 or not source_id:
            return None
        try:
            from bandscope.core.drawing_ratio import (
                DrawingRatio,
                legacy_full_spacing,
                world_lengths,
                world_spacing,
            )
            ratio_value = DrawingRatio.from_mapping(ratio) if isinstance(ratio, Mapping) else DrawingRatio()
            default = self._call_optional(data_service, "default_drawing_ratio", source_id)
            lengths = getattr(default, "lengths", None) if default is not None else None
            if isinstance(lengths, (list, tuple)) and len(lengths) >= 3:
                return tuple(
                    float(value)
                    for value in world_spacing(shape[:3], world_lengths(ratio_value, lengths))
                )
            return tuple(float(value) for value in legacy_full_spacing(shape[:3]))
        except Exception:
            legacy = None
            try:
                from bandscope.core.drawing_ratio import legacy_full_spacing
                legacy = legacy_full_spacing(shape[:3])
            except Exception:
                legacy = None
            return tuple(float(value) for value in legacy) if legacy is not None else None

    # ------------------------------------------------------------------ 单图复现范围（G2-026）
    def _select_scope_pages(
        self, workspace: Any, target_page_id: Optional[str] = None, *, strict_target: bool = False
    ) -> Tuple[List[Any], Any]:
        pages = list(workspace.list_pages() or ())
        by_id = {str(getattr(page, "page_id", "") or ""): page for page in pages}
        target = None
        if target_page_id is not None:
            target = by_id.get(str(target_page_id))
            if target is None and strict_target:
                raise RecipeLoadError(ErrorCode.PAGE_NOT_FOUND.value, f"页面不存在：{target_page_id}")
        if target is None and not strict_target:
            try:
                target = workspace.active_page()
            except Exception:
                target = None
            if target is None:
                try:
                    active_view = workspace.active_view()
                except Exception:
                    active_view = None
                if active_view is not None and getattr(active_view, "page_id", None):
                    target = by_id.get(str(active_view.page_id))
            if target is None and pages:
                target = pages[0]
        return pages, target

    @staticmethod
    def _scope_chain(pages: Sequence[Any], target: Any) -> List[str]:
        if target is None:
            return []
        by_id = {str(getattr(page, "page_id", "") or ""): page for page in pages}
        chain: List[str] = []
        seen: set = set()
        current = target
        while current is not None:
            pid = str(getattr(current, "page_id", "") or "")
            if not pid or pid in seen:
                break
            seen.add(pid)
            chain.append(pid)
            parent = getattr(current, "parent_page_id", None)
            current = by_id.get(str(parent)) if parent is not None else None
        source_id = getattr(target, "source_id", None)
        if source_id is not None:
            source_pages = [
                page for page in pages
                if str(getattr(page, "source_id", "") or "") == str(source_id)
            ]
            root = None
            for page in source_pages:
                provenance = getattr(page, "provenance", None)
                if isinstance(provenance, Mapping) and provenance.get("root_page") is True:
                    root = page
                    break
            if root is None:
                for page in source_pages:
                    if getattr(page, "parent_page_id", None) is None:
                        root = page
                        break
            if root is None and source_pages:
                root = source_pages[0]
            root_id = str(getattr(root, "page_id", "") or "") if root is not None else ""
            if root_id and root_id not in seen:
                chain.insert(0, root_id)
        ordered = [
            str(getattr(page, "page_id", "") or "")
            for page in pages
            if str(getattr(page, "page_id", "") or "") in set(chain)
        ]
        # 保证祖先先于后代（_order_pages 也会再次排序）。
        return ordered

    def _capture_view_state(
        self,
        workspace: Any,
        chain_pages: Sequence[Any],
        runtime_to_doc: Mapping[str, str],
        view_by_page: Mapping[str, str],
        source_records: Mapping[str, Any],
        target_runtime_id: str,
        target_doc_id: str,
        source_doc_ids: Mapping[str, str],
    ) -> Dict[str, Any]:
        state_service = self._display_state()
        canvas_state = self._canvas_state()
        data_service = self._get_service(CORE_DATA)
        raw_titles = self._call_optional(canvas_state, "export_axis_title_state")
        titles_all = raw_titles if isinstance(raw_titles, list) else []
        page_states: Dict[str, Any] = {}
        top_titles: List[Dict[str, Any]] = []
        drawing_ratios: Dict[str, Any] = {}
        for page in chain_pages:
            runtime_id = str(getattr(page, "page_id", "") or "")
            doc_id = runtime_to_doc.get(runtime_id, runtime_id)
            provenance = getattr(page, "provenance", None)
            params = provenance.get("params") if isinstance(provenance, Mapping) else {}
            params = params if isinstance(params, Mapping) else {}
            view_id = view_by_page.get(runtime_id)
            style = self._call_optional(state_service, "display_style", runtime_id)
            if not isinstance(style, Mapping):
                style = params.get("display_style") if isinstance(params.get("display_style"), Mapping) else None
            colormap = self._call_optional(state_service, "colormap", runtime_id)
            if not isinstance(colormap, str) or not colormap.strip():
                colormap = str(params.get("colormap") or "magma")
            pose = None
            if view_id:
                candidate = self._call_optional(state_service, "camera_pose", view_id)
                if isinstance(candidate, Mapping) and any(key in candidate for key in ("azimuth", "elevation", "roll", "distance")):
                    try:
                        pose = {key: float(candidate[key]) for key in ("azimuth", "elevation", "roll", "distance") if candidate.get(key) is not None}
                    except Exception:
                        pose = None
            if pose is None and isinstance(params.get("camera_pose"), Mapping):
                try:
                    pose = {key: float(params["camera_pose"][key]) for key in ("azimuth", "elevation", "roll", "distance") if params["camera_pose"].get(key) is not None}
                except Exception:
                    pose = None
            rotation = None
            if view_id:
                controller = self._call_optional(state_service, "rotation", view_id)
                angle = getattr(controller, "angle", None) if controller is not None else None
                if angle is not None:
                    try:
                        rotation = float(angle)
                    except Exception:
                        rotation = None
            if rotation is None and params.get("rotation_deg") is not None:
                try:
                    rotation = float(params.get("rotation_deg") or 0.0)
                except Exception:
                    rotation = None
            flip = params.get("e_flipped")
            if flip is None and view_id:
                candidate_flip = self._call_optional(state_service, "e_flipped", runtime_id, view_id=view_id)
                if isinstance(candidate_flip, bool):
                    flip = candidate_flip
            source_id = str(getattr(page, "source_id", "") or "") or None
            source_record = source_records.get(source_id) if source_id else None
            ratio = None
            spacing = None
            if source_id:
                raw_ratio = self._call_optional(data_service, "drawing_ratio", source_id)
                ratio = self._drawing_ratio_mapping(raw_ratio)
                if ratio is None:
                    ratio = {"x": 1.0, "y": 1.0, "e": 1.0}
                spacing = self._drawing_spacing(data_service, source_id, source_record, ratio)
                doc_source_id = source_doc_ids.get(source_id, source_id)
                drawing_ratios[doc_source_id] = dict(ratio)
            limits = self._call_optional(canvas_state, "export_view_limits", view_id) if view_id else None
            view_export = self._call_optional(canvas_state, "export_view_state", view_id) if view_id else None
            titles: List[Dict[str, Any]] = []
            for record in titles_all:
                if not isinstance(record, Mapping) or str(record.get("page_id") or "") != runtime_id:
                    continue
                item = copy.deepcopy(dict(record))
                item["page_id"] = doc_id
                titles.append(plain(item))
            top_titles.extend(titles)
            try:
                style_plain = plain(copy.deepcopy(dict(style))) if isinstance(style, Mapping) else None
            except Exception:
                style_plain = None
            try:
                limits_plain = plain(copy.deepcopy(dict(limits))) if isinstance(limits, Mapping) else None
            except Exception:
                limits_plain = None
            try:
                view_export_plain = plain(copy.deepcopy(dict(view_export))) if isinstance(view_export, Mapping) else None
            except Exception:
                view_export_plain = None
            time_interval = params.get("time_interval")
            axis_interval = params.get("axis_interval")
            time_range = params.get("time_range")
            entry = {
                "page_id": doc_id,
                "view_id": str(view_id) if view_id else None,
                "display_style": style_plain,
                "colormap": str(colormap),
                "camera_pose": plain(pose) if pose else None,
                "rotation_deg": rotation,
                "e_flipped": bool(flip) if flip is not None else False,
                "z_rotated": bool(params.get("z_rotated", False)),
                "time_interval": plain(copy.deepcopy(dict(time_interval))) if isinstance(time_interval, Mapping) else None,
                "axis_interval": plain(copy.deepcopy(dict(axis_interval))) if isinstance(axis_interval, Mapping) else None,
                "axis_key": params.get("axis_key"),
                "frame_index": params.get("frame_index"),
                "time_range": list(time_range) if isinstance(time_range, (list, tuple)) else None,
                "drawing_ratio": dict(ratio) if ratio else {"x": 1.0, "y": 1.0, "e": 1.0},
                "drawing_spacing": [float(value) for value in spacing] if spacing else None,
                "axis_titles": titles,
                "limits": limits_plain,
                "view_export": view_export_plain,
            }
            page_states[doc_id] = entry
        target_entry = page_states.get(target_doc_id, {})
        target_params = {}
        for page in chain_pages:
            if str(getattr(page, "page_id", "") or "") == target_runtime_id:
                provenance = getattr(page, "provenance", None)
                target_params = provenance.get("params") if isinstance(provenance, Mapping) else {}
                break
        target_style = target_entry.get("display_style") if isinstance(target_entry.get("display_style"), Mapping) else {}
        levels = copy.deepcopy(target_style.get("levels")) if isinstance(target_style, Mapping) else None
        try:
            level_values = [float(value) for value in (levels or ())][:3]
        except (TypeError, ValueError):
            level_values = []
        levels_controls = (
            {"black": level_values[0], "gray": level_values[1], "white": level_values[2]}
            if len(level_values) == 3
            else None
        )
        target_camera = target_params.get("camera") if isinstance(target_params, Mapping) else None
        view_state = {
            "schema_version": 1,
            "target_page_id": target_doc_id or None,
            "pages": page_states,
            "drawing_ratios": drawing_ratios,
            "axis_titles": top_titles,
            "drawing_ratio": copy.deepcopy(target_entry.get("drawing_ratio") or {"x": 1.0, "y": 1.0, "e": 1.0}),
            "drawing_spacing": copy.deepcopy(target_entry.get("drawing_spacing")),
            "camera_pose": copy.deepcopy(target_entry.get("camera_pose")),
            "camera": plain(copy.deepcopy(dict(target_camera))) if isinstance(target_camera, Mapping) else None,
            "display": {"background_style": copy.deepcopy(target_entry.get("display_style"))} if target_entry.get("display_style") else None,
            "levels": levels,
            "levels_controls": levels_controls,
            "cmap": target_entry.get("colormap"),
            "locked_range": plain(copy.deepcopy(target_params.get("locked_range"))) if isinstance(target_params, Mapping) and target_params.get("locked_range") is not None else None,
            "limits": copy.deepcopy(target_entry.get("limits")),
            "render_quality": plain(copy.deepcopy(target_params.get("render_quality"))) if isinstance(target_params, Mapping) and target_params.get("render_quality") is not None else None,
            "viewport_aspect": target_params.get("viewport_aspect") if isinstance(target_params, Mapping) else None,
            "rotation_deg": target_entry.get("rotation_deg"),
            "e_flipped": target_entry.get("e_flipped"),
            "opacity_multiplier": plain(copy.deepcopy(target_params.get("opacity_multiplier"))) if isinstance(target_params, Mapping) and target_params.get("opacity_multiplier") is not None else None,
        }
        return plain(view_state)

    def _capture_environment(self, target_page: Any, runtime_to_doc: Mapping[str, str]) -> Dict[str, Any]:
        pipeline = self._denoise_pipeline()
        snapshot = self._call_optional(pipeline, "state_snapshot")
        denoise = plain(copy.deepcopy(dict(snapshot))) if isinstance(snapshot, Mapping) else {"schema_version": 1, "nodes": []}
        # 再次保存已载入的配方时，文档 ID 与当前运行时 ID 可以不同。
        if isinstance(denoise.get("pages"), dict):
            denoise["pages"] = {
                runtime_to_doc.get(pid, pid): entry for pid, entry in denoise["pages"].items()
            }
            active = denoise.get("active_page_id")
            if active in runtime_to_doc:
                denoise["active_page_id"] = runtime_to_doc[active]
            for entry in denoise["pages"].values():
                for ancestor in entry.get("locked_ancestors", ()):
                    pid = ancestor.get("page_id")
                    if pid in runtime_to_doc:
                        ancestor["page_id"] = runtime_to_doc[pid]
        nodes = denoise.get("nodes") if isinstance(denoise, Mapping) and isinstance(denoise.get("nodes"), list) else []
        rotation_angle = 0.0
        if target_page is not None:
            provenance = getattr(target_page, "provenance", None)
            params = provenance.get("params") if isinstance(provenance, Mapping) else {}
            if isinstance(params, Mapping) and params.get("rotation_deg") is not None:
                try:
                    rotation_angle = float(params.get("rotation_deg") or 0.0)
                except Exception:
                    rotation_angle = 0.0
        return plain({
            "schema_version": 1,
            "denoise": denoise,
            "denoise_controls": {"nodes": copy.deepcopy(nodes)},
            "denoise_methods": [],
            "rotation_angle": rotation_angle,
        })

    # ------------------------------------------------------------------ 保存（G2-026/027/028/029）
    def _build_document(
        self,
        workspace: Any,
        target_page_id: Optional[str] = None,
        *,
        publication: Optional[Mapping[str, Any]] = None,
        strict_target: bool = False,
        source_scope: Optional[Tuple[str, int, Tuple[str, ...]]] = None,
    ) -> Tuple[Dict[str, Any], Tuple[str, ...]]:
        """默认仅保留目标祖先链。手动保存整组时只接受文件选择前确认的同一来源。"""
        pages, target = self._select_scope_pages(workspace, target_page_id, strict_target=strict_target)
        if source_scope is None:
            chain_set = set(self._scope_chain(pages, target))
            chain_pages = [
                page for page in pages if str(getattr(page, "page_id", "") or "") in chain_set
            ]
        else:
            source_id, generation, page_ids = source_scope
            source = next((s for s in workspace.list_sources() if s.source_id == source_id), None)
            chain_pages = [p for p in pages if p.source_id == source_id]
            if (not source_id or source is None or workspace.active_source_id() != source_id
                    or source.data_generation != generation or not chain_pages
                    or tuple(p.page_id for p in chain_pages) != page_ids):
                raise RecipeLoadError(
                    ErrorCode.INPUT_UNAVAILABLE.value, "数据源或页面列表已变化，请核对后重新保存。"
                )
            chain_set = set(page_ids)
            if any(p.parent_page_id and p.parent_page_id not in chain_set for p in chain_pages):
                raise RecipeLoadError(
                    ErrorCode.INPUT_UNAVAILABLE.value, "页面依赖的父页不在当前数据源内，无法只保存本数据源。"
                )
            if target is None or target.source_id != source_id:
                target = chain_pages[0]
        runtime_to_doc: Dict[str, str] = {}
        used_doc_ids: set = set()
        page_records: List[Tuple[Any, Any, str]] = []
        for page in chain_pages:
            kind = str(getattr(page, "page_kind", "") or "")
            provider = self._find_real_provider(kind) or self._find_placeholder_provider(kind)
            if provider is None:
                self.ensure_placeholder(
                    kind,
                    owner_plugin_id=str(getattr(page, "owner_plugin_id", "") or ""),
                )
                provider = self._find_placeholder_provider(kind)
            runtime_id = str(getattr(page, "page_id", "") or "")
            provenance = getattr(page, "provenance", None)
            params = provenance.get("params") if isinstance(provenance, Mapping) else {}
            stored = stored_envelope_dict(params)
            doc_id = ""
            if isinstance(stored, Mapping):
                candidate = stored.get("page_id")
                if isinstance(candidate, str) and candidate.strip():
                    doc_id = candidate
            if not doc_id or doc_id in used_doc_ids:
                doc_id = runtime_id
            base_id = doc_id or runtime_id
            suffix = 1
            while not doc_id or doc_id in used_doc_ids:
                doc_id = f"{base_id}-{suffix}"
                suffix += 1
            runtime_to_doc[runtime_id] = doc_id
            used_doc_ids.add(doc_id)
            page_records.append((page, provider, doc_id))
        pages_payload: List[Dict[str, Any]] = []
        placeholder_ids: List[str] = []
        recipes: Dict[str, Any] = {}
        results: Dict[str, Any] = {}
        for page, provider, doc_id in page_records:
            raw_parent = getattr(page, "parent_page_id", None)
            parent_doc_id: Optional[str] = None
            if raw_parent is not None:
                parent_doc_id = runtime_to_doc.get(str(raw_parent))
            env = self._capture_envelope_for(
                page,
                provider,
                page_id=doc_id,
                parent_page_id=parent_doc_id,
            )
            page_dict = envelope_to_dict(env)
            if not self._is_placeholder(provider):
                self._remap_page_references(page_dict["payload"], runtime_to_doc)
            pages_payload.append(page_dict)
            if self._is_placeholder(provider):
                placeholder_ids.append(env.page_id)
            payload = page_dict.get("payload") if isinstance(page_dict.get("payload"), Mapping) else {}
            params_digest = stable_digest(payload)
            runtime_source_id = str(getattr(page, "source_id", "") or "") or None
            node = {
                "operation": str(getattr(page, "page_kind", "") or ""),
                "operation_version": 1,
                "source_id": runtime_source_id,
                "inputs": [str(parent_doc_id)] if parent_doc_id else [],
                "params": copy.deepcopy(dict(payload)),
                "params_digest": params_digest,
            }
            recipe_id = stable_digest(node)
            node["recipe_id"] = recipe_id
            recipes[doc_id] = plain(node)
            results[doc_id] = plain({
                "recipe_id": recipe_id,
                "params_digest": params_digest,
                "result_digest": None,
                "summary": None,
            })
        # 视图绑定（跳过空视图槽与未进入复现链的页面）
        views_payload: List[Dict[str, Any]] = []
        view_by_page: Dict[str, str] = {}
        empty_slots: List[int] = []
        focused_empty = None
        for view in workspace.list_views() or ():
            # 只记录目标链和真实空槽。范围外的页面不应在下次追加时变成虚构空槽。
            slot = len(views_payload) + len(empty_slots)
            state = getattr(view, "view_state", None)
            state_value = getattr(state, "value", state)
            if str(state_value) == "empty":
                empty_slots.append(slot)
                if getattr(view, "is_focused", False):
                    focused_empty = slot
                continue
            page_id = getattr(view, "page_id", None)
            if page_id is None:
                continue
            doc_page_id = runtime_to_doc.get(str(page_id))
            if not doc_page_id:
                continue
            view_by_page[str(page_id)] = str(view.view_id)
            views_payload.append({
                "view_id": str(view.view_id),
                "slot_index": slot,
                "view_state": "bound",
                "page_id": doc_page_id,
                "source_id": view.source_id,
                "is_focused": bool(getattr(view, "is_focused", False)),
                "is_zoomed": bool(getattr(view, "is_zoomed", False)),
            })
        # 结果摘要（画布快照，仅冻结元数据，不写入数据数组）
        canvas = self._get_service(CORE_CANVAS)
        for page, provider, doc_id in page_records:
            runtime_id = str(getattr(page, "page_id", "") or "")
            view_id = view_by_page.get(runtime_id)
            snapshot = self._call_optional(canvas, "capture_view_snapshot", view_id) if view_id else None
            if snapshot is not None:
                try:
                    array = getattr(snapshot, "array", None)
                    shape = [int(size) for size in getattr(array, "shape", ())] if array is not None else []
                    summary = {
                        "kind": str(getattr(snapshot, "kind", "") or ""),
                        "shape": shape,
                        "data_generation": int(getattr(snapshot, "data_generation", 0) or 0),
                        "has_verifiable_numeric_snapshot": False,
                    }
                    entry = results.get(doc_id)
                    if isinstance(entry, dict):
                        entry["summary"] = summary
                        entry["result_digest"] = stable_digest(summary)
                except Exception:
                    pass
        # 依赖来源：只写链上页面引用的来源；无页面的空工作区保留全部来源以兼容空快照。
        workspace_sources = list(workspace.list_sources() or ())
        if not pages:
            needed_source_ids = {str(getattr(source, "source_id", "") or "") for source in workspace_sources}
        else:
            needed_source_ids = {
                str(getattr(page, "source_id", "") or "")
                for page in chain_pages
                if getattr(page, "source_id", None) is not None
            }
        source_records_by_runtime: Dict[str, Any] = {}
        sources_payload: List[Dict[str, Any]] = []
        source_doc_ids: Dict[str, str] = {}
        scopes: Dict[str, Any] = {"schema_version": 1, "sources": {}}
        for source in workspace_sources:
            runtime_sid = str(getattr(source, "source_id", "") or "")
            if runtime_sid not in needed_source_ids:
                continue
            record = self._source_identity_record(source, include_active=True, doc_source_id=runtime_sid)
            sources_payload.append(record)
            source_records_by_runtime[runtime_sid] = source
            source_doc_ids[runtime_sid] = runtime_sid
            scopes["sources"][runtime_sid] = {
                "shape": list(record.get("shape") or []),
                "dims": list(record.get("dims") or []),
                "data_generation": int(record.get("data_generation") or 0),
            }
        target_runtime_id = str(getattr(target, "page_id", "") or "") if target is not None else ""
        target_doc_id = runtime_to_doc.get(target_runtime_id, "") if target_runtime_id else ""
        view_state = plain(self._capture_view_state(
            workspace,
            chain_pages,
            runtime_to_doc,
            view_by_page,
            source_records_by_runtime,
            target_runtime_id,
            target_doc_id,
            source_doc_ids,
        ))
        environment = self._capture_environment(target, runtime_to_doc)
        extra: Dict[str, Any] = {}
        if empty_slots:
            extra["empty_view_slots"] = empty_slots
            if focused_empty is not None:
                extra["focused_empty_slot"] = focused_empty
        if target_doc_id:
            extra["target_page_id"] = target_doc_id
        home_doc_id = ""
        if target is not None:
            source_id = getattr(target, "source_id", None)
            for page, _provider, doc_id in page_records:
                if source_id is not None and str(getattr(page, "source_id", "") or "") != str(source_id):
                    continue
                provenance = getattr(page, "provenance", None)
                if isinstance(provenance, Mapping) and provenance.get("root_page") is True:
                    home_doc_id = doc_id
                    break
            if not home_doc_id:
                for page, _provider, doc_id in page_records:
                    if source_id is not None and str(getattr(page, "source_id", "") or "") != str(source_id):
                        continue
                    if getattr(page, "parent_page_id", None) is None:
                        home_doc_id = doc_id
                        break
        if home_doc_id:
            extra["home_page_id"] = home_doc_id
        app_version = ""
        try:
            from bandscope.app_metadata import APP_VERSION
            app_version = str(APP_VERSION)
        except Exception:
            app_version = ""
        publication_payload: Dict[str, Any] = {}
        if isinstance(publication, Mapping) and publication:
            publication_payload = plain(copy.deepcopy(dict(publication)))
        document = {
            "format": RECIPE_FORMAT,
            "schema_version": int(RECIPE_SCHEMA_VERSION),
            "app_version": app_version,
            "pages": pages_payload,
            "sources": sources_payload,
            "views": views_payload,
            "recipes": recipes,
            "scopes": scopes,
            "results": results,
            "environment": environment,
            "view_state": view_state,
            "publication": publication_payload,
            "extra": extra,
        }
        from bandscope.core.view_recipe import validate_recipe_schema8
        normalized = validate_recipe_schema8(plain(document))
        normalized["state_digest"] = schema8_state_digest(normalized)
        return normalized, tuple(placeholder_ids)

    def _source_identity_record(
        self, source: Any, *, include_active: bool = False, doc_source_id: Optional[str] = None
    ) -> Dict[str, Any]:
        file_path = getattr(source, "file_path", None)
        shape = [int(value) for value in (getattr(source, "shape", ()) or ())]
        dims = [str(value) for value in (getattr(source, "dims", ()) or ())]
        layout = {"shape": shape, "dims": dims}
        sha = None
        size = None
        file_name = ""
        if isinstance(file_path, str) and file_path.strip():
            file_name = os.path.basename(file_path.replace("\\", "/"))
            try:
                stat = os.stat(file_path)
                size = int(stat.st_size)
            except Exception:
                size = None
            sha = self._file_sha(file_path)
        if not sha:
            raise RecipeLoadError(
                ErrorCode.RECIPE_INVALID.value,
                f"无法读取数据源文件以计算 SHA-256 摘要：{getattr(source, 'display_name', '')}",
            )
        content_id = recipe_digest({"sha256": sha, "layout": layout})
        record_dict: Dict[str, Any] = {
            "source_id": str(doc_source_id or getattr(source, "source_id", "") or ""),
            "display_name": str(getattr(source, "display_name", "") or ""),
            "file_name": file_name,
            "sha256": sha,
            "size": size,
            "content_id": content_id,
            "layout": layout,
            "shape": shape,
            "dims": dims,
            "is_active": bool(include_active and getattr(source, "is_active", False)),
            "data_generation": int(getattr(source, "data_generation", 0) or 0),
        }
        data_service = self._get_service(CORE_DATA)
        runtime_sid = str(getattr(source, "source_id", "") or "")
        if data_service is not None and runtime_sid and hasattr(data_service, "source_provenance"):
            try:
                prov = data_service.source_provenance(runtime_sid)
                if isinstance(prov, Mapping):
                    clean_prov = {
                        k: copy.deepcopy(v)
                        for k, v in prov.items()
                        if k not in ("file_path", "path")
                    }
                    record_dict["source_provenance"] = clean_prov
            except Exception:
                pass
        return plain(record_dict)

    def save_recipe_sidecar(
        self, image_path: str, *, page_id: Optional[str] = None
    ) -> PersistenceReceipt:
        """把当前目标页单图复现配方写到图片旁的 `.bsview.json` 旁车（recipe_export 承接）。"""
        return self.save_recipe(target_path=sidecar_path(str(image_path)), page_id=page_id)

    def save_recipe(
        self,
        target_path: Optional[str] = None,
        *,
        page_id: Optional[str] = None,
        publication: Optional[Mapping[str, Any]] = None,
    ) -> PersistenceReceipt:
        return self._save_document(target_path, page_id=page_id, publication=publication)

    def _save_document(
        self,
        target_path: Optional[str],
        *,
        page_id: Optional[str] = None,
        publication: Optional[Mapping[str, Any]] = None,
        source_scope: Optional[Tuple[str, int, Tuple[str, ...]]] = None,
    ) -> PersistenceReceipt:
        if self._disposed:
            return self._fail(ErrorCode.STALE_INSTANCE, "持久化服务已停用（stale_instance）。")
        workspace = self._workspace()
        if workspace is None:
            return self._fail(ErrorCode.INPUT_UNAVAILABLE, "工作区服务不可用，无法保存配方。")
        path = target_path
        if path is None:
            try:
                path = self._ctx.settings_store().get("last_recipe_path")
            except Exception:
                path = self._last_recipe_path
        if path is None or not str(path).strip():
            return self._fail(ErrorCode.INVALID_PARAMS, "没有给出配方保存路径。")
        try:
            document, placeholder_ids = self._build_document(
                workspace,
                page_id,
                publication=publication,
                strict_target=page_id is not None,
                source_scope=source_scope,
            )
        except RecipeLoadError as exc:
            return self._fail(exc.code, exc.message)
        except RecipeError as exc:
            return self._fail(ErrorCode.RECIPE_INVALID, str(exc))
        except Exception as exc:
            return self._fail(ErrorCode.RECIPE_INVALID, f"无法保存配方：{exc}")
        try:
            written = write_recipe_file(str(path), document)
        except RecipeLoadError as exc:
            return self._fail(exc.code, exc.message, path=str(path))
        except Exception as exc:
            return self._fail(ErrorCode.OUTPUT_VALIDATION_FAILED, f"写配方文件失败：{exc}", path=str(path))
        # An implicit subsequent single-page save must not replace a manual set.
        if source_scope is None:
            self._last_recipe_path = written
            try:
                self._ctx.settings_store().set("last_recipe_path", written)
            except Exception:
                pass
        return PersistenceReceipt(
            ok=True,
            code=ErrorCode.OK.value,
            message=f"配方已保存（{len(document['pages'])} 个页面）。",
            path=written,
            schema_version=int(RECIPE_SCHEMA_VERSION),
            migrated_from=None,
            placeholder_page_ids=placeholder_ids,
        )

    def build_view_recipe(
        self,
        page_id: Optional[str] = None,
        *,
        publication: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """构建指定页面（默认活动页）的单图复现 Schema 8 文档（供出版图快照携带）。"""
        if self._disposed:
            raise BandScopeError(ErrorCode.STALE_INSTANCE, "持久化服务已停用（stale_instance）。")
        workspace = self._workspace()
        if workspace is None:
            raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "工作区服务不可用，无法构建复现配方。")
        try:
            document, _placeholder_ids = self._build_document(
                workspace,
                page_id,
                publication=publication,
                strict_target=page_id is not None,
            )
        except RecipeLoadError as exc:
            raise BandScopeError(ErrorCode.RECIPE_INVALID, exc.message) from exc
        except BandScopeError:
            raise
        except Exception as exc:
            raise BandScopeError(ErrorCode.RECIPE_INVALID, f"无法构建复现配方：{exc}") from exc
        validate_publication(document.get("publication"))
        return plain(copy.deepcopy(document))

    def capture_view_recipe(
        self,
        page_id: Optional[str] = None,
        *,
        publication: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """`build_view_recipe` 的别名（与导出插件探测的方法名保持一致）。"""
        return self.build_view_recipe(page_id, publication=publication)

    def _remember_publications(self, records: Dict[str, Dict[str, Any]]) -> None:
        # A second recipe can open alongside the first, with new runtime IDs.
        self._restored_publication.update(records)
        self._last_publication_ids = tuple(records)

    def on_page_deleted(self, payload: Any) -> None:
        if isinstance(payload, Mapping):
            self._restored_publication.pop(str(payload.get("page_id") or ""), None)

    def restored_publication(self, page_id: Optional[str] = None) -> Dict[str, Any]:
        """按新运行时 page_id 查询出版草稿。省略 ID 时仍只返回最近一次载入的记录。"""
        if page_id is not None:
            value = self._restored_publication.get(str(page_id))
            return copy.deepcopy(dict(value)) if isinstance(value, Mapping) else {}
        recent = {key: self._restored_publication[key] for key in self._last_publication_ids
                  if key in self._restored_publication}
        return copy.deepcopy(next(iter(recent.values())) if len(recent) == 1 else recent)

    def restored_results(self, page_id: Optional[str] = None) -> Dict[str, Any]:
        """最近一次成功载入的旧版结果快照（按新运行时 page_id 查询）。"""
        if page_id is not None:
            value = self._restored_results.get(str(page_id))
            return copy.deepcopy(dict(value)) if isinstance(value, Mapping) else {}
        return copy.deepcopy(dict(self._restored_results))

    # ------------------------------------------------------------------ 载入（G2-027/030/036）
    def _load_sources(
        self,
        workspace: Any,
        shell: Any,
        sources: Sequence[Mapping[str, Any]],
    ) -> Tuple[Dict[str, Optional[str]], Optional[Tuple[str, str]]]:
        """旧式内联路径文档的兼容加载：逐条调用数据命令并保留已登记来源。"""
        mapping: Dict[str, Optional[str]] = {}
        loaded_by_path: Dict[str, str] = {}
        try:
            existing = list(workspace.list_sources() or ())
        except Exception:
            existing = []
        for item in sources:
            if not isinstance(item, Mapping):
                continue
            old_id = str(item.get("source_id") or "")
            path = item.get("path") or item.get("file_path")
            path_text = str(path) if isinstance(path, str) and path.strip() else ""
            display_name = str(item.get("display_name") or "")
            match = None
            for source in existing:
                if old_id and str(source.source_id) == old_id:
                    match = source
                    break
                if path_text and str(getattr(source, "file_path", "") or "") == path_text:
                    match = source
                    break
            if match is not None:
                if old_id:
                    mapping[old_id] = str(match.source_id)
                continue
            if path_text and path_text in loaded_by_path:
                if old_id:
                    mapping[old_id] = loaded_by_path[path_text]
                continue
            if not path_text:
                if old_id:
                    mapping[old_id] = old_id if any(str(s.source_id) == old_id for s in existing) else None
                continue
            if shell is None:
                return mapping, (ErrorCode.INPUT_UNAVAILABLE.value, "外壳服务不可用，无法加载配方数据源。")
            try:
                command_receipt = shell.execute_command(
                    "builtin.data.load_source",
                    path=path_text,
                    display_name=display_name,
                    auto_open=False,
                )
            except Exception as exc:
                return mapping, (ErrorCode.INPUT_UNAVAILABLE.value, f"加载数据源命令执行失败：{exc}")
            if command_receipt is None or not bool(_receipt_field(command_receipt, "ok", False)):
                code = str(_receipt_field(command_receipt, "code", "") or ErrorCode.INPUT_UNAVAILABLE.value)
                message = str(_receipt_field(command_receipt, "message", "") or "加载数据源命令失败。")
                return mapping, (code, message)
            result = _receipt_field(command_receipt, "result", None)
            result_ok = bool(_receipt_field(result, "ok", False)) if result is not None else False
            if not result_ok:
                code = str(_receipt_field(result, "code", "") or ErrorCode.INPUT_UNAVAILABLE.value)
                message = str(_receipt_field(result, "message", "") or "加载数据源失败。")
                return mapping, (code, message)
            new_id = _receipt_field(result, "source_id", None)
            if not new_id:
                return mapping, (ErrorCode.INPUT_UNAVAILABLE.value, "加载数据源回执缺少 source_id。")
            if old_id:
                mapping[old_id] = str(new_id)
            if path_text:
                loaded_by_path[path_text] = str(new_id)
        return mapping, None

    @staticmethod
    def _order_pages(pages: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
        by_id: Dict[str, Mapping[str, Any]] = {}
        order_input: List[str] = []
        for page in pages:
            page_id = str(page.get("page_id") or "")
            by_id[page_id] = page
            order_input.append(page_id)
        ordered: List[Mapping[str, Any]] = []
        visiting: set = set()
        visited: set = set()

        def visit(page_id: str) -> None:
            if page_id in visited:
                return
            if page_id in visiting:
                raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "页面父级关系包含循环。")
            visiting.add(page_id)
            page = by_id[page_id]
            parent = page.get("parent_page_id")
            if isinstance(parent, str) and parent in by_id and parent != page_id:
                visit(parent)
            visiting.remove(page_id)
            visited.add(page_id)
            ordered.append(page)

        for page_id in order_input:
            visit(page_id)
        return ordered

    def _precheck_pages(self, pages: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
        ordered = self._order_pages(pages)
        for raw_page in ordered:
            env = envelope_from_dict(raw_page)
            provider = self._find_real_provider(env.page_kind)
            if provider is None:
                continue
            deserializer = getattr(provider, "deserialize_page", None)
            if callable(deserializer):
                try:
                    deserializer(copy.deepcopy(dict(env.payload)), int(env.plugin_schema_version))
                except RecipeLoadError:
                    raise
                except Exception as exc:
                    raise RecipeLoadError(
                        ErrorCode.INVALID_PARAMS.value,
                        str(exc) or f"页面预检失败：{env.page_kind}",
                    ) from exc
        return ordered

    @staticmethod
    def _matches_reader_source(data: Any, source_id: str, expected: Mapping[str, Any]) -> bool:
        """文件相同仍须核对读取条件。旧配方缺版本时走重开，不借已打开的源。"""
        try:
            actual = data.source_provenance(source_id)
        except Exception:
            return False
        if not isinstance(actual, Mapping):
            return False
        for key in ("reader_id", "reader_version", "dataset_key"):
            if not expected.get(key) or actual.get(key) != expected[key]:
                return False
        if recipe_digest(actual.get("reader_params", {})) != recipe_digest(expected.get("reader_params", {})):
            return False
        return all(
            not expected.get(key) or plain(actual.get(key)) == plain(expected[key])
            for key in ("file_digest", "shape", "axis_signatures")
        )

    def _derived_candidate(self, file_name, expected_sha, expected_prov):
        """Only consider a direct child of the current derived root. Never scan a drive."""
        if not expected_sha or not file_name.lower().endswith(".npz"):
            return None
        if any(char in file_name for char in ("/", "\\", ":", "\0")):
            return None
        if expected_prov and expected_prov.get("reader_id") != "builtin.data:npz":
            return None
        storage = self._get_service("kernel.storage_paths")
        if storage is None:
            return None
        try:
            root = Path(storage.path("derived"))
            candidate = root / file_name
            if not candidate.is_file() or candidate.is_symlink():
                return None
            if candidate.resolve(strict=True).parent != root.resolve(strict=True):
                return None
            # Recompute even when size and mtime happen to match an old cache entry.
            if file_digest(candidate) == expected_sha:
                return str(candidate)
        except (OSError, ValueError, RecipeError, RuntimeError):
            pass  # An unavailable managed directory must not block manual relocation.
        return None

    def _resolve_recipe_sources(
        self,
        workspace: Any,
        document: Mapping[str, Any],
        source_path: str,
        *,
        relocate: Optional[Any] = None,
        relocate_paths: Optional[Mapping[str, Any]] = None,
        migrated_from: Optional[int] = None,
    ) -> Tuple[Dict[str, Dict[str, Any]], Optional[Tuple[str, str]]]:
        resolved: Dict[str, Dict[str, Any]] = {}
        try:
            existing = list(workspace.list_sources() or ())
        except Exception:
            existing = []
        recipe_dir = os.path.dirname(os.path.abspath(str(source_path)))
        for index, item in enumerate(document.get("sources") or ()):
            if not isinstance(item, Mapping):
                continue
            old_id = str(item.get("source_id") or "").strip() or f"source-{index}"
            expected_sha = str(item.get("sha256") or "").strip() or None
            display_name = str(item.get("display_name") or "")
            file_name = str(item.get("file_name") or "").strip()
            layout = item.get("layout") if isinstance(item.get("layout"), Mapping) else {}
            raw_shape = item.get("shape") or layout.get("shape") or ()
            try:
                shape = [int(value) for value in raw_shape]
            except (TypeError, ValueError):
                shape = []
            raw_dims = item.get("dims") or layout.get("dims") or ()
            try:
                dims = [str(value) for value in raw_dims]
            except (TypeError, ValueError):
                dims = []
            is_active = bool(item.get("is_active"))
            content_id = str(item.get("content_id") or "").strip()
            expected_prov = (
                dict(item.get("source_provenance"))
                if isinstance(item.get("source_provenance"), Mapping)
                else None
            )
            data_service = self._get_service(CORE_DATA)
            match = None
            if expected_sha:
                for source in existing:
                    sha = self._source_file_sha(source)
                    if sha != expected_sha:
                        continue
                    source_shape = [int(value) for value in (getattr(source, "shape", ()) or ())]
                    if shape and source_shape and source_shape != shape:
                        continue
                    if expected_prov is not None and not self._matches_reader_source(
                        data_service, str(source.source_id), expected_prov
                    ):
                        continue
                    match = source
                    break
            if match is not None:
                resolved[old_id] = {
                    "source_id": str(match.source_id),
                    "path": None,
                    "display_name": display_name,
                    "shape": shape,
                    "dims": dims,
                    "is_active": is_active,
                    "sha256": expected_sha,
                    "file_name": file_name,
                    "source_provenance": expected_prov,
                }
                continue
            candidate_paths: List[str] = []
            keys = [old_id]
            if content_id:
                keys.append(content_id)
            if file_name:
                keys.append(file_name)
            if isinstance(relocate_paths, Mapping):
                for key in keys:
                    value = relocate_paths.get(key)
                    if isinstance(value, str) and value.strip():
                        candidate_paths.append(value.strip())
            if file_name:
                beside = os.path.join(recipe_dir, os.path.basename(file_name.replace("\\", "/")))
                if os.path.isfile(beside):
                    candidate_paths.append(beside)
            inline = item.get("path") or item.get("file_path")
            if isinstance(inline, str) and inline.strip() and os.path.isfile(inline):
                candidate_paths.append(inline)
            seen_paths: set = set()
            unique_candidates: List[str] = []
            for candidate in candidate_paths:
                key = os.path.abspath(candidate)
                if key in seen_paths:
                    continue
                seen_paths.add(key)
                unique_candidates.append(key)
            chosen = None
            mismatch = False
            for candidate in unique_candidates:
                if not os.path.isfile(candidate):
                    continue
                if not expected_sha:
                    continue
                if self._file_sha(candidate) == expected_sha:
                    chosen = candidate
                    break
                mismatch = True
            if chosen is None:
                chosen = self._derived_candidate(file_name, expected_sha, expected_prov)
            if chosen is None and callable(relocate):
                try:
                    proposed = relocate({
                        "source_id": old_id,
                        "content_id": content_id,
                        "file_name": file_name,
                        "display_name": display_name,
                        "sha256": expected_sha,
                        "reason": "mismatch" if mismatch else "missing",
                    })
                except Exception as exc:
                    return resolved, (ErrorCode.RECIPE_INVALID.value, f"重定位数据源失败：{exc}")
                if isinstance(proposed, str) and proposed.strip():
                    candidate = os.path.abspath(proposed.strip())
                    if not os.path.isfile(candidate):
                        return resolved, (
                            ErrorCode.SOURCE_NOT_FOUND.value,
                            f"所选数据文件不存在：{proposed}",
                        )
                    if not expected_sha:
                        return resolved, (
                            ErrorCode.RECIPE_INVALID.value,
                            "数据来源缺少 SHA-256 摘要，无法校验。",
                        )
                    if self._file_sha(candidate) != expected_sha:
                        return resolved, (
                            ErrorCode.RECIPE_INVALID.value,
                            "所选数据的 SHA-256 与配方记录不一致，未新增数据源。",
                        )
                    chosen = candidate
            if chosen is None:
                # 旧版迁移文档的真实兼容测试来源可能只记录了旧身份摘要；保留
                # 已有活动源作为旧格式的等价恢复回退，不改变现场。
                if migrated_from is not None and not unique_candidates and not mismatch:
                    active_id = None
                    try:
                        active_id = workspace.active_source_id()
                    except Exception:
                        active_id = None
                    if active_id and any(str(source.source_id) == str(active_id) for source in existing):
                        resolved[old_id] = {
                            "source_id": str(active_id),
                            "path": None,
                            "display_name": display_name,
                            "shape": shape,
                            "dims": dims,
                            "is_active": is_active,
                            "sha256": expected_sha,
                            "file_name": file_name,
                        }
                        continue
                if mismatch:
                    return resolved, (
                        ErrorCode.RECIPE_INVALID.value,
                        "原始数据的 SHA-256 与配方记录不一致，未新增数据源。",
                    )
                if not expected_sha:
                    return resolved, (
                        ErrorCode.RECIPE_INVALID.value,
                        f"数据来源缺少 SHA-256 摘要，无法校验：{display_name or file_name or old_id}",
                    )
                return resolved, (
                    ErrorCode.SOURCE_NOT_FOUND.value,
                    f"找不到配方所需的数据源“{display_name or file_name or old_id}”，请重新定位原始数据文件。",
                )
            resolved[old_id] = {
                "source_id": None,
                "path": chosen,
                "display_name": display_name,
                "shape": shape,
                "dims": dims,
                "is_active": is_active,
                "sha256": expected_sha,
                "file_name": file_name,
                "source_provenance": expected_prov,
            }
        return resolved, None

    def _unload_source_ids(self, shell: Any, source_ids: Sequence[str]) -> None:
        if shell is None:
            return
        for source_id in reversed(list(source_ids)):
            try:
                shell.execute_command("builtin.data.unload_source", source_id=str(source_id))
            except Exception:
                pass

    def _restore_drawing_ratio(
        self,
        shell: Any,
        source_id: Optional[str],
        ratio: Any,
        *,
        force: bool = False,
    ) -> bool:
        if not source_id or shell is None or ratio is None:
            return False
        mapping = self._drawing_ratio_mapping(ratio)
        if mapping is None:
            return False
        if not force and all(abs(float(mapping.get(key, 1.0)) - 1.0) <= 1e-9 for key in ("x", "y", "e")):
            return True
        try:
            receipt = shell.execute_command(
                "builtin.data.set_drawing_ratio",
                source_id=str(source_id),
                ratio=dict(mapping),
            )
        except Exception:
            return False
        if not bool(getattr(receipt, "ok", False)):
            return False
        result = getattr(receipt, "result", None)
        if result is not None and hasattr(result, "ok"):
            return bool(getattr(result, "ok", False))
        return True

    def _create_document_pages(
        self,
        workspace: Any,
        ordered_pages: Sequence[Mapping[str, Any]],
        source_map: Mapping[str, Optional[str]],
        active_source_id: Optional[str],
    ) -> Tuple[Dict[str, Any], Optional[Tuple[str, str]]]:
        page_map: Dict[str, str] = {}
        created_ids: List[str] = []
        placeholder_ids: List[str] = []
        preexisting_placeholder_kinds = set(self._placeholder_providers)
        added_placeholder_kinds: List[str] = []
        state = {
            "page_map": page_map,
            "created_ids": created_ids,
            "placeholder_ids": placeholder_ids,
            "added_placeholder_kinds": added_placeholder_kinds,
        }
        try:
            for raw_page in ordered_pages:
                env = envelope_from_dict(raw_page)
                provider = self._find_real_provider(env.page_kind)
                if provider is None:
                    if self.ensure_placeholder(
                        env.page_kind,
                        owner_plugin_id=env.owner_plugin_id,
                        required_version=env.plugin_version,
                    ):
                        if env.page_kind not in preexisting_placeholder_kinds:
                            added_placeholder_kinds.append(env.page_kind)
                    provider = self._find_placeholder_provider(env.page_kind)
                    placeholder_ids.append(env.page_id)
                original_source = None
                if isinstance(env.provenance, Mapping):
                    candidate = env.provenance.get("source_id")
                    if isinstance(candidate, str) and candidate.strip():
                        original_source = candidate.strip()
                resolved_source: Optional[str] = None
                if original_source is not None:
                    resolved_source = source_map.get(original_source)
                    if resolved_source is None and not source_map:
                        known = {str(item.source_id) for item in (workspace.list_sources() or ())}
                        if original_source in known:
                            resolved_source = original_source
                    if resolved_source is None:
                        resolved_source = active_source_id
                elif not self._is_placeholder(provider) and getattr(provider, "requires_source", True):
                    # A standalone page must stay independent when a recipe is
                    # appended to a workspace that happens to have a source.
                    resolved_source = active_source_id
                parent_new = None
                if env.parent_page_id is not None:
                    parent_new = page_map.get(str(env.parent_page_id))
                receipt = self._restore_envelope(
                    env,
                    workspace,
                    source_id=resolved_source,
                    parent_page_id=parent_new,
                    provider=provider,
                    page_ids=page_map,
                )
                if not bool(getattr(receipt, "ok", False)):
                    code = str(getattr(receipt, "code", "") or ErrorCode.RECIPE_INVALID.value)
                    message = str(getattr(receipt, "message", "") or "恢复页面失败。")
                    return state, (code, message)
                new_page_id = str(getattr(receipt, "page_id", "") or "")
                if new_page_id:
                    page_map[env.page_id] = new_page_id
                    created_ids.append(new_page_id)
            return state, None
        except RecipeLoadError as exc:
            return state, (exc.code, exc.message)
        except Exception as exc:
            return state, (ErrorCode.RECIPE_INVALID.value, f"恢复页面失败：{exc}")

    def _legacy_display_style(self, view_state: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        try:
            from bandscope.core.display_style import (
                INDEPENDENT_MODE,
                legacy_display_style,
                looks_like_display_style,
                new_display_style,
                resolved_display_style,
                with_display_mode,
            )
        except Exception:
            return None
        display = view_state.get("display") if isinstance(view_state.get("display"), Mapping) else {}
        background = display.get("background_style") if isinstance(display, Mapping) else None
        if isinstance(background, Mapping) and looks_like_display_style(background):
            try:
                candidate = copy.deepcopy(dict(background))
                if candidate.get("display_mode") != INDEPENDENT_MODE:
                    candidate = with_display_mode(candidate, INDEPENDENT_MODE)
                return plain(resolved_display_style(candidate))
            except Exception:
                pass
        levels = view_state.get("levels")
        controls = view_state.get("levels_controls")
        if isinstance(controls, Mapping):
            levels = [controls.get("black", 0.0), controls.get("gray", 50.0), controls.get("white", 100.0)]
        if not (isinstance(levels, (list, tuple)) and len(levels) == 3):
            levels = (0.0, 50.0, 100.0)
        try:
            levels = [float(value) for value in levels]
        except (TypeError, ValueError):
            levels = [0.0, 50.0, 100.0]
        mode = str(view_state.get("opacity_mode") or "线性")
        try:
            style = legacy_display_style(levels, mode)
            if style.get("display_mode") != INDEPENDENT_MODE:
                style = with_display_mode(dict(style), INDEPENDENT_MODE)
            return plain(resolved_display_style(dict(style)))
        except Exception:
            try:
                return plain(resolved_display_style(new_display_style(tuple(levels))))
            except Exception:
                return None

    @staticmethod
    def _legacy_camera_pose(view_state: Mapping[str, Any]) -> Optional[Dict[str, float]]:
        raw = view_state.get("camera_pose")
        if isinstance(raw, Mapping):
            try:
                values = {key: float(raw[key]) for key in ("azimuth", "elevation", "roll", "distance") if raw.get(key) is not None}
                if len(values) == 4:
                    return values
            except (TypeError, ValueError):
                pass
        camera = view_state.get("camera")
        if isinstance(camera, Mapping):
            try:
                from bandscope.core.camera_pose import pose_from_vectors
                position = camera.get("position")
                focal = camera.get("focal_point")
                up = camera.get("view_up", camera.get("up"))
                if position is not None and focal is not None and up is not None:
                    pose = pose_from_vectors(position, focal, up)
                    return {
                        "azimuth": float(pose.azimuth),
                        "elevation": float(pose.elevation),
                        "roll": float(pose.roll),
                        "distance": float(pose.distance),
                    }
            except Exception:
                pass
        return None

    @staticmethod
    def _legacy_control_updates(params: Mapping[str, Any]) -> Dict[str, Any]:
        updates: Dict[str, Any] = {}
        control = params.get("control_state") if isinstance(params.get("control_state"), Mapping) else {}
        image = control.get("image") if isinstance(control.get("image"), Mapping) else {}
        data_process = control.get("data_process") if isinstance(control.get("data_process"), Mapping) else {}
        low = data_process.get("s_t_low")
        high = data_process.get("s_t_up")
        if isinstance(low, Mapping):
            low = low.get("value")
        if isinstance(high, Mapping):
            high = high.get("value")
        if low is not None and high is not None:
            try:
                low_i, high_i = int(low), int(high)
                if low_i != high_i:
                    updates["time_range"] = [low_i, high_i]
                    updates["frame_index"] = None
            except (TypeError, ValueError):
                pass
        if "time_range" not in updates:
            slider = image.get("slider_time")
            value = slider.get("value") if isinstance(slider, Mapping) else None
            if value is not None:
                try:
                    updates["frame_index"] = int(value)
                    updates["time_range"] = None
                except (TypeError, ValueError):
                    pass
        if image.get("rotation_angle") is not None:
            try:
                updates["rotation_deg"] = float(image.get("rotation_angle") or 0.0)
            except (TypeError, ValueError):
                pass
        if "switch_flip" in image:
            updates["e_flipped"] = bool(image.get("switch_flip"))
        return updates

    def _restore_axis_title_records(
        self, records: Sequence[Mapping[str, Any]], page_map: Mapping[str, str]
    ) -> List[Dict[str, Any]]:
        merged: Dict[Tuple[str, str, Tuple[str, ...]], Dict[str, Any]] = {}
        for record in records or ():
            if not isinstance(record, Mapping):
                continue
            old_page = str(record.get("page_id") or "")
            new_page = page_map.get(old_page)
            if not new_page:
                continue
            item = copy.deepcopy(dict(record))
            item["page_id"] = new_page
            axes = tuple(str(axis) for axis in (item.get("axes") or ()))
            key = (new_page, str(item.get("view") or ""), axes)
            merged[key] = item
        return list(merged.values())

    def _apply_restored_state(
        self,
        workspace: Any,
        document: Mapping[str, Any],
        page_map: Mapping[str, str],
        source_map: Mapping[str, Optional[str]],
        target_new: Optional[str],
        *,
        legacy: Optional[Mapping[str, Any]] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        restored_publication: Dict[str, Any] = {}
        restored_results: Dict[str, Any] = {}
        shell = self._get_service(CORE_SHELL)
        state_service = self._display_state()
        canvas_state = self._canvas_state()
        data_service = self._get_service(CORE_DATA)
        try:
            views = list(workspace.list_views() or ())
        except Exception:
            views = []
        view_by_page = {
            str(getattr(view, "page_id", "") or ""): str(getattr(view, "view_id", "") or "")
            for view in views
            if getattr(view, "page_id", None) is not None
        }
        view_state = document.get("view_state") if isinstance(document.get("view_state"), Mapping) else {}
        pages_state = view_state.get("pages") if isinstance(view_state.get("pages"), Mapping) else {}
        title_records: List[Mapping[str, Any]] = []
        for old_page_id, entry in pages_state.items():
            if not isinstance(entry, Mapping):
                continue
            new_page_id = page_map.get(str(old_page_id))
            if not new_page_id:
                continue
            page = workspace.get_page(new_page_id)
            provenance = getattr(page, "provenance", None) if page is not None else None
            params = provenance.get("params") if isinstance(provenance, Mapping) else {}
            params = params if isinstance(params, Mapping) else {}
            view_id = view_by_page.get(new_page_id)
            self._call_optional(
                state_service, "load_page_state", new_page_id, params, view_id=view_id
            )
            if view_id and isinstance(entry.get("view_export"), Mapping):
                self._call_optional(
                    canvas_state, "restore_view_state", view_id, entry.get("view_export")
                )
            pose = entry.get("camera_pose")
            if view_id and isinstance(pose, Mapping):
                pose_copy = copy.deepcopy(dict(pose))
                self._call_optional(canvas_state, "set_view_camera_pose", view_id, pose_copy)
                # 不依赖页面参数写回：同步显示卡片内存态（鼠标相机复现）。
                self._call_optional(
                    state_service, "sync_camera_pose_from_canvas", view_id, pose_copy
                )
            if view_id and entry.get("rotation_deg") is not None:
                self._call_optional(state_service, "restore_rotation", view_id, entry.get("rotation_deg"))
            if entry.get("e_flipped") is not None:
                self._call_optional(
                    state_service,
                    "restore_e_flipped",
                    bool(entry.get("e_flipped")),
                    page_id=new_page_id,
                    view_id=view_id,
                )
            if view_id and entry.get("limits"):
                self._call_optional(
                    canvas_state, "restore_view_limits", view_id, entry.get("limits")
                )
            if entry.get("axis_titles"):
                title_records.extend(entry.get("axis_titles") or ())
        top_titles = view_state.get("axis_titles")
        if isinstance(top_titles, list) and top_titles:
            title_records.extend(item for item in top_titles if isinstance(item, Mapping))
        remapped_titles = self._restore_axis_title_records(title_records, page_map)
        if remapped_titles:
            self._call_optional(canvas_state, "restore_axis_title_state", remapped_titles, replace=False)
        # 绘制比例（按来源记录）
        drawing_ratios = view_state.get("drawing_ratios")
        if isinstance(drawing_ratios, Mapping):
            for old_sid, ratio in drawing_ratios.items():
                new_sid = source_map.get(str(old_sid)) if source_map else str(old_sid)
                self._restore_drawing_ratio(shell, new_sid, ratio)
        else:
            target_page = workspace.get_page(target_new) if target_new else None
            source_id = getattr(target_page, "source_id", None) if target_page is not None else None
            if source_id and isinstance(view_state.get("drawing_ratio"), Mapping):
                self._restore_drawing_ratio(shell, str(source_id), view_state.get("drawing_ratio"))
        # 新版结果摘要
        results = document.get("results")
        if isinstance(results, Mapping):
            for old_pid, saved in results.items():
                new_pid = page_map.get(str(old_pid))
                if not new_pid or not isinstance(saved, Mapping):
                    continue
                restored_results[new_pid] = plain(copy.deepcopy(dict(saved)))
        publication = document.get("publication")
        if isinstance(publication, Mapping) and publication and target_new:
            restored_publication[target_new] = plain(copy.deepcopy(dict(publication)))
        # 旧 Schema 1–7 迁移恢复
        if isinstance(legacy, Mapping):
            legacy_view = legacy.get("view_state") if isinstance(legacy.get("view_state"), Mapping) else {}
            legacy_target_old = legacy.get("target_page_id")
            legacy_target_new = page_map.get(str(legacy_target_old)) if legacy_target_old is not None else target_new
            legacy_target_page = workspace.get_page(legacy_target_new) if legacy_target_new else None
            legacy_view_id = view_by_page.get(str(legacy_target_new)) if legacy_target_new else None
            legacy_params = {}
            if legacy_target_page is not None:
                provenance = getattr(legacy_target_page, "provenance", None)
                legacy_params = provenance.get("params") if isinstance(provenance, Mapping) else {}
                legacy_params = legacy_params if isinstance(legacy_params, Mapping) else {}
            updates: Dict[str, Any] = {}
            style = self._legacy_display_style(legacy_view)
            if isinstance(style, Mapping):
                updates["display_style"] = copy.deepcopy(dict(style))
            cmap = legacy_view.get("cmap") or legacy_view.get("colormap")
            if isinstance(cmap, str) and cmap.strip():
                updates["colormap"] = cmap.strip()
            pose = self._legacy_camera_pose(legacy_view)
            if pose:
                updates["camera_pose"] = dict(pose)
            updates.update(self._legacy_control_updates(legacy_params))
            if updates and legacy_target_new:
                try:
                    workspace.update_page_params(legacy_target_new, updates, recompute=False)
                    merged = dict(legacy_params)
                    merged.update(updates)
                    self._call_optional(
                        state_service, "load_page_state", legacy_target_new, merged, view_id=legacy_view_id
                    )
                except Exception:
                    pass
            if pose and legacy_view_id:
                self._call_optional(
                    canvas_state, "set_view_camera_pose", legacy_view_id, dict(pose)
                )
                self._call_optional(
                    state_service, "sync_camera_pose_from_canvas", legacy_view_id, dict(pose)
                )
            if legacy_view_id and isinstance(legacy_view.get("limits"), Mapping):
                self._call_optional(
                    canvas_state, "restore_view_limits", legacy_view_id, legacy_view.get("limits")
                )
            legacy_titles = legacy_view.get("axis_titles")
            if isinstance(legacy_titles, list) and legacy_titles:
                remapped = self._restore_axis_title_records(legacy_titles, page_map)
                if remapped:
                    self._call_optional(canvas_state, "restore_axis_title_state", remapped, replace=False)
            legacy_ratio = legacy_view.get("drawing_ratio")
            legacy_source_id = None
            if legacy_target_new:
                target_source = getattr(legacy_target_page, "source_id", None) if legacy_target_page is not None else None
                if target_source is not None:
                    legacy_source_id = str(target_source)
            if legacy_ratio is not None and legacy_source_id:
                self._restore_drawing_ratio(shell, legacy_source_id, legacy_ratio, force=True)
            legacy_results = legacy.get("results")
            if isinstance(legacy_results, Mapping):
                for old_pid, saved in legacy_results.items():
                    new_pid = page_map.get(str(old_pid))
                    if not new_pid or not isinstance(saved, Mapping):
                        continue
                    restored_results[new_pid] = plain(copy.deepcopy(dict(saved)))
            legacy_publication = legacy.get("publication")
            if isinstance(legacy_publication, Mapping) and legacy_publication and legacy_target_new:
                restored_publication[str(legacy_target_new)] = plain(copy.deepcopy(dict(legacy_publication)))
        return restored_publication, restored_results

    def _apply_denoise_from_environment(
        self,
        environment: Mapping[str, Any],
        *,
        legacy: Optional[Mapping[str, Any]] = None,
        page_map: Optional[Mapping[str, str]] = None,
        root_page_id: Optional[str] = None,
    ) -> bool:
        pipeline = self._denoise_pipeline()
        if pipeline is None:
            return False

        def _invoke_restore(snap: Mapping[str, Any]) -> bool:
            try:
                pipeline.restore_state(
                    copy.deepcopy(dict(snap)),
                    page_id_map=page_map,
                    root_page_id=root_page_id,
                )
                return True
            except TypeError:
                try:
                    pipeline.restore_state(copy.deepcopy(dict(snap)))
                    return True
                except Exception:
                    return False
            except Exception:
                return False

        nodes: Optional[List[Any]] = None
        if isinstance(legacy, Mapping):
            legacy_environment = legacy.get("environment") if isinstance(legacy.get("environment"), Mapping) else {}
            controls = legacy_environment.get("denoise_controls")
            if isinstance(controls, Mapping) and isinstance(controls.get("nodes"), list):
                nodes = copy.deepcopy(list(controls.get("nodes") or ()))
            else:
                methods = legacy_environment.get("denoise_methods")
                if isinstance(methods, list) and methods:
                    nodes = []
                    for index, method in enumerate(methods):
                        if not isinstance(method, Mapping):
                            continue
                        node = copy.deepcopy(dict(method))
                        node.setdefault("id", str(node.get("id") or f"legacy-node-{index}"))
                        node.setdefault("label", str(node.get("label") or node.get("method") or ""))
                        node.setdefault("params", copy.deepcopy(dict(node.get("params") or {})))
                        node.setdefault("enabled", True)
                        nodes.append(node)
            if nodes:
                snapshot = {"schema_version": 1, "nodes": nodes}
                return _invoke_restore(snapshot)
            return False
        snapshot = environment.get("denoise") if isinstance(environment.get("denoise"), Mapping) else None
        if not isinstance(snapshot, Mapping):
            controls = environment.get("denoise_controls")
            if isinstance(controls, Mapping) and isinstance(controls.get("nodes"), list):
                snapshot = {"schema_version": 1, "nodes": copy.deepcopy(list(controls.get("nodes") or ()))}
        if isinstance(snapshot, Mapping):
            has_v2_pages = isinstance(snapshot.get("pages"), Mapping) and bool(snapshot.get("pages"))
            raw_nodes = snapshot.get("nodes")
            if has_v2_pages or (isinstance(raw_nodes, list) and raw_nodes):
                return _invoke_restore(snapshot)
        return False

    def _restore_views_and_focus(
        self,
        workspace: Any,
        document: Mapping[str, Any],
        page_map: Mapping[str, str],
    ) -> Tuple[List[str], Optional[str]]:
        extra = document.get("extra") if isinstance(document.get("extra"), Mapping) else {}
        target_original = extra.get("target_page_id") if isinstance(extra, Mapping) else None
        target_new = page_map.get(str(target_original)) if target_original is not None else None
        # 视图挂载会立即计算曲线。先恢复已提交的去噪和锁定的祖先链，
        # 让首次绘图与后续重算都按同样的顺序执行去噪和裁剪。
        environment = document.get("environment") if isinstance(document.get("environment"), Mapping) else {}
        legacy = extra.get("legacy_document") if isinstance(extra.get("legacy_document"), Mapping) else None
        root_pid = target_new
        for mapped_pid in page_map.values():
            rec = workspace.get_page(mapped_pid)
            if rec is not None and getattr(rec, "parent_page_id", None) is None:
                root_pid = str(mapped_pid)
                break
        self._apply_denoise_from_environment(
            environment, legacy=legacy, page_map=page_map, root_page_id=root_pid
        )
        opened_pages, _ = self._restore_views(workspace, document, page_map)
        return opened_pages, target_new

    def _restore_active_source(
        self,
        workspace: Any,
        document: Mapping[str, Any],
        source_map: Mapping[str, Optional[str]],
        *,
        migrated_from: Optional[int] = None,
    ) -> Optional[str]:
        desired_active = self._desired_active_source(document, source_map)
        if desired_active is None and migrated_from is not None:
            extra = document.get("extra") if isinstance(document.get("extra"), Mapping) else {}
            legacy = extra.get("legacy_document") if isinstance(extra.get("legacy_document"), Mapping) else {}
            primary = legacy.get("primary_source_id")
            if primary is not None:
                desired_active = source_map.get(str(primary))
        if desired_active is not None:
            try:
                if str(workspace.active_source_id() or "") != str(desired_active):
                    workspace.switch_source(str(desired_active))
            except Exception as exc:
                self._log_warning(f"恢复活动数据源失败 {desired_active}: {exc}")
        return desired_active

    def _load_recipe_compat(
        self,
        workspace: Any,
        shell: Any,
        document: Mapping[str, Any],
        source_path: str,
        migrated_from: Optional[int],
    ) -> PersistenceReceipt:
        source_map, source_error = self._load_sources(
            workspace, shell, document.get("sources") or ()
        )
        if source_error is not None:
            code, message = source_error
            return self._fail(code, message, path=str(source_path), migrated_from=migrated_from)
        try:
            ordered_pages = self._order_pages(document.get("pages") or ())
        except RecipeLoadError as exc:
            return self._fail(exc.code, exc.message, path=str(source_path), migrated_from=migrated_from)
        try:
            active_source_id = workspace.active_source_id()
        except Exception:
            active_source_id = None
        state, error = self._create_document_pages(
            workspace, ordered_pages, source_map, active_source_id
        )
        if error is not None:
            code, message = error
            self._rollback_load(
                workspace,
                state.get("created_ids") or (),
                state.get("added_placeholder_kinds") or (),
            )
            return self._fail(
                code,
                message,
                path=str(source_path),
                migrated_from=migrated_from,
                placeholder_page_ids=state.get("placeholder_ids") or (),
            )
        page_map = state.get("page_map") or {}
        try:
            self._restore_views_and_focus(workspace, document, page_map)
        except RecipeLoadError as exc:
            self._rollback_load(workspace, state["created_ids"], state["added_placeholder_kinds"])
            return self._fail(exc.code, exc.message, path=str(source_path), migrated_from=migrated_from)
        self._restore_active_source(workspace, document, source_map, migrated_from=migrated_from)
        extra = document.get("extra") if isinstance(document.get("extra"), Mapping) else {}
        legacy = extra.get("legacy_document") if isinstance(extra.get("legacy_document"), Mapping) else None
        target_new = page_map.get(str(extra.get("target_page_id"))) if extra.get("target_page_id") is not None else None
        restored_publication, restored_results = self._apply_restored_state(
            workspace, document, page_map, source_map, target_new, legacy=legacy
        )
        self._remember_publications(restored_publication)
        self._restored_results = restored_results
        placeholder_ids = state.get("placeholder_ids") or []
        message = f"配方已载入（{len(page_map)} 个页面，{len(placeholder_ids)} 个缺失插件占位）。"
        return PersistenceReceipt(
            ok=True,
            code=ErrorCode.OK.value,
            message=message,
            path=str(source_path),
            schema_version=int(RECIPE_SCHEMA_VERSION),
            migrated_from=migrated_from,
            placeholder_page_ids=tuple(placeholder_ids),
        )

    def _load_recipe_transaction(
        self,
        workspace: Any,
        shell: Any,
        document: Mapping[str, Any],
        source_path: str,
        migrated_from: Optional[int],
        *,
        relocate: Optional[Any] = None,
        relocate_paths: Optional[Mapping[str, Any]] = None,
    ) -> PersistenceReceipt:
        # 1. 来源定位与摘要校验（隔离预检，不修改工作区）
        resolved, source_error = self._resolve_recipe_sources(
            workspace,
            document,
            source_path,
            relocate=relocate,
            relocate_paths=relocate_paths,
            migrated_from=migrated_from,
        )
        if source_error is not None:
            code, message = source_error
            return self._fail(code, message, path=str(source_path), migrated_from=migrated_from)
        # 2. 全部页面预检（含反序列化参数验证）
        try:
            ordered_pages = self._precheck_pages(document.get("pages") or ())
        except RecipeLoadError as exc:
            return self._fail(
                exc.code, exc.message, path=str(source_path), migrated_from=migrated_from
            )
        # 3. 原子登记来源
        source_map: Dict[str, Optional[str]] = {}
        newly_loaded: List[str] = []
        loaded_by_key: Dict[Tuple[str, str], str] = {}
        data_service = self._get_service(CORE_DATA)
        try:
            previous_ids = {str(source.source_id) for source in workspace.list_sources()}
            for old_id, info in resolved.items():
                if info.get("source_id"):
                    source_map[old_id] = str(info["source_id"])
                    continue
                path = str(info.get("path") or "")
                prov = info.get("source_provenance") if isinstance(info.get("source_provenance"), Mapping) else None
                rid = str(prov.get("reader_id") or "") if prov else ""
                cache_key = (path, recipe_digest(prov or {}))
                if cache_key in loaded_by_key:
                    source_map[old_id] = loaded_by_key[cache_key]
                    continue
                # 当配方携带数据读取器 provenance 时，走带摘要/读取器/数据集键/轴校验的统一重开通道
                if prov is not None:
                    if not rid or not callable(getattr(data_service, "reopen_source_from_provenance", None)):
                        self._unload_source_ids(shell, newly_loaded)
                        return self._fail(
                            ErrorCode.INPUT_UNAVAILABLE.value, "无法按配方指定的读取器恢复数据源。",
                            path=str(source_path), migrated_from=migrated_from,
                        )
                    reopen_payload = dict(prov)
                    reopen_payload["file_path"] = path
                    if info.get("sha256") and not reopen_payload.get("file_digest"):
                        reopen_payload["file_digest"] = info["sha256"]
                    reopen_rec = data_service.reopen_source_from_provenance(
                        reopen_payload, activate=False, auto_open=False
                    )
                    if not bool(getattr(reopen_rec, "ok", False)) or not getattr(reopen_rec, "source_id", None):
                        self._unload_source_ids(shell, newly_loaded)
                        return self._fail(
                            str(getattr(reopen_rec, "code", "") or ErrorCode.INPUT_UNAVAILABLE.value),
                            str(getattr(reopen_rec, "message", "") or "按配方来源校验重开数据源失败。"),
                            path=str(source_path),
                            migrated_from=migrated_from,
                        )
                    new_id = str(reopen_rec.source_id)
                    if new_id not in previous_ids and new_id not in newly_loaded:
                        newly_loaded.append(new_id)
                    if prov.get("reader_version") and not self._matches_reader_source(data_service, new_id, prov):
                        self._unload_source_ids(shell, newly_loaded)
                        return self._fail(
                            ErrorCode.INPUT_UNAVAILABLE.value, "重开数据源与配方的读取条件不匹配。",
                            path=str(source_path), migrated_from=migrated_from,
                        )
                    source_map[old_id] = new_id
                    loaded_by_key[cache_key] = new_id
                    continue
                if shell is None:
                    self._unload_source_ids(shell, newly_loaded)
                    return self._fail(
                        ErrorCode.INPUT_UNAVAILABLE,
                        "外壳服务不可用，无法加载配方数据源。",
                        path=str(source_path),
                        migrated_from=migrated_from,
                    )
                try:
                    command_receipt = shell.execute_command(
                        "builtin.data.load_source",
                        path=path,
                        display_name=info.get("display_name") or None,
                        auto_open=False,
                        activate=False,
                    )
                except Exception as exc:
                    self._unload_source_ids(shell, newly_loaded)
                    return self._fail(
                        ErrorCode.INPUT_UNAVAILABLE,
                        f"加载数据源命令执行失败：{exc}",
                        path=str(source_path),
                        migrated_from=migrated_from,
                    )
                if command_receipt is None or not bool(_receipt_field(command_receipt, "ok", False)):
                    self._unload_source_ids(shell, newly_loaded)
                    code = str(_receipt_field(command_receipt, "code", "") or ErrorCode.INPUT_UNAVAILABLE.value)
                    message = str(_receipt_field(command_receipt, "message", "") or "加载数据源命令失败。")
                    return self._fail(
                        code, message, path=str(source_path), migrated_from=migrated_from
                    )
                result = _receipt_field(command_receipt, "result", None)
                if result is None or not bool(_receipt_field(result, "ok", False)):
                    self._unload_source_ids(shell, newly_loaded)
                    code = str(_receipt_field(result, "code", "") or ErrorCode.INPUT_UNAVAILABLE.value)
                    message = str(_receipt_field(result, "message", "") or "加载数据源失败。")
                    return self._fail(
                        code, message, path=str(source_path), migrated_from=migrated_from
                    )
                new_id = _receipt_field(result, "source_id", None)
                if not new_id:
                    self._unload_source_ids(shell, newly_loaded)
                    return self._fail(
                        ErrorCode.INPUT_UNAVAILABLE,
                        "加载数据源回执缺少 source_id。",
                        path=str(source_path),
                        migrated_from=migrated_from,
                    )
                new_id = str(new_id)
                newly_loaded.append(new_id)
                expected_shape = info.get("shape") or []
                if expected_shape:
                    actual_shape = []
                    try:
                        for source in workspace.list_sources() or ():
                            if str(getattr(source, "source_id", "")) == new_id:
                                actual_shape = [int(value) for value in (getattr(source, "shape", ()) or ())]
                                break
                    except Exception:
                        actual_shape = []
                    if actual_shape and actual_shape != list(expected_shape):
                        self._unload_source_ids(shell, newly_loaded)
                        return self._fail(
                            ErrorCode.RECIPE_INVALID,
                            "加载的数据源形状与配方记录不一致，未新增数据源。",
                            path=str(source_path),
                            migrated_from=migrated_from,
                        )
                source_map[old_id] = new_id
                loaded_by_key[cache_key] = new_id
        except Exception as exc:
            self._unload_source_ids(shell, newly_loaded)
            return self._fail(
                ErrorCode.INPUT_UNAVAILABLE,
                f"登记数据源失败：{exc}",
                path=str(source_path),
                migrated_from=migrated_from,
            )
        # 4. 登记页面（失败回滚页面、占位页型与新来源）
        try:
            active_source_id = workspace.active_source_id()
        except Exception:
            active_source_id = None
        state, error = self._create_document_pages(
            workspace, ordered_pages, source_map, active_source_id
        )
        if error is not None:
            code, message = error
            self._rollback_load(
                workspace,
                state.get("created_ids") or (),
                state.get("added_placeholder_kinds") or (),
            )
            self._unload_source_ids(shell, newly_loaded)
            return self._fail(
                code,
                message,
                path=str(source_path),
                migrated_from=migrated_from,
                placeholder_page_ids=state.get("placeholder_ids") or (),
            )
        page_map = state.get("page_map") or {}
        # 5. 提交视图/焦点/来源状态
        try:
            self._restore_views_and_focus(workspace, document, page_map)
        except RecipeLoadError as exc:
            self._rollback_load(workspace, state["created_ids"], state["added_placeholder_kinds"])
            self._unload_source_ids(shell, newly_loaded)
            return self._fail(exc.code, exc.message, path=str(source_path), migrated_from=migrated_from)
        self._restore_active_source(workspace, document, source_map, migrated_from=migrated_from)
        extra = document.get("extra") if isinstance(document.get("extra"), Mapping) else {}
        legacy = extra.get("legacy_document") if isinstance(extra.get("legacy_document"), Mapping) else None
        target_old = extra.get("target_page_id") if extra.get("target_page_id") is not None else None
        target_new = page_map.get(str(target_old)) if target_old is not None else None
        restored_publication, restored_results = self._apply_restored_state(
            workspace, document, page_map, source_map, target_new, legacy=legacy
        )
        self._remember_publications(restored_publication)
        self._restored_results = restored_results
        placeholder_ids = state.get("placeholder_ids") or []
        message = f"配方已载入（{len(page_map)} 个页面，{len(placeholder_ids)} 个缺失插件占位）。"
        return PersistenceReceipt(
            ok=True,
            code=ErrorCode.OK.value,
            message=message,
            path=str(source_path),
            schema_version=int(RECIPE_SCHEMA_VERSION),
            migrated_from=migrated_from,
            placeholder_page_ids=tuple(placeholder_ids),
        )

    def load_recipe(
        self,
        source_path: str,
        *,
        relocate: Optional[Any] = None,
        relocate_paths: Optional[Mapping[str, Any]] = None,
    ) -> PersistenceReceipt:
        if self._disposed:
            return self._fail(ErrorCode.STALE_INSTANCE, "持久化服务已停用（stale_instance）。", path=str(source_path))
        workspace = self._workspace()
        if workspace is None:
            return self._fail(ErrorCode.INPUT_UNAVAILABLE, "工作区服务不可用，无法载入配方。", path=str(source_path))
        try:
            document, migrated_from = read_recipe_file(str(source_path))
        except RecipeLoadError as exc:
            return self._fail(exc.code, exc.message, path=str(source_path))
        except Exception as exc:
            return self._fail(ErrorCode.RECIPE_INVALID, f"无法读取配方：{exc}", path=str(source_path))
        shell = self._get_service(CORE_SHELL)
        if has_legacy_inline_paths(document):
            return self._load_recipe_compat(
                workspace, shell, document, source_path, migrated_from
            )
        return self._load_recipe_transaction(
            workspace,
            shell,
            document,
            source_path,
            migrated_from,
            relocate=relocate,
            relocate_paths=relocate_paths,
        )

    @staticmethod
    def _desired_active_source(document: Mapping[str, Any], source_map: Mapping[str, Optional[str]]) -> Optional[str]:
        for item in document.get("sources") or ():
            if not isinstance(item, Mapping):
                continue
            if not bool(item.get("is_active")):
                continue
            old_id = str(item.get("source_id") or "")
            mapped = source_map.get(old_id) if old_id else None
            if mapped:
                return str(mapped)
        return None

    def _restore_views(
        self,
        workspace: Any,
        document: Mapping[str, Any],
        page_map: Mapping[str, str],
    ) -> Tuple[List[str], Optional[str]]:
        """按保存顺序追加。每槽只请求一次，失败不走会重绑活动视图的 activate_page。"""
        extra = document.get("extra") or {}
        target = extra.get("target_page_id")
        layout = recipe_view_slots(document)
        if not layout and page_map:
            # 没有布局的旧文档或仅保存未显示页面的单图配方。
            layout = ({"page_id": target or next(iter(page_map))},)
        if not layout:
            return [], None

        original = list(workspace.list_views())
        existing = {view.view_id for view in original}
        added: List[str] = []
        opened: List[str] = []
        bindings: Dict[str, str] = {}
        focus_id = zoom_id = focused_page = None

        def check(receipt):
            if not receipt.ok:
                raise RecipeLoadError(receipt.code, f"无法恢复视图：{receipt.message}")

        try:
            for slot, item in enumerate(layout):
                page_id = None
                if item is None:
                    receipt = workspace.open_empty_view(activate=False)
                else:
                    page_id = page_map.get(item["page_id"])
                    if not page_id:
                        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "视图关联的页面未恢复。")
                    receipt = workspace.open_page_in_new_view(page_id, activate=False)
                check(receipt)
                view_id = receipt.view_id
                if not view_id or view_id in existing:
                    raise RecipeLoadError(ErrorCode.VIEW_NOT_OPEN.value, "工作区没有追加新的视图。")
                added.append(view_id)
                existing.add(view_id)
                if page_id is not None:
                    bindings[page_id] = view_id
                    opened.append(page_id)
                if item and item.get("is_zoomed") and zoom_id is None:
                    zoom_id = view_id
                if (item and item.get("is_focused")) or slot == extra.get("focused_empty_slot"):
                    if focus_id is None:
                        focus_id, focused_page = view_id, page_id
            if focus_id is None:
                focused_page = page_map.get(target)
                if focused_page not in bindings:
                    focused_page = opened[0] if opened else None
                focus_id = bindings.get(focused_page, added[0])
            elif focused_page is None and bindings:
                # 空槽没有来源。先选中配方目标所属源，避免稍后的切源操作把焦点移到根页。
                target_id = bindings.get(page_map.get(target), bindings[opened[0]])
                check(workspace.activate_view(target_id))
            check(workspace.activate_view(focus_id))
            if zoom_id is not None:
                check(workspace.set_view_zoomed(zoom_id, True))
        except Exception as exc:
            # 仅回收本次取得的视图，保留用户原有视图和空槽。
            for view_id in reversed(added):
                try:
                    workspace.close_view(view_id)
                except Exception as close_error:
                    self._log_warning(f"撤销新视图失败 {view_id}: {close_error}")
            for view in original:
                try:
                    if view.is_focused:
                        workspace.activate_view(view.view_id)
                    if view.is_zoomed:
                        workspace.set_view_zoomed(view.view_id, True)
                except Exception as restore_error:
                    self._log_warning(f"恢复原视图失败 {view.view_id}: {restore_error}")
            if isinstance(exc, RecipeLoadError):
                raise
            if isinstance(exc, BandScopeError):
                raise RecipeLoadError(exc.code.value, exc.message) from exc
            code = ErrorCode.RESOURCE_LIMIT if isinstance(exc, MemoryError) else ErrorCode.VIEW_NOT_OPEN
            raise RecipeLoadError(code.value, f"无法恢复视图：{exc}") from exc
        return opened, focused_page

    def _rollback_load(
        self,
        workspace: Any,
        page_ids: Sequence[str],
        added_placeholder_kinds: Sequence[str],
    ) -> None:
        """载入失败回滚：删除已建页面，并撤销本次新建且已无页面使用的占位页型。

        数据源回滚说明：契约与内置命令表没有卸载数据源入口（data.load_source /
        unload_source 均非冻结契约方法），因此已成功加载的数据源按现有能力保留，
        不在本方法中做越权删除；调用方需在收到失败回执后自行处理来源。
        """
        self._rollback_pages(workspace, page_ids)
        if not added_placeholder_kinds:
            return
        try:
            remaining_kinds = {
                str(getattr(page, "page_kind", "") or "")
                for page in (workspace.list_pages() or ())
            }
        except Exception:
            remaining_kinds = set()
        for kind in dict.fromkeys(str(item) for item in added_placeholder_kinds):
            if kind in remaining_kinds:
                continue
            self.remove_placeholder(kind)

    def _rollback_pages(self, workspace: Any, page_ids: Sequence[str]) -> None:
        for page_id in reversed(list(page_ids)):
            try:
                workspace.delete_page(str(page_id))
            except Exception:
                pass

    # ------------------------------------------------------------------ 生命周期
    def health_check(self) -> bool:
        if self._disposed:
            return False
        return self.schema_version() == int(RECIPE_SCHEMA_VERSION) and self._workspace() is not None

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._restored_publication.clear()
        for kind in list(self._placeholders):
            disposable = self._placeholders.pop(kind, None)
            if disposable is not None:
                try:
                    disposable.release()
                except Exception:
                    pass
        self._placeholder_providers.clear()
