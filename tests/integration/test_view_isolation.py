# -*- coding: utf-8 -*-
"""多视图隔离：交互对象按视图持有、盒框叠加渲染器不串视图、失焦记住 / 聚焦恢复、
新建结果页开新视图。

不需要 OpenGL：渲染面用普通 QWidget 与假 plotter，页面树是合成的。
"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from types import SimpleNamespace

import numpy as np
import vtk
from PyQt5.QtCore import QPoint
from PyQt5.QtWidgets import QApplication, QToolButton, QWidget

from bandscope.app.crop_integration import CropInteractionMixin
from bandscope.app.enhancement_integration import EnhancementInteractionMixin
from bandscope.app.refactored_app import My3DAnalyzer
from bandscope.app.view_integration import ViewWorkspaceController
from bandscope.app.view_surfaces import ViewSurfaces
from bandscope.app.view_surfaces_host import (
    ViewSurfacesMixin,
    install_interaction_properties,
    install_surface_properties,
)
from bandscope.ui import theme
from bandscope.ui.crop_controls import CropController
from bandscope.ui.selection_box_controls import SelectionBoxController
from bandscope.ui.result_workspace import ResultWorkspace
from bandscope.ui.view_grid import MAX_VIEWS
from tests.support.pages import HOME_ID, make_workspace, page_spec, reset_workspace_settings


class _FakeRenderWindow:
    def __init__(self):
        self.renderers = []

    def AddRenderer(self, renderer):
        self.renderers.append(renderer)

    def HasRenderer(self, renderer):
        return any(item is renderer for item in self.renderers)

    def RemoveRenderer(self, renderer):
        self.renderers = [item for item in self.renderers if item is not renderer]


class _FakePlotter:
    def __init__(self):
        self.ren_win = _FakeRenderWindow()
        self.renderer = vtk.vtkRenderer()
        self.box_widgets = []
        self.rendered = 0

    def render(self):
        self.rendered += 1


class _FakeBoxWidget:
    def __init__(self):
        self.off = 0

    def Off(self):
        self.off += 1


class _FakeOverlay:
    def __init__(self):
        self.captured = []
        self.restored = []
        self.focus_calls = []
        self.state = {"buttons": {}}
        self.crop_button = None
        #: 框选工具按钮（画布工具条不再有独立的裁空 / 置空按钮）。
        self.selection_button = None
        #: 页面激活时宿主会收起旋转面板 / 框选次级栏。
        self.closed_panels = []

    def capture_state(self):
        self.captured.append(dict(self.state))
        return dict(self.state)

    def restore_state(self, state, *, reopen_panels=True):
        self.restored.append((dict(state or {}), bool(reopen_panels)))

    def set_focused(self, focused, *, animate=True):
        self.focus_calls.append((bool(focused), bool(animate)))

    def close_rotation_panel(self):
        self.closed_panels.append("rotation")

    def close_selection_panel(self):
        self.closed_panels.append("selection")

    def raise_(self):
        pass


class _FakeTooltip:
    """坐标气泡替身：只记 ``clear`` / ``hide`` 各被调了几次。"""

    def __init__(self):
        self.cleared = 0
        self.hidden = 0

    def clear(self):
        self.cleared += 1

    def hide(self, redraw=True):
        self.hidden += 1


class _CanvasPlotter(QWidget):
    """能被 ``set_interactive`` 设属性的画布替身（渲染面要按视图开关鼠标穿透）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.ren_win = _FakeRenderWindow()
        self.renderer = vtk.vtkRenderer()
        self.box_widgets = []
        self.rendered = 0

    def render(self):
        self.rendered += 1


def _surfaces(view_id, *, plotter=None, overlay=None):
    return ViewSurfaces(
        view_id=view_id,
        stack=QWidget(),
        plotter=plotter if plotter is not None else _FakePlotter(),
        fig=None,
        canvas_2d=None,
        ax_2d=None,
        blank=None,
        volume_session=None,
        canvas_tool_overlay=overlay if overlay is not None else _FakeOverlay(),
    )


def _host(*surfaces_list):
    host = My3DAnalyzer.__new__(My3DAnalyzer)
    host.__dict__["_view_surfaces"] = {item.view_id: item for item in surfaces_list}
    host.__dict__["_active_surfaces"] = surfaces_list[0] if surfaces_list else None
    return host


class _AppFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.apply_siui_palette()


