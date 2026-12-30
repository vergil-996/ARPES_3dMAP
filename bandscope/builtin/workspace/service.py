# -*- coding: utf-8 -*-
"""``core.workspace`` 的随附默认实现：多数据源会话、页面树、动态视图网格与两级空白视图。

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

除冻结协议外，随附实现额外提供 ``register_source`` / ``rename_source``，
供数据加载、界面拖拽排序与测试使用；这些方法同样返回 ``WorkspaceReceipt``，不修改协议签名。
"""
from __future__ import annotations

import copy
import os
import threading
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.errors import ErrorCode, StalePluginInstanceError
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_COMPUTE,
    CORE_DATA,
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
    MAX_VIEWS,  # 保留旧导入路径的参考值，不作为工作区容量。
    PageRecord,
    SourceRecord,
    ViewRecord,
    ViewState,
    WorkspaceReceipt,
)

from .admission import admit_view

#: 空视图槽的占位标题（与控件标题条一致）。
EMPTY_VIEW_TITLE = "空白视图"

#: 拖入与新建结果页共用的资源不足提示。
VIEW_RESOURCE_MESSAGE = "可用内存不足或画布渲染负载过高"
LIMIT_TITLE = "无法新增视图"
LIMIT_SUGGESTION = (
    "请先关闭一个视图（× 只关视图、不删页面）或释放内存后重试。"
)

#: 画布渲染完成主题（canvas 发布；工程内同名常量，避免跨插件导入）。
CANVAS_VIEW_RENDERED_TOPIC = "builtin.canvas.view_rendered"
#: 宿主放行 pending 的兜底期限（对齐 1.x COVER_MAX_HOLD_S）。
PENDING_RENDER_FALLBACK_MS = 2500
#: 工作区内部通知主题（未进入 contracts 冻结清单，见交接说明）。
EVENT_WORKSPACE_VIEW_ZOOM_CHANGED = "workspace.view_zoom_changed"
EVENT_WORKSPACE_VIEW_MOUNTING = "workspace.view_mounting"
EVENT_WORKSPACE_VIEW_GEOMETRY_CHANGED = "workspace.view_geometry_changed"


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


@dataclass(frozen=True)
class _SavedSlot:
    """源切走时只保留布局和控制器导出的状态，不持有画布或控件。"""

    view_id: str
    page_id: Optional[str]
    focused: bool = False
    zoomed: bool = False
    state: Any = None
    revision: Optional[Tuple[int, int]] = None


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
    #: 源级页面树导航状态：搜索、展开、滚动、多选、分组展开（切换源时保存/恢复）。
    navigation: Optional[Dict[str, Any]] = None
    #: None 表示还没有布局，空元组表示用户已关掉最后一格。
    layout: Optional[Tuple[_SavedSlot, ...]] = None
    #: 数据服务随 data.source_loaded 载荷提供的摘要卡字段（后端/轴分配/待确认/告警）。
    summary: Optional[Dict[str, Any]] = None


@dataclass
class _ViewState:
    view_id: str
    page_id: Optional[str] = None
    source_id: Optional[str] = None
    is_zoomed: bool = False


