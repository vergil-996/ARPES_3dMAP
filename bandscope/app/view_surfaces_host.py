# -*- coding: utf-8 -*-
"""主窗口的每视图渲染面：创建、切换、销毁，以及「当前活动视图那一套」属性。

第二期起每个视图有自己的实时画布。主窗口上大量既有代码写的是
``self.plotter`` / ``self.canvas_2d`` / ``self.ax_2d`` / ``self.left_display_stack``,
这里把它们变成属性：读的是当前活动视图那一套，写也写回那一套；没有渲染面时
（裸构造的主窗口、测试里的替身）退回到实例上的覆盖值。
"""
from typing import Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QSizePolicy, QStackedWidget

import bandscope.ui.theme as theme
from bandscope.ui.view_grid import SURFACE_CORNER_RADIUS
from bandscope.app.view_surfaces import (
    ViewInteraction,
    ViewSurfaces,
    interaction_default,
)


def _cancel_surfaces_volume_animations(host, surfaces) -> None:
    """让插件会话停掉绑定在这套渲染面上的入场 / 过渡动画。

    没有宿主（类级静态调用）或宿主没有插件会话时静默跳过：测试替身与裸窗口
    不需要为清理再补一套假会话。
    """
    if host is None or surfaces is None:
        return
    getter = getattr(host, "_plugin_session", None)
    try:
        session = getter() if callable(getter) else getattr(host, "plugin_session", None)
    except Exception:
        session = None
    cancel = getattr(session, "cancel_for_surfaces", None) if session is not None else None
    if not callable(cancel):
        return
    try:
        cancel(surfaces)
    except Exception as exc:
        print(f"View binding failed (volume animation cancel): {type(exc).__name__}: {exc}")


#: 主窗口属性名 -> 渲染面字段名。
SURFACE_ATTRS = {
    "left_display_stack": "stack",
    "plotter": "plotter",
    "orientation_marker": "orientation_marker",
    "fig": "fig",
    "canvas_2d": "canvas_2d",
    "ax_2d": "ax_2d",
    "axis_crop_canvas_cid": "axis_crop_canvas_cid",
    "plot_coordinate_tooltip": "plot_coordinate_tooltip",
    "axis_title_controller": "axis_title_controller",
    "volume_session": "volume_session",
    "canvas_tool_overlay": "canvas_tool_overlay",
    "slice_locator": "slice_locator",
}


def surface_property(name):
    field_name = SURFACE_ATTRS[name]

    def getter(self):
        surfaces = self.__dict__.get("_active_surfaces")
        if surfaces is not None:
            return getattr(surfaces, field_name, None)
        overrides = self.__dict__.get("_surface_overrides")
        if overrides is not None and name in overrides:
            return overrides[name]
        return None

    def setter(self, value):
        surfaces = self.__dict__.get("_active_surfaces")
        if surfaces is not None:
            setattr(surfaces, field_name, value)
            return
        self.__dict__.setdefault("_surface_overrides", {})[name] = value

    return property(getter, setter)


def display_stack_qss() -> str:
    """渲染栈自己的样式：底色透明、不画边框。

    圆角与描边由单元格（以及压在原生三维画布上面的描边浮窗）画。栈若铺一层
    直角底色，会把下面那一圈描边的弧线盖掉，画布四角又变回直角。
    """
    return "QStackedWidget#display_stack { background: transparent; border: none; }"


def install_surface_properties(cls):
    """把渲染面属性装到主窗口类上。"""
    for name in SURFACE_ATTRS:
        setattr(cls, name, surface_property(name))
    return cls