class InteractionPropertyTests(_AppFixture):
    def test_reads_and_writes_follow_the_active_view(self):
        first, second = _surfaces("v1"), _surfaces("v2")
        host = _host(first, second)

        host._crop_box_widgets[1] = "widget-a"
        self.assertEqual(first.interaction.crop_box_widgets, {1: "widget-a"})

        host.__dict__["_active_surfaces"] = second
        self.assertEqual(host._crop_box_widgets, {})
        host._crop_box_widgets[2] = "widget-b"
        self.assertEqual(second.interaction.crop_box_widgets, {2: "widget-b"})
        self.assertEqual(first.interaction.crop_box_widgets, {1: "widget-a"})

    def test_bare_host_falls_back_to_instance_overrides(self):
        host = My3DAnalyzer.__new__(My3DAnalyzer)

        host._crop_box_widgets["x"] = 1

        self.assertEqual(host._crop_box_widgets, {"x": 1})
        self.assertIsNone(host._crop_box_renderer)
        self.assertEqual(host.axis_crop_selectors, {})
        self.assertEqual(host._enhancement_artists, [])

    def test_toolbar_buttons_come_from_the_active_overlay(self):
        overlay_a, overlay_b = _FakeOverlay(), _FakeOverlay()
        overlay_a.crop_button = "crop-a"
        overlay_b.crop_button = "crop-b"
        first = _surfaces("v1", overlay=overlay_a)
        second = _surfaces("v2", overlay=overlay_b)
        host = _host(first, second)

        self.assertEqual(host.btn_tb_crop, "crop-a")
        # 画布工具条不再有独立裁空按钮，宿主也不再代理它；裁剪与置空都在浮窗里。
        self.assertTrue(hasattr(My3DAnalyzer, "btn_tb_crop"))
        self.assertFalse(hasattr(My3DAnalyzer, "btn_tb_erase"))
        host.__dict__["_active_surfaces"] = second
        self.assertEqual(host.btn_tb_crop, "crop-b")

    def test_switching_views_keeps_each_views_2d_selectors(self):
        first, second = _surfaces("v1"), _surfaces("v2")
        host = _host(first, second)
        selector = SimpleNamespace(dispose=lambda: None)

        host.axis_crop_selectors[1] = selector
        host.__dict__["_active_surfaces"] = second

        self.assertEqual(host.axis_crop_selectors, {})
        self.assertEqual(first.interaction.axis_crop_selectors, {1: selector})


class CropBoxOverlayRendererTests(_AppFixture):
    def test_each_view_keeps_its_own_overlay_renderer(self):
        first, second = _surfaces("v1"), _surfaces("v2")
        host = _host(first, second)

        renderer_one = My3DAnalyzer._crop_box_overlay_renderer(host)
        host.__dict__["_active_surfaces"] = second
        renderer_two = My3DAnalyzer._crop_box_overlay_renderer(host)

        self.assertIsNot(renderer_one, renderer_two)
        self.assertEqual(first.plotter.ren_win.renderers, [renderer_one])
        self.assertEqual(second.plotter.ren_win.renderers, [renderer_two])
        self.assertIs(first.interaction.crop_box_renderer, renderer_one)
        self.assertIs(second.interaction.crop_box_renderer, renderer_two)

    def test_returning_to_a_view_reuses_its_own_renderer(self):
        first, second = _surfaces("v1"), _surfaces("v2")
        host = _host(first, second)

        renderer_one = My3DAnalyzer._crop_box_overlay_renderer(host)
        host.__dict__["_active_surfaces"] = second
        My3DAnalyzer._crop_box_overlay_renderer(host)
        host.__dict__["_active_surfaces"] = first
        again = My3DAnalyzer._crop_box_overlay_renderer(host)

        self.assertIs(again, renderer_one)
        self.assertEqual(len(first.plotter.ren_win.renderers), 1)


class InteractionResetTests(_AppFixture):
    def test_reset_removes_widgets_and_the_overlay_renderer(self):
        plotter = _FakePlotter()
        surfaces = _surfaces("v1", plotter=plotter)
        host = _host(surfaces)
        renderer = My3DAnalyzer._crop_box_overlay_renderer(host)
        widget = _FakeBoxWidget()
        surfaces.interaction.crop_box_widgets[1] = widget
        plotter.box_widgets.append(widget)
        surfaces.interaction.crop_box_renderer = renderer

        surfaces.interaction.reset(surfaces)

        self.assertEqual(surfaces.interaction.crop_box_widgets, {})
        self.assertEqual(plotter.box_widgets, [])
        self.assertEqual(widget.off, 1)
        self.assertEqual(plotter.ren_win.renderers, [])
        self.assertIsNone(surfaces.interaction.crop_box_renderer)


