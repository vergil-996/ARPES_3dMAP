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
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.persistence import (
    PageStateEnvelope,
    PersistenceReceipt,
    RECIPE_SCHEMA_VERSION,
)
from bandscope.contracts.services import (
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_DEACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EXT_PAGE_TYPES,
    MAX_VIEWS,
    WorkspaceReceipt,
)

from .codec import (
    ENVELOPE_META_KEY,
    MISSING_ENVELOPE_KEY,
    RECIPE_FORMAT,
    RecipeLoadError,
    envelope_from_dict,
    envelope_to_dict,
    read_recipe_file,
    stable_digest,
    strip_reserved_params,
    stored_envelope_dict,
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

    def _restore_envelope(
        self,
        env: PageStateEnvelope,
        workspace: Any,
        *,
        source_id: Optional[str],
        parent_page_id: Optional[str],
        provider: Any = None,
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
    def _build_document(self, workspace: Any) -> Tuple[Dict[str, Any], Tuple[str, ...]]:
        """构建自洽的 Schema 8 文档。

        ID 映射口径：每页的文档 ``page_id`` 优先沿用页面参数中保存的原始信封
        ``page_id``（缺失插件页与 load→save 往返因此保持稳定）；仅在没有原始信封
        或发生 ID 冲突时回退当前运行时 ``page_id``（冲突时追加序号）。所有
        跨引用字段（``views[].page_id``、``parent_page_id``、``extra.target_page_id``）
        统一映射到同一份文档 ID 空间，保证内部自洽。来源路径有意保留绝对路径。
        """
        pages = tuple(workspace.list_pages() or ())
        # 文档页面 ID 口径：优先沿用页面参数中保存的原始信封 page_id（缺失插件页
        # 尤其需要保证再次保存时逐字段不变），仅在冲突或缺失时退回当前运行时
        # page_id；所有外部引用（views[].page_id / parent_page_id / extra.target_page_id）
        # 都统一映射到这一份文档 ID 空间。
        runtime_to_doc: Dict[str, str] = {}
        used_doc_ids: set = set()
        page_records: List[Tuple[Any, Any, str]] = []
        for page in pages:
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
            pages_payload.append(envelope_to_dict(env))
            if self._is_placeholder(provider):
                placeholder_ids.append(env.page_id)
        sources_payload: List[Dict[str, Any]] = []
        for source in workspace.list_sources() or ():
            file_path = getattr(source, "file_path", None)
            # Schema 8 有意保留绝对路径：载入时经 builtin.data.load_source 恢复数据源；
            # 仅旧版 ViewRecipeDocument.dumps 在 schema != 8 时剥离 path（设计所需）。
            sources_payload.append({
                "source_id": str(source.source_id),
                "display_name": str(source.display_name),
                "file_path": file_path,
                "path": file_path,
                "shape": [int(value) for value in source.shape],
                "dims": [str(value) for value in source.dims],
                "is_active": bool(source.is_active),
                "data_generation": int(source.data_generation),
            })
        views_payload: List[Dict[str, Any]] = []
        for view in workspace.list_views() or ():
            state = getattr(view, "view_state", None)
            state_value = getattr(state, "value", state)
            if str(state_value) == "empty":
                continue
            page_id = getattr(view, "page_id", None)
            if page_id is None:
                continue
            doc_page_id = runtime_to_doc.get(str(page_id))
            if not doc_page_id:
                continue
            views_payload.append({
                "view_id": str(view.view_id),
                "slot_index": int(getattr(view, "slot_index", 0) or 0),
                "view_state": "bound",
                "page_id": doc_page_id,
                "source_id": view.source_id,
                "is_focused": bool(getattr(view, "is_focused", False)),
                "is_zoomed": bool(getattr(view, "is_zoomed", False)),
            })
        app_version = ""
        try:
            from bandscope.app_metadata import APP_VERSION
            app_version = str(APP_VERSION)
        except Exception:
            app_version = ""
        active = workspace.active_page()
        active_runtime_id = str(getattr(active, "page_id", "")) if active is not None else ""
        target_page_id = runtime_to_doc.get(active_runtime_id, "") if active_runtime_id else ""
        extra: Dict[str, Any] = {}
        if target_page_id:
            extra["target_page_id"] = target_page_id
        document = {
            "format": RECIPE_FORMAT,
            "schema_version": int(RECIPE_SCHEMA_VERSION),
            "app_version": app_version,
            "pages": pages_payload,
            "sources": sources_payload,
            "views": views_payload,
            "extra": extra,
        }
        return document, tuple(placeholder_ids)

    def save_recipe_sidecar(self, image_path: str) -> PersistenceReceipt:
        """把当前工作区配方写到图片旁的 `.bsview.json` 旁车（recipe_export 承接）。"""
        from bandscope.core.view_recipe import sidecar_path
        return self.save_recipe(target_path=sidecar_path(str(image_path)))

    def save_recipe(self, target_path: Optional[str] = None) -> PersistenceReceipt:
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
            document, placeholder_ids = self._build_document(workspace)
        except RecipeLoadError as exc:
            return self._fail(exc.code, exc.message)
        except Exception as exc:
            return self._fail(ErrorCode.RECIPE_INVALID, f"无法保存配方：{exc}")
        try:
            written = write_recipe_file(str(path), document)
        except RecipeLoadError as exc:
            return self._fail(exc.code, exc.message, path=str(path))
        except Exception as exc:
            return self._fail(ErrorCode.OUTPUT_VALIDATION_FAILED, f"写配方文件失败：{exc}", path=str(path))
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

    # ------------------------------------------------------------------ 载入
    def _load_sources(
        self,
        workspace: Any,
        shell: Any,
        sources: Sequence[Mapping[str, Any]],
    ) -> Tuple[Dict[str, Optional[str]], Optional[Tuple[str, str]]]:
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

    def load_recipe(self, source_path: str) -> PersistenceReceipt:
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
        source_map, source_error = self._load_sources(
            workspace, shell, document.get("sources") or ()
        )
        if source_error is not None:
            code, message = source_error
            return self._fail(code, message, path=str(source_path), migrated_from=migrated_from)
        # 按配方 is_active 恢复活动数据源（只切换已映射到运行时来源的条目）。
        desired_active = self._desired_active_source(document, source_map)
        if desired_active is not None:
            try:
                if str(workspace.active_source_id() or "") != desired_active:
                    workspace.switch_source(desired_active)
            except Exception as exc:
                self._log_warning(f"恢复活动数据源失败 {desired_active}: {exc}")
        try:
            ordered_pages = self._order_pages(document.get("pages") or ())
        except RecipeLoadError as exc:
            return self._fail(exc.code, exc.message, path=str(source_path), migrated_from=migrated_from)
        # 解析来源映射（无原始 source_id 时回退当前活动源）
        try:
            active_source_id = workspace.active_source_id()
        except Exception:
            active_source_id = None
        page_map: Dict[str, str] = {}
        created_ids: List[str] = []
        placeholder_ids: List[str] = []
        preexisting_placeholder_kinds = set(self._placeholder_providers)
        added_placeholder_kinds: List[str] = []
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
                if self._is_placeholder(provider):
                    # 占位页不强制绑定来源；保留原始来源映射但不伪造数据源。
                    resolved_source = resolved_source if resolved_source else None
                parent_new = None
                if env.parent_page_id is not None:
                    parent_new = page_map.get(str(env.parent_page_id))
                receipt = self._restore_envelope(
                    env,
                    workspace,
                    source_id=resolved_source,
                    parent_page_id=parent_new,
                    provider=provider,
                )
                if not bool(getattr(receipt, "ok", False)):
                    code = str(getattr(receipt, "code", "") or ErrorCode.RECIPE_INVALID.value)
                    message = str(getattr(receipt, "message", "") or "恢复页面失败。")
                    self._rollback_load(workspace, created_ids, added_placeholder_kinds)
                    return self._fail(
                        code,
                        message,
                        path=str(source_path),
                        migrated_from=migrated_from,
                        placeholder_page_ids=placeholder_ids,
                    )
                new_page_id = str(getattr(receipt, "page_id", "") or "")
                if new_page_id:
                    page_map[env.page_id] = new_page_id
                    created_ids.append(new_page_id)
        except RecipeLoadError as exc:
            self._rollback_load(workspace, created_ids, added_placeholder_kinds)
            return self._fail(
                exc.code, exc.message, path=str(source_path),
                migrated_from=migrated_from, placeholder_page_ids=placeholder_ids,
            )
        except Exception as exc:
            self._rollback_load(workspace, created_ids, added_placeholder_kinds)
            return self._fail(
                ErrorCode.RECIPE_INVALID, f"恢复页面失败：{exc}", path=str(source_path),
                migrated_from=migrated_from, placeholder_page_ids=placeholder_ids,
            )
        opened_pages, focused_page = self._restore_views(workspace, document, page_map)
        extra = document.get("extra") if isinstance(document.get("extra"), Mapping) else {}
        target_original = extra.get("target_page_id") if isinstance(extra, Mapping) else None
        target_new = page_map.get(str(target_original)) if target_original is not None else None
        focus_target = target_new or focused_page or (opened_pages[0] if opened_pages else None)
        if focus_target is not None:
            try:
                workspace.activate_page(focus_target)
            except Exception:
                pass
        elif page_map:
            first_new = next(iter(page_map.values()))
            try:
                workspace.open_page_in_new_view(first_new, activate=True)
            except Exception:
                pass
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
        """按保存的 slot_index 恢复视图绑定、空槽、缩放与焦点。"""
        entries: List[Tuple[int, Mapping[str, Any], str]] = []
        for item in document.get("views") or ():
            if not isinstance(item, Mapping):
                continue
            page_original = item.get("page_id")
            if page_original is None:
                continue
            new_page_id = page_map.get(str(page_original))
            if not new_page_id:
                continue
            try:
                slot = int(item.get("slot_index", len(entries)) or 0)
            except (TypeError, ValueError):
                slot = len(entries)
            if slot < 0:
                slot = 0
            entries.append((slot, item, new_page_id))
        entries.sort(key=lambda entry: (entry[0], str(entry[1].get("view_id") or "")))
        if not entries:
            return [], None
        try:
            existing = list(workspace.list_views() or ())
        except Exception:
            existing = []
        # 若工作区已有视图，把配方布局追加在后（保留既有视图，不覆盖用户现状）。
        base = len(existing)
        slots = []
        for slot, item, new_page_id in entries:
            workspace_slot = base + slot
            if workspace_slot >= MAX_VIEWS:
                continue
            slots.append((workspace_slot, item, new_page_id))
        if not slots:
            return [], None
        desired_count = min(MAX_VIEWS, max(slot for slot, _, _ in slots) + 1)
        while len(existing) < desired_count:
            try:
                receipt = workspace.open_empty_view(activate=False)
            except Exception:
                break
            if not bool(getattr(receipt, "ok", False)):
                break
            try:
                existing = list(workspace.list_views() or ())
            except Exception:
                break
        by_slot: Dict[int, Any] = {}
        for index, record in enumerate(existing):
            try:
                slot_index = int(getattr(record, "slot_index", index))
            except (TypeError, ValueError):
                slot_index = index
            by_slot[slot_index] = record
        opened: List[str] = []
        focused_page: Optional[str] = None
        zoomed_view_id: Optional[str] = None
        for workspace_slot, item, new_page_id in slots:
            record = by_slot.get(workspace_slot)
            if record is None:
                continue
            view_id = str(getattr(record, "view_id", "") or "")
            if not view_id:
                continue
            state = getattr(record, "view_state", None)
            state_value = getattr(state, "value", state)
            if str(state_value) != "empty":
                current_page = getattr(record, "page_id", None)
                if current_page is None or str(current_page) != str(new_page_id):
                    continue
            try:
                attach = workspace.attach_page_to_view(view_id, new_page_id, activate=False)
            except Exception:
                continue
            if not bool(getattr(attach, "ok", False)):
                continue
            opened.append(new_page_id)
            if bool(item.get("is_focused", False)) and focused_page is None:
                focused_page = new_page_id
            if bool(item.get("is_zoomed", False)) and zoomed_view_id is None:
                zoomed_view_id = view_id
        if zoomed_view_id is not None:
            try:
                workspace.set_view_zoomed(zoomed_view_id, True)
            except Exception as exc:
                self._log_warning(f"恢复视图放大状态失败 {zoomed_view_id}: {exc}")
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
        for kind in list(self._placeholders):
            disposable = self._placeholders.pop(kind, None)
            if disposable is not None:
                try:
                    disposable.release()
                except Exception:
                    pass
        self._placeholder_providers.clear()