#: 宿主属性名 -> ``ViewInteraction`` 字段名：交互对象按视图持有。
INTERACTION_ATTRS = {
    "_crop_box_widgets": "crop_box_widgets",
    "_crop_box_widget_ids": "crop_box_widget_ids",
    "_crop_box_signatures": "crop_box_signatures",
    "_crop_box_syncing_ids": "crop_box_syncing_ids",
    "_crop_box_renderer": "crop_box_renderer",
    "_crop_box_label_actors": "crop_box_label_actors",
    "_crop_box_widget": "crop_box_widget",
    "_box_bounds_signature": "box_bounds_signature",
    "_box_interacting": "box_interacting",
    "_orig_volume_opacity": "orig_volume_opacity",
    "axis_crop_selectors": "axis_crop_selectors",
    "axis_crop_gesture_coordinator": "axis_crop_gesture_coordinator",
    "axis_crop_selector": "axis_crop_selector",
    "axis_crop_overlay": "axis_crop_overlay",
    "_enhancement_selector": "enhancement_selector",
    "_enhancement_box_widget": "enhancement_box_widget",
    "_enhancement_artists": "enhancement_artists",
    "_enhancement_actors": "enhancement_actors",
    "_enhancement_actor_regions": "enhancement_actor_regions",
    "_enhancement_colorbars": "enhancement_colorbars",
    "_enhancement_scalar_bars": "enhancement_scalar_bars",
    "_enhancement_scalar_bar_records": "enhancement_scalar_bar_records",
    "_enhancement_draw_key": "enhancement_draw_key",
    "_enhancement_box_signature": "enhancement_box_signature",
    "_enhancement_bar_signature": "enhancement_bar_signature",
    "_enhancement_dragging": "enhancement_dragging",
    "_enhancement_building": "enhancement_building",
    "_enhancement_context_target": "enhancement_context_target",
    "_rendered_rotation_angle": "rendered_rotation_angle",
    "_actor_preview_rotation_angle": "actor_preview_rotation_angle",
}

#: 宿主属性名 -> 悬浮工具条上的按钮属性名（每套工具条自建，不再是宿主单例）。
OVERLAY_BUTTON_ATTRS = {
    "btn_tb_crop": "crop_button",
    "btn_tb_export": "export_button",
}


def interaction_property(name):
    """交互对象属性：读当前活动视图那一份；没有渲染面时退回实例上的覆盖值。"""
    field_name = INTERACTION_ATTRS[name]

    def getter(self):
        surfaces = self.__dict__.get("_active_surfaces")
        interaction = getattr(surfaces, "interaction", None) if surfaces is not None else None
        if interaction is not None:
            return getattr(interaction, field_name)
        overrides = self.__dict__.setdefault("_interaction_overrides", {})
        if field_name not in overrides:
            overrides[field_name] = interaction_default(field_name)
        return overrides[field_name]

    def setter(self, value):
        surfaces = self.__dict__.get("_active_surfaces")
        interaction = getattr(surfaces, "interaction", None) if surfaces is not None else None
        if interaction is not None:
            setattr(interaction, field_name, value)
            return
        self.__dict__.setdefault("_interaction_overrides", {})[field_name] = value

    return property(getter, setter)


def overlay_button_property(name):
    """工具条按钮属性：读当前活动视图工具条上的那一个；没有渲染面时退回覆盖值。"""
    attr = OVERLAY_BUTTON_ATTRS[name]

    def getter(self):
        surfaces = self.__dict__.get("_active_surfaces")
        overlay = getattr(surfaces, "canvas_tool_overlay", None) if surfaces is not None else None
        button = getattr(overlay, attr, None) if overlay is not None else None
        if button is not None:
            return button
        overrides = self.__dict__.get("_surface_overrides")
        if overrides is not None and name in overrides:
            return overrides[name]
        return None

    def setter(self, value):
        self.__dict__.setdefault("_surface_overrides", {})[name] = value

    return property(getter, setter)


def install_interaction_properties(cls):
    """把按视图的交互属性与工具条按钮属性装到主窗口类上。"""
    for name in INTERACTION_ATTRS:
        setattr(cls, name, interaction_property(name))
    for name in OVERLAY_BUTTON_ATTRS:
        setattr(cls, name, overlay_button_property(name))
    return cls