class BlurFocusTests(_AppFixture):
    def setUp(self):
        self.parent = QWidget()
        self.calls = []
        self.first = _surfaces("v1")
        self.second = _surfaces("v2")
        self.host = _host(self.first, self.second)
        host = self.host
        host.crop_controller = CropController(self.parent)
        host.selection_controller = SelectionBoxController(self.parent)
        host.active_page_spec = SimpleNamespace(page_id="p1")
        host.current_render_context = None
        host.left_workspace = SimpleNamespace(current_spec=lambda: None)
        host.timeline_bar = SimpleNamespace(
            switch_flip=SimpleNamespace(isChecked=lambda: False),
        )
        host._persist_active_page_state = lambda: self.calls.append("persist")
        host._capture_3d_camera_position = lambda *args: self.calls.append("camera")
        host._update_export_button_states = lambda: self.calls.append("export")
        host._update_crop_cursor = lambda: None
        host._can_show_interactive_box = lambda: False
        host._restore_volume_opacity_if_dimmed = lambda: None
        host._clear_interactive_box = lambda: None
        host._refresh_axis_crop_interaction = lambda spec, context: None

    def tearDown(self):
        self.parent.close()
        self.parent.deleteLater()

    def test_blur_remembers_old_toolbar_state_without_persisting(self):
        host = self.host
        context = {"view": "1d", "x_data": np.arange(5.), "y_data": np.arange(5.)}
        host.crop_controller.activate("p1", context)
        host.crop_controller.enabled = True
        host.crop_controller.ensure_draft()
        host.crop_controller.popup.show_at(QPoint(40, 50))
        self.assertTrue(host.crop_controller.popup.isVisible())
        exported = []
        host.timeline_bar = SimpleNamespace(
            export_state=lambda: exported.append("export") or {"rotation_angle": -7.5}
        )

        My3DAnalyzer._on_view_about_to_blur(host, "v1")

        # 失焦不落盘（换数据源时宿主自己会持久化），只记下旧工具条的开关与角度。
        self.assertEqual(self.calls, ["camera"])
        self.assertEqual(exported, ["export"])
        self.assertEqual(host.__dict__.get("_blurred_image_state"), {"rotation_angle": -7.5})
        interaction = self.first.interaction
        # 这个视图记住自己的工具模式与浮窗显隐 / 位置，聚焦时原样恢复。
        self.assertEqual(interaction.active_box_mode, "crop")
        self.assertTrue(interaction.crop_popup_visible)
        self.assertEqual(interaction.crop_popup_position, QPoint(40, 50))
        self.assertFalse(interaction.selection_popup_visible)
        # 失焦立即复位两个控制器：随后激活的新页面首帧不会再顺手分草稿盒。
        self.assertFalse(host.crop_controller.enabled)
        self.assertIsNone(host.crop_controller.page_id)
        self.assertIsNone(host.crop_controller.selection)
        self.assertFalse(host.crop_controller.popup.isVisible())
        self.assertFalse(host.selection_controller.enabled)
        self.assertIsNone(host.selection_controller.page_id)
        self.assertEqual(len(self.first.canvas_tool_overlay.captured), 1)
        self.assertEqual(self.first.canvas_tool_overlay.focus_calls, [(False, True)])

    def test_control_state_uses_the_remembered_image_state_once(self):
        host = self.host
        host.__dict__["_blurred_image_state"] = {"rotation_angle": -7.5}
        host.page_container = SimpleNamespace(currentIndex=lambda: 0)
        host.timeline_bar = SimpleNamespace(export_state=lambda: {"rotation_angle": 12.25})
        host._enhancement_export_render_state = lambda state: state
        host.page_render = SimpleNamespace(export_state=lambda: {})
        host.page_control_blank = SimpleNamespace(export_state=lambda: {})

        # 没有页面激活的许可时记忆不参与：新结果页不会被旧视图的开关污染。
        unrelated = My3DAnalyzer._capture_control_state(host)
        self.assertEqual(unrelated["image"], {"rotation_angle": 12.25})
        self.assertEqual(host.__dict__.get("_blurred_image_state"), {"rotation_angle": -7.5})

        host.__dict__["_use_blurred_image_state"] = True
        first = My3DAnalyzer._capture_control_state(host)
        second = My3DAnalyzer._capture_control_state(host)

        self.assertEqual(first["image"], {"rotation_angle": -7.5})
        self.assertIsNone(host.__dict__.get("_blurred_image_state"))
        self.assertEqual(second["image"], {"rotation_angle": 12.25})

    def test_focus_restores_mode_toolbar_and_panels(self):
        host = self.host
        context = {"view": "1d", "x_data": np.arange(5.), "y_data": np.arange(5.)}
        interaction = self.second.interaction
        interaction.active_box_mode = "crop"
        interaction.crop_popup_visible = True
        interaction.crop_popup_position = QPoint(30, 40)
        interaction.toolbar_state = {"selection_panel": True}
        host.__dict__["_active_surfaces"] = self.second
        host.crop_controller.activate("p2", context)
        host.crop_controller.enabled = False

        My3DAnalyzer._on_view_focused(host, "v2")

        # 模式与浮窗按这个视图记住的状态恢复；草稿留到页面重新激活时再补。
        self.assertEqual(host._box_mode(), "crop")
        self.assertTrue(host.crop_controller.enabled)
        self.assertTrue(host.crop_controller.popup.isVisible())
        self.assertEqual(host.crop_controller.popup.pos(), QPoint(30, 40))
        self.assertFalse(host.selection_controller.enabled)

        # 页面激活接上上下文：工具开着，这一页补一个无编号草稿。
        My3DAnalyzer._activate_crop_context(
            host, SimpleNamespace(page_id="p2"), context
        )
        self.assertEqual(host.crop_controller.page_id, "p2")
        self.assertIsNotNone(host.crop_controller.selection)
        self.assertEqual(
            self.second.canvas_tool_overlay.restored,
            [({"selection_panel": True}, True)],
        )
        self.assertEqual(self.second.canvas_tool_overlay.focus_calls, [(True, True)])
        self.assertIn("export", self.calls)
        self.assertIsNone(host.__dict__.get("_blurred_image_state"))

    def test_focus_restores_the_selection_tool_mode(self):
        host = self.host
        context = {"view": "1d", "x_data": np.arange(5.), "y_data": np.arange(5.)}
        interaction = self.second.interaction
        interaction.active_box_mode = "box_select"
        interaction.selection_popup_visible = True
        interaction.selection_popup_position = QPoint(60, 70)
        host.__dict__["_active_surfaces"] = self.second
        host.selection_controller.activate("p2", context)
        host.selection_controller.enabled = False

        My3DAnalyzer._on_view_focused(host, "v2")

        self.assertEqual(host._box_mode(), "box_select")
        self.assertTrue(host.selection_controller.enabled)
        self.assertFalse(host.crop_controller.enabled)
        self.assertTrue(host.selection_controller.popup.isVisible())
        self.assertEqual(host.selection_controller.popup.pos(), QPoint(60, 70))
        self.assertFalse(host.crop_controller.popup.isVisible())

        # 页面激活接上上下文：框选工具开着就补第一个盒框，编号池从 1 起。
        My3DAnalyzer._activate_crop_context(
            host, SimpleNamespace(page_id="p2"), context
        )
        self.assertEqual(host.selection_controller.active_selection_id, 1)
        self.assertEqual(host.selection_controller.selection_label(1), "Z1")

    def test_bulk_refresh_skips_animation_and_panel_reopen(self):
        host = self.host
        host.__dict__["_view_bulk_refresh"] = True
        host.__dict__["_active_surfaces"] = self.second

        My3DAnalyzer._on_view_focused(host, "v2")

        self.assertEqual(self.second.canvas_tool_overlay.focus_calls, [(True, False)])
        self.assertEqual(self.second.canvas_tool_overlay.restored, [({}, False)])