@dataclass
class _MountFailure:
    code: ErrorCode = ErrorCode.SURFACE_UNAVAILABLE
    detail: str = ""
    restore_failed: bool = False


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

    def __init__(
        self, ctx: Any, *, view_admission: Optional[Callable[[Mapping[str, Any]], bool]] = None,
    ) -> None:
        self._ctx = ctx
        self._view_admission = admit_view if view_admission is None else view_admission
        self._disposed = False
        self._sources: Dict[str, _SourceState] = {}
        self._source_order: List[str] = []
        self._active_source_id: Optional[str] = None
        self._pages: Dict[str, PageRecord] = {}
        self._params_lock = threading.RLock()
        self._page_order: List[str] = []
        self._groups: List[PageGroup] = []
        self._page_group: Dict[str, str] = {}
        self._auto_titles: Dict[str, str] = {}
        self._title_overridden: set = set()
        self._views: Dict[str, _ViewState] = {}
        self._view_order: List[str] = []
        self._active_view_id: Optional[str] = None
        # 网格级放大：目标视图 ID（None 表示未放大）；跟随活动视图、视图不足两个自动退出。
        self._zoomed_view_id: Optional[str] = None
        # 与活动视图解耦的「当前页」：关闭最后一个视图后仍保留，用于页面树当前行高亮。
        self._current_page_id: Optional[str] = None
        # 源切换后待恢复的导航状态所属源。
        self._restore_navigation_source_id: Optional[str] = None
        # 顶栏数据源切换器组合控件（0 源隐藏 / 1 源徽标 / 2+ 可编辑下拉）。
        self._source_switcher_group: Any = None
        # 视图网格 pending 放行：最近一次 canvas 渲染完成记录与兜底定时器。
        self._last_rendered: Dict[str, str] = {}
        self._pending_timer: Any = None
        self._pending_fallback_ms = PENDING_RENDER_FALLBACK_MS
        # 最近一次视图资源不足提示（供离屏测试核对文案）。
        self._last_limit_notice: Optional[Dict[str, Any]] = None
        # 异步弹出的模态提示框引用（避免显示期间被回收）。
        self._message_boxes: List[Any] = []
        # 渲染面挂载句柄：view_id -> controller / widget
        self._controllers: Dict[str, Any] = {}
        self._view_widgets: Dict[str, Any] = {}
        self._mounting_views: set = set()
        self._slot_guides: Dict[str, Any] = {}
        self._left_panel: Any = None
        self._view_grid: Any = None
        self._syncing = False
        self._switching_layout = False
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
            state = self._export_view_state(vid)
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
            source = self._sources.get(desc.source_id)
            if source is not None and source.layout is not None and source.source_id != self._active_source_id:
                # 插件停用期间已经换源，不能把待恢复的旧页挂到前台网格。
                slots = list(source.layout)
                if not any(slot.page_id == desc.page_id for slot in slots):
                    slots.insert(desc.slot_index, _SavedSlot(
                        desc.view_id, desc.page_id,
                        desc.was_focused and not any(slot.focused for slot in slots),
                        desc.is_zoomed and not any(slot.zoomed for slot in slots),
                        desc.state, self._view_revision(page),
                    ))
                    source.layout = tuple(slots)
                continue
            if desc.view_id in self._views or self._view_for_page(desc.page_id) is not None:
                continue
            if not self._can_mount(page):
                remaining.append(desc)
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
                        controller = self._mount_view(desc.view_id, page)
            if controller is None:
                self._forget_view(view)
                remaining.append(desc)
                continue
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
            if (
                view_id in self._controllers
                or view_id in self._view_widgets
                or view_id in self._mounting_views
            ):
                continue
            view = self._views.get(view_id)
            if view is None or view.page_id is None:
                continue
            page = self._pages.get(view.page_id)
            if page is None:
                continue
            if self._provider_for(page.page_kind) is None:
                continue
            if self._can_mount(page, view_id):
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

    def current_page(self) -> Optional[PageRecord]:
        """与活动视图解耦的当前页：关闭最后一个视图后仍保留（页面树当前行高亮）。"""
        if self._disposed:
            return None
        page_id = self._current_page_id
        if page_id is None:
            return None
        page = self._pages.get(page_id)
        if page is None:
            return None
        if self._active_source_id is not None and page.source_id not in (None, self._active_source_id):
            return None
        return page

    def _snapshot_focus(self) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        return (self._active_view_id, self._active_page_id(), self._active_source_id)

    # ================================================================== 宿主协作辅助
    def _service_optional(self, service_id: str) -> Any:
        if self._ctx is None:
            return None
        try:
            return self._ctx.get_service(service_id, required=False)
        except StalePluginInstanceError:
            return None
        except Exception:
            return None

    def _data_service(self) -> Any:
        return self._service_optional(CORE_DATA)

    def _compute_service(self) -> Any:
        return self._service_optional(CORE_COMPUTE)

    @staticmethod
    def _source_summary_fields(payload: Mapping[str, Any]) -> Dict[str, Any]:
        """从 data.source_loaded 载荷提取摘要卡字段（后端/轴分配/待确认/告警）。"""
        fields: Dict[str, Any] = {}
        for key in ("backend", "assignment_summary", "needs_confirmation", "warnings", "file_name"):
            if key in payload:
                fields[key] = payload.get(key)
        if "warnings" in fields:
            fields["warnings"] = tuple(
                str(item) for item in (fields.get("warnings") or ()) if str(item)
            )
        return fields

    def _active_backend(self) -> str:
        compute = self._compute_service()
        if compute is None:
            return ""
        getter = getattr(compute, "active_backend", None)
        if not callable(getter):
            return ""
        try:
            return str(getter() or "")
        except Exception:
            return ""

    def _source_exists_in_data(self, source_id: str) -> bool:
        data = self._data_service()
        if data is None or not callable(getattr(data, "unload_source", None)):
            return False
        lister = getattr(data, "list_sources", None)
        if not callable(lister):
            return True
        try:
            records = list(lister() or ())
        except Exception:
            return False
        for record in records:
            if isinstance(record, Mapping):
                candidate = record.get("source_id")
            else:
                candidate = getattr(record, "source_id", None)
            if str(candidate or "") == str(source_id):
                return True
        return False

    def _can_close_source(self, source_id: Optional[str]) -> bool:
        if source_id is None:
            return False
        if str(source_id) not in self._sources:
            return False
        return self._source_exists_in_data(str(source_id))

    def _remember_source_navigation(self, source_id: Optional[str] = None) -> None:
        sid = str(source_id) if source_id is not None else self._active_source_id
        if not sid:
            return
        state = self._sources.get(sid)
        panel = self._left_panel
        if state is None or panel is None:
            return
        try:
            state.navigation = dict(panel.page_tree.export_navigation_state())
        except Exception:
            pass

    def _mark_navigation_restore(self, source_id: Optional[str]) -> None:
        self._restore_navigation_source_id = str(source_id) if source_id else None

    # ================================================================== 放大（专注画布）
    def _effective_zoom_target(self, candidate: Optional[str]) -> Optional[str]:
        """放大目标仅要求是已绑定页面的视图；恢复期视图可能尚未凑够两个（持久化）。"""
        if candidate is None:
            return None
        view = self._views.get(str(candidate))
        if view is None or view.page_id is None:
            return None
        return str(candidate)

    def _apply_zoom_target(self, view_id: Optional[str], *, publish: bool = True) -> Optional[str]:
        """把网格级放大目标落到指定视图并同步各视图 is_zoomed 标志。"""
        target = self._effective_zoom_target(view_id)
        old = self._zoomed_view_id
        self._zoomed_view_id = target
        for vid, view in self._views.items():
            view.is_zoomed = (vid == target)
        if publish and target != old:
            self._publish(
                EVENT_WORKSPACE_VIEW_ZOOM_CHANGED,
                {
                    "view_id": target,
                    "zoomed": target is not None,
                    "view_count": len(self._view_order),
                },
            )
            self._refresh_shell_slots()
        return target

    def _zoom_follow_active_user(self) -> None:
        """用户主动切换活动视图/页面后，网格级放大目标跟随新的活动视图。

        只由界面交互入口调用；持久化恢复直接调用 activate_view/activate_page 时
        不移动显式 set_view_zoomed 指定的放大视图（补齐挂载期间视图数不足两个的窗口）。
        """
        if self._zoomed_view_id is None:
            return
        target = self._effective_zoom_target(self._active_view_id)
        if target != self._zoomed_view_id:
            self._apply_zoom_target(target)

    def _retarget_lost_zoom(self) -> None:
        """放大目标视图被关闭时：剩余 >=2 视图则让放大跟随当前活动视图，否则退出。"""
        if self._zoomed_view_id is None or self._zoomed_view_id in self._views:
            return
        if len(self._view_order) >= 2:
            target = self._effective_zoom_target(self._active_view_id)
        else:
            target = None
        self._apply_zoom_target(target)

    def _refresh_shell_slots(self) -> None:
        shell = self._service_optional(CORE_SHELL)
        if shell is None:
            return
        refresh = getattr(shell, "refresh_slots", None)
        if callable(refresh):
            try:
                refresh()
            except Exception as exc:
                self._log_warning(f"刷新外壳槽位失败：{exc}")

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

    def _page_deletable(self, page: PageRecord) -> bool:
        """页面树可删除标记：已加载数据源的根页可删（= 关闭整份数据源），其余受保护页不可删。"""
        if self._is_root_marked(page):
            return page.source_id is not None and self._can_close_source(page.source_id)
        return not self._is_protected_page(page)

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

    def _removal_order(self, target_ids: Sequence[str]) -> List[str]:
        """清理 / 通知顺序：深的后代先走，父页最后；同层保持传入顺序。"""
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

        indexed = list(target_ids)
        return sorted(indexed, key=lambda item: (-_depth(item), indexed.index(item)))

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
        summary: Optional[Mapping[str, Any]] = None,
        separate_views: bool = True,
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
            summary=copy.deepcopy(dict(summary)) if isinstance(summary, Mapping) else None,
        )
        self._sources[sid] = state
        self._source_order.append(sid)
        if activate or self._active_source_id is None:
            previous_source = self._active_source_id
            if previous_source is not None and previous_source != sid:
                self._remember_source_navigation(previous_source)
                self._mark_navigation_restore(sid)
                # 自动主页会在 source_changed 或 data.source_loaded 回调里立刻创建。
                # 必须先收起旧网格，避免主页落到旧源焦点格。
                if separate_views:
                    previous = self._snapshot_focus()
                    self._switching_layout = True
                    try:
                        self._suspend_grid(self._sources[previous_source])
                        self._apply_zoom_target(None)
                    finally:
                        self._switching_layout = False
                    self._apply_focus(previous, None)
            self._current_page_id = state.current_page_id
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
        """移除数据源会话及其页面与对应视图（数据服务卸载数据源时调用）。

        先摘除全部视图 / 页面记录，再按子→父顺序发布事件，最后只做一次焦点回退与
        一次控件刷新（对齐 1.x detach_all_pages / _apply_delete）。
        """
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
        removal_order = self._removal_order(page_ids)
        active_changed = self._active_source_id == sid
        new_active = next((key for key in reversed(self._source_order) if key != sid), None)
        restore_layout = active_changed and new_active is not None and self._sources[new_active].layout is not None
        closed_view_events: List[Dict[str, Any]] = []
        for view_id in list(self._view_order):
            view = self._views.get(view_id)
            if view is None:
                continue
            if restore_layout or view.source_id == sid or (view.page_id is not None and view.page_id in page_set):
                closed_view_events.append(
                    {
                        "view_id": view_id,
                        "page_id": view.page_id,
                        "source_id": view.source_id,
                        "reason": "source_unloaded",
                    }
                )
                self._forget_view(view)
                self._unmount_view(view_id, reason="source_unloaded")
                self._remove_guide(view_id)
        # 先摘除全部页面记录（事件回调里查询被删页得到 None）。
        removed_pages: List[PageRecord] = []
        for page_id in removal_order:
            removed = self._pages.pop(page_id, None)
            self._page_group.pop(page_id, None)
            self._forget_page_title_state(page_id)
            if page_id in self._page_order:
                self._page_order.remove(page_id)
            if removed is not None:
                removed_pages.append(removed)
        if sid in self._sources:
            if self._current_page_id in page_set:
                self._current_page_id = None
        self._sources.pop(sid, None)
        if sid in self._source_order:
            self._source_order.remove(sid)
        if self._restore_navigation_source_id == sid:
            self._restore_navigation_source_id = None
        if active_changed:
            self._active_source_id = new_active
            if new_active is not None:
                self._mark_navigation_restore(new_active)
                next_state = self._sources.get(new_active)
                self._current_page_id = next_state.current_page_id if next_state is not None else None
            else:
                self._current_page_id = None
        # 摘除完成后统一发布关闭事件：视图关闭 → 页面删除（子→父）。
        for payload in closed_view_events:
            self._publish(EVENT_WORKSPACE_VIEW_CLOSED, payload)
        for removed in removed_pages:
            self._publish(
                EVENT_WORKSPACE_PAGE_DELETED,
                {
                    "page_id": removed.page_id,
                    "source_id": removed.source_id,
                    "page_kind": removed.page_kind,
                    "parent_page_id": removed.parent_page_id,
                    "cascade_root": None,
                },
            )
        if len(self._view_order) < 2:
            self._apply_zoom_target(None)
        desired: Optional[str]
        if restore_layout:
            restored = self._restore_grid(self._sources[new_active], None)
            desired = restored.view_id
            if not restored.ok:
                self._show_toast("warning", restored.message)
        elif previous[0] is None and self._active_view_id is None:
            # 回滚临时来源时不要为原本未聚焦的工作区新建或激活视图。
            desired = None
        elif active_changed and self._active_source_id is not None:
            next_page_id = self._default_page_for_source(self._active_source_id)
            if next_page_id is not None:
                page = self._pages.get(next_page_id)
                if page is not None:
                    desired = self._prepare_display_page(page).view_id
                else:
                    desired = None
            else:
                desired = (
                    self._active_view_id
                    if self._active_view_id in self._views
                    else (self._view_order[0] if self._view_order else None)
                )
        else:
            desired = (
                self._active_view_id
                if self._active_view_id in self._views
                else (self._view_order[0] if self._view_order else None)
            )
        changed = self._apply_focus(previous, desired)
        if self._zoomed_view_id is not None:
            self._retarget_lost_zoom()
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
        summary_fields = self._source_summary_fields(payload)
        if payload.get("updated") is True and sid in self._sources:
            # 原地改轴：数据服务重发 data.source_loaded（updated=True），更新源记录与摘要卡。
            state = self._sources[sid]
            if summary_fields:
                merged = dict(state.summary or {})
                merged.update(summary_fields)
                state.summary = merged
            display_name = str(payload.get("display_name") or "").strip()
            if display_name:
                state.display_name = self._unique_source_name(display_name, exclude_source_id=sid)
            if payload.get("file_path") is not None:
                state.file_path = str(payload.get("file_path"))
            if payload.get("shape"):
                try:
                    state.shape = tuple(int(value) for value in payload.get("shape") or ())
                except (TypeError, ValueError):
                    pass
            if payload.get("dims"):
                state.dims = tuple(str(value) for value in payload.get("dims") or ())
            state.data_generation = generation
            self._sync_widgets()
            return
        self.register_source(
            source_id=sid,
            display_name=str(payload.get("display_name") or ""),
            file_path=payload.get("file_path"),
            shape=payload.get("shape") or (),
            dims=payload.get("dims") or (),
            data_generation=generation,
            activate=bool(is_active) if is_active is not None else True,
            summary=summary_fields or None,
            # 禁用自动主页的导入由调用方显式安排视图（例如复现文件的多源布局）。
            separate_views=bool(payload.get("auto_open", True)),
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

    def _export_view_state(self, view_id: str) -> Any:
        exporter = getattr(self._controllers.get(view_id), "export_view_state", None)
        if callable(exporter):
            try:
                return exporter()
            except Exception as exc:
                self._log_warning(f"导出视图状态失败 {view_id}: {exc}")
        return None

    def _view_revision(self, page: PageRecord) -> Tuple[int, int]:
        source = self._sources.get(page.source_id)
        return (source.data_generation if source else 0, page.provenance.get("params_revision", 0))

    def _suspend_grid(self, source: _SourceState, view_ids: Optional[Sequence[str]] = None) -> None:
        """整组摘下旧源视图，保留其页面、空槽和排列，期间不逐格回退焦点。"""
        ids = self._view_order if view_ids is None else view_ids
        views = [self._views[vid] for vid in ids if vid in self._views]
        focused = self._active_view_id
        self._active_view_id = None
        layout = []
        for view in views:
            state = self._export_view_state(view.view_id)
            self._forget_view(view)
            self._unmount_view(view.view_id, reason="source_switched")
            self._remove_guide(view.view_id)
            # 卸载时画布可能把最终相机写回页面，取写回后的修订。
            page = self._pages.get(view.page_id)
            layout.append(_SavedSlot(
                view.view_id, view.page_id, view.view_id == focused, view.is_zoomed,
                state, self._view_revision(page) if page is not None else None,
            ))
        if layout or (source.current_page_id is not None and source.layout is None):
            source.layout = tuple(layout)
        for view in views:
            self._publish(EVENT_WORKSPACE_VIEW_CLOSED, {
                "view_id": view.view_id, "page_id": view.page_id,
                "source_id": view.source_id, "reason": "source_switched",
            })

    def _source_slots(self, source: _SourceState) -> Tuple[_SavedSlot, ...]:
        if source.layout == ():
            return ()
        # 在后台删除页面后不要复活原槽。原焦点页已删除时，选中第一张存活页面。
        slots = tuple(
            slot for slot in source.layout or ()
            if slot.page_id is None or slot.page_id in self._pages
        )
        if slots:
            if any(slot.focused for slot in source.layout) and not any(slot.focused for slot in slots):
                first = next((slot for slot in slots if slot.page_id), slots[0])
                slots = tuple(replace(slot, focused=True) if slot is first else slot for slot in slots)
            return slots
        page_id = self._default_page_for_source(source.source_id)
        return (_SavedSlot(self._new_id(self._views), page_id, focused=True),) if page_id else ()

    def _focus_slot(self, slots: Tuple[_SavedSlot, ...], page_id: str) -> Tuple[_SavedSlot, ...]:
        """从分组等入口点选另一源的页时，在目标源自己的网格中执行切页。"""
        index = next((i for i, slot in enumerate(slots) if slot.page_id == page_id), None)
        if index is None:
            index = next((i for i, slot in enumerate(slots) if slot.focused), len(slots))
            if index == len(slots):
                return (*slots, _SavedSlot(self._new_id(self._views), page_id, focused=True))
            target = _SavedSlot(slots[index].view_id, page_id, zoomed=slots[index].zoomed)
            slots = (*slots[:index], target, *slots[index + 1:])
        return tuple(replace(slot, focused=i == index) for i, slot in enumerate(slots))

    def _restore_grid(
        self, source: _SourceState, outgoing: Optional[_SourceState], *, page_id: Optional[str] = None,
    ) -> WorkspaceReceipt:
        """先验证并挂好目标布局。任一格失败时撤回本次挂载，原网格和焦点保持不变。"""
        old_ids = tuple(self._view_order)
        slots = self._source_slots(source)
        if page_id is not None:
            slots = self._focus_slot(slots, page_id)
        staged: List[_ViewState] = []
        failure = _MountFailure()
        self._switching_layout = True
        try:
            for slot in slots:
                page = self._pages.get(slot.page_id) if slot.page_id else None
                if slot.page_id and page is None:
                    failure.detail = "目标页面已删除。"
                    break
                if not self._can_mount(page, slot.view_id):
                    failure.code = ErrorCode.VIEW_LIMIT
                    break
                view_id = self._create_view_record(page, failure=failure, view_id=slot.view_id, publish=False)
                if view_id is None:
                    break
                staged.append(self._views[view_id])
                # 后台编辑过的页按最新参数绘制，旧的帧、旋转等不得盖回去。
                if slot.state is not None and page is not None and slot.revision == self._view_revision(page):
                    try:
                        self._controllers[view_id].restore_view_state(slot.state)
                    except Exception as exc:
                        failure.detail = f"恢复视图状态失败：{exc}"
                        break
            if failure.detail or len(staged) != len(slots) or any(self._views.get(v.view_id) is not v for v in staged):
                for view in staged:
                    if self._views.get(view.view_id) is view:
                        self._unmount_view(view.view_id, reason="mount_failed")
                        self._forget_view(view)
                if failure.code == ErrorCode.VIEW_LIMIT:
                    self._notify_view_limit()
                    message = self._view_limit_message()
                else:
                    message = "无法恢复数据源视图。" + failure.detail
                return self._fail(failure.code, message, source_id=source.source_id)

            if outgoing is not None:
                self._suspend_grid(outgoing, old_ids)
            source.layout = None
            self._active_source_id = source.source_id
            self._current_page_id = source.current_page_id
            self._mark_navigation_restore(source.source_id)
            for view in staged:
                if self._views.get(view.view_id) is view:
                    self._publish_view_opened(view)
            zoom = next((s.view_id for s in slots if s.zoomed), None)
            self._apply_zoom_target(zoom if len(slots) >= 2 else None)
            focus = next((s for s in slots if s.focused), None)
            return self._ok("已切换数据源。", source_id=source.source_id,
                            page_id=focus.page_id if focus else None,
                            view_id=focus.view_id if focus else None, view_opened=bool(staged))
        finally:
            self._switching_layout = False

    def switch_source(self, source_id: str) -> WorkspaceReceipt:
        return self._switch_source(str(source_id))

    def _switch_source(self, sid: str, *, page_id: Optional[str] = None) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        if self._switching_layout:
            return self._fail(ErrorCode.REVISION_CONFLICT, "正在切换数据源。")
        if sid not in self._sources:
            return self._fail(ErrorCode.SOURCE_NOT_FOUND, f"数据源不存在：{sid}", source_id=sid)
        # 关闭前台源后自动恢复可能因资源不足失败，保留原布局以便重试。
        if self._active_source_id == sid and (self._sources[sid].layout is None or self._view_order):
            return self._ok(
                "已处于该数据源。",
                source_id=sid,
                page_id=self._active_page_id(),
                view_id=self._active_view_id,
            )
        previous = self._snapshot_focus()
        target_page_id = page_id or self._default_page_for_source(sid)
        # 显式跨源并排时，切到同一网格内已有的页面只移交焦点。
        if target_page_id and self._view_for_page(target_page_id) is not None:
            return self.activate_page(target_page_id)
        self._remember_source_navigation(self._active_source_id)
        prepared = self._restore_grid(self._sources[sid], self._sources.get(previous[2]), page_id=page_id)
        if not prepared.ok:
            self._sync_widgets()
            return prepared
        changed = self._apply_focus(previous, prepared.view_id)
        self._sync_widgets()
        return replace(prepared, message="已切换数据源。", focused=bool(changed))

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
        parent_page: Optional[PageRecord] = None
        if parent_page_id is not None:
            parent_page = self._pages.get(str(parent_page_id))
            if parent_page is None:
                return self._fail(
                    ErrorCode.PAGE_NOT_FOUND,
                    f"父页面不存在：{parent_page_id}",
                    page_id=str(parent_page_id),
                )
        resolved_source = source_id
        if parent_page is not None and source_id is None:
            resolved_source = parent_page.source_id
        if resolved_source is None:
            if requires_source:
                resolved_source = self._active_source_id if parent_page is None else None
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
        if parent_page is not None:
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
        target_view = self._views.get(target_id)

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

        # 页型初始化可以同步调用工作区。初始化期间删除、改参或换绑不得留下孤儿页。
        if resolved_source is not None and resolved_source not in self._sources:
            return self._fail(ErrorCode.SOURCE_NOT_FOUND, "初始化期间来源已卸载。", source_id=resolved_source)
        if parent_page is not None:
            current = self._pages.get(parent_page.page_id)
            if current is None or current.provenance.get("params_revision", 0) != parent_page.provenance.get("params_revision", 0):
                return self._fail(ErrorCode.REVISION_CONFLICT, "初始化期间父页已变化。", page_id=parent_page.page_id)
        if target_id is not None:
            current_view = self._views.get(target_id)
            if current_view is None or current_view.page_id != target_view.page_id:
                return self._fail(ErrorCode.REVISION_CONFLICT, "初始化期间目标视图已变化。", view_id=target_id)
        source_state = self._sources.get(resolved_source) if resolved_source is not None else None
        if parent_page is not None and "display_smoothing" not in initial_params:
            parent_params = parent_page.provenance.get("params") if isinstance(parent_page.provenance, Mapping) else None
            if isinstance(parent_params, Mapping) and "display_smoothing" in parent_params:
                initial_params["display_smoothing"] = parent_params["display_smoothing"]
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

        if target_id is not None or open_view or activate:
            if target_id is not None:
                message = "已创建页面并绑定到目标视图。"
            elif open_view:
                message = "已创建页面并打开新视图。"
            else:
                message = "已创建页面并激活。"
            return self._display_page(
                page, message, target_id=target_id, new_view=open_view,
                activate=activate, registered=True,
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
        target_id = self._active_view_id if activate and not open_view else None
        precheck = fail_on_view_limit and (open_view or target_id is not None)
        if precheck and not self._can_mount(source_page, target_id):
            return self._fail(
                ErrorCode.VIEW_LIMIT, self._view_limit_message(), source_id=source_page.source_id,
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

        if self._pages.get(source_page.page_id) is not source_page:
            return self._fail(ErrorCode.REVISION_CONFLICT, "复制期间原页面已变化。", page_id=source_page.page_id)
        new_page_id = self._new_id(self._pages)
        requested_title = str(title).strip() if title is not None else ""
        base_title = requested_title or f"{source_page.title} 副本"
        final_title = self._unique_title(base_title)
        provenance: Dict[str, Any] = copy.deepcopy(dict(source_page.provenance))
        provenance.pop("root_page", None)
        provenance.pop("params_revision", None)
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

        if open_view or target_id is not None:
            return self._display_page(
                page, "已复制页面并打开新视图。" if open_view else "已复制页面。",
                target_id=target_id, new_view=open_view, activate=activate,
                registered=True, prechecked=precheck,
            )
        self._sync_widgets()
        return self._ok(
            "已复制页面。", source_id=page.source_id, page_id=new_page_id, page_registered=True,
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
        expected_params_revision: Optional[int] = None,
    ) -> WorkspaceReceipt:
        """键级合并。参数修订从 0 起计，与页型反序列化所用 state_version 独立。"""
        if self._disposed:
            return self._stale()
        pid = str(page_id)
        page = self._pages.get(pid)
        if page is None:
            return self._fail(ErrorCode.PAGE_NOT_FOUND, f"页面不存在：{pid}", page_id=pid)
        if not isinstance(params, Mapping):
            return self._fail(ErrorCode.INVALID_PARAMS, "页面参数必须是映射。", page_id=pid, source_id=page.source_id)
        patch = {str(key): copy.deepcopy(value) for key, value in params.items()}
        with self._params_lock:
            current = self._pages.get(pid)
            if current is None:
                return self._fail(ErrorCode.PAGE_NOT_FOUND, f"页面不存在：{pid}", page_id=pid)
            revision = current.provenance.get("params_revision", 0)
            if expected_params_revision is not None and (
                type(expected_params_revision) is not int or expected_params_revision != revision
            ):
                return self._fail(ErrorCode.REVISION_CONFLICT, "目标页参数已改变，请重新读取。",
                                  page_id=pid, source_id=current.source_id)
            # 2.x 路径编辑器持有 params 活引用。只替换外层记录，让在途任务可比较独立修订。
            existing = current.provenance.get("params")
            merged = existing if isinstance(existing, dict) else dict(existing or {})
            merged.update(patch)
            updated = replace(current, provenance=dict(current.provenance, params=merged, params_revision=revision + 1))
            self._pages[pid] = updated
        self._publish(
            EVENT_WORKSPACE_PAGE_UPDATED,
            {
                "page_id": pid,
                "source_id": updated.source_id,
                "title": updated.title,
                "reason": "params",
                "params_revision": revision + 1,
                "recompute": bool(recompute),
                "page": updated,
                "params": copy.deepcopy(patch),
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
        if self._pages.get(source.page_id) is not source:
            return None
        new_page_id = self._new_id(self._pages)
        title = self._unique_title(f"{source.title} 副本")
        provenance: Dict[str, Any] = copy.deepcopy(dict(source.provenance))
        provenance.pop("root_page", None)
        provenance.pop("params_revision", None)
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

    def _fallback_page_for(self, current_page_id: Optional[str], removed_set: set) -> Optional[str]:
        """删除前沿当前页来源链求最近存活祖先（1.x delete_pages 规则）。"""
        cursor = current_page_id
        source_id: Optional[str] = None
        visited = set()
        while cursor is not None and cursor in removed_set and cursor not in visited:
            visited.add(cursor)
            page = self._pages.get(cursor)
            if page is None:
                cursor = None
                break
            if page.source_id is not None:
                source_id = page.source_id
            cursor = page.parent_page_id
            if cursor is None and page.source_id is not None:
                state = self._sources.get(page.source_id)
                cursor = state.root_page_id if state is not None else None
        if cursor is not None and cursor not in removed_set and cursor in self._pages:
            return cursor
        if source_id is None and current_page_id is not None:
            page = self._pages.get(current_page_id)
            if page is not None:
                source_id = page.source_id
        if source_id is not None:
            state = self._sources.get(source_id)
            root_id = state.root_page_id if state is not None else None
            if root_id is not None and root_id not in removed_set and root_id in self._pages:
                return root_id
            for page_id in self._page_order:
                candidate = self._pages.get(page_id)
                if (
                    candidate is not None
                    and candidate.source_id == source_id
                    and page_id not in removed_set
                ):
                    return page_id
        return None

    def _close_source_for_root(self, page: PageRecord) -> WorkspaceReceipt:
        """删除可关闭的根页 = 关闭整份数据源（经数据服务公开卸载路径）。"""
        sid = page.source_id
        if sid is None:
            return self._fail(
                ErrorCode.PROTECTED_PAGE,
                "受保护的根页面不能删除。",
                source_id=sid,
                page_id=page.page_id,
            )
        previous = self._snapshot_focus()
        data = self._data_service()
        unload = getattr(data, "unload_source", None) if data is not None else None
        if not callable(unload):
            return self._fail(
                ErrorCode.PROTECTED_PAGE,
                "受保护的根页面不能删除。",
                source_id=sid,
                page_id=page.page_id,
            )
        try:
            receipt = unload(str(sid))
        except Exception as exc:
            return self._fail(
                ErrorCode.INVALID_PARAMS,
                f"关闭数据源失败：{exc}",
                source_id=sid,
                page_id=page.page_id,
            )
        if receipt is not None and bool(getattr(receipt, "ok", True)) is False:
            return self._fail(
                ErrorCode.INVALID_PARAMS,
                str(getattr(receipt, "message", "") or "关闭数据源失败。"),
                source_id=sid,
                page_id=page.page_id,
            )
        if str(sid) in self._sources:
            # 数据服务未发布 source_unloaded（测试替身）时由工作区补做同一事务。
            self.unregister_source(str(sid))
        else:
            self._sync_widgets()
        changed = self._snapshot_focus() != previous
        return self._ok(
            "已关闭数据源。",
            source_id=str(sid),
            page_id=page.page_id,
            view_id=self._active_view_id,
            focused=bool(changed),
        )

    def delete_pages(self, page_ids: Sequence[str]) -> WorkspaceReceipt:
        """批量删除分支：一次事务、先摘除全部记录再按子→父发布事件、只回退一次。"""
        if self._disposed:
            return self._stale()
        raw_ids = [str(pid) for pid in (page_ids or ())]
        existing = [pid for pid in raw_ids if pid in self._pages]
        if not existing:
            first = raw_ids[0] if raw_ids else ""
            return self._fail(ErrorCode.PAGE_NOT_FOUND, f"页面不存在：{first}", page_id=first)
        first_page = self._pages[existing[0]]
        # 删除根页 = 关闭整份数据源（仅在数据源已加载、可经数据服务卸载时）。
        for pid in existing:
            page = self._pages.get(pid)
            if page is None:
                continue
            if self._is_root_marked(page):
                if page.source_id is not None and self._can_close_source(page.source_id):
                    return self._close_source_for_root(page)
                return self._fail(
                    ErrorCode.PROTECTED_PAGE,
                    "受保护的根页面不能删除。",
                    source_id=page.source_id,
                    page_id=pid,
                )
        removed_ids: List[str] = []
        seen = set()
        for pid in existing:
            branch: List[str] = []
            stack = [pid]
            visited = set()
            while stack:
                current = stack.pop()
                if current in visited:
                    continue
                visited.add(current)
                branch.append(current)
                for candidate_id, candidate in self._pages.items():
                    if candidate.parent_page_id == current and candidate_id not in visited:
                        stack.append(candidate_id)
            blocked = any(
                self._is_protected_page(self._pages[t])
                for t in branch
                if t in self._pages
            )
            if blocked:
                continue
            for target in branch:
                if target not in seen:
                    seen.add(target)
                    removed_ids.append(target)
        if not removed_ids:
            return self._fail(
                ErrorCode.PROTECTED_PAGE,
                "受保护的根页面不能删除。",
                source_id=first_page.source_id,
                page_id=first_page.page_id,
            )
        previous = self._snapshot_focus()
        old_active_id = self._active_view_id
        removed_set = set(removed_ids)
        current_before = self._current_page_id or self._active_page_id()
        current_removed = current_before in removed_set
        fallback_id = self._fallback_page_for(current_before, removed_set)
        removal_order = self._removal_order(
            [pid for pid in self._page_order if pid in removed_set]
        )
        closed_view_events: List[Dict[str, Any]] = []
        for view_id in list(self._view_order):
            view = self._views.get(view_id)
            if view is None or view.page_id not in removed_set:
                continue
            closed_view_events.append(
                {
                    "view_id": view_id,
                    "page_id": view.page_id,
                    "source_id": view.source_id,
                    "reason": "page_deleted",
                }
            )
            self._unmount_view(view_id, reason="view_closed")
            self._remove_guide(view_id)
            self._views.pop(view_id, None)
            self._view_order.remove(view_id)
            self._remove_grid_surface(view_id)
        # 先摘除全部待删页面记录与索引，再统一发布事件。
        removed_pages: List[PageRecord] = []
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
            removed_pages.append(removed)
        for payload in closed_view_events:
            self._publish(EVENT_WORKSPACE_VIEW_CLOSED, payload)
        for removed in removed_pages:
            self._publish(
                EVENT_WORKSPACE_PAGE_DELETED,
                {
                    "page_id": removed.page_id,
                    "source_id": removed.source_id,
                    "page_kind": removed.page_kind,
                    "parent_page_id": removed.parent_page_id,
                    "cascade_root": first_page.page_id,
                },
            )
        if len(self._view_order) < 2:
            self._apply_zoom_target(None)
        desired: Optional[str] = None
        if current_removed:
            self._current_page_id = None
            target_fallback = fallback_id if fallback_id in self._pages else None
            if target_fallback is not None:
                page = self._pages[target_fallback]
                desired = self._prepare_display_page(page).view_id
                self._current_page_id = target_fallback
                state = self._sources.get(page.source_id) if page.source_id is not None else None
                if state is not None:
                    state.current_page_id = target_fallback
            else:
                desired = None
        else:
            self._current_page_id = current_before if current_before in self._pages else None
            if self._active_view_id in self._views:
                desired = self._active_view_id
            elif old_active_id is not None:
                # 只有原焦点消失才需要回退。撤销后台登记页时保留无焦点状态。
                existing_for_current = (
                    self._view_for_page(self._current_page_id)
                    if self._current_page_id is not None
                    else None
                )
                if existing_for_current is not None:
                    desired = existing_for_current
                elif self._view_order:
                    desired = self._view_order[0]
                else:
                    desired = None
        changed = self._apply_focus(previous, desired)
        if self._zoomed_view_id is not None:
            self._retarget_lost_zoom()
        self._sync_widgets()
        return self._ok(
            "页面已删除。",
            source_id=first_page.source_id,
            page_id=first_page.page_id,
            view_id=self._active_view_id,
            focused=bool(changed),
        )

    def delete_page(self, page_id: str) -> WorkspaceReceipt:
        """删除页面及其全部后代（与批量删除共用同一事务入口）。"""
        return self.delete_pages([page_id])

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

    @staticmethod
    def _workspace_page_params(page: PageRecord) -> Dict[str, Any]:
        provenance = page.provenance if isinstance(page.provenance, Mapping) else {}
        params = provenance.get("params")
        return dict(params) if isinstance(params, Mapping) else {}

    def _page_surface_kind(self, page: PageRecord) -> str:
        """解析页面有效渲染面类型：优先可选 surface_kind_for(page)，回退静态 surface_kind。"""
        provider = self._provider_for(page.page_kind)
        if provider is None:
            return ""
        resolver = getattr(provider, "surface_kind_for", None)
        if callable(resolver):
            try:
                resolved = resolver(page)
            except Exception:
                resolved = None
            if isinstance(resolved, str) and resolved.strip():
                return resolved.strip()
        surface_kind = str(getattr(provider, "surface_kind", "") or "").strip()
        if surface_kind == "2d":
            params = self._workspace_page_params(page)
            source_view = params.get("source_view")
            frozen = params.get("derivative_snapshot")
            if isinstance(source_view, str) and source_view.strip().lower() == "3d":
                return "3d"
            if isinstance(frozen, Mapping) and str(frozen.get("view") or "").strip().lower() == "3d":
                return "3d"
        return surface_kind

    @staticmethod
    def _page_has_sliced_state(params: Mapping[str, Any]) -> bool:
        """页面参数是否处于单层切片态（与 1.x 主页切片判定同构，不按 page_kind 硬编码）。"""
        for key in ("slice_info", "home_slice_info"):
            info = params.get(key)
            if isinstance(info, Mapping) and info and "axis" in info:
                return True
        if params.get("slice_axis") is not None:
            return True
        regions = params.get("crop_regions")
        if isinstance(regions, (list, tuple)) and regions:
            for region in regions:
                if not isinstance(region, Mapping):
                    return True
                view = region.get("view")
                if view == "3d":
                    bounds = region.get("bounds") or ()
                    if len(bounds) != 6:
                        return True
                    try:
                        collapsed = [
                            index
                            for index in range(3)
                            if float(bounds[2 * index]) == float(bounds[2 * index + 1])
                        ]
                    except (TypeError, ValueError):
                        return True
                    if len(collapsed) == 1:
                        return True
                    continue
                # 2D 裁区或未知裁区视图表示页面处于切片态/非法，不能作为 3D 来源。
                return True
        return False

    def _is_return_3d_target(self, page: PageRecord) -> bool:
        if self._page_surface_kind(page) != "3d":
            return False
        return not self._page_has_sliced_state(self._workspace_page_params(page))

    def resolve_return_3d_page(self, page_id: str) -> Optional[str]:
        """解析该页面可返回的 3D 来源页 ID；仅返回有效的三维来源页。

        显式 ``3d_source_page_id`` / ``source_3d`` 优先于直接 ``source_page_id``；
        候选页必须存在、有效渲染面为 3D 且不处于切片态（2D 切片分析结果页返回 None）。
        """
        if self._disposed:
            return None
        pid = str(page_id)
        page = self._pages.get(pid)
        if page is None:
            return None
        params = self._workspace_page_params(page)
        candidates: List[str] = []

        def _add(value: Any) -> None:
            if value:
                candidates.append(str(value))

        _add(params.get("3d_source_page_id"))
        source_3d = params.get("source_3d")
        if isinstance(source_3d, Mapping):
            _add(source_3d.get("source_page_id") or source_3d.get("3d_source_page_id"))
        _add(params.get("source_page_id"))
        if page.parent_page_id:
            candidates.append(str(page.parent_page_id))
        for candidate in candidates:
            if candidate == pid:
                continue
            target = self._pages.get(candidate)
            if target is not None and self._is_return_3d_target(target):
                return candidate
        return None

    def open_empty_view(self, *, activate: bool = True) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        if not self._can_mount(None):
            self._notify_view_limit()
            return self._fail(ErrorCode.VIEW_LIMIT, self._view_limit_message())
        previous = self._snapshot_focus()
        view_id = self._create_view_record(None)
        if view_id is None:
            return self._fail(ErrorCode.VIEW_NOT_FOUND, "新增的空白视图已关闭。")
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
        return self._display_page(page, "页面已绑定到视图。", target_id=vid, activate=activate)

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
        return self._display_page(page, "已在新视图中打开页面。", new_view=True, activate=activate)

    def activate_view(self, view_id: str) -> WorkspaceReceipt:
        if self._disposed:
            return self._stale()
        vid = str(view_id)
        view = self._views.get(vid)
        if view is None:
            return self._fail(ErrorCode.VIEW_NOT_FOUND, f"视图不存在：{vid}", view_id=vid)
        if view.page_id is not None:
            page = self._pages.get(view.page_id)
            if page is None:
                return self._fail(ErrorCode.PAGE_NOT_FOUND, "视图绑定的页面已删除。", view_id=vid)
            return self._display_page(page, "视图已激活。", target_id=vid)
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
        if page.source_id and page.source_id != self._active_source_id and self._view_for_page(pid) is None:
            return self._switch_source(page.source_id, page_id=pid)
        return self._display_page(page, "页面已激活。")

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
            self._apply_zoom_target(None)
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
        self._retarget_lost_zoom()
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
            # 恢复期视图可能尚未凑够两个：保留显式指定的放大视图（网格自身按 can_zoom 收起单视图）。
            self._apply_zoom_target(vid)
        else:
            # 放大是网格级状态：任意视图取消都退出放大。
            self._apply_zoom_target(None)
        self._sync_widgets()
        return self._ok(
            "已更新视图放大状态。",
            view_id=vid,
            page_id=view.page_id,
            source_id=view.source_id,
        )

    # ================================================================== 内部视图/焦点
    def _can_mount(self, page: Optional[PageRecord], view_id: Optional[str] = None) -> bool:
        source = self._sources.get(page.source_id) if page is not None else None
        request = {
            "operation": "open_empty" if page is None else ("bind_page" if view_id else "open_page"),
            "view_count": len(self._view_order),
            "controller_count": len(self._controllers),
            "mounting_count": len(self._mounting_views),
            "view_id": view_id,
            "page_id": page.page_id if page else None,
            "surface_kind": self._page_surface_kind(page) if page else "empty",
            "source_shape": source.shape if source is not None else (),
        }
        try:
            return bool(self._view_admission(request))
        except Exception as exc:
            self._log_warning(f"无法检查视图资源，已暂停新增挂载：{exc}")
            return False

    def _display_page(
        self, page: PageRecord, message: str, *, activate: bool = True,
        target_id: Optional[str] = None, new_view: bool = False,
        registered: bool = False, prechecked: bool = False,
    ) -> WorkspaceReceipt:
        previous = self._snapshot_focus()
        prepared = self._prepare_display_page(
            page, target_id=target_id, new_view=new_view, registered=registered,
            prechecked=prechecked, message=message,
        )
        if prepared.ok:
            changed = self._apply_focus(previous, prepared.view_id if activate else previous[0])
            prepared = replace(prepared, focused=activate and changed)
        self._sync_widgets()
        return prepared

    def _prepare_display_page(
        self, page: PageRecord, *, target_id: Optional[str] = None, new_view: bool = False,
        registered: bool = False, prechecked: bool = False, message: str = "页面已激活。",
    ) -> WorkspaceReceipt:
        """先取得真实挂载，再让调用方提交焦点。创建和复制失败时保留已登记页。"""
        if self._disposed:
            return self._stale()
        page = self._pages.get(page.page_id)
        if page is None:
            return self._fail(ErrorCode.PAGE_NOT_FOUND, "准备显示时页面已删除。")
        fields = dict(source_id=page.source_id, page_id=page.page_id, page_registered=registered)
        # 同一页只绑定一次，聚焦已挂载的页面不消耗新的渲染资源。
        existing = self._view_for_page(page.page_id)
        if existing is not None:
            if existing in self._controllers:
                canvas = self._resolve_canvas()
                try:
                    if canvas is not None and existing in canvas.attached_views():
                        return self._ok("页面已在视图中打开。", view_id=existing, **fields)
                except Exception as exc:
                    return self._fail(ErrorCode.SURFACE_UNAVAILABLE, f"无法核对画布挂载：{exc}", **fields)
            target_id = existing
        elif target_id is None and not new_view and self._active_view_id in self._views:
            target_id = self._active_view_id
        if target_id is not None and target_id not in self._views:
            return self._fail(ErrorCode.VIEW_NOT_FOUND, "目标视图已关闭。", **fields)
        if target_id in self._mounting_views:
            return self._fail(ErrorCode.SURFACE_UNAVAILABLE, "目标视图正在挂载。", **fields)
        if not prechecked and not self._can_mount(page, target_id):
            self._notify_view_limit(page.page_id, page.title)
            return self._fail(ErrorCode.VIEW_LIMIT, self._view_limit_message(page.title), **fields)
        failure = _MountFailure()
        if target_id is None:
            view_id = self._create_view_record(page, failure=failure)
        else:
            view_id = target_id if self._assign_page_to_view(target_id, page, failure=failure) else None
        if view_id is None:
            if failure.code == ErrorCode.VIEW_LIMIT:
                self._notify_view_limit(page.page_id, page.title)
                message = self._view_limit_message(page.title)
            else:
                message = "画布挂载或首帧渲染失败，页面未打开。" + failure.detail
            if failure.restore_failed:
                message += "原页面的视图绑定已保留，画布暂时无法恢复。"
            return self._fail(
                failure.code, message,
                source_id=page.source_id, page_id=page.page_id,
                page_registered=registered and page.page_id in self._pages,
            )
        return self._ok(message, view_id=view_id, view_opened=target_id is None, **fields)

    def _forget_view(self, view: _ViewState) -> None:
        """移除指定槽位的记录，避免误删挂载回调中新建的绑定。"""
        vid = view.view_id
        if vid in self._views and self._views[vid] is not view:
            return
        self._views.pop(vid, None)
        if vid in self._view_order:
            self._view_order.remove(vid)
        self._last_rendered.pop(vid, None)

    def _create_view_record(
        self, page: Optional[PageRecord], *, failure: Optional[_MountFailure] = None,
        view_id: Optional[str] = None, publish: bool = True,
    ) -> Optional[str]:
        if view_id is not None and view_id in self._views:
            return None
        view_id = view_id or self._new_id(self._views)
        view = _ViewState(
            view_id=view_id,
            page_id=page.page_id if page is not None else None,
            source_id=page.source_id if page is not None else None,
        )
        self._views[view_id] = view
        self._view_order.append(view_id)
        if page is not None and self._mount_view(view_id, page, failure=failure) is None:
            self._forget_view(view)
            return None
        if publish:
            self._publish_view_opened(view)
        return view_id if self._views.get(view_id) is view else None

    def _publish_view_opened(self, view: _ViewState) -> None:
        view_id = view.view_id
        self._publish(
            EVENT_WORKSPACE_VIEW_OPENED,
            {
                "view_id": view_id,
                "slot_index": self._view_order.index(view_id),
                "view_state": ViewState.BOUND.value if view.page_id is not None else ViewState.EMPTY.value,
                "page_id": view.page_id,
                "source_id": view.source_id,
            },
        )

    def _assign_page_to_view(
        self, view_id: str, page: PageRecord, *, failure: _MountFailure,
    ) -> bool:
        view = self._views.get(view_id)
        if view is None:
            return False
        old_page = self._pages.get(view.page_id)
        state = None
        if view_id in self._controllers:
            state = self._export_view_state(view_id)
            self._unmount_view(view_id, reason="page_switched")
        self._remove_guide(view_id)
        view.page_id = page.page_id
        view.source_id = page.source_id
        if self._mount_view(view_id, page, failure=failure) is not None:
            return True
        if self._views.get(view_id) is not view or view.page_id != page.page_id:
            return False
        # 画布按槽位 ID 挂载，换页失败后用原页及其视角恢复，空槽由网格重建引导。
        old_page = self._pages.get(old_page.page_id) if old_page is not None else None
        view.page_id = old_page.page_id if old_page else None
        view.source_id = old_page.source_id if old_page else None
        if old_page is not None and old_page.page_id != page.page_id:
            controller = self._mount_view(view_id, old_page)
            if controller is None:
                failure.restore_failed = True
                self._log_warning(f"原视图暂时无法恢复画布 {view_id}")
            elif state is not None:
                try:
                    controller.restore_view_state(state)
                except Exception as exc:
                    self._log_warning(f"恢复视图状态失败 {view_id}: {exc}")
        return False

    def _apply_focus(
        self,
        previous: Tuple[Optional[str], Optional[str], Optional[str]],
        new_focused_id: Optional[str],
    ) -> bool:
        prev_view, prev_page, prev_source = previous
        old_view = self._active_view_id
        old_source = self._active_source_id
        if new_focused_id is not None and new_focused_id not in self._views:
            new_focused_id = None
        if new_focused_id is not None:
            self._active_view_id = new_focused_id
        elif new_focused_id is None:
            self._active_view_id = None
        view = self._views.get(self._active_view_id) if self._active_view_id else None
        page = self._pages.get(view.page_id) if view is not None and view.page_id is not None else None
        new_page_id = page.page_id if page is not None else None
        if page is not None:
            self._current_page_id = page.page_id
        if page is not None and page.source_id is not None:
            state = self._sources.get(page.source_id)
            if state is not None:
                state.current_page_id = page.page_id
                if self._active_source_id != page.source_id:
                    if old_source != page.source_id:
                        self._remember_source_navigation(old_source)
                        self._mark_navigation_restore(page.source_id)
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

    def _mount_view(
        self, view_id: str, page: PageRecord, *, failure: Optional[_MountFailure] = None,
    ) -> Any:
        vid = str(view_id)
        if self._disposed or vid in self._mounting_views:
            return None
        if self._provider_for(page.page_kind) is None:
            return None
        self._mounting_views.add(vid)
        canvas = None
        attempted = False
        try:
            canvas = self._resolve_canvas()
            if canvas is None:
                raise RuntimeError("画布服务暂不可用。")
            # 让显示控件在首帧前补齐页面参数，包括复用空视图和后台打开。
            self._publish(EVENT_WORKSPACE_VIEW_MOUNTING, {"view_id": vid, "page_id": page.page_id})
            view = self._views.get(vid)
            if self._disposed or view is None or view.page_id != page.page_id:
                return None
            page = self._pages[page.page_id]
            attempted = True
            controller = canvas.attach_view(vid, page, self._view_grid)
            if self._disposed or self._views.get(vid) is not view or view.page_id != page.page_id:
                raise RuntimeError("挂载期间视图已关闭或更换页面。")
            if controller is None or vid not in canvas.attached_views():
                raise RuntimeError("画布未确认视图挂载。")
            widget = controller.widget()
            grid = self._view_grid
            if grid is not None:
                if widget is None:
                    raise RuntimeError("画布未提供可显示的控件。")
                # 显隐交给网格，避免放大模式下强行显示非活动视图。
                grid.attach_surface(vid, widget)
            self._controllers[vid] = controller
            if widget is not None:
                self._view_widgets[vid] = widget
            if self._active_view_id == vid:
                self._notify_canvas_focus(vid, True)
            return controller
        except Exception as exc:
            # 画布可能在登记后首帧失败；替代提供者即使抛错也可能留下半挂载。
            if attempted:
                try:
                    canvas.detach_view(vid, reason="view_closed" if vid not in self._views else "mount_failed")
                except Exception as cleanup_error:
                    self._log_warning(f"清理失败的画布挂载 {vid}: {cleanup_error}")
            self._last_rendered.pop(vid, None)
            self._remove_grid_surface(vid)
            self._log_warning(f"attach_view 失败 {vid}: {exc}")
            if failure is not None:
                failure.detail = str(exc)
                # 通过准入后分配仍可能失败，内置画布会把首帧异常作为 cause 透传。
                if (isinstance(exc, MemoryError) or isinstance(exc.__cause__, MemoryError)
                        or getattr(exc, "code", None) == ErrorCode.VIEW_LIMIT):
                    failure.code = ErrorCode.VIEW_LIMIT
            return None
        finally:
            self._mounting_views.discard(vid)

    def _unmount_view(self, view_id: str, *, reason: str) -> None:
        vid = str(view_id)
        self._last_rendered.pop(vid, None)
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
        except Exception as exc:
            self._log_warning(f"移除视图控件失败 {view_id}: {exc}")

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
        receipt = self.attach_page_to_view(view_id, page_id, activate=True)
        if receipt.ok:
            self._zoom_follow_active_user()
        self._sync_widgets()

    # ================================================================== 区域控件
    def create_left_region(self, parent: Any = None, ctx: Any = None) -> Any:
        """``ext.shell_regions`` → ``region.left.pages`` 控件工厂：常驻页面树。"""
        from .widgets import WorkspaceLeftPanel

        if self._disposed:
            return WorkspaceLeftPanel(parent)
        old = self._left_panel
        panel = WorkspaceLeftPanel(parent)
        self._left_panel = panel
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
        panel.page_tree.source_assignment_requested.connect(self._on_ui_source_assignment_requested)
        panel.page_tree.source_export_requested.connect(self._on_ui_source_export_requested)
        # 契约槽位 page_tree.context_menu：把外部贡献并入页面树右键菜单，避免静默丢失。
        try:
            shell_service = (
                self._ctx.get_service(CORE_SHELL, required=False) if self._ctx is not None else None
            )
            if shell_service is not None:
                panel.page_tree.extra_menu_factory = (
                    lambda parent: shell_service.build_context_menu("page_tree.context_menu", parent)
                )
        except Exception:
            pass
        # 左栏不再承载切换器；source_bar 仅作为顶栏切换器条形控件的兼容只读引用。
        group = self._ensure_source_switcher_group()
        panel.source_bar = group.bar
        if old is not None and old is not panel:
            self._dispose_widget(old)
        self._sync_widgets()
        return panel

    def create_center_region(self, parent: Any = None, ctx: Any = None) -> Any:
        """``ext.shell_regions`` → ``region.center.views`` 控件工厂：动态视图网格。"""
        from .widgets import WorkspaceViewGrid

        if self._disposed:
            return WorkspaceViewGrid(parent)
        old = self._view_grid
        grid = WorkspaceViewGrid(parent)
        self._view_grid = grid
        self._pending_timer = None
        grid.page_drop_at_requested.connect(self._on_ui_page_drop)
        grid.view_clicked.connect(self._on_ui_view_clicked)
        grid.view_close_requested.connect(self._on_ui_view_close_requested)
        grid.view_swap_requested.connect(self._on_ui_view_swap_requested)
        # G1-022 / G4-027 宿主胶水：未聚焦视图定位器按钮、真实渲染完成放行、几何变化通知。
        grid.set_inactive_press_handler(self._on_inactive_view_press)
        grid.set_pending_fallback_enabled(False)
        geometry = getattr(grid, "geometry_changed", None)
        connect = getattr(geometry, "connect", None)
        if callable(connect):
            try:
                connect(self._on_grid_geometry_changed)
            except Exception:
                pass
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

    # ------------------------------------------------------------------ 顶栏数据源切换器
    def _ensure_source_switcher_group(self) -> Any:
        group = self._source_switcher_group
        if group is not None:
            try:
                group.objectName()
                return group
            except RuntimeError:
                self._source_switcher_group = None
        from .source_switcher import SourceSwitcherGroup

        group = SourceSwitcherGroup(None)
        group.source_selected.connect(self._on_ui_source_selected)
        group.alias_committed.connect(self._on_ui_alias_committed)
        self._source_switcher_group = group
        return group

    def create_source_switcher_widget(self, parent: Any = None) -> Any:
        """``ui.slot`` 模块级工厂经服务转调：返回顶栏唯一的数据源切换器组合控件。"""
        group = self._ensure_source_switcher_group()
        if parent is not None:
            try:
                if group.parentWidget() is not parent:
                    group.setParent(parent)
            except RuntimeError:
                self._source_switcher_group = None
                group = self._ensure_source_switcher_group()
        self._sync_source_switcher_widget()
        return group

    def _sync_source_switcher_widget(self) -> None:
        group = self._source_switcher_group
        if group is None:
            return
        items: List[Tuple[str, str]] = []
        paths: Dict[str, Optional[str]] = {}
        for sid in self._source_order:
            state = self._sources.get(sid)
            if state is None:
                continue
            items.append((sid, state.display_name))
            paths[sid] = state.file_path
        try:
            group.apply_sources(items, self._active_source_id, paths=paths)
        except RuntimeError:
            self._source_switcher_group = None

    # ------------------------------------------------------------------ 网格宿主胶水（G1-022 / G4-027）
    def _on_inactive_view_press(self, view_id, point, event):
        if self._disposed:
            return None
        try:
            from PyQt5.QtCore import QEvent, Qt
        except Exception:
            return None
        if event.type() != QEvent.MouseButtonPress:
            return None
        button = getattr(event, "button", None)
        if callable(button) and button() != Qt.LeftButton:
            return None
        grid = self._view_grid
        canvas = self._resolve_canvas(allow_cached=True)
        hit = getattr(canvas, "slice_locator_toggle_hit", None) if canvas is not None else None
        if grid is None or not callable(hit):
            return None
        try:
            global_pos = grid.mapToGlobal(point)
            hit_ok = bool(hit(str(view_id), float(global_pos.x()), float(global_pos.y())))
        except Exception as exc:
            self._log_warning(f"定位器命中测试失败 {view_id}: {exc}")
            return None
        if not hit_ok:
            return None
        return lambda: self._after_inactive_locator_press(str(view_id))

    def _after_inactive_locator_press(self, view_id: str) -> None:
        """网格完成聚焦后补做切换：仅在目标视图确实已成为活动视图时切换定位器。"""
        if self._disposed:
            return
        if self._active_view_id != view_id:
            return
        canvas = self._resolve_canvas(allow_cached=True)
        toggle = getattr(canvas, "toggle_slice_locator", None) if canvas is not None else None
        if not callable(toggle):
            return
        try:
            toggle(str(view_id))
        except Exception as exc:
            self._log_warning(f"切换定位器失败 {view_id}: {exc}")

    def _on_grid_geometry_changed(self) -> None:
        if self._disposed:
            return
        self._publish(
            EVENT_WORKSPACE_VIEW_GEOMETRY_CHANGED,
            {"view_count": len(self._view_order)},
        )
        # 2.0 体数据迁移由画布发布一次性 canvas.volume_migration 事件、插件自行播放；
        # 画布不持有可取消的迁移会话，因此这里只发布几何变更事件供订阅方响应。

    # ------------------------------------------------------------------ pending 放行（真实渲染完成）
    def _on_canvas_view_rendered(self, payload: Any = None) -> None:
        if self._disposed or not isinstance(payload, Mapping):
            return
        view_id = str(payload.get("view_id") or "")
        if not view_id:
            return
        page_id = str(payload.get("page_id") or "")
        self._last_rendered[view_id] = page_id
        grid = self._view_grid
        if grid is None:
            return
        active = self._active_view_id
        view = self._views.get(active) if active else None
        active_page = view.page_id if view is not None else None
        if active and view_id == active and (not active_page or page_id == active_page):
            self._release_pending(grid)

    def _release_pending(self, grid: Any) -> None:
        is_pending = getattr(grid, "is_pending", None)
        if callable(is_pending) and not is_pending():
            self._cancel_pending_timer()
            return
        end_pending = getattr(grid, "end_pending", None)
        if callable(end_pending):
            try:
                end_pending()
            except RuntimeError:
                pass
        self._cancel_pending_timer()

    def _ensure_pending_timer(self):
        timer = self._pending_timer
        if timer is not None:
            try:
                timer.interval()
                return timer
            except RuntimeError:
                self._pending_timer = None
        grid = self._view_grid
        if grid is None:
            return None
        from PyQt5.QtCore import QTimer

        timer = QTimer(grid)
        timer.setSingleShot(True)
        timer.timeout.connect(self._on_pending_timeout)
        self._pending_timer = timer
        return timer

    def _arm_pending_timer(self) -> None:
        timer = self._ensure_pending_timer()
        if timer is None:
            return
        try:
            timer.start(max(1, int(self._pending_fallback_ms)))
        except Exception:
            pass

    def _cancel_pending_timer(self) -> None:
        timer = self._pending_timer
        if timer is None:
            return
        try:
            timer.stop()
        except RuntimeError:
            self._pending_timer = None

    def _on_pending_timeout(self) -> None:
        if self._disposed:
            return
        grid = self._view_grid
        end_pending = getattr(grid, "end_pending", None) if grid is not None else None
        if callable(end_pending):
            try:
                end_pending()
            except RuntimeError:
                pass

    def _sync_pending_release(self, grid: Any) -> None:
        """网格进入 pending 后不再由同步无条件放行：等 canvas 渲染完成事件或兜底期限。"""
        if grid is None:
            return
        is_pending = getattr(grid, "is_pending", None)
        if not callable(is_pending) or not is_pending():
            self._cancel_pending_timer()
            return
        active = self._active_view_id
        view = self._views.get(active) if active else None
        page_id = view.page_id if view is not None else None
        if active and page_id and self._last_rendered.get(active) == page_id:
            self._release_pending(grid)
            return
        self._arm_pending_timer()

    def _on_ui_source_assignment_requested(self) -> None:
        if self._disposed:
            return
        try:
            shell = self._ctx.get_service(CORE_SHELL, required=False) if self._ctx is not None else None
            if shell is not None:
                shell.execute_command(
                    "builtin.data.open_axis_dialog", source_id=self._active_source_id
                )
        except Exception:
            pass
        finally:
            # 原地改轴没有单独的数据事件：模态对话框返回后立即重读轴分配刷新摘要卡。
            self._sync_widgets()

    def _on_ui_source_export_requested(self, source_id: str = "") -> None:
        if self._disposed:
            return
        target = str(source_id or self._active_source_id or "").strip()
        if not target:
            return
        try:
            shell = self._ctx.get_service(CORE_SHELL, required=False) if self._ctx is not None else None
            if shell is not None:
                shell.execute_command(
                    "builtin.calibration:export_source", source_id=target
                )
        except Exception:
            pass

    def _on_ui_source_selected(self, source_id: str) -> None:
        if self._disposed:
            return
        receipt = self.switch_source(str(source_id))
        if not receipt.ok and receipt.code != ErrorCode.VIEW_LIMIT.value:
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
        if not receipt.ok and receipt.code != ErrorCode.VIEW_LIMIT.value:
            self._show_toast("warning", receipt.message)
        elif receipt.ok:
            self._zoom_follow_active_user()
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
        else:
            self._zoom_follow_active_user()
        self._sync_widgets()

    def _on_ui_pages_delete_requested(self, page_ids: Sequence[str]) -> None:
        if self._disposed:
            return
        receipt = self.delete_pages([str(pid) for pid in (page_ids or ())])
        if not receipt.ok and receipt.code != ErrorCode.PAGE_NOT_FOUND.value:
            self._show_toast("warning", receipt.message)
        elif receipt.ok:
            self._zoom_follow_active_user()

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
        if not receipt.ok and receipt.code != ErrorCode.VIEW_LIMIT.value:
            # 资源不足已由服务给出重试建议。
            self._show_toast("warning", receipt.message)
        elif receipt.ok:
            self._zoom_follow_active_user()
        self._sync_widgets()

    def _on_ui_view_clicked(self, view_id: str) -> None:
        if self._disposed:
            return
        receipt = self.activate_view(str(view_id))
        if not receipt.ok and receipt.code != ErrorCode.VIEW_LIMIT.value:
            self._show_toast("warning", receipt.message)
        elif receipt.ok:
            self._zoom_follow_active_user()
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

    # ------------------------------------------------------------------ 视图资源反馈
    @staticmethod
    def _view_limit_message(title: str = "") -> str:
        text = str(title or "").strip()
        if text:
            return (
                f"{VIEW_RESOURCE_MESSAGE}，结果页「{text}」已生成但未打开。"
                f"{LIMIT_SUGGESTION}"
            )
        return f"{VIEW_RESOURCE_MESSAGE}。{LIMIT_SUGGESTION}"

    def last_limit_notice(self) -> Optional[Dict[str, Any]]:
        """最近一次视图资源不足提示（标题 / 正文 / 页面），供离屏测试与验收核对。"""
        if self._last_limit_notice is None:
            return None
        return dict(self._last_limit_notice)

    def _show_message(self, title: str, message: str, *, icon: str = "warning") -> None:
        """模态警告（1.x QMessageBox.Warning 等价）；离屏/无窗口时不弹。

        不能用同步的 ``QMessageBox.warning(...)``：它会在页面 / 视图变更途中的服务调用栈里
        跑一层嵌套事件循环，在带原生 VTK 窗口的进程里会触发访问违例
        （实测 ``tests.integration.test_v2_denoise_probes`` 崩溃于 ``duplicate_page`` →
        ``_notify_view_limit`` → ``_show_message``）。这里改为构造 QMessageBox +
        ``setModal(True)`` + ``show()``，并推迟到下一轮事件循环，既保持应用模态又不阻塞调用方。
        """
        parent = self._view_grid if self._view_grid is not None else self._left_panel
        if parent is None:
            return
        try:
            from PyQt5.QtCore import Qt, QTimer
            from PyQt5.QtWidgets import QApplication, QMessageBox

            instance = QApplication.instance()
            if instance is None:
                return
            # 离屏/最小化平台是纯测试宿主：模态对话框在那里没有意义，而且实测会触发访问违例
            # （tests.integration.test_v2_denoise_probes 在 offscreen 下崩溃于 QMessageBox）。
            # 真实 windows 平台已用 scripts/validation/parity/diag_limit_dialog.py 验证可正常显示。
            platform_name = str(instance.platformName() or "").strip().lower()
            if platform_name in ("offscreen", "minimal", "minimalegl"):
                return

            def _present() -> None:
                try:
                    box = QMessageBox(parent)
                    box.setIcon(QMessageBox.Warning)
                    box.setWindowTitle(str(title))
                    box.setText(str(message))
                    box.setModal(True)
                    box.setAttribute(Qt.WA_DeleteOnClose, True)
                    # 持有引用，避免对话框在显示期间被 Python 回收。
                    self._message_boxes.append(box)
                    box.destroyed.connect(
                        lambda *_args, _box=box: self._message_boxes.remove(_box)
                        if _box in self._message_boxes
                        else None
                    )
                    box.show()
                except Exception as exc:  # noqa: BLE001
                    self._log_warning(f"显示模态提示失败：{exc}")

            QTimer.singleShot(0, _present)
        except Exception as exc:
            self._log_warning(f"显示模态提示失败：{exc}")

    def _notify_view_limit(self, page_id: Optional[str] = None, title: str = "") -> None:
        message = self._view_limit_message(title)
        self._last_limit_notice = {
            "title": LIMIT_TITLE,
            "message": message,
            "page_id": str(page_id) if page_id else None,
        }
        # 无界面（纯服务/离屏 API 调用）只返回结构化回执，不弹模态框。
        if self._view_grid is None and self._left_panel is None:
            return
        self._show_message(LIMIT_TITLE, message)

    def _on_theme_changed(self, payload: Mapping[str, Any]) -> None:
        if self._disposed:
            return
        if isinstance(payload, Mapping) and payload.get("widgets_refreshed") is True:
            # 外壳已通过 theme.apply_widget_theme 遍历刷新了窗口内全部控件
            #（含左面板、视图网格与空槽引导），本次切换不再重复调用 apply_theme。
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
        group = self._source_switcher_group
        if group is not None:
            try:
                group.apply_theme()
            except (RuntimeError, Exception):
                self._source_switcher_group = None

    # ================================================================== 控件同步
    def _sync_widgets(self) -> None:
        if self._disposed or self._syncing or self._switching_layout:
            return
        self._syncing = True
        try:
            self._sync_source_switcher_widget()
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
            active_state = (
                self._sources.get(self._active_source_id)
                if self._active_source_id
                else None
            )
            if active_state is not None:
                file_name = (
                    os.path.basename(active_state.file_path)
                    if active_state.file_path
                    else active_state.display_name
                )
                dims_meta = " · ".join(
                    f"{dim}:维{idx + 1}"
                    for idx, dim in enumerate(active_state.dims)
                )
                summary = active_state.summary if isinstance(active_state.summary, Mapping) else {}
                assignment_summary = str(summary.get("assignment_summary") or "") or dims_meta
                needs_confirmation = bool(summary.get("needs_confirmation", False))
                warnings: Tuple[str, ...] = tuple(
                    str(item)
                    for item in (summary.get("warnings") or ())
                    if str(item)
                )
                backend = str(summary.get("backend") or "") or self._active_backend()
                file_name = str(summary.get("file_name") or "") or file_name
                panel.page_tree.set_source_summary(
                    active_state.display_name,
                    file_name,
                    active_state.shape,
                    backend,
                    source_id=active_state.source_id,
                    assignment_summary=assignment_summary,
                    needs_confirmation=needs_confirmation,
                    warnings=warnings,
                )
            else:
                panel.page_tree.clear_source_summary()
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
                    deletable=self._page_deletable(page),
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
                    deletable=self._page_deletable(page),
                    group_id=group_id,
                    icon_name=self._page_icon_name(page),
                )
            children = self._children_map(tree_pages)
            groups = [
                PageGroupEntry(group.group_id, group.title, group.parent_group_id)
                for group in self._groups
            ]
            current_page = self.current_page()
            current_page_id = current_page.page_id if current_page is not None else None
            panel.page_tree.set_pages(entries, children, current_page_id, groups)
            restore_source = self._restore_navigation_source_id
            if (
                restore_source is not None
                and restore_source == self._active_source_id
                and restore_source in self._sources
            ):
                state = self._sources.get(restore_source)
                nav = state.navigation if state is not None else None
                panel.page_tree.restore_navigation_state(nav or {})
                self._restore_navigation_source_id = None
            panel.page_tree.set_current_page(current_page_id)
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
                grid.set_zoomed(self._zoomed_view_id is not None, view_id=self._zoomed_view_id)
            except Exception:
                pass
            self._sync_pending_release(grid)
            grid.update()
        except RuntimeError:
            self._view_grid = None
        except Exception as exc:
            self._log_warning(f"同步视图网格失败：{exc}")

    def _ensure_bound_surface(self, view_id: str, page: PageRecord) -> None:
        if view_id in self._mounting_views:
            return
        if view_id not in self._controllers and view_id not in self._view_widgets and self._can_mount(page, view_id):
            self._mount_view(view_id, page)
        widget = self._view_widgets.get(view_id)
        grid = self._view_grid
        if grid is not None and widget is not None:
            try:
                # 显隐统一由 ViewGrid._relayout 按当前可见视图裁决，
                # 避免放大模式下重复同步时把非活动视图的渲染面强行 show 出来。
                grid.attach_surface(view_id, widget)
            except RuntimeError:
                pass

    # ================================================================== 生命周期/自检
    def health_check(self) -> bool:
        if self._disposed:
            return False
        try:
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
        group = self._source_switcher_group
        self._view_grid = None
        self._left_panel = None
        self._source_switcher_group = None
        self._dispose_widget(grid)
        self._dispose_widget(panel)
        if group is not None:
            try:
                if group.parentWidget() is None:
                    self._dispose_widget(group)
            except RuntimeError:
                pass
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
        self._zoomed_view_id = None
        self._current_page_id = None
        self._restore_navigation_source_id = None
        self._last_rendered.clear()
        self._pending_timer = None
        self._last_limit_notice = None

    def describe_page_semantics(self, page_id: str) -> Optional[Dict[str, Any]]:
        """按页 ID 返回只读页面数据语义、轴角色与可用能力（不依赖主窗口私有字段）。"""
        page = self._pages.get(str(page_id or ""))
        if page is None:
            return None
        provider = self._provider_for(page.page_kind)
        surface_kind = "custom_widget"
        requires_source = False
        export_formats: Tuple[str, ...] = ()
        if provider is not None:
            resolver = getattr(provider, "surface_kind_for", None)
            if callable(resolver):
                try:
                    resolved = resolver(page)
                except Exception:
                    resolved = None
                surface_kind = str(resolved or getattr(provider, "surface_kind", "custom_widget") or "custom_widget")
            else:
                surface_kind = str(getattr(provider, "surface_kind", "custom_widget") or "custom_widget")
            requires_source = bool(getattr(provider, "requires_source", False))
            export_formats = tuple(str(fmt) for fmt in (getattr(provider, "export_formats", ()) or ()))

        # 读取页型显式声明的 PageCapabilitySpec（可选）
        cap_spec = None
        cap_fn = getattr(provider, "page_capabilities", None) if provider is not None else None
        if callable(cap_fn):
            try:
                cap_spec = cap_fn(page)
            except Exception:
                cap_spec = None
        elif provider is not None and getattr(provider, "capabilities", None) is not None:
            cap_spec = getattr(provider, "capabilities")

        axes_info: List[Dict[str, Any]] = []
        axis_roles: List[str] = []
        if page.source_id:
            data = self._data_service()
            if data is not None and hasattr(data, "list_axes"):
                try:
                    for ax in data.list_axes(page.source_id) or ():
                        role = str(getattr(ax, "role", "") or "").lower()
                        vals = getattr(ax, "values", None)
                        axes_info.append(
                            {
                                "role": role,
                                "label": str(getattr(ax, "label", "") or ""),
                                "unit": str(getattr(ax, "unit", "") or ""),
                                "length": int(len(vals)) if vals is not None else 0,
                            }
                        )
                        if role and role not in axis_roles:
                            axis_roles.append(role)
                except Exception:
                    pass

        if cap_spec is not None and hasattr(cap_spec, "to_dict"):
            cap = cap_spec.to_dict()
            data_kinds = list(cap.get("data_kinds") or ())
            declared_roles = [str(r).lower() for r in (cap.get("axis_roles") or ())]
            supports_selection = bool(cap.get("supports_selection", False))
            export_scopes = list(cap.get("export_scopes") or ("displayed_current", "page_raw"))
            allow_external_exporters = bool(cap.get("allow_external_exporters", True))
        else:
            default_kinds = {
                "1d": ["1d"],
                "2d": ["2d"],
                "3d": ["3d", "4d"] if page.source_id else ["3d"],
                "custom_widget": ["1d"],
            }.get(surface_kind, ["2d"])
            data_kinds = list(default_kinds)
            declared_roles = list(axis_roles)
            supports_selection = surface_kind in ("2d", "3d")
            export_scopes = (
                ["displayed_current", "page_raw", "source_processed", "source_raw"]
                if page.source_id
                else ["displayed_current", "page_raw"]
            )
            allow_external_exporters = True

        merged_roles = sorted(set(declared_roles) | set(axis_roles))
        missing_axes = [role for role in declared_roles if axis_roles and role not in axis_roles]
        return {
            "page_id": page.page_id,
            "params_revision": page.provenance.get("params_revision", 0),
            "page_kind": page.page_kind,
            "owner_plugin_id": page.owner_plugin_id,
            "title": page.title,
            "source_id": page.source_id,
            "has_source": bool(page.source_id),
            "requires_source": requires_source,
            "surface_kind": surface_kind,
            "data_kinds": data_kinds,
            "axis_roles": merged_roles,
            "axes": axes_info,
            "missing_axes": missing_axes,
            "supports_selection": supports_selection,
            "export_formats": list(export_formats),
            "export_scopes": export_scopes,
            "allow_external_exporters": allow_external_exporters,
            "provider_available": provider is not None,
        }
