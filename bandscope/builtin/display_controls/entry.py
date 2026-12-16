# -*- coding: utf-8 -*-
"""``builtin.display_controls`` 插件入口：主页页型 + 六个显示控制锚点贡献。"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from bandscope.builtin.display_controls.home_page import HomePageProvider
from bandscope.builtin.display_controls.interval_binder import IntervalBinder
from bandscope.builtin.display_controls.state import DisplayControlsService
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_WORKSPACE,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import SlotContribution, VisibilityPredicate

PLUGIN_ID = "builtin.display_controls"
PLUGIN_VERSION = "2.0.0"
STATE_SERVICE_ID = "builtin.display_controls.state"


def _resolve_state(ctx: Any) -> Any:
    if ctx is None:
        return None
    try:
        return ctx.get_service(STATE_SERVICE_ID, required=False)
    except Exception:
        return None


def create_camera_card(parent, ctx):
    from bandscope.builtin.display_controls.widgets import CameraCard

    return CameraCard(parent, service=_resolve_state(ctx))


def create_levels_card(parent, ctx):
    from bandscope.builtin.display_controls.widgets import LevelsCard

    return LevelsCard(parent, service=_resolve_state(ctx))


def create_opacity_card(parent, ctx):
    from bandscope.builtin.display_controls.widgets import OpacityCard

    return OpacityCard(parent, service=_resolve_state(ctx))


def _unregister_bar_safely(state, kind, widget):
    try:
        state.unregister_bar(kind, widget)
    except Exception:
        pass


def _register_bar(state, kind, widget):
    if state is None:
        return widget
    try:
        state.register_bar(kind, widget)
        widget.destroyed.connect(
            lambda *_args, _state=state, _kind=kind, _widget=widget: _unregister_bar_safely(
                _state, _kind, _widget
            )
        )
    except Exception:
        pass
    return widget


def create_axis_interval_bar(parent, ctx):
    from bandscope.builtin.display_controls.widgets import AxisIntervalBarWidget

    state = _resolve_state(ctx)
    widget = AxisIntervalBarWidget(parent, service=state)
    return _register_bar(state, "axis", widget)


def create_timeline_bar(parent, ctx):
    from bandscope.builtin.display_controls.widgets import TimelineBarWidget

    state = _resolve_state(ctx)
    widget = TimelineBarWidget(parent, service=state)
    return _register_bar(state, "time", widget)


def create_rotation_dial(parent, ctx):
    from bandscope.builtin.display_controls.widgets import RotationToolWidget

    state = _resolve_state(ctx)
    view_id = ""
    if state is not None:
        try:
            view_id = state.active_view_id or ""
        except Exception:
            view_id = ""
    return RotationToolWidget(parent, service=state, view_id=view_id)


def build_slot_contributions():
    """返回显示控制插件的稳定槽位贡献列表（工厂均为模块级函数）。"""

    return (
        SlotContribution(
            item_id="anchor:card.camera",
            slot_id="sidebar.right.cards",
            order=100.0,
            when=VisibilityPredicate(view_kinds=("3d",)),
            widget_factory=create_camera_card,
        ),
        SlotContribution(
            item_id="anchor:card.levels",
            slot_id="sidebar.right.cards",
            order=100.0,
            when=VisibilityPredicate(view_kinds=("2d", "3d")),
            widget_factory=create_levels_card,
        ),
        SlotContribution(
            item_id="anchor:card.opacity",
            slot_id="sidebar.right.cards",
            order=100.0,
            when=VisibilityPredicate(view_kinds=("3d",)),
            widget_factory=create_opacity_card,
        ),
        SlotContribution(
            item_id="anchor:bottom.axis_interval",
            slot_id="canvas.bottom_bar",
            order=100.0,
            when=VisibilityPredicate(view_kinds=("2d",)),
            widget_factory=create_axis_interval_bar,
        ),
        SlotContribution(
            item_id="anchor:bottom.timeline",
            slot_id="canvas.bottom_bar",
            order=100.0,
            when=VisibilityPredicate(view_kinds=("2d", "3d")),
            widget_factory=create_timeline_bar,
        ),
        SlotContribution(
            item_id="anchor:tool.rotation",
            slot_id="canvas.floating_toolbar",
            order=100.0,
            when=VisibilityPredicate(view_kinds=("2d", "3d")),
            widget_factory=create_rotation_dial,
        ),
    )


class DisplayControlsPlugin(BandScopePlugin):
    """随附显示控制插件：注册 ``builtin:home`` 与六个标准锚点卡片/工具。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._state: Optional[DisplayControlsService] = None
        self._binder: Optional[IntervalBinder] = None

    @property
    def state(self) -> Optional[DisplayControlsService]:
        return self._state

    def activate(self, ctx: PluginContext) -> None:
        state = DisplayControlsService(ctx, plugin_id=ctx.plugin_id)
        self._state = state
        self._ctx = ctx
        ctx.register_service(STATE_SERVICE_ID, state, version="2.0")
        ctx.contribute(EXT_PAGE_TYPES, HomePageProvider())
        for contribution in build_slot_contributions():
            ctx.contribute(EXT_UI_SLOTS, contribution)
        ctx.subscribe(EVENT_WORKSPACE_FOCUS_CHANGED, self._on_focus_changed)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_UPDATED, self._on_page_updated)
        binder = IntervalBinder(ctx, state)
        self._binder = binder
        ctx.subscribe(EVENT_WORKSPACE_FOCUS_CHANGED, binder._on_focus_changed)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_UPDATED, binder._on_page_updated)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_DELETED, binder._on_page_deleted)
        self._seed_focus(ctx, state)
        state.attach_interval_binder(binder)

    def _seed_focus(self, ctx: PluginContext, state: DisplayControlsService) -> None:
        workspace = None
        try:
            workspace = ctx.get_service(CORE_WORKSPACE, required=False)
        except Exception:
            workspace = None
        if workspace is None:
            return
        view_id = None
        page_id = None
        try:
            view = workspace.active_view()
            if view is not None:
                view_id = getattr(view, "view_id", None)
            page = workspace.active_page()
            if page is not None:
                page_id = getattr(page, "page_id", None)
        except Exception:
            return
        if view_id is not None or page_id is not None:
            try:
                state.set_active(view_id, page_id)
                if page_id is not None:
                    page = workspace.get_page(str(page_id))
                    provenance = getattr(page, "provenance", None)
                    params = provenance.get("params") if isinstance(provenance, Mapping) else None
                    if isinstance(params, Mapping):
                        state.load_page_state(page_id, params, view_id=view_id)
            except Exception:
                pass

    def _on_focus_changed(self, payload: Optional[Mapping[str, Any]] = None) -> None:
        if self._state is None:
            return
        body = payload if isinstance(payload, Mapping) else {}
        view_id = body.get("view_id")
        page_id = body.get("page_id")
        try:
            self._state.set_active(view_id, page_id)
        except Exception:
            pass
        if page_id and self._ctx is not None:
            try:
                workspace = self._ctx.get_service(CORE_WORKSPACE, required=False)
                page = workspace.get_page(str(page_id)) if workspace is not None else None
                provenance = getattr(page, "provenance", None)
                params = provenance.get("params") if isinstance(provenance, Mapping) else None
                if isinstance(params, Mapping):
                    self._state.load_page_state(page_id, params, view_id=view_id)
            except Exception:
                pass

    def _on_page_updated(self, payload: Optional[Mapping[str, Any]] = None) -> None:
        state = self._state
        if state is None:
            return
        try:
            if state.in_param_write:
                return
        except Exception:
            return
        body = payload if isinstance(payload, Mapping) else {}
        page_id = body.get("page_id")
        if not page_id:
            return
        params = body.get("params")
        if not isinstance(params, Mapping):
            try:
                workspace = (
                    self._ctx.get_service(CORE_WORKSPACE, required=False)
                    if self._ctx is not None
                    else None
                )
                page = workspace.get_page(str(page_id)) if workspace is not None else None
                provenance = getattr(page, "provenance", None)
                params = provenance.get("params") if isinstance(provenance, Mapping) else None
            except Exception:
                params = None
        if not isinstance(params, Mapping):
            return
        try:
            state.refresh_page_state(str(page_id), params)
        except Exception:
            pass

    def deactivate(self) -> None:
        state = self._state
        binder = self._binder
        self._state = None
        self._ctx = None
        self._binder = None
        if binder is not None:
            try:
                binder.dispose()
            except Exception:
                pass
        if state is not None:
            try:
                state.close()
            except Exception:
                pass

    def export_state(self) -> Optional[Dict[str, Any]]:
        return {"schema_version": 1}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        return None


__all__ = [
    "DisplayControlsPlugin",
    "PLUGIN_ID",
    "STATE_SERVICE_ID",
    "build_slot_contributions",
    "create_camera_card",
    "create_levels_card",
    "create_opacity_card",
    "create_axis_interval_bar",
    "create_timeline_bar",
    "create_rotation_dial",
]