class TooltipBlurTests(_AppFixture):
    """视图失焦 / 渲染面换主 / 抓快照前都要收掉坐标气泡。

    那一格之后不再重绘，气泡连同它画过的像素会一直留着，下一次整格重绘时
    才显形，看起来像一片叠在一起的旧提示。
    """

    def test_switching_surfaces_clears_the_previous_tooltip(self):
        first = _surfaces("v1", plotter=_CanvasPlotter())
        second = _surfaces("v2", plotter=_CanvasPlotter())
        first.plot_coordinate_tooltip = _FakeTooltip()
        second.plot_coordinate_tooltip = _FakeTooltip()
        host = _host(first, second)
        host._path_slices = lambda: None

        host._activate_view_surfaces("v2")

        self.assertEqual(first.plot_coordinate_tooltip.cleared, 1)
        self.assertEqual(second.plot_coordinate_tooltip.cleared, 0)

    def test_reusing_a_surface_clears_its_tooltip(self):
        surfaces = _surfaces("v1")
        surfaces.plot_coordinate_tooltip = _FakeTooltip()

        My3DAnalyzer._reset_view_interaction(surfaces)

        self.assertEqual(surfaces.plot_coordinate_tooltip.cleared, 1)

    def test_capture_snapshot_clears_the_active_tooltip_before_grabbing(self):
        reset_workspace_settings()
        workspace = make_workspace()
        tooltip = _FakeTooltip()
        surfaces = _surfaces("v1")
        surfaces.plot_coordinate_tooltip = tooltip
        cleared_when_grabbed = []

        controller = ViewWorkspaceController(
            SimpleNamespace(view_surfaces=lambda view_id: surfaces),
            workspace,
            snapshot_provider=lambda: cleared_when_grabbed.append(tooltip.cleared),
        )
        self.addCleanup(controller.shutdown)

        controller.capture_snapshot(workspace.active_view_id)

        # 快照抓的是整幅缓冲：气泡必须先收掉再抓。
        self.assertEqual(cleared_when_grabbed, [1])


