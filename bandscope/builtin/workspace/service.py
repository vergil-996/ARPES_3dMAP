# -*- coding: utf-8 -*-
"""``core.workspace`` 的随附默认实现：多数据源会话、页面树、6 格视图网格与两级空白视图。

状态归属
--------
本服务独占持有数据源会话表、页面记录表、视图槽位表及可选的区域控件引用；插件停用时由
:meth:`WorkspaceService.dispose` 统一向 ``ICanvasService.detach_view`` 卸载全部已挂载视图、
销毁自建区域控件并清空状态，此后所有变更方法返回 ``stale_instance`` 回执、查询返回空值、
``health_check()`` 返回 ``False``。

页面类型分派
------------
所有页面构造、删除保护、复制都只经 ``PluginContext.contributions("ext.page_types")`` 查询
``PageTypeProvider``，绝不出现任何业务 ``page_kind`` 字面量分派。约定如下：

- 建页时把 ``{"page_id", "page_kind", "source_id", "parent_page_id", "title", "params"}`` 作为
  ``init_args`` 传给 ``create_initial_params(init_args, ctx)``；
- ``create_initial_params`` / ``deserialize_page`` 返回的页面参数保存在
  ``PageRecord.provenance["params"]``（深拷贝），供提供者在 ``compute_render_model`` /
  ``create_view_controller`` / ``serialize_page`` 中通过 ``page.provenance["params"]`` 读取；
- 删除保护依次检查：``PageRecord.provenance["root_page"] is True``（每个数据源首个无父页的
  需要数据源页面自动成为根页，复制页不继承该标记）、数据源根页登记表，以及提供者可选的
  ``is_protected`` 属性（布尔值或 ``callable(page) -> bool``）；
- 页面图标由提供者可选的 ``icon_name`` 属性（SiUI 图标名）声明，经页面树与视图网格条目传递，
  未声明时由控件退回默认页面图标。

除冻结协议外，随附实现额外提供 ``register_source`` / ``rename_source`` / ``reorder_page``，
供数据加载、界面拖拽排序与测试使用；这些方法同样返回 ``WorkspaceReceipt``，不修改协议签名。
"""
from __future__ import annotations

import copy
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.errors import ErrorCode, StalePluginInstanceError
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_SHELL,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_DEACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_CREATED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EVENT_WORKSPACE_SOURCE_CHANGED,
    EVENT_WORKSPACE_VIEW_CLOSED,
    EVENT_WORKSPACE_VIEW_OPENED,
    EXT_PAGE_TYPES,
    MAX_VIEWS,
    PageRecord,
    SourceRecord,
    ViewRecord,
    ViewState,
    WorkspaceReceipt,
)

#: 空视图槽的占位标题（与控件标题条一致）。
EMPTY_VIEW_TITLE = "空白视图"


def _code(value: Any) -> str:
    return value.value if isinstance(value, ErrorCode) else str(value)


def _unique_among(existing: Sequence[str], base: str, fallback: str) -> str:
    text = str(base or "").strip() or fallback
    taken = {str(item) for item in existing}
    if text not in taken:
        return text
    suffix = 2
    while f"{text}_{suffix}" in taken:
        suffix += 1
    return f"{text}_{suffix}"


@dataclass
class _SourceState:
    source_id: str
    display_name: str
    default_name: str
    file_path: Optional[str]
    shape: Tuple[int, ...]
    dims: Tuple[str, ...]
    data_generation: int
    root_page_id: Optional[str] = None
    current_page_id: Optional[str] = None


@dataclass
class _ViewState:
    view_id: str
    page_id: Optional[str] = None
    source_id: Optional[str] = None
    is_zoomed: bool = False


@dataclass
class _DetachedView:
    plugin_id: str
    view_id: str
    page_id: str
    source_id: Optional[str]
    slot_index: int
    is_zoomed: bool
    was_focused: bool
    await_reloaded: bool
    state: Any = None


@dataclass(frozen=True)
class PageGroup:
    """页面分组（应用级）：分组内是带独立 ``page_id`` 的页面副本，不进入来源树。"""

    group_id: str
    title: str
    parent_group_id: Optional[str] = None


