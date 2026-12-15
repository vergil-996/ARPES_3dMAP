# -*- coding: utf-8 -*-
"""builtin.local_enhancement 的运行时：页状态、叠加层同步、卡片动作与异步统计。"""
from __future__ import annotations

import copy
import logging
from typing import Any, Dict, List, Mapping, Optional

from bandscope.contracts.canvas import (
    DEFAULT_EXCLUSIVITY_GROUP,
    EventAction,
)
from bandscope.contracts.data import DataSnapshot
from bandscope.core.local_enhancement import adapt_regions, matching_regions, region_slices
from bandscope.processing.local_enhancement import finite_range

from . import state as state_module
from .state import (
    DISPLAY_TARGET_ITEM_ID,
    LAYER_ID,
    PLUGIN_ID,
    SHOW_ALL_REGIONS_ID,
    STATE_KEY,
    TOOL_ID,
    add_region,
    any_locked,
    background_range,
    build_overlay_items,
    delete_region,
    describe_enhancement,
    enhancement_arrays,
    ensure_state,
    lock_active,
    region_by_id,
    rename_region,
    resolve_display_fields,
    selected_region,
    select_target,
    set_regions_locked,
    snapshot_context,
    unlock_active,
)
from .stats import EnhancementStatsCache, _style_signature

_LOGGER = logging.getLogger("bandscope.local_enhancement")