class ResultPageViewTests(_AppFixture):
    def setUp(self):
        reset_workspace_settings()
        self.workspace = make_workspace()
        self.workspace.resize(900, 600)
        self.workspace.show()
        self.rejected = []
        self.workspace.view_open_rejected.connect(
            lambda page_id, reason: self.rejected.append((page_id, reason))
        )

    def tearDown(self):
        self.workspace.hide()
        self.workspace.deleteLater()

    def test_result_page_opens_a_new_view_and_moves_focus(self):
        source_view = self.workspace.active_view_id

        view_id = self.workspace.add_result_page(
            page_spec("r1", "裁剪 - 原始视图", source_page_id=HOME_ID)
        )

        self.assertIsNotNone(view_id)
        self.assertEqual(len(self.workspace.view_order), 2)
        self.assertEqual(self.workspace.active_view_id, view_id)
        self.assertEqual(self.workspace.current_page_id, "r1")
        self.assertEqual(self.workspace.views[source_view].page_id, HOME_ID)
        self.assertIn(source_view, self.workspace.view_order)

    def test_result_page_at_the_limit_registers_the_page_without_a_view(self):
        extra = []
        for index in range(MAX_VIEWS - 1):
            page_id = f"x{index}"
            extra.append(page_id)
            self.workspace.add_page_inactive(
                page_spec(page_id, f"页 {index}", source_page_id=HOME_ID)
            )
        for page_id in [HOME_ID] + extra:
            self.workspace.open_view_for_page(page_id)
        self.assertEqual(len(self.workspace.view_order), MAX_VIEWS)
        active_before = self.workspace.active_view_id
        current_before = self.workspace.current_page_id
        self.rejected.clear()

        view_id = self.workspace.add_result_page(
            page_spec("r1", "裁剪 - 原始视图", source_page_id=HOME_ID)
        )

        self.assertIsNone(view_id)
        self.assertEqual(self.rejected, [("r1", "max_views")])
        self.assertIn("r1", self.workspace.page_specs)
        self.assertEqual(len(self.workspace.view_order), MAX_VIEWS)
        self.assertEqual(self.workspace.active_view_id, active_before)
        self.assertEqual(self.workspace.current_page_id, current_before)

    def test_deactivating_is_emitted_before_the_surfaces_switch(self):
        order = []
        self.workspace._surface_activator = lambda view_id: order.append((
            "activate", view_id))
        self.workspace.view_deactivating.connect(
            lambda view_id: order.append(("deactivate", view_id))
        )

        self.workspace.add_result_page(
            page_spec("r1", "裁剪 - 原始视图", source_page_id=HOME_ID)
        )

        self.assertEqual([kind for kind, _view in order], ["deactivate", "activate"])


