# -*- coding: utf-8 -*-
"""``builtin.display_controls`` 插件入口：主页页型 + 六个显示控制锚点贡献。"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from bandscope.builtin.display_controls.home_page import HomePageProvider
from bandscope.builtin.display_controls.interval_binder import IntervalBinder
from bandscope.builtin.display_controls.state import DisplayControlsService
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_WORKSPACE,
    EVENT_DATA_SOURCE_LOADED,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EVENT_WORKSPACE_SOURCE_CHANGED,
    EVENT_WORKSPACE_VIEW_CLOSED,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import SlotContribution, VisibilityPredicate

PLUGIN_ID = "builtin.display_controls"
PLUGIN_VERSION = "2.0.0"
STATE_SERVICE_ID = "builtin.display_controls.state"
CANVAS_VIEW_RENDERED_TOPIC = "builtin.canvas.view_rendered"
CANVAS_CAMERA_CHANGED_TOPIC = "builtin.canvas.camera_changed"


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


def create_reset_button(parent, ctx):
    from bandscope.builtin.display_controls.widgets import ToolbarResetButton

    return ToolbarResetButton(parent, ctx=ctx, service=_resolve_state(ctx))


def create_flip_button(parent, ctx):
    from bandscope.builtin.display_controls.widgets import ToolbarFlipButton

    return ToolbarFlipButton(parent, ctx=ctx, service=_resolve_state(ctx))


def create_focus_button(parent, ctx):
    from bandscope.builtin.display_controls.widgets import ToolbarFocusButton

    return ToolbarFocusButton(parent, ctx=ctx, service=_resolve_state(ctx))


def _has_page_view(context) -> bool:
    """1.x 字面条件：只要有页面视图（2D/3D/1D/自定义）就显示工具按钮。"""

    kind = str(getattr(context, "view_kind", "") or "")
    return bool(kind) and kind != "empty"


def _axis_interval_visible(context: Any) -> bool:
    """路径切片页没有轴积分区间，不显示轴区间滑条（1.x 只留路径分段栏与时间滑条）。"""
    params = getattr(context, "page_params", None)
    if isinstance(params, Mapping) and ("path_nodes" in params or "path_segments" in params):
        return False
    return True


def build_slot_contributions():
    """返回显示控制插件的稳定槽位贡献列表（工厂均为模块级函数）。"""

    return (
        SlotContribution(
            item_id="anchor:card.camera",
            slot_id="sidebar.right.cards",
            order=10.0,
            when=VisibilityPredicate(view_kinds=("3d",)),
            widget_factory=create_camera_card,
        ),
        SlotContribution(
            item_id="anchor:card.levels",
            slot_id="sidebar.right.cards",
            order=30.0,
            when=VisibilityPredicate(view_kinds=("2d", "3d")),
            widget_factory=create_levels_card,
        ),
        SlotContribution(
            item_id="anchor:card.opacity",
            slot_id="sidebar.right.cards",
            order=40.0,
            when=VisibilityPredicate(view_kinds=("3d",)),
            widget_factory=create_opacity_card,
        ),
        SlotContribution(
            item_id="anchor:bottom.axis_interval",
            slot_id="canvas.bottom_bar",
            order=100.0,
            when=VisibilityPredicate(view_kinds=("2d",), predicate=_axis_interval_visible),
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
            item_id="anchor:tool.reset",
            slot_id="canvas.floating_toolbar",
            order=10.0,
            when=VisibilityPredicate(predicate=_has_page_view),
            enabled_when=VisibilityPredicate(view_kinds=("3d",)),
            widget_factory=create_reset_button,
        ),
        SlotContribution(
            item_id="anchor:tool.flip",
            slot_id="canvas.floating_toolbar",
            order=10.0,
            when=VisibilityPredicate(predicate=_has_page_view),
            widget_factory=create_flip_button,
        ),
        SlotContribution(
            item_id="anchor:tool.rotation",
            slot_id="canvas.floating_toolbar",
            order=30.0,
            when=VisibilityPredicate(predicate=_has_page_view),
            widget_factory=create_rotation_dial,
        ),
        SlotContribution(
            item_id="anchor:tool.focus",
            slot_id="canvas.floating_toolbar",
            order=10.0,
            when=VisibilityPredicate(min_view_count=2, predicate=_has_page_view),
            widget_factory=create_focus_button,
        ),
    )


class DisplayControlsPlugin(BandScopePlugin):
    """随附显示控制插件：注册 ``builtin:home`` 与六个标准锚点卡片/工具。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._state: Optional[DisplayControlsService] = None
        self._binder: Optional[IntervalBinder] = None
        self._pending_auto_open: Dict[str, Dict[str, Any]] = {}
        self._preview_scheduler: Any = None
        self._histogram_runner: Any = None

    @property
    def state(self) -> Optional[DisplayControlsService]:
        return self._state

    def activate(self, ctx: PluginContext) -> None:
        state = DisplayControlsService(ctx, plugin_id=ctx.plugin_id)
        self._state = state
        self._ctx = ctx
        state.set_preview_scheduler(self._schedule_preview_refresh)
        ctx.register_service(STATE_SERVICE_ID, state, version="2.0")
        ctx.contribute(EXT_PAGE_TYPES, HomePageProvider())
        for contribution in build_slot_contributions():
            ctx.contribute(EXT_UI_SLOTS, contribution)
        ctx.subscribe(EVENT_DATA_SOURCE_LOADED, self._on_data_source_loaded)
        ctx.subscribe(EVENT_WORKSPACE_SOURCE_CHANGED, self._on_workspace_source_changed)
        ctx.subscribe(EVENT_WORKSPACE_FOCUS_CHANGED, self._on_focus_changed)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_UPDATED, self._on_page_updated)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_DELETED, self._on_page_deleted)
        ctx.subscribe(EVENT_WORKSPACE_VIEW_CLOSED, self._on_view_closed)
        ctx.subscribe(CANVAS_VIEW_RENDERED_TOPIC, self._on_canvas_view_rendered)
        ctx.subscribe(CANVAS_CAMERA_CHANGED_TOPIC, self._on_canvas_camera_changed)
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

    def _on_data_source_loaded(self, payload: Optional[Mapping[str, Any]] = None) -> None:
        if self._ctx is None or not isinstance(payload, Mapping):
            return
        if not bool(payload.get("auto_open", False)):
            return
        source_id = str(payload.get("source_id") or "").strip()
        if not source_id:
            return
        has_scan = bool(payload.get("has_scan_axis", False))
        if not has_scan:
            dims = payload.get("dims") or ()
            has_scan = len(dims) >= 4
        title = str(payload.get("display_name") or "").strip() or "主页"
        self._pending_auto_open[source_id] = {
            "has_scan_axis": has_scan,
            "title": title,
        }
        self._try_auto_open_home(source_id)

    def _on_workspace_source_changed(self, payload: Optional[Mapping[str, Any]] = None) -> None:
        if not isinstance(payload, Mapping):
            return
        source_id = str(payload.get("source_id") or "").strip()
        if source_id and source_id in self._pending_auto_open:
            self._try_auto_open_home(source_id)

    def _try_auto_open_home(self, source_id: str) -> None:
        if self._ctx is None:
            return
        meta = self._pending_auto_open.get(source_id)
        if meta is None:
            return
        try:
            workspace = self._ctx.get_service(CORE_WORKSPACE, required=False)
        except Exception:
            workspace = None
        if workspace is None:
            return
        try:
            sources = list(workspace.list_sources() or ())
        except Exception:
            sources = []
        if not any(str(getattr(item, "source_id", "") or "") == source_id for item in sources):
            # 工作区尚未完成 register_source：保留待办，等 workspace.source_changed 再触发。
            return
        self._pending_auto_open.pop(source_id, None)
        try:
            existing = list(workspace.list_pages(source_id) or ())
        except Exception:
            existing = []
        if existing:
            return
        params = {"frame_index": 0} if bool(meta.get("has_scan_axis")) else {}
        title = str(meta.get("title") or "").strip() or "主页"
        try:
            workspace.create_page(
                "builtin:home",
                source_id=source_id,
                params=params,
                title=title,
                open_view=True,
                activate=True,
            )
        except Exception:
            logger = getattr(self._ctx, "logger", None)
            if logger is not None:
                logger.exception("自动创建数据源主页失败（source_id=%s）", source_id)

    def _ensure_preview_scheduler(self) -> Any:
        scheduler = self._preview_scheduler
        if scheduler is not None and not getattr(scheduler, "closed", False):
            return scheduler
        try:
            from bandscope.builtin.display_controls.refresh_scheduling import QtPreviewScheduler

            scheduler = QtPreviewScheduler()
        except Exception:
            scheduler = None
        self._preview_scheduler = scheduler
        return scheduler

    def _schedule_preview_refresh(self, delay_ms: int, callback: Any) -> None:
        scheduler = self._ensure_preview_scheduler()
        if scheduler is None or not callable(getattr(scheduler, "schedule", None)):
            callback()
            return
        scheduler.schedule(int(delay_ms), callback)

    def _ensure_histogram_runner(self) -> Any:
        runner = self._histogram_runner
        if runner is not None and not getattr(runner, "closed", False):
            return runner
        state = self._state
        if state is None:
            return None
        try:
            from bandscope.builtin.display_controls.refresh_scheduling import QtHistogramRunner

            runner = QtHistogramRunner(state)
        except Exception:
            runner = None
        self._histogram_runner = runner
        return runner

    def _refresh_histogram_for_view(self, view_id: Optional[str], page_id: Optional[str]) -> None:
        if self._state is None or self._ctx is None or not view_id or not page_id:
            return
        try:
            canvas = self._ctx.get_service(CORE_CANVAS, required=False)
            if canvas is None:
                return
            snapshot = canvas.capture_view_snapshot(str(view_id))
            if snapshot is None:
                return
            job = self._state.plan_histogram_update(str(page_id), snapshot)
            if job is None:
                return
            runner = self._ensure_histogram_runner()
            if runner is None:
                self._state.update_histogram_for_snapshot(str(page_id), snapshot)
                return
            runner.submit(job)
        except Exception:
            pass

    def _on_canvas_view_rendered(self, payload: Optional[Mapping[str, Any]] = None) -> None:
        if not isinstance(payload, Mapping):
            return
        view_id = payload.get("view_id")
        page_id = payload.get("page_id")
        if view_id and page_id:
            self._refresh_histogram_for_view(str(view_id), str(page_id))

    def _on_canvas_camera_changed(self, payload: Optional[Mapping[str, Any]] = None) -> None:
        if self._state is None or not isinstance(payload, Mapping):
            return
        view_id = payload.get("view_id")
        pose = payload.get("pose")
        if view_id and isinstance(pose, Mapping):
            try:
                self._state.sync_camera_pose_from_canvas(str(view_id), pose)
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
        if view_id and page_id and self._state is not None:
            try:
                has_histogram = self._state.histogram(str(page_id)) is not None
            except Exception:
                has_histogram = True
            if not has_histogram:
                self._refresh_histogram_for_view(str(view_id), str(page_id))

    def _on_page_deleted(self, payload: Optional[Mapping[str, Any]] = None) -> None:
        if self._state is None or not isinstance(payload, Mapping):
            return
        page_id = payload.get("page_id")
        if page_id:
            try:
                self._state.forget_page(str(page_id))
            except Exception:
                pass

    def _on_view_closed(self, payload: Optional[Mapping[str, Any]] = None) -> None:
        if self._state is None or not isinstance(payload, Mapping):
            return
        view_id = payload.get("view_id")
        if view_id:
            try:
                self._state.forget_view(str(view_id))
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
        helpers = (self._histogram_runner, self._preview_scheduler)
        self._state = None
        self._ctx = None
        self._binder = None
        self._histogram_runner = None
        self._preview_scheduler = None
        self._pending_auto_open.clear()
        for helper in helpers:
            shutdown = getattr(helper, "shutdown", None)
            if callable(shutdown):
                try:
                    shutdown()
                except Exception:
                    pass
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
    "create_reset_button",
    "create_flip_button",
    "create_focus_button",
]