class WorkspaceService:
    """``IWorkspaceService`` 的随附实现（由 ``builtin.workspace`` 注册为 ``core.workspace``）。"""

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx
        self._disposed = False
        self._sources: Dict[str, _SourceState] = {}
        self._source_order: List[str] = []
        self._active_source_id: Optional[str] = None
        self._pages: Dict[str, PageRecord] = {}
        self._page_order: List[str] = []
        self._groups: List[PageGroup] = []
        self._page_group: Dict[str, str] = {}
        self._auto_titles: Dict[str, str] = {}
        self._title_overridden: set = set()
        self._views: Dict[str, _ViewState] = {}
        self._view_order: List[str] = []
        self._active_view_id: Optional[str] = None
        # 渲染面挂载句柄：view_id -> controller / widget
        self._controllers: Dict[str, Any] = {}
        self._view_widgets: Dict[str, Any] = {}
        self._slot_guides: Dict[str, Any] = {}
        self._left_panel: Any = None
        self._view_grid: Any = None
        self._syncing = False
        self._last_canvas: Any = None
        # plugin_id -> 停用/重载时卸载的视图（页面记录保留，等待激活/重载重挂）
        self._pending_views: Dict[str, List[_DetachedView]] = {}

    # ================================================================== 基础工具
    def _ok(self, message: str = "成功", **kwargs: Any) -> WorkspaceReceipt:
        return WorkspaceReceipt(ok=True, code=ErrorCode.OK.value, message=message, **kwargs)

    def _fail(self, code: Any, message: str, **kwargs: Any) -> WorkspaceReceipt:
        return WorkspaceReceipt(ok=False, code=_code(code), message=str(message), **kwargs)

    def _stale(self, **kwargs: Any) -> WorkspaceReceipt:
        return self._fail(ErrorCode.STALE_INSTANCE, "工作区服务已停用（stale_instance）。", **kwargs)

    def _log_warning(self, message: str) -> None:
        logger = getattr(self._ctx, "logger", None)
        if logger is not None:
            try:
                logger.warning(message)
            except Exception:
                pass

    def _publish(self, topic: str, payload: Mapping[str, Any]) -> None:
        if self._disposed:
            return
        self._publish_force(topic, payload)

    def _publish_force(self, topic: str, payload: Mapping[str, Any]) -> None:
        try:
            self._ctx.publish(topic, dict(payload))
        except Exception as exc:
            self._log_warning(f"工作区事件发布失败 {topic}: {exc}")

    def _on_kernel_plugin_activated(self, payload: Mapping[str, Any]) -> None:
        if self._disposed or not isinstance(payload, Mapping):
            return
        provides = payload.get("provides_services") or ()
        try:
            provided = {str(item) for item in provides}
        except Exception:
            provided = set()
        if CORE_CANVAS in provided:
            self._last_canvas = None
            self._remount_bound_views()
        plugin_id = str(payload.get("plugin_id") or "").strip()
        if plugin_id:
            # 非热重载的重新激活：立即恢复该插件归属页面的视图；重载路径等待
            # kernel.plugin_reloaded（新实例状态恢复完成后）再重建。
            self._restore_pending_views(plugin_id, reload_complete=False)
        # 页型提供者重新可用（或其他插件激活）时，补挂仍留在视图网格但缺少控制器的已绑定视图。
        self._remount_views_without_controllers()

    def _on_kernel_plugin_deactivated(self, payload: Mapping[str, Any]) -> None:
        if self._disposed or not isinstance(payload, Mapping):
            return
        plugin_id = str(payload.get("plugin_id") or "").strip()
        if not plugin_id:
            return
        reason = str(payload.get("reason") or "")
        self._unload_plugin_views(plugin_id, reason=reason)
        # 画布提供者离开（服务已注销）时清理悬挂控制器与控件，保留绑定记录待重挂。
        if self._resolve_canvas() is None:
            self._clear_dangling_canvas_bindings()

    def _on_kernel_plugin_reloaded(self, payload: Mapping[str, Any]) -> None:
        if self._disposed or not isinstance(payload, Mapping):
            return
        plugin_id = str(payload.get("plugin_id") or "").strip()
        if not plugin_id:
            return
        self._restore_pending_views(plugin_id, reload_complete=True)

    def _owned_view_ids(self, plugin_id: str) -> List[str]:
        owner = str(plugin_id or "").strip()
        if not owner:
            return []
        owned: List[str] = []
        for view_id in self._view_order:
            view = self._views.get(view_id)
            if view is None or view.page_id is None:
                continue
            page = self._pages.get(view.page_id)
            if page is None:
                continue
            if str(page.owner_plugin_id or "").strip() == owner:
                owned.append(view_id)
        return owned

    def _unload_plugin_views(self, plugin_id: str, *, reason: str) -> None:
        targets = self._owned_view_ids(plugin_id)
        if not targets:
            return
        previous = self._snapshot_focus()
        pending_list = self._pending_views.setdefault(plugin_id, [])
        await_reloaded = reason == "replaced"
        active_removed = False
        for vid in targets:
            view = self._views.get(vid)
            if view is None or view.page_id is None:
                continue
            controller = self._controllers.get(vid)
            state = None
            if controller is not None:
                exporter = getattr(controller, "export_view_state", None)
                if callable(exporter):
                    try:
                        state = exporter()
                    except Exception as exc:
                        self._log_warning(f"导出视图状态失败 {vid}: {exc}")
            slot_index = self._view_order.index(vid) if vid in self._view_order else len(self._view_order)
            was_focused = vid == self._active_view_id
            pending_list.append(
                _DetachedView(
                    plugin_id=plugin_id,
                    view_id=vid,
                    page_id=view.page_id,
                    source_id=view.source_id,
                    slot_index=slot_index,
                    is_zoomed=bool(view.is_zoomed),
                    was_focused=was_focused,
                    await_reloaded=await_reloaded,
                    state=state,
                )
            )
            self._unmount_view(vid, reason="plugin_unloaded")
            self._remove_guide(vid)
            self._remove_grid_surface(vid)
            self._views.pop(vid, None)
            if vid in self._view_order:
                self._view_order.remove(vid)
            self._publish_force(
                EVENT_WORKSPACE_VIEW_CLOSED,
                {
                    "view_id": vid,
                    "page_id": view.page_id,
                    "source_id": view.source_id,
                    "reason": "plugin_unloaded",
                },
            )
            if was_focused:
                active_removed = True
        if active_removed or (self._active_view_id is not None and self._active_view_id not in self._views):
            desired = self._view_order[0] if self._view_order else None
            self._apply_focus(previous, desired)
        self._sync_widgets()

    def _restore_pending_views(self, plugin_id: str, *, reload_complete: bool) -> None:
        pending = self._pending_views.get(plugin_id)
        if not pending:
            return
        remaining: List[_DetachedView] = []
        restored: List[_DetachedView] = []
        focused_view_id: Optional[str] = None
        for desc in pending:
            if desc.await_reloaded and not reload_complete:
                remaining.append(desc)
                continue
            page = self._pages.get(desc.page_id)
            if page is None:
                continue
            if self._provider_for(page.page_kind) is None:
                # 页型提供者已不存在：不重挂该视图，页面记录原样保留。
                continue
            if desc.view_id in self._views:
                continue
            view = _ViewState(
                view_id=desc.view_id,
                page_id=desc.page_id,
                source_id=desc.source_id,
                is_zoomed=desc.is_zoomed,
            )
            self._views[desc.view_id] = view
            index = max(0, min(desc.slot_index, len(self._view_order)))
            self._view_order.insert(index, desc.view_id)
            controller = self._mount_view(desc.view_id, page)
            if controller is not None and desc.state is not None:
                restorer = getattr(controller, "restore_view_state", None)
                if callable(restorer):
                    try:
                        restorer(desc.state)
                    except Exception as exc:
                        self._log_warning(f"恢复视图状态失败，干净重建 {desc.view_id}: {exc}")
                        self._unmount_view(desc.view_id, reason="state_restore_failed")
                        self._mount_view(desc.view_id, page)
            restored.append(desc)
            if desc.was_focused and focused_view_id is None:
                focused_view_id = desc.view_id
            self._publish(
                EVENT_WORKSPACE_VIEW_OPENED,
                {
                    "view_id": desc.view_id,
                    "slot_index": self._view_order.index(desc.view_id),
                    "view_state": ViewState.BOUND.value,
                    "page_id": desc.page_id,
                    "source_id": desc.source_id,
                },
            )
        if remaining:
            self._pending_views[plugin_id] = remaining
        else:
            self._pending_views.pop(plugin_id, None)
        if focused_view_id is not None and self._active_view_id is None:
            self._apply_focus(self._snapshot_focus(), focused_view_id)
        if restored:
            self._sync_widgets()

    def _clear_dangling_canvas_bindings(self) -> None:
        """清理当前悬挂的画布控制器与控件（不删除视图/页面记录，待画布恢复后重挂）。"""
        controllers = list(self._controllers.items())
        widgets = list(self._view_widgets.items())
        if not controllers and not widgets:
            return
        self._controllers.clear()
        self._view_widgets.clear()
        for view_id, controller in controllers:
            if controller is not None and not bool(getattr(controller, "disposed", False)):
                dispose = getattr(controller, "dispose", None)
                if callable(dispose):
                    try:
                        dispose()
                    except Exception as exc:
                        self._log_warning(f"清理悬挂控制器失败 {view_id}: {exc}")
        for view_id, widget in widgets:
            if widget is None:
                continue
            try:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
            except RuntimeError:
                pass
            except Exception as exc:
                self._log_warning(f"清理悬挂视图控件失败 {view_id}: {exc}")
        for view_id in {vid for vid, _ in controllers} | {vid for vid, _ in widgets}:
            self._remove_grid_surface(view_id)

    def _remount_views_without_controllers(self) -> None:
        """为已绑定但缺少控制器/控件的视图补挂控制器（页型提供者恢复可用时使用）。"""
        if self._disposed:
            return
        for view_id in list(self._view_order):
            if view_id in self._controllers or view_id in self._view_widgets:
                continue
            view = self._views.get(view_id)
            if view is None or view.page_id is None:
                continue
            page = self._pages.get(view.page_id)
            if page is None:
                continue
            if self._provider_for(page.page_kind) is None:
                continue
            self._mount_view(view_id, page)

    def _remount_bound_views(self) -> None:
        """画布提供者（重新）激活后，清理旧绑定并把已绑定视图重新挂到新画布上。"""
        if self._disposed:
            return
        self._clear_dangling_canvas_bindings()
        self._remount_views_without_controllers()

    def _resolve_canvas(self, *, allow_cached: bool = False) -> Any:
        canvas = None
        try:
            canvas = self._ctx.get_service(CORE_CANVAS, required=False)
        except StalePluginInstanceError:
            return self._last_canvas if allow_cached else None
        except Exception:
            return self._last_canvas if allow_cached else None
        if canvas is not None:
            self._last_canvas = canvas
            return canvas
        if allow_cached:
            return self._last_canvas
        return None

    def _new_id(self, existing: Mapping[str, Any]) -> str:
        while True:
            candidate = uuid.uuid4().hex
            if candidate not in existing:
                return candidate

    def _provider_for(self, page_kind: str) -> Any:
        if self._disposed:
            return None
        try:
            contributions = self._ctx.contributions(EXT_PAGE_TYPES)
        except Exception:
            return None
        for item in contributions:
            if getattr(item, "page_kind", None) == page_kind:
                return item
        return None

    def _page_icon_name(self, page: PageRecord) -> str:
        """页型提供者可选 ``icon_name`` 属性声明的页面图标名；未声明返回空串。"""
        provider = self._provider_for(page.page_kind)
        if provider is None:
            return ""
        return str(getattr(provider, "icon_name", "") or "").strip()

    def _page_renameable(self, page: PageRecord) -> bool:
        """页型提供者可选 ``renameable`` 属性声明页面能否在树内改名；默认允许。"""
        provider = self._provider_for(page.page_kind)
        if provider is None:
            return True
        return bool(getattr(provider, "renameable", True))

    def page_auto_title(self, page_id: str) -> Optional[str]:
        """该页登记的自动名（底层默认名）；来源不明的页面返回 None（回退当前标题）。"""
        return self._auto_titles.get(str(page_id))

    def page_title_overridden(self, page_id: str) -> bool:
        """服务侧记录的“用户是否改过名”。"""
        return str(page_id) in self._title_overridden

    def _register_auto_title(self, page_id: str, auto_title: str) -> None:
        pid = str(page_id)
        self._auto_titles[pid] = str(auto_title)
        self._title_overridden.discard(pid)

    def _forget_page_title_state(self, page_id: str) -> None:
        pid = str(page_id)
        self._auto_titles.pop(pid, None)
        self._title_overridden.discard(pid)

    def _contribution_owner(self, provider: Any) -> str:
        service = None
        try:
            service = self._ctx.get_service("kernel.extension_owners", required=False)
        except Exception:
            service = None
        if service is None:
            return ""
        try:
            owner = service.contribution_owner(EXT_PAGE_TYPES, provider)
        except Exception:
            return ""
        text = str(owner or "").strip()
        return text

    def _provider_owner_id(self, provider: Any) -> str:
        owner = self._contribution_owner(provider)
        if owner:
            return owner
        for attr in ("owner_plugin_id", "plugin_id", "owner"):
            value = getattr(provider, attr, None)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    def _contribution_context(self, provider: Any) -> Any:
        """返回页型贡献方自己的 PluginContext；不可用时失败关闭（返回 None），不回退宿主上下文。"""
        if self._disposed:
            return None
        service = None
        try:
            service = self._ctx.get_service("kernel.extension_owners", required=False)
        except Exception as exc:
            self._log_warning(f"获取 kernel.extension_owners 失败：{exc}")
            service = None
        if service is None:
            self._log_warning(
                "kernel.extension_owners 不可用，无法解析页型贡献方上下文，已跳过页型工厂调用。"
            )
            return None
        candidate = None
        try:
            candidate = service.contribution_context(EXT_PAGE_TYPES, provider)
        except Exception as exc:
            self._log_warning(f"解析页型贡献方上下文失败：{exc}")
            candidate = None
        if candidate is not None:
            try:
                if isinstance(getattr(candidate, "plugin_id", None), str) and callable(
                    getattr(candidate, "settings_store", None)
                ):
                    return candidate
            except Exception:
                pass
        self._log_warning("未找到页型贡献方上下文，已跳过页型工厂调用。")
        return None

    def _unique_title(self, base: str, *, exclude_page_id: Optional[str] = None) -> str:
        taken = [
            page.title
            for page_id, page in self._pages.items()
            if page_id != exclude_page_id
        ]
        return _unique_among(taken, base, "页面")

    def _unique_source_name(self, base: str, *, exclude_source_id: Optional[str] = None) -> str:
        taken = [
            state.display_name
            for source_id, state in self._sources.items()
            if source_id != exclude_source_id
        ]
        return _unique_among(taken, base, "数据源")

    def _scope_label(self, page: PageRecord) -> str:
        params = page.provenance.get("params")
        if isinstance(params, Mapping):
            return str(params.get("data_scope_label") or "")
        return ""

    def _active_page_id(self) -> Optional[str]:
        view = self._views.get(self._active_view_id) if self._active_view_id else None
        return view.page_id if view is not None else None

    def _snapshot_focus(self) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        return (self._active_view_id, self._active_page_id(), self._active_source_id)

    def _view_for_page(self, page_id: str) -> Optional[str]:
        for view_id in self._view_order:
            view = self._views.get(view_id)
            if view is not None and view.page_id == page_id:
                return view_id
        return None

    def _view_record(self, view_id: str) -> Optional[ViewRecord]:
        view = self._views.get(view_id)
        if view is None:
            return None
        try:
            slot_index = self._view_order.index(view_id)
        except ValueError:
            slot_index = 0
        bound = view.page_id is not None
        return ViewRecord(
            view_id=view.view_id,
            slot_index=slot_index,
            view_state=ViewState.BOUND if bound else ViewState.EMPTY,
            page_id=view.page_id if bound else None,
            source_id=view.source_id if bound else None,
            is_focused=view.view_id == self._active_view_id,
            is_zoomed=bool(view.is_zoomed),
        )

    # ================================================================== 删除保护
    def _is_root_marked(self, page: PageRecord) -> bool:
        if page.provenance.get("root_page") is True:
            return True
        state = self._sources.get(page.source_id) if page.source_id is not None else None
        return state is not None and state.root_page_id == page.page_id

    def _is_protected_page(self, page: PageRecord) -> bool:
        if self._is_root_marked(page):
            return True
        provider = self._provider_for(page.page_kind)
        if provider is None:
            return False
        flag = getattr(provider, "is_protected", False)
        if callable(flag):
            try:
                flag = flag(page)
            except Exception:
                flag = False
        return bool(flag)

    # ================================================================== 数据源
    def register_source(
        self,
        *,
        source_id: Optional[str] = None,
        display_name: str = "",
        file_path: Optional[str] = None,
        shape: Sequence[int] = (),
        dims: Sequence[str] = (),
        data_generation: int = 0,
        activate: bool = True,
    ) -> WorkspaceReceipt:
        """登记一份数据源会话（随附实现扩展方法，供数据服务与测试使用）。"""
        if self._disposed:
            return self._stale()
        sid = str(source_id).strip() if source_id is not None else ""
        if not sid:
            sid = uuid.uuid4().hex
        if sid in self._sources:
            return self._fail(ErrorCode.INVALID_PARAMS, f"数据源标识已存在：{sid}", source_id=sid)
        path = str(file_path) if file_path is not None else None
        base = str(display_name).strip()
        if not base and path:
            base = os.path.splitext(os.path.basename(path))[0].strip()
        if not base:
            base = "数据源"
        final_name = self._unique_source_name(base)
        try:
            shape_tuple = tuple(int(value) for value in shape)
            dims_tuple = tuple(str(value) for value in dims)
            generation = int(data_generation)
        except (TypeError, ValueError):
            return self._fail(ErrorCode.INVALID_PARAMS, "数据源形状、维度或代次格式无效。", source_id=sid)
        state = _SourceState(
            source_id=sid,
            display_name=final_name,
            default_name=base,
            file_path=path,
            shape=shape_tuple,
            dims=dims_tuple,
            data_generation=generation,
        )
        self._sources[sid] = state
        self._source_order.append(sid)
        if activate or self._active_source_id is None:
            self._set_active_source(sid, previous_page_id=None)
        self._sync_widgets()
        return self._ok("数据源已登记。", source_id=sid)

    def _set_active_source(self, source_id: str, *, previous_page_id: Optional[str]) -> bool:
        if self._active_source_id == source_id:
            return False
        previous = self._active_source_id
        self._active_source_id = source_id
        self._publish(
            EVENT_WORKSPACE_SOURCE_CHANGED,
            {"source_id": source_id, "previous_source_id": previous, "page_id": previous_page_id},
        )
        return True

    def unregister_source(self, source_id: str) -> WorkspaceReceipt:
        """移除数据源会话及其页面与对应视图（数据服务卸载数据源时调用）。"""
        if self._disposed:
            return self._stale()
        sid = str(source_id)
        if sid not in self._sources:
            return self._fail(ErrorCode.SOURCE_NOT_FOUND, f"数据源不存在：{sid}", source_id=sid)
        previous = self._snapshot_focus()
        page_ids = [
            page_id
            for page_id in self._page_order
            if self._pages.get(page_id) is not None and self._pages[page_id].source_id == sid
        ]
        page_set = set(page_ids)
        for view_id in list(self._view_order):
            view = self._views.get(view_id)
            if view is None:
                continue
            if view.source_id == sid or (view.page_id is not None and view.page_id in page_set):
                closed_page_id = view.page_id
                closed_source_id = view.source_id
                self._unmount_view(view_id, reason="source_unloaded")
                self._remove_guide(view_id)
                self._views.pop(view_id, None)
                self._view_order.remove(view_id)
                self._remove_grid_surface(view_id)
                self._publish(
                    EVENT_WORKSPACE_VIEW_CLOSED,
                    {
                        "view_id": view_id,
                        "page_id": closed_page_id,
                        "source_id": closed_source_id,
                        "reason": "source_unloaded",
                    },
                )
        if len(self._view_order) < 2:
            for view in self._views.values():
                view.is_zoomed = False
        for page_id in page_ids:
            removed = self._pages.pop(page_id, None)
            self._page_group.pop(page_id, None)
            self._forget_page_title_state(page_id)
            if page_id in self._page_order:
                self._page_order.remove(page_id)
            if removed is None:
                continue
            self._publish(
                EVENT_WORKSPACE_PAGE_DELETED,
                {
                    "page_id": page_id,
                    "source_id": removed.source_id,
                    "page_kind": removed.page_kind,
                    "parent_page_id": removed.parent_page_id,
                    "cascade_root": None,
                },
            )
        self._sources.pop(sid, None)
        if sid in self._source_order:
            self._source_order.remove(sid)
        if self._active_source_id == sid:
            self._active_source_id = self._source_order[-1] if self._source_order else None
        desired = (
            self._active_view_id
            if self._active_view_id in self._views
            else (self._view_order[0] if self._view_order else None)
        )
        changed = self._apply_focus(previous, desired)
        self._sync_widgets()
        return self._ok(
            "数据源已移除。",
            source_id=sid,
            view_id=self._active_view_id,
            focused=bool(changed),
        )

    def remove_source(self, source_id: str) -> WorkspaceReceipt:
        """``unregister_source`` 的语义别名。"""
        return self.unregister_source(source_id)

    def _on_data_source_loaded(self, payload: Mapping[str, Any]) -> None:
        if self._disposed or not isinstance(payload, Mapping):
            return
        sid = str(payload.get("source_id") or "").strip()
        if not sid:
            return
        try:
            generation = int(payload.get("data_generation", 0) or 0)
        except (TypeError, ValueError):
            generation = 0
        is_active = payload.get("is_active")
        self.register_source(
            source_id=sid,
            display_name=str(payload.get("display_name") or ""),
            file_path=payload.get("file_path"),
            shape=payload.get("shape") or (),
            dims=payload.get("dims") or (),
            data_generation=generation,
            activate=bool(is_active) if is_active is not None else True,
        )

    def _on_data_source_unloaded(self, payload: Mapping[str, Any]) -> None:
        if self._disposed or not isinstance(payload, Mapping):
            return
        sid = str(payload.get("source_id") or "").strip()
        if sid:
            self.unregister_source(sid)

    def rename_source(self, source_id: str, display_name: str) -> WorkspaceReceipt:
        """修改数据源显示名称（空名称恢复默认名，重名自动追加序号）。"""
        if self._disposed:
            return self._stale()
        sid = str(source_id)
        state = self._sources.get(sid)
        if state is None:
            return self._fail(ErrorCode.SOURCE_NOT_FOUND, f"数据源不存在：{sid}", source_id=sid)
        base = str(display_name or "").strip() or state.default_name
        state.display_name = self._unique_source_name(base, exclude_source_id=sid)
        self._sync_widgets()
        return self._ok("数据源名称已更新。", source_id=sid)

    def list_sources(self) -> Sequence[SourceRecord]:
        if self._disposed:
            return ()
        records: List[SourceRecord] = []
        for sid in self._source_order:
            state = self._sources.get(sid)
            if state is None:
                continue
            records.append(
                SourceRecord(
                    source_id=state.source_id,
                    display_name=state.display_name,
                    file_path=state.file_path,
                    shape=state.shape,
                    dims=state.dims,
                    is_active=state.source_id == self._active_source_id,
                    data_generation=state.data_generation,
                )
            )
        return tuple(records)

    def active_source_id(self) -> Optional[str]:
        return None if self._disposed else self._active_source_id

    def _default_page_for_source(self, source_id: str) -> Optional[str]:
        state = self._sources.get(source_id)
        if state is None:
            return None
        for candidate in (state.current_page_id, state.root_page_id):
            if candidate is not None:
                page = self._pages.get(candidate)
                if page is not None and page.source_id == source_id:
                    return candidate
        for page_id in self._page_order:
            page = self._pages.get(page_id)
            if page is not None and page.source_id == source_id:
                return page_id
        return None

    def switch_source(self, source_id: str) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        sid = str(source_id)
        if sid not in self._sources:
            return self._fail(ErrorCode.SOURCE_NOT_FOUND, f"数据源不存在：{sid}", source_id=sid)
        if self._active_source_id == sid:
            return self._ok(
                "已处于该数据源。",
                source_id=sid,
                page_id=self._active_page_id(),
                view_id=self._active_view_id,
            )
        previous = self._snapshot_focus()
        self._active_source_id = sid
        target_page_id = self._default_page_for_source(sid)
        if target_page_id is None:
            self._publish(
                EVENT_WORKSPACE_SOURCE_CHANGED,
                {"source_id": sid, "previous_source_id": previous[2], "page_id": None},
            )
            self._sync_widgets()
            return self._ok(
                "已切换数据源。",
                source_id=sid,
                view_id=self._active_view_id,
                focused=False,
            )
        page = self._pages[target_page_id]
        view_id, view_opened = self._prepare_display_page(page)
        changed = self._apply_focus(previous, view_id)
        self._sync_widgets()
        return self._ok(
            "已切换数据源。",
            source_id=sid,
            page_id=target_page_id,
            view_id=view_id,
            view_opened=view_opened,
            focused=bool(changed),
        )

    # ================================================================== 页面
    def list_pages(self, source_id: Optional[str] = None) -> Sequence[PageRecord]:
        if self._disposed:
            return ()
        if source_id is None:
            return tuple(
                page for page in (self._pages.get(pid) for pid in self._page_order) if page is not None
            )
        sid = str(source_id)
        return tuple(
            page
            for page in (self._pages.get(pid) for pid in self._page_order)
            if page is not None and page.source_id == sid
        )

    def get_page(self, page_id: str) -> Optional[PageRecord]:
        if self._disposed:
            return None
        return self._pages.get(str(page_id))

    def _visible_pages(self) -> List[PageRecord]:
        """当前活动源页面 + 无数据源页面（页面树可见集合），按工作区顺序。"""
        active = self._active_source_id
        visible: List[PageRecord] = []
        for page_id in self._page_order:
            page = self._pages.get(page_id)
            if page is None:
                continue
            if page.source_id is None or page.source_id == active:
                visible.append(page)
        return visible

    def _children_map(self, pages: Sequence[PageRecord]) -> Dict[Optional[str], List[str]]:
        visible_ids = {page.page_id for page in pages}
        children: Dict[Optional[str], List[str]] = {None: []}
        for page in pages:
            parent = page.parent_page_id if page.parent_page_id in visible_ids else None
            children.setdefault(parent, [])
        for page in pages:
            parent = page.parent_page_id if page.parent_page_id in visible_ids else None
            children.setdefault(parent, []).append(page.page_id)
        return children

    def create_page(
        self,
        page_kind: str,
        *,
        source_id: Optional[str] = None,
        parent_page_id: Optional[str] = None,
        params: Optional[Mapping[str, Any]] = None,
        title: str = "",
        open_view: bool = False,
        activate: bool = False,
        target_view_id: Optional[str] = None,
    ) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        provider = self._provider_for(page_kind)
        if provider is None:
            return self._fail(
                ErrorCode.UNSUPPORTED_PAGE_KIND,
                f"页面类型未注册：{page_kind}",
            )
        requires_source = bool(getattr(provider, "requires_source", True))
        resolved_source = source_id
        if resolved_source is None:
            if requires_source:
                resolved_source = self._active_source_id
                if resolved_source is None:
                    return self._fail(
                        ErrorCode.SOURCE_NOT_FOUND,
                        "当前没有活动数据源，无法创建需要数据源的页面。",
                    )
        else:
            resolved_source = str(resolved_source)
            if resolved_source not in self._sources:
                return self._fail(
                    ErrorCode.SOURCE_NOT_FOUND,
                    f"数据源不存在：{resolved_source}",
                    source_id=resolved_source,
                )
        parent_page: Optional[PageRecord] = None
        if parent_page_id is not None:
            parent_page = self._pages.get(str(parent_page_id))
            if parent_page is None:
                return self._fail(
                    ErrorCode.PAGE_NOT_FOUND,
                    f"父页面不存在：{parent_page_id}",
                    page_id=str(parent_page_id),
                )
            if parent_page.source_id != resolved_source:
                return self._fail(
                    ErrorCode.INVALID_PARAMS,
                    "父页面与目标页面不属于同一数据源。",
                    page_id=str(parent_page_id),
                )
        target_id = str(target_view_id) if target_view_id is not None else None
        if target_id is not None and target_id not in self._views:
            return self._fail(
                ErrorCode.VIEW_NOT_FOUND,
                f"目标视图不存在：{target_id}",
                view_id=target_id,
            )

        new_page_id = self._new_id(self._pages)
        base_title = str(title).strip() or str(getattr(provider, "display_name", "") or "").strip() or str(page_kind)
        final_title = self._unique_title(base_title)
        user_params = copy.deepcopy(dict(params)) if isinstance(params, Mapping) else {}
        init_args: Dict[str, Any] = {
            "page_id": new_page_id,
            "page_kind": str(page_kind),
            "source_id": resolved_source,
            "parent_page_id": parent_page.page_id if parent_page is not None else None,
            "title": final_title,
            "params": copy.deepcopy(user_params),
        }
        provider_ctx = self._contribution_context(provider)
        if provider_ctx is None:
            return self._fail(
                ErrorCode.NOT_AUTHORIZED,
                "无法获取页型贡献方上下文，已跳过页面初始化。",
                source_id=resolved_source,
            )
        try:
            initial = provider.create_initial_params(init_args, provider_ctx)
            initial_params = copy.deepcopy(dict(initial)) if isinstance(initial, Mapping) else {}
        except Exception as exc:
            return self._fail(
                ErrorCode.INVALID_PARAMS,
                f"页面初始化失败：{exc}",
                source_id=resolved_source,
            )

        source_state = self._sources.get(resolved_source) if resolved_source is not None else None
        is_root = bool(
            resolved_source is not None
            and requires_source
            and parent_page is None
            and source_state is not None
            and source_state.root_page_id is None
        )
        provenance: Dict[str, Any] = {"params": initial_params}
        if is_root:
            provenance["root_page"] = True
        page = PageRecord(
            page_id=new_page_id,
            source_id=resolved_source,
            parent_page_id=parent_page.page_id if parent_page is not None else None,
            page_kind=str(page_kind),
            owner_plugin_id=self._provider_owner_id(provider),
            title=final_title,
            is_custom_title=bool(str(title).strip()),
            state_version=1,
            provenance=provenance,
            created_at=time.time(),
        )
        self._pages[new_page_id] = page
        self._page_order.append(new_page_id)
        self._register_auto_title(new_page_id, final_title)
        if is_root and source_state is not None:
            source_state.root_page_id = new_page_id
        self._publish(
            EVENT_WORKSPACE_PAGE_CREATED,
            {
                "page_id": new_page_id,
                "source_id": page.source_id,
                "page_kind": page.page_kind,
                "parent_page_id": page.parent_page_id,
                "owner_plugin_id": page.owner_plugin_id,
                "title": page.title,
            },
        )

        previous = self._snapshot_focus()
        if target_id is not None:
            self._assign_page_to_view(target_id, page)
            if activate:
                changed = self._apply_focus(previous, target_id)
                focused = bool(changed)
            else:
                self._apply_focus(previous, previous[0])
                focused = False
            self._sync_widgets()
            return self._ok(
                "已创建页面并绑定到目标视图。",
                source_id=resolved_source,
                page_id=new_page_id,
                view_id=target_id,
                page_registered=True,
                view_opened=False,
                focused=focused,
            )
        if open_view:
            if len(self._view_order) >= MAX_VIEWS:
                self._apply_focus(previous, previous[0])
                self._sync_widgets()
                return WorkspaceReceipt(
                    ok=False,
                    code=ErrorCode.VIEW_LIMIT.value,
                    message="当前已有 6 个视图，页面已登记到页面树但未打开新视图。",
                    source_id=resolved_source,
                    page_id=new_page_id,
                    page_registered=True,
                    view_opened=False,
                    focused=False,
                )
            view_id = self._create_view_record(page)
            if activate:
                changed = self._apply_focus(previous, view_id)
                focused = bool(changed)
            else:
                self._apply_focus(previous, previous[0])
                focused = False
            self._sync_widgets()
            return self._ok(
                "已创建页面并打开新视图。",
                source_id=resolved_source,
                page_id=new_page_id,
                view_id=view_id,
                page_registered=True,
                view_opened=True,
                focused=focused,
            )
        if activate:
            view_id, view_opened = self._prepare_display_page(page)
            changed = self._apply_focus(previous, view_id)
            self._sync_widgets()
            return self._ok(
                "已创建页面并激活。",
                source_id=resolved_source,
                page_id=new_page_id,
                view_id=view_id,
                page_registered=True,
                view_opened=view_opened,
                focused=bool(changed),
            )
        self._sync_widgets()
        return self._ok(
            "已创建页面。",
            source_id=resolved_source,
            page_id=new_page_id,
            page_registered=True,
        )

    def duplicate_page(
        self,
        page_id: Optional[str] = None,
        *,
        open_view: bool = True,
        activate: bool = True,
        title: Optional[str] = None,
        fail_on_view_limit: bool = False,
    ) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        source_page: Optional[PageRecord] = None
        if page_id is None:
            active = self._views.get(self._active_view_id) if self._active_view_id else None
            if active is None or active.page_id is None:
                return self._fail(
                    ErrorCode.NO_SOURCE_PAGE,
                    "当前聚焦视图为空槽或没有页面，无法复制。",
                )
            source_page = self._pages.get(active.page_id)
            if source_page is None:
                return self._fail(
                    ErrorCode.NO_SOURCE_PAGE,
                    "当前聚焦视图的页面已不存在，无法复制。",
                )
        else:
            source_page = self._pages.get(str(page_id))
            if source_page is None:
                return self._fail(
                    ErrorCode.PAGE_NOT_FOUND,
                    f"页面不存在：{page_id}",
                    page_id=str(page_id),
                )
        provider = self._provider_for(source_page.page_kind)
        if provider is None:
            return self._fail(
                ErrorCode.UNSUPPORTED_PAGE_KIND,
                f"页面类型未注册，无法复制：{source_page.page_kind}",
                source_id=source_page.source_id,
                page_id=source_page.page_id,
            )
        if not bool(getattr(provider, "can_duplicate", True)):
            return self._fail(
                ErrorCode.INVALID_PARAMS,
                "该页面类型不支持复制。",
                source_id=source_page.source_id,
                page_id=source_page.page_id,
            )
        if open_view and fail_on_view_limit and len(self._view_order) >= MAX_VIEWS:
            return self._fail(
                ErrorCode.VIEW_LIMIT,
                "当前已有 6 个视图，无法复制页面到新视图。",
                source_id=source_page.source_id,
            )

        original_params = source_page.provenance.get("params")
        if not isinstance(original_params, Mapping):
            original_params = {}
        try:
            serialize = getattr(provider, "serialize_page", None)
            deserialize = getattr(provider, "deserialize_page", None)
            if callable(serialize):
                payload = serialize(source_page)
                if payload is None:
                    payload = {}
            else:
                payload = copy.deepcopy(dict(original_params))
            if callable(deserialize):
                cloned = deserialize(payload, int(source_page.state_version or 1))
            else:
                cloned = copy.deepcopy(dict(original_params))
            if not isinstance(cloned, Mapping):
                cloned = copy.deepcopy(dict(original_params))
            cloned_params = copy.deepcopy(dict(cloned))
        except Exception as exc:
            return self._fail(
                ErrorCode.INVALID_PARAMS,
                f"复制页面状态失败：{exc}",
                source_id=source_page.source_id,
                page_id=source_page.page_id,
            )

        new_page_id = self._new_id(self._pages)
        requested_title = str(title).strip() if title is not None else ""
        base_title = requested_title or f"{source_page.title} 副本"
        final_title = self._unique_title(base_title)
        provenance: Dict[str, Any] = copy.deepcopy(dict(source_page.provenance))
        provenance.pop("root_page", None)
        provenance["params"] = cloned_params
        provenance["duplicated_from"] = source_page.page_id
        page = PageRecord(
            page_id=new_page_id,
            source_id=source_page.source_id,
            parent_page_id=source_page.parent_page_id,
            page_kind=source_page.page_kind,
            owner_plugin_id=source_page.owner_plugin_id,
            title=final_title,
            is_custom_title=bool(requested_title),
            state_version=1,
            provenance=provenance,
            created_at=time.time(),
        )
        self._pages[new_page_id] = page
        self._page_order.append(new_page_id)
        self._register_auto_title(new_page_id, final_title)
        self._publish(
            EVENT_WORKSPACE_PAGE_CREATED,
            {
                "page_id": new_page_id,
                "source_id": page.source_id,
                "page_kind": page.page_kind,
                "parent_page_id": page.parent_page_id,
                "owner_plugin_id": page.owner_plugin_id,
                "title": page.title,
                "duplicated_from": source_page.page_id,
            },
        )

        previous = self._snapshot_focus()
        if open_view:
            if len(self._view_order) >= MAX_VIEWS:
                self._apply_focus(previous, previous[0])
                self._sync_widgets()
                return WorkspaceReceipt(
                    ok=False,
                    code=ErrorCode.VIEW_LIMIT.value,
                    message="当前已有 6 个视图，副本已登记到页面树但未打开新视图。",
                    source_id=page.source_id,
                    page_id=new_page_id,
                    page_registered=True,
                    view_opened=False,
                    focused=False,
                )
            view_id = self._create_view_record(page)
            if activate:
                changed = self._apply_focus(previous, view_id)
                focused = bool(changed)
            else:
                self._apply_focus(previous, previous[0])
                focused = False
            self._sync_widgets()
            return self._ok(
                "已复制页面并打开新视图。",
                source_id=page.source_id,
                page_id=new_page_id,
                view_id=view_id,
                page_registered=True,
                view_opened=True,
                focused=focused,
            )

        view_id = None
        focused = False
        if activate:
            target = self._active_view_id if self._active_view_id in self._views else None
            if target is not None:
                self._assign_page_to_view(target, page)
                changed = self._apply_focus(previous, target)
                focused = bool(changed)
                view_id = target
            else:
                self._apply_focus(previous, previous[0])
        else:
            self._apply_focus(previous, previous[0])
        self._sync_widgets()
        return self._ok(
            "已复制页面。",
            source_id=page.source_id,
            page_id=new_page_id,
            view_id=view_id,
            page_registered=True,
            view_opened=False,
            focused=focused,
        )

    def rename_page(self, page_id: str, title: str) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        pid = str(page_id)
        page = self._pages.get(pid)
        if page is None:
            return self._fail(ErrorCode.PAGE_NOT_FOUND, f"页面不存在：{pid}", page_id=pid)
        requested = str(title or "").strip()
        if not requested:
            return self._fail(ErrorCode.INVALID_PARAMS, "页面名称不能为空。", page_id=pid, source_id=page.source_id)
        final_title = self._unique_title(requested, exclude_page_id=pid)
        updated = PageRecord(
            page_id=page.page_id,
            source_id=page.source_id,
            parent_page_id=page.parent_page_id,
            page_kind=page.page_kind,
            owner_plugin_id=page.owner_plugin_id,
            title=final_title,
            is_custom_title=True,
            state_version=page.state_version,
            provenance=page.provenance,
            created_at=page.created_at,
        )
        self._pages[pid] = updated
        self._title_overridden.add(pid)
        self._publish(
            EVENT_WORKSPACE_PAGE_UPDATED,
            {
                "page_id": pid,
                "source_id": updated.source_id,
                "title": updated.title,
                "reason": "rename",
                "page": updated,
            },
        )
        self._sync_widgets()
        return self._ok("页面已重命名。", source_id=updated.source_id, page_id=pid)

    def restore_page_auto_title(self, page_id: str) -> WorkspaceReceipt:
        """恢复自动名称：用该页自动名重新去重后写回，并清掉改名牌。

        来源不明（无自动名记录、如旧配方载入）的页面回退为当前标题，
        与 1.x ``auto_title is None`` 的回退一致；未改名页重复恢复保持幂等。
        """
        if self._disposed:
            return self._stale()
        pid = str(page_id)
        page = self._pages.get(pid)
        if page is None:
            return self._fail(ErrorCode.PAGE_NOT_FOUND, f"页面不存在：{pid}", page_id=pid)
        base = self._auto_titles.get(pid)
        if base is None:
            base = page.title
        final_title = self._unique_title(base, exclude_page_id=pid)
        updated = PageRecord(
            page_id=page.page_id,
            source_id=page.source_id,
            parent_page_id=page.parent_page_id,
            page_kind=page.page_kind,
            owner_plugin_id=page.owner_plugin_id,
            title=final_title,
            is_custom_title=False,
            state_version=page.state_version,
            provenance=page.provenance,
            created_at=page.created_at,
        )
        self._pages[pid] = updated
        self._title_overridden.discard(pid)
        self._publish(
            EVENT_WORKSPACE_PAGE_UPDATED,
            {
                "page_id": pid,
                "source_id": updated.source_id,
                "title": updated.title,
                "reason": "restore_auto_title",
                "page": updated,
            },
        )
        self._sync_widgets()
        return self._ok("页面名称已恢复为自动名称。", source_id=updated.source_id, page_id=pid)

    def update_page_params(
        self,
        page_id: str,
        params: Mapping[str, Any],
        *,
        recompute: bool = True,
    ) -> WorkspaceReceipt:
        """键级合并页面参数并发布 ``workspace.page_updated``。"""
        if self._disposed:
            return self._stale()
        pid = str(page_id)
        page = self._pages.get(pid)
        if page is None:
            return self._fail(ErrorCode.PAGE_NOT_FOUND, f"页面不存在：{pid}", page_id=pid)
        if not isinstance(params, Mapping):
            return self._fail(ErrorCode.INVALID_PARAMS, "页面参数必须是映射。", page_id=pid, source_id=page.source_id)
        provenance = page.provenance
        if isinstance(provenance, dict):
            target = provenance
        else:
            target = copy.deepcopy(dict(provenance)) if isinstance(provenance, Mapping) else {}
        existing = target.get("params")
        if isinstance(existing, dict):
            merged: Dict[str, Any] = existing
        else:
            merged = copy.deepcopy(dict(existing)) if isinstance(existing, Mapping) else {}
            target["params"] = merged
        for key, value in params.items():
            name = str(key)
            if name in merged and merged[name] is value:
                continue
            merged[name] = copy.deepcopy(value)
        updated = PageRecord(
            page_id=page.page_id,
            source_id=page.source_id,
            parent_page_id=page.parent_page_id,
            page_kind=page.page_kind,
            owner_plugin_id=page.owner_plugin_id,
            title=page.title,
            is_custom_title=page.is_custom_title,
            state_version=page.state_version,
            provenance=target,
            created_at=page.created_at,
        )
        self._pages[pid] = updated
        self._publish(
            EVENT_WORKSPACE_PAGE_UPDATED,
            {
                "page_id": pid,
                "source_id": updated.source_id,
                "title": updated.title,
                "reason": "params",
                "recompute": bool(recompute),
                "page": updated,
                "params": copy.deepcopy(dict(params)),
            },
        )
        self._sync_widgets()
        return self._ok("页面参数已更新。", source_id=updated.source_id, page_id=pid)

    def reorder_page(self, dragged_page_id: str, reference_page_id: str, *, before: bool = True) -> WorkspaceReceipt:
        """同父页面之间拖拽排序（随附实现扩展方法，供页面树 reorder_requested 使用）。"""
        if self._disposed:
            return self._stale()
        dragged_id = str(dragged_page_id)
        reference_id = str(reference_page_id)
        dragged = self._pages.get(dragged_id)
        reference = self._pages.get(reference_id)
        if dragged is None:
            return self._fail(ErrorCode.PAGE_NOT_FOUND, f"页面不存在：{dragged_id}", page_id=dragged_id)
        if reference is None:
            return self._fail(ErrorCode.PAGE_NOT_FOUND, f"参考页面不存在：{reference_id}", page_id=reference_id)
        if dragged_id == reference_id:
            return self._ok("顺序未变化。", page_id=dragged_id, source_id=dragged.source_id)
        if dragged.parent_page_id != reference.parent_page_id:
            return self._fail(
                ErrorCode.INVALID_PARAMS,
                "只能在同一个父页面下拖动排序。",
                page_id=dragged_id,
                source_id=dragged.source_id,
            )
        if self._is_protected_page(dragged) or self._is_protected_page(reference):
            return self._fail(
                ErrorCode.PROTECTED_PAGE,
                "数据源根页面位置固定，不能拖动排序。",
                page_id=dragged_id,
                source_id=dragged.source_id,
            )
        if dragged_id not in self._page_order or reference_id not in self._page_order:
            return self._fail(ErrorCode.PAGE_NOT_FOUND, "页面不在当前工作区顺序中。", page_id=dragged_id)
        order = [pid for pid in self._page_order if pid != dragged_id]
        index = order.index(reference_id)
        insert_at = index if before else index + 1
        order.insert(insert_at, dragged_id)
        self._page_order = order
        self._publish(
            EVENT_WORKSPACE_PAGE_UPDATED,
            {
                "page_id": dragged_id,
                "source_id": dragged.source_id,
                "reason": "reorder",
                "page": self._pages.get(dragged_id),
            },
        )
        self._sync_widgets()
        return self._ok("页面排序已更新。", page_id=dragged_id, source_id=dragged.source_id)

    # ================================================================== 页面分组（随附实现扩展）
    def groups(self) -> Tuple[PageGroup, ...]:
        return tuple(self._groups)

    def group_by_id(self, group_id: Any) -> Optional[PageGroup]:
        gid = str(group_id)
        for group in self._groups:
            if group.group_id == gid:
                return group
        return None

    def create_group(self, title: str = "新建分组", parent_group_id: Optional[str] = None) -> PageGroup:
        if parent_group_id is not None and self.group_by_id(parent_group_id) is None:
            raise ValueError("父分组不存在")
        name = _unique_among([group.title for group in self._groups], str(title or "").strip() or "新建分组", "新建分组")
        group = PageGroup(
            uuid.uuid4().hex,
            name,
            str(parent_group_id) if parent_group_id is not None else None,
        )
        self._groups.append(group)
        self._sync_widgets()
        return group

    def rename_group(self, group_id: Any, title: str) -> Optional[str]:
        group = self.group_by_id(group_id)
        if group is None:
            return None
        name = str(title or "").strip()
        if not name:
            return group.title
        name = _unique_among(
            [item.title for item in self._groups if item.group_id != group.group_id],
            name,
            "新建分组",
        )
        index = self._groups.index(group)
        self._groups[index] = PageGroup(group.group_id, name, group.parent_group_id)
        self._sync_widgets()
        return name

    def delete_group(self, group_id: Any) -> bool:
        group = self.group_by_id(group_id)
        if group is None:
            return False
        branch = set()
        pending = [group.group_id]
        while pending:
            current = pending.pop()
            if current in branch:
                continue
            branch.add(current)
            pending.extend(item.group_id for item in self._groups if item.parent_group_id == current)
        page_ids = [pid for pid, gid in self._page_group.items() if gid in branch]
        for page_id in list(page_ids):
            self.delete_page(page_id)
        self._groups = [item for item in self._groups if item.group_id not in branch]
        self._sync_widgets()
        return True

    def copy_page_to_group(self, page_id: str, group_id: str) -> Optional[PageRecord]:
        source = self._pages.get(str(page_id))
        target = self.group_by_id(group_id)
        if source is None or target is None:
            return None
        provider = self._provider_for(source.page_kind)
        if provider is None:
            return None
        original_params = source.provenance.get("params")
        if not isinstance(original_params, Mapping):
            original_params = {}
        try:
            serialize = getattr(provider, "serialize_page", None)
            deserialize = getattr(provider, "deserialize_page", None)
            if callable(serialize):
                payload = serialize(source)
                if payload is None:
                    payload = {}
            else:
                payload = copy.deepcopy(dict(original_params))
            if callable(deserialize):
                cloned = deserialize(payload, int(source.state_version or 1))
            else:
                cloned = copy.deepcopy(dict(original_params))
            if not isinstance(cloned, Mapping):
                cloned = copy.deepcopy(dict(original_params))
            cloned_params = copy.deepcopy(dict(cloned))
        except Exception as exc:
            self._log_warning(f"复制页面状态到分组失败：{exc}")
            return None
        new_page_id = self._new_id(self._pages)
        title = self._unique_title(f"{source.title} 副本")
        provenance: Dict[str, Any] = copy.deepcopy(dict(source.provenance))
        provenance.pop("root_page", None)
        provenance["params"] = cloned_params
        provenance["duplicated_from"] = source.page_id
        page = PageRecord(
            page_id=new_page_id,
            source_id=source.source_id,
            parent_page_id=source.parent_page_id,
            page_kind=source.page_kind,
            owner_plugin_id=source.owner_plugin_id,
            title=title,
            is_custom_title=False,
            state_version=1,
            provenance=provenance,
            created_at=time.time(),
        )
        self._pages[new_page_id] = page
        self._page_order.append(new_page_id)
        self._page_group[new_page_id] = target.group_id
        self._register_auto_title(new_page_id, title)
        self._publish(
            EVENT_WORKSPACE_PAGE_CREATED,
            {
                "page_id": new_page_id,
                "source_id": page.source_id,
                "page_kind": page.page_kind,
                "parent_page_id": page.parent_page_id,
                "owner_plugin_id": page.owner_plugin_id,
                "title": page.title,
                "duplicated_from": source.page_id,
                "group_id": target.group_id,
            },
        )
        self.activate_page(new_page_id)
        return page

    def delete_page(self, page_id: str) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        pid = str(page_id)
        page = self._pages.get(pid)
        if page is None:
            return self._fail(ErrorCode.PAGE_NOT_FOUND, f"页面不存在：{pid}", page_id=pid)

        # 收集目标与全部后代
        descendants: List[str] = []
        visited = {pid}
        stack = [pid]
        while stack:
            current = stack.pop()
            for candidate_id, candidate in self._pages.items():
                if candidate.parent_page_id == current and candidate_id not in visited:
                    visited.add(candidate_id)
                    descendants.append(candidate_id)
                    stack.append(candidate_id)
        targets = [pid] + descendants
        for target_id in targets:
            target_page = self._pages.get(target_id)
            if target_page is not None and self._is_protected_page(target_page):
                return self._fail(
                    ErrorCode.PROTECTED_PAGE,
                    "受保护的根页面不能删除。",
                    source_id=page.source_id,
                    page_id=pid,
                )

        depth_cache: Dict[str, int] = {}

        def _depth(candidate_id: str) -> int:
            if candidate_id in depth_cache:
                return depth_cache[candidate_id]
            depth = 0
            cursor = self._pages.get(candidate_id)
            seen = set()
            while cursor is not None and cursor.parent_page_id is not None and cursor.page_id not in seen:
                seen.add(cursor.page_id)
                parent = self._pages.get(cursor.parent_page_id)
                if parent is None:
                    break
                depth += 1
                cursor = parent
            depth_cache[candidate_id] = depth
            return depth

        removal_order = sorted(targets, key=lambda item: (-_depth(item), targets.index(item)))
        target_set = set(targets)
        previous = self._snapshot_focus()
        old_active_id = self._active_view_id
        old_active_index = self._view_order.index(old_active_id) if old_active_id in self._view_order else -1

        # 关闭引用被删页面的视图
        for view_id in list(self._view_order):
            view = self._views.get(view_id)
            if view is None or view.page_id not in target_set:
                continue
            closed_page_id = view.page_id
            closed_source_id = view.source_id
            self._unmount_view(view_id, reason="view_closed")
            self._remove_guide(view_id)
            self._views.pop(view_id, None)
            self._view_order.remove(view_id)
            self._remove_grid_surface(view_id)
            self._publish(
                EVENT_WORKSPACE_VIEW_CLOSED,
                {"view_id": view_id, "page_id": closed_page_id, "source_id": closed_source_id, "reason": "page_deleted"},
            )
        if len(self._view_order) < 2:
            for view in self._views.values():
                view.is_zoomed = False

        # 摘除页面记录与顺序
        for target_id in removal_order:
            removed = self._pages.pop(target_id, None)
            self._page_group.pop(target_id, None)
            self._forget_page_title_state(target_id)
            if target_id in self._page_order:
                self._page_order.remove(target_id)
            if removed is None:
                continue
            state = self._sources.get(removed.source_id) if removed.source_id is not None else None
            if state is not None:
                if state.root_page_id == target_id:
                    state.root_page_id = None
                if state.current_page_id == target_id:
                    state.current_page_id = None
                    fallback = self._default_page_for_source(removed.source_id)
                    state.current_page_id = fallback
            self._publish(
                EVENT_WORKSPACE_PAGE_DELETED,
                {
                    "page_id": target_id,
                    "source_id": removed.source_id,
                    "page_kind": removed.page_kind,
                    "parent_page_id": removed.parent_page_id,
                    "cascade_root": pid,
                },
            )

        # 焦点回退
        if self._active_view_id in self._views:
            desired_view_id: Optional[str] = self._active_view_id
        elif self._view_order:
            if old_active_index > 0:
                index = min(old_active_index - 1, len(self._view_order) - 1)
            else:
                index = 0
            desired_view_id = self._view_order[index]
        else:
            desired_view_id = None
        changed = self._apply_focus(previous, desired_view_id)
        self._sync_widgets()
        return self._ok(
            "页面已删除。",
            source_id=page.source_id,
            page_id=pid,
            view_id=self._active_view_id,
            focused=bool(changed),
        )

    # ================================================================== 视图
    def list_views(self) -> Sequence[ViewRecord]:
        if self._disposed:
            return ()
        records: List[ViewRecord] = []
        for view_id in self._view_order:
            record = self._view_record(view_id)
            if record is not None:
                records.append(record)
        return tuple(records)

    def active_view(self) -> Optional[ViewRecord]:
        if self._disposed or self._active_view_id is None:
            return None
        return self._view_record(self._active_view_id)

    def active_page(self) -> Optional[PageRecord]:
        if self._disposed:
            return None
        page_id = self._active_page_id()
        return self._pages.get(page_id) if page_id is not None else None

    def open_empty_view(self, *, activate: bool = True) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        if len(self._view_order) >= MAX_VIEWS:
            return self._fail(
                ErrorCode.VIEW_LIMIT,
                "当前已有 6 个视图，无法继续新增空白视图。",
                view_opened=False,
                focused=False,
            )
        previous = self._snapshot_focus()
        view_id = self._create_view_record(None)
        if activate:
            changed = self._apply_focus(previous, view_id)
            focused = bool(changed)
        else:
            self._apply_focus(previous, previous[0])
            focused = False
        self._sync_widgets()
        return self._ok(
            "已新增空白视图。",
            view_id=view_id,
            page_registered=False,
            view_opened=True,
            focused=focused,
        )

    def attach_page_to_view(self, view_id: str, page_id: str, *, activate: bool = True) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        vid = str(view_id)
        pid = str(page_id)
        view = self._views.get(vid)
        if view is None:
            return self._fail(ErrorCode.VIEW_NOT_FOUND, f"视图不存在：{vid}", view_id=vid)
        page = self._pages.get(pid)
        if page is None:
            return self._fail(ErrorCode.PAGE_NOT_FOUND, f"页面不存在：{pid}", page_id=pid)
        if self._provider_for(page.page_kind) is None:
            # 页型提供者缺失（插件停用且没有占位页型）：不得静默成功（§8 第 37 条）。
            return self._fail(
                ErrorCode.PLUGIN_PROVIDER_MISSING,
                f"页面类型 {page.page_kind} 没有已注册的提供者，无法绑定到视图。",
                source_id=page.source_id,
                page_id=pid,
                view_id=vid,
            )
        previous = self._snapshot_focus()
        if view.page_id != pid:
            self._assign_page_to_view(vid, page)
        if activate:
            changed = self._apply_focus(previous, vid)
            focused = bool(changed)
        else:
            self._apply_focus(previous, previous[0])
            focused = False
        self._sync_widgets()
        return self._ok(
            "页面已绑定到视图。",
            source_id=page.source_id,
            page_id=pid,
            view_id=vid,
            page_registered=False,
            view_opened=False,
            focused=focused,
        )

    def open_page_in_new_view(self, page_id: str, *, activate: bool = True) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        pid = str(page_id)
        page = self._pages.get(pid)
        if page is None:
            return self._fail(ErrorCode.PAGE_NOT_FOUND, f"页面不存在：{pid}", page_id=pid)
        if self._provider_for(page.page_kind) is None:
            # 页型提供者缺失（插件停用且没有占位页型）：不得静默成功（§8 第 37 条）。
            return self._fail(
                ErrorCode.PLUGIN_PROVIDER_MISSING,
                f"页面类型 {page.page_kind} 没有已注册的提供者，无法打开视图。",
                source_id=page.source_id,
                page_id=pid,
            )
        previous = self._snapshot_focus()
        existing = self._view_for_page(pid)
        if existing is not None:
            if activate:
                changed = self._apply_focus(previous, existing)
                focused = bool(changed)
            else:
                self._apply_focus(previous, previous[0])
                focused = False
            self._sync_widgets()
            return self._ok(
                "页面已在视图中打开。",
                source_id=page.source_id,
                page_id=pid,
                view_id=existing,
                page_registered=False,
                view_opened=False,
                focused=focused,
            )
        if len(self._view_order) >= MAX_VIEWS:
            return self._fail(
                ErrorCode.VIEW_LIMIT,
                "当前已有 6 个视图，无法继续新增视图。",
                source_id=page.source_id,
                page_id=pid,
                view_opened=False,
                focused=False,
            )
        view_id = self._create_view_record(page)
        if activate:
            changed = self._apply_focus(previous, view_id)
            focused = bool(changed)
        else:
            self._apply_focus(previous, previous[0])
            focused = False
        self._sync_widgets()
        return self._ok(
            "已在新视图中打开页面。",
            source_id=page.source_id,
            page_id=pid,
            view_id=view_id,
            page_registered=False,
            view_opened=True,
            focused=focused,
        )

    def activate_view(self, view_id: str) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        vid = str(view_id)
        view = self._views.get(vid)
        if view is None:
            return self._fail(ErrorCode.VIEW_NOT_FOUND, f"视图不存在：{vid}", view_id=vid)
        previous = self._snapshot_focus()
        changed = self._apply_focus(previous, vid)
        self._sync_widgets()
        return self._ok(
            "视图已激活。",
            source_id=view.source_id,
            page_id=view.page_id,
            view_id=vid,
            page_registered=False,
            view_opened=False,
            focused=bool(changed),
        )

    def activate_page(self, page_id: str) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        pid = str(page_id)
        page = self._pages.get(pid)
        if page is None:
            return self._fail(ErrorCode.PAGE_NOT_FOUND, f"页面不存在：{pid}", page_id=pid)
        if self._provider_for(page.page_kind) is None:
            # 页型提供者缺失（插件停用且没有占位页型）：不得静默成功（§8 第 37 条）。
            return self._fail(
                ErrorCode.PLUGIN_PROVIDER_MISSING,
                f"页面类型 {page.page_kind} 没有已注册的提供者，无法激活。",
                source_id=page.source_id,
                page_id=pid,
            )
        previous = self._snapshot_focus()
        view_id, view_opened = self._prepare_display_page(page)
        changed = self._apply_focus(previous, view_id)
        self._sync_widgets()
        return self._ok(
            "页面已激活。",
            source_id=page.source_id,
            page_id=pid,
            view_id=view_id,
            page_registered=False,
            view_opened=view_opened,
            focused=bool(changed),
        )

    def swap_views(self, view_a: str, view_b: str) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        first = str(view_a)
        second = str(view_b)
        if first not in self._views:
            return self._fail(ErrorCode.VIEW_NOT_FOUND, f"视图不存在：{first}", view_id=first)
        if second not in self._views:
            return self._fail(ErrorCode.VIEW_NOT_FOUND, f"视图不存在：{second}", view_id=second)
        if first == second:
            return self._ok("视图顺序未变化。", view_id=first)
        first_index = self._view_order.index(first)
        second_index = self._view_order.index(second)
        self._view_order[first_index], self._view_order[second_index] = (
            self._view_order[second_index],
            self._view_order[first_index],
        )
        self._sync_widgets()
        return self._ok("视图位置已交换。", view_id=first)

    def close_view(self, view_id: str) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        vid = str(view_id)
        view = self._views.get(vid)
        if view is None:
            return self._fail(ErrorCode.VIEW_NOT_FOUND, f"视图不存在：{vid}", view_id=vid)
        previous = self._snapshot_focus()
        closed_page_id = view.page_id
        closed_source_id = view.source_id
        index = self._view_order.index(vid)
        was_focused = vid == self._active_view_id

        self._unmount_view(vid, reason="view_closed")
        self._remove_guide(vid)
        self._remove_grid_surface(vid)
        self._views.pop(vid, None)
        self._view_order.remove(vid)
        self._publish(
            EVENT_WORKSPACE_VIEW_CLOSED,
            {"view_id": vid, "page_id": closed_page_id, "source_id": closed_source_id, "reason": "view_closed"},
        )
        if len(self._view_order) < 2:
            for other in self._views.values():
                other.is_zoomed = False
        if was_focused:
            if self._view_order:
                target_index = index - 1 if index > 0 else 0
                target_index = max(0, min(target_index, len(self._view_order) - 1))
                desired: Optional[str] = self._view_order[target_index]
            else:
                desired = None
            changed = self._apply_focus(previous, desired)
            focused = bool(changed)
        else:
            self._apply_focus(previous, previous[0])
            focused = False
        self._sync_widgets()
        return self._ok(
            "视图已关闭（页面保留）。",
            source_id=closed_source_id,
            page_id=closed_page_id,
            view_id=vid,
            page_registered=False,
            view_opened=False,
            focused=focused,
        )

    def set_view_zoomed(self, view_id: str, zoomed: bool) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        vid = str(view_id)
        view = self._views.get(vid)
        if view is None:
            return self._fail(ErrorCode.VIEW_NOT_FOUND, f"视图不存在：{vid}", view_id=vid)
        if view.page_id is None:
            return self._fail(
                ErrorCode.VIEW_NOT_OPEN,
                "空视图槽尚未绑定页面，无法放大。",
                view_id=vid,
            )
        zoomed = bool(zoomed)
        if zoomed:
            for candidate in self._views.values():
                candidate.is_zoomed = candidate.view_id == vid
        else:
            view.is_zoomed = False
        self._sync_widgets()
        return self._ok(
            "已更新视图放大状态。",
            view_id=vid,
            page_id=view.page_id,
            source_id=view.source_id,
        )

    # ================================================================== 内部视图/焦点
    def _create_view_record(self, page: Optional[PageRecord]) -> str:
        view_id = self._new_id(self._views)
        view = _ViewState(
            view_id=view_id,
            page_id=page.page_id if page is not None else None,
            source_id=page.source_id if page is not None else None,
        )
        self._views[view_id] = view
        self._view_order.append(view_id)
        if page is not None:
            self._mount_view(view_id, page)
        self._publish(
            EVENT_WORKSPACE_VIEW_OPENED,
            {
                "view_id": view_id,
                "slot_index": len(self._view_order) - 1,
                "view_state": ViewState.BOUND.value if page is not None else ViewState.EMPTY.value,
                "page_id": page.page_id if page is not None else None,
                "source_id": page.source_id if page is not None else None,
            },
        )
        return view_id

    def _prepare_display_page(self, page: PageRecord) -> Tuple[str, bool]:
        existing = self._view_for_page(page.page_id)
        if existing is not None:
            return existing, False
        if self._active_view_id in self._views:
            view_id = self._active_view_id
            self._assign_page_to_view(view_id, page)
            return view_id, False
        if len(self._view_order) < MAX_VIEWS or not self._view_order:
            view_id = self._create_view_record(page)
            return view_id, True
        view_id = self._view_order[0]
        self._assign_page_to_view(view_id, page)
        return view_id, False

    def _assign_page_to_view(self, view_id: str, page: PageRecord) -> None:
        view = self._views.get(view_id)
        if view is None:
            return
        if view.page_id == page.page_id:
            view.source_id = page.source_id
            return
        if view.page_id is not None:
            self._unmount_view(view_id, reason="page_switched")
        self._remove_guide(view_id)
        view.page_id = page.page_id
        view.source_id = page.source_id
        self._mount_view(view_id, page)

    def _apply_focus(
        self,
        previous: Tuple[Optional[str], Optional[str], Optional[str]],
        new_focused_id: Optional[str],
    ) -> bool:
        prev_view, prev_page, prev_source = previous
        old_view = self._active_view_id
        if new_focused_id is not None and new_focused_id not in self._views:
            new_focused_id = None
        if new_focused_id is not None:
            self._active_view_id = new_focused_id
        elif new_focused_id is None:
            self._active_view_id = None
        view = self._views.get(self._active_view_id) if self._active_view_id else None
        page = self._pages.get(view.page_id) if view is not None and view.page_id is not None else None
        new_page_id = page.page_id if page is not None else None
        if page is not None and page.source_id is not None:
            state = self._sources.get(page.source_id)
            if state is not None:
                state.current_page_id = page.page_id
                if self._active_source_id != page.source_id:
                    self._active_source_id = page.source_id
        new_source = self._active_source_id
        if old_view != self._active_view_id:
            if old_view and old_view in self._controllers:
                self._notify_canvas_focus(old_view, False)
            if self._active_view_id and self._active_view_id in self._controllers:
                self._notify_canvas_focus(self._active_view_id, True)
        elif self._active_view_id is not None and prev_page != new_page_id:
            if self._active_view_id in self._controllers:
                self._notify_canvas_focus(self._active_view_id, True)
        if new_source != prev_source:
            self._publish(
                EVENT_WORKSPACE_SOURCE_CHANGED,
                {"source_id": new_source, "previous_source_id": prev_source, "page_id": new_page_id},
            )
        changed = (prev_view != self._active_view_id) or (prev_page != new_page_id)
        if changed:
            self._publish(
                EVENT_WORKSPACE_FOCUS_CHANGED,
                {
                    "view_id": self._active_view_id,
                    "page_id": new_page_id,
                    "source_id": page.source_id if page is not None else None,
                },
            )
        return changed

    # ================================================================== 画布挂载
    def _notify_canvas_focus(self, view_id: str, focused: bool) -> None:
        try:
            canvas = self._resolve_canvas(allow_cached=True)
            if canvas is not None and hasattr(canvas, "set_view_focused"):
                canvas.set_view_focused(view_id, bool(focused))
        except Exception as exc:
            self._log_warning(f"set_view_focused 失败 {view_id}: {exc}")

    def _mount_view(self, view_id: str, page: PageRecord) -> Any:
        if self._disposed:
            return None
        if self._provider_for(page.page_kind) is None:
            # 页型提供者已不存在（插件停用/重载中）：不重挂载该视图。
            return None
        try:
            canvas = self._resolve_canvas()
            if canvas is None or not hasattr(canvas, "attach_view"):
                return None
            parent_widget = self._view_grid if self._view_grid is not None else None
            controller = canvas.attach_view(view_id, page, parent_widget)
        except Exception as exc:
            self._log_warning(f"attach_view 失败 {view_id}: {exc}")
            return None
        self._controllers[view_id] = controller
        widget = None
        getter = getattr(controller, "widget", None)
        if callable(getter):
            try:
                widget = getter()
            except Exception as exc:
                self._log_warning(f"controller.widget() 失败 {view_id}: {exc}")
                widget = None
        if widget is not None:
            self._view_widgets[view_id] = widget
            grid = self._view_grid
            if grid is not None:
                try:
                    grid.attach_surface(view_id, widget)
                    widget.show()
                except RuntimeError:
                    pass
        if self._active_view_id == view_id:
            self._notify_canvas_focus(view_id, True)
        return controller

    def _unmount_view(self, view_id: str, *, reason: str) -> None:
        vid = str(view_id)
        had_controller = vid in self._controllers
        controller = self._controllers.pop(vid, None)
        widget = self._view_widgets.pop(vid, None)
        if had_controller:
            canvas = self._resolve_canvas(allow_cached=True)
            detached = False
            detach = None
            if canvas is not None:
                try:
                    detach = getattr(canvas, "detach_view", None)
                except (StalePluginInstanceError, KeyError):
                    detach = None
                except Exception as exc:
                    self._log_warning(f"detach_view 查找失败 {vid}: {exc}")
            if callable(detach):
                try:
                    detach(vid, reason=reason)
                    detached = True
                except (StalePluginInstanceError, KeyError):
                    pass
                except Exception as exc:
                    self._log_warning(f"detach_view 失败 {vid}: {exc}")
            if not detached and not bool(getattr(controller, "disposed", False)):
                dispose = getattr(controller, "dispose", None)
                if callable(dispose):
                    try:
                        dispose()
                    except Exception as exc:
                        self._log_warning(f"controller.dispose 失败 {vid}: {exc}")
        if widget is not None:
            try:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
            except RuntimeError:
                pass
        self._remove_grid_surface(vid)

    def _remove_grid_surface(self, view_id: str) -> None:
        grid = self._view_grid
        if grid is None:
            return
        try:
            grid.attach_surface(str(view_id), None)
        except RuntimeError:
            pass

    def _remove_guide(self, view_id: str) -> None:
        guide = self._slot_guides.pop(str(view_id), None)
        if guide is None:
            return
        self._remove_grid_surface(view_id)
        try:
            guide.hide()
            guide.setParent(None)
            guide.deleteLater()
        except RuntimeError:
            pass

    def _bindable_pages(self) -> List[Tuple[str, str]]:
        return [(page.page_id, page.title) for page in self._visible_pages()]

    def _ensure_guide(self, view_id: str) -> None:
        grid = self._view_grid
        if grid is None:
            return
        guide = self._slot_guides.get(view_id)
        if guide is None:
            from .widgets import EmptySlotGuide

            guide = EmptySlotGuide(view_id)
            guide.bind_requested.connect(self._on_guide_bind_requested)
            self._slot_guides[view_id] = guide
        try:
            guide.set_bindable_pages(self._bindable_pages())
            grid.attach_surface(view_id, guide)
        except RuntimeError:
            self._slot_guides.pop(view_id, None)

    def _on_guide_bind_requested(self, view_id: str, page_id: str) -> None:
        if self._disposed:
            return
        self.attach_page_to_view(view_id, page_id, activate=True)

    # ================================================================== 区域控件
    def create_left_region(self, parent: Any = None, ctx: Any = None) -> Any:
        """``ext.shell_regions`` → ``region.left.pages`` 控件工厂：页面树 + 数据源切换。"""
        from .widgets import WorkspaceLeftPanel

        if self._disposed:
            return WorkspaceLeftPanel(parent)
        old = self._left_panel
        panel = WorkspaceLeftPanel(parent)
        self._left_panel = panel
        panel.source_bar.source_selected.connect(self._on_ui_source_selected)
        panel.source_bar.alias_committed.connect(self._on_ui_alias_committed)
        panel.page_tree.page_activated.connect(self._on_ui_page_activated)
        panel.page_tree.rename_committed.connect(self._on_ui_rename_committed)
        panel.page_tree.delete_requested.connect(self._on_ui_delete_requested)
        panel.page_tree.pages_delete_requested.connect(self._on_ui_pages_delete_requested)
        panel.page_tree.reorder_requested.connect(self._on_ui_reorder_requested)
        panel.page_tree.restore_name_requested.connect(self._on_ui_restore_name_requested)
        panel.page_tree.group_create_requested.connect(self._on_ui_group_create_requested)
        panel.page_tree.subgroup_create_requested.connect(self._on_ui_subgroup_create_requested)
        panel.page_tree.group_rename_requested.connect(self._on_ui_group_rename_requested)
        panel.page_tree.group_delete_requested.connect(self._on_ui_group_delete_requested)
        panel.page_tree.group_copy_page_requested.connect(self._on_ui_group_copy_page_requested)
        if old is not None and old is not panel:
            self._dispose_widget(old)
        self._sync_widgets()
        return panel

    def create_center_region(self, parent: Any = None, ctx: Any = None) -> Any:
        """``ext.shell_regions`` → ``region.center.views`` 控件工厂：6 格视图网格。"""
        from .widgets import WorkspaceViewGrid

        if self._disposed:
            return WorkspaceViewGrid(parent)
        old = self._view_grid
        grid = WorkspaceViewGrid(parent)
        self._view_grid = grid
        grid.page_drop_at_requested.connect(self._on_ui_page_drop)
        grid.view_clicked.connect(self._on_ui_view_clicked)
        grid.view_close_requested.connect(self._on_ui_view_close_requested)
        grid.view_swap_requested.connect(self._on_ui_view_swap_requested)
        if old is not None and old is not grid:
            self._dispose_widget(old)
        self._sync_widgets()
        return grid

    def _dispose_widget(self, widget: Any) -> None:
        if widget is None:
            return
        try:
            close = getattr(widget, "close", None)
            if callable(close):
                close()
            delete_later = getattr(widget, "deleteLater", None)
            if callable(delete_later):
                delete_later()
        except RuntimeError:
            pass
        except Exception:
            pass

    def _on_ui_source_selected(self, source_id: str) -> None:
        if self._disposed:
            return
        receipt = self.switch_source(str(source_id))
        if not receipt.ok:
            self._show_toast("warning", receipt.message)
        else:
            self._sync_widgets()

    def _on_ui_alias_committed(self, source_id: str, text: str) -> None:
        if self._disposed:
            return
        receipt = self.rename_source(str(source_id), str(text))
        if not receipt.ok:
            self._show_toast("warning", receipt.message)
        self._sync_widgets()

    def _on_ui_page_activated(self, page_id: str) -> None:
        if self._disposed:
            return
        receipt = self.activate_page(str(page_id))
        if not receipt.ok:
            self._show_toast("warning", receipt.message)
        self._sync_widgets()

    def _on_ui_rename_committed(self, page_id: str, title: str) -> None:
        if self._disposed:
            return
        receipt = self.rename_page(str(page_id), str(title))
        if not receipt.ok:
            self._show_toast("warning", receipt.message)
        self._sync_widgets()

    def _on_ui_restore_name_requested(self, page_id: str) -> None:
        if self._disposed:
            return
        receipt = self.restore_page_auto_title(str(page_id))
        if not receipt.ok:
            self._show_toast("warning", receipt.message)
        self._sync_widgets()

    def _on_ui_delete_requested(self, page_id: str) -> None:
        if self._disposed:
            return
        receipt = self.delete_page(str(page_id))
        if not receipt.ok:
            self._show_toast("warning", receipt.message)
        self._sync_widgets()

    def _on_ui_pages_delete_requested(self, page_ids: Sequence[str]) -> None:
        if self._disposed:
            return
        for page_id in list(page_ids or ()):
            receipt = self.delete_page(str(page_id))
            if not receipt.ok and receipt.code != ErrorCode.PAGE_NOT_FOUND.value:
                self._show_toast("warning", receipt.message)
        self._sync_widgets()

    def _on_ui_reorder_requested(self, dragged: str, reference: str, before: bool) -> None:
        if self._disposed:
            return
        receipt = self.reorder_page(str(dragged), str(reference), before=bool(before))
        if not receipt.ok:
            self._show_toast("warning", receipt.message)
        self._sync_widgets()

    def _prompt_group_title(self, caption: str, default: str) -> Optional[str]:
        try:
            from PyQt5.QtWidgets import QInputDialog

            text, accepted = QInputDialog.getText(self._left_panel, caption, "分组名称：", text=default)
        except Exception as exc:
            self._log_warning(f"打开分组命名对话框失败：{exc}")
            return None
        return str(text) if accepted else None

    def _on_ui_group_create_requested(self) -> None:
        if self._disposed:
            return
        title = self._prompt_group_title("新建分组", "新建分组")
        if title is not None:
            try:
                self.create_group(title)
            except Exception as exc:
                self._show_toast("warning", str(exc))
        self._sync_widgets()

    def _on_ui_subgroup_create_requested(self, group_id: str) -> None:
        if self._disposed:
            return
        title = self._prompt_group_title("新建子分组", "新建分组")
        if title is not None:
            try:
                self.create_group(title, str(group_id))
            except Exception as exc:
                self._show_toast("warning", str(exc))
        self._sync_widgets()

    def _on_ui_group_rename_requested(self, group_id: str) -> None:
        if self._disposed:
            return
        group = self.group_by_id(group_id)
        if group is None:
            return
        title = self._prompt_group_title("重命名分组", group.title)
        if title is not None:
            self.rename_group(group_id, title)
        self._sync_widgets()

    def _on_ui_group_delete_requested(self, group_id: str) -> None:
        if self._disposed:
            return
        self.delete_group(group_id)
        self._sync_widgets()

    def _on_ui_group_copy_page_requested(self, page_id: str, group_id: str) -> None:
        if self._disposed:
            return
        if self.copy_page_to_group(str(page_id), str(group_id)) is None:
            self._show_toast("warning", "复制页面到分组失败。")
        self._sync_widgets()

    def _on_ui_page_drop(self, page_id: str, target_view_id: str) -> None:
        if self._disposed:
            return
        target = self._views.get(str(target_view_id)) if target_view_id else None
        if target is not None and target.page_id is None:
            receipt = self.attach_page_to_view(target.view_id, str(page_id), activate=True)
        else:
            receipt = self.open_page_in_new_view(str(page_id), activate=True)
        if not receipt.ok:
            self._show_toast("warning", receipt.message)
        self._sync_widgets()

    def _on_ui_view_clicked(self, view_id: str) -> None:
        if self._disposed:
            return
        receipt = self.activate_view(str(view_id))
        if not receipt.ok:
            self._show_toast("warning", receipt.message)
        self._sync_widgets()

    def _on_ui_view_close_requested(self, view_id: str) -> None:
        if self._disposed:
            return
        receipt = self.close_view(str(view_id))
        if not receipt.ok:
            self._show_toast("warning", receipt.message)
        self._sync_widgets()

    def _on_ui_view_swap_requested(self, view_a: str, view_b: str) -> None:
        if self._disposed:
            return
        receipt = self.swap_views(str(view_a), str(view_b))
        if not receipt.ok:
            self._show_toast("warning", receipt.message)
        self._sync_widgets()

    def _show_toast(self, level: str, message: str) -> None:
        if self._disposed or not message:
            return
        try:
            shell = self._ctx.get_service(CORE_SHELL, required=False)
            if shell is not None and hasattr(shell, "show_toast"):
                shell.show_toast(level, str(message))
        except Exception:
            pass

    def _on_theme_changed(self, payload: Mapping[str, Any]) -> None:
        if self._disposed:
            return
        panel = self._left_panel
        if panel is not None:
            try:
                apply = getattr(panel, "apply_theme", None)
                if callable(apply):
                    apply()
            except RuntimeError:
                self._left_panel = None
            except Exception:
                pass
        grid = self._view_grid
        if grid is not None:
            try:
                grid.apply_theme()
            except RuntimeError:
                self._view_grid = None
            except Exception:
                pass
        for guide in list(self._slot_guides.values()):
            try:
                guide.apply_theme()
            except (RuntimeError, Exception):
                pass

    # ================================================================== 控件同步
    def _sync_widgets(self) -> None:
        if self._disposed or self._syncing:
            return
        self._syncing = True
        try:
            self._sync_left_panel()
            self._sync_view_grid()
        finally:
            self._syncing = False

    def _sync_left_panel(self) -> None:
        panel = self._left_panel
        if panel is None:
            return
        try:
            from .page_tree import PageTreeEntry

            sources = [
                (sid, state.display_name)
                for sid in self._source_order
                for state in [self._sources.get(sid)]
                if state is not None
            ]
            panel.source_bar.apply_sources(sources, self._active_source_id)
            from .page_tree import PageGroupEntry

            visible = self._visible_pages()
            tree_pages = [page for page in visible if page.page_id not in self._page_group]
            entries: Dict[str, Any] = {}
            for page in tree_pages:
                entries[page.page_id] = PageTreeEntry(
                    page_id=page.page_id,
                    title=page.title,
                    page_kind=page.page_kind,
                    scope_label=self._scope_label(page),
                    renameable=self._page_renameable(page),
                    deletable=not self._is_protected_page(page),
                    group_id=None,
                    icon_name=self._page_icon_name(page),
                )
            for page_id in self._page_order:
                page = self._pages.get(page_id)
                group_id = self._page_group.get(page_id)
                if page is None or group_id is None:
                    continue
                entries[page_id] = PageTreeEntry(
                    page_id=page_id,
                    title=page.title,
                    page_kind=page.page_kind,
                    scope_label=self._scope_label(page),
                    renameable=self._page_renameable(page),
                    deletable=not self._is_protected_page(page),
                    group_id=group_id,
                    icon_name=self._page_icon_name(page),
                )
            children = self._children_map(tree_pages)
            groups = [
                PageGroupEntry(group.group_id, group.title, group.parent_group_id)
                for group in self._groups
            ]
            active_page_id = self._active_page_id()
            panel.page_tree.set_pages(entries, children, active_page_id, groups)
            panel.page_tree.set_current_page(active_page_id)
        except RuntimeError:
            self._left_panel = None
        except Exception as exc:
            self._log_warning(f"同步左侧工作区面板失败：{exc}")

    def _sync_view_grid(self) -> None:
        grid = self._view_grid
        if grid is None:
            return
        try:
            from .view_grid import ViewGridEntry

            entries = []
            for view_id in self._view_order:
                view = self._views.get(view_id)
                if view is None:
                    continue
                if view.page_id is not None:
                    page = self._pages.get(view.page_id)
                    if page is not None:
                        entries.append(
                            ViewGridEntry(
                                view_id=view_id,
                                title=page.title,
                                page_kind=page.page_kind,
                                scope_label=self._scope_label(page),
                                icon_name=self._page_icon_name(page),
                            )
                        )
                        continue
                entries.append(
                    ViewGridEntry(
                        view_id=view_id,
                        title=EMPTY_VIEW_TITLE,
                        page_kind="",
                        scope_label="",
                    )
                )
            grid.set_views(entries, self._active_view_id)

            current_labels = set(self._view_order)
            for view_id in list(self._slot_guides.keys()):
                view = self._views.get(view_id)
                if view_id not in current_labels or view is None or view.page_id is not None:
                    self._remove_guide(view_id)
            for view_id in list(self._view_widgets.keys()):
                if view_id not in current_labels:
                    self._unmount_view(view_id, reason="view_closed")

            for view_id in self._view_order:
                view = self._views.get(view_id)
                if view is None:
                    continue
                if view.page_id is not None:
                    page = self._pages.get(view.page_id)
                    if page is None:
                        continue
                    self._ensure_bound_surface(view_id, page)
                else:
                    self._ensure_guide(view_id)

            focused = self._views.get(self._active_view_id) if self._active_view_id else None
            try:
                grid.set_zoomed(bool(focused is not None and focused.is_zoomed))
            except Exception:
                pass
            end_pending = getattr(grid, "end_pending", None)
            if callable(end_pending):
                end_pending()
            grid.update()
        except RuntimeError:
            self._view_grid = None
        except Exception as exc:
            self._log_warning(f"同步视图网格失败：{exc}")

    def _ensure_bound_surface(self, view_id: str, page: PageRecord) -> None:
        if view_id not in self._controllers and view_id not in self._view_widgets:
            self._mount_view(view_id, page)
        widget = self._view_widgets.get(view_id)
        grid = self._view_grid
        if grid is not None and widget is not None:
            try:
                grid.attach_surface(view_id, widget)
                widget.show()
            except RuntimeError:
                pass

    # ================================================================== 生命周期/自检
    def health_check(self) -> bool:
        if self._disposed:
            return False
        try:
            if len(self._view_order) > MAX_VIEWS:
                return False
            if len(set(self._view_order)) != len(self._view_order):
                return False
            if set(self._view_order) != set(self._views):
                return False
            if self._active_view_id is not None and self._active_view_id not in self._views:
                return False
            for view_id in self._view_order:
                view = self._views.get(view_id)
                if view is None:
                    return False
                if view.page_id is None:
                    if view.source_id is not None:
                        return False
                    if view.is_zoomed:
                        return False
                else:
                    page = self._pages.get(view.page_id)
                    if page is None or page.source_id != view.source_id:
                        return False
            if len(set(self._page_order)) != len(self._page_order):
                return False
            if set(self._page_order) != set(self._pages):
                return False
            for page in self._pages.values():
                if page.parent_page_id is not None and page.parent_page_id not in self._pages:
                    return False
            if self._active_source_id is not None and self._active_source_id not in self._sources:
                return False
            for sid in self._source_order:
                state = self._sources.get(sid)
                if state is None:
                    return False
                if state.root_page_id is not None:
                    root_page = self._pages.get(state.root_page_id)
                    if root_page is None or root_page.source_id != sid:
                        return False
            return True
        except Exception:
            return False

    def dispose(self) -> None:
        """插件停用：卸载渲染面、销毁控件并向订阅方发布页面/视图关闭事件（幂等）。"""
        if self._disposed:
            return
        self._disposed = True
        views_snapshot = [
            (view_id, self._views.get(view_id)) for view_id in list(self._view_order)
        ]
        pages_snapshot = [
            (page_id, self._pages.get(page_id)) for page_id in list(self._page_order)
        ]
        mounted_ids = list(dict.fromkeys(list(self._controllers.keys()) + list(self._view_widgets.keys())))
        for view_id in mounted_ids:
            self._unmount_view(view_id, reason="plugin_unloaded")
        for view_id in list(self._slot_guides.keys()):
            self._remove_guide(view_id)
        for view_id, view in views_snapshot:
            if view is None:
                continue
            self._publish_force(
                EVENT_WORKSPACE_VIEW_CLOSED,
                {
                    "view_id": view_id,
                    "page_id": view.page_id,
                    "source_id": view.source_id,
                    "reason": "plugin_unloaded",
                },
            )
        for page_id, page in pages_snapshot:
            if page is None:
                continue
            self._publish_force(
                EVENT_WORKSPACE_PAGE_DELETED,
                {
                    "page_id": page_id,
                    "source_id": page.source_id,
                    "page_kind": page.page_kind,
                    "parent_page_id": page.parent_page_id,
                    "cascade_root": None,
                },
            )
        grid = self._view_grid
        panel = self._left_panel
        self._view_grid = None
        self._left_panel = None
        self._dispose_widget(grid)
        self._dispose_widget(panel)
        self._controllers.clear()
        self._view_widgets.clear()
        self._slot_guides.clear()
        self._views.clear()
        self._view_order.clear()
        self._active_view_id = None
        self._pages.clear()
        self._page_order.clear()
        self._sources.clear()
        self._source_order.clear()
        self._active_source_id = None
        self._last_canvas = None
        self._pending_views.clear()
        self._auto_titles.clear()
        self._title_overridden.clear()