class SourceLoadToolbarTests(_AppFixture):
    """打开数据源：旧视图丢弃后新视图接手渲染面，悬浮工具条必须重新聚焦。

    走的是真实链路：``ResultWorkspace`` 的换树、``ViewSurfacesMixin`` 的停靠 / 接手、
    宿主的失焦 / 聚焦钩子与 ``ViewWorkspaceController`` 的信号接线；只有画布与工具条
    是替身（不需要 OpenGL）。
    """

    def setUp(self):
        reset_workspace_settings()
        self.parent = QWidget()
        self.created = []
        self.host = self._make_host()
        self.workspace = ResultWorkspace(
            QWidget(),
            surface_factory=self.host._surfaces_for_view,
            surface_destroyer=self.host._destroy_view_surfaces,
            surface_activator=self.host._activate_view_surfaces,
        )
        self.host.left_workspace = self.workspace
        self.workspace.set_home_page(
            page_spec(HOME_ID, "原始视图", "home", closeable=False)
        )
        self.controller = ViewWorkspaceController(
            self.host, self.workspace, snapshot_provider=lambda: None
        )

    def tearDown(self):
        self.controller.shutdown()
        self.workspace.hide()
        self.workspace.deleteLater()
        self.parent.close()
        self.parent.deleteLater()

    def _make_host(self):
        host = My3DAnalyzer.__new__(My3DAnalyzer)
        host._init_view_surfaces_state()
        host.crop_controller = CropController(self.parent)
        host.selection_controller = SelectionBoxController(self.parent)
        host.timeline_bar = SimpleNamespace(
            switch_flip=SimpleNamespace(isChecked=lambda: False),
        )
        host.current_render_context = None
        host._capture_3d_camera_position = lambda *args: None
        host._update_export_button_states = lambda: None
        host._update_crop_cursor = lambda: None
        host._can_show_interactive_box = lambda: False
        host._refresh_axis_crop_interaction = lambda spec, context: None

        def create(view_id=None):
            surfaces = ViewSurfaces(
                view_id=view_id,
                stack=QWidget(),
                plotter=_CanvasPlotter(),
                fig=None,
                canvas_2d=None,
                ax_2d=None,
                blank=None,
                volume_session=None,
                canvas_tool_overlay=_FakeOverlay(),
            )
            self.created.append(surfaces)
            host.__dict__["_view_surfaces"][view_id] = surfaces
            return surfaces

        host._create_view_surfaces = create
        return host

    def test_opening_a_source_refocuses_the_reused_toolbar(self):
        surfaces = self.created[0]
        self.assertEqual(len(self.workspace.view_order), 1)

        # 打开数据源：先摘掉旧来源树（视图失焦、渲染面停靠），再整棵换入新树。
        self.workspace.detach_source_state()
        home = page_spec("home2", "原始视图", "home")
        self.workspace.replace_pages([home], home.page_id, home.page_id)

        self.assertIsNotNone(self.workspace.active_view_id)
        # 新视图接手的仍是停靠的那一套渲染面，没有另建画布。
        self.assertEqual(len(self.created), 1)
        self.assertIs(surfaces, self.host.view_surfaces(self.workspace.active_view_id))
        focus_calls = surfaces.canvas_tool_overlay.focus_calls
        self.assertIn((False, False), focus_calls)  # 停靠时收起过
        self.assertEqual(focus_calls[-1], (True, True))  # 接手后重新聚焦


class _PageActivationHost(ViewSurfacesMixin, CropInteractionMixin, EnhancementInteractionMixin):
    """页面激活链路用到的宿主方法原样搬过来。

    不继承 QObject：``My3DAnalyzer.__new__`` 没有构造 C++ 对象，信号绑定会被静默
    丢弃，缺属性还会抛 RuntimeError；这里用普通类 + 真实 mixin，信号照常可用。
    """

    PATH_SLICE_PAGE_KIND = My3DAnalyzer.PATH_SLICE_PAGE_KIND

    on_result_page_activated = My3DAnalyzer.on_result_page_activated
    global_refresh = My3DAnalyzer.global_refresh
    _on_view_about_to_blur = My3DAnalyzer._on_view_about_to_blur
    _on_view_focused = My3DAnalyzer._on_view_focused
    _cancel_view_volume_animations = My3DAnalyzer._cancel_view_volume_animations
    _view_zoom_grid = My3DAnalyzer._view_zoom_grid
    _view_is_zoomed = My3DAnalyzer._view_is_zoomed
    _capture_blurred_zoom_source = My3DAnalyzer._capture_blurred_zoom_source
    _page_activation_switched_view = My3DAnalyzer._page_activation_switched_view
    _exit_box_tools_for_page_switch = My3DAnalyzer._exit_box_tools_for_page_switch