class LocalEnhancementRuntime:
    """单个插件实例持有的运行时状态（页上下文缓存、图层、统计与卡片）。"""

    def __init__(self, ctx, *, workspace=None, data=None, canvas=None, compute=None, shell=None):
        self._ctx = ctx
        self._logger = getattr(ctx, "logger", None) or _LOGGER
        self._workspace = workspace
        self._data = data
        self._canvas = canvas
        self._compute = compute
        self._shell = shell
        self._contexts: Dict[str, Any] = {}
        self._context_keys: Dict[str, Any] = {}
        self._layers: Dict[str, Any] = {}
        self._fallback_params: Dict[str, Dict[str, Any]] = {}
        self._fallback_states: Dict[str, Dict[str, Any]] = {}
        self._cards: List[Any] = []
        self._tool_views: set = set()
        self._closed = False
        self._stats_pending_requests = 0
        self.stats = EnhancementStatsCache(on_ready=self._on_stats_ready, logger=self._logger)

    # ------------------------------------------------------------------ 基础访问
    @property
    def tool(self):
        tool = getattr(self, "_tool", None)
        if tool is None:
            from .tool import RegionEditTool
            tool = RegionEditTool(self)
            self._tool = tool
        return tool

    @property
    def active_tool(self):
        return getattr(self, "_tool", None)

    @property
    def workspace(self):
        return self._workspace

    @property
    def data(self):
        return self._data

    @property
    def canvas(self):
        return self._canvas

    @property
    def compute(self):
        return self._compute

    @property
    def shell(self):
        return self._shell

    def _publish(self, topic: str, payload: Dict[str, Any]) -> None:
        try:
            self._ctx.publish(topic, payload)
        except Exception:
            pass

    # ------------------------------------------------------------------ 页面与视图
    def _fresh_page(self, page):
        if page is None or self._workspace is None:
            return page
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id:
            return page
        getter = getattr(self._workspace, "get_page", None)
        if not callable(getter):
            return page
        try:
            latest = getter(page_id)
        except Exception:
            latest = None
        return latest if latest is not None else page

    def _page_stores_params(self, page) -> bool:
        provenance = getattr(page, "provenance", None)
        if isinstance(provenance, Mapping):
            return isinstance(provenance.get("params"), Mapping)
        if provenance is not None:
            try:
                return isinstance(provenance.get("params"), Mapping)
            except Exception:
                return False
        return False

    def _write_state(self, page, state, *, recompute: bool = True):
        """经公开工作区契约写回局部增强状态；底层参数始终以拷贝传递。"""
        if page is None or not isinstance(state, Mapping):
            return None
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id:
            return None
        payload = {STATE_KEY: copy.deepcopy(dict(state))}
        workspace = self._workspace
        updater = getattr(workspace, "update_page_params", None) if workspace is not None else None
        wrote = False
        receipt = None
        if callable(updater):
            try:
                receipt = updater(page_id, payload, recompute=bool(recompute))
                ok = getattr(receipt, "ok", None)
                if ok is None and isinstance(receipt, Mapping):
                    ok = receipt.get("ok")
                wrote = True if ok is None else bool(ok)
            except Exception:
                wrote = False
        if wrote:
            self._fallback_states.pop(page_id, None)
            return receipt
        if self._page_stores_params(page):
            self._fallback_states[page_id] = copy.deepcopy(dict(state))
        else:
            bucket = self._fallback_params.setdefault(page_id, {})
            bucket[STATE_KEY] = copy.deepcopy(dict(state))
        return None

    def params_for(self, page) -> Dict[str, Any]:
        """返回页面参数的深拷贝，读侧绝不暴露或就地改写活字典。"""
        page = self._fresh_page(page)
        provenance = getattr(page, "provenance", None)
        params = None
        if isinstance(provenance, Mapping):
            params = provenance.get("params")
        elif provenance is not None:
            try:
                params = provenance.get("params")
            except Exception:
                params = None
        page_id = str(getattr(page, "page_id", "") or "")
        if isinstance(params, Mapping):
            snapshot = copy.deepcopy(dict(params))
        else:
            if page_id and page_id not in self._fallback_params:
                self._fallback_params[page_id] = {}
            fallback = self._fallback_params.get(page_id) if page_id else None
            snapshot = copy.deepcopy(dict(fallback)) if isinstance(fallback, Mapping) else {}
        fallback_state = self._fallback_states.get(page_id) if page_id else None
        if isinstance(fallback_state, Mapping) and STATE_KEY not in snapshot:
            snapshot[STATE_KEY] = copy.deepcopy(dict(fallback_state))
        return snapshot

    def active_page(self):
        if self._workspace is None:
            return None
        try:
            return self._workspace.active_page()
        except Exception:
            return None

    def active_view(self):
        if self._workspace is None:
            return None
        try:
            return self._workspace.active_view()
        except Exception:
            return None

    def page_for_view(self, view_id: str):
        if self._workspace is None:
            return None
        vid = str(view_id or "")
        if not vid:
            return None
        try:
            views = self._workspace.list_views() or ()
            for record in views:
                if str(getattr(record, "view_id", "")) == vid:
                    page_id = getattr(record, "page_id", None)
                    if page_id:
                        return self._workspace.get_page(str(page_id))
                    return None
        except Exception:
            return None
        return None

    def page_for_reference(self, *, page_id: Optional[str] = None, view_id: Optional[str] = None):
        if page_id and self._workspace is not None:
            try:
                page = self._workspace.get_page(str(page_id))
                if page is not None:
                    return page
            except Exception:
                pass
        if view_id:
            page = self.page_for_view(str(view_id))
            if page is not None:
                return page
        return self.active_page()

    def view_ids_for_page(self, page_id: str) -> List[str]:
        result: List[str] = []
        if self._workspace is None:
            return result
        pid = str(page_id or "")
        try:
            for record in self._workspace.list_views() or ():
                if str(getattr(record, "page_id", "") or "") == pid:
                    result.append(str(getattr(record, "view_id", "")))
        except Exception:
            pass
        return result

    def _view_id_for_page(self, page) -> str:
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id or self._workspace is None:
            return ""
        try:
            active = self._workspace.active_view()
        except Exception:
            active = None
        if active is not None and str(getattr(active, "page_id", "") or "") == page_id:
            view_id = str(getattr(active, "view_id", "") or "")
            if view_id:
                return view_id
        try:
            views = self._workspace.list_views() or ()
        except Exception:
            views = ()
        for record in views:
            if str(getattr(record, "page_id", "") or "") == page_id:
                view_id = str(getattr(record, "view_id", "") or "")
                if view_id:
                    return view_id
        return ""

    def snapshot_for(self, page, view_id: Optional[str] = None):
        if page is None:
            return None
        resolved_view = str(view_id or "") or self._view_id_for_page(page)
        canvas = self._canvas
        if canvas is not None and resolved_view:
            capture = getattr(canvas, "capture_view_snapshot", None)
            if callable(capture):
                try:
                    snapshot = capture(resolved_view)
                except Exception:
                    snapshot = None
                if isinstance(snapshot, DataSnapshot):
                    return snapshot
        if self._data is not None:
            try:
                return self._data.capture_view_data(
                    page_id=str(getattr(page, "page_id", "")), scope="displayed_current"
                )
            except Exception:
                return None
        return None

    def _context_cache_key(self, page, snapshot) -> tuple:
        array = getattr(snapshot, "array", None)
        return (
            str(getattr(page, "page_id", "")),
            getattr(snapshot, "kind", None),
            int(getattr(snapshot, "data_generation", 0) or 0),
            tuple(getattr(array, "shape", ()) or ()),
            float(getattr(snapshot, "rotation_deg", 0.0) or 0.0),
            bool(getattr(snapshot, "e_flipped", False)),
            bool(getattr(snapshot, "z_rotated", False)),
        )

    def context_for(self, page, view_id: Optional[str] = None):
        if page is None:
            return None
        page_id = str(getattr(page, "page_id", "") or "")
        snapshot = self.snapshot_for(page, view_id=view_id)
        if snapshot is None:
            self._contexts.pop(page_id, None)
            self._context_keys.pop(page_id, None)
            return None
        key = self._context_cache_key(page, snapshot)
        if self._context_keys.get(page_id) == key and page_id in self._contexts:
            return self._contexts[page_id]
        try:
            context = snapshot_context(snapshot)
        except Exception:
            return None
        self._contexts[page_id] = context
        self._context_keys[page_id] = key
        return context

    def state_for(self, page, context=None, *, create=True):
        if page is None:
            return None
        page = self._fresh_page(page)
        params = self.params_for(page)
        raw = params.get(STATE_KEY) if isinstance(params, dict) else None
        has_state = isinstance(raw, dict)
        if context is None:
            return copy.deepcopy(raw) if has_state else None
        if has_state:
            # ensure_state / adapt_regions 只作用于拷贝，不触碰页面活字典。
            return ensure_state(params, context)
        if not create:
            return None
        state = ensure_state(params, context)
        # 初始状态创建也必须走公开工作区契约并发布事件，避免静默改写页面参数。
        self._write_state(page, state, recompute=False)
        return state

    def editing_context(self, *, page_id: Optional[str] = None, view_id: Optional[str] = None, create=True):
        page = self.page_for_reference(page_id=page_id, view_id=view_id)
        if page is None:
            return None
        context = self.context_for(page, view_id=view_id)
        if context is None:
            return None
        state = self.state_for(page, context, create=create)
        if state is None:
            return None
        return {"page": page, "context": context, "state": state}

    # ------------------------------------------------------------------ 叠加层同步
    def _acquire_layer(self, view_id: str):
        canvas = self._canvas
        if canvas is None:
            return None
        vid = str(view_id or "")
        if not vid:
            return None
        try:
            layer = canvas.acquire_overlay_layer(vid, LAYER_ID, z_order=80)
        except Exception:
            return None
        self._layers[vid] = layer
        return layer

    def _clear_layer(self, view_id: str) -> None:
        layer = self._layers.get(str(view_id))
        if layer is None:
            return
        try:
            layer.clear()
        except Exception:
            self._layers.pop(str(view_id), None)

    def sync_view(self, view_id: str):
        """按当前页状态重绘某视图的 2/3D 叠加层。"""
        vid = str(view_id or "")
        page = self.page_for_view(vid)
        if page is None:
            self._clear_layer(vid)
            return None
        context = self.context_for(page, view_id=vid)
        if context is None:
            self._clear_layer(vid)
            return None
        state = self.state_for(page, context, create=False)
        layer = self._acquire_layer(vid)
        editing = self._tool_views_contains(vid)
        items = build_overlay_items(context, state, editing=editing) if state is not None else []
        if layer is not None:
            try:
                layer.set_items(items)
            except Exception:
                self._logger.exception("局部增强叠加层更新失败（view_id=%s）", vid)
        return {"page": page, "context": context, "state": state, "items": items}

    def _tool_views_contains(self, view_id: str) -> bool:
        tool = self.active_tool
        if tool is None:
            return False
        return str(view_id) in getattr(tool, "_active_views", set())

    def sync_all_views(self) -> None:
        if self._workspace is None:
            return
        try:
            views = tuple(self._workspace.list_views() or ())
        except Exception:
            views = ()
        seen = set()
        for record in views:
            view_id = str(getattr(record, "view_id", "") or "")
            if view_id and getattr(record, "page_id", None):
                seen.add(view_id)
                self.sync_view(view_id)
        for view_id in list(self._tool_views):
            if view_id not in seen:
                self.sync_view(view_id)

    def sync_views_for_page(self, page_id: str) -> None:
        for view_id in self.view_ids_for_page(page_id):
            self.sync_view(view_id)

    # ------------------------------------------------------------------ 卡片
    def attach_card(self, card) -> None:
        if card is None:
            return
        if card not in self._cards:
            self._cards.append(card)
        try:
            card.sync_from_runtime()
        except Exception:
            pass

    def detach_card(self, card) -> None:
        try:
            self._cards.remove(card)
        except ValueError:
            pass

    def sync_cards(self) -> None:
        for card in list(self._cards):
            try:
                card.sync_from_runtime()
            except Exception:
                self._logger.exception("局部增强卡片同步失败")

    def card_state(self) -> Optional[Dict[str, Any]]:
        page = self.active_page()
        if page is None:
            page = self.active_view_page()
        if page is None:
            return None
        page = self._fresh_page(page)
        context = self.context_for(page)
        if context is None:
            return {
                "available": False,
                "regions": [],
                "selected_id": None,
                "show_all": False,
                "locked": False,
                "view": "",
                "status": "当前页面不支持局部增强",
            }
        params = self.params_for(page)
        raw = params.get(STATE_KEY)
        state = raw if isinstance(raw, dict) else None
        if state is not None:
            adapt_regions(context, state)
        regions = matching_regions(context, state.get("regions", []) if state else [])
        selected_id = state.get("selected_id") if state else None
        if selected_id is not None and not any(r.get("region_id") == selected_id for r in regions):
            selected_id = None
        show_all = bool(state.get("show_all_regions")) if state else False
        status = ""
        if state is not None:
            key = self._background_key(page, context, state)
            hit, _value = self.stats.peek(str(getattr(page, "page_id", "")), key)
            if self.stats.pending(str(getattr(page, "page_id", "")), key):
                status = "背景统计计算中"
            elif hit:
                status = "背景统计就绪"
        return {
            "available": True,
            "page_id": str(getattr(page, "page_id", "") or ""),
            "regions": list(regions),
            "selected_id": selected_id,
            "show_all": show_all,
            "locked": any_locked(state) if state else False,
            "view": context.get("view", ""),
            "status": status,
        }

    def active_view_page(self):
        view = self.active_view()
        if view is None:
            return None
        page_id = getattr(view, "page_id", None)
        if not page_id or self._workspace is None:
            return None
        try:
            return self._workspace.get_page(str(page_id))
        except Exception:
            return None

    # ------------------------------------------------------------------ 区域动作
    def _with_active(self, create=True):
        page = self.active_page() or self.active_view_page()
        if page is None:
            return None
        context = self.context_for(page)
        if context is None:
            return None
        state = self.state_for(page, context, create=create)
        if state is None:
            return None
        return page, context, state

    def select_target(self, target_id: str) -> bool:
        current = self._with_active(create=False)
        if current is None:
            return False
        page, _context, state = current
        if not select_target(state, target_id):
            self.sync_cards()
            return False
        self._write_state(page, state, recompute=False)
        self.sync_views_for_page(getattr(page, "page_id", ""))
        self.sync_cards()
        self._publish("builtin.local_enhancement.selection_changed", {"page_id": str(getattr(page, "page_id", "")), "target_id": str(target_id or "")})
        return True

    def add_region(self):
        current = self._with_active(create=True)
        if current is None:
            return None
        page, context, state = current
        if len(state.get("regions", [])) >= state_module.MAX_REGIONS:
            return None
        region = add_region(state, context)
        page_id = str(getattr(page, "page_id", ""))
        self.stats.invalidate(page_id)
        self.notify_page_changed(page, state)
        self.sync_views_for_page(page_id)
        self.sync_cards()
        self._publish(
            "builtin.local_enhancement.region_added",
            {"page_id": page_id, "region_id": region["region_id"]},
        )
        return region

    def delete_region(self, region_id: str) -> bool:
        current = self._with_active(create=False)
        if current is None:
            return False
        page, _context, state = current
        if not delete_region(state, region_id):
            return False
        page_id = str(getattr(page, "page_id", ""))
        self.stats.invalidate(page_id)
        self.notify_page_changed(page, state)
        self.sync_views_for_page(page_id)
        self.sync_cards()
        self._publish(
            "builtin.local_enhancement.region_deleted",
            {"page_id": page_id, "region_id": str(region_id)},
        )
        return True

    def rename_region(self, region_id: str, name: str) -> bool:
        current = self._with_active(create=False)
        if current is None:
            return False
        page, _context, state = current
        if not rename_region(state, region_id, name):
            self.sync_cards()
            return False
        page_id = str(getattr(page, "page_id", ""))
        self._publish(
            "builtin.local_enhancement.region_renamed",
            {"page_id": page_id, "region_id": str(region_id), "name": str(name)},
        )
        self.notify_page_changed(page, state)
        self.sync_views_for_page(page_id)
        self.sync_cards()
        return True

    def toggle_lock(self, locked: Optional[bool] = None) -> bool:
        current = self._with_active(create=False)
        if current is None:
            return False
        page, context, state = current
        if locked is None:
            region = selected_region(state)
            if region is None:
                return False
            locked = region.get("locked_range") is None
        if locked:
            changed = lock_active(state, context)
        else:
            changed = unlock_active(state)
        if changed:
            page_id = str(getattr(page, "page_id", ""))
            self.stats.invalidate(page_id)
            self.notify_page_changed(page, state)
            self.sync_views_for_page(page_id)
            self.sync_cards()
        return bool(changed)

    def set_all_regions_locked(self, locked: bool) -> bool:
        current = self._with_active(create=False)
        if current is None:
            return False
        page, context, state = current
        fields = self._display_fields_for(context, state)
        set_regions_locked(state, bool(locked), context=context, fields=fields)
        page_id = str(getattr(page, "page_id", ""))
        self.stats.invalidate(page_id)
        self.notify_page_changed(page, state)
        self.sync_views_for_page(page_id)
        self.sync_cards()
        return True

    # ------------------------------------------------------------------ 工具协作
    def on_tool_activated(self, view_id: str) -> None:
        vid = str(view_id or "")
        if vid:
            self._tool_views.add(vid)
        self.sync_view(vid)
        self._publish("builtin.local_enhancement.tool_activated", {"view_id": vid})

    def on_tool_deactivated(self, view_id: str, reason: str = "preempted") -> None:
        vid = str(view_id or "")
        self._tool_views.discard(vid)
        self.sync_view(vid)
        self._publish(
            "builtin.local_enhancement.tool_deactivated",
            {"view_id": vid, "reason": str(reason or "")},
        )

    def select_for_edit(self, page, context, state, region_id: str) -> None:
        if state.get("selected_id") == region_id and not state.get("show_all_regions"):
            return
        state["selected_id"] = str(region_id)
        state["show_all_regions"] = False
        page_id = str(getattr(page, "page_id", ""))
        self._write_state(page, state, recompute=False)
        self.sync_views_for_page(page_id)
        self.sync_cards()

    def after_geometry_changed(self, page, view_id: str, state=None) -> None:
        if state is not None:
            self._write_state(page, state, recompute=False)
        self.sync_view(str(view_id))
        self.sync_cards()

    def finalize_geometry_change(self, page) -> None:
        page = self._fresh_page(page)
        page_id = str(getattr(page, "page_id", "") or "")
        context = self.context_for(page)
        state = self.state_for(page, context, create=False) if context is not None else None
        self.stats.invalidate(page_id)
        if state is not None:
            self.notify_page_changed(page, state)
        self.sync_views_for_page(page_id)
        self.sync_cards()
        try:
            self.request_background_stats(self._fresh_page(page))
        except Exception:
            pass
        self._publish("builtin.local_enhancement.region_geometry_changed", {"page_id": page_id})

    # ------------------------------------------------------------------ 显示解析与统计
    def _background_key(self, page, context, state) -> tuple:
        source, owned, _outside = enhancement_arrays(context, state)
        style = state.get("background") if isinstance(state, dict) else None
        regions_sig = tuple(
            (
                str(region.get("region_id") or ""),
                tuple(float(v) for v in (region.get("bounds") or ())),
                bool(region.get("enabled", True)),
                _style_signature(region.get("style")),
                tuple(region.get("locked_range") or ()) if region.get("locked_range") else (),
            )
            for region in matching_regions(context, state.get("regions", []))
        )
        owned_sig = tuple(
            tuple((int(s.start), int(s.stop)) for s in slices) for slices in owned
        )
        return (
            "background",
            int(context.get("data_generation", 0) or 0),
            tuple(int(v) for v in tuple(source.shape)),
            owned_sig,
            _style_signature(style),
            bool(state.get("common")),
            regions_sig,
        )

    def request_background_stats(self, page, *, runner=None):
        """异步请求背景（区域外样本）有限范围；返回 (hit, range, key)。"""
        context = self.context_for(page)
        if context is None:
            return False, None, None
        state = self.state_for(page, context, create=False)
        if state is None:
            return False, None, None
        _source, _owned, outside = enhancement_arrays(context, state)
        style = state.get("background")
        key = self._background_key(page, context, state)
        hit, value = self.stats.request(
            self._compute,
            page_id=str(getattr(page, "page_id", "")),
            data_generation=int(context.get("data_generation", 0) or 0),
            key=key,
            values=outside,
            style=style,
            include_zero=False,
            runner=runner,
        )
        return hit, value, key

    def _on_stats_ready(self, page_id: str, full_key: tuple, result: Any) -> None:
        self._publish(
            "builtin.local_enhancement.stats_ready",
            {
                "page_id": str(page_id),
                "key": tuple(full_key[1:]) if isinstance(full_key, tuple) else full_key,
                "result": tuple(float(v) for v in result) if result is not None else None,
            },
        )
        self.sync_cards()

    def background_range(self, page):
        context = self.context_for(page)
        if context is None:
            return None
        state = self.state_for(page, context, create=False)
        if state is None:
            return None
        key = self._background_key(page, context, state)
        hit, value = self.stats.peek(str(getattr(page, "page_id", "")), key)
        if hit:
            return value
        return background_range(context, state)

    def _display_fields_for(self, context, state):
        return resolve_display_fields(context, state, background_range=None)

    def display_fields(self, page, *, context=None, state=None):
        """解析背景与区域显示通道；优先使用已就绪的异步背景范围。"""
        context = context or self.context_for(page)
        if context is None:
            return None
        state = state or self.state_for(page, context, create=False)
        if state is None:
            return None
        bg = None
        key = self._background_key(page, context, state)
        hit, value = self.stats.peek(str(getattr(page, "page_id", "")), key)
        if hit:
            bg = value
        fields = resolve_display_fields(context, state, background_range=bg)
        if fields is not None:
            fields["background_range_from_cache"] = bool(hit)
        return fields

    def describe(self, page, *, background_locked_range=None):
        context = self.context_for(page)
        if context is None:
            return None
        state = self.state_for(page, context, create=False)
        if state is None:
            return None
        if background_locked_range is None:
            key = self._background_key(page, context, state)
            hit, value = self.stats.peek(str(getattr(page, "page_id", "")), key)
            if hit:
                background_locked_range = value
        return describe_enhancement(context, state, background_locked_range=background_locked_range)

    # ------------------------------------------------------------------ 刷新桥与事件
    def notify_page_changed(self, page, state=None, *, recompute: bool = True):
        """经公开工作区契约写回页面参数并触发页型提供者重算。"""
        if page is None:
            return None
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id:
            return None
        if state is None:
            context = self.context_for(page)
            state = self.state_for(page, context, create=False) if context is not None else None
        if not isinstance(state, Mapping):
            state = self.params_for(page).get(STATE_KEY)
        if not isinstance(state, Mapping):
            return None
        return self._write_state(page, state, recompute=recompute)

    def _on_workspace_focus(self, payload=None) -> None:
        self.sync_cards()
        self.sync_all_views()

    def _on_workspace_page_created(self, payload=None) -> None:
        self.sync_cards()

    def _on_workspace_page_updated(self, payload=None) -> None:
        page_id = ""
        if isinstance(payload, dict):
            page_id = str(payload.get("page_id") or "")
        if page_id:
            self._contexts.pop(page_id, None)
            self._context_keys.pop(page_id, None)
            self.sync_views_for_page(page_id)
        self.sync_cards()

    def _on_workspace_page_deleted(self, payload=None) -> None:
        page_id = ""
        if isinstance(payload, dict):
            page_id = str(payload.get("page_id") or "")
        if page_id:
            self.stats.invalidate(page_id)
            self._contexts.pop(page_id, None)
            self._context_keys.pop(page_id, None)
            self._fallback_params.pop(page_id, None)
            self._fallback_states.pop(page_id, None)
            self._publish("builtin.local_enhancement.page_released", {"page_id": page_id})
        self.sync_cards()

    def _on_workspace_view_closed(self, payload=None) -> None:
        view_id = ""
        if isinstance(payload, dict):
            view_id = str(payload.get("view_id") or "")
        if view_id:
            self._layers.pop(view_id, None)
            self._tool_views.discard(view_id)
        self.sync_cards()

    def _on_theme_changed(self, payload=None) -> None:
        self.sync_all_views()

    def deactivate(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.stats.cancel_all()
        except Exception:
            pass
        for layer in list(self._layers.values()):
            try:
                layer.release()
            except Exception:
                pass
        self._layers.clear()
        self._contexts.clear()
        self._context_keys.clear()
        self._fallback_params.clear()
        self._fallback_states.clear()
        self._tool_views.clear()
        for card in list(self._cards):
            try:
                if hasattr(card, "detach_runtime"):
                    card.detach_runtime()
            except Exception:
                pass
        self._cards.clear()
        self._tool = None
