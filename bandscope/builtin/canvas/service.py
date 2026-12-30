# -*- coding: utf-8 -*-
"""`builtin.canvas` 的核心服务实现（`ICanvasService` · `core.canvas`）。

状态归属：
- 活动视图表 `_views`、每视图渲染面/页控制器、输入路由与叠加层引擎都由本服务持有；
- 服务停用（`shutdown`）或 `detach_view` 时释放页面控件、清空该视图叠加层并强制
  取消活动工具；
- 插件卸载/重载经 `release_owner` / `reload_owner_views` 按 owner 摘除全部叠加层、
  体渲染显示钩子与页面控制器，`owner_scope` 与可选 `owner_plugin_id` 参数用于归属。
"""
from __future__ import annotations

import copy
import logging
import time
import weakref
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QWidget

from bandscope.kernel.caller import current_caller_plugin_id

from bandscope.builtin.canvas.axis_title_controller import (
    RESTORE_DEFAULT_TEXT,
    AxisTitleState,
    ThreeAxisTitlesDialog,
    axis_title_key,
    volume_axis_defaults,
)
from bandscope.builtin.canvas.context_menu import ordered_menu_contributions
from bandscope.builtin.canvas.geometry3d import sample_display_profile
from bandscope.builtin.canvas.topics import (
    CANVAS_CAMERA_CHANGED_TOPIC,
    CANVAS_CONTEXT_MENU_CLOSED_TOPIC,
    CANVAS_CONTEXT_MENU_TOPIC,
    CANVAS_CURVE_ZOOM_CHANGED_TOPIC,
    CANVAS_FOCUSED_VIEW_CHANGED_TOPIC,
    CANVAS_SHOW_AXES_CHANGED_TOPIC,
    CANVAS_VIEW_RENDERED_TOPIC,
)
from bandscope.builtin.canvas.overlays import OverlayEngine
from bandscope.builtin.canvas.quality_settings import (
    SHOW_3D_AXES_SETTING_KEY,
    initial_quality_from_store,
    initial_show_axes_from_store,
)
from bandscope.builtin.canvas.router import InputRouter
from bandscope.builtin.canvas.surfaces import (
    BuiltinSurface2D,
    BuiltinSurface3D,
    CanvasViewController,
    ViewFrameHost,
    ensure_qt_application,
)
from bandscope.builtin.canvas.volume_events import VolumeEventPublisher
from bandscope.contracts.canvas import (
    CanvasTool,
    EventAction,
    OverlayLayerHandle,
    PointerEvent2D,
    PointerEvent3D,
    RayProfile3D,
    RaySegment3D,
)
from bandscope.contracts.data import DataKind, DataSnapshot
from bandscope.contracts.errors import ContractError, CoreServiceFatalError, ErrorCode, TaskCancelledError
from bandscope.contracts.plugin import Disposable
from bandscope.contracts.services import (
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_CANVAS_TOOL_CHANGED,
    EXT_CANVAS_TOOLS,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
    EXT_VOLUME_DISPLAY_HOOKS,
)
from bandscope.contracts.services import EVENT_SHELL_THEME_CHANGED  # noqa: F401
from bandscope.core.data_scope import page_input_scope
from bandscope.core.display_style import resolved_render_quality
from bandscope.core.drawing_ratio import world_spacing
from bandscope.core.slice_locator_scene import SliceLocatorScene
from bandscope.rendering.drawing_geometry import drawing_lengths, map_aspect
from bandscope.rendering.refresh_pipeline import (
    ComputeResult,
    RefreshCause,
    RefreshCoordinator,
    RefreshRequest,
    RenderQuality,
)
from bandscope.ui.surface_style import SURFACE_CORNER_RADIUS

_LOGGER = logging.getLogger("bandscope.canvas.service")

# 事件主题常量定义在 `bandscope.builtin.canvas.topics`，这里重导出保持既有导入路径。
THREE_D_AXIS_KEYS = ("X", "Y", "E")

_OWNER_CONTEXT: ContextVar[Optional[str]] = ContextVar("bandscope_canvas_owner", default=None)


def _page_declares_3d_view(page: Any) -> bool:
    """页面参数是否显式声明三维显示来源。

    仅作为可选提供者成员 ``surface_kind_for(page)`` 的兼容回退：页面参数记录
    ``source_view == "3d"`` 或冻结快照 ``view == "3d"`` 时，静态 ``"2d"``
    页型也应按 3D 渲染面挂载。
    """
    provenance = getattr(page, "provenance", None)
    params = provenance.get("params") if isinstance(provenance, Mapping) else None
    if not isinstance(params, Mapping):
        return False
    source_view = params.get("source_view")
    if isinstance(source_view, str) and source_view.strip().lower() == "3d":
        return True
    frozen = params.get("derivative_snapshot")
    if isinstance(frozen, Mapping):
        frozen_view = frozen.get("view")
        if isinstance(frozen_view, str) and frozen_view.strip().lower() == "3d":
            return True
    return False


class _OwnerScope:
    """临时把当前上下文的叠加层归属设为指定插件 ID。"""

    def __init__(self, owner_plugin_id: str) -> None:
        self.owner_plugin_id = str(owner_plugin_id)
        self._token = None

    def __enter__(self) -> "_OwnerScope":
        self._token = _OWNER_CONTEXT.set(self.owner_plugin_id)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._token is not None:
            _OWNER_CONTEXT.reset(self._token)
            self._token = None


class _SimpleCancelToken:
    """`compute_render_model` 同步调用使用的协作式取消令牌。"""

    def __init__(self) -> None:
        self._cancelled = False

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def cancel(self) -> None:
        self._cancelled = True

    def raise_if_cancelled(self) -> None:
        if self._cancelled:
            raise TaskCancelledError("渲染模型计算已取消")


@dataclass
class _AttachedView:
    view_id: str
    page: Any
    provider: Any
    controller: CanvasViewController
    host: ViewFrameHost
    surface: Any
    router: InputRouter
    parent_widget: Any
    focused: bool = False
    last_event: Any = None
    render_error: Optional[BaseException] = None
    refresh_coordinator: Any = None
    last_style_render_ms: float = 0.0
    style_preview_stream: Optional[Tuple[str, int]] = None
    event_refresh_page_token: Optional[int] = None
    event_refresh_epoch: int = 0
    inherit_camera_consumed: bool = False
    surface_kind: str = ""
    tool_cursor_applied: bool = False
    tool_cursor_saved: Any = None
    curve_zoom_revision: int = 0


@dataclass
class _RefreshContext:
    """一次画布刷新请求的上下文（视图代数 / 目标页源 / 质量 / 显示专用）。"""

    view_id: str
    attached: Any
    surface: Any
    page_id: str
    source_id: Optional[str]
    token: int
    quality: str
    cause: str
    display_only: bool
    request: Any = None
    mark_event: bool = False
    prepared_model: Any = None