install_surface_properties(_PageActivationHost)
install_interaction_properties(_PageActivationHost)


class PageActivationHostTests(_AppFixture):
    """页面树直接激活另一页：宿主侧四步时序、各视图的工具归属与旧页落盘状态。"""

    def setUp(self):
        reset_workspace_settings()
        self.parent = QWidget()
        self.persisted = []
        self.cancelled = []
        self.created = []
        self.host = self._make_host()
        self.workspace = ResultWorkspace(
            QWidget(),
            surface_factory=self.host._surfaces_for_view,
            surface_destroyer=self.host._destroy_view_surfaces,
            surface_activator=self.host._activate_view_surfaces,
        )
        self.host.left_workspace = self.workspace
        self.workspace.page_activated.connect(self.host.on_result_page_activated)
        self.workspace.set_home_page(
            page_spec(HOME_ID, "原始视图", "home", closeable=False)
        )
        self.workspace.add_page(page_spec("p1", "A 组", source_page_id=HOME_ID))
        self.workspace.add_page(page_spec("p2", "B 组", source_page_id=HOME_ID))
        self.controller = ViewWorkspaceController(
            self.host, self.workspace, snapshot_provider=lambda: None
        )

    def tearDown(self):
        self.controller.shutdown()
        self.workspace.hide()
        self.workspace.deleteLater()
        self.parent.close()
        self.parent.deleteLater()

    def _make_host(self):
        host = _PageActivationHost()
        host._init_view_surfaces_state()
        host.active_page_spec = None
        host.crop_controller = CropController(self.parent)
        host.selection_controller = SelectionBoxController(self.parent)
        host.current_render_context = None
        host.last_visual_page_id = None
        host._render_exact_ready = True
        # 底条按「此刻活动的是哪一套渲染面」导出：失焦时导出的就是旧视图的状态。
        host.timeline_bar = SimpleNamespace(
            switch_flip=SimpleNamespace(isChecked=lambda: False),
            export_state=lambda: {
                "view_id": getattr(host.__dict__.get("_active_surfaces"), "view_id", None)
            },
        )
        host.refresh_coordinator = SimpleNamespace(
            cancel_page=lambda page_id: self.cancelled.append(page_id)
        )
        host._capture_3d_camera_position = lambda *args: None
        host._update_export_button_states = lambda: None
        host._update_crop_cursor = lambda: None
        host._can_show_interactive_box = lambda: False
        host._restore_volume_opacity_if_dimmed = lambda: None
        host._clear_interactive_box = lambda: None
        host._refresh_axis_crop_interaction = lambda spec, context: None
        host._clear_enhancement_interaction = lambda: None
        host._clear_axis_crop_interaction = lambda redraw=False: None
        host._reset_axis_title_interaction = lambda: None
        host._sync_controls_from_page = lambda spec: None
        host._bind_axis_interval = lambda spec, animate=True: None
        host._bind_time_interval = lambda spec: None
        host._arm_page_transition = lambda spec: None
        host._request_scope_denoise_if_needed = lambda spec: None
        host._update_screenshot_tooltip = lambda: None
        host._sync_view_zoom_tools = lambda: None
        host._path_slices = lambda: None
        host._plugin_session = lambda: None
        host.global_refresh = lambda: None
        host._persist_active_page_state = lambda: self.persisted.append(
            (
                bool(host.__dict__.get("_use_blurred_image_state")),
                host.__dict__.get("_blurred_image_state"),
            )
        )

        def create(view_id=None):
            overlay = _FakeOverlay()
            overlay.crop_button = QToolButton()
            overlay.crop_button.setCheckable(True)
            overlay.selection_button = QToolButton()
            overlay.selection_button.setCheckable(True)
            surfaces = ViewSurfaces(
                view_id=view_id,
                stack=QWidget(),
                plotter=_CanvasPlotter(),
                fig=None,
                canvas_2d=None,
                ax_2d=None,
                blank=None,
                volume_session=None,
                canvas_tool_overlay=overlay,
            )
            self.created.append(surfaces)
            host.__dict__["_view_surfaces"][view_id] = surfaces
            return surfaces

        host._create_view_surfaces = create
        return host

    @staticmethod
    def _context():
        return {"view": "1d", "x_data": np.arange(5.), "y_data": np.arange(5.)}

    def test_tree_activation_of_an_open_view_keeps_each_views_tools(self):
        host, workspace = self.host, self.workspace
        first = workspace.open_view_for_page("p1")
        second = workspace.open_view_for_page("p2")
        # V2 当前开着裁剪工具并摆出浮窗：失焦时它会记住这份模式。
        host.crop_controller.activate("p2", self._context())
        host._set_canvas_box_mode("crop")
        host.crop_controller.popup.show_at(QPoint(30, 40))
        self.assertEqual(host._box_mode(), "crop")
        # 切到 V1：V2 记住 crop + 浮窗位置，V1 接着开框选工具。
        workspace.activate_view(first)
        host.selection_controller.activate("p1", self._context())
        host._set_canvas_box_mode("box_select")
        host.selection_controller.popup.show_at(QPoint(60, 70))
        self.assertEqual(host._box_mode(), "box_select")
        self.persisted.clear()

        order = []
        workspace.view_deactivating.connect(lambda view_id: order.append(("deactivate", view_id)))
        workspace.page_activated.connect(lambda page_id: order.append(("page", page_id)))
        workspace.view_activated.connect(lambda view_id: order.append(("activate", view_id)))
        original = workspace._surface_activator

        def record_surfaces(view_id):
            order.append(("surfaces", view_id))
            return original(view_id)

        workspace._surface_activator = record_surfaces
        workspace.activate_page("p2")

        self.assertEqual(
            order,
            [
                ("deactivate", first),
                ("surfaces", second),
                ("page", "p2"),
                ("activate", second),
            ],
        )
        # 旧页按 V1 失焦前记下的工具条状态落盘（没有被 V2 覆盖）。
        self.assertEqual(self.persisted[-1][0], True)
        self.assertEqual(self.persisted[-1][1], {"view_id": first})
        # V2 聚焦后恢复自己的工具模式与浮窗（没有被页面激活关掉）。
        self.assertEqual(host._box_mode(), "crop")
        self.assertTrue(host.crop_controller.popup.isVisible())
        self.assertEqual(host.crop_controller.popup.pos(), QPoint(30, 40))
        self.assertFalse(host.selection_controller.enabled)
        # V1 仍记得自己失焦前的模式。
        self.assertEqual(host.view_surfaces(first).interaction.active_box_mode, "box_select")

    def test_same_view_page_switch_exits_the_box_tools_and_keeps_saved_selections(self):
        host, workspace = self.host, self.workspace
        workspace.activate_page("p1")
        view_id = workspace.active_view_id
        host.selection_controller.activate("p1", self._context())
        host._set_canvas_box_mode("box_select")
        host.selection_controller.popup.show_at(QPoint(10, 20))
        self.assertEqual(host._box_mode(), "box_select")
        saved = host.selection_controller.entries_for_page("p1")
        self.assertEqual(len(saved), 1)
        self.assertFalse(workspace.activation_view_switched)

        # p2 没有独立视图：同一个视图换到另一页。
        workspace.activate_page("p2")

        self.assertFalse(workspace.activation_view_switched)
        self.assertEqual(host._box_mode(), "none")
        self.assertFalse(host.selection_controller.enabled)
        self.assertFalse(host.crop_controller.enabled)
        self.assertFalse(host.selection_controller.popup.isVisible())
        self.assertFalse(host.crop_controller.popup.isVisible())
        overlay = host.canvas_tool_overlay
        self.assertFalse(overlay.crop_button.isChecked())
        self.assertFalse(overlay.selection_button.isChecked())
        # 不给新页自动建草稿 / 框选；旧页已保存的选区条目完整保留。
        self.assertEqual(host.selection_controller.entries_for_page("p2"), ())
        self.assertIsNone(host.crop_controller.selection)
        self.assertEqual(host.selection_controller.entries_for_page("p1"), saved)
        # 同一个视图记住的模式与浮窗显隐也一并复位。
        interaction = host.view_surfaces(view_id).interaction
        self.assertEqual(interaction.active_box_mode, "none")
        self.assertFalse(interaction.selection_popup_visible)
        self.assertFalse(interaction.crop_popup_visible)


if __name__ == "__main__":
    unittest.main()
