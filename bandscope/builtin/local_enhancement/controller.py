# -*- coding: utf-8 -*-
"""builtin.local_enhancement 的运行时：页状态、叠加层同步、卡片动作与异步统计。"""
from __future__ import annotations

import copy
import logging
from typing import Any, Dict, List, Mapping, Optional

import numpy as np

from bandscope.contracts.canvas import (
    DEFAULT_EXCLUSIVITY_GROUP,
    EventAction,
)
from bandscope.contracts.data import DataSnapshot
from bandscope.contracts.services import EXT_PAGE_TYPES
from bandscope.core.display_style import (
    new_display_style,
    resolved_display_style,
    same_display_style,
)
from bandscope.core.local_enhancement import (
    adapt_regions,
    defer_range_locks,
    geometry,
    logical_bounds,
    matching_regions,
    physical_bounds,
    region_slices,
    update_region_bounds,
)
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
    axis_labels_for_context,
    background_range,
    build_overlay_items,
    data_bounds_logical,
    delete_region,
    describe_enhancement,
    enhancement_arrays,
    ensure_state,
    lock_active,
    locked_background_range,
    region_by_id,
    region_limit_reached,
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
        self._color_band_clipboard: Optional[Dict[str, Any]] = None
        self._context_menu: Optional[Dict[str, Any]] = None
        self._context_menu_target_cache: Optional[Dict[str, Any]] = None
        self._context_menu_target_cached = False
        self._display_style_observed: Dict[str, Any] = {}
        self._state_write_depth = 0
        self._popup: Any = None
        self._popup_view_id: Optional[str] = None
        self._popup_syncing = False
        self._activating_tool = False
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

    @property
    def popup(self):
        return self._popup

    # ------------------------------------------------------------------ 浮窗（坐标 / 改名 / 移除）
    def _popup_anchor_widget(self):
        try:
            from PyQt5.QtWidgets import QWidget
        except Exception:
            return None
        for card in list(self._cards):
            if isinstance(card, QWidget):
                try:
                    if card.isVisible():
                        return card
                except RuntimeError:
                    continue
        for card in list(self._cards):
            if isinstance(card, QWidget):
                try:
                    _ = card.objectName()
                    return card
                except RuntimeError:
                    continue
        return None

    def _popup_owner_widget(self):
        anchor = self._popup_anchor_widget()
        if anchor is not None:
            try:
                win = anchor.window()
                if win is not None:
                    return win
            except RuntimeError:
                pass
        try:
            from PyQt5.QtWidgets import QApplication
            return QApplication.activeWindow()
        except Exception:
            return None

    def _ensure_popup(self):
        if self._closed:
            return None
        if self._popup is not None:
            try:
                _ = self._popup.objectName()
                return self._popup
            except RuntimeError:
                self._popup = None
        try:
            from PyQt5.QtWidgets import QApplication
            if QApplication.instance() is None:
                return None
            from .region_popup import EnhancementRegionPopup
            popup = EnhancementRegionPopup(self._popup_owner_widget())
            popup.edited.connect(self._commit_popup_bounds)
            popup.name_edited.connect(self._on_popup_name_edited)
            popup.remove_requested.connect(self._on_popup_remove_requested)
            self._popup = popup
        except Exception:
            self._logger.debug("创建局部增强区域浮窗失败", exc_info=True)
            self._popup = None
        return self._popup

    def _sync_popup(self, page=None, context=None, state=None) -> None:
        popup = self._popup
        if popup is None or self._closed:
            return
        if page is None:
            page = self.page_for_reference(view_id=self._popup_view_id)
        if page is not None and context is None:
            context = self.context_for(page, view_id=self._popup_view_id)
        if page is not None and context is not None and state is None:
            state = self.state_for(page, context, create=False)
        region = (
            None
            if (state is None or context is None or state.get("show_all_regions"))
            else selected_region(state)
        )
        if region is not None and region not in matching_regions(context, state.get("regions", [])):
            region = None
        labels = axis_labels_for_context(context) if (region is not None and context is not None) else ()
        phys = None
        if region is not None and context is not None:
            try:
                phys = physical_bounds(context, region["bounds"])
            except Exception:
                phys = None
        self._popup_syncing = True
        try:
            popup.set_region(region, labels, phys)
        except RuntimeError:
            self._popup = None
        except Exception:
            self._logger.debug("同步局部增强区域浮窗失败", exc_info=True)
        finally:
            self._popup_syncing = False

    def show_popup_for_view(
        self,
        view_id: Optional[str] = None,
        *,
        global_pos: Any = None,
        page=None,
    ) -> bool:
        if self._closed:
            return False
        if page is None:
            page = self.page_for_reference(view_id=view_id)
        if page is None:
            self.hide_popup()
            return False
        vid = str(view_id or "") or self._view_id_for_page(page)
        context = self.context_for(page, view_id=vid or None)
        state = self.state_for(page, context, create=False) if context is not None else None
        region = (
            None
            if (state is None or context is None or state.get("show_all_regions"))
            else selected_region(state)
        )
        if region is None:
            self.hide_popup()
            return False
        popup = self._ensure_popup()
        if popup is None:
            return False
        self._popup_view_id = vid or None
        self._sync_popup(page=page, context=context, state=state)
        try:
            from PyQt5.QtCore import QRect
            from PyQt5.QtWidgets import QWidget

            owner = self._popup_owner_widget()
            view_rect = None
            if isinstance(owner, QWidget):
                if popup.parentWidget() is not owner:
                    popup.setParent(owner, popup.windowFlags())
                if owner.isVisible():
                    view_rect = QRect(owner.mapToGlobal(owner.rect().topLeft()), owner.size())
            if global_pos is not None:
                popup.show_at(global_pos, view_key=vid or None, view_rect=view_rect)
            else:
                popup.show_near(self._popup_anchor_widget(), view_key=vid or None, view_rect=view_rect)
            return True
        except Exception:
            self._logger.debug("显示局部增强区域浮窗失败", exc_info=True)
            return False

    def show_popup_at_cursor(self, view_id: Optional[str] = None) -> bool:
        global_pos = None
        try:
            from PyQt5.QtGui import QCursor
            global_pos = QCursor.pos()
        except Exception:
            global_pos = None
        return self.show_popup_for_view(view_id=view_id, global_pos=global_pos)

    def hide_popup(self) -> None:
        popup = self._popup
        if popup is None:
            return
        try:
            popup.hide()
        except RuntimeError:
            self._popup = None
        except Exception:
            pass

    def _commit_popup_bounds(self) -> bool:
        if self._popup_syncing or self._popup is None or self._closed:
            return False
        page = self.page_for_reference(view_id=self._popup_view_id)
        if page is None:
            return False
        context = self.context_for(page, view_id=self._popup_view_id)
        state = self.state_for(page, context, create=False) if context is not None else None
        region = (
            None
            if (state is None or context is None or state.get("show_all_regions"))
            else selected_region(state)
        )
        if region is None:
            return False
        count = 6 if context.get("view") == "3d" else 4
        try:
            raw_physical = self._popup.read_bounds(count)
        except ValueError as exc:
            self._popup.set_error(str(exc))
            return False
        axes_count = count // 2
        for axis_idx in range(axes_count):
            lo = float(raw_physical[2 * axis_idx])
            hi = float(raw_physical[2 * axis_idx + 1])
            if not (np.isfinite(lo) and np.isfinite(hi)) or hi <= lo:
                self._popup.set_error("每条轴的下限必须小于上限。")
                return False
        logical = tuple(float(v) for v in logical_bounds(context, raw_physical))
        _axes, domain = geometry(context)
        clamped: List[float] = []
        for axis_idx in range(axes_count):
            d_low = float(domain[2 * axis_idx])
            d_high = float(domain[2 * axis_idx + 1])
            lo = max(d_low, min(d_high, float(logical[2 * axis_idx])))
            hi = max(d_low, min(d_high, float(logical[2 * axis_idx + 1])))
            if hi <= lo:
                self._popup.set_error("坐标超出当前数据范围。")
                return False
            clamped.extend((lo, hi))
        new_logical = tuple(clamped)
        if new_logical == tuple(float(v) for v in (region.get("bounds") or ())):
            self._sync_popup(page=page, context=context, state=state)
            return True
        update_region_bounds(region, new_logical)
        if context.get("view") == "3d":
            region["volume_bounds"] = tuple(region.get("bounds") or ())
        state["revision"] = int(state.get("revision", 0)) + 1
        self._write_state(page, state, recompute=False)
        self.finalize_geometry_change(page)
        return True

    def _on_popup_name_edited(self, text: str) -> bool:
        if self._popup_syncing or self._closed:
            return False
        page = self.page_for_reference(view_id=self._popup_view_id)
        if page is None:
            return False
        context = self.context_for(page, view_id=self._popup_view_id)
        state = self.state_for(page, context, create=False) if context is not None else None
        region = (
            None
            if (state is None or context is None or state.get("show_all_regions"))
            else selected_region(state)
        )
        if region is None:
            return False
        stripped = str(text or "").strip()
        default_name = str(region.get("default_name") or region.get("label") or region.get("name") or "R1")
        target_name = stripped or default_name
        if target_name == region.get("name"):
            self._sync_popup(page=page, context=context, state=state)
            return False
        region["name"] = target_name
        region["label"] = target_name
        state["revision"] = int(state.get("revision", 0)) + 1
        page_id = str(getattr(page, "page_id", "") or "")
        self._publish(
            "builtin.local_enhancement.region_renamed",
            {"page_id": page_id, "region_id": str(region.get("region_id") or ""), "name": target_name},
        )
        self.notify_page_changed(page, state)
        self.sync_views_for_page(page_id)
        self.sync_cards()
        self._sync_popup(page=page, context=context, state=state)
        return True

    def _on_popup_remove_requested(self) -> bool:
        if self._closed:
            return False
        page = self.page_for_reference(view_id=self._popup_view_id)
        if page is None:
            return False
        context = self.context_for(page, view_id=self._popup_view_id)
        state = self.state_for(page, context, create=False) if context is not None else None
        region = (
            None
            if (state is None or context is None or state.get("show_all_regions"))
            else selected_region(state)
        )
        if region is None:
            self.hide_popup()
            return False
        removed = self.delete_region(str(region.get("region_id") or ""), page=page)
        if removed:
            self.hide_popup()
        return removed

    # ------------------------------------------------------------------ 画布工具协调
    def _active_canvas_tool(self, view_id: str):
        canvas = self._canvas
        vid = str(view_id or "")
        if canvas is None or not vid:
            return None
        getter = getattr(canvas, "active_tool", None)
        if not callable(getter):
            return None
        try:
            return getter(vid)
        except Exception:
            return None

    def _other_tool_active(self, view_id: str) -> bool:
        active = self._active_canvas_tool(view_id)
        if active is None:
            return False
        return str(getattr(active, "tool_id", "") or "") != TOOL_ID

    @staticmethod
    def _page_wants_edit_tool(context, state) -> bool:
        if context is None or not isinstance(state, Mapping):
            return False
        regions = matching_regions(context, state.get("regions", []))
        if not regions:
            return False
        if state.get("show_all_regions"):
            return True
        selected_id = state.get("selected_id")
        return any(r.get("region_id") == selected_id for r in regions)

    def _activate_edit_tool_for_view(self, view_id: str) -> bool:
        canvas = self._canvas
        vid = str(view_id or "")
        if self._closed or canvas is None or not vid:
            return False
        activate = getattr(canvas, "activate_tool", None)
        if not callable(activate):
            return False
        current = self._active_canvas_tool(vid)
        if current is not None and str(getattr(current, "tool_id", "") or "") == TOOL_ID:
            self._tool_views.add(vid)
            return True
        self._activating_tool = True
        try:
            return bool(activate(vid, TOOL_ID))
        except Exception:
            return False
        finally:
            self._activating_tool = False

    def _activate_edit_tool_for_page(self, page) -> None:
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id:
            return
        for vid in self.view_ids_for_page(page_id):
            self._activate_edit_tool_for_view(vid)

    def _deactivate_edit_tool_for_page(self, page, *, reason: str = "deselected") -> None:
        canvas = self._canvas
        page_id = str(getattr(page, "page_id", "") or "")
        if canvas is None or not page_id:
            return
        deactivate = getattr(canvas, "deactivate_tool", None)
        if not callable(deactivate):
            return
        for vid in self.view_ids_for_page(page_id):
            current = self._active_canvas_tool(vid)
            if current is not None and str(getattr(current, "tool_id", "") or "") == TOOL_ID:
                try:
                    deactivate(vid, reason=str(reason or "deselected"))
                except Exception:
                    pass

    def _publish(self, topic: str, payload: Dict[str, Any]) -> None:
        try:
            self._ctx.publish(topic, payload)
        except Exception:
            pass

    def _notice(self, level: str, message: str) -> None:
        """向用户给出明确提示：外壳 toast（可用时）+ 插件内可订阅话题。"""
        shell = self._shell
        toast = getattr(shell, "show_toast", None) if shell is not None else None
        if callable(toast):
            try:
                toast(str(level), str(message))
            except Exception:
                pass
        self._publish(
            "builtin.local_enhancement.notice",
            {"level": str(level), "message": str(message)},
        )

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
            self._state_write_depth += 1
            try:
                receipt = updater(page_id, payload, recompute=bool(recompute))
                ok = getattr(receipt, "ok", None)
                if ok is None and isinstance(receipt, Mapping):
                    ok = receipt.get("ok")
                wrote = True if ok is None else bool(ok)
            except Exception:
                wrote = False
            finally:
                self._state_write_depth = max(0, self._state_write_depth - 1)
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

    def _page_by_id_exact(self, page_id: Any):
        """按页面 ID 精确解析；页面不存在 / 已删除返回 None（绝不回落焦点页）。"""
        if not page_id or self._workspace is None:
            return None
        try:
            return self._workspace.get_page(str(page_id))
        except Exception:
            return None

    def page_for_reference(self, *, page_id: Optional[str] = None, view_id: Optional[str] = None):
        if view_id is not None:
            page = self.page_for_view(str(view_id))
            if page_id is not None and getattr(page, "page_id", None) != page_id:
                return None
            return page
        if page_id is not None:
            return self._page_by_id_exact(page_id)
        return self.active_page()

    def context_menu_page_id(self) -> Optional[str]:
        """右键菜单打开时被右键（命中）页面的 page_id；不在菜单上下文时返回 None。"""
        payload = self._context_menu
        if not isinstance(payload, Mapping):
            return None
        page_id = str(payload.get("page_id") or "")
        return page_id or None

    def _menu_or_active_page(self):
        """右键菜单动作按命中页解析；命中页已删除返回 None，不回落到焦点页。"""
        payload = self._context_menu
        if isinstance(payload, Mapping):
            page_id = str(payload.get("page_id") or "")
            if page_id:
                return self._page_by_id_exact(page_id)
            return self.active_page() or self.active_view_page()
        return self.active_page() or self.active_view_page()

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
        if self._other_tool_active(vid):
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

    def card_state(self, page=None, *, page_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if page_id is not None:
            page = self._page_by_id_exact(page_id)
            if page is None:
                return None
        if page is None:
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
                "at_limit": False,
                "max_regions": state_module.MAX_REGIONS,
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
            "at_limit": region_limit_reached(state) if state else False,
            "max_regions": state_module.MAX_REGIONS,
            "view": context.get("view", ""),
            "status": status,
        }

    def menu_card_state(self) -> Optional[Dict[str, Any]]:
        """右键菜单用的卡片状态：解析到命中页而不是焦点页。"""
        page_id = self.context_menu_page_id()
        if page_id is None:
            return self.card_state()
        return self.card_state(page_id=page_id)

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
    def _with_active(self, create=True, *, page=None):
        if page is None:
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
        if self._page_wants_edit_tool(_context, state):
            self._activate_edit_tool_for_page(page)
        else:
            self._deactivate_edit_tool_for_page(page, reason="deselected")
        self.sync_views_for_page(getattr(page, "page_id", ""))
        self.sync_cards()
        if state.get("show_all_regions") or selected_region(state) is None:
            self.hide_popup()
        else:
            self._sync_popup(page=page, context=_context, state=state)
        self._publish_display_style_sync(page, None, state)
        self._publish("builtin.local_enhancement.selection_changed", {"page_id": str(getattr(page, "page_id", "")), "target_id": str(target_id or "")})
        return True

    def add_region(self, *, page_id: Optional[str] = None, initial_bounds=None, name=None, selection_id=None):
        page = self._page_by_id_exact(page_id) if page_id is not None else self.active_page() or self.active_view_page()
        if page is None:
            return None
        context = self.context_for(page)
        if context is None:
            return None
        # 在副本中一次构造完整区域，避免推送空状态或默认盒后再覆盖调用者的修改。
        state = ensure_state(self.params_for(page), context)
        if region_limit_reached(state):
            # G4-020：保留 32 个区域上限，但到顶必须明确提示并让入口禁用，不静默返回。
            self._notice(
                "warning",
                f"局部增强区域最多 {state_module.MAX_REGIONS} 个，已达上限。",
            )
            self._publish(
                "builtin.local_enhancement.region_limit_reached",
                {
                    "page_id": str(getattr(page, "page_id", "") or ""),
                    "max_regions": state_module.MAX_REGIONS,
                },
            )
            self.sync_cards()
            return None
        region = add_region(state, context)
        if initial_bounds is not None:
            update_region_bounds(region, logical_bounds(context, initial_bounds))
            region["source_selection_id"] = selection_id
            if name and str(name).strip():
                region["name"] = str(name).strip()
        if state.get("background_locked_range") is not None:
            # 全局锁开启时，新增区域立即锁定自己当前的实测范围。
            fields = resolve_display_fields(context, state, background_range=None)
            set_regions_locked(state, True, context=context, fields=fields, lock_background=False)
        page_id = str(getattr(page, "page_id", ""))
        self.stats.invalidate(page_id)
        self.notify_page_changed(page, state)
        if initial_bounds is None:
            self._activate_edit_tool_for_page(page)
        self.sync_views_for_page(page_id)
        self.sync_cards()
        self._publish_display_style_sync(page, context, state)
        if initial_bounds is None:
            self.show_popup_for_view(self._view_id_for_page(page) or None, page=page)
        self._publish(
            "builtin.local_enhancement.region_added",
            {"page_id": page_id, "region_id": region["region_id"]},
        )
        return region

    def delete_region(self, region_id: str, *, page=None) -> bool:
        if page is not None:
            page = self._fresh_page(page)
            context = self.context_for(page)
            state = self.state_for(page, context, create=False) if context is not None else None
            current = (page, context, state) if state is not None else None
        else:
            current = self._with_active(create=False)
        if current is None:
            return False
        page, _context, state = current
        if not delete_region(state, region_id):
            return False
        page_id = str(getattr(page, "page_id", ""))
        self.stats.invalidate(page_id)
        self.notify_page_changed(page, state)
        if self._page_wants_edit_tool(_context, state):
            self._activate_edit_tool_for_page(page)
            self._sync_popup(page=page, context=_context, state=state)
        else:
            self.hide_popup()
            self._deactivate_edit_tool_for_page(page, reason="deselected")
        self.sync_views_for_page(page_id)
        self.sync_cards()
        self._publish_display_style_sync(page, None, state)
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
        self._sync_popup(page=page, context=_context, state=state)
        return True

    def toggle_lock(self, locked: Optional[bool] = None, *, page_id: Optional[str] = None) -> bool:
        """1.x 全局锁定：背景 + 全部区域各自按当前实测范围冻结／一起解除。

        无论当前选中区域、是否处于「全部显示」，按钮与 Agent 工具都走这一入口。
        """
        page = self._page_by_id_exact(page_id) if page_id is not None else self.active_page() or self.active_view_page()
        if page is None:
            return False
        context = self.context_for(page)
        if context is None:
            return False
        state = self.state_for(page, context, create=False)
        currently_locked = bool(state and any_locked(state))
        target = (not currently_locked) if locked is None else bool(locked)
        if state is None:
            if not target:
                self.sync_cards()
                return False
            state = self.state_for(page, context, create=True)
            if state is None:
                return False
        fields = resolve_display_fields(context, state, background_range=None)
        set_regions_locked(state, target, context=context, fields=fields)
        if target and not any_locked(state):
            self._notice("warning", "无法锁定强度范围：当前页面没有可用数据。")
            self.sync_cards()
            return False
        page_id = str(getattr(page, "page_id", "") or "")
        self.stats.invalidate(page_id)
        self.notify_page_changed(page, state)
        self.sync_views_for_page(page_id)
        self.sync_cards()
        self._publish(
            "builtin.local_enhancement.lock_changed",
            {"page_id": page_id, "locked": bool(target)},
        )
        return True

    def set_all_regions_locked(self, locked: bool) -> bool:
        return self.toggle_lock(bool(locked))

    def set_show_all(self, enabled: bool, *, page_id: Optional[str] = None) -> bool:
        """切换「显示全部增强区域」；与下拉框选择同一状态源。"""
        page = None
        if page_id is not None:
            page = self._page_by_id_exact(page_id)
            if page is None:
                return False
        current = self._with_active(create=False, page=page)
        if current is None:
            return False
        page, context, state = current
        value = bool(enabled)
        if bool(state.get("show_all_regions")) == value:
            self.sync_cards()
            return True
        state["show_all_regions"] = value
        state["revision"] = int(state.get("revision", 0)) + 1
        page_id = str(getattr(page, "page_id", "") or "")
        self._write_state(page, state, recompute=False)
        if value:
            self.hide_popup()
            if self._page_wants_edit_tool(context, state):
                self._activate_edit_tool_for_page(page)
        else:
            if self._page_wants_edit_tool(context, state):
                self._activate_edit_tool_for_page(page)
                self._sync_popup(page=page, context=context, state=state)
            else:
                self.hide_popup()
                self._deactivate_edit_tool_for_page(page, reason="deselected")
        self.sync_views_for_page(page_id)
        self.sync_cards()
        self._publish_display_style_sync(page, context, state)
        self._publish(
            "builtin.local_enhancement.show_all_changed",
            {"page_id": page_id, "show_all": value},
        )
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
        if self._popup_view_id is None or self._popup_view_id == vid:
            self.hide_popup()
        self.sync_view(vid)
        self._publish(
            "builtin.local_enhancement.tool_deactivated",
            {"view_id": vid, "reason": str(reason or "")},
        )

    def handle_escape(self, view_id: Optional[str] = None) -> bool:
        """两级 Esc：浮窗打开时先收起浮窗；否则取消选中区域回到背景。"""
        popup = self._popup
        if popup is not None:
            try:
                if popup.isVisible():
                    self.hide_popup()
                    return True
            except RuntimeError:
                self._popup = None
        page = self.page_for_reference(view_id=view_id)
        if page is None:
            return False
        context = self.context_for(page, view_id=view_id)
        state = self.state_for(page, context, create=False) if context is not None else None
        if state is None:
            return False
        if state.get("selected_id") is not None or state.get("show_all_regions"):
            if select_target(state, ""):
                page_id = str(getattr(page, "page_id", "") or "")
                self._write_state(page, state, recompute=False)
                self._deactivate_edit_tool_for_page(page, reason="esc")
                self.sync_views_for_page(page_id)
                self.sync_cards()
                self._publish_display_style_sync(page, context, state)
                self._publish(
                    "builtin.local_enhancement.selection_changed",
                    {"page_id": page_id, "target_id": ""},
                )
                return True
        return False

    def select_for_edit(self, page, context, state, region_id: str) -> None:
        if state.get("selected_id") == region_id and not state.get("show_all_regions"):
            return
        state["selected_id"] = str(region_id)
        state["show_all_regions"] = False
        page_id = str(getattr(page, "page_id", ""))
        self._write_state(page, state, recompute=False)
        self.sync_views_for_page(page_id)
        self.sync_cards()
        self._sync_popup(page=page, context=context, state=state)

    def after_geometry_changed(self, page, view_id: str, state=None) -> None:
        if state is not None:
            self._write_state(page, state, recompute=False)
        self.sync_view(str(view_id))
        self.sync_cards()
        self._sync_popup(page=page, state=state)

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
        self._sync_popup(page=page, context=context, state=state)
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
            locked_background_range(state),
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
        locked = locked_background_range(state)
        if locked is not None:
            return locked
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
        if self._has_pending_locks(state):
            self.freeze_pending_locks(page, context=context, state=state, recompute=False)
            state = self.state_for(page, context, create=False)
            if state is None:
                return None
        locked = locked_background_range(state)
        bg = locked
        key = self._background_key(page, context, state)
        hit = False
        if bg is None:
            hit, value = self.stats.peek(str(getattr(page, "page_id", "")), key)
            if hit:
                bg = value
        fields = resolve_display_fields(context, state, background_range=bg)
        if fields is not None:
            fields["background_range_from_cache"] = bool(hit and bg is not None)
        return fields

    def describe(self, page, *, background_locked_range=None):
        context = self.context_for(page)
        if context is None:
            return None
        state = self.state_for(page, context, create=False)
        if state is None:
            return None
        if background_locked_range is None:
            background_locked_range = locked_background_range(state)
        if background_locked_range is None:
            key = self._background_key(page, context, state)
            hit, value = self.stats.peek(str(getattr(page, "page_id", "")), key)
            if hit:
                background_locked_range = value
        return describe_enhancement(context, state, background_locked_range=background_locked_range)

    # ------------------------------------------------------------------ 新页继承来源页增强状态
    def _provider_for_page_kind(self, page_kind: Any) -> Any:
        kind = str(page_kind or "")
        if not kind:
            return None
        try:
            for provider in tuple(self._ctx.contributions(EXT_PAGE_TYPES)):
                if str(getattr(provider, "page_kind", "") or "") == kind:
                    return provider
        except Exception:
            return None
        return None

    def _is_display_page(self, page) -> bool:
        provider = self._provider_for_page_kind(getattr(page, "page_kind", ""))
        if provider is None:
            return False
        kind = ""
        resolver = getattr(provider, "surface_kind_for", None)
        if callable(resolver):
            try:
                kind = str(resolver(page) or "")
            except Exception:
                kind = ""
        if not kind:
            kind = str(getattr(provider, "surface_kind", "") or "")
        return kind in ("2d", "3d")

    def _source_page_ids_for(self, page, params, payload) -> List[str]:
        candidates: List[str] = []

        def add(value: Any) -> None:
            text = str(value or "").strip()
            if text and text not in candidates:
                candidates.append(text)

        own_id = str(getattr(page, "page_id", "") or "")
        if isinstance(params, Mapping):
            add(params.get("source_page_id"))
            for key in ("source_3d", "source", "path_source"):
                block = params.get(key)
                if isinstance(block, Mapping):
                    add(block.get("source_page_id"))
            for block in params.values():
                if isinstance(block, Mapping):
                    add(block.get("source_page_id"))
        add(getattr(page, "parent_page_id", None))
        if isinstance(payload, Mapping):
            add(payload.get("parent_page_id"))
            add(payload.get("source_page_id"))
        return [value for value in candidates if value != own_id]

    def _inherit_enhancement_state(self, page, payload=None) -> bool:
        """新建显示页继承来源页的局部增强状态（延迟锁定）。"""
        workspace = self._workspace
        if page is None or workspace is None or not self._is_display_page(page):
            return False
        params = self.params_for(page)
        if isinstance(params.get(STATE_KEY), Mapping):
            return False
        candidates: List[Any] = []
        active = self.active_page()
        if active is not None and str(getattr(active, "page_id", "") or "") != str(
            getattr(page, "page_id", "") or ""
        ):
            candidates.append(active)
        for source_id in self._source_page_ids_for(page, params, payload):
            try:
                source = workspace.get_page(source_id)
            except Exception:
                source = None
            if source is not None:
                candidates.append(source)
        for source in candidates:
            if source is page:
                continue
            source_state = self.params_for(source).get(STATE_KEY)
            if not isinstance(source_state, Mapping) or not source_state:
                continue
            inherited = copy.deepcopy(dict(source_state))
            inherited["regions"] = copy.deepcopy(list(source_state.get("regions") or []))
            defer_range_locks(inherited)
            if inherited.pop("background_locked_range", None) is not None:
                inherited["background_lock_pending"] = True
            page_id = str(getattr(page, "page_id", "") or "")
            if not page_id:
                return False
            updater = getattr(workspace, "update_page_params", None)
            if callable(updater):
                try:
                    updater(page_id, {STATE_KEY: inherited}, recompute=False)
                    return True
                except Exception:
                    return False
            return False
        return False

    def _maybe_inherit_enhancement(self, payload=None) -> bool:
        if not isinstance(payload, Mapping):
            return False
        page_id = str(payload.get("page_id") or payload.get("view_id") or "")
        if not page_id or self._workspace is None:
            return False
        try:
            page = self._workspace.get_page(page_id)
        except Exception:
            page = None
        try:
            return self._inherit_enhancement_state(page, payload)
        except Exception:
            self._logger.exception("新页继承局部增强状态失败（page_id=%s）", page_id)
            return False

    # ------------------------------------------------------------------ 右键命中区域 / 色带目标
    @staticmethod
    def _outlined_regions(context, state):
        regions = matching_regions(context, state.get("regions", []))
        if state.get("show_all_regions"):
            return list(regions)
        selected_id = state.get("selected_id")
        return [r for r in regions if r.get("region_id") == selected_id]

    @staticmethod
    def _convex_hull(points):
        pts = sorted(set((float(x), float(y)) for x, y in points))
        if len(pts) <= 1:
            return pts

        def cross(origin, a, b):
            return ((a[0] - origin[0]) * (b[1] - origin[1])
                    - (a[1] - origin[1]) * (b[0] - origin[0]))

        lower = []
        for point in pts:
            while len(lower) >= 2 and cross(lower[-2], lower[-1], point) <= 0:
                lower.pop()
            lower.append(point)
        upper = []
        for point in reversed(pts):
            while len(upper) >= 2 and cross(upper[-2], upper[-1], point) <= 0:
                upper.pop()
            upper.append(point)
        return lower[:-1] + upper[:-1]

    @staticmethod
    def _point_in_convex_polygon(x, y, polygon):
        if len(polygon) < 3:
            return False
        for index, (x1, y1) in enumerate(polygon):
            x2, y2 = polygon[(index + 1) % len(polygon)]
            if (x2 - x1) * (y - y1) - (y2 - y1) * (x - x1) < -1e-6:
                return False
        return True

    def region_at_2d_point(self, context, state, point):
        if context is None or state is None or point is None:
            return None
        try:
            x, y = float(point[0]), float(point[1])
        except Exception:
            return None
        for region in reversed(self._outlined_regions(context, state)):
            bounds = physical_bounds(context, region["bounds"])
            if bounds[0] <= x <= bounds[1] and bounds[2] <= y <= bounds[3]:
                return region
        return None

    def region_at_3d_viewport(self, view_id, context, state, viewport_xy):
        canvas = self._canvas
        if canvas is None or context is None or state is None or viewport_xy is None:
            return None
        try:
            px, py = float(viewport_xy[0]), float(viewport_xy[1])
        except Exception:
            return None
        candidates = []
        for region in reversed(self._outlined_regions(context, state)):
            bounds = tuple(float(v) for v in physical_bounds(context, region["bounds"]))
            points = []
            depth = 0.0
            valid = True
            for ix in (0, 1):
                for iy in (0, 1):
                    for ie in (0, 1):
                        data_point = (bounds[ix], bounds[2 + iy], bounds[4 + ie])
                        world = canvas.map_3d_data_to_world(str(view_id), data_point)
                        if world is None:
                            valid = False
                            break
                        display = canvas.map_3d_world_to_display(str(view_id), world)
                        if display is None:
                            valid = False
                            break
                        points.append((float(display[0]), float(display[1])))
                        depth += float(display[2]) if len(display) > 2 else 0.0
                    if not valid:
                        break
                if not valid:
                    break
            if not valid or len(points) < 8:
                continue
            if self._point_in_convex_polygon(px, py, self._convex_hull(points)):
                candidates.append((depth / len(points), str(region.get("region_id") or "")))
        return min(candidates)[1] if candidates else None

    def _on_context_menu_requested(self, payload=None) -> None:
        if not isinstance(payload, Mapping):
            self._context_menu = None
        else:
            self._context_menu = dict(payload)
        self._context_menu_target_cache = None
        self._context_menu_target_cached = False

    def _on_context_menu_closed(self, _payload=None) -> None:
        self._context_menu = None
        self._context_menu_target_cache = None
        self._context_menu_target_cached = False

    def has_context_menu_context(self) -> bool:
        return isinstance(self._context_menu, Mapping)

    def context_menu_target(self) -> Optional[Dict[str, Any]]:
        """解析右键上下文中的区域 / 色带目标（按事件缓存）。"""
        if self._context_menu_target_cached:
            return None if self._context_menu_target_cache is None else dict(self._context_menu_target_cache)
        self._context_menu_target_cached = True
        payload = self._context_menu
        result: Optional[Dict[str, Any]] = None
        if isinstance(payload, Mapping):
            payload_page_id = str(payload.get("page_id") or "")
            page = (
                self._page_by_id_exact(payload_page_id)
                if payload_page_id
                else self.active_page()
            )
            if page is not None:
                view_id = str(payload.get("view_id") or "")
                context = self.context_for(page, view_id=view_id or None)
                state = self.state_for(page, context, create=False) if context is not None else None
                if context is not None:
                    view_kind = str(payload.get("view_kind") or context.get("view") or "")
                    suppress_band = bool(payload.get("suppress_color_band"))
                    suppress_delete = bool(payload.get("suppress_region_delete"))
                    hit_obj = payload.get("hit_object")
                    band_target = None
                    if not suppress_band:
                        raw_band = payload.get("band_target")
                        if raw_band is None and isinstance(hit_obj, Mapping) and hit_obj.get("kind") == "colorbar":
                            raw_band = hit_obj.get("band_target")
                        if isinstance(raw_band, (tuple, list)) and len(raw_band) == 2:
                            band_target = (str(raw_band[0]), None if raw_band[1] is None else str(raw_band[1]))
                    region = None
                    point = None
                    # 1.x：只有右键命中色带（colorbar/scalar bar）时才出现复制/粘贴色带，
                    # 命中色带或裁剪模式下不提供删除增强区域。
                    if band_target is None and not suppress_delete:
                        if view_kind == "2d":
                            point = payload.get("data_xy")
                            if point is None and payload.get("viewport_xy") is not None and self._canvas is not None:
                                try:
                                    point = self._canvas.map_2d_viewport_to_data(
                                        view_id, *payload.get("viewport_xy")
                                    )
                                except Exception:
                                    point = None
                            region = self.region_at_2d_point(context, state, point)
                        elif view_kind == "3d":
                            rid = self.region_at_3d_viewport(view_id, context, state, payload.get("viewport_xy"))
                            region = region_by_id(state, rid) if (rid and state is not None) else None
                    result = {
                        "page_id": str(getattr(page, "page_id", "") or ""),
                        "view_id": view_id,
                        "view_kind": view_kind,
                        "region_id": str(region.get("region_id")) if region is not None else None,
                        "label": str(region.get("label") or region.get("name") or "区域") if region is not None else "背景",
                        "band_target": band_target,
                    }
        self._context_menu_target_cache = result
        return None if result is None else dict(result)

    def context_menu_hits_region(self) -> bool:
        """右键是否命中某个增强区域（菜单据此决定是否显示删除项）。"""
        target = self.context_menu_target()
        return bool(isinstance(target, Mapping) and target.get("region_id"))

    def _point_in_display_domain(self, context, point) -> bool:
        """物理坐标点是否落在当前 2D/3D 显示域内。"""
        if context is None or point is None:
            return False
        try:
            x, y = float(point[0]), float(point[1])
        except Exception:
            return False
        coords = context.get("coords") or {}
        try:
            if context.get("view") == "2d":
                plot = context.get("plot_axes") or {}
                rect = context.get("plot_logical_bounds") or {}
                xv = np.asarray(coords[plot.get("x_key")], dtype=float).reshape(-1)
                yv = np.asarray(coords[plot.get("y_key")], dtype=float).reshape(-1)
                x0, x1 = sorted((float(xv[int(rect["x_low"])]), float(xv[int(rect["x_up"])])))
                y0, y1 = sorted((float(yv[int(rect["y_low"])]), float(yv[int(rect["y_up"])])))
                return x0 <= x <= x1 and y0 <= y <= y1
            if context.get("view") == "3d":
                bounds = data_bounds_logical(context)
                for index, key in enumerate(("X", "Y", "E")):
                    values = np.asarray(coords[key], dtype=float).reshape(-1)
                    low, high = sorted(
                        (
                            float(values[int(bounds[2 * index])]),
                            float(values[int(bounds[2 * index + 1])]),
                        )
                    )
                    if not (low <= float(point[index]) <= high):
                        return False
                return True
        except Exception:
            return False
        return False

    def delete_context_region(self) -> bool:
        target = self.context_menu_target()
        if not target or not target.get("region_id"):
            return False
        page = self._page_by_id_exact(target.get("page_id"))
        if page is None:
            return False
        return self.delete_region(str(target["region_id"]), page=page)

    # ------------------------------------------------------------------ 色带复制 / 粘贴
    def _band_region(self, target, state):
        kind, region_id = target
        if kind != "region" or state is None:
            return None
        return region_by_id(state, region_id)

    def band_target_label(self, target, state=None) -> str:
        kind, _region_id = target
        if kind == "background":
            return "背景"
        region = self._band_region(target, state)
        return str((region or {}).get("label") or (region or {}).get("name") or "区域")

    def current_color_band_target(self, state=None):
        if state is None:
            return ("background", None)
        if state.get("show_all_regions"):
            return ("background", None)
        region_id = state.get("selected_id")
        if region_id and region_by_id(state, region_id) is not None:
            return ("region", str(region_id))
        return ("background", None)

    @staticmethod
    def _writable_band_style(container, key):
        style = container.get(key)
        if not isinstance(style, dict):
            style = copy.deepcopy(new_display_style())
            container[key] = style
        return style

    def band_target_style(self, target, state=None):
        kind, region_id = target
        if kind == "background":
            style = state.get("background") if isinstance(state, dict) else None
        else:
            region = self._band_region(target, state)
            if region is None:
                return None
            style = (
                state.get("common_style")
                if isinstance(state, dict) and state.get("common")
                else region.get("style")
            )
        if not isinstance(style, Mapping):
            return None
        try:
            levels = tuple(float(v) for v in style.get("levels", (0.0, 50.0, 100.0)))
        except (TypeError, ValueError):
            return None
        return levels if len(levels) == 3 else None

    def copy_color_band(self, target=None) -> bool:
        page = self._menu_or_active_page()
        if page is None:
            return False
        context = self.context_for(page)
        state = self.state_for(page, context, create=False) if context is not None else None
        if target is None and self.has_context_menu_context():
            ctx_target = self.context_menu_target()
            band = ctx_target.get("band_target") if isinstance(ctx_target, Mapping) else None
            if isinstance(band, (tuple, list)) and len(band) == 2:
                target = (str(band[0]), band[1])
        if target is None:
            target = self.current_color_band_target(state)
        levels = self.band_target_style(target, state)
        if levels is None and state is None and tuple(target) == ("background", None):
            params = self.params_for(page)
            raw = params.get("display_style")
            base = (
                resolved_display_style(dict(raw))
                if isinstance(raw, Mapping)
                else new_display_style()
            )
            levels = tuple(float(v) for v in base.get("levels", (0.0, 50.0, 100.0)))
        if levels is None:
            return False
        self._color_band_clipboard = {
            "levels": levels,
            "source": self.band_target_label(target, state),
        }
        self._publish(
            "builtin.local_enhancement.color_band_copied",
            {"levels": tuple(levels), "source": self._color_band_clipboard["source"]},
        )
        return True

    @property
    def color_band_clipboard(self):
        return None if self._color_band_clipboard is None else dict(self._color_band_clipboard)

    def paste_color_band(self, target=None) -> bool:
        clipboard = self._color_band_clipboard
        if not clipboard:
            return False
        levels = tuple(float(v) for v in clipboard.get("levels", ()))
        if len(levels) != 3:
            return False
        page = self._menu_or_active_page()
        if page is None:
            return False
        context = self.context_for(page)
        state = self.state_for(page, context, create=False) if context is not None else None
        if target is None and self.has_context_menu_context():
            ctx_target = self.context_menu_target()
            band = ctx_target.get("band_target") if isinstance(ctx_target, Mapping) else None
            if isinstance(band, (tuple, list)) and len(band) == 2:
                target = (str(band[0]), band[1])
        if target is None:
            target = self.current_color_band_target(state)
        kind, _region_id = target
        if state is None:
            if kind != "background":
                return False
            params = self.params_for(page)
            raw = params.get("display_style")
            base = resolved_display_style(dict(raw)) if isinstance(raw, Mapping) else new_display_style()
            if tuple(float(v) for v in base.get("levels", ())) == levels:
                return False
            style = new_display_style(
                levels,
                base.get("opacity_mode"),
                base.get("colormap_range", (0.0, 1.0)),
                base.get("opacity", {}).get("points"),
                opacity_interpolation=base.get("opacity", {}).get("interpolation"),
                opacity_segments=base.get("opacity", {}).get("segments"),
            )
            updated = self._write_display_style_params(page, style, recompute=True)
            self._publish(
                "builtin.local_enhancement.color_band_pasted",
                {"page_id": str(getattr(page, "page_id", "")), "target": ["background", None]},
            )
            return bool(updated)
        changed = False
        if kind == "background":
            style = self._writable_band_style(state, "background")
        else:
            region = self._band_region(target, state)
            if region is None:
                return False
            if state.get("common"):
                style = self._writable_band_style(state, "common_style")
            else:
                style = self._writable_band_style(region, "style")
        current_levels = tuple(float(v) for v in style.get("levels", ())) if isinstance(style, Mapping) else ()
        if current_levels != levels:
            style["levels"] = levels
            changed = True
        if not changed:
            return False
        state["revision"] = int(state.get("revision", 0)) + 1
        page_id = str(getattr(page, "page_id", "") or "")
        self.notify_page_changed(page, state, recompute=True)
        self.sync_views_for_page(page_id)
        self.sync_cards()
        self._publish(
            "builtin.local_enhancement.color_band_pasted",
            {
                "page_id": page_id,
                "target": [kind, None if kind == "background" else str(target[1])],
                "levels": tuple(levels),
            },
        )
        return True

    def _write_display_style_params(self, page, style, *, recompute: bool = True) -> bool:
        workspace = self._workspace
        page_id = str(getattr(page, "page_id", "") or "")
        if workspace is None or not page_id:
            return False
        updater = getattr(workspace, "update_page_params", None)
        if not callable(updater):
            return False
        self._state_write_depth += 1
        try:
            updater(page_id, {"display_style": copy.deepcopy(dict(style))}, recompute=bool(recompute))
        except Exception:
            return False
        finally:
            self._state_write_depth = max(0, self._state_write_depth - 1)
        self._display_style_observed[page_id] = copy.deepcopy(dict(style))
        return True

    # ------------------------------------------------------------------ 显示控件卡片联动
    def _display_style_sync_payload(self, page, context, state) -> Dict[str, Any]:
        selected = None if state.get("show_all_regions") else selected_region(state)
        if selected is not None and state.get("common"):
            style = state.get("common_style")
            target = ("common", selected.get("region_id"))
        elif selected is not None:
            style = selected.get("style")
            target = ("region", selected.get("region_id"))
        elif state.get("show_all_regions"):
            style = state.get("background")
            target = ("show_all", None)
        else:
            style = state.get("background")
            target = ("background", None)
        style = style if isinstance(style, Mapping) else new_display_style()
        params = self.params_for(page)
        colormap = str(params.get("colormap") or "magma")
        return {
            "page_id": str(getattr(page, "page_id", "") or ""),
            "target": [target[0], target[1]],
            "style": copy.deepcopy(dict(style)),
            "colormap": colormap,
        }

    def _publish_display_style_sync(self, page, context=None, state=None) -> None:
        """把当前调整对象的样式广播给显示控件卡片（UI 回显，不写页面参数）。"""
        if page is None:
            return
        context = context or self.context_for(page)
        if context is None:
            return
        state = state or self.state_for(page, context, create=False)
        if not isinstance(state, Mapping):
            return
        self._publish(
            "builtin.local_enhancement.display_style_sync",
            self._display_style_sync_payload(page, context, state),
        )

    @staticmethod
    def _page_display_style(page):
        provenance = getattr(page, "provenance", None)
        params = None
        if isinstance(provenance, Mapping):
            params = provenance.get("params")
        elif provenance is not None:
            try:
                params = provenance.get("params")
            except Exception:
                params = None
        if not isinstance(params, Mapping):
            return None
        raw = params.get("display_style")
        if not isinstance(raw, Mapping):
            return None
        try:
            return resolved_display_style(dict(raw))
        except Exception:
            return copy.deepcopy(dict(raw))

    def _remember_display_style_baseline(self, page) -> None:
        if page is None:
            return
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id or page_id in self._display_style_observed:
            return
        style = self._page_display_style(page) or new_display_style()
        self._display_style_observed[page_id] = copy.deepcopy(dict(style))

    def _on_display_controls_style_changed(self, payload=None) -> None:
        if self._closed or not isinstance(payload, Mapping):
            return False
        # 显示控件回显（外部目标样式同步 / 页面参数回读）不是用户提交。
        if payload.get("echo") is True:
            return False
        # 自身写回页面触发的 workspace.page_updated 会让显示控件回读并广播样式；
        # 写回期间的广播不得反向提交到增强目标。
        if self._state_write_depth > 0:
            return False
        page_id = str(payload.get("page_id") or "")
        raw_style = payload.get("style")
        if not page_id or not isinstance(raw_style, Mapping):
            return False
        workspace = self._workspace
        if workspace is None:
            return False
        try:
            page = workspace.get_page(page_id)
        except Exception:
            page = None
        if page is None:
            return False
        try:
            style = resolved_display_style(dict(raw_style))
        except Exception:
            style = copy.deepcopy(dict(raw_style))
        observed = self._display_style_observed.get(page_id)
        if payload.get("target") is not True:
            # 显示控件在页面参数更新后会以当前页面样式广播 style_changed 做回显
            # （refresh_page_state 不带 target 标记）。仅当广播样式与已观察的页面
            # 样式不同，才视为用户在卡片上真正提交了新的显示样式。
            params_style = self._page_display_style(page)
            if observed is None:
                baseline = params_style if params_style is not None else new_display_style()
                if same_display_style(baseline, style):
                    self._display_style_observed[page_id] = copy.deepcopy(dict(style))
                    return False
            elif same_display_style(observed, style):
                return False
            elif params_style is not None and same_display_style(params_style, style):
                # 页面样式参数从未变化（或与广播一致），且与上次观察不同：视为真实编辑。
                pass
        context = self.context_for(page)
        state = self.state_for(page, context, create=False) if context is not None else None
        if state is None:
            return False
        targets = []
        if state.get("show_all_regions"):
            targets = [(state, "background")] + [
                (region, "style") for region in state.get("regions", [])
            ]
            if state.get("common"):
                targets.append((state, "common_style"))
        else:
            region = selected_region(state)
            if region is not None and state.get("common"):
                targets = [(state, "common_style")]
            elif region is not None:
                targets = [(region, "style")]
            else:
                targets = [(state, "background")]
        changed = False
        for container, key in targets:
            current = container.get(key)
            if same_display_style(current, style):
                continue
            container[key] = copy.deepcopy(dict(style))
            changed = True
        if not changed:
            if payload.get("target") is not True:
                self._display_style_observed[page_id] = copy.deepcopy(dict(style))
            return False
        state["revision"] = int(state.get("revision", 0)) + 1
        if payload.get("target") is not True:
            self._display_style_observed[page_id] = copy.deepcopy(dict(style))
        # 「全部显示」下背景跟随页面 display_style（render_support 的口径）；
        # 显示控件在外部目标模式下只发 target 标记的回显、不写页面样式，
        # 这里统一提交背景时把页面样式同步过去。
        if payload.get("target") is True and state.get("show_all_regions"):
            self._write_display_style_params(page, style, recompute=False)
        self.notify_page_changed(page, state, recompute=True)
        self.sync_views_for_page(page_id)
        self.sync_cards()
        self._publish(
            "builtin.local_enhancement.display_style_committed",
            {"page_id": page_id, "style": copy.deepcopy(dict(style))},
        )
        return True

    # ------------------------------------------------------------------ 延迟锁定结算
    @staticmethod
    def _has_pending_locks(state) -> bool:
        if not isinstance(state, Mapping):
            return False
        if state.get("background_lock_pending"):
            return True
        if state.get("common_lock_pending"):
            return True
        return any(r.get("lock_pending") for r in state.get("regions", []))

    def freeze_pending_locks(self, page, *, context=None, state=None, recompute: bool = True) -> bool:
        if page is None:
            return False
        context = context or self.context_for(page)
        if context is None:
            return False
        # 写回原始（未投影）状态，保留继承下来的区域几何；只把锁定结算成新结果单位。
        raw = self.params_for(page).get(STATE_KEY)
        raw_state = copy.deepcopy(dict(raw)) if isinstance(raw, Mapping) else None
        if raw_state is None and isinstance(state, Mapping):
            raw_state = copy.deepcopy(dict(state))
        if raw_state is None or not self._has_pending_locks(raw_state):
            return False
        adapted = copy.deepcopy(raw_state)
        try:
            adapt_regions(context, adapted)
        except Exception:
            adapted = copy.deepcopy(raw_state)
        fields = resolve_display_fields(context, adapted, background_range=None)
        if not fields:
            return False
        changed = False
        for record in fields.get("regions", []):
            if record.get("status") != "ready":
                continue
            region = region_by_id(raw_state, record.get("region_id"))
            if region is None:
                continue
            data_range = record.get("data_range")
            if data_range is None or float(data_range[1]) <= float(data_range[0]):
                continue
            if not raw_state.get("common") and region.pop("lock_pending", False):
                region["locked_range"] = (float(data_range[0]), float(data_range[1]))
                changed = True
            if raw_state.get("common") and raw_state.pop("common_lock_pending", False):
                raw_state["common_locked_range"] = (float(data_range[0]), float(data_range[1]))
                changed = True
        if raw_state.pop("background_lock_pending", False):
            bg = fields.get("background_range")
            if bg is not None and len(bg) == 2 and float(bg[1]) > float(bg[0]):
                raw_state["background_locked_range"] = (float(bg[0]), float(bg[1]))
            changed = True
        if changed:
            raw_state["revision"] = int(raw_state.get("revision", 0)) + 1
            self._write_state(self._fresh_page(page), raw_state, recompute=bool(recompute))
        return changed

    def _freeze_pending_for_page(self, page_id: str) -> None:
        if self._workspace is None or not page_id:
            return
        try:
            page = self._workspace.get_page(str(page_id))
        except Exception:
            page = None
        if page is not None:
            try:
                self.freeze_pending_locks(page, recompute=False)
            except Exception:
                pass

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

    def _on_canvas_tool_changed(self, payload=None) -> None:
        if self._closed or self._activating_tool or not isinstance(payload, Mapping):
            return
        vid = str(payload.get("view_id") or "")
        tool_id = str(payload.get("tool_id") or "")
        active = bool(payload.get("active"))
        if not vid or tool_id == TOOL_ID:
            return
        if active:
            if self._popup_view_id is None or self._popup_view_id == vid:
                self.hide_popup()
            self._clear_layer(vid)
            return
        # 另一个工具（如裁剪/框选）退出：若视图空闲且当前页仍有选中或全部显示的增强区域，恢复交互盒。
        if self._active_canvas_tool(vid) is not None:
            return
        page = self.page_for_view(vid)
        if page is None:
            return
        context = self.context_for(page, view_id=vid)
        state = self.state_for(page, context, create=False) if context is not None else None
        if self._page_wants_edit_tool(context, state):
            self._activate_edit_tool_for_view(vid)
        self.sync_view(vid)

    def _on_workspace_focus(self, payload=None) -> None:
        self.hide_popup()
        page = self.active_page()
        if page is not None:
            self._remember_display_style_baseline(page)
            self._freeze_pending_for_page(str(getattr(page, "page_id", "") or ""))
            vid = self._view_id_for_page(page)
            if vid and not self._other_tool_active(vid):
                context = self.context_for(page, view_id=vid)
                state = self.state_for(page, context, create=False) if context is not None else None
                if self._page_wants_edit_tool(context, state):
                    self._activate_edit_tool_for_view(vid)
        self.sync_cards()
        self.sync_all_views()
        if page is not None:
            self._publish_display_style_sync(page)

    def _on_workspace_page_created(self, payload=None) -> None:
        try:
            self._maybe_inherit_enhancement(payload)
        except Exception:
            self._logger.exception("处理新页创建事件失败")
        if isinstance(payload, Mapping):
            page_id = str(payload.get("page_id") or "")
            if page_id and self._workspace is not None:
                try:
                    created = self._workspace.get_page(page_id)
                except Exception:
                    created = None
                if created is not None:
                    self._remember_display_style_baseline(created)
        self.sync_cards()

    def _on_workspace_page_updated(self, payload=None) -> None:
        page_id = ""
        if isinstance(payload, dict):
            page_id = str(payload.get("page_id") or "")
        if page_id:
            self._contexts.pop(page_id, None)
            self._context_keys.pop(page_id, None)
            self._freeze_pending_for_page(page_id)
            self.sync_views_for_page(page_id)
            if self._popup is not None:
                try:
                    if self._popup.isVisible():
                        self._sync_popup()
                except RuntimeError:
                    self._popup = None
        self.sync_cards()

    def _on_workspace_page_deleted(self, payload=None) -> None:
        page_id = ""
        if isinstance(payload, dict):
            page_id = str(payload.get("page_id") or "")
        if page_id:
            self.hide_popup()
            self.stats.invalidate(page_id)
            self._contexts.pop(page_id, None)
            self._context_keys.pop(page_id, None)
            self._fallback_params.pop(page_id, None)
            self._fallback_states.pop(page_id, None)
            self._display_style_observed.pop(page_id, None)
            self._publish("builtin.local_enhancement.page_released", {"page_id": page_id})
        self.sync_cards()

    def _on_workspace_view_closed(self, payload=None) -> None:
        view_id = ""
        if isinstance(payload, dict):
            view_id = str(payload.get("view_id") or "")
        if view_id:
            if self._popup_view_id == view_id:
                self.hide_popup()
                self._popup_view_id = None
            self._layers.pop(view_id, None)
            self._tool_views.discard(view_id)
        self.sync_cards()

    def _on_theme_changed(self, payload=None) -> None:
        self.sync_all_views()

    def deactivate(self) -> None:
        if self._closed:
            return
        self._closed = True
        popup = self._popup
        self._popup = None
        self._popup_view_id = None
        if popup is not None:
            try:
                popup.dispose()
            except Exception:
                pass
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
        self._color_band_clipboard = None
        self._context_menu = None
        self._context_menu_target_cache = None
        self._context_menu_target_cached = False
        for card in list(self._cards):
            try:
                if hasattr(card, "detach_runtime"):
                    card.detach_runtime()
            except Exception:
                pass
        self._cards.clear()
        self._tool = None