class _CanvasDataCaptureProxy:
    """包装 `core.data`：全量刷新时记录抓取结果，显示刷新时回放缓存快照。

    显示专用 / 预览路径用它回放最近一次 `DataSnapshot`，保证绝不调用真实
    `data.capture_view_data`（G3-030）；其他数据服务方法透明委托。
    """

    def __init__(self, real: Any, *, on_capture: Any = None, replay: Any = None, replay_enabled: bool = False) -> None:
        self._real = real
        self._on_capture = on_capture
        self._replay = replay
        self._replay_enabled = bool(replay_enabled)
        self._captured: List[Any] = []
        self.by_request = {}

    def capture_view_data(self, view_id=None, page_id=None, *, scope="displayed_current", include_source_transforms=True):
        key = (view_id, page_id, scope, include_source_transforms)
        if self._replay_enabled:
            if key in self.by_request:
                return self.by_request[key]
            if self._replay is None:
                raise RuntimeError("display-only refresh has no cached snapshot")
            return self._replay
        original = self._real.capture_view_data(
            view_id=view_id,
            page_id=page_id,
            scope=scope,
            include_source_transforms=include_source_transforms,
        )
        self.by_request[key] = original
        self._captured.append(original)
        callback = self._on_capture
        if callable(callback):
            try:
                callback(original, page_id, scope)
            except Exception:
                pass
        return original

    @property
    def captured(self) -> Tuple[Any, ...]:
        return tuple(self._captured)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class CanvasService:
    """`builtin.canvas` 提供的 `core.canvas` 服务。"""

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx
        self._logger = getattr(ctx, "logger", None) or _LOGGER
        self._views: Dict[str, _AttachedView] = {}
        self._overlays = OverlayEngine(on_changed=self._on_overlays_changed)
        self._closed = False
        self._volume_event_point_limits: Dict[str, int] = {}
        self._volume_events = VolumeEventPublisher(self)
        self._axis_title_state = AxisTitleState()
        self._theme_name = "light"
        self._suppressed_hooks: list = []
        self._quality_config: Any = initial_quality_from_store(self._read_settings_store())
        self._show_3d_axes: bool = initial_show_axes_from_store(self._read_settings_store())
        #: 每个 3D 视图自己的坐标轴显示状态（同一视图内换页保留，视图关闭即丢弃）。
        self._view_axes_state: Dict[str, bool] = {}
        self._context_menu_view_id: Optional[str] = None
        self._context_menu_payload: Optional[Dict[str, Any]] = None
        self._context_menu_hit: Optional[Dict[str, Any]] = None
        self._persisting_camera: bool = False
        # ---- 第 2 阶段刷新协调与插桩（G3-029 / G3-030 / G3-031）--------
        self._view_request_tokens: Dict[str, int] = {}
        self._view_request_token_seq: int = 0
        self._pending_previews: Dict[str, Tuple[RefreshRequest, _RefreshContext]] = {}
        self._refresh_contexts: Dict[Tuple[str, int], _RefreshContext] = {}
        self._view_display_cache: Dict[str, Dict[str, Any]] = {}
        self._refresh_counts: Dict[str, int] = {
            "renders": 0,
            "preview_renders": 0,
            "exact_renders": 0,
            "display_only_renders": 0,
            "captures": 0,
            "snapshot_replays": 0,
            "coalesced_previews": 0,
            "deduplicated": 0,
            "dropped_stale": 0,
            "dropped_closed": 0,
            "dropped_no_cache": 0,
            "dropped_superseded": 0,
        }
        self._in_sync_refresh: bool = False
        self._deferred_fatal_refresh_error: Optional[Tuple[str, BaseException]] = None
        try:
            shell = ctx.get_service(CORE_SHELL, required=False)
            if shell is not None:
                name = getattr(shell, "current_theme", lambda: None)()
                if isinstance(name, str) and name:
                    self._theme_name = name
        except Exception:
            pass

    # ---- 健康与主题 ---------------------------------------------------
    def health_check(self) -> bool:
        if self._closed or self._ctx is None:
            return False
        for attached in self._views.values():
            if attached.controller is None or attached.router is None:
                return False
        return True

    def current_theme(self) -> str:
        return self._theme_name

    @property
    def axis_title_state(self) -> AxisTitleState:
        """会话内所有视图共享的轴标题覆盖状态（按 page_id / 视图 / 轴组合隔离）。"""
        return self._axis_title_state

    def forget_axis_titles(self, page_id: str) -> None:
        """关页时丢掉该页的轴标题设置。"""
        self._axis_title_state.forget_page(page_id)

    # ---- 复现视图状态（builtin.canvas.state 扩展服务） -------------------
    def export_axis_title_state(
        self, page_ids: Optional[Sequence[str]] = None
    ) -> List[Dict[str, Any]]:
        """导出轴标题覆盖记录（可按页过滤），供配方冻结与迁移。"""
        ids = None if page_ids is None else {str(item) for item in page_ids}
        try:
            return [copy.deepcopy(record) for record in self._axis_title_state.export_records(ids)]
        except Exception:
            return []

    def restore_axis_title_state(
        self,
        records: Sequence[Mapping[str, Any]],
        *,
        page_ids: Optional[Sequence[str]] = None,
        replace: bool = False,
    ) -> bool:
        """恢复轴标题覆盖记录；默认合并，不清除既有工作区其它页面的设置。"""
        items: List[Dict[str, Any]] = []
        for record in records or ():
            if not isinstance(record, Mapping):
                continue
            page_id = str(record.get("page_id") or "")
            if not page_id:
                continue
            if page_ids is not None and not replace and page_id not in {str(item) for item in page_ids}:
                continue
            try:
                axes = tuple(str(axis) for axis in (record.get("axes") or ()))
                key = axis_title_key(page_id, str(record.get("view") or ""), axes)
            except Exception:
                continue
            if replace:
                items.append(copy.deepcopy(dict(record)))
                continue
            for axis, text in (record.get("texts") or {}).items():
                try:
                    self._axis_title_state.set_text(key, str(axis), text)
                except Exception:
                    pass
            for axis, position in (record.get("positions") or {}).items():
                try:
                    self._axis_title_state.set_position(key, str(axis), position)
                except Exception:
                    try:
                        self._axis_title_state.reset_position(key, str(axis))
                    except Exception:
                        pass
        if replace:
            try:
                self._axis_title_state.restore_records(items)
            except Exception:
                return False
        try:
            for attached in list(self._views.values()):
                page_id = str(getattr(getattr(attached, "page", None), "page_id", "") or "")
                if page_ids is not None and page_id not in {str(item) for item in page_ids}:
                    continue
                surface = getattr(attached, "surface", None)
                refresh = getattr(surface, "refresh_axis_titles", None)
                if callable(refresh):
                    try:
                        refresh()
                    except Exception:
                        pass
        except Exception:
            pass
        return True

    def export_view_state(self, view_id: str) -> Optional[Dict[str, Any]]:
        """导出视图控制器状态（渲染面 + 页控制器），供复现冻结。"""
        attached = self._attached(view_id)
        if attached is None or attached.controller is None:
            return None
        exporter = getattr(attached.controller, "export_view_state", None)
        if not callable(exporter):
            return None
        try:
            state = exporter()
        except Exception:
            return None
        if not isinstance(state, Mapping):
            return None
        try:
            return copy.deepcopy(dict(state))
        except Exception:
            return None

    def restore_view_state(self, view_id: str, state: Mapping[str, Any]) -> bool:
        """恢复视图控制器状态（用于配方重开/迁移）；失败返回 False。"""
        attached = self._attached(view_id)
        if attached is None or attached.controller is None or not isinstance(state, Mapping):
            return False
        restorer = getattr(attached.controller, "restore_view_state", None)
        if not callable(restorer):
            return False
        try:
            restorer(copy.deepcopy(dict(state)))
        except Exception:
            return False
        return True

    def export_view_limits(self, view_id: str) -> Optional[Dict[str, List[float]]]:
        """导出 2D 视图当前坐标轴范围（xlim / ylim）。"""
        attached = self._attached(view_id)
        surface = getattr(attached, "surface", None) if attached is not None else None
        ax = getattr(surface, "ax", None)
        if ax is None:
            return None
        try:
            return {
                "xlim": [float(value) for value in ax.get_xlim()],
                "ylim": [float(value) for value in ax.get_ylim()],
            }
        except Exception:
            return None

    def restore_view_limits(self, view_id: str, limits: Mapping[str, Any]) -> bool:
        """恢复 2D 视图坐标轴范围；接口不适用或参数非法时返回 False。"""
        attached = self._attached(view_id)
        surface = getattr(attached, "surface", None) if attached is not None else None
        ax = getattr(surface, "ax", None)
        if ax is None or not isinstance(limits, Mapping):
            return False
        try:
            xlim = [float(value) for value in (limits.get("xlim") or ())]
            ylim = [float(value) for value in (limits.get("ylim") or ())]
            if attached.surface_kind == "1d":
                if len(xlim) not in (0, 2) or len(ylim) not in (0, 2) or not (xlim or ylim):
                    return False
                return surface.restore_curve_limits(xlim or ax.get_xlim(), ylim or ax.get_ylim())
            if len(xlim) == 2:
                ax.set_xlim(xlim[0], xlim[1])
            if len(ylim) == 2:
                ax.set_ylim(ylim[0], ylim[1])
            canvas = getattr(surface, "canvas", None)
            draw_idle = getattr(canvas, "draw_idle", None)
            if callable(draw_idle):
                draw_idle()
            return True
        except Exception:
            return False

    # ---- 3D 渲染质量 ---------------------------------------------------
    def _read_settings_store(self) -> Any:
        ctx = getattr(self, "_ctx", None)
        if ctx is None:
            return None
        try:
            return ctx.settings_store()
        except Exception:
            return None

    def render_quality_config(self) -> Optional[Dict[str, Any]]:
        """当前 3D 渲染质量配置；None 表示缺省（沿用缺省旧版行为）。"""
        config = self._quality_config
        return dict(config) if isinstance(config, Mapping) else None

    def _write_setting(self, key: str, value: Any) -> None:
        store = self._read_settings_store()
        if store is None:
            return
        setter = getattr(store, "set", None)
        if not callable(setter):
            return
        try:
            setter(str(key), value)
        except Exception:
            self._logger.debug("写入画布设置 %s 失败", key, exc_info=True)

    def show_3d_axes(self) -> bool:
        """新建 3D 视图的默认坐标轴显示开关（全局设置，默认开启）。"""
        return bool(self._show_3d_axes)

    def set_show_3d_axes(self, show: Any) -> bool:
        """更新全局默认开关并持久化；只作为之后新挂载 3D 视图的初始值。

        已打开的视图各自持有状态（``set_view_axes``），不再被全局开关连带改写。
        """
        value = bool(show)
        changed = value != bool(self._show_3d_axes)
        self._show_3d_axes = value
        self._write_setting(SHOW_3D_AXES_SETTING_KEY, value)
        if changed:
            self._publish_topic(CANVAS_SHOW_AXES_CHANGED_TOPIC, {"show": value})
        return value

    # ---- 插件内部：按视图的 3D 坐标轴显示（仅本插件贡献的控件使用） ----
    def focused_view_id(self) -> Optional[str]:
        """当前聚焦的视图 ID；没有聚焦视图时返回 None。"""
        for attached in self._views.values():
            if bool(getattr(attached, "focused", False)):
                return str(attached.view_id)
        return None

    def show_view_axes(self, view_id: Any) -> bool:
        """指定视图当前的坐标轴显示状态；非 3D 视图或未知视图回落到全局默认值。"""
        attached = self._attached(view_id)
        surface = getattr(attached, "surface", None) if attached is not None else None
        if surface is not None:
            try:
                # 渲染面既可能用属性（BuiltinSurface3D.show_axes）也可能用方法暴露状态。
                current = getattr(surface, "show_axes", None)
            except Exception:
                current = None
            if callable(current):
                try:
                    return bool(current())
                except Exception:
                    self._logger.debug(
                        "读取视图坐标轴状态失败（view_id=%s）", view_id, exc_info=True
                    )
            elif current is not None:
                return bool(current)
        return bool(self._show_3d_axes)

    def set_view_axes(self, view_id: Any, show: Any) -> bool:
        """只切换指定视图的 3D 坐标轴显示；不改动其它视图与全局默认值。

        返回 True 表示该视图有 3D 渲染面且开关已应用；否则返回 False。
        """
        attached = self._attached(view_id)
        surface = getattr(attached, "surface", None) if attached is not None else None
        setter = getattr(surface, "set_show_axes", None)
        if attached is None or not callable(setter):
            return False
        value = bool(show)
        try:
            setter(value)
        except Exception:
            self._logger.exception("3D 坐标轴开关应用失败（view_id=%s）", attached.view_id)
            return False
        self._view_axes_state[str(attached.view_id)] = value
        self._publish_topic(
            CANVAS_SHOW_AXES_CHANGED_TOPIC,
            {"show": value, "view_id": str(attached.view_id)},
        )
        return True

    # ---- 插件内部：曲线页缩放 / 平移（仅本插件贡献的控件使用） ----
    @staticmethod
    def _curve_zoom_host(attached: Any) -> Any:
        """该视图上具备曲线缩放能力的宿主（内置 1D 渲染面或自定义页伴随控制器）。"""
        if attached is None:
            return None
        controller = getattr(attached, "controller", None)
        for candidate in (
            getattr(attached, "surface", None),
            getattr(controller, "controller", None),
        ):
            if candidate is not None and callable(
                getattr(candidate, "curve_zoom_snapshot", None)
            ):
                return candidate
        return None

    def _install_curve_zoom_listener(self, attached: Any) -> None:
        """把宿主的缩放变化转发成 `builtin.canvas.curve_zoom_changed` 主题。"""
        host = self._curve_zoom_host(attached)
        setter = getattr(host, "set_curve_zoom_listener", None) if host is not None else None
        if not callable(setter):
            return
        view_id = str(attached.view_id)
        view_ref = weakref.ref(attached)
        service_ref = weakref.ref(self)

        def changed(snapshot: Mapping[str, Any]) -> None:
            # 热换后 view_id 可以复用。旧实例迟到的回调不能操作新页或保活旧视图。
            service, view = service_ref(), view_ref()
            if service is None or view is None or service._attached(view_id) is not view:
                return
            service._notify_curve_zoom(view, snapshot)

        try:
            setter(changed)
        except Exception:
            self._logger.debug("曲线缩放监听安装失败（view_id=%s）", view_id, exc_info=True)

    def _notify_curve_zoom(self, attached: _AttachedView, snapshot: Any) -> None:
        attached.curve_zoom_revision += 1
        self._publish_topic(
            CANVAS_CURVE_ZOOM_CHANGED_TOPIC,
            {"view_id": attached.view_id, "snapshot": dict(snapshot) if isinstance(snapshot, Mapping) else {}},
        )

    def curve_zoom_snapshot(self, view_id: Any) -> Optional[Dict[str, Any]]:
        """指定视图的曲线缩放快照；该视图不具备该能力时返回 None。"""
        host = self._curve_zoom_host(self._attached(view_id))
        getter = getattr(host, "curve_zoom_snapshot", None) if host is not None else None
        if not callable(getter):
            return None
        try:
            snapshot = getter()
        except Exception:
            self._logger.debug("读取曲线缩放快照失败（view_id=%s）", view_id, exc_info=True)
            return None
        if not isinstance(snapshot, Mapping):
            return None
        # 仅内部面板消费探测结果。控制器自报的 available 不能替代写入或复位方法。
        available = bool(snapshot.get("available"))
        return {
            **snapshot,
            "can_set_ratio": available and callable(getattr(host, "set_curve_zoom_ratio", None)),
            "can_reset": available and callable(getattr(host, "reset_curve_zoom", None)),
        }

    def _apply_curve_zoom(self, view_id: Any, method: str, *args: Any) -> bool:
        attached = self._attached(view_id)
        host = self._curve_zoom_host(attached)
        action = getattr(host, method, None)
        if not callable(action):
            return False
        snapshot = self.curve_zoom_snapshot(view_id)
        if not snapshot or not snapshot.get("available") or self._attached(view_id) is not attached:
            return False
        revision = attached.curve_zoom_revision
        try:
            accepted = bool(action(*args))
        except Exception:
            self._logger.exception("曲线缩放操作失败（view_id=%s, method=%s）", view_id, method)
            accepted = False
        if self._attached(view_id) is not attached:
            return False
        if revision == attached.curve_zoom_revision:
            # 无通知的控制器也支持写后回读，拒绝时把输入恢复到真实值。
            self._notify_curve_zoom(attached, self.curve_zoom_snapshot(view_id))
        return accepted

    def set_curve_zoom_ratio(self, view_id: Any, ratio_x: Any, ratio_y: Any) -> bool:
        """写入指定视图的横 / 纵轴放大倍率；视图不具备该能力时返回 False。"""
        return self._apply_curve_zoom(view_id, "set_curve_zoom_ratio", ratio_x, ratio_y)

    def reset_curve_zoom(self, view_id: Any) -> bool:
        """指定视图回到放大前的视图；视图不具备该能力时返回 False。"""
        return self._apply_curve_zoom(view_id, "reset_curve_zoom")

    def set_render_quality_config(self, quality_config: Any) -> Optional[Dict[str, Any]]:
        """更新 3D 渲染质量并让现有 3D 视图 / 定位器按新配置重绘。"""
        normalized = (
            None
            if quality_config is None
            else dict(resolved_render_quality(dict(quality_config)))
            if isinstance(quality_config, Mapping)
            else None
        )
        self._quality_config = normalized
        for attached in list(self._views.values()):
            surface = attached.surface
            if surface is None:
                continue
            setter = getattr(surface, "set_quality_config", None)
            if callable(setter):
                try:
                    setter(None if normalized is None else dict(normalized))
                except Exception:
                    self._logger.exception(
                        "3D 渲染质量应用失败（view_id=%s）", attached.view_id
                    )
            if hasattr(surface, "ensure_slice_locator_host"):
                self._sync_slice_locator(attached)
        return self.render_quality_config()

    # ---- 轴标题（2D 控制器 + 3D 会话状态） ------------------------------
    def _three_d_axis_defaults(self, view_id: Any = None, page_id: Any = None) -> Dict[str, str]:
        attached = self._attached(view_id or self._context_menu_view_id)
        if page_id is not None and getattr(getattr(attached, "page", None), "page_id", None) != page_id:
            attached = next((view for view in self._views.values()
                             if getattr(view.page, "page_id", None) == page_id), None)
        getter = getattr(getattr(attached, "surface", None), "volume_axis_titles", None)
        return getter() if callable(getter) else volume_axis_defaults()

    def _data_service(self) -> Any:
        try:
            return self._ctx.get_service(CORE_DATA, required=False)
        except Exception:
            return None

    @staticmethod
    def _axes_role_coords(axes: Sequence[Any]) -> Dict[str, np.ndarray]:
        coords: Dict[str, np.ndarray] = {}
        for axis in axes or ():
            role = str(getattr(axis, "role", "") or "").strip().upper()
            if role not in THREE_D_AXIS_KEYS:
                continue
            try:
                values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
            except (TypeError, ValueError):
                continue
            if values.size:
                coords[role] = values
        if all(role in coords for role in THREE_D_AXIS_KEYS):
            return coords
        return {}

    def _three_d_render_context_for(self, view_id: Any, snapshot: Any) -> Dict[str, Any]:
        """为 3D 渲染面提供 1.x 口径的完整坐标 / 域边界 / 绘制间距。"""
        if snapshot is None:
            return {}
        attached = self._attached(view_id)
        page = None if attached is None else attached.page
        source_id = str(
            getattr(page, "source_id", None)
            or getattr(snapshot, "source_id", "")
            or ""
        )
        metadata = getattr(snapshot, "metadata", None)
        metadata = metadata if isinstance(metadata, Mapping) else {}
        data_service = self._data_service()
        result: Dict[str, Any] = {}

        coords: Dict[str, np.ndarray] = {}
        listed_full_shape: Optional[Tuple[int, int, int]] = None
        if data_service is not None and source_id:
            try:
                listed = tuple(data_service.list_axes(source_id) or ())
            except Exception:
                listed = ()
            coords = self._axes_role_coords(listed)
            if coords:
                result["core_axes"] = listed
                listed_full_shape = tuple(
                    int(coords[role].size) for role in THREE_D_AXIS_KEYS
                )
        if not coords:
            coords = self._axes_role_coords(tuple(getattr(snapshot, "axes", ()) or ()))
        if coords:
            result["core_coords"] = {role: coords[role] for role in THREE_D_AXIS_KEYS}

        full_shape: Optional[Tuple[int, int, int]] = None
        raw_source_shape = metadata.get("source_shape")
        if isinstance(raw_source_shape, (list, tuple, np.ndarray)) and len(raw_source_shape) >= 3:
            try:
                candidate = tuple(int(value) for value in raw_source_shape[:3])
                if len(candidate) == 3 and all(size > 0 for size in candidate):
                    full_shape = candidate
            except (TypeError, ValueError):
                full_shape = None
        if full_shape is None:
            full_shape = listed_full_shape
        if full_shape is not None:
            result["full_shape"] = full_shape
            raw_bounds = metadata.get("crop_bounds")
            if isinstance(raw_bounds, (list, tuple)) and len(raw_bounds) == 6:
                try:
                    result["data_bounds"] = tuple(int(value) for value in raw_bounds)
                except (TypeError, ValueError):
                    pass
            lengths = drawing_lengths(data_service, source_id)
            if lengths is not None:
                result["drawing_lengths"] = lengths
                result["spacing"] = world_spacing(full_shape, lengths)
        return result

    def _page_for_view(self, view_id: Any = None) -> Any:
        target = str(view_id or self._context_menu_view_id or "")
        attached = self._attached(target) if target else None
        return None if attached is None else attached.page

    def _three_d_axis_key(self, view_id: Any = None, page_id: Any = None):
        if page_id is None:
            page = self._page_for_view(view_id)
            page_id = getattr(page, "page_id", None) if page is not None else None
        if page_id is None:
            return None
        return axis_title_key(str(page_id), "3d", THREE_D_AXIS_KEYS)

    def three_d_axis_titles(self, view_id: Any = None, page_id: Any = None) -> Dict[str, str]:
        defaults = self._three_d_axis_defaults(view_id, page_id)
        key = self._three_d_axis_key(view_id, page_id)
        if key is None:
            return defaults
        return self._axis_title_state.resolve(key, defaults)

    def three_d_axis_title_overrides(self, view_id: Any = None, page_id: Any = None) -> Dict[str, str]:
        key = self._three_d_axis_key(view_id, page_id)
        return {} if key is None else self._axis_title_state.texts(key)

    def apply_three_d_axis_title_texts(
        self, titles: Mapping[str, Any], *, view_id: Any = None, page_id: Any = None
    ) -> bool:
        key = self._three_d_axis_key(view_id, page_id)
        if key is None or not isinstance(titles, Mapping):
            return False
        changed = False
        for axis in THREE_D_AXIS_KEYS:
            if axis in titles:
                changed = bool(
                    self._axis_title_state.set_text(key, axis, titles.get(axis, ""))
                ) or changed
        if changed:
            self._refresh_three_d_axis_titles(page_id=page_id, view_id=view_id)
        return changed

    def reset_three_d_axis_title_texts(
        self, *, view_id: Any = None, page_id: Any = None
    ) -> bool:
        key = self._three_d_axis_key(view_id, page_id)
        if key is None:
            return False
        changed = bool(self._axis_title_state.reset_texts(key))
        if changed:
            self._refresh_three_d_axis_titles(page_id=page_id, view_id=view_id)
        return changed

    def _refresh_three_d_axis_titles(
        self, *, page_id: Any = None, view_id: Any = None
    ) -> None:
        target_page = None
        if page_id is not None:
            target_page = str(page_id)
        elif view_id is not None:
            page = self._page_for_view(view_id)
            if page is not None:
                target_page = str(getattr(page, "page_id", "") or "") or None
        for attached in list(self._views.values()):
            surface = attached.surface
            if not isinstance(surface, BuiltinSurface3D):
                continue
            if target_page is not None:
                attached_page_id = str(getattr(attached.page, "page_id", "") or "")
                if attached_page_id != target_page:
                    continue
            refresher = getattr(surface, "refresh_axis_titles", None)
            if not callable(refresher):
                continue
            try:
                refresher()
            except Exception:
                self._logger.exception(
                    "3D 轴标题刷新失败（view_id=%s）", attached.view_id
                )

    def edit_three_d_axis_titles(
        self, *, view_id: Any = None, dialog_cls: Any = None
    ) -> bool:
        """3D 主画布右键入口：一次编辑 X / Y / E 三条轴名。"""
        page = self._page_for_view(view_id)
        page_id = getattr(page, "page_id", None) if page is not None else None
        key = self._three_d_axis_key(page_id=page_id)
        if key is None:
            return False
        defaults = self._three_d_axis_defaults(view_id, page_id)
        current = self._axis_title_state.resolve(key, defaults)
        attached = self._attached(str(view_id or self._context_menu_view_id or ""))
        parent = None
        if attached is not None and attached.surface is not None:
            getter = getattr(attached.surface, "widget", None)
            parent = getter() if callable(getter) else None
        factory = dialog_cls if dialog_cls is not None else ThreeAxisTitlesDialog
        dialog = factory(
            parent,
            axis_names=THREE_D_AXIS_KEYS,
            texts=current,
            defaults=tuple(defaults[axis] for axis in THREE_D_AXIS_KEYS),
        )
        try:
            if dialog.exec_() != factory.Accepted:
                return False
            if dialog.restored_default():
                return self.reset_three_d_axis_title_texts(page_id=page_id)
            return self.apply_three_d_axis_title_texts(
                dialog.title_texts(), page_id=page_id
            )
        finally:
            dialog.deleteLater()

    def _surface_for_view(self, view_id: Any = None) -> Any:
        target = str(view_id or self._context_menu_view_id or "")
        attached = self._attached(target) if target else None
        return None if attached is None else attached.surface

    def edit_2d_axis_title(self, axis: str, view_id: Any = None) -> bool:
        surface = self._surface_for_view(view_id)
        controller = getattr(surface, "axis_title_controller", None)
        if controller is None:
            return False
        return bool(controller.edit(str(axis)))

    def reset_2d_axis_title_texts(self, view_id: Any = None) -> bool:
        surface = self._surface_for_view(view_id)
        controller = getattr(surface, "axis_title_controller", None)
        if controller is None:
            return False
        controller.reset_texts()
        return True

    def reset_2d_axis_title_positions(self, view_id: Any = None) -> bool:
        surface = self._surface_for_view(view_id)
        controller = getattr(surface, "axis_title_controller", None)
        if controller is None:
            return False
        controller.reset_positions()
        return True

    def axis_title_menu_state(self, view_id: Any = None) -> Dict[str, Any]:
        target = str(view_id or self._context_menu_view_id or "")
        attached = self._attached(target) if target else None
        state = {
            "view_kind": "",
            "page_id": "",
            "can_edit": False,
            "has_text_overrides": False,
            "has_position_overrides": False,
            "hit_kind": "",
            "hit_axis": None,
        }
        if attached is None:
            return state
        page_id = str(getattr(attached.page, "page_id", "") or "")
        view_kind = self._context_view_kind(attached)
        state["view_kind"] = view_kind
        state["page_id"] = page_id
        hit = self._context_menu_hit
        if isinstance(hit, Mapping) and str(hit.get("view_id") or "") == str(attached.view_id):
            state["hit_kind"] = str(hit.get("kind") or "")
            state["hit_axis"] = hit.get("axis")
        if view_kind == "3d":
            key = self._three_d_axis_key(page_id=page_id)
            state["can_edit"] = key is not None
            state["has_text_overrides"] = bool(
                key is not None and self._axis_title_state.texts(key)
            )
            return state
        if view_kind == "2d":
            surface = attached.surface
            context_getter = getattr(surface, "_axis_title_context", None)
            context = None
            if callable(context_getter):
                try:
                    context = context_getter()
                except Exception:
                    context = None
            if isinstance(context, dict) and context.get("key"):
                key = context["key"]
                state["can_edit"] = True
                state["has_text_overrides"] = bool(self._axis_title_state.texts(key))
                state["has_position_overrides"] = any(
                    self._axis_title_state.position(key, axis) is not None
                    for axis in ("x", "y")
                )
        return state

    # ---- 右键菜单 ------------------------------------------------------
    @property
    def context_menu_view_id(self) -> Optional[str]:
        return self._context_menu_view_id

    def context_menu_context(self) -> Dict[str, Any]:
        payload = self._context_menu_payload
        return dict(payload) if isinstance(payload, Mapping) else {}

    def context_menu_hit(self) -> Dict[str, Any]:
        """当前右键命中对象（轴标题 / 选区叠加层 / 绘图区 / 体积 / 空白）。"""
        hit = self._context_menu_hit
        return dict(hit) if isinstance(hit, Mapping) else {}

    def _context_view_kind(self, attached: _AttachedView) -> str:
        kind = str(getattr(attached, "surface_kind", "") or "")
        if kind in ("1d", "2d", "3d"):
            return kind
        provider = getattr(attached, "provider", None)
        page = getattr(attached, "page", None)
        if provider is not None and page is not None:
            kind = self._resolve_surface_kind(provider, page)
        else:
            kind = str(getattr(provider, "surface_kind", "") or "")
        if kind in ("1d", "2d", "3d"):
            return kind
        if isinstance(attached.surface, BuiltinSurface3D):
            return "3d"
        if attached.surface is not None:
            return "2d"
        return ""

    def _publish_topic(self, topic: str, payload: Mapping[str, Any]) -> None:
        ctx = self._ctx
        if ctx is None:
            return
        try:
            ctx.publish(topic, dict(payload))
        except Exception:
            pass

    def _context_payload(
        self, attached: _AttachedView, viewport_xy: Any = None
    ) -> Dict[str, Any]:
        view_kind = self._context_view_kind(attached)
        xy = None
        if viewport_xy is not None:
            try:
                xy = (float(viewport_xy[0]), float(viewport_xy[1]))
            except Exception:
                xy = None
        data_xy = None
        if xy is not None and view_kind in ("1d", "2d") and attached.surface is not None:
            mapper = getattr(attached.surface, "map_viewport_to_data", None)
            if callable(mapper):
                try:
                    data_xy = mapper(xy[0], xy[1])
                except Exception:
                    data_xy = None
        hit = self._resolve_hit_object(attached, view_kind, xy, data_xy)
        active_tool = getattr(attached.router, "active_tool", None)
        suppress_band_and_delete = bool(
            getattr(active_tool, "context_menu_suppress_band_and_delete", False)
        )
        return {
            "view_id": attached.view_id,
            "view_kind": view_kind,
            "page_id": str(getattr(attached.page, "page_id", "") or ""),
            "viewport_xy": xy,
            "data_xy": data_xy,
            "hit_object": hit,
            "hit_kind": str(hit.get("kind") or ""),
            "band_target": hit.get("band_target"),
            "suppress_color_band": suppress_band_and_delete,
            "suppress_region_delete": suppress_band_and_delete,
        }

    @staticmethod
    def _two_d_colorbar_target(surface: Any, xy: Any) -> Any:
        """1.x `_two_d_band_target_at`：判定 2D 视口坐标是否命中色带坐标轴。

        正式路径接收 Qt 逻辑视口坐标（左上原点）；程序化调用方也可能沿用
        1.x 的 figure 显示坐标（物理像素、左上原点）。仅当输入坐标已超出
        控件逻辑视口范围时按 figure 显示坐标解释，避免影响真实鼠标事件命中。
        """
        canvas = getattr(surface, "canvas", None)
        figure = getattr(surface, "figure", None)
        if canvas is None or figure is None or xy is None:
            return None
        try:
            ratio_fn = getattr(canvas, "devicePixelRatioF", None)
            ratio = float(ratio_fn()) if callable(ratio_fn) else 1.0
            if ratio <= 0.0:
                ratio = 1.0
            height = float(canvas.height())
            raw_x = float(xy[0])
            raw_y = float(xy[1])
        except Exception:
            return None
        width = None
        width_fn = getattr(canvas, "width", None)
        if callable(width_fn):
            try:
                width = float(width_fn())
            except Exception:
                width = None
        points = [(raw_x * ratio, (height - raw_y) * ratio)]
        if width is not None and not (0.0 <= raw_x <= width and 0.0 <= raw_y <= height):
            try:
                figure_height = float(figure.bbox.height)
            except Exception:
                figure_height = height * ratio
            points.append((raw_x, figure_height - raw_y))
        candidates = []
        seen = set()
        for ax in getattr(figure, "axes", ()):
            for candidate in (ax, *getattr(ax, "child_axes", ())):
                if id(candidate) in seen:
                    continue
                seen.add(id(candidate))
                target = getattr(candidate, "_arpes_band_target", None)
                if target is None and getattr(candidate, "_arpes_colorbar_axis", False):
                    target = ("background", None)
                if target is not None:
                    candidates.append((candidate, target))
        if not candidates:
            return None
        renderer = None
        renderer_loaded = False
        for x, y in points:
            for ax, target in candidates:
                try:
                    if ax.get_visible() and ax.bbox.contains(x, y):
                        return target
                except Exception:
                    pass
            if not renderer_loaded:
                try:
                    renderer = canvas.get_renderer()
                except Exception:
                    renderer = None
                renderer_loaded = True
            if renderer is not None:
                for ax, target in candidates:
                    try:
                        bbox = ax.get_tightbbox(renderer)
                    except Exception:
                        bbox = None
                    if bbox is not None and bbox.contains(x, y):
                        return target
        return None

    @staticmethod
    def _three_d_colorbar_target(surface: Any, xy: Any) -> Any:
        """1.x `_three_d_band_target_at_display`：判定 3D 坐标是否命中标量色带。"""
        plotter = getattr(surface, "plotter", None)
        if plotter is None or xy is None:
            return None
        scalar_bars = getattr(plotter, "scalar_bars", None)
        renderer = getattr(plotter, "renderer", None)
        if scalar_bars is None or renderer is None:
            return None
        try:
            width = float(plotter.width())
            height = float(plotter.height())
            if width <= 0.0 or height <= 0.0:
                return None
            nx = float(xy[0]) / width
            ny = 1.0 - float(xy[1]) / height
        except Exception:
            return None
        if not (0.0 <= nx <= 1.0 and 0.0 <= ny <= 1.0):
            return None

        def _contains(actor: Any) -> bool:
            try:
                if not actor.GetVisibility():
                    return False
                px, py = actor.GetPosition()
                w = float(actor.GetWidth())
                h = float(actor.GetHeight())
                return px <= nx <= px + w and py <= ny <= py + h
            except Exception:
                return False

        try:
            bg_actor = scalar_bars["Intensity"]
        except Exception:
            bg_actor = None
        if bg_actor is not None and _contains(bg_actor):
            return ("background", None)
        try:
            items = list(scalar_bars.items()) if hasattr(scalar_bars, "items") else []
        except Exception:
            items = []
        for title, actor in reversed(items):
            if str(title) == "Intensity":
                continue
            if actor is not None and _contains(actor):
                region_id = getattr(actor, "_arpes_region_id", None) or str(title)
                return ("region", str(region_id))
        return None

    def _resolve_hit_object(
        self, attached: _AttachedView, view_kind: str, xy: Any, data_xy: Any
    ) -> Dict[str, Any]:
        """在右键坐标处判定命中对象，结果随载荷传入菜单装配与各贡献方。"""
        page = attached.page
        hit: Dict[str, Any] = {
            "kind": "blank",
            "view_id": attached.view_id,
            "page_id": str(getattr(page, "page_id", "") or ""),
            "view_kind": view_kind,
            "axis": None,
            "hit_overlay_id": None,
            "hit_handle_id": None,
            "band_target": None,
        }
        if xy is None or attached.surface is None:
            return hit
        if view_kind == "2d":
            band_target = self._two_d_colorbar_target(attached.surface, xy)
            if band_target is not None:
                hit["kind"] = "colorbar"
                hit["band_target"] = band_target
                return hit
            controller = getattr(attached.surface, "axis_title_controller", None)
            axis = None
            hit_test = getattr(controller, "_hit_test", None)
            if callable(hit_test):
                try:
                    from types import SimpleNamespace

                    axis = hit_test(SimpleNamespace(x=float(xy[0]), y=float(xy[1])))
                except Exception:
                    axis = None
            if axis:
                hit["kind"] = "axis_title"
                hit["axis"] = str(axis)
                return hit
            try:
                mapper = getattr(attached.surface, "map_data_to_viewport", None)
                tolerance = (0.0, 0.0)
                tolerance_fn = getattr(attached.surface, "pixel_tolerance_data", None)
                if callable(tolerance_fn):
                    try:
                        tolerance = tolerance_fn(xy[0], xy[1])
                    except Exception:
                        tolerance = (0.0, 0.0)
                if callable(mapper):
                    overlay_id, handle_id = self._overlays.hit_test_2d(
                        attached.view_id,
                        xy,
                        data_to_viewport=mapper,
                        pointer_data_xy=data_xy,
                        tolerance_data=tolerance,
                    )
                    if overlay_id or handle_id:
                        hit.update(
                            kind="selection",
                            hit_overlay_id=overlay_id,
                            hit_handle_id=handle_id,
                        )
                        return hit
            except Exception:
                pass
            if data_xy is not None:
                hit["kind"] = "plot"
                try:
                    hit["data_xy"] = (float(data_xy[0]), float(data_xy[1]))
                except Exception:
                    pass
            return hit
        if view_kind == "3d":
            band_target = self._three_d_colorbar_target(attached.surface, xy)
            if band_target is not None:
                hit["kind"] = "colorbar"
                hit["band_target"] = band_target
                return hit
            try:
                geometry = self._geometry_for(attached.view_id)
                ray = None
                if geometry is not None:
                    pick = getattr(geometry, "pick_ray", None)
                    if callable(pick):
                        ray = pick(xy)
                if geometry is not None and ray is not None:
                    data_to_world = (
                        getattr(geometry, "map_data_to_world_unbounded", None)
                        or getattr(geometry, "map_data_to_world", None)
                    )
                    data_to_display = (
                        getattr(attached.surface, "map_data_to_display_unbounded", None)
                        or getattr(attached.surface, "map_data_to_display", None)
                    )
                    overlay_id, handle_id, hit_world = self._overlays.hit_test_3d(
                        attached.view_id,
                        xy,
                        ray=ray,
                        data_to_world=data_to_world,
                        plane_boundary=getattr(geometry, "plane_boundary", None),
                        world_to_display=getattr(geometry, "map_world_to_display", None),
                        data_to_display=data_to_display,
                        handle_radius_px=getattr(attached.surface, "handle_hit_radius_px", None),
                        point_depth=getattr(attached.surface, "data_depth_from_camera", None),
                    )
                    if overlay_id or handle_id:
                        hit.update(
                            kind="selection",
                            hit_overlay_id=overlay_id,
                            hit_handle_id=handle_id,
                        )
                        if hit_world is not None:
                            hit["hit_world_xyz"] = [float(value) for value in hit_world]
                        return hit
                    if hit_world is not None:
                        hit["kind"] = "volume"
                        hit["hit_world_xyz"] = [float(value) for value in hit_world]
                        return hit
            except Exception:
                pass
        return hit

    def _workspace_service(self) -> Any:
        ctx = self._ctx
        if ctx is None:
            return None
        try:
            return ctx.get_service(CORE_WORKSPACE, required=False)
        except Exception:
            return None

    @staticmethod
    def _page_params_for(page: Any) -> Dict[str, Any]:
        provenance = getattr(page, "provenance", None)
        params = provenance.get("params") if isinstance(provenance, Mapping) else None
        return dict(params) if isinstance(params, Mapping) else {}

    def _scan_frames_for(self, source_id: Any) -> int:
        source_key = str(source_id or "").strip()
        ctx = self._ctx
        if not source_key or ctx is None:
            return 0
        try:
            data_service = ctx.get_service(CORE_DATA, required=False)
        except Exception:
            data_service = None
        lister = getattr(data_service, "list_axes", None)
        if not callable(lister):
            return 0
        try:
            axes = tuple(lister(source_key) or ())
        except Exception:
            return 0
        for axis in axes:
            role = str(getattr(axis, "role", "") or "").strip().upper()
            if role != "T":
                continue
            try:
                values = getattr(axis, "values", None)
                if values is None:
                    return 0
                return int(len(tuple(values)))
            except Exception:
                return 0
        return 0

    def _view_count(self) -> int:
        workspace = self._workspace_service()
        lister = getattr(workspace, "list_views", None) if workspace is not None else None
        if callable(lister):
            try:
                views = lister()
                if views is not None:
                    return len(tuple(views))
            except Exception:
                pass
        return len(self._views)

    def _return_3d_page_id(self, page_id: Any) -> Optional[str]:
        key = str(page_id or "").strip()
        workspace = self._workspace_service()
        resolver = getattr(workspace, "resolve_return_3d_page", None) if workspace is not None else None
        if not key or not callable(resolver):
            return None
        try:
            resolved = resolver(key)
        except Exception:
            return None
        return str(resolved) if resolved else None

    @staticmethod
    def _active_tool_ids_for(attached: _AttachedView) -> Tuple[str, ...]:
        router = getattr(attached, "router", None)
        tool = getattr(router, "active_tool", None)
        tool_id = str(getattr(tool, "tool_id", "") or "").strip()
        return (tool_id,) if tool_id else ()

    def _workspace_context_for(self, attached: _AttachedView) -> Any:
        from bandscope.contracts.ui import WorkspaceContext

        page = attached.page
        source_id = getattr(page, "source_id", None)
        page_id = getattr(page, "page_id", None)
        return WorkspaceContext(
            view_kind=self._context_view_kind(attached),
            page_kind=str(getattr(page, "page_kind", "") or ""),
            has_source=bool(source_id),
            source_id=source_id,
            page_id=page_id,
            view_id=attached.view_id,
            view_count=self._view_count(),
            page_params=self._page_params_for(page),
            active_tool_ids=self._active_tool_ids_for(attached),
            scan_frames=self._scan_frames_for(source_id),
            return_3d_page_id=self._return_3d_page_id(page_id),
        )

    def build_canvas_context_menu(self, attached: _AttachedView) -> Any:
        """按 ``ext.ui.slots`` 贡献项构建 ``canvas.context_menu`` 菜单。"""
        from PyQt5.QtWidgets import QAction, QMenu, QWidgetAction
        from bandscope.contracts.ui import ANCHOR_IDS, SUBMENU_TITLES
        from bandscope.kernel.caller import caller_scope

        parent = attached.host if isinstance(attached.host, QWidget) else None
        menu = QMenu(parent) if parent is not None else QMenu()
        menu.setObjectName("contextMenu::canvas.context_menu")
        menu.setProperty("bandscopeSlotId", "canvas.context_menu")
        try:
            import bandscope.ui.theme as theme

            menu.setStyleSheet(theme.context_menu_qss())
        except Exception:
            pass
        if self._ctx is None:
            return menu
        try:
            all_contributions = tuple(self._ctx.contributions(EXT_UI_SLOTS))
        except Exception:
            self._logger.exception("读取 ui.slot 贡献失败，画布右键菜单为空")
            return menu
        active_tool = getattr(attached.router, "active_tool", None)
        provider = getattr(attached, "provider", None)
        allowed_anchors_raw = getattr(active_tool, "context_menu_anchors", None)
        if not allowed_anchors_raw:
            allowed_anchors_raw = getattr(provider, "context_menu_anchors", None)
        allowed_anchors: Optional[Tuple[str, ...]] = None
        if allowed_anchors_raw:
            allowed_anchors = tuple(str(anchor) for anchor in allowed_anchors_raw if anchor)
        standard_anchors = (
            allowed_anchors
            if allowed_anchors is not None
            else ANCHOR_IDS.get("canvas.context_menu", ())
        )
        ordered = ordered_menu_contributions(
            all_contributions,
            "canvas.context_menu",
            standard_anchors,
        )
        if allowed_anchors is not None:
            allowed_set = set(allowed_anchors)

            def _contribution_anchor_id(item: Any) -> str:
                anchor = getattr(item, "anchor", None)
                relative = str(getattr(anchor, "relative_to", "") or "") if anchor is not None else ""
                if relative:
                    return relative
                item_id = str(getattr(item, "item_id", "") or "")
                return item_id if item_id.startswith("anchor:") else ""

            ordered = [item for item in ordered if _contribution_anchor_id(item) in allowed_set]
        if not ordered:
            return menu
        context = self._workspace_context_for(attached)
        submenu_titles = dict(SUBMENU_TITLES or {})
        submenus: Dict[str, Any] = {}

        def _enabled(contribution: Any) -> bool:
            checker = getattr(contribution, "enabled_when", None)
            if checker is None:
                return True
            try:
                return bool(checker.matches(context))
            except Exception:
                return False

        def _section_for(contribution: Any) -> str:
            anchor = getattr(contribution, "anchor", None)
            relative = str(getattr(anchor, "relative_to", "") or "") if anchor is not None else ""
            position = str(getattr(anchor, "position", "after") or "after") if anchor is not None else "end"
            if relative:
                if position == "before":
                    return f"before:{relative}"
                return relative
            item_id = str(getattr(contribution, "item_id", "") or "")
            return item_id if item_id.startswith("anchor:") else "end"

        def _submenu_anchor_for(contribution: Any) -> Optional[str]:
            item_id = str(getattr(contribution, "item_id", "") or "")
            if item_id in submenu_titles:
                return item_id
            anchor = getattr(contribution, "anchor", None)
            if anchor is None:
                return None
            if str(getattr(anchor, "position", "after") or "after") == "before":
                return None
            relative = str(getattr(anchor, "relative_to", "") or "")
            if relative in submenu_titles:
                return relative
            return None

        last_section: Optional[str] = None

        def _maybe_section_separator(section: str) -> None:
            nonlocal last_section
            if section.startswith("before:"):
                return
            if last_section is not None and section != last_section:
                existing = list(menu.actions())
                if existing and not existing[-1].isSeparator():
                    menu.addSeparator()
            last_section = section

        def _ensure_submenu(anchor_id: str, section: str) -> Any:
            existing = submenus.get(anchor_id)
            if existing is not None:
                return existing
            title = str(submenu_titles.get(anchor_id) or "").strip()
            if not title:
                return None
            _maybe_section_separator(section)
            submenu = QMenu(title, menu)
            submenu.setObjectName("contextMenu::canvas.context_menu::" + anchor_id)
            submenus[anchor_id] = submenu
            menu.addMenu(submenu)
            return submenu

        def _append_simple(target: Any, contribution: Any, result: Any, enabled: bool) -> bool:
            if isinstance(result, QAction):
                if result.parent() is None:
                    result.setParent(target)
                if not enabled:
                    result.setEnabled(False)
                if bool(result.property("bandscopeSeparatorBefore")):
                    existing = list(target.actions())
                    if existing and not existing[-1].isSeparator():
                        target.addSeparator()
                target.addAction(result)
                return True
            if isinstance(result, QWidget):
                wrapper = QWidgetAction(target)
                wrapper.setDefaultWidget(result)
                if not enabled:
                    wrapper.setEnabled(False)
                target.addAction(wrapper)
                return True
            if callable(result):
                label = str(getattr(contribution, "item_id", "action")).rsplit(":", 1)[-1]
                action = QAction(label, target)
                action.triggered.connect(lambda _checked=False, fn=result: fn())
                if not enabled:
                    action.setEnabled(False)
                target.addAction(action)
                return True
            return False

        for contribution in ordered:
            predicate = getattr(contribution, "when", None)
            if predicate is not None:
                try:
                    if not predicate.matches(context):
                        continue
                except Exception:
                    continue
            factory = getattr(contribution, "action_factory", None)
            widget_factory = getattr(contribution, "widget_factory", None)
            if not callable(factory) and not callable(widget_factory):
                continue
            contribution_ctx = self._contribution_context(contribution, EXT_UI_SLOTS)
            if contribution_ctx is None:
                continue
            try:
                with caller_scope(getattr(contribution_ctx, "plugin_id", None), context=contribution_ctx):
                    if callable(factory):
                        result = factory(contribution_ctx)
                    else:
                        result = widget_factory(menu, contribution_ctx)
            except Exception:
                self._logger.exception(
                    "画布右键菜单贡献 %s 创建失败",
                    getattr(contribution, "item_id", "?"),
                )
                continue
            if result is None:
                continue
            enabled = _enabled(contribution)
            section = _section_for(contribution)
            anchor_id = _submenu_anchor_for(contribution)
            try:
                if anchor_id is not None:
                    if isinstance(result, QMenu):
                        actions = list(result.actions())
                        if not actions:
                            continue
                        submenu = _ensure_submenu(anchor_id, section)
                        if submenu is None:
                            continue
                        for action in actions:
                            if not enabled:
                                action.setEnabled(False)
                            submenu.addAction(action)
                        continue
                    if not (isinstance(result, (QAction, QWidget)) or callable(result)):
                        continue
                    submenu = _ensure_submenu(anchor_id, section)
                    if submenu is None:
                        continue
                    _append_simple(submenu, contribution, result, enabled)
                    continue
                if isinstance(result, QMenu):
                    if bool(result.property("bandscopeFlattenMenu")):
                        actions = list(result.actions())
                        if not actions:
                            continue
                        _maybe_section_separator(section)
                        for action in actions:
                            action.setParent(menu)
                            if not enabled:
                                action.setEnabled(False)
                            menu.addAction(action)
                        continue
                    _maybe_section_separator(section)
                    if result.parentWidget() is None:
                        result.setParent(menu)
                    menu.addMenu(result)
                else:
                    _maybe_section_separator(section)
                    _append_simple(menu, contribution, result, enabled)
            except Exception:
                self._logger.exception(
                    "画布右键菜单贡献 %s 装配失败",
                    getattr(contribution, "item_id", "?"),
                )
        return menu

    def open_context_menu(
        self,
        view_id: str,
        global_pos: Any = None,
        viewport_xy: Any = None,
        *,
        execute: bool = True,
    ) -> Any:
        """在指定视图上打开 ``canvas.context_menu`` 槽位菜单。"""
        attached = self._attached(view_id)
        if attached is None or self._closed:
            return None
        payload = self._context_payload(attached, viewport_xy)
        self._context_menu_view_id = attached.view_id
        self._context_menu_payload = payload
        self._context_menu_hit = (
            dict(payload.get("hit_object"))
            if isinstance(payload.get("hit_object"), Mapping)
            else None
        )
        self._publish_topic(CANVAS_CONTEXT_MENU_TOPIC, payload)
        menu = None
        try:
            menu = self.build_canvas_context_menu(attached)
            if menu is None:
                return None
            if execute and menu.actions():
                try:
                    menu.exec_(global_pos)
                except Exception:
                    self._logger.exception("画布右键菜单执行失败（view_id=%s）", attached.view_id)
            return menu
        finally:
            if execute:
                self.close_context_menu()
                if menu is not None:
                    try:
                        menu.deleteLater()
                    except Exception:
                        pass

    def close_context_menu(self) -> None:
        view_id = self._context_menu_view_id or ""
        self._context_menu_view_id = None
        self._context_menu_payload = None
        self._context_menu_hit = None
        if view_id:
            self._publish_topic(CANVAS_CONTEXT_MENU_CLOSED_TOPIC, {"view_id": view_id})

    def set_theme(self, theme_name: str) -> None:
        self._theme_name = str(theme_name or "light")
        for attached in list(self._views.values()):
            try:
                attached.controller.on_theme_changed(self._theme_name)
            except Exception:
                self._logger.exception("主题转发失败（view_id=%s）", attached.view_id)

    # ---- 归属辅助 -----------------------------------------------------
    def owner_scope(self, owner_plugin_id: str) -> _OwnerScope:
        return _OwnerScope(owner_plugin_id)

    def acquire_overlay_layer(
        self,
        view_id: str,
        layer_id: str,
        *,
        z_order: int = 50,
        owner_plugin_id: Optional[str] = None,
    ) -> OverlayLayerHandle:
        if self._closed:
            raise ContractError(ErrorCode.OVERLAY_INVALID, "画布服务已停用")
        caller = current_caller_plugin_id()
        scope_owner = _OWNER_CONTEXT.get()
        if caller:
            # R0 §8.28：显式 owner_plugin_id 不得覆盖调用方上下文，防止冒用他人归属。
            if owner_plugin_id is not None and str(owner_plugin_id) != caller:
                self._logger.warning(
                    "忽略与调用方不一致的叠加层归属声明：%s -> %s",
                    owner_plugin_id,
                    caller,
                )
            # owner_scope 是画布提供者内部的特权作用域（非契约方法，外部插件不可用）。
            owner = scope_owner or caller
        else:
            owner = owner_plugin_id or scope_owner or "anonymous"
        owner = str(owner)
        return self._overlays.acquire(
            str(view_id), str(layer_id), owner_plugin_id=owner, z_order=z_order
        )

    # ---- 页面类型解析 -------------------------------------------------
    def _resolve_surface_kind(self, provider: Any, page: Any) -> str:
        """按页面解析渲染面类型。

        可选提供者成员 ``surface_kind_for(page)`` 优先；未实现、返回空值或抛错时
        回退到静态 ``surface_kind``。静态类型为 ``"2d"`` 且页面参数显式声明三维显示
        来源时提升为 ``"3d"``，兼容尚未实现可选成员的既有页型。
        """
        resolver = getattr(provider, "surface_kind_for", None)
        if callable(resolver):
            try:
                resolved = resolver(page)
            except Exception:
                self._logger.exception(
                    "页型提供者 surface_kind_for 调用失败（page_kind=%s），回退 surface_kind",
                    getattr(page, "page_kind", ""),
                )
                resolved = None
            if isinstance(resolved, str) and resolved.strip():
                return resolved.strip()
        surface_kind = str(getattr(provider, "surface_kind", "") or "").strip()
        if surface_kind == "2d" and _page_declares_3d_view(page):
            return "3d"
        return surface_kind

    def _resolve_page_provider(self, page_kind: Any) -> Any:
        if not isinstance(page_kind, str) or not page_kind:
            return None
        try:
            contributions = tuple(self._ctx.contributions(EXT_PAGE_TYPES))
        except Exception:
            return None
        for provider in contributions:
            if getattr(provider, "page_kind", None) == page_kind:
                return provider
        return None

    # ---- 切片定位器场景（可选协议） -----------------------------------
    def _slice_locator_host(self, attached: _AttachedView) -> Any:
        surface = attached.surface
        if surface is None:
            return None
        ensure = getattr(surface, "ensure_slice_locator_host", None)
        if not callable(ensure):
            return None
        try:
            host = ensure(quality_config=self._quality_config)
        except Exception:
            self._logger.debug(
                "切片定位器宿主获取失败（view_id=%s）", attached.view_id, exc_info=True
            )
            return None
        if host is None:
            return None
        try:
            host.set_resync_callback(
                lambda vid=attached.view_id: self._resync_slice_locator(vid)
            )
        except Exception:
            pass
        return host

    def _slice_locator_scene(self, attached: _AttachedView) -> Any:
        page = attached.page
        provider = self._resolve_page_provider(getattr(page, "page_kind", None))
        if provider is None:
            provider = attached.provider
        getter = getattr(provider, "slice_locator_scene", None)
        if not callable(getter):
            return None
        data_service = None
        try:
            data_service = self._ctx.get_service(CORE_DATA, required=False)
        except Exception:
            data_service = None
        try:
            scene = getter(page, data_service)
        except Exception:
            self._logger.exception(
                "页型提供者 slice_locator_scene 失败（view_id=%s, page_kind=%s）",
                attached.view_id,
                getattr(page, "page_kind", ""),
            )
            return None
        if scene is None:
            return None
        if not isinstance(scene, SliceLocatorScene):
            self._logger.warning(
                "页型提供者 slice_locator_scene 返回了非 SliceLocatorScene 对象（view_id=%s）",
                attached.view_id,
            )
            return None
        return scene

    def _sync_slice_locator(self, attached: _AttachedView) -> bool:
        surface = attached.surface
        if surface is None or not hasattr(surface, "ensure_slice_locator_host"):
            return False
        host = self._slice_locator_host(attached)
        if host is None:
            return False
        page_id = str(getattr(attached.page, "page_id", "") or "")
        try:
            host.bind_page(page_id)
        except Exception:
            pass
        scene = self._slice_locator_scene(attached)
        if scene is None:
            try:
                host.clear()
            except Exception:
                pass
            return False
        try:
            ok = bool(
                host.sync_scene(
                    page_id=str(scene.page_id or page_id),
                    axis=int(scene.axis),
                    space=scene.space,
                    interval=scene.interval,
                    volume=scene.volume,
                    display=scene.display,
                    include_zero=bool(scene.include_zero),
                    flip_desired=bool(scene.flip_desired),
                    exact=bool(scene.exact),
                    data_key=scene.data_key,
                )
            )
        except Exception:
            self._logger.exception(
                "切片定位器场景同步失败（view_id=%s）", attached.view_id
            )
            try:
                host.clear()
            except Exception:
                pass
            return False
        return ok

    def _resync_slice_locator(self, view_id: str) -> None:
        attached = self._attached(view_id)
        if attached is not None:
            self._sync_slice_locator(attached)

    def _contribution_context(self, provider: Any, extension_point: str = EXT_PAGE_TYPES) -> Any:
        """返回贡献方自己的 PluginContext；不可用时失败关闭（返回 None）。"""
        if self._closed:
            return None
        service = None
        try:
            service = self._ctx.get_service("kernel.extension_owners", required=False)
        except Exception:
            self._logger.exception("获取 kernel.extension_owners 失败")
            service = None
        if service is None:
            self._logger.warning(
                "kernel.extension_owners 不可用，无法解析贡献方上下文，已跳过工厂调用。"
            )
            return None
        candidate = None
        try:
            candidate = service.contribution_context(extension_point, provider)
        except Exception:
            self._logger.exception("解析贡献方上下文失败")
            candidate = None
        if candidate is not None:
            try:
                if isinstance(getattr(candidate, "plugin_id", None), str) and callable(
                    getattr(candidate, "settings_store", None)
                ):
                    return candidate
            except Exception:
                pass
        self._logger.warning("未找到贡献方上下文，已跳过工厂调用。")
        return None

    def _create_companion_controller(
        self, provider: Any, view_id: str, page: Any, host: QWidget
    ) -> Any:
        creator = getattr(provider, "create_view_controller", None)
        if not callable(creator):
            return None
        ctx = self._contribution_context(provider)
        if ctx is None:
            return None
        from bandscope.kernel.caller import caller_scope

        try:
            with caller_scope(getattr(ctx, "plugin_id", None), context=ctx):
                return creator(view_id, page, host, ctx)
        except Exception:
            self._logger.exception(
                "页面提供者 create_view_controller 失败（page_kind=%s）",
                getattr(page, "page_kind", ""),
            )
            return None

    # ---- 视图挂载 -----------------------------------------------------
    # ---- 刷新协调 / 显示缓存 / 插桩（第 2 阶段） --------------------
    def refresh_metrics(self) -> Dict[str, int]:
        """可计数插桩：渲染 / 取数 / 丢弃 / 合并 / 重放（供集成任务实测读取）。

        读取方式：`service.refresh_metrics()`。键：
        renders / preview_renders / exact_renders / display_only_renders、
        captures（真实 capture_view_data 调用次数）、snapshot_replays、
        coalesced_previews、deduplicated、dropped（= stale + closed + no_cache +
        superseded）、plotter_renders、volume_renders。
        """
        counts = dict(self._refresh_counts)
        counts["dropped"] = (
            int(counts.get("dropped_stale", 0))
            + int(counts.get("dropped_closed", 0))
            + int(counts.get("dropped_no_cache", 0))
            + int(counts.get("dropped_superseded", 0))
        )
        plotter_renders = 0
        volume_renders = 0
        for attached in self._views.values():
            surface = attached.surface
            if surface is None:
                continue
            plotter_renders += int(getattr(surface, "plotter_render_count", 0) or 0)
            volume_renders += int(getattr(surface, "volume_render_count", 0) or 0)
        counts["plotter_renders"] = plotter_renders
        counts["volume_renders"] = volume_renders
        return counts

    def reset_refresh_metrics(self) -> None:
        for key in list(self._refresh_counts.keys()):
            self._refresh_counts[key] = 0
        for attached in self._views.values():
            surface = attached.surface
            if surface is not None and hasattr(surface, "_plotter_render_count"):
                surface._plotter_render_count = 0
                surface._volume_render_count = 0

    def refresh_coordinator(self, view_id: Any) -> Optional[RefreshCoordinator]:
        """返回该视图的 RefreshCoordinator（测试/集成可读取预览间隔）。"""
        attached = self._attached(view_id)
        if attached is None:
            return None
        return getattr(attached, "refresh_coordinator", None)

    def subscribe_refresh_status(
        self,
        view_id: str,
        on_status: Callable[[str, str], None],
        on_failed: Optional[Callable[[Any, str], None]] = None,
    ) -> Optional[Disposable]:
        """订阅该视图刷新协调器的状态阶段与失败信号；视图未挂载时返回 None。

        回调签名：on_status(phase, backend)、on_failed(request, message)。
        返回的 Disposable 释放时断开信号连接。
        """
        attached = self._attached(view_id)
        if attached is None or not callable(on_status):
            return None
        try:
            coordinator = self._ensure_refresh_coordinator(attached)
        except Exception:
            return None
        try:
            coordinator.status_changed.connect(on_status)
        except Exception:
            return None
        failed_connected = False
        if callable(on_failed):
            try:
                coordinator.failed.connect(on_failed)
                failed_connected = True
            except Exception:
                try:
                    coordinator.status_changed.disconnect(on_status)
                except Exception:
                    pass
                return None

        def _release() -> None:
            try:
                coordinator.status_changed.disconnect(on_status)
            except Exception:
                pass
            if failed_connected:
                try:
                    coordinator.failed.disconnect(on_failed)
                except Exception:
                    pass

        return Disposable(_release, label=f"canvas.refresh_status:{attached.view_id}")

    def _bump_refresh_count(self, name: str, amount: int = 1) -> None:
        self._refresh_counts[name] = int(self._refresh_counts.get(name, 0)) + int(amount)

    @staticmethod
    def _normalize_source_id(value: Any) -> Optional[str]:
        if value is None:
            return None
        text = str(value)
        return text if text else None

    @classmethod
    def _page_source_id(cls, page: Any) -> Optional[str]:
        return cls._normalize_source_id(getattr(page, "source_id", None))

    @staticmethod
    def _page_data_signature(page: Any) -> Any:
        provenance = getattr(page, "provenance", None)
        params = provenance.get("params") if isinstance(provenance, Mapping) else None
        if not isinstance(params, Mapping):
            return ()
        keys = (
            "frame_index",
            "time_interval",
            "axis_interval",
            "crop_regions",
            "rotation_deg",
            "inherit_camera_from",
        )

        def _freeze(value: Any) -> Any:
            if isinstance(value, Mapping):
                return tuple(sorted((str(key), _freeze(item)) for key, item in value.items()))
            if isinstance(value, (list, tuple)):
                return tuple(_freeze(item) for item in value)
            if isinstance(value, (str, int, float, bool)) or value is None:
                return value
            if isinstance(value, np.ndarray):
                return ("ndarray", tuple(int(size) for size in value.shape), str(value.dtype))
            return repr(value)

        return tuple((key, _freeze(params.get(key))) for key in keys if key in params)

    def _denoise_pipeline_service(self) -> Any:
        if self._ctx is None:
            return None
        try:
            return self._ctx.get_service("builtin.denoise.pipeline", required=False)
        except Exception:
            return None

    def _page_denoise_signature(self, page: Any) -> str:
        pid = str(getattr(page, "page_id", "") or "")
        if not pid:
            return ""
        pipeline = self._denoise_pipeline_service()
        if pipeline is None:
            return ""
        fn = getattr(pipeline, "page_committed_signature", None)
        if not callable(fn):
            return ""
        try:
            return str(fn(pid) or "")
        except Exception:
            return ""

    def _apply_page_denoise_model(self, page: Any, model: Any) -> Any:
        pid = str(getattr(page, "page_id", "") or "")
        if not pid or model is None:
            return model
        pipeline = self._denoise_pipeline_service()
        if pipeline is None:
            return model
        fn = getattr(pipeline, "apply_page_transform", None)
        if not callable(fn):
            return model
        try:
            return fn(pid, model)
        except Exception:
            self._logger.debug("页面级去噪变换失败（page_id=%s）", pid, exc_info=True)
            return model

    def _invalidate_view_display_cache(self, view_id: Any) -> None:
        self._view_display_cache.pop(str(view_id), None)

    def _cache_display_snapshot(
        self, view_id: str, attached: _AttachedView, snapshot: Any, display_fields: Any
    ) -> None:
        if snapshot is None:
            return
        denoise_sig = self._page_denoise_signature(attached.page)
        self._view_display_cache[str(view_id)] = {
            "page_id": str(getattr(attached.page, "page_id", "") or ""),
            "source_id": self._page_source_id(attached.page),
            "snapshot": snapshot,
            "display_fields": display_fields,
            "denoise_signature": denoise_sig,
            "data_signature": (
                self._page_data_signature(attached.page),
                denoise_sig,
            ),
        }

    def _display_cache_valid(self, entry: Any, attached: _AttachedView) -> bool:
        if not isinstance(entry, Mapping) or entry.get("snapshot") is None:
            return False
        return (
            entry.get("page_id") == str(getattr(attached.page, "page_id", "") or "")
            and entry.get("source_id") == self._page_source_id(attached.page)
            and entry.get("denoise_signature") == self._page_denoise_signature(attached.page)
        )

    @staticmethod
    def _refresh_cause(cause: Any) -> RefreshCause:
        text = str(cause or "").strip().lower()
        table = {
            "legacy": RefreshCause.ANALYSIS,
            "opacity_drag": RefreshCause.TRANSFER_FUNCTION,
            "opacity_commit": RefreshCause.TRANSFER_FUNCTION,
            "opacity": RefreshCause.TRANSFER_FUNCTION,
            "levels_drag": RefreshCause.DISPLAY_MAPPING,
            "levels_commit": RefreshCause.DISPLAY_MAPPING,
            "levels": RefreshCause.DISPLAY_MAPPING,
            "colormap": RefreshCause.DISPLAY_MAPPING,
            "colormap_range": RefreshCause.DISPLAY_MAPPING,
            "style": RefreshCause.DISPLAY_MAPPING,
            "timeline_drag": RefreshCause.DATA_SCOPE,
            "timeline_commit": RefreshCause.DATA_SCOPE,
            "frame_drag": RefreshCause.DATA_SCOPE,
            "frame": RefreshCause.DATA_SCOPE,
            "axis_interval": RefreshCause.DATA_SCOPE,
            "camera_commit": RefreshCause.GEOMETRY,
            "camera": RefreshCause.GEOMETRY,
            "page_updated": RefreshCause.PAGE_ACTIVATION,
            "rotation": RefreshCause.ROTATION,
            "rotation_drag": RefreshCause.ROTATION,
            "rotation_commit": RefreshCause.ROTATION,
            "data_source": RefreshCause.DATA_SOURCE,
        }
        if text in table:
            return table[text]
        try:
            return RefreshCause[text.upper()]
        except Exception:
            return RefreshCause.ANALYSIS

    def _ensure_refresh_coordinator(self, attached: _AttachedView) -> RefreshCoordinator:
        coordinator = getattr(attached, "refresh_coordinator", None)
        if coordinator is None:
            coordinator = RefreshCoordinator(None)
            view_id = attached.view_id
            coordinator.dispatch_requested.connect(
                lambda request, vid=view_id: self._handle_coordinator_dispatch(vid, request)
            )
            coordinator.result_ready.connect(self._present_volume_preview)
            coordinator.failed.connect(
                lambda request, error: self._logger.warning("画布计算失败 %s: %s", view_id, error)
            )
            attached.refresh_coordinator = coordinator
        return coordinator

    def _cleanup_refresh_context(self, view_id: str, request: RefreshRequest, ctx: _RefreshContext) -> None:
        key = (str(view_id), int(getattr(request, "generation", -1)))
        if self._refresh_contexts.get(key) is ctx:
            self._refresh_contexts.pop(key)

    def _drop_refresh_contexts_for_view(self, view_id: str) -> None:
        for key in [item for item in self._refresh_contexts if item[0] == str(view_id)]:
            self._refresh_contexts.pop(key, None)

    def _refresh_request_state(self, view_id: str, ctx: _RefreshContext) -> Tuple[bool, str]:
        if self._closed or self._ctx is None:
            return False, "closed"
        attached = self._views.get(view_id)
        if attached is None or attached is not ctx.attached or attached.surface is not ctx.surface:
            return False, "closed"
        if self._view_request_tokens.get(view_id) != ctx.token:
            return False, "stale"
        current_page_id = str(getattr(attached.page, "page_id", "") or "")
        if current_page_id != ctx.page_id:
            return False, "stale"
        if self._page_source_id(attached.page) != ctx.source_id:
            return False, "stale"
        return True, "ok"

    def _cancel_pending_view_refresh(self, view_id: str, *, reason: str = "stale") -> None:
        view_id = str(view_id)
        pending = self._pending_previews.pop(view_id, None)
        if pending is None:
            return
        request, ctx = pending
        self._cleanup_refresh_context(view_id, request, ctx)
        attached = self._views.get(view_id)
        coordinator = getattr(attached, "refresh_coordinator", None) if attached is not None else None
        if coordinator is not None:
            try:
                coordinator.cancel_page(request.page_id)
            except Exception:
                pass
        self._view_request_token_seq += 1
        self._view_request_tokens[view_id] = self._view_request_token_seq
        self._bump_refresh_count("dropped_stale" if reason == "stale" else "dropped_superseded")

    @staticmethod
    def _begin_surface_batch(surface: Any, *, quality: str = "exact") -> None:
        starter = getattr(surface, "begin_render_batch", None)
        if not callable(starter):
            return
        try:
            starter(quality=quality)
        except TypeError:
            try:
                starter()
            except Exception:
                pass
        except Exception:
            pass

    def _end_surface_batch(self, surface: Any) -> None:
        ender = getattr(surface, "end_render_batch", None)
        if not callable(ender):
            return
        try:
            ender()
        except Exception:
            self._logger.exception("画布渲染批处理收尾失败")

    def _mark_event_refresh(self, attached: _AttachedView) -> None:
        attached.event_refresh_page_token = id(attached.page)
        attached.event_refresh_epoch = int(getattr(attached, "event_refresh_epoch", 0) or 0) + 1
        epoch = attached.event_refresh_epoch
        view_id = attached.view_id

        def _expire() -> None:
            current = self._views.get(view_id)
            if current is attached and int(getattr(current, "event_refresh_epoch", 0) or 0) == epoch:
                current.event_refresh_page_token = None

        try:
            QTimer.singleShot(0, _expire)
        except Exception:
            pass

    def request_refresh(
        self,
        view_id: str,
        *,
        cause: str,
        quality: str = "exact",
        page_id: Optional[str] = None,
        source_id: Optional[str] = None,
        display_only: bool = False,
    ) -> None:
        """第 2 阶段刷新入口（契约 §1）：预览合并 / 精确一次 / 显示专用不取数。

        - `quality="preview"`：同一视图只保留最新请求，按 RefreshCoordinator
          预览间隔派发；显示类预览回放缓存快照，只重算显示映射。
        - `quality="exact"`：作废该视图待处理预览，按最终参数精确刷新一次。
        - `display_only=True`：绝不调用 `data.capture_view_data` 或重算数据。
        - 视图关闭 / 页面或源切换 / 更新代数到达时结果丢弃，不绘制不报错。
        """
        self._request_refresh_internal(
            view_id,
            cause=cause,
            quality=quality,
            page_id=page_id,
            source_id=source_id,
            display_only=display_only,
            explicit=True,
            mark_event=False,
        )

    def _request_refresh_internal(
        self,
        view_id: Any,
        *,
        cause: str,
        quality: str = "exact",
        page_id: Optional[str] = None,
        source_id: Optional[str] = None,
        display_only: bool = False,
        explicit: bool = True,
        mark_event: bool = False,
    ) -> None:
        normalized_quality = str(quality or "exact").strip().lower()
        if normalized_quality not in ("preview", "exact"):
            raise ContractError(
                ErrorCode.INVALID_PARAMS,
                f"未知刷新质量：{quality!r}（应为 preview / exact）",
                details={"view_id": str(view_id or ""), "quality": quality},
            )
        if self._closed or self._ctx is None:
            return
        view_id = str(view_id or "")
        attached = self._views.get(view_id)
        if attached is None:
            self._bump_refresh_count("dropped_closed")
            return
        current_page_id = str(getattr(attached.page, "page_id", "") or "")
        current_source_id = self._page_source_id(attached.page)
        if page_id is not None and str(page_id) != current_page_id:
            self._bump_refresh_count("dropped_stale")
            return
        if source_id is not None and self._normalize_source_id(source_id) != current_source_id:
            self._bump_refresh_count("dropped_stale")
            return
        # 唯一刷新责任方（G3-031）：页面更新事件已按最终参数出图后，紧随其后的
        # 首次显式精确刷新同一逻辑更新不再重复计算。
        if (
            explicit
            and normalized_quality == "exact"
            and attached.event_refresh_page_token is not None
            and attached.event_refresh_page_token == id(attached.page)
        ):
            attached.event_refresh_page_token = None
            self._bump_refresh_count("deduplicated")
            return
        surface = attached.surface
        if surface is None:
            if normalized_quality == "exact":
                try:
                    attached.controller.on_page_updated(attached.page)
                except Exception:
                    self._logger.exception("视图刷新转发失败（view_id=%s）", attached.view_id)
                    return
                self._bump_refresh_count("renders")
                self._bump_refresh_count("exact_renders")
                if display_only:
                    self._bump_refresh_count("display_only_renders")
            return
        coordinator = self._ensure_refresh_coordinator(attached)
        page_key = current_page_id or str(page_id or view_id or "home")
        cause_value = str(cause or "")
        cause_enum = self._refresh_cause(cause_value)
        pending = self._pending_previews.get(view_id)
        if normalized_quality == "preview":
            if pending is not None:
                old_request, old_ctx = pending
                self._pending_previews.pop(view_id, None)
                self._cleanup_refresh_context(view_id, old_request, old_ctx)
                self._bump_refresh_count("coalesced_previews")
                if str(old_request.page_id) != page_key:
                    try:
                        coordinator.cancel_page(old_request.page_id)
                    except Exception:
                        pass
            # 同一连续拖动共享有效期，帧序由协调器的 generation 控制。
            # 否则每次鼠标移动都会作废在途计算，大体数据拖动期间始终没有画面。
            progressive = (display_only and cause_value in ("levels_drag", "opacity_drag")
                           and isinstance(attached.surface, BuiltinSurface3D))
            token = self._view_request_tokens.get(view_id)
            if not progressive or attached.style_preview_stream != (cause_value, token):
                self._view_request_token_seq += 1
                token = self._view_request_token_seq
                self._view_request_tokens[view_id] = token
            attached.style_preview_stream = (cause_value, token) if progressive else None
            request = coordinator.make_request(
                page_key,
                cause_enum,
                RenderQuality.PREVIEW,
                snapshot={"progressive_preview": True} if progressive else None,
                view_id=view_id,
                source_id=current_source_id,
            )
            ctx = _RefreshContext(
                view_id=view_id,
                attached=attached,
                surface=surface,
                page_id=current_page_id,
                source_id=current_source_id,
                token=token,
                quality="preview",
                cause=cause_value,
                display_only=bool(display_only),
                request=request,
                mark_event=False,
            )
            self._refresh_contexts[(view_id, request.generation)] = ctx
            self._pending_previews[view_id] = (request, ctx)
            if self._is_volume_style_preview(ctx):
                interval = min(250, max(coordinator.preview_interval_ms, int(attached.last_style_render_ms)))
                coordinator.schedule_preview(request, preview_interval_ms=interval)
            else:
                coordinator.schedule_preview(request)
            return
        # exact：作废该视图待处理预览，按最终参数精确刷新一次。
        if pending is not None:
            old_request, old_ctx = pending
            self._pending_previews.pop(view_id, None)
            self._cleanup_refresh_context(view_id, old_request, old_ctx)
            self._bump_refresh_count("dropped_superseded")
            if str(old_request.page_id) != page_key:
                try:
                    coordinator.cancel_page(old_request.page_id)
                except Exception:
                    pass
        self._view_request_token_seq += 1
        token = self._view_request_token_seq
        self._view_request_tokens[view_id] = token
        request = coordinator.make_request(
            page_key,
            cause_enum,
            RenderQuality.EXACT,
            view_id=view_id,
            source_id=current_source_id,
        )
        ctx = _RefreshContext(
            view_id=view_id,
            attached=attached,
            surface=surface,
            page_id=current_page_id,
            source_id=current_source_id,
            token=token,
            quality="exact",
            cause=cause_value,
            display_only=bool(display_only),
            request=request,
            mark_event=bool(mark_event),
        )
        self._refresh_contexts[(view_id, request.generation)] = ctx
        self._in_sync_refresh = True
        self._deferred_fatal_refresh_error = None
        try:
            coordinator.schedule_exact(request, immediate=True)
        finally:
            self._in_sync_refresh = False
        deferred = self._deferred_fatal_refresh_error
        self._deferred_fatal_refresh_error = None
        if deferred is not None and deferred[0] == view_id:
            raise deferred[1]

    def _handle_coordinator_dispatch(self, view_id: str, request: Any) -> None:
        try:
            self._dispatch_refresh_request(view_id, request)
        except CoreServiceFatalError as exc:
            try:
                self.detach_view(view_id, reason="render_failed")
            except Exception:
                self._logger.exception("刷新致命错误后卸载视图失败（view_id=%s）", view_id)
            if self._in_sync_refresh:
                self._deferred_fatal_refresh_error = (str(view_id), exc)
            else:
                self._logger.exception("视图刷新发生致命错误并已卸载（view_id=%s）", view_id)
        except Exception:
            self._logger.exception("刷新派发失败（view_id=%s）", view_id)

    def _dispatch_refresh_request(self, view_id: str, request: Any) -> None:
        view_id = str(view_id)
        generation = int(getattr(request, "generation", -1))
        key = (view_id, generation)
        ctx = self._refresh_contexts.get(key)
        # 同一槽位重挂后新协调器的 generation 会从头计数。旧信号不能取走新请求。
        if ctx is None or ctx.request is not request:
            return
        self._refresh_contexts.pop(key)
        pending = self._pending_previews.get(view_id)
        if pending is not None and pending[0] is request:
            self._pending_previews.pop(view_id, None)
        valid, reason = self._refresh_request_state(view_id, ctx)
        if not valid:
            self._bump_refresh_count("dropped_closed" if reason == "closed" else "dropped_stale")
            if reason != "closed":
                self._finish_sync_refresh(ctx, status="complete")
            return
        if ctx.prepared_model is None and self._is_volume_style_preview(ctx) and ctx.display_only:
            prepare = getattr(ctx.attached.provider, "prepare_volume_preview", None)
            entry = self._view_display_cache.get(view_id)
            if callable(prepare) and self._display_cache_valid(entry, ctx.attached):
                work = prepare(
                    ctx.attached.page, self._data_service(), entry["snapshot"],
                    previous=entry.get("preview_fields"),
                )
                if work is not None:
                    ctx.attached.refresh_coordinator.submit_compute(
                        request, lambda: ComputeResult(value=work(), metadata={"context": ctx})
                    )
                    return
        started = time.perf_counter()
        try:
            rendered = self._execute_refresh(ctx)
        except CoreServiceFatalError:
            raise
        except Exception:
            self._logger.exception("刷新执行失败（view_id=%s）", view_id)
            self._finish_sync_refresh(ctx, status="failed")
            return
        if not rendered:
            status = "failed" if getattr(ctx.attached, "render_error", None) is not None else "complete"
            self._finish_sync_refresh(ctx, status=status)
            return
        if self._is_volume_style_preview(ctx):
            ctx.attached.refresh_coordinator.mark_presented(request)
            ctx.attached.last_style_render_ms = (time.perf_counter() - started) * 1000
        self._bump_refresh_count("renders")
        if ctx.quality == "preview":
            self._bump_refresh_count("preview_renders")
        else:
            self._bump_refresh_count("exact_renders")
        if ctx.display_only:
            self._bump_refresh_count("display_only_renders")
        if ctx.mark_event:
            attached = self._views.get(view_id)
            if attached is not None and attached is ctx.attached:
                self._mark_event_refresh(attached)
        self._finish_sync_refresh(ctx, status="complete")

    @staticmethod
    def _finish_sync_refresh(ctx: _RefreshContext, *, status: str = "complete") -> None:
        """同步 exact 派发完成后收尾协调器状态，避免一直停留在 computing。"""
        if ctx.quality != "exact" or ctx.prepared_model is not None:
            return
        coordinator = getattr(ctx.attached, "refresh_coordinator", None)
        finisher = getattr(coordinator, "finish_sync_dispatch", None)
        if callable(finisher):
            finisher(ctx.request, status=status)

    @staticmethod
    def _is_volume_style_preview(ctx):
        return (ctx.quality == "preview" and ctx.cause in ("levels_drag", "opacity_drag")
                and isinstance(ctx.surface, BuiltinSurface3D))

    def _present_volume_preview(self, request, result):
        ctx = result.metadata.get("context")
        if isinstance(ctx, _RefreshContext) and ctx.request is request:
            valid, reason = self._refresh_request_state(ctx.view_id, ctx)
            if not valid:
                self._bump_refresh_count("dropped_closed" if reason == "closed" else "dropped_stale")
                return
            # 重走同一派发入口，复用视图代次检查和致命错误处理。
            ctx.prepared_model = result.value
            self._refresh_contexts[(ctx.view_id, request.generation)] = ctx
            self._handle_coordinator_dispatch(ctx.view_id, request)

    def _execute_refresh(self, ctx: _RefreshContext) -> bool:
        attached = ctx.attached
        surface = ctx.surface
        if surface is None:
            try:
                attached.controller.on_page_updated(attached.page)
            except Exception:
                self._logger.exception("视图刷新转发失败（view_id=%s）", attached.view_id)
                return False
            return True
        if (ctx.quality == "preview" and ctx.cause == "rotation_drag"
                and isinstance(surface, BuiltinSurface3D)):
            angle = self._page_params_for(attached.page).get("rotation_deg")
            if angle is not None and surface.preview_volume_rotation(angle):
                return True
        return bool(self._render_builtin_model(attached, refresh_ctx=ctx))

    def attach_view(self, view_id: str, page: Any, parent_widget: Any) -> Any:
        """内置面须完成首帧，自绘页须提供有效控件。失败时不留下半挂载或刷新资源。"""
        try:
            with ExitStack() as rollback:
                controller = self._attach_view(view_id, page, parent_widget, rollback)
                rollback.pop_all()
                return controller
        except (ContractError, CoreServiceFatalError):
            raise
        except Exception as exc:
            raise ContractError(
                ErrorCode.SURFACE_UNAVAILABLE, f"无法挂载视图 {view_id}：{exc}",
                details={"view_id": str(view_id), "page_id": getattr(page, "page_id", None)},
            ) from exc

    def _rollback_mount(self, attached: _AttachedView) -> None:
        if self._views.get(attached.view_id) is attached:
            self.detach_view(attached.view_id, reason="render_failed")

    def _attach_view(self, view_id: str, page: Any, parent_widget: Any, rollback: ExitStack) -> Any:
        if self._closed:
            raise ContractError(ErrorCode.SURFACE_UNAVAILABLE, "画布服务已停用")
        view_id = str(view_id or "")
        if not view_id:
            raise ContractError(ErrorCode.INVALID_PARAMS, "view_id 不能为空")
        if page is None:
            raise ContractError(ErrorCode.INVALID_PARAMS, "attach_view 需要 PageRecord")
        page_kind = getattr(page, "page_kind", None)
        provider = self._resolve_page_provider(page_kind)
        if provider is None:
            raise ContractError(
                ErrorCode.SURFACE_UNAVAILABLE,
                f"页面类型未在 ext.page_types 注册：{page_kind!r}",
                details={"view_id": view_id, "page_kind": page_kind},
            )
        if view_id in self._views:
            self.detach_view(view_id, reason="page_switched")

        ensure_qt_application()
        parent = parent_widget if isinstance(parent_widget, QWidget) else None
        surface_kind = self._resolve_surface_kind(provider, page)
        owner_plugin_id = str(getattr(page, "owner_plugin_id", "") or "")
        page_id = str(getattr(page, "page_id", "") or "")
        surface: Any = None
        companion: Any = None
        host = ViewFrameHost(parent, radius=SURFACE_CORNER_RADIUS)
        rollback.callback(host.deleteLater)

        if surface_kind == "custom_widget":
            provider_ctx = self._contribution_context(provider)
            if provider_ctx is None:
                raise ContractError(
                    ErrorCode.NOT_AUTHORIZED,
                    "无法获取页型贡献方上下文，已跳过视图控制器创建。",
                    details={"view_id": view_id, "page_kind": str(page_kind)},
                )
            from bandscope.kernel.caller import caller_scope

            with caller_scope(getattr(provider_ctx, "plugin_id", None), context=provider_ctx):
                companion = provider.create_view_controller(view_id, page, host, provider_ctx)
            if callable(getattr(companion, "dispose", None)):
                rollback.callback(companion.dispose)
            widget_getter = getattr(companion, "widget", None)
            widget = widget_getter() if callable(widget_getter) else None
            if not isinstance(widget, QWidget):
                raise ContractError(
                    ErrorCode.SURFACE_UNAVAILABLE,
                    f"自定义页控制器 widget() 未返回 QWidget（view_id={view_id}）",
                )
            host.set_content(widget)
        elif surface_kind in ("1d", "2d", "3d"):
            if surface_kind == "3d":
                surface = BuiltinSurface3D(
                    view_id=view_id,
                    parent=host,
                    axis_title_state=self._axis_title_state,
                    show_axes=self._view_axes_state.get(view_id, self._show_3d_axes),
                )
                try:
                    surface.set_camera_sink(
                        lambda vid, pose, surf=surface: self._on_surface_camera_changed(
                            vid, pose, source_surface=surf
                        )
                    )
                    surface.set_render_context_provider(
                        lambda snapshot, vid=view_id: self._three_d_render_context_for(vid, snapshot)
                    )
                except Exception:
                    self._logger.debug(
                        "3D 渲染上下文提供方安装失败（view_id=%s）", view_id, exc_info=True
                    )
            else:
                surface = BuiltinSurface2D(
                    view_id=view_id,
                    parent=host,
                    axis_title_state=self._axis_title_state,
                )
                try:
                    surface.ensure_slice_locator_host(
                        quality_config=self._quality_config,
                        drawing_lengths=lambda: surface.drawing_lengths,
                    )
                except Exception:
                    self._logger.debug("切片定位器宿主创建失败（view_id=%s）", view_id, exc_info=True)
            rollback.callback(surface.dispose)
            host.set_content(
                surface.widget(),
                native=bool(getattr(surface, "native_backend", False)),
            )
            companion = self._create_companion_controller(provider, view_id, page, host)
            companion_widget = None
            if companion is not None:
                if callable(getattr(companion, "dispose", None)):
                    rollback.callback(companion.dispose)
                getter = getattr(companion, "widget", None)
                if callable(getter):
                    try:
                        companion_widget = getter()
                    except Exception:
                        companion_widget = None
            if isinstance(companion_widget, QWidget) and companion_widget is not surface.widget():
                host.add_companion(companion_widget)
        else:
            raise ContractError(
                ErrorCode.SURFACE_UNAVAILABLE,
                f"未知的页面渲染面类型：{surface_kind!r}",
                details={"view_id": view_id, "page_kind": page_kind, "surface_kind": surface_kind},
            )

        router_kind = "3d" if surface_kind == "3d" else ("2d" if surface_kind in ("1d", "2d") else "custom_widget")

        def _on_camera_lock_changed(locked: bool) -> None:
            current = self._views.get(view_id)
            if current is None or current.surface is None:
                return
            handler = getattr(current.surface, "apply_camera_lock", None)
            if callable(handler):
                handler(locked)

        router = InputRouter(
            view_id,
            surface_kind=router_kind,
            on_camera_lock_changed=_on_camera_lock_changed,
            logger=self._logger,
        )
        router.set_page_id(page_id)
        controller = CanvasViewController(
            view_id=view_id,
            page=page,
            provider=provider,
            surface_kind=surface_kind,
            host=host,
            surface=surface,
            controller=companion,
            mapper=surface,
            owner_plugin_id=owner_plugin_id,
            dispatch_callback=self._dispatch_for_view,
            theme_name=self._theme_name,
        )
        attached = _AttachedView(
            view_id=view_id,
            page=page,
            provider=provider,
            surface_kind=surface_kind,
            controller=controller,
            host=host,
            surface=surface,
            router=router,
            parent_widget=parent_widget,
        )
        self._views[view_id] = attached
        # 此后由 detach_view 成组释放控制器、图层、缓存、监听和协调器。
        rollback.pop_all()
        rollback.callback(self._rollback_mount, attached)
        self._install_curve_zoom_listener(attached)
        self._invalidate_view_display_cache(view_id)
        self._view_request_tokens.pop(view_id, None)
        self._view_request_token_seq += 1
        self._view_request_tokens[view_id] = self._view_request_token_seq
        self._ensure_refresh_coordinator(attached)
        if getattr(surface, "native_backend", False):
            host.attach_native_overlay_frame()
        if surface is not None:
            set_sink = getattr(surface, "set_event_sink", None)
            if callable(set_sink):
                try:
                    set_sink(
                        self._dispatch_for_view,
                        lambda vid=view_id: self._handle_escape(vid),
                    )
                except Exception:
                    self._logger.exception("渲染面输入桥接安装失败（view_id=%s）", view_id)
            set_context_sink = getattr(surface, "set_context_menu_sink", None)
            if callable(set_context_sink):
                try:
                    set_context_sink(
                        lambda vid, global_pos, viewport_xy: self.open_context_menu(
                            vid, global_pos, viewport_xy
                        )
                    )
                except Exception:
                    self._logger.exception("渲染面右键菜单桥接安装失败（view_id=%s）", view_id)
            set_quality = getattr(surface, "set_quality_config", None)
            if callable(set_quality):
                try:
                    set_quality(None if self._quality_config is None else dict(self._quality_config))
                except Exception:
                    self._logger.debug("渲染面应用 3D 渲染质量失败（view_id=%s）", view_id, exc_info=True)
        elif companion is not None:
            self._wire_custom_page_tool_channel(view_id, companion)
        controller.on_theme_changed(self._theme_name)
        if surface is not None:
            if not self._render_builtin_model(attached):
                error = attached.render_error
                raise ContractError(
                    ErrorCode.SURFACE_UNAVAILABLE,
                    f"视图首帧绘制失败：{error or '没有有效的渲染模型'}",
                    details={"view_id": view_id, "page_id": page_id},
                ) from error
        else:
            self._sync_slice_locator(attached)
            self._on_overlays_changed(view_id)
        if self._views.get(view_id) is not attached:
            raise ContractError(ErrorCode.SURFACE_UNAVAILABLE, "挂载时视图已关闭或换页。")
        return _PageViewControllerProjection(controller)

    def _render_builtin_model(
        self, attached: _AttachedView, *, refresh_ctx: Optional[_RefreshContext] = None
    ) -> bool:
        attached.render_error = None
        controller = attached.controller
        if controller is not None:
            controller.render_error = None
        surface = attached.surface
        if surface is None:
            return False
        provider = attached.provider
        compute = getattr(provider, "compute_render_model", None)
        if not callable(compute):
            return False
        view_id = str(attached.view_id)
        data_service = None
        try:
            data_service = self._ctx.get_service(CORE_DATA, required=False)
        except Exception:
            data_service = None
        quality = str(
            (getattr(refresh_ctx, "quality", "exact") if refresh_ctx is not None else "exact")
            or "exact"
        )
        display_only = (
            bool(getattr(refresh_ctx, "display_only", False))
            if refresh_ctx is not None
            else False
        )
        use_replay = False
        replay_snapshot = None
        if refresh_ctx is not None and (display_only or quality == "preview"):
            entry = self._view_display_cache.get(view_id)
            valid_entry = self._display_cache_valid(entry, attached)
            if display_only:
                if valid_entry:
                    use_replay = True
                    replay_snapshot = entry.get("snapshot")
                elif (
                    isinstance(entry, Mapping)
                    and entry.get("snapshot") is not None
                    and entry.get("page_id") == str(getattr(attached.page, "page_id", "") or "")
                    and entry.get("source_id") == self._page_source_id(attached.page)
                    and entry.get("denoise_signature") != self._page_denoise_signature(attached.page)
                ):
                    # 去噪流水线变化导致旧快照作废：重抓最新去噪数据，绝不回放未去噪旧缓存
                    use_replay = False
                else:
                    # display_only 严禁调用 capture_view_data：无缓存时丢弃本次刷新。
                    self._bump_refresh_count("dropped_no_cache")
                    return False
            elif valid_entry and entry.get("data_signature") == (
                self._page_data_signature(attached.page),
                self._page_denoise_signature(attached.page),
            ):
                # 预览且数据相关参数未变：回放缓存快照，只重算显示映射（G3-030）。
                use_replay = True
                replay_snapshot = entry.get("snapshot")
        captured: List[Any] = []
        proxy: Any = None
        if data_service is not None:
            if use_replay:
                proxy = _CanvasDataCaptureProxy(
                    data_service, replay=replay_snapshot, replay_enabled=True
                )
                proxy.by_request = entry.get("by_request", {})
                self._bump_refresh_count("snapshot_replays")
            else:
                def _record_capture(snapshot: Any, _page_id: Any = None, _scope: Any = None) -> None:
                    captured.append(snapshot)
                    self._bump_refresh_count("captures")

                proxy = _CanvasDataCaptureProxy(data_service, on_capture=_record_capture)
        data_arg = proxy if proxy is not None else data_service
        try:
            prepared_model = refresh_ctx.prepared_model if refresh_ctx is not None else None
            if prepared_model is not None:
                model = prepared_model
            else:
                # 旧页型在计算中按自身 page_id 取输入，应收到绑定源的帧，避免重复应用页变换。
                with page_input_scope(attached.page.page_id):
                    model = compute(attached.page, data_arg, _SimpleCancelToken())
        except CoreServiceFatalError as exc:
            if refresh_ctx is not None:
                valid, reason = self._refresh_request_state(view_id, refresh_ctx)
                if not valid:
                    self._bump_refresh_count("dropped_closed" if reason == "closed" else "dropped_stale")
                    return False
            attached.render_error = exc
            if controller is not None:
                controller.render_error = exc
            raise
        except Exception as exc:
            if refresh_ctx is not None:
                valid, reason = self._refresh_request_state(view_id, refresh_ctx)
                if not valid:
                    self._bump_refresh_count("dropped_closed" if reason == "closed" else "dropped_stale")
                    return False
            attached.render_error = exc
            if controller is not None:
                controller.render_error = exc
            self._logger.exception(
                "页面渲染模型计算失败（view_id=%s, page_kind=%s）",
                attached.view_id,
                getattr(attached.page, "page_kind", ""),
            )
            return False
        if self._views.get(view_id) is not attached:
            self._bump_refresh_count("dropped_closed")
            return False
        if model is None:
            return False
        model = self._apply_page_denoise_model(attached.page, model)
        if refresh_ctx is not None:
            valid, reason = self._refresh_request_state(view_id, refresh_ctx)
            if not valid:
                # 过期门控（G3-029）：不绘制、不报错、不发布 view_rendered。
                self._bump_refresh_count("dropped_closed" if reason == "closed" else "dropped_stale")
                return False
        if isinstance(surface, BuiltinSurface2D) and isinstance(model, DataSnapshot) and model.kind is DataKind.MAP_2D:
            source_id = getattr(attached.page, "source_id", None) or model.source_id
            data = self._data_service()
            surface.drawing_lengths = drawing_lengths(data, source_id)
            if surface.drawing_lengths is not None:
                aspect = map_aspect(data, source_id, model.axes, lengths=surface.drawing_lengths)
                if aspect is not None:
                    model = replace(model, metadata={**(model.metadata or {}), "drawing_aspect": aspect})
        if isinstance(model, DataSnapshot):
            params = self._page_params_for(attached.page)
            if "display_smoothing" in params:
                from bandscope.core.display_style import normalize_display_smoothing

                desired_smoothing = normalize_display_smoothing(params.get("display_smoothing"))
                existing_meta = dict(model.metadata) if isinstance(model.metadata, Mapping) else {}
                if existing_meta.get("display_smoothing") != desired_smoothing:
                    existing_meta["display_smoothing"] = desired_smoothing
                    model = replace(model, metadata=existing_meta)
        if isinstance(surface, BuiltinSurface3D) and isinstance(model, DataSnapshot):
            # 第 3 阶段 G3-008：页面参数 e_flipped 经既有页面参数 → 渲染模型 → 3D
            # 渲染面路径送达；3D 只把它当作相机翻转期望状态，不改动体素与轴数组。
            params = self._page_params_for(attached.page)
            if "e_flipped" in params:
                desired_flip = bool(params.get("e_flipped"))
                if bool(getattr(model, "e_flipped", False)) != desired_flip:
                    aligned_metadata = dict(model.metadata) if isinstance(model.metadata, Mapping) else {}
                    aligned_metadata["e_flipped"] = desired_flip
                    model = replace(
                        model,
                        e_flipped=desired_flip,
                        metadata=aligned_metadata,
                    )
        metadata = getattr(model, "metadata", None)
        display_fields = None
        if isinstance(metadata, Mapping):
            display_fields = metadata.get("enhancement") or metadata.get("local_enhancement")
        if use_replay:
            entry = self._view_display_cache.get(view_id)
            if isinstance(entry, dict):
                entry["display_fields"] = display_fields
                # 只在同一缓存快照连续预览时复用通道。裁剪或旋转生成的新数组不共用。
                entry["preview_fields"] = (
                    display_fields if prepared_model is not None
                    and model.array is entry["snapshot"].array else None
                )
        else:
            raw_snapshot = captured[-1] if captured else model
            self._cache_display_snapshot(view_id, attached, raw_snapshot, display_fields)
            # A rotated single-plane model needs both displayed and source scopes.
            if proxy is not None and len(proxy.by_request) > 1 and raw_snapshot is not None:
                self._view_display_cache[view_id]["by_request"] = proxy.by_request
        page_id = str(getattr(attached.page, "page_id", "") or "")
        self._begin_surface_batch(surface, quality=quality)
        try:
            page_context = getattr(surface, "set_page_context", None)
            if callable(page_context):
                try:
                    page_context(page_id)
                except Exception:
                    self._logger.debug(
                        "渲染面页面上下文更新失败（view_id=%s）", attached.view_id, exc_info=True
                    )
            if isinstance(surface, BuiltinSurface3D) and not bool(
                getattr(attached, "inherit_camera_consumed", False)
            ):
                inherit_snapshot = self._page_params_for(attached.page).get("inherit_camera_from")
                if not isinstance(inherit_snapshot, Mapping) and isinstance(metadata, Mapping):
                    inherit_snapshot = metadata.get("inherit_camera_from")
                if isinstance(inherit_snapshot, Mapping):
                    setter = getattr(surface, "set_inherit_camera_snapshot", None)
                    if callable(setter):
                        setter(dict(inherit_snapshot))
                    attached.inherit_camera_consumed = True
            try:
                rotation_preview = quality == "preview" and refresh_ctx.cause == "rotation_drag"
                if (rotation_preview and isinstance(surface, BuiltinSurface2D)
                        and isinstance(model, DataSnapshot) and model.kind is DataKind.MAP_2D):
                    surface.render_map_snapshot(model, rotation_preview=True)
                else:
                    surface.set_render_model(model)
            except CoreServiceFatalError as exc:
                attached.render_error = exc
                if controller is not None:
                    controller.render_error = exc
                raise
            except Exception as exc:
                attached.render_error = exc
                if controller is not None:
                    controller.render_error = exc
                self._logger.exception(
                    "页面渲染模型应用到渲染面失败（view_id=%s）", attached.view_id
                )
                return False
            if self._views.get(view_id) is not attached:
                self._bump_refresh_count("dropped_closed")
                return False
            if isinstance(surface, BuiltinSurface3D):
                self._apply_volume_multiplier(attached)
                self._volume_events.after_render(attached)
            # The locator rebuilds the complete volume. Sync it once on release.
            if not rotation_preview:
                self._sync_slice_locator(attached)
            self._on_overlays_changed(attached.view_id)
            self._publish_topic(
                CANVAS_VIEW_RENDERED_TOPIC,
                {
                    "view_id": attached.view_id,
                    "page_id": page_id,
                    "view_kind": self._context_view_kind(attached),
                },
            )
        finally:
            self._end_surface_batch(surface)
        return True

    def _publish_camera_changed(self, view_id: str, pose: Mapping[str, Any]) -> None:
        if not isinstance(pose, Mapping):
            return
        self._publish_topic(
            CANVAS_CAMERA_CHANGED_TOPIC,
            {"view_id": str(view_id), "pose": dict(pose)},
        )

    def _on_surface_camera_changed(
        self, view_id: str, pose: Mapping[str, Any], *, source_surface: Any = None
    ) -> None:
        """相机 sink（G3-004）：仅聚焦且页面与视图当前绑定一致时回读卡片。"""
        if self._closed or not isinstance(pose, Mapping):
            return
        attached = self._views.get(str(view_id))
        if attached is None or not bool(getattr(attached, "focused", False)):
            return
        surface = attached.surface
        if source_surface is not None and surface is not source_surface:
            return
        attached_page_id = str(getattr(attached.page, "page_id", "") or "")
        surface_page_id = str(getattr(surface, "_page_id", "") or "")
        if not attached_page_id or surface_page_id != attached_page_id:
            return
        self._publish_camera_changed(str(view_id), pose)

    def view_camera_pose(self, view_id: str) -> Optional[Dict[str, float]]:
        """读取指定视图的当前相机位姿（只读查询辅助）。"""
        attached = self._attached(view_id)
        if attached is None or attached.surface is None:
            return None
        reader = getattr(attached.surface, "read_camera_pose", None)
        if not callable(reader):
            return None
        try:
            pose = reader()
        except Exception:
            return None
        return dict(pose) if isinstance(pose, Mapping) else None

    def capture_camera_snapshot(self, view_id: str) -> Optional[Dict[str, Any]]:
        """捕获 3D 视图的相机快照（位姿/投影，以及可用的镜头视角与裁剪范围）。

        供 3D 裁剪子页继承（G4-008）与出版快照冻结真实相机（G5-028）。
        """
        attached = self._attached(view_id)
        if attached is None or attached.surface is None:
            return None
        capturer = getattr(attached.surface, "camera_snapshot", None)
        if not callable(capturer):
            return None
        try:
            snapshot = capturer()
        except Exception:
            return None
        return dict(snapshot) if isinstance(snapshot, Mapping) else None

    def view_camera_lens(self, view_id: str) -> Optional[Dict[str, Any]]:
        """读取指定 3D 视图的实时镜头视角与裁剪范围（只读）。

        返回 ``{"view_angle": float, "clipping_range": (near, far)}``（相机不支持或
        无效的键会被省略）；非 3D 视图或未挂载时返回 None。
        """
        attached = self._attached(view_id)
        if attached is None or attached.surface is None:
            return None
        reader = getattr(attached.surface, "camera_lens", None)
        if callable(reader):
            try:
                lens = reader()
            except Exception:
                lens = None
            if isinstance(lens, Mapping) and lens:
                result: Dict[str, Any] = {}
                if lens.get("view_angle") is not None:
                    try:
                        result["view_angle"] = float(lens["view_angle"])
                    except (TypeError, ValueError):
                        pass
                if lens.get("clipping_range") is not None:
                    try:
                        values = tuple(float(value) for value in lens["clipping_range"])
                        if len(values) == 2:
                            result["clipping_range"] = values
                    except (TypeError, ValueError):
                        pass
                return result or None
        snapshot = self.capture_camera_snapshot(view_id)
        if not isinstance(snapshot, Mapping):
            return None
        result = {}
        if snapshot.get("view_angle") is not None:
            try:
                result["view_angle"] = float(snapshot["view_angle"])
            except (TypeError, ValueError):
                pass
        if snapshot.get("clipping_range") is not None:
            try:
                values = tuple(float(value) for value in snapshot["clipping_range"])
                if len(values) == 2:
                    result["clipping_range"] = values
            except (TypeError, ValueError):
                pass
        return result or None

    @staticmethod
    def _camera_pose_values(pose: Any) -> Optional[Dict[str, float]]:
        if not isinstance(pose, Mapping):
            return None
        try:
            values = {
                key: float(pose[key])
                for key in ("azimuth", "elevation", "roll", "distance")
                if pose.get(key) is not None
            }
        except (TypeError, ValueError):
            return None
        if len(values) != 4:
            return None
        return values

    @classmethod
    def _camera_poses_equal(cls, left: Any, right: Any) -> bool:
        left_values = cls._camera_pose_values(left)
        right_values = cls._camera_pose_values(right)
        if left_values is None or right_values is None:
            return False
        return all(
            abs(float(left_values[key]) - float(right_values[key])) <= 1e-6
            for key in ("azimuth", "elevation", "roll", "distance")
        )

    def _persist_view_camera(self, attached: Any, page: Any = None) -> bool:
        """把视图当前相机位姿写回页面参数（G3-005）：不做整页重算（recompute=False）。"""
        if self._closed or self._persisting_camera:
            return False
        surface = getattr(attached, "surface", None)
        reader = getattr(surface, "read_camera_pose", None)
        if not callable(reader):
            return False
        try:
            pose = reader()
        except Exception:
            return False
        normalized = self._camera_pose_values(pose)
        if normalized is None:
            return False
        target_page = page if page is not None else getattr(attached, "page", None)
        page_id = str(getattr(target_page, "page_id", "") or "")
        if not page_id:
            return False
        workspace = self._workspace_service()
        latest_page = target_page
        getter = getattr(workspace, "get_page", None) if workspace is not None else None
        if callable(getter):
            try:
                fetched = getter(page_id)
                if fetched is not None:
                    latest_page = fetched
            except Exception:
                pass
        existing = self._page_params_for(latest_page).get("camera_pose")
        if self._camera_poses_equal(existing, normalized):
            return False
        updater = getattr(workspace, "update_page_params", None) if workspace is not None else None
        if not callable(updater):
            return False
        self._persisting_camera = True
        try:
            updater(page_id, {"camera_pose": dict(normalized)}, recompute=False)
            return True
        except Exception:
            self._logger.debug("相机位姿写回页面参数失败（page_id=%s）", page_id, exc_info=True)
            return False
        finally:
            self._persisting_camera = False

    # ---- 叠加层 -------------------------------------------------------
    @staticmethod
    def _page_companion_controller(attached: Any) -> Any:
        """返回自定义页的伴随控制器；内置渲染面视图返回 None。"""
        if attached is None or getattr(attached, "surface", None) is not None:
            return None
        wrapper = getattr(attached, "controller", None)
        return getattr(wrapper, "controller", None)

    @classmethod
    def _mapping_target(cls, attached: Any) -> Any:
        """坐标映射来源：内置渲染面优先，自定义页回退到控制器。"""
        if attached is None:
            return None
        surface = getattr(attached, "surface", None)
        if surface is not None:
            return surface
        return cls._page_companion_controller(attached)

    @classmethod
    def _pointer_mapping_for(cls, attached: Any) -> Any:
        """仅当目标实现视口↔数据映射钩子时启用映射与命中判定。"""
        target = cls._mapping_target(attached)
        if target is None:
            return None
        if callable(getattr(target, "map_viewport_to_data", None)) or callable(
            getattr(target, "map_data_to_viewport", None)
        ):
            return target
        return None

    def _custom_overlay_target(self, attached: Any) -> Any:
        companion = self._page_companion_controller(attached)
        if companion is None:
            return None
        handler = getattr(companion, "set_overlay_items", None)
        return companion if callable(handler) else None

    def _on_overlays_changed(self, view_id: str) -> None:
        attached = self._views.get(str(view_id))
        if attached is None:
            return
        target = attached.surface
        handler = getattr(target, "set_overlay_items", None) if target is not None else None
        if not callable(handler):
            target = self._custom_overlay_target(attached)
            handler = getattr(target, "set_overlay_items", None) if target is not None else None
        if not callable(handler):
            return
        try:
            handler(self._overlays.overlays(str(view_id)))
        except Exception:
            self._logger.exception("叠加层应用到渲染面失败（view_id=%s）", view_id)

    # ---- 体渲染显示钩子 -----------------------------------------------
    def _volume_hooks(self) -> Tuple[Any, ...]:
        try:
            return tuple(self._ctx.contributions(EXT_VOLUME_DISPLAY_HOOKS))
        except Exception:
            return ()

    def _combined_opacity_multiplier(
        self,
        energy_values: np.ndarray,
        display_range: Tuple[float, float],
        *,
        page_id: str = "",
        view_id: str = "",
        axis: Optional[Mapping[str, Any]] = None,
    ) -> Optional[np.ndarray]:
        hooks = self._volume_hooks()
        if not hooks:
            return None
        energy = np.asarray(energy_values, dtype=np.float64).reshape(-1)
        product = np.ones((int(energy.size),), dtype=np.float64)
        used = False
        axis_metadata = dict(axis) if isinstance(axis, Mapping) else None
        for hook in hooks:
            if any(hook is suppressed for suppressed in self._suppressed_hooks):
                continue
            result = None
            rich_callback = getattr(hook, "energy_opacity_multiplier_for", None)
            if callable(rich_callback):
                try:
                    result = rich_callback(
                        energy.copy(),
                        display_range,
                        page_id=str(page_id or ""),
                        view_id=str(view_id or ""),
                        axis=dict(axis_metadata) if axis_metadata is not None else None,
                    )
                except Exception:
                    self._logger.exception(
                        "体渲染显示钩子富回调执行失败（hook_id=%s），回退到基础回调",
                        getattr(hook, "hook_id", "?"),
                    )
                    result = None
            if result is None:
                callback = getattr(hook, "energy_opacity_multiplier", None)
                if not callable(callback):
                    continue
                try:
                    result = callback(energy.copy(), display_range)
                except Exception:
                    self._logger.exception(
                        "体渲染显示钩子执行失败（hook_id=%s），本轮跳过",
                        getattr(hook, "hook_id", "?"),
                    )
                    continue
            try:
                multiplier = np.asarray(result, dtype=np.float64).reshape(-1)
            except Exception:
                continue
            if multiplier.size != int(energy.size):
                self._logger.warning(
                    "体渲染显示钩子倍率长度不匹配（hook_id=%s）：%s != %s",
                    getattr(hook, "hook_id", "?"),
                    multiplier.size,
                    energy.size,
                )
                continue
            if not bool(np.all(np.isfinite(multiplier))):
                self._logger.warning(
                    "体渲染显示钩子返回非有限值（hook_id=%s），本轮跳过",
                    getattr(hook, "hook_id", "?"),
                )
                continue
            product *= np.clip(multiplier, 0.0, None)
            used = True
        if not used:
            return None
        return product

    @staticmethod
    def _energy_axis_source(values: Any) -> str:
        try:
            array = np.asarray(values, dtype=np.float64).reshape(-1)
        except Exception:
            return "index"
        if array.size == 0:
            return "index"
        forward = np.arange(array.size, dtype=np.float64)
        if bool(np.allclose(array, forward) or np.allclose(array, forward[::-1])):
            return "index"
        return "file"

    def _volume_axis_metadata(
        self, attached: _AttachedView, surface: Any, energy: np.ndarray
    ) -> Dict[str, Any]:
        snapshot = getattr(surface, "_snapshot", None)
        axes = tuple(getattr(snapshot, "axes", ()) or ())
        axis = None
        for candidate in axes:
            role = str(getattr(candidate, "role", "") or "").strip().upper()
            if role == "E":
                axis = candidate
                break
        if axis is None and len(axes) >= 3:
            axis = axes[2]
        unit = str(getattr(axis, "unit", "") or "") if axis is not None else ""
        label = str(getattr(axis, "label", "") or "") if axis is not None else ""
        values = getattr(axis, "values", None) if axis is not None else None
        source_values = values if values is not None else energy
        low = float(np.min(energy))
        high = float(np.max(energy))
        return {
            "unit": unit,
            "label": label,
            "source": self._energy_axis_source(source_values),
            "roi": (low, high),
        }

    def _apply_volume_multiplier(self, attached: _AttachedView) -> None:
        surface = attached.surface
        if not isinstance(surface, BuiltinSurface3D):
            return
        energy = surface.geometry.energy_values
        if energy is None:
            surface.set_opacity_multiplier(None)
            return
        display_range = (float(np.min(energy)), float(np.max(energy)))
        snapshot = getattr(surface, "_snapshot", None)
        page = getattr(attached, "page", None)
        page_id = str(
            getattr(page, "page_id", "") or getattr(snapshot, "page_id", "") or ""
        )
        view_id = str(
            getattr(attached, "view_id", "") or getattr(snapshot, "view_id", "") or ""
        )
        axis = self._volume_axis_metadata(attached, surface, energy)
        multiplier = self._combined_opacity_multiplier(
            energy,
            display_range,
            page_id=page_id,
            view_id=view_id,
            axis=axis,
        )
        surface.set_opacity_multiplier(multiplier)

    # ---- 体事件抽样点数（按插件可选请求，默认 60000） -----------------
    def set_volume_event_point_limit(self, plugin_id: str, count: Optional[int]) -> None:
        """可选扩展：插件请求体数据事件的抽样目标点数；不影响未请求的插件。"""
        key = str(plugin_id or "").strip()
        if not key:
            return
        if count is None:
            self._volume_event_point_limits.pop(key, None)
            return
        try:
            value = int(count)
        except (TypeError, ValueError):
            return
        if value <= 0:
            self._volume_event_point_limits.pop(key, None)
            return
        self._volume_event_point_limits[key] = value

    def clear_volume_event_point_limit(self, plugin_id: str) -> None:
        self._volume_event_point_limits.pop(str(plugin_id or "").strip(), None)

    def volume_event_point_limit(self) -> Optional[int]:
        if not self._volume_event_point_limits:
            return None
        return max(self._volume_event_point_limits.values())

    def refresh_volume_display(self) -> int:
        """按当前 `ext.volume_display_hooks` 重新计算所有 3D 视图的不透明度倍率。"""
        count = 0
        for attached in list(self._views.values()):
            if isinstance(attached.surface, BuiltinSurface3D):
                self._apply_volume_multiplier(attached)
                count += 1
        return count

    # ---- ICanvasService：坐标与采样 -----------------------------------
    def _attached(self, view_id: Any) -> Optional[_AttachedView]:
        return self._views.get(str(view_id))

    def map_2d_viewport_to_data(self, view_id: str, vx: float, vy: float):
        attached = self._attached(view_id)
        target = self._mapping_target(attached)
        if target is None:
            return None
        mapper = getattr(target, "map_viewport_to_data", None)
        if not callable(mapper):
            return None
        try:
            return mapper(float(vx), float(vy))
        except Exception:
            return None

    def map_2d_data_to_viewport(self, view_id: str, x: float, y: float):
        attached = self._attached(view_id)
        target = self._mapping_target(attached)
        if target is None:
            return None
        mapper = getattr(target, "map_data_to_viewport", None)
        if not callable(mapper):
            return None
        try:
            return mapper(float(x), float(y))
        except Exception:
            return None

    def _geometry_for(self, view_id: Any):
        attached = self._attached(view_id)
        if attached is None or attached.surface is None:
            return None
        geometry = getattr(attached.surface, "geometry", None)
        if geometry is not None:
            return geometry
        if hasattr(attached.surface, "pick_ray") and hasattr(attached.surface, "map_world_to_data"):
            return attached.surface
        return None

    def pick_3d_ray(self, view_id: str, vx: float, vy: float) -> RaySegment3D:
        geometry = self._geometry_for(view_id)
        if geometry is None:
            raise ContractError(
                ErrorCode.SURFACE_UNAVAILABLE,
                f"视图 {view_id!r} 没有可用的 3D 渲染面",
                details={"view_id": view_id},
            )
        return geometry.pick_ray((float(vx), float(vy)))

    def sample_volume_along_ray(
        self,
        view_id: str,
        ray: RaySegment3D,
        *,
        samples: int = 256,
        scope: str = "displayed_current",
    ) -> RayProfile3D:
        geometry = self._geometry_for(view_id)
        if geometry is None:
            raise ContractError(
                ErrorCode.SURFACE_UNAVAILABLE,
                f"视图 {view_id!r} 没有可用的 3D 渲染面",
                details={"view_id": view_id},
            )
        if isinstance(samples, bool) or not isinstance(samples, (int, np.integer)) or int(samples) <= 0:
            raise ContractError(ErrorCode.INVALID_PARAMS, "samples 必须是正整数")
        try:
            return sample_display_profile(geometry, str(view_id), ray, samples=int(samples), scope=scope)
        except ValueError as exc:
            raise ContractError(ErrorCode.INVALID_PARAMS, str(exc)) from exc

    def map_3d_world_to_data(self, view_id: str, xyz: Tuple[float, float, float]):
        geometry = self._geometry_for(view_id)
        if geometry is None:
            return None
        try:
            return geometry.map_world_to_data(xyz)
        except Exception:
            return None

    def map_3d_data_to_world(self, view_id: str, data_xyz: Tuple[float, float, float]):
        geometry = self._geometry_for(view_id)
        if geometry is None:
            return None
        try:
            return geometry.map_data_to_world(data_xyz)
        except Exception:
            return None

    def map_3d_world_to_display(self, view_id: str, xyz: Tuple[float, float, float]):
        geometry = self._geometry_for(view_id)
        if geometry is None:
            return None
        try:
            return geometry.map_world_to_display(xyz)
        except Exception:
            return None

    # ---- ICanvasService：工具与路由 -----------------------------------
    def _find_tool_provider(self, tool_id: str) -> Any:
        try:
            contributions = tuple(self._ctx.contributions(EXT_CANVAS_TOOLS))
        except Exception:
            return None
        for provider in contributions:
            if getattr(provider, "tool_id", None) == tool_id:
                return provider
        return None

    @staticmethod
    def _router_tool_id(attached: Any) -> str:
        router = getattr(attached, "router", None)
        tool = getattr(router, "active_tool", None)
        return str(getattr(tool, "tool_id", "") or "")

    def _publish_tool_changed(self, view_id: str, tool_id: str, active: bool) -> None:
        self._publish_topic(
            EVENT_CANVAS_TOOL_CHANGED,
            {"view_id": str(view_id), "tool_id": str(tool_id or ""), "active": bool(active)},
        )

    @staticmethod
    def _sync_tool_cursor(attached: Any) -> None:
        router = getattr(attached, "router", None)
        tool = getattr(router, "active_tool", None) if router is not None else None
        shape = getattr(tool, "cursor_shape", None) if tool is not None else None
        surface = getattr(attached, "surface", None)
        setter = getattr(surface, "set_tool_cursor", None) if surface is not None else None
        if callable(setter):
            try:
                setter(shape)
            except Exception:
                pass
            return
        if surface is not None:
            return
        # 自定义页：只有接入工具通道（实现 set_pointer_sink）的控制器才同步工具光标；
        # 未实现钩子的控制器保持原有行为，控件光标不动。退出时恢复进入前的光标。
        wrapper = getattr(attached, "controller", None)
        companion = getattr(wrapper, "controller", None)
        if not callable(getattr(companion, "set_pointer_sink", None)):
            return
        widget = None
        getter = getattr(companion, "widget", None) if companion is not None else None
        if callable(getter):
            try:
                widget = getter()
            except Exception:
                widget = None
        if not isinstance(widget, QWidget):
            return
        try:
            from PyQt5.QtCore import Qt as QtCore

            mapping = {
                "cross": QtCore.CrossCursor,
                "crosshair": QtCore.CrossCursor,
                "hand": QtCore.OpenHandCursor,
                "pointer": QtCore.PointingHandCursor,
                "move": QtCore.SizeAllCursor,
            }
            if isinstance(shape, str):
                qt_cursor = mapping.get(shape.strip().lower())
            else:
                qt_cursor = shape
            if qt_cursor is not None:
                if not getattr(attached, "tool_cursor_applied", False):
                    attached.tool_cursor_saved = widget.cursor()
                widget.setCursor(qt_cursor)
                attached.tool_cursor_applied = True
            elif getattr(attached, "tool_cursor_applied", False):
                saved = getattr(attached, "tool_cursor_saved", None)
                if saved is not None:
                    widget.setCursor(saved)
                else:
                    widget.unsetCursor()
                attached.tool_cursor_applied = False
                attached.tool_cursor_saved = None
        except Exception:
            pass

    def _deactivate_router_tool(self, attached: Any, reason: str) -> None:
        previous = self._router_tool_id(attached)
        try:
            attached.router.deactivate(str(reason or "preempted"))
        except Exception:
            self._logger.exception("视图工具取消失败（view_id=%s）", getattr(attached, "view_id", "?"))
        self._sync_tool_cursor(attached)
        if previous and not self._router_tool_id(attached):
            self._publish_tool_changed(getattr(attached, "view_id", ""), previous, False)

    def activate_tool(self, view_id: str, tool_id: str) -> bool:
        attached = self._attached(view_id)
        if attached is None:
            return False
        provider = self._find_tool_provider(str(tool_id))
        if provider is None:
            return False
        tool = getattr(provider, "tool", None)
        if tool is None:
            return False
        previous_id = self._router_tool_id(attached)
        owner = (
            str(getattr(provider, "owner_plugin_id", "") or "")
            or str(getattr(tool, "owner_plugin_id", "") or "")
            or current_caller_plugin_id()
            or attached.router.owner_plugin_id
        )
        try:
            attached.router.set_tool(tool, provider=provider, owner_plugin_id=owner)
        except Exception:
            self._logger.exception("激活工具失败（view_id=%s, tool_id=%s）", view_id, tool_id)
            return False
        self._sync_tool_cursor(attached)
        active_tool = attached.router.active_tool
        ok = active_tool is tool
        active_id = str(getattr(active_tool, "tool_id", "") or "")
        if previous_id and (not ok or active_id != previous_id):
            self._publish_tool_changed(attached.view_id, previous_id, False)
        if ok and active_id != previous_id:
            self._publish_tool_changed(attached.view_id, active_id, True)
        return ok

    def deactivate_tool(self, view_id: str, *, reason: str) -> None:
        attached = self._attached(view_id)
        if attached is None:
            return
        self._deactivate_router_tool(attached, str(reason or "preempted"))

    def _tool_escape_holders(self, attached: Any) -> List[Any]:
        router = getattr(attached, "router", None)
        tool = getattr(router, "active_tool", None)
        provider = getattr(router, "provider", None)
        holders: List[Any] = []
        for candidate in (
            tool,
            provider,
            getattr(provider, "manager", None),
            getattr(tool, "manager", None),
        ):
            if candidate is not None and not any(candidate is item for item in holders):
                holders.append(candidate)
        for holder in list(holders):
            try:
                values = tuple(vars(holder).values())
            except Exception:
                values = ()
            for value in values:
                if value is None or any(value is item for item in holders):
                    continue
                try:
                    if hasattr(value, "popup"):
                        holders.append(value)
                except Exception:
                    continue
        return holders

    def _handle_escape(self, view_id: str) -> bool:
        """Esc 两级退出（G4-004）：先关工具浮窗并保留工具，再停用工具；无工具不消费。"""
        attached = self._attached(view_id)
        if attached is None:
            return False
        router = getattr(attached, "router", None)
        if getattr(router, "active_tool", None) is None:
            return False
        holders = self._tool_escape_holders(attached)
        for holder in holders:
            for name in ("handle_escape", "on_escape"):
                handler = getattr(holder, name, None)
                if not callable(handler):
                    continue
                try:
                    try:
                        outcome = handler(str(attached.view_id))
                    except TypeError:
                        outcome = handler()
                except Exception:
                    self._logger.debug("工具 Esc 处理器失败", exc_info=True)
                    continue
                if isinstance(outcome, Mapping):
                    outcome = outcome.get("handled")
                if outcome is not None and bool(outcome):
                    return True
        for holder in holders:
            popup = getattr(holder, "popup", None)
            if popup is None:
                continue
            try:
                if popup.isVisible():
                    popup.hide()
                    return True
            except Exception:
                continue
        if getattr(router, "active_tool", None) is None:
            return True
        self.deactivate_tool(attached.view_id, reason="esc")
        return True

    def active_tool(self, view_id: str) -> Optional[CanvasTool]:
        attached = self._attached(view_id)
        if attached is None:
            return None
        return attached.router.active_tool

    def _wire_custom_page_tool_channel(self, view_id: str, companion: Any) -> None:
        """向实现 ``set_pointer_sink`` 钩子的自定义页控制器注入工具通道回调。"""
        installer = getattr(companion, "set_pointer_sink", None)
        if not callable(installer):
            return

        def dispatch(phase, button, modifiers, viewport_xy, wheel_delta=0.0, vid=view_id):
            return self._dispatch_custom_pointer(
                vid, phase, button, modifiers, viewport_xy, wheel_delta
            )

        def escape(vid=view_id):
            return self._handle_escape(vid)

        try:
            installer(dispatch, escape)
        except Exception:
            self._logger.exception("自定义页指针通道挂载失败（view_id=%s）", view_id)

    def _dispatch_custom_pointer(
        self,
        view_id: str,
        phase: str,
        button: str,
        modifiers: Any,
        viewport_xy: Tuple[float, float],
        wheel_delta: float = 0.0,
    ) -> EventAction:
        """把自定义页控制器转发的指针输入转成 ``PointerEvent2D`` 并路由给工具。"""
        if self._closed:
            return EventAction.PASS_THROUGH
        attached = self._attached(view_id)
        if attached is None:
            return EventAction.PASS_THROUGH
        router = getattr(attached, "router", None)
        if router is None or getattr(router, "active_tool", None) is None:
            # 自定义页没有相机手势；无活动工具时不派发，避免每次鼠标移动都做映射与命中判定。
            return EventAction.PASS_THROUGH
        try:
            vx, vy = float(viewport_xy[0]), float(viewport_xy[1])
        except Exception:
            vx, vy = 0.0, 0.0
        try:
            delta = float(wheel_delta or 0.0)
        except Exception:
            delta = 0.0
        event = PointerEvent2D(
            view_id=attached.view_id,
            page_id=str(getattr(attached.page, "page_id", "") or ""),
            phase=str(phase or "move"),
            button=str(button or "none"),
            modifiers=frozenset(str(item) for item in (modifiers or ())),
            viewport_xy=(vx, vy),
            data_xy=None,
            in_axes=False,
            pixel_tolerance_data=(0.0, 0.0),
            wheel_delta=delta,
        )
        return self._dispatch_for_view(attached.view_id, event)

    def _dispatch_for_view(self, view_id: str, event: Any) -> EventAction:
        attached = self._attached(view_id)
        if attached is None:
            return EventAction.PASS_THROUGH
        page = attached.page
        page_id = str(getattr(page, "page_id", "") or "")
        if isinstance(event, PointerEvent2D):
            changes: Dict[str, Any] = {}
            if not event.view_id:
                changes["view_id"] = attached.view_id
            if not event.page_id and page_id:
                changes["page_id"] = page_id
            pointer_data = event.data_xy
            tolerance = event.pixel_tolerance_data
            mapping = self._pointer_mapping_for(attached)
            # 自定义页控制器的钩子可能抛错：只对自定义页兜底，内置渲染面保持原有行为。
            guard_hooks = mapping is not None and attached.surface is None

            def _hook(fn: Any, *args: Any) -> Any:
                if not guard_hooks:
                    return fn(*args)
                try:
                    return fn(*args)
                except Exception:
                    self._logger.warning(
                        "自定义页工具通道钩子调用失败（view_id=%s, hook=%s）",
                        view_id,
                        getattr(fn, "__name__", "?"),
                        exc_info=True,
                    )
                    return None

            if mapping is not None:
                to_data = getattr(mapping, "map_viewport_to_data", None)
                if pointer_data is None and callable(to_data):
                    pointer_data = _hook(to_data, *event.viewport_xy)
                    changes["data_xy"] = pointer_data
                    changes["in_axes"] = bool(pointer_data is not None)
                tolerance_fn = getattr(mapping, "pixel_tolerance_data", None)
                if tuple(tolerance) == (0.0, 0.0) and callable(tolerance_fn):
                    tolerance = _hook(tolerance_fn, *event.viewport_xy)
                    if tolerance is None:
                        tolerance = (0.0, 0.0)
                    changes["pixel_tolerance_data"] = tolerance
            if event.hit_overlay_id is None and event.hit_handle_id is None and mapping is not None:
                mapper = getattr(mapping, "map_data_to_viewport", None)
                if callable(mapper):
                    try:
                        hit_overlay, hit_handle = self._overlays.hit_test_2d(
                            attached.view_id,
                            event.viewport_xy,
                            data_to_viewport=mapper,
                            pointer_data_xy=pointer_data,
                            tolerance_data=tolerance,
                        )
                    except Exception:
                        if not guard_hooks:
                            raise
                        self._logger.warning(
                            "自定义页叠加层命中判定失败（view_id=%s）", view_id, exc_info=True
                        )
                        hit_overlay, hit_handle = None, None
                    if hit_overlay is not None:
                        changes["hit_overlay_id"] = hit_overlay
                    if hit_handle is not None:
                        changes["hit_handle_id"] = hit_handle
            if (
                pointer_data is None
                and mapping is not None
                and (
                    changes.get("hit_handle_id") is not None
                    or event.hit_handle_id is not None
                    or attached.router.camera_locked
                )
            ):
                to_unconstrained = getattr(
                    mapping, "map_viewport_to_data_unconstrained", None
                )
                if callable(to_unconstrained):
                    unconstrained = _hook(to_unconstrained, *event.viewport_xy)
                    if unconstrained is not None:
                        changes["data_xy"] = unconstrained
            if changes:
                event = _replace_event(event, changes)
        elif isinstance(event, PointerEvent3D):
            changes = {}
            if not event.view_id:
                changes["view_id"] = attached.view_id
            if not event.page_id and page_id:
                changes["page_id"] = page_id
            geometry = self._geometry_for(attached.view_id)
            surface = attached.surface
            if (
                geometry is not None
                and event.hit_overlay_id is None
                and event.hit_handle_id is None
            ):
                data_to_world = (
                    getattr(geometry, "map_data_to_world_unbounded", None)
                    or getattr(geometry, "map_data_to_world", None)
                )
                data_to_display = (
                    getattr(surface, "map_data_to_display_unbounded", None)
                    or getattr(surface, "map_data_to_display", None)
                )
                hit_overlay, hit_handle, hit_world = self._overlays.hit_test_3d(
                    attached.view_id,
                    event.viewport_xy,
                    ray=event.ray,
                    data_to_world=data_to_world,
                    plane_boundary=getattr(geometry, "plane_boundary", None),
                    world_to_display=getattr(geometry, "map_world_to_display", None),
                    data_to_display=data_to_display,
                    handle_radius_px=getattr(surface, "handle_hit_radius_px", None),
                    point_depth=getattr(surface, "data_depth_from_camera", None),
                )
                if hit_overlay is not None:
                    changes["hit_overlay_id"] = hit_overlay
                if hit_handle is not None:
                    changes["hit_handle_id"] = hit_handle
                if event.hit_world_xyz is None:
                    if hit_world is not None:
                        changes["hit_world_xyz"] = hit_world
                    elif event.ray.entry_world is not None:
                        changes["hit_world_xyz"] = event.ray.entry_world
            if changes:
                event = _replace_event(event, changes)
            hover_setter = getattr(surface, "set_hovered_handle", None) if surface is not None else None
            if callable(hover_setter):
                if event.phase == "move" and event.button == "none" and not attached.router.camera_locked:
                    hover_setter(event.hit_handle_id)
                elif event.phase == "press" and event.hit_handle_id:
                    hover_setter(event.hit_handle_id)
                elif event.phase in ("release", "cancel"):
                    hover_setter(None)
        attached.last_event = event
        before_tool_id = self._router_tool_id(attached)
        action = attached.router.dispatch(event)
        after_tool_id = self._router_tool_id(attached)
        if before_tool_id != after_tool_id:
            self._sync_tool_cursor(attached)
            if before_tool_id:
                self._publish_tool_changed(attached.view_id, before_tool_id, False)
            if after_tool_id:
                self._publish_tool_changed(attached.view_id, after_tool_id, True)
        return action

    # ---- ICanvasService：视图生命周期 ---------------------------------
    def detach_view(self, view_id: str, *, reason: str = "") -> None:
        attached = self._views.pop(str(view_id), None)
        if attached is None:
            return
        view_key = str(attached.view_id)
        if attached.focused:
            self._publish_topic(CANVAS_FOCUSED_VIEW_CHANGED_TOPIC, {"view_id": ""})
        if self._curve_zoom_host(attached) is not None:
            self._publish_topic(
                CANVAS_CURVE_ZOOM_CHANGED_TOPIC,
                {"view_id": view_key, "detached": True, "snapshot": {"available": False}},
            )
        if str(reason or "") != "page_switched":
            # 视图真正关闭：丢弃该视图的坐标轴状态；同一视图内换页（page_switched）保留。
            self._view_axes_state.pop(view_key, None)
        self._persist_view_camera(attached)
        # 视图关闭：作废待处理预览 / 在途结果并释放该视图的协调器与显示缓存。
        pending = self._pending_previews.pop(view_key, None)
        if pending is not None:
            request, ctx = pending
            self._cleanup_refresh_context(view_key, request, ctx)
            self._bump_refresh_count("dropped_closed")
        self._drop_refresh_contexts_for_view(view_key)
        coordinator = getattr(attached, "refresh_coordinator", None)
        if coordinator is not None:
            try:
                coordinator.dispatch_requested.disconnect()
            except Exception:
                pass
            try:
                coordinator.shutdown()
            except Exception:
                pass
            try:
                coordinator.setParent(None)
                coordinator.deleteLater()
            except Exception:
                pass
            attached.refresh_coordinator = None
        self._view_request_tokens.pop(view_key, None)
        self._view_display_cache.pop(view_key, None)
        attached.event_refresh_page_token = None
        try:
            self._volume_events.forget_view(attached.view_id)
        except Exception:
            self._logger.exception("视图卸载时清理体积事件状态失败（view_id=%s）", attached.view_id)
        cancel_reason = str(reason or "view_closed")
        self._deactivate_router_tool(attached, cancel_reason)
        try:
            self._overlays.clear_view(attached.view_id)
        except Exception:
            self._logger.exception("视图卸载时清理叠加层失败（view_id=%s）", attached.view_id)
        host = self._curve_zoom_host(attached)
        clearer = getattr(host, "set_curve_zoom_listener", None) if host is not None else None
        if callable(clearer):
            try:
                clearer(None)
            except Exception:
                self._logger.debug(
                    "视图卸载时清理曲线缩放监听失败（view_id=%s）",
                    attached.view_id, exc_info=True,
                )
        try:
            attached.controller.dispose()
        except Exception:
            self._logger.exception("视图卸载时 dispose 控制器失败（view_id=%s）", attached.view_id)
        try:
            attached.host.hide()
            attached.host.setParent(None)
            attached.host.deleteLater()
        except Exception:
            pass

    def set_view_focused(self, view_id: str, focused: bool) -> None:
        attached = self._attached(view_id)
        if attached is None:
            return
        focused = bool(focused)
        if focused:
            workspace = self._workspace_service()
            active_view = getattr(workspace, "active_view", None)
            if callable(active_view):
                active = active_view()
                if active is None or str(active.view_id) != str(view_id):
                    # 聚焦由工作区统筹，禁止仅改单侧焦点把工具指向非当前页。
                    return
        previous_focused = self.focused_view_id() or ""
        if focused:
            # 同一时刻只允许一个聚焦视图，避免先挂载的旧视图滞留 focused=True 导致
            # focused_view_id() 返回过时视图。
            for other in tuple(self._views.values()):
                if other is not attached and bool(getattr(other, "focused", False)):
                    self.set_view_focused(other.view_id, False)
        if not focused:
            # 视图失焦前把当前相机位姿写回页面参数（G3-005，不触发整页重算）。
            self._persist_view_camera(attached)
        attached.focused = focused
        if not focused:
            self._deactivate_router_tool(attached, "view_unfocused")
        try:
            attached.controller.on_view_focus_changed(focused)
        except Exception:
            self._logger.exception("视图聚焦转发失败（view_id=%s）", attached.view_id)
        if focused and attached.surface is not None:
            self._sync_slice_locator(attached)
        current_focused = (
            str(attached.view_id) if focused else (self.focused_view_id() or "")
        )
        if current_focused != previous_focused:
            self._publish_topic(
                CANVAS_FOCUSED_VIEW_CHANGED_TOPIC, {"view_id": current_focused}
            )

    def attached_views(self) -> Sequence[str]:
        return tuple(self._views.keys())

    def refresh_view(self, view_id: str) -> None:
        """重算并重绘指定视图的渲染模型；未知视图静默返回。"""
        attached = self._attached(view_id)
        if attached is None:
            return
        if self._closed or self._ctx is None:
            return
        self._invalidate_view_display_cache(view_id)
        try:
            self.request_refresh(str(view_id), cause="legacy", quality="exact")
        except CoreServiceFatalError:
            self.detach_view(attached.view_id, reason="render_failed")
            raise

    # ---- 相机：重置 / 轻量位姿 / 切片定位器（3.x 契约）----------------
    def reset_view_camera(self, view_id: str) -> None:
        """重置该视图相机为默认等轴视角并重新取景（含裁剪范围）。"""
        attached = self._attached(view_id)
        if attached is None or attached.surface is None:
            return
        surface = attached.surface
        reset = getattr(surface, "reset_camera_to_default", None)
        if not callable(reset):
            return
        try:
            try:
                reset(notify=False)
            except TypeError:
                reset()
        except Exception:
            self._logger.debug("重置视图相机失败（view_id=%s）", view_id, exc_info=True)
            return
        pose = self.view_camera_pose(view_id)
        if isinstance(pose, Mapping):
            self._publish_camera_changed(str(view_id), pose)

    def set_view_camera_pose(
        self, view_id: str, pose: Mapping[str, Any]
    ) -> Optional[Dict[str, float]]:
        """轻量设置相机位姿：只改相机 + 裁剪范围 + 一次重绘 + 回读，不重算渲染模型。

        G3-006：显示控制卡片的相机提交走此路径；不会调用 ``compute_render_model``、
        不抓取数据、不重建体素。返回实际回读的相机位姿。
        """
        attached = self._attached(view_id)
        if attached is None or attached.surface is None:
            return None
        if not isinstance(pose, Mapping):
            return self.view_camera_pose(str(view_id))
        apply = getattr(attached.surface, "apply_camera_pose", None)
        if not callable(apply):
            return None
        try:
            result = apply(dict(pose))
        except Exception:
            self._logger.exception("轻量更新相机位姿失败（view_id=%s）", view_id)
            return None
        readback = result if isinstance(result, Mapping) else self.view_camera_pose(str(view_id))
        if not isinstance(readback, Mapping) or not readback:
            return None
        pose_dict = {str(key): float(value) for key, value in readback.items()}
        self._publish_camera_changed(str(view_id), pose_dict)
        return pose_dict

    @staticmethod
    def _slice_locator_widget(attached: _AttachedView) -> Any:
        surface = attached.surface
        if surface is None:
            return None
        host = getattr(surface, "_slice_locator_host", None)
        if host is not None:
            return getattr(host, "widget", None)
        getter = getattr(surface, "slice_locator", None)
        if callable(getter):
            try:
                return getter()
            except Exception:
                return None
        return None

    def toggle_slice_locator(self, view_id: str) -> bool:
        """切换该视图切片定位器的收起/展开状态，返回切换后的展开状态。"""
        attached = self._attached(view_id)
        if attached is None:
            return False
        widget = self._slice_locator_widget(attached)
        if widget is None:
            return False
        setter = getattr(widget, "set_collapsed", None)
        if not callable(setter):
            return False
        try:
            was_collapsed = bool(getattr(widget, "collapsed", False))
            setter(not was_collapsed)
            return not bool(getattr(widget, "collapsed", not was_collapsed))
        except Exception:
            self._logger.debug("切换切片定位器失败（view_id=%s）", view_id, exc_info=True)
            return False

    def slice_locator_toggle_hit(self, view_id: str, vx: float, vy: float) -> bool:
        """命中测试定位器的收起/展开按钮；命中并已处理时返回 True。"""
        attached = self._attached(view_id)
        if attached is None:
            return False
        widget = self._slice_locator_widget(attached)
        if widget is None:
            return False
        try:
            if not bool(widget.isVisible()):
                return False
        except Exception:
            return False
        from PyQt5.QtCore import QPoint
        from PyQt5.QtWidgets import QWidget

        try:
            point = QPoint(int(round(float(vx))), int(round(float(vy))))
        except (TypeError, ValueError):
            return False
        candidates: List[Any] = []
        try:
            candidates.append(widget.mapFromGlobal(point))
        except Exception:
            pass
        parent = widget.parentWidget()
        if isinstance(parent, QWidget):
            try:
                candidates.append(widget.mapFrom(parent, point))
            except Exception:
                pass
        for local in candidates:
            try:
                if not widget.rect().contains(local):
                    continue
                if widget.toggle_button_at(local):
                    return True
            except Exception:
                continue
        return False

    def capture_view_snapshot(self, view_id: str) -> Optional[DataSnapshot]:
        """返回该视图当前正在呈现的只读快照；未挂载或未渲染时返回 None。"""
        attached = self._attached(view_id)
        if attached is None or attached.surface is None:
            return None
        snapshot = getattr(attached.surface, "_snapshot", None)
        if isinstance(snapshot, DataSnapshot):
            return snapshot
        return None

    def render_metadata_for(self, view_id: str) -> Optional[Mapping[str, Any]]:
        """返回视图最近一次渲染模型的元数据（只读查询辅助）。"""
        attached = self._attached(view_id)
        if attached is None or attached.surface is None:
            return None
        snapshot = getattr(attached.surface, "_snapshot", None)
        metadata = getattr(snapshot, "metadata", None)
        return metadata if isinstance(metadata, Mapping) else None

    # ---- 页面更新 / 插件生命周期整合 ----------------------------------
    def notify_page_updated(self, page: Any, *, recompute: bool = True) -> int:
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id:
            return 0
        count = 0
        for attached in list(self._views.values()):
            current_page_id = str(getattr(attached.page, "page_id", "") or "")
            if current_page_id != page_id:
                continue
            old_source_id = self._page_source_id(attached.page)
            new_source_id = self._page_source_id(page)
            if new_source_id != old_source_id:
                # 换源前把旧页相机位姿写回页面参数（G3-005，不触发整页重算）。
                self._persist_view_camera(attached, page=attached.page)
            attached.page = page
            attached.router.set_page_id(page_id)
            try:
                attached.controller.on_page_updated(page)
            except Exception:
                self._logger.exception("页面更新转发失败（view_id=%s）", attached.view_id)
            if new_source_id != old_source_id:
                # 数据源切换：缓存作废、待处理刷新作废（G3-029）。
                self._invalidate_view_display_cache(attached.view_id)
                self._cancel_pending_view_refresh(attached.view_id, reason="stale")
                attached.event_refresh_page_token = None
            if attached.surface is not None and recompute:
                # 唯一刷新责任方（G3-031）：画布/协调器按最终页面参数统一出图。
                try:
                    self._request_refresh_internal(
                        attached.view_id,
                        cause="page_updated",
                        quality="exact",
                        page_id=page_id,
                        display_only=False,
                        explicit=False,
                        mark_event=True,
                    )
                except CoreServiceFatalError:
                    self.detach_view(attached.view_id, reason="render_failed")
                    raise
            elif attached.surface is not None:
                attached.event_refresh_page_token = None
                self._sync_slice_locator(attached)
            count += 1
        return count

    def release_owner(self, owner_plugin_id: str, *, preserve_views: bool = False) -> Dict[str, Any]:
        """按 owner 摘除所有叠加层、显示钩子与页面控制器（插件卸载/重载）。

        ``preserve_views=True`` 用于热重载过渡：保留该 owner 页面视图，交由
        ``reload_owner_views`` 完成状态迁移；普通停用仍会卸载对应视图。
        """
        owner = str(owner_plugin_id or "")
        if not owner:
            return {"owner_plugin_id": owner, "affected_views": [], "views_detached": 0, "tools_cancelled": 0}
        self._volume_event_point_limits.pop(owner, None)
        for hook in self._volume_hooks():
            if str(getattr(hook, "owner_plugin_id", "") or "") == owner:
                if not any(hook is suppressed for suppressed in self._suppressed_hooks):
                    self._suppressed_hooks.append(hook)
        affected_views = self._overlays.clear_owner(owner)
        tools_cancelled = 0
        views_detached = 0
        for view_id in list(self._views.keys()):
            attached = self._views.get(view_id)
            if attached is None:
                continue
            router = attached.router
            tool = router.active_tool
            if tool is not None:
                provider_owner = str(getattr(router.provider, "owner_plugin_id", "") or "")
                tool_owner = str(getattr(tool, "owner_plugin_id", "") or "")
                if owner in (router.owner_plugin_id, provider_owner, tool_owner):
                    self._deactivate_router_tool(attached, "plugin_unloaded")
                    tools_cancelled += 1
            page_owner = str(getattr(attached.page, "owner_plugin_id", "") or "")
            if page_owner == owner and not preserve_views:
                self.detach_view(view_id, reason="plugin_unloaded")
                views_detached += 1
        self.refresh_volume_display()
        return {
            "owner_plugin_id": owner,
            "affected_views": list(affected_views),
            "views_detached": views_detached,
            "tools_cancelled": tools_cancelled,
        }

    def reload_owner_views(
        self, owner_plugin_id: str, *, parent_widget: Any = None
    ) -> List[str]:
        """显式重建并恢复指定 owner 的已挂载视图（独立画布测试/显式调用用）。

        运行期停用/重载的视图卸载与重挂由工作区驱动；本方法不再复用旧父控件，
        需要容器时由调用方显式传入 `parent_widget`。
        """
        owner = str(owner_plugin_id or "")
        targets = [
            (view_id, attached)
            for view_id, attached in list(self._views.items())
            if str(getattr(attached.page, "owner_plugin_id", "") or "") == owner
        ]
        reloaded: List[str] = []
        for view_id, attached in targets:
            page = attached.page
            state = None
            try:
                state = attached.controller.export_view_state()
            except Exception:
                self._logger.exception("热重载导出视图状态失败（view_id=%s）", view_id)
            self.detach_view(view_id, reason="plugin_unloaded")
            try:
                controller = self.attach_view(view_id, page, parent_widget)
            except Exception:
                self._logger.exception("热重载重建视图失败（view_id=%s）", view_id)
                continue
            if state is not None:
                try:
                    controller.restore_view_state(state)
                except Exception:
                    self._logger.exception(
                        "热重载恢复视图状态失败，干净重建（view_id=%s）", view_id
                    )
                    self.detach_view(view_id, reason="plugin_unloaded")
                    try:
                        self.attach_view(view_id, page, parent_widget)
                    except Exception:
                        self._logger.exception(
                            "热重载恢复失败后干净重建也失败（view_id=%s）", view_id
                        )
                        continue
            reloaded.append(view_id)
        return reloaded

    # ---- 停用 ---------------------------------------------------------
    def shutdown(self) -> None:
        if self._closed:
            return
        for view_id in list(self._views.keys()):
            self.detach_view(view_id, reason="plugin_unloaded")
        self._overlays.clear_all()
        self._views.clear()
        self._volume_events.shutdown()
        self._closed = True

    def viewport_snapshot(self, view_id: str) -> Optional[Dict[str, Any]]:
        """返回视口、相机、视限、活动工具与最近命中/菜单目标的只读快照。"""
        attached = self._attached(view_id)
        if attached is None:
            return None
        router = getattr(attached, "router", None)
        active_tool_id = str(getattr(router, "active_tool_id", "") or "")
        if not active_tool_id and getattr(router, "provider", None) is not None:
            active_tool_id = str(getattr(router.provider, "tool_id", "") or "")
        page = getattr(attached, "page", None)
        limits = self.export_view_limits(str(view_id))
        if limits is None and attached.surface_kind == "custom_widget":
            # 自定义曲线页自行管理坐标轴。只读视口沿用其当前窗口，不改变配方的视限读写。
            zoom = self.curve_zoom_snapshot(view_id)
            window = zoom.get("window") if zoom else None
            if isinstance(window, (tuple, list)) and len(window) == 4:
                limits = {"xlim": list(window[:2]), "ylim": list(window[2:])}
        return {
            "view_id": str(attached.view_id),
            "page_id": str(getattr(page, "page_id", "") or ""),
            "page_kind": str(getattr(page, "page_kind", "") or ""),
            "source_id": str(getattr(page, "source_id", "") or ""),
            "surface_kind": str(getattr(attached, "surface_kind", "") or ""),
            "camera_pose": self.view_camera_pose(str(view_id)),
            "limits": limits,
            "active_tool_id": active_tool_id,
            "overlay_layers": list(self._overlays.layer_ids(str(view_id))) if hasattr(self._overlays, "layer_ids") else [],
        }


def _PageViewControllerProjection(controller: Any) -> Any:
    """把内部 CanvasViewController 收敛为 PageViewController 协议形状。

    仅暴露协议方法，不泄漏 host / surface / controller / provider 等内部属性。
    """

    class _Projection:
        __slots__ = ()

        def widget(self) -> Any:
            return controller.widget()

        def export_view_state(self) -> Optional[Dict[str, Any]]:
            return controller.export_view_state()

        def restore_view_state(self, state: Mapping[str, Any]) -> None:
            controller.restore_view_state(state)

        def dispose(self) -> None:
            controller.dispose()

        def __repr__(self) -> str:
            return "PageViewController"

    return _Projection()


def _replace_event(event: Any, changes: Mapping[str, Any]) -> Any:
    from dataclasses import replace

    return replace(event, **changes)


__all__ = ["CanvasService"]
