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

import logging
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from PyQt5.QtWidgets import QWidget

from bandscope.kernel.caller import current_caller_plugin_id

from bandscope.builtin.canvas.axis_title_controller import (
    RESTORE_DEFAULT_TEXT,
    AxisTitleState,
    ThreeAxisTitlesDialog,
    axis_title_key,
)
from bandscope.builtin.canvas.context_menu import ordered_menu_contributions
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
from bandscope.contracts.data import DataScope, DataSnapshot
from bandscope.contracts.errors import ContractError, CoreServiceFatalError, ErrorCode, TaskCancelledError
from bandscope.contracts.services import (
    CORE_DATA,
    CORE_SHELL,
    EXT_CANVAS_TOOLS,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
    EXT_VOLUME_DISPLAY_HOOKS,
)
from bandscope.contracts.services import EVENT_SHELL_THEME_CHANGED  # noqa: F401
from bandscope.core.display_style import resolved_render_quality
from bandscope.core.slice_locator_scene import SliceLocatorScene
from bandscope.ui.surface_style import SURFACE_CORNER_RADIUS

_LOGGER = logging.getLogger("bandscope.canvas.service")

#: 画布右键菜单请求 / 关闭事件主题（契约外插件间事件协作，非冻结契约事件）。
CANVAS_CONTEXT_MENU_TOPIC = "builtin.canvas.context_menu_requested"
CANVAS_CONTEXT_MENU_CLOSED_TOPIC = "builtin.canvas.context_menu_closed"

THREE_D_AXIS_KEYS = ("X", "Y", "E")
_DEFAULT_THREE_D_AXIS_TITLES = ("Kx", "Ky", "E (eV)")

_OWNER_CONTEXT: ContextVar[Optional[str]] = ContextVar("bandscope_canvas_owner", default=None)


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