class ViewSurfacesMixin:
    """渲染面的生命周期与切换。"""

    # ------------------------------------------------------------------ 状态
    def _init_view_surfaces_state(self):
        self.__dict__["_view_surfaces"] = {}
        self.__dict__["_active_surfaces"] = None
        self.__dict__["_surface_overrides"] = {}
        self.__dict__["_surface_pool"] = []

    def view_surfaces(self, view_id) -> Optional[ViewSurfaces]:
        return self.__dict__["_view_surfaces"].get(view_id)

    def _surfaces_for_view(self, view_id) -> Optional[ViewSurfaces]:
        """给视图取渲染面：先接管停靠 / 池子里的旧套，没有再新建。

        Windows 上销毁 VTK 渲染窗口会报 wglMakeCurrent，所以关掉的视图优先留用。
        """
        surfaces = self.view_surfaces(view_id)
        if surfaces is not None:
            return surfaces
        registry = self.__dict__["_view_surfaces"]
        parked = self.view_surfaces(None)
        if parked is not None:
            registry.pop(None, None)
            self._reset_view_interaction(parked, self)
            parked.view_id = view_id
            parked.pending_default_camera = True
            registry[view_id] = parked
            return parked
        pool = self.__dict__.get("_surface_pool") or []
        if pool:
            surfaces = pool.pop()
            self._reset_view_interaction(surfaces, self)
            surfaces.view_id = view_id
            surfaces.pending_default_camera = True
            try:
                surfaces.volume_session.clear(render=False)
            except Exception:
                pass
            registry[view_id] = surfaces
            return surfaces
        return self._create_view_surfaces(view_id)

    @staticmethod
    def _reset_view_interaction(surfaces, host=None):
        """渲染面换主：先停掉绑定在它上面的体数据动画，再清掉上一个视图留下的
        盒框 / 选框 / 增强框、工具条状态、缩略图与入场叠加层。

        ``host`` 只用来回调插件会话；保留一个参数的类级静态调用
        （``My3DAnalyzer._reset_view_interaction(surfaces)``）继续可用，此时跳过
        会话回调，只做本地的交互 / 叠加层清理。
        """
        if surfaces is None:
            return
        _cancel_surfaces_volume_animations(host, surfaces)
        try:
            surfaces.interaction.reset(surfaces)
        except Exception:
            pass
        bind_page = getattr(getattr(surfaces, "slice_locator", None), "bind_page", None)
        if callable(bind_page):
            try:
                bind_page(None)
            except Exception:
                pass
        overlay = getattr(surfaces, "canvas_tool_overlay", None)
        reset_position = getattr(overlay, "set_user_position", None)
        if callable(reset_position):
            try:
                reset_position(None)
            except Exception:
                pass
        try:
            surfaces.set_focused(False)
        except Exception:
            pass
        ViewSurfacesMixin._clear_view_tooltip(surfaces)
        overlay = getattr(surfaces, "intro_overlay", None)
        if overlay is not None:
            try:
                overlay.clear(render=False)
            except Exception:
                pass
        surfaces.intro_overlay = None
        surfaces.last_3d_spec = None

    @staticmethod
    def _clear_view_tooltip(surfaces):
        """收起这套渲染面上的坐标气泡。

        视图失焦或渲染面换主之后那一格不再重绘，气泡连同它画过的像素会一直留在
        画布上；下一次整格重绘时才显形，看起来像一片叠在一起的旧提示。
        """
        clear = getattr(
            getattr(surfaces, "plot_coordinate_tooltip", None), "clear", None
        )
        if not callable(clear):
            return
        try:
            clear()
        except Exception as exc:
            print(f"View binding failed (tooltip clear): {type(exc).__name__}: {exc}")

    @property
    def active_surfaces(self) -> Optional[ViewSurfaces]:
        return self.__dict__.get("_active_surfaces")

    # ------------------------------------------------------------------ 创建
    def _create_view_surfaces(self, view_id=None) -> ViewSurfaces:
        # 画布类走主窗口模块的名字：测试会用 patch 替换它（无 OpenGL 环境不能建真窗口）。
        import bandscope.app.refactored_app as app_module

        # 窗口级替身（测试用）：构造期之后新建的视图也要用同一个画布替身，
        # 否则结果页开新视图时会去建真实 VTK 窗口。
        QtInteractor = self.__dict__.get("_qt_interactor_override") or app_module.QtInteractor
        FigureCanvas = app_module.FigureCanvas
        Figure = app_module.Figure
        VolumeRenderSession = app_module.VolumeRenderSession
        PlotCoordinateTooltip = app_module.PlotCoordinateTooltip
        AxisTitleController = app_module.AxisTitleController
        CanvasToolOverlay = app_module.CanvasToolOverlay

        from bandscope.rendering.render_core import VolumeRenderSession
        from bandscope.ui.axis_title_controller import AxisTitleController
        from bandscope.ui.blank_control_page import BlankControlPage
        from bandscope.ui.canvas_overlay import CanvasToolOverlay
        from bandscope.ui.plot_coordinate_tooltip import PlotCoordinateTooltip

        stack = QStackedWidget()
        stack.setObjectName("display_stack")
        stack.setStyleSheet(display_stack_qss())

        plotter = QtInteractor(stack)
        plotter.set_background(theme.CANVAS_BG)
        orientation_marker = None
        try:
            orientation_marker = plotter.add_axes(
                interactive=False,
                color=theme.TEXT_2,
                x_color=theme.CURVE_PALETTE[4],
                y_color=theme.CURVE_PALETTE[1],
                z_color=theme.ACCENT,
                xlabel="kx",
                ylabel="ky",
                zlabel="E",
                viewport=(0.0, 0.0, 0.15, 0.17),
            )
            orientation_marker.SetVisibility(False)
        except Exception:
            orientation_marker = None
        stack.addWidget(plotter)

        fig = Figure(figsize=(5, 4), dpi=100, facecolor=theme.CANVAS_BG)
        canvas_2d = FigureCanvas(fig)
        canvas_2d.setMinimumSize(0, 0)
        canvas_2d.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        ax_2d = fig.add_subplot(111)
        stack.addWidget(canvas_2d)
        # 视图里的二维画布跟着单元格的圆角描边走：四角之外留给描边。
        set_corner_radius = getattr(canvas_2d, "set_corner_radius", None)
        if callable(set_corner_radius):
            try:
                set_corner_radius(SURFACE_CORNER_RADIUS)
            except Exception as exc:  # 替身画布接不上不能拖垮整个视图
                print(f"View binding failed (corner radius): {type(exc).__name__}: {exc}")

        surfaces = ViewSurfaces(
            view_id=view_id,
            stack=stack,
            plotter=plotter,
            fig=fig,
            canvas_2d=canvas_2d,
            ax_2d=ax_2d,
            blank=None,
            volume_session=VolumeRenderSession(plotter),
            orientation_marker=orientation_marker,
        )

        # 画布右键菜单与事件过滤：只有这一套渲染面自己接。
        canvas_2d.setContextMenuPolicy(Qt.CustomContextMenu)
        canvas_2d.customContextMenuRequested.connect(self._show_curve_context_menu)
        plotter.setContextMenuPolicy(Qt.CustomContextMenu)
        plotter.customContextMenuRequested.connect(self._show_main_context_menu)
        stack.installEventFilter(self)

        surfaces.axis_crop_canvas_cid = canvas_2d.mpl_connect(
            "button_press_event", self._on_axis_crop_canvas_click
        )
        canvas_2d.mpl_connect("motion_notify_event", self._on_status_cursor_motion)

        surfaces.plot_coordinate_tooltip = PlotCoordinateTooltip(
            canvas_2d,
            ax_2d,
            context_provider=lambda: self.current_render_context,
            active_provider=lambda: self._reads_2d_canvas() and not self._axis_title_dragging(),
            external_blit_provider=self._axis_crop_selector_will_blit,
            overlay_artists_provider=self._active_2d_blit_artists,
        )
        surfaces.axis_title_controller = AxisTitleController(
            canvas_2d,
            ax_2d,
            self.axis_title_state,
            title_context=self._axis_title_context,
            edit_request=self._ask_axis_title,
            active_provider=self._reads_2d_canvas,
            cursor_sink=self._set_axis_title_cursor,
            on_change=self._on_axis_title_changed,
        )

        # 每套工具条自建裁剪 / 裁空 / 导出按钮；信号由宿主统一接齐（只接第一套
        # 会让第 2~6 个视图的框选、EDC、旋转、坐标与翻转按钮没反应）。
        overlay = CanvasToolOverlay(stack)
        overlay.set_3d_active(False)
        surfaces.canvas_tool_overlay = overlay
        binder = getattr(self, "_bind_overlay_signals", None)
        if callable(binder):
            try:
                binder(overlay)
            except Exception as exc:  # 单个集成挂不上不能拖垮整个视图
                print(f"View binding failed (_bind_overlay_signals): {type(exc).__name__}: {exc}")
        else:
            overlay.reset_requested.connect(self.on_camera_view_reset)
            overlay.view_preset_requested.connect(self._set_camera_view_preset)
            overlay.slice_requested.connect(self.on_canvas_axis_slice)
            overlay.return_3d_requested.connect(self.on_return_to_3d_source)
            overlay.focus_requested.connect(self._set_canvas_focus_mode)

        # 相机观察者：跟着这一套三维画布。
        try:
            surfaces.camera_observer_id = plotter.iren.add_observer(
                "EndInteractionEvent", self._capture_3d_camera_position
            )
        except Exception:
            surfaces.camera_observer_id = None
        try:
            surfaces.camera_interaction_observer_id = plotter.iren.add_observer(
                "StartInteractionEvent", self._on_camera_interaction_started
            )
        except Exception:
            surfaces.camera_interaction_observer_id = None

        # 各集成模块按视图挂自己的观察者 / 控件。
        for binder in ("_bind_view_enhancement", "_bind_view_path_slice", "_bind_view_slice_locator"):
            hook = getattr(self, binder, None)
            if callable(hook):
                try:
                    hook(surfaces)
                except Exception as exc:  # 单个集成挂不上不能拖垮整个视图
                    print(f"View binding failed ({binder}): {type(exc).__name__}: {exc}")

        self.__dict__["_view_surfaces"][view_id] = surfaces
        return surfaces

    # ------------------------------------------------------------------ 切换
    def _activate_view_surfaces(self, view_id) -> Optional[ViewSurfaces]:
        """把「当前活动视图那一套」切到指定视图；画布不移动，只换受控对象。"""
        surfaces = self.view_surfaces(view_id)
        if surfaces is None:
            return None
        previous = self.__dict__.get("_active_surfaces")
        if previous is surfaces:
            surfaces.set_interactive(True)
            surfaces.set_focused(True)
            return surfaces
        if previous is not None:
            previous.set_interactive(False)
            previous.set_focused(False)
            self._clear_view_tooltip(previous)
        self.__dict__["_active_surfaces"] = surfaces
        surfaces.set_interactive(True)
        surfaces.set_focused(True)
        # 空白控制页全局一份：跟着活动视图换到它的栈里。
        blank = self.__dict__.get("page_control_blank")
        if blank is not None and blank.parentWidget() is not surfaces.stack:
            surfaces.stack.addWidget(blank)
        # 底条上的视图控件要跟着换到新视图的悬浮工具条。
        bar = self.__dict__.get("timeline_bar")
        rebind = getattr(bar, "bind_view_controls", None) if bar is not None else None
        if callable(rebind):
            rebind(surfaces.canvas_tool_overlay)
        hook = getattr(self, "_on_view_surfaces_activated", None)
        if callable(hook):
            hook(surfaces)
        return surfaces

    def _rebind_view_controls(self):
        """底条上的视图控件改接到还活着的那套渲染面（被销毁的那套不能再用）。"""
        surfaces = self.__dict__.get("_active_surfaces")
        bar = self.__dict__.get("timeline_bar")
        rebind = getattr(bar, "bind_view_controls", None) if bar is not None else None
        if callable(rebind) and surfaces is not None:
            rebind(surfaces.canvas_tool_overlay)

    def _cancel_refresh_for_view(self, view_id):
        """视图没了：这个视图在途的刷新与后台统计一并作废。

        晚到结果既不会画进停靠 / 复用的渲染面，也不会向别的页面发起刷新。
        """
        coordinator = self.__dict__.get("refresh_coordinator")
        cancel = getattr(coordinator, "cancel_view", None)
        if callable(cancel):
            cancel(view_id)
        for name in ("_invalidate_enhancement_roi", "_invalidate_display_statistics"):
            hook = getattr(self, name, None)
            if callable(hook):
                hook()

    def _destroy_view_surfaces(self, view_id):
        surfaces = self.__dict__["_view_surfaces"].pop(view_id, None)
        if surfaces is None:
            return
        self._cancel_refresh_for_view(view_id)
        registry = self.__dict__["_view_surfaces"]
        self._reset_view_interaction(surfaces, self)
        self._hide_view_toolbar(surfaces)
        if not registry:
            # 最后一个视图也关了：把这套渲染面停靠下来（隐藏、不接收鼠标），
            # 宿主属性不能指向 None；下一个视图直接接管它。
            # 没有视图会再激活：失焦时记下的旧工具条状态不能留给后面无关的持久化。
            self.__dict__.pop("_blurred_image_state", None)
            surfaces.view_id = None
            registry[None] = surfaces
            self.__dict__["_active_surfaces"] = surfaces
            surfaces.set_interactive(False)
            surfaces.stack.hide()
            grid = self.__dict__.get("left_workspace")
            panel = getattr(grid, "view_grid", None) if grid is not None else None
            if panel is not None:
                # 网格也要停靠：否则它的 _surfaces 里留着指向这套渲染面的旧键，
                # 下一个视图接手后按键隐藏会把活动视图的渲染面藏掉。
                panel.park_surface(view_id)
            self._rebind_view_controls()
            return
        was_active = self.__dict__.get("_active_surfaces") is surfaces
        if was_active:
            # 活动视图被关：先落到还活着的任意一套上，工作区马上会激活真正的那一个。
            fallback = next(iter(registry.values()))
            fallback.set_interactive(False)
            fallback.set_focused(False)
            self._hide_view_toolbar(fallback)
            self.__dict__["_active_surfaces"] = fallback
        target = self.__dict__.get("_active_surfaces")
        # 空白控制页与路径选点按钮都是全局一份：销毁这套渲染面之前先挪走，
        # 否则它们会跟着被销毁的栈 / 悬浮工具条一起消失。
        blank = self.__dict__.get("page_control_blank")
        if blank is not None and blank.parentWidget() is surfaces.stack:
            if target is not None and target is not surfaces:
                target.stack.addWidget(blank)
            else:
                blank.setParent(None)
        controller = self._path_slices()
        button = getattr(controller, "button", None) if controller is not None else None
        if button is not None and button.parentWidget() is surfaces.canvas_tool_overlay:
            overlay = (
                target.canvas_tool_overlay
                if target is not None and target is not surfaces
                else None
            )
            if overlay is not None:
                overlay.install_path_button(button)
            else:
                button.setParent(self)
        # 停靠进复用池：渲染面留在网格里（不换父控件、不销毁），下一个视图直接复用。
        # Windows 上销毁或换父控件都会让 VTK 的原生窗口出问题。
        pool = self.__dict__.setdefault("_surface_pool", [])
        surfaces.view_id = None
        surfaces.set_interactive(False)
        grid = self.__dict__.get("left_workspace")
        panel = getattr(grid, "view_grid", None) if grid is not None else None
        if panel is not None:
            panel.park_surface(view_id)
        else:
            surfaces.stack.hide()
        if len(pool) < 6:
            pool.append(surfaces)
        else:
            surfaces.teardown()
        self._rebind_view_controls()

    @staticmethod
    def _hide_view_toolbar(surfaces):
        """渲染面停用时收起它的悬浮工具条与次级面板（不动画）。"""
        overlay = getattr(surfaces, "canvas_tool_overlay", None)
        if overlay is None:
            return
        setter = getattr(overlay, "set_focused", None)
        if not callable(setter):
            return
        try:
            setter(False, animate=False)
        except TypeError:
            try:
                setter(False)
            except Exception:
                pass
        except Exception:
            pass

    # ------------------------------------------------------------------ 主题
    def _apply_theme_to_surfaces(self):
        """主题切换要落到每一套渲染面上，而不只是当前活动的那一套。

        活动那一套由宿主的 ``_on_theme_changed`` 处理（它知道线条颜色等上下文）；
        这里只重绘非活动渲染面，**不重算数据**。
        """
        active = self.__dict__.get("_active_surfaces")
        for surfaces in list(self.__dict__["_view_surfaces"].values()):
            if surfaces is active:
                continue
            surfaces.stack.setStyleSheet(display_stack_qss())
            try:
                surfaces.plotter.set_background(theme.CANVAS_BG)
            except Exception:
                pass
            try:
                surfaces.volume_session.update_theme()
            except Exception:
                pass
            try:
                from bandscope.rendering.render_core import VisualEngine

                VisualEngine.apply_2d_theme(surfaces.ax_2d, surfaces.canvas_2d)
                surfaces.canvas_2d.draw_idle()
            except Exception:
                pass
            try:
                surfaces.plotter.render()
            except Exception:
                pass