class CanvasService:
    """`builtin.canvas` 提供的 `core.canvas` 服务。"""

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx
        self._logger = getattr(ctx, "logger", None) or _LOGGER
        self._views: Dict[str, _AttachedView] = {}
        self._overlays = OverlayEngine(on_changed=self._on_overlays_changed)
        self._closed = False
        self._volume_events = VolumeEventPublisher(self)
        self._axis_title_state = AxisTitleState()
        self._theme_name = "light"
        self._suppressed_hooks: list = []
        self._quality_config: Any = initial_quality_from_store(self._read_settings_store())
        self._show_3d_axes: bool = initial_show_axes_from_store(self._read_settings_store())
        self._context_menu_view_id: Optional[str] = None
        self._context_menu_payload: Optional[Dict[str, Any]] = None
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
        """3D 坐标轴显示开关（默认开启）。"""
        return bool(self._show_3d_axes)

    def set_show_3d_axes(self, show: Any) -> bool:
        """更新 3D 坐标轴开关、持久化到设置存储并同步所有现有 3D 视图。"""
        value = bool(show)
        self._show_3d_axes = value
        self._write_setting(SHOW_3D_AXES_SETTING_KEY, value)
        for attached in list(self._views.values()):
            surface = attached.surface
            setter = getattr(surface, "set_show_axes", None)
            if not callable(setter):
                continue
            try:
                setter(value)
            except Exception:
                self._logger.exception(
                    "3D 坐标轴开关应用失败（view_id=%s）", attached.view_id
                )
        return value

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
    @staticmethod
    def _three_d_axis_defaults() -> Dict[str, str]:
        try:
            from bandscope.rendering.render_core import VisualEngine

            titles = tuple(str(value) for value in VisualEngine.DEFAULT_3D_AXIS_TITLES)
            if len(titles) == len(THREE_D_AXIS_KEYS):
                return dict(zip(THREE_D_AXIS_KEYS, titles))
        except Exception:
            pass
        return dict(zip(THREE_D_AXIS_KEYS, _DEFAULT_THREE_D_AXIS_TITLES))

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

    def _three_d_spacing(
        self, data_service: Any, source_id: str, full_shape: Any
    ) -> Optional[Tuple[float, float, float]]:
        if data_service is None or not source_id or not full_shape:
            return None
        try:
            from bandscope.core.drawing_ratio import world_lengths, world_spacing

            default_getter = getattr(data_service, "default_drawing_ratio", None)
            ratio_getter = getattr(data_service, "drawing_ratio", None)
            if not callable(default_getter) or not callable(ratio_getter):
                return None
            default_ratio = default_getter(source_id)
            lengths = getattr(default_ratio, "lengths", None)
            if lengths is None:
                return None
            ratio = ratio_getter(source_id)
            spacing = world_spacing(
                tuple(int(size) for size in full_shape),
                world_lengths(ratio, lengths),
            )
            values = tuple(float(value) for value in spacing)
            if len(values) == 3 and all(np.isfinite(value) and value > 0.0 for value in values):
                return values
        except Exception:
            return None
        return None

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
            spacing = self._three_d_spacing(data_service, source_id, full_shape)
            if spacing is not None:
                result["spacing"] = spacing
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
        defaults = self._three_d_axis_defaults()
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
        defaults = self._three_d_axis_defaults()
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
        }
        if attached is None:
            return state
        page_id = str(getattr(attached.page, "page_id", "") or "")
        view_kind = self._context_view_kind(attached)
        state["view_kind"] = view_kind
        state["page_id"] = page_id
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

    @staticmethod
    def _context_view_kind(attached: _AttachedView) -> str:
        provider = getattr(attached, "provider", None)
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
        return {
            "view_id": attached.view_id,
            "view_kind": view_kind,
            "page_id": str(getattr(attached.page, "page_id", "") or ""),
            "viewport_xy": xy,
            "data_xy": data_xy,
        }

    def _workspace_context_for(self, attached: _AttachedView) -> Any:
        from bandscope.contracts.ui import WorkspaceContext

        page = attached.page
        return WorkspaceContext(
            view_kind=self._context_view_kind(attached),
            page_kind=str(getattr(page, "page_kind", "") or ""),
            has_source=bool(getattr(page, "source_id", None)),
            source_id=getattr(page, "source_id", None),
            page_id=getattr(page, "page_id", None),
            view_id=attached.view_id,
        )

    def build_canvas_context_menu(self, attached: _AttachedView) -> Any:
        """按 ``ext.ui.slots`` 贡献项构建 ``canvas.context_menu`` 菜单。"""
        from PyQt5.QtWidgets import QAction, QMenu, QWidgetAction
        from bandscope.contracts.ui import ANCHOR_IDS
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
        ordered = ordered_menu_contributions(
            all_contributions,
            "canvas.context_menu",
            ANCHOR_IDS.get("canvas.context_menu", ()),
        )
        if not ordered:
            return menu
        context = self._workspace_context_for(attached)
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
            try:
                if isinstance(result, QMenu):
                    if result.parentWidget() is None:
                        result.setParent(menu)
                    menu.addMenu(result)
                elif isinstance(result, QAction):
                    if result.parent() is None:
                        result.setParent(menu)
                    menu.addAction(result)
                elif isinstance(result, QWidget):
                    wrapper = QWidgetAction(menu)
                    wrapper.setDefaultWidget(result)
                    menu.addAction(wrapper)
                elif callable(result):
                    label = str(getattr(contribution, "item_id", "action")).rsplit(":", 1)[-1]
                    action = QAction(label, menu)
                    action.triggered.connect(lambda _checked=False, fn=result: fn())
                    menu.addAction(action)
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
    def attach_view(self, view_id: str, page: Any, parent_widget: Any) -> Any:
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
        surface_kind = str(getattr(provider, "surface_kind", "") or "")
        owner_plugin_id = str(getattr(page, "owner_plugin_id", "") or "")
        page_id = str(getattr(page, "page_id", "") or "")
        surface: Any = None
        companion: Any = None

        if surface_kind == "custom_widget":
            provider_ctx = self._contribution_context(provider)
            if provider_ctx is None:
                raise ContractError(
                    ErrorCode.NOT_AUTHORIZED,
                    "无法获取页型贡献方上下文，已跳过视图控制器创建。",
                    details={"view_id": view_id, "page_kind": str(page_kind)},
                )
            host = ViewFrameHost(parent, radius=SURFACE_CORNER_RADIUS)
            from bandscope.kernel.caller import caller_scope

            try:
                with caller_scope(getattr(provider_ctx, "plugin_id", None), context=provider_ctx):
                    companion = provider.create_view_controller(
                        view_id, page, host, provider_ctx
                    )
            except Exception:
                host.deleteLater()
                raise
            widget = None
            widget_getter = getattr(companion, "widget", None)
            if callable(widget_getter):
                widget = widget_getter()
            if isinstance(widget, QWidget):
                host.set_content(widget)
            elif widget is not None:
                self._logger.warning(
                    "自定义页控制器 widget() 未返回 QWidget（view_id=%s, type=%s）",
                    view_id,
                    type(widget).__name__,
                )
        elif surface_kind in ("1d", "2d", "3d"):
            host = ViewFrameHost(parent, radius=SURFACE_CORNER_RADIUS)
            if surface_kind == "3d":
                surface = BuiltinSurface3D(
                    view_id=view_id,
                    parent=host,
                    axis_title_state=self._axis_title_state,
                    show_axes=self._show_3d_axes,
                )
                try:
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
                    surface.ensure_slice_locator_host(quality_config=self._quality_config)
                except Exception:
                    self._logger.debug("切片定位器宿主创建失败（view_id=%s）", view_id, exc_info=True)
            host.set_content(
                surface.widget(),
                native=bool(getattr(surface, "native_backend", False)),
            )
            companion = self._create_companion_controller(provider, view_id, page, host)
            companion_widget = None
            if companion is not None:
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
            controller=controller,
            host=host,
            surface=surface,
            router=router,
            parent_widget=parent_widget,
        )
        self._views[view_id] = attached
        if getattr(surface, "native_backend", False):
            host.attach_native_overlay_frame()
        if surface is not None:
            set_sink = getattr(surface, "set_event_sink", None)
            if callable(set_sink):
                try:
                    set_sink(
                        self._dispatch_for_view,
                        lambda vid=view_id: self.deactivate_tool(vid, reason="esc"),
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
        controller.on_theme_changed(self._theme_name)
        if surface is not None:
            try:
                self._render_builtin_model(attached)
            except CoreServiceFatalError:
                self.detach_view(view_id, reason="render_failed")
                raise
            self._sync_slice_locator(attached)
        self._on_overlays_changed(view_id)
        return _PageViewControllerProjection(controller)

    def _render_builtin_model(self, attached: _AttachedView) -> None:
        attached.render_error = None
        controller = attached.controller
        if controller is not None:
            controller.render_error = None
        surface = attached.surface
        if surface is None:
            return
        page_context = getattr(surface, "set_page_context", None)
        if callable(page_context):
            try:
                page_context(getattr(attached.page, "page_id", ""))
            except Exception:
                self._logger.debug("渲染面页面上下文更新失败（view_id=%s）", attached.view_id, exc_info=True)
        provider = attached.provider
        compute = getattr(provider, "compute_render_model", None)
        if not callable(compute):
            return
        data_service = None
        try:
            data_service = self._ctx.get_service(CORE_DATA, required=False)
        except Exception:
            data_service = None
        try:
            model = compute(attached.page, data_service, _SimpleCancelToken())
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
                "页面渲染模型计算失败（view_id=%s, page_kind=%s）",
                attached.view_id,
                getattr(attached.page, "page_kind", ""),
            )
            return
        if model is None:
            return
        try:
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
            return
        if isinstance(surface, BuiltinSurface3D):
            self._apply_volume_multiplier(attached)
            self._volume_events.after_render(attached)

    # ---- 叠加层 -------------------------------------------------------
    def _on_overlays_changed(self, view_id: str) -> None:
        attached = self._views.get(str(view_id))
        if attached is None or attached.surface is None:
            return
        handler = getattr(attached.surface, "set_overlay_items", None)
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
        self, energy_values: np.ndarray, display_range: Tuple[float, float]
    ) -> Optional[np.ndarray]:
        hooks = self._volume_hooks()
        if not hooks:
            return None
        energy = np.asarray(energy_values, dtype=np.float64).reshape(-1)
        product = np.ones((int(energy.size),), dtype=np.float64)
        used = False
        for hook in hooks:
            if any(hook is suppressed for suppressed in self._suppressed_hooks):
                continue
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

    def _apply_volume_multiplier(self, attached: _AttachedView) -> None:
        surface = attached.surface
        if not isinstance(surface, BuiltinSurface3D):
            return
        energy = surface.geometry.energy_values
        if energy is None:
            surface.set_opacity_multiplier(None)
            return
        display_range = (float(np.min(energy)), float(np.max(energy)))
        multiplier = self._combined_opacity_multiplier(energy, display_range)
        surface.set_opacity_multiplier(multiplier)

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
        if attached is None or attached.surface is None:
            return None
        mapper = getattr(attached.surface, "map_viewport_to_data", None)
        if not callable(mapper):
            return None
        try:
            return mapper(float(vx), float(vy))
        except Exception:
            return None

    def map_2d_data_to_viewport(self, view_id: str, x: float, y: float):
        attached = self._attached(view_id)
        if attached is None or attached.surface is None:
            return None
        mapper = getattr(attached.surface, "map_data_to_viewport", None)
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
            data_scope = DataScope(scope)
        except ValueError:
            raise ContractError(ErrorCode.INVALID_PARAMS, f"未知数据口径：{scope!r}") from None
        try:
            world, voxel, data, intensity = geometry.sample_along_ray(ray, samples=int(samples))
        except ValueError as exc:
            raise ContractError(ErrorCode.INVALID_PARAMS, str(exc)) from exc
        frame_index = getattr(geometry, "frame_index", None)
        time_interval = getattr(geometry, "time_interval", None)
        return RayProfile3D(
            view_id=str(view_id),
            sample_count=int(intensity.shape[0]),
            world_xyz=world,
            voxel_ijk=voxel,
            data_xyz=data,
            intensity=intensity,
            scope=data_scope,
            frame_index=frame_index,
            time_interval=time_interval,
        )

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
        owner = (
            str(getattr(provider, "owner_plugin_id", "") or "")
            or str(getattr(tool, "owner_plugin_id", "") or "")
            or current_caller_plugin_id()
            or attached.router.owner_plugin_id
        )
        attached.router.set_tool(tool, provider=provider, owner_plugin_id=owner)
        return attached.router.active_tool is tool

    def deactivate_tool(self, view_id: str, *, reason: str) -> None:
        attached = self._attached(view_id)
        if attached is None:
            return
        attached.router.deactivate(str(reason or "preempted"))

    def active_tool(self, view_id: str) -> Optional[CanvasTool]:
        attached = self._attached(view_id)
        if attached is None:
            return None
        return attached.router.active_tool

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
            if attached.surface is not None:
                to_data = getattr(attached.surface, "map_viewport_to_data", None)
                if pointer_data is None and callable(to_data):
                    pointer_data = to_data(*event.viewport_xy)
                    changes["data_xy"] = pointer_data
                    changes["in_axes"] = bool(pointer_data is not None)
                tolerance_fn = getattr(attached.surface, "pixel_tolerance_data", None)
                if tuple(tolerance) == (0.0, 0.0) and callable(tolerance_fn):
                    tolerance = tolerance_fn(*event.viewport_xy)
                    changes["pixel_tolerance_data"] = tolerance
            if event.hit_overlay_id is None and event.hit_handle_id is None and attached.surface is not None:
                mapper = getattr(attached.surface, "map_data_to_viewport", None)
                if callable(mapper):
                    hit_overlay, hit_handle = self._overlays.hit_test_2d(
                        attached.view_id,
                        event.viewport_xy,
                        data_to_viewport=mapper,
                        pointer_data_xy=pointer_data,
                        tolerance_data=tolerance,
                    )
                    if hit_overlay is not None:
                        changes["hit_overlay_id"] = hit_overlay
                    if hit_handle is not None:
                        changes["hit_handle_id"] = hit_handle
            if changes:
                event = _replace_event(event, changes)
        elif isinstance(event, PointerEvent3D):
            changes = {}
            if not event.view_id:
                changes["view_id"] = attached.view_id
            if not event.page_id and page_id:
                changes["page_id"] = page_id
            geometry = self._geometry_for(attached.view_id)
            if (
                geometry is not None
                and event.hit_overlay_id is None
                and event.hit_handle_id is None
            ):
                surface = attached.surface
                hit_overlay, hit_handle, hit_world = self._overlays.hit_test_3d(
                    attached.view_id,
                    event.viewport_xy,
                    ray=event.ray,
                    data_to_world=getattr(geometry, "map_data_to_world", None),
                    world_to_display=getattr(geometry, "map_world_to_display", None),
                    data_to_display=getattr(surface, "map_data_to_display", None),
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
        attached.last_event = event
        return attached.router.dispatch(event)

    # ---- ICanvasService：视图生命周期 ---------------------------------
    def detach_view(self, view_id: str, *, reason: str = "") -> None:
        attached = self._views.pop(str(view_id), None)
        if attached is None:
            return
        try:
            self._volume_events.forget_view(attached.view_id)
        except Exception:
            self._logger.exception("视图卸载时清理体积事件状态失败（view_id=%s）", attached.view_id)
        cancel_reason = str(reason or "view_closed")
        try:
            attached.router.deactivate(cancel_reason)
        except Exception:
            self._logger.exception("视图卸载时取消工具失败（view_id=%s）", attached.view_id)
        try:
            self._overlays.clear_view(attached.view_id)
        except Exception:
            self._logger.exception("视图卸载时清理叠加层失败（view_id=%s）", attached.view_id)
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
        attached.focused = focused
        if not focused:
            try:
                attached.router.deactivate("view_unfocused")
            except Exception:
                self._logger.exception("视图失焦时取消工具失败（view_id=%s）", attached.view_id)
        try:
            attached.controller.on_view_focus_changed(focused)
        except Exception:
            self._logger.exception("视图聚焦转发失败（view_id=%s）", attached.view_id)
        if focused and attached.surface is not None:
            self._sync_slice_locator(attached)

    def attached_views(self) -> Sequence[str]:
        return tuple(self._views.keys())

    def refresh_view(self, view_id: str) -> None:
        """重算并重绘指定视图的渲染模型；未知视图静默返回。"""
        attached = self._attached(view_id)
        if attached is None:
            return
        if attached.surface is None:
            try:
                attached.controller.on_page_updated(attached.page)
            except Exception:
                self._logger.exception("视图刷新转发失败（view_id=%s）", attached.view_id)
            return
        try:
            self._render_builtin_model(attached)
        except CoreServiceFatalError:
            self.detach_view(attached.view_id, reason="render_failed")
            raise
        self._sync_slice_locator(attached)
        self._on_overlays_changed(attached.view_id)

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
            attached.page = page
            attached.router.set_page_id(page_id)
            try:
                attached.controller.on_page_updated(page)
            except Exception:
                self._logger.exception("页面更新转发失败（view_id=%s）", attached.view_id)
            if attached.surface is not None and recompute:
                self._render_builtin_model(attached)
                self._on_overlays_changed(attached.view_id)
            if attached.surface is not None:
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
                    router.deactivate("plugin_unloaded")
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
