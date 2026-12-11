import os
import tempfile
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from matplotlib.backend_bases import MouseEvent
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from PyQt5.QtCore import QEvent, QPoint, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtWidgets import QApplication, QPushButton, QWidget

from bandscope.app.refactored_app import My3DAnalyzer
from bandscope.app.enhancement_integration import EnhancementInteractionMixin
from bandscope.app.view_surfaces import ViewInteraction
from bandscope.core.analyzer_core import AnalyzerCore
from bandscope.core.crop_model import CropSelection
from bandscope.rendering.refresh_pipeline import RefreshCause, RenderQuality
from bandscope.ui.canvas_overlay import CanvasToolOverlay
from bandscope.ui.crop_controls import CropController
from bandscope.ui.selection_box_controls import SelectionBoxController
from bandscope.ui.result_workspace import AnalysisPageSpec
from tests.support.view_recipe import control_window, synthetic_npz


def _image_context():
    return {
        "view": "2d",
        "data": np.ones((11, 11)),
        "slice_info": {"axis": 2},
        "coords": {"X": np.arange(11.0), "Y": np.arange(11.0), "E": np.arange(11.0)},
    }


def _volume_context():
    data = np.arange(5 * 6 * 7, dtype=np.float32).reshape(5, 6, 7)
    return {
        "view": "3d",
        "data": data,
        "coords": {key: np.arange(size, dtype=float) for key, size in zip(("X", "Y", "E"), data.shape)},
    }


def _curve(curve_id, x_data, y_data):
    return {
        "curve_kind": "edc_curve",
        "curve_id": curve_id,
        "title": curve_id,
        "source_title": "source",
        "label": curve_id,
        "xlabel": "Energy (eV)",
        "x_data": list(x_data),
        "y_data": list(y_data),
    }


class MultiRegion2DTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.parent = QWidget()
        self.host = My3DAnalyzer.__new__(My3DAnalyzer)
        self.host.canvas_2d = FigureCanvasAgg(Figure(figsize=(6, 5)))
        self.host.ax_2d = self.host.canvas_2d.figure.add_subplot()
        self.host.ax_2d.set(xlim=(0, 10), ylim=(0, 10))
        self.host.axis_crop_selector = None
        self.host.axis_crop_selectors = {}
        self.host.axis_crop_overlay = None
        self.host.left_display_stack = SimpleNamespace(currentIndex=lambda: 1)
        self.spec = SimpleNamespace(page_id="image", page_kind="home")
        self.host.left_workspace = SimpleNamespace(current_spec=lambda: self.spec)
        self.host.current_render_context = _image_context()
        self.host.plotter = SimpleNamespace(interactor=SimpleNamespace(), render=Mock())
        # 框选工具：每页独立编号池，本文件的关注点。裁剪工具另持一份、保持关闭。
        self.host.crop_controller = CropController(self.parent)
        self.controller = self.host.selection_controller = SelectionBoxController(self.parent)
        self.controller.enabled = True
        self.controller.activate("image", self.host.current_render_context)
        self.controller.add_selection()
        self.controller.selection_changed.connect(lambda: self.host._on_selection_selection_changed())
        self.controller.entries_changed.connect(lambda: self.host._on_selection_entries_changed())
        self.host.plot_coordinate_tooltip = SimpleNamespace(annotation=None, _background=None)
        # 替身画布不是 QWidget：光标切换不是本文件的关注点。
        self.host._update_crop_cursor = Mock()
        self.host._rebuild_box_interaction = Mock()

    def tearDown(self):
        self.host._clear_axis_crop_interaction()
        self.controller.clear()
        self.parent.close()
        self.parent.deleteLater()

    def refresh(self):
        self.host._refresh_axis_crop_interaction(self.spec, self.host.current_render_context)
        self.host.canvas_2d.draw()

    def event(self, name, xy):
        x, y = self.host.ax_2d.transData.transform(xy)
        return MouseEvent(name, self.host.canvas_2d, x, y, button=1)

    def drag(self, start, end):
        for name, xy in (("button_press_event", start),
                         ("motion_notify_event", end),
                         ("button_release_event", end)):
            self.host.canvas_2d.callbacks.process(name, self.event(name, xy))

    def right_click(self, xy):
        x, y = self.host.ax_2d.transData.transform(xy)
        local = QPoint(round(x), round(self.host.canvas_2d.figure.bbox.height - y))
        event = QMouseEvent(
            QEvent.MouseButtonPress, local, QPoint(100, 100),
            Qt.RightButton, Qt.RightButton, Qt.NoModifier,
        )
        return self.host._crop_event_filter(self.host.canvas_2d, event)

    def test_multiple_selectors_activate_and_update_only_their_own_id(self):
        first = self.controller.active_selection_id
        second = self.controller.add_selection()
        self.refresh()

        self.assertEqual(set(self.host.axis_crop_selectors), {first, second})
        first_selector = self.host.axis_crop_selectors[first]
        second_selection = self.controller.selection
        self.drag((1, 1), (1, 1))
        self.assertEqual(self.controller.active_selection_id, first)
        self.assertIs(self.host.axis_crop_selector, first_selector)

        press = SimpleNamespace(xdata=0.0, ydata=1.0)
        release = SimpleNamespace(xdata=4.0, ydata=5.0)
        self.host._on_axis_crop_selected(press, release, selection_id=first)
        drafts = dict(self.controller.selections_for_page())
        self.assertEqual(drafts[first].bounds, (0, 4, 1, 5))
        self.assertEqual(drafts[second], second_selection)
        self.assertEqual(self.controller.active_selection_id, first)

        self.controller.enabled = False
        self.refresh()
        self.assertEqual(self.host.axis_crop_selectors, {})
        self.assertEqual(len(self.controller.selections_for_page()), 2)
        self.controller.enabled = True
        self.refresh()
        self.assertEqual(self.host.axis_crop_selectors[first].extents, (0, 4, 1, 5))

        old = dict(self.host.axis_crop_selectors)
        self.host.ax_2d.clear()
        self.host.ax_2d.set(xlim=(0, 10), ylim=(0, 10))
        self.refresh()
        self.assertEqual(len(self.host.axis_crop_selectors), 2)
        self.assertTrue(all(not selector.active for selector in old.values()))

    def test_nested_canvas_gesture_has_one_target_and_survives_axes_rebuild(self):
        first = self.controller.active_selection_id
        original_first = self.controller.selection
        second = self.controller.add_selection()
        self.controller.update_selection(
            second, replace(self.controller.selection, bounds=(3, 7, 3, 7)), notify=False
        )
        self.refresh()

        self.drag((5, 5), (6, 6))

        drafts = dict(self.controller.selections_for_page())
        self.assertEqual(drafts[first], original_first)
        np.testing.assert_allclose(drafts[second].bounds, (4, 8, 4, 8))
        self.assertEqual(self.controller.active_selection_id, second)
        self.assertIs(self.host.axis_crop_selector, self.host.axis_crop_selectors[second])

        self.drag((2, 2), (1, 1))

        drafts = dict(self.controller.selections_for_page())
        np.testing.assert_allclose(drafts[first].bounds, (0, 8, 0, 8))
        np.testing.assert_allclose(drafts[second].bounds, (4, 8, 4, 8))
        self.assertEqual(self.controller.active_selection_id, first)

        old = dict(self.host.axis_crop_selectors)
        self.host.ax_2d.clear()
        self.host.ax_2d.set(xlim=(0, 10), ylim=(0, 10))
        self.refresh()
        self.assertTrue(all(not selector.active for selector in old.values()))

        self.drag((6, 6), (7, 7))

        drafts = dict(self.controller.selections_for_page())
        np.testing.assert_allclose(drafts[first].bounds, (0, 8, 0, 8))
        np.testing.assert_allclose(drafts[second].bounds, (5, 9, 5, 9))
        self.assertEqual(self.controller.active_selection_id, second)
        self.assertIs(self.host.axis_crop_selector, self.host.axis_crop_selectors[second])

    def test_selector_labels_are_stable_across_refresh_and_axes_rebuild(self):
        first = self.controller.active_selection_id
        second = self.controller.add_selection()
        self.refresh()
        expected = {first: f"Z{first}", second: f"Z{second}"}
        self.assertEqual({
            selection_id: selector._label_artist.get_text()
            for selection_id, selector in self.host.axis_crop_selectors.items()
        }, expected)

        self.controller.activate_selection(first, notify=False)
        self.controller.set_selection(
            replace(self.controller.selection, bounds=(0, 5, 2, 6)), notify=False
        )
        self.refresh()
        self.assertEqual(
            self.host.axis_crop_selectors[first]._label_artist.get_position(), (0, 6)
        )
        self.host.ax_2d.clear()
        self.host.ax_2d.set(xlim=(0, 10), ylim=(0, 10))
        self.refresh()
        self.assertEqual({
            selection_id: selector._label_artist.get_text()
            for selection_id, selector in self.host.axis_crop_selectors.items()
        }, expected)

    def test_light_click_opens_and_removes_that_selection(self):
        first = self.controller.active_selection_id
        second = self.controller.add_selection()
        second_selection = self.controller.selection
        self.refresh()
        self.host._show_axis_title_menu = Mock()

        # 左键轻点（按下即抬起、位移为 0）呼出这个盒框的交互浮窗。
        self.drag((1, 1), (1, 1))

        self.assertEqual(self.controller.active_selection_id, first)
        self.assertTrue(self.controller.popup.isVisible())
        self.assertEqual(self.controller.popup.title_label.text(), f"框选范围 Z{first}")
        self.host._show_axis_title_menu.assert_not_called()
        # 框选浮窗只有「移除选区」，裁剪 / 置空只在裁剪工具浮窗里。
        self.assertTrue(self.controller.popup.remove_button.isEnabled())
        self.assertFalse(hasattr(self.controller.popup, "crop_button"))
        self.assertFalse(hasattr(self.controller.popup, "erase_button"))
        self.assertNotIn("apply_requested", dir(self.controller))
        self.controller.popup.remove_button.click()

        self.assertEqual(dict(self.controller.selections_for_page()), {second: second_selection})
        self.assertEqual(self.controller.active_selection_id, second)
        self.assertEqual(set(self.host.axis_crop_selectors), {second})
        self.assertEqual(self.controller.popup.title_label.text(), f"框选范围 Z{second}")
        self.assertFalse(self.controller.popup.isVisible())

    def test_right_click_only_asks_for_the_axis_menu(self):
        first = self.controller.active_selection_id
        second = self.controller.add_selection()
        self.refresh()
        self.host._show_axis_title_menu = Mock()

        # 右键不再呼出范围浮窗：只把轴标题入口排出来。
        self.assertTrue(self.right_click((0.2, 0.2)))
        QApplication.processEvents()

        self.assertNotEqual(first, second)
        self.assertEqual(self.controller.active_selection_id, second)
        self.assertFalse(self.controller.popup.isVisible())
        self.host._show_axis_title_menu.assert_called_once()

    def test_light_click_on_an_edge_or_the_box_body_opens_that_box(self):
        first = self.controller.active_selection_id
        second = self.controller.add_selection()
        self.refresh()
        self.assertNotEqual(first, second)

        # 第一个盒框盖住 (1..9)^2，第二个是 (2..8)^2：两个落点都只属于第一个。
        for point in ((1.5, 1.5), (5, 1)):
            with self.subTest(point=point):
                self.controller.activate_selection(second, notify=False)
                self.controller.popup.hide()
                self.drag(point, point)
                self.assertEqual(self.controller.active_selection_id, first)
                self.assertTrue(self.controller.popup.isVisible())
                self.assertEqual(
                    self.controller.popup.title_label.text(), f"框选范围 Z{first}"
                )

    def test_renaming_a_box_updates_the_2d_label_and_the_popup_title(self):
        first = self.controller.active_selection_id
        self.refresh()
        selector = self.host.axis_crop_selectors[first]
        self.assertEqual(selector._label_artist.get_text(), f"Z{first}")

        self.assertTrue(self.controller.set_name(first, "Γ点"))

        # 画布标号与浮窗标题逐字实时更新。
        self.assertEqual(selector._label_artist.get_text(), "Γ点")
        self.assertEqual(self.controller.popup.title_label.text(), "框选范围 Γ点")
        self.assertEqual(self.controller.selection_label(first), "Γ点")

        # 清空名称回落到 Z{编号}。
        self.assertTrue(self.controller.set_name(first, ""))
        self.assertEqual(selector._label_artist.get_text(), f"Z{first}")
        self.assertEqual(self.controller.popup.title_label.text(), f"框选范围 Z{first}")
    def test_removing_last_selection_clears_selector(self):
        self.refresh()
        self.assertTrue(self.host.axis_crop_selectors)

        self.assertTrue(self.controller.remove_selection(self.controller.active_selection_id))

        self.assertEqual(self.host.axis_crop_selectors, {})
        self.assertIsNone(self.host.axis_crop_selector)
        self.assertTrue(self.host.plotter.render.called)

    def test_all_selectors_share_blit_and_background(self):
        self.controller.add_selection()
        self.refresh()
        selectors = list(self.host.axis_crop_selectors.values())
        press = self.event("button_press_event", (5, 5))
        self.host.canvas_2d.callbacks.process("button_press_event", press)
        move = self.event("motion_notify_event", (6, 6))
        self.host.canvas_2d.callbacks.process("motion_notify_event", move)

        self.assertTrue(self.host._axis_crop_selector_will_blit(move))
        artists = self.host._active_2d_blit_artists()
        for selector in selectors:
            self.assertTrue(all(artist in artists for artist in selector.artists))
        background = object()
        self.host.ax_2d._arpes_preview_background = background
        self.host._sync_active_2d_blit_background()
        self.assertTrue(all(selector.background is background for selector in selectors))
        release = self.event("button_release_event", (6, 6))
        self.host.canvas_2d.callbacks.process("button_release_event", release)

    def test_crop_uses_only_the_single_draft_and_leaves_selection_boxes(self):
        first = self.controller.active_selection_id
        second = self.controller.add_selection()
        selections_before = dict(self.controller.selections_for_page())
        # 两个工具互斥：执行裁剪时用裁剪工具的草稿，框选盒框原样保留。
        self.controller.enabled = False
        self.host.crop_controller.enabled = True
        self.host.crop_controller.activate("image", self.host.current_render_context)
        draft = self.host.crop_controller.ensure_draft()
        source = AnalysisPageSpec(
            "axis", "XY", "axis_integral", "data_process",
            params={"axis_index": 2, "low": 1, "up": 2, "mid": 1},
        )
        added = []
        self.host.left_workspace = SimpleNamespace(
            current_spec=lambda: source, add_page=added.append
        )
        self.host._render_exact_ready = True
        self.host._compute_render_context = lambda _spec: _image_context()
        self.host._persist_active_page_state = Mock()
        self.host._make_unique_page_title = lambda title: title
        self.host._make_page_id = lambda: "child"
        self.host.rotation_angle = 0.0

        self.host.on_cut()

        self.assertEqual(len(added), 1)
        self.assertEqual(added[0].params["crop_regions"], [draft.to_dict()])
        self.assertNotIn(first, [region.get("selection_id") for region in added[0].params["crop_regions"]])
        self.assertEqual(dict(self.controller.selections_for_page()), selections_before)
        self.assertEqual(self.controller.active_selection_id, second)
        # 执行成功后自动退出裁剪模式。
        self.assertFalse(self.host.crop_controller.enabled)


class RotationSelectionCoexistenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = os.path.join(self.temp.name, "source.npz")
        synthetic_npz(path, seed=19, descending=True)
        self.window = control_window()
        self.addCleanup(self.window.close)
        self.assertTrue(self.window.load_data(path))
        identity = self.window.core.source_identity
        if identity is not None and identity.future is not None:
            identity.future.result(timeout=30)
        source = self.window.left_workspace.current_spec()
        self.spec = self.window._build_canvas_axis_slice_spec(source, 2)
        self.assertIsNotNone(self.spec)
        self.window.left_workspace.add_page(self.spec)
        self.window.show()
        self.window._render_active_page(RenderQuality.EXACT, RefreshCause.DATA_SOURCE)
        self.window.canvas_2d.draw()
        self.app.processEvents()

    def assert_rotation_panel_visible(self):
        overlay = self.window.canvas_tool_overlay
        self.assertTrue(overlay.rotation_panel.isVisible())
        self.assertTrue(overlay.rotation_button.isChecked())

    def test_rotation_panel_coexists_with_both_box_tools(self):
        overlay = self.window.canvas_tool_overlay
        crop = self.window.crop_controller
        selection = self.window.selection_controller

        overlay.selection_button.click()
        self.assertTrue(overlay.selection_panel.isVisible())
        overlay.show_rotation_panel()
        self.assertTrue(overlay.selection_panel.isVisible())
        self.assert_rotation_panel_visible()

        overlay.close_selection_panel()
        overlay.close_rotation_panel(commit=False)
        overlay.show_rotation_panel()
        overlay.selection_button.click()
        self.assertTrue(overlay.selection_panel.isVisible())
        self.assertTrue(selection.enabled)
        self.assertFalse(crop.enabled)
        self.assert_rotation_panel_visible()
        overlay.close_selection_panel()

        # 裁剪工具打开：框选工具主动置灰，浮窗与盒框都收起来。
        overlay.show_rotation_panel()
        self.window.btn_tb_crop.click()
        self.assertTrue(self.window.btn_tb_crop.isChecked())
        self.assertTrue(crop.enabled)
        self.assertTrue(crop.popup.isVisible())
        self.assertFalse(selection.enabled)
        self.assertFalse(selection.popup.isVisible())
        self.assertFalse(overlay.selection_button.isChecked())
        self.assert_rotation_panel_visible()
        self.window.btn_tb_crop.click()
        self.assert_rotation_panel_visible()

    def test_rotation_preview_and_exact_refresh_preserve_2d_selection_geometry(self):
        window = self.window
        overlay = window.canvas_tool_overlay
        controller = window.selection_controller
        overlay.set_selection_panel_visible(True)
        window.selection_controller.activate(
            window.left_workspace.current_spec().page_id, window.current_render_context
        )
        window.selection_controller.enabled = True
        first = controller.active_selection_id
        second = controller.add_selection()
        self.assertIsNotNone(first)
        controller.set_selection(
            CropSelection("2d", ("X", "Y"), (-0.5, 0.5, -1.0, 1.0)),
            notify=False,
        )
        window._render_active_page(RenderQuality.EXACT, RefreshCause.DATA_SOURCE)
        window.canvas_2d.draw()
        drafts_before = dict(controller.selections_for_page())
        extents_before = {
            selection_id: selector.extents
            for selection_id, selector in window.axis_crop_selectors.items()
        }
        self.assertEqual(set(extents_before), {first, second})
        overlay.show_rotation_panel()

        window.on_rotation_angle_preview(18.0)
        window._render_active_page(RenderQuality.PREVIEW, RefreshCause.ROTATION)

        self.assertEqual(controller.active_selection_id, second)
        self.assertEqual(dict(controller.selections_for_page()), drafts_before)
        self.assertEqual(set(window.axis_crop_selectors), {first, second})
        for selection_id, extents in extents_before.items():
            np.testing.assert_allclose(
                window.axis_crop_selectors[selection_id].extents, extents
            )
        self.assert_rotation_panel_visible()

        window.on_rotation_angle_changed(27.0)
        window._render_active_page(RenderQuality.EXACT, RefreshCause.ROTATION)

        self.assertEqual(controller.active_selection_id, second)
        self.assertEqual(dict(controller.selections_for_page()), drafts_before)
        self.assertEqual(set(window.axis_crop_selectors), {first, second})
        for selection_id, extents in extents_before.items():
            np.testing.assert_allclose(
                window.axis_crop_selectors[selection_id].extents, extents
            )
        self.assert_rotation_panel_visible()


class SelectionModeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_enhancement_entry_closes_master_selection_mode(self):
        host = My3DAnalyzer.__new__(My3DAnalyzer)
        host.canvas_tool_overlay = SimpleNamespace(close_selection_panel=Mock())
        with patch.object(
            EnhancementInteractionMixin, "_add_enhancement_region", return_value="created"
        ) as add_region:
            self.assertEqual(host._add_enhancement_region(), "created")
        host.canvas_tool_overlay.close_selection_panel.assert_called_once_with()
        add_region.assert_called_once_with()

    def test_box_tools_are_mutually_exclusive_and_keep_their_own_state(self):
        parent = QWidget()
        crop = CropController(parent)
        crop.activate("image", _image_context())
        selection = SelectionBoxController(parent)
        selection.activate("image", _image_context())
        host = My3DAnalyzer.__new__(My3DAnalyzer)
        host.crop_controller = crop
        host.selection_controller = selection
        overlay = CanvasToolOverlay(parent)
        # 工具条与按钮按视图持有：宿主属性读的是当前活动视图那一套。
        host.__dict__["_active_surfaces"] = SimpleNamespace(
            canvas_tool_overlay=overlay,
            interaction=ViewInteraction(),
            plotter=SimpleNamespace(render=Mock()),
        )
        host.path_slice_controller = Mock()
        host._clear_enhancement_interaction = Mock()
        host._can_show_interactive_box = lambda: False
        host._restore_volume_opacity_if_dimmed = Mock()
        host._clear_interactive_box = Mock()
        host._refresh_axis_crop_interaction = Mock()
        host.left_workspace = SimpleNamespace(current_spec=lambda: None)
        host.current_render_context = None
        host._update_crop_cursor = Mock()
        host.timeline_bar = SimpleNamespace(
            switch_flip=SimpleNamespace(isChecked=lambda: False)
        )
        overlay.selection_toggled.connect(
            lambda checked: host.on_selection_toggled(checked)
        )
        host.btn_tb_crop.toggled.connect(
            lambda checked: host.on_toggle_interactive_box(checked)
        )
        parent.show()

        # 打开裁剪工具：只补一个草稿，直接给范围浮窗（裁剪 / 置空在浮窗里）。
        host.btn_tb_crop.click()
        self.assertEqual(host._box_mode(), "crop")
        self.assertTrue(crop.enabled)
        self.assertIsNotNone(crop.selection)
        self.assertTrue(crop.popup.isVisible())
        self.assertFalse(selection.enabled)
        self.assertFalse(overlay.selection_button.isChecked())
        self.assertFalse(overlay.selection_panel.isVisible())
        self.assertEqual(len(selection.entries_for_page("image")), 0)

        # 再点框选：裁剪主动置灰、浮窗收起，框选补第一个编号盒框。
        overlay.selection_button.click()
        self.assertEqual(host._box_mode(), "box_select")
        self.assertFalse(crop.enabled)
        self.assertFalse(crop.popup.isVisible())
        self.assertFalse(host.btn_tb_crop.isChecked())
        self.assertTrue(selection.enabled)
        self.assertEqual(selection.active_selection_id, 1)
        self.assertTrue(overlay.selection_panel.isVisible())

        # 反向：裁剪置黑，框选按钮主动置灰、浮窗收起、盒框留在页面里。
        host.btn_tb_crop.click()
        self.assertEqual(host._box_mode(), "crop")
        self.assertTrue(crop.enabled)
        self.assertFalse(selection.enabled)
        self.assertFalse(selection.popup.isVisible())
        self.assertFalse(overlay.selection_button.isChecked())
        self.assertEqual(len(selection.entries_for_page("image")), 1)

        # 关掉工具：两个控制器都停用，各自的草稿 / 盒框留着。
        host.btn_tb_crop.click()
        self.assertEqual(host._box_mode(), "none")
        self.assertFalse(crop.enabled)
        self.assertFalse(selection.enabled)
        self.assertIsNotNone(crop.selection_for_page("image"))
        self.assertEqual(len(selection.entries_for_page("image")), 1)
        crop.clear()
        selection.clear()
        parent.close()
        parent.deleteLater()

class _FakeBoxWidget:
    def __init__(self, callback, bounds):
        self.callback = callback
        self.bounds = tuple(bounds)
        self.observers = {}
        self.enabled = True

    def PlaceWidget(self, bounds):
        self.bounds = tuple(bounds)
        self.callback(SimpleNamespace(bounds=self.bounds))

    def invoke(self, bounds):
        self.bounds = tuple(bounds)
        self.callback(SimpleNamespace(bounds=self.bounds))

    def AddObserver(self, event, callback):
        self.observers[event] = callback

    def Off(self):
        self.enabled = False


class _FakePlotter:
    def __init__(self):
        self.box_widgets = []
        self.render = Mock()
        self.clear_box_widgets = Mock(side_effect=self._clear)

    def _clear(self):
        for widget in self.box_widgets:
            widget.Off()
        self.box_widgets.clear()

    def add_box_widget(self, callback, bounds, **kwargs):
        widget = _FakeBoxWidget(callback, bounds)
        widget.rotation_enabled = kwargs.get("rotation_enabled")
        widget.PlaceWidget(bounds)
        self.box_widgets.append(widget)
        return widget


class MultiRegion3DTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.parent = QWidget()
        self.context = _volume_context()
        self.core = AnalyzerCore()
        self.core.raw_data = self.context["data"]
        self.core.coords = self.context["coords"]
        self.host = My3DAnalyzer.__new__(My3DAnalyzer)
        self.host.core = self.core
        self.host._full_domain_spatial_shape = lambda: self.core.raw_data.shape
        # 多盒框 = 框选工具：每页独立编号池；裁剪工具另持一份、保持关闭。
        self.host.crop_controller = CropController(self.parent)
        self.selection = self.host.selection_controller = SelectionBoxController(self.parent)
        self.selection.enabled = True
        self.selection.activate("home", self.context)
        self.selection.add_selection()
        self.host.current_render_context = self.context
        self.host.timeline_bar = SimpleNamespace(
            switch_flip=SimpleNamespace(isChecked=lambda: False)
        )
        self.host.plotter = _FakePlotter()
        self.host._can_show_interactive_box = lambda: True
        self.host._restore_volume_opacity_if_dimmed = Mock()
        self.host._crop_box_widgets = {}
        self.host._crop_box_widget_ids = {}
        self.host._crop_box_signatures = {}
        self.host._crop_box_syncing_ids = set()
        self.host._crop_box_widget = None
        self.host._box_interacting = False
        self.selection.selection_changed.connect(
            lambda: self.host._on_selection_selection_changed()
        )

    def tearDown(self):
        self.selection.clear()
        self.parent.close()
        self.parent.deleteLater()

    def test_multiple_boxes_bind_ids_and_only_active_box_syncs_controls(self):
        first = self.selection.active_selection_id
        original_first = self.selection.selection
        second = self.selection.add_selection()
        original_second = self.selection.selection
        self.host._rebuild_interactive_box()

        self.assertEqual(set(self.host._crop_box_widgets), {first, second})
        self.assertEqual(dict(self.selection.selections_for_page())[first], original_first)
        self.assertEqual(dict(self.selection.selections_for_page())[second], original_second)
        first_logical = (0, 2, 1, 4, 2, 5)
        first_render = self.core.logical_to_render_bounds(first_logical, self.core.raw_data.shape, clamp=False)
        self.host._crop_box_widgets[first].invoke(first_render)

        drafts = dict(self.selection.selections_for_page())
        self.assertEqual(self.selection.active_selection_id, first)
        np.testing.assert_allclose(self.host._crop_logical_bounds(drafts[first]), first_logical)
        self.assertEqual(drafts[second], original_second)
        np.testing.assert_allclose(self.host.precise_logical_bounds, first_logical)
        self.assertIs(self.host._crop_box_widget, self.host._crop_box_widgets[first])

        second_logical = (1, 3, 0, 2, 1, 4)
        second_render = self.core.logical_to_render_bounds(second_logical, self.core.raw_data.shape, clamp=False)
        self.host._crop_box_widgets[second].invoke(second_render)
        drafts = dict(self.selection.selections_for_page())
        np.testing.assert_allclose(self.host._crop_logical_bounds(drafts[second]), second_logical)
        np.testing.assert_allclose(self.host._crop_logical_bounds(drafts[first]), first_logical)
        np.testing.assert_allclose(self.host.precise_logical_bounds, second_logical)

    def test_remove_selection_updates_3d_widgets_including_the_last_box(self):
        controller = self.selection
        first = controller.active_selection_id
        second = controller.add_selection()
        self.host._rebuild_interactive_box()

        self.assertTrue(controller.remove_selection(second))
        self.assertEqual(controller.active_selection_id, first)
        self.assertEqual(set(self.host._crop_box_widgets), {first})
        self.assertTrue(controller.remove_selection(first))
        self.assertIsNone(controller.selection)
        self.assertEqual(self.host._crop_box_widgets, {})
        self.assertIsNone(self.host._crop_box_widget)
        self.host._restore_volume_opacity_if_dimmed.assert_called()

    def test_clear_removes_all_crop_boxes_but_preserves_enhancement_box(self):
        self.selection.add_selection()
        self.host._rebuild_interactive_box()
        enhancement = _FakeBoxWidget(lambda _poly: None, (0, 1, 0, 1, 0, 1))
        self.host._enhancement_box_widget = enhancement
        self.host.plotter.box_widgets.append(enhancement)

        self.host._clear_interactive_box()

        self.assertEqual(self.host._crop_box_widgets, {})
        self.assertIn(enhancement, self.host.plotter.box_widgets)
        self.assertTrue(enhancement.enabled)
        self.assertTrue(all(not widget.enabled for widget in self.host.plotter.box_widgets[:-1]))
        self.host.plotter.clear_box_widgets.assert_not_called()

    def test_actor_rotation_preserves_crop_box_bounds_and_active_id(self):
        controller = self.selection
        first = controller.active_selection_id
        second = controller.add_selection()
        self.host._rebuild_interactive_box()
        active_before = controller.active_selection_id
        drafts_before = dict(controller.selections_for_page())
        widgets_before = dict(self.host._crop_box_widgets)
        bounds_before = {
            selection_id: widget.bounds
            for selection_id, widget in widgets_before.items()
        }
        self.assertEqual(set(bounds_before), {first, second})
        self.assertTrue(all(
            widget.rotation_enabled is False for widget in widgets_before.values()
        ))
        self.host.volume_session = SimpleNamespace(
            active=True,
            volume=Mock(),
            _set_interactive_quality=lambda _quality: None,
            render_count=0,
        )
        self.host.left_display_stack = SimpleNamespace(
            currentWidget=lambda: self.host.plotter
        )
        self.host._rendered_rotation_angle = 0.0
        self.host._actor_preview_rotation_angle = None

        self.assertTrue(self.host._apply_rotation_actor_preview(25.0))
        self.host.volume_session.volume.SetOrientation.assert_called_with(0.0, 0.0, 25.0)
        self.host.rotation_angle = 25.0
        self.host._reset_volume_actor_transform()
        self.host._rebuild_interactive_box()

        self.assertEqual(controller.active_selection_id, active_before)
        self.assertEqual(dict(controller.selections_for_page()), drafts_before)
        self.assertEqual(self.host._crop_box_widgets, widgets_before)
        self.assertEqual({
            selection_id: widget.bounds
            for selection_id, widget in self.host._crop_box_widgets.items()
        }, bounds_before)


class EdcSnapshotAndExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_per_curve_comparison_and_log_keep_distinct_energy_axes(self):
        base = _curve("a", [0, 1], [2, 3])
        overlay = _curve("b", [10, 20, 30], [4, 5, 6])
        spec = AnalysisPageSpec(
            "cmp", "EDC", My3DAnalyzer.COMPARISON_PAGE_KIND, "data_process",
            params={
                "comparison_kind": "edc_curve",
                "x_match_policy": "per_curve",
                "base_curve": base,
                "overlay_curves": [overlay],
            },
        )
        analyzer = My3DAnalyzer.__new__(My3DAnalyzer)
        context = analyzer._get_curve_comparison_context(spec)
        self.assertEqual(len(context["curves"]), 2)
        spec.params["x_match_policy"] = "shared"
        self.assertEqual(len(analyzer._get_curve_comparison_context(spec)["curves"]), 1)

        log_spec = AnalysisPageSpec(
            "log", "log", My3DAnalyzer.LOG_1D_PAGE_KIND, "data_process",
            params={
                "x_match_policy": "per_curve",
                "base_curve": base,
                "overlay_curves": [overlay],
            },
        )
        log_context = analyzer._get_log_curve_context(log_spec)
        self.assertEqual(len(log_context["curves"]), 2)
        self.assertEqual(log_context["x_match_policy"], "per_curve")

    def test_snapshot_single_page_and_per_curve_comparison_export_without_source_data(self):
        base = _curve("a", [0, 1], [2, 3])
        overlay = _curve("b", [10, 20, 30], [4, 5, 6])
        metadata = [
            {"curve_id": "a", "kx_range": (-1, 1), "source_t_index": 2},
            {"curve_id": "b", "energy_range": (10, 30)},
        ]
        single = AnalysisPageSpec(
            "single", "single", "edc_curve", "data_process",
            params={"base_curve": base, "curve_metadata": metadata[:1]},
        )
        comparison = AnalysisPageSpec(
            "cmp", "EDC comparison", My3DAnalyzer.COMPARISON_PAGE_KIND, "data_process",
            params={
                "comparison_kind": "edc_curve",
                "x_match_policy": "per_curve",
                "base_curve": base,
                "overlay_curves": [overlay],
                "curve_metadata": metadata,
            },
        )
        analyzer = My3DAnalyzer.__new__(My3DAnalyzer)
        context = analyzer._compute_base_render_context(single)
        np.testing.assert_allclose(context["x_data"], [0, 1])
        _, _, single_data = analyzer._build_edc_export_payload(single, None, {})
        np.testing.assert_allclose(single_data["intensity"], [2, 3])
        np.testing.assert_allclose(single_data["kx_range"], [-1, 1])

        analyzer.left_workspace = SimpleNamespace(current_spec=lambda: comparison)
        analyzer.core = SimpleNamespace(raw_data=None, coords={})
        analyzer.original_raw_data = None
        analyzer.base_raw_data = None
        analyzer._render_exact_ready = True
        analyzer.btn_tb_export = QPushButton()
        analyzer.btn_tb_shot = QPushButton()
        analyzer.btn_tb_crop = QPushButton()
        analyzer.canvas_tool_overlay = SimpleNamespace(selection_button=QPushButton())
        analyzer._scope_export_metadata = lambda _descriptor, _coords: {}
        analyzer._toast_success = Mock()
        analyzer._update_export_button_states()
        self.assertTrue(analyzer.btn_tb_export.isEnabled())

        with tempfile.TemporaryDirectory() as tmp:
            single_path = os.path.join(tmp, "single_edc.npz")
            analyzer.left_workspace.current_spec = lambda: single
            analyzer._choose_export_path = lambda _title, _name: single_path
            analyzer.export_current_result()
            with np.load(single_path) as exported:
                np.testing.assert_allclose(exported["E"], [0, 1])
                np.testing.assert_allclose(exported["intensity"], [2, 3])

            path = os.path.join(tmp, "edc.npz")
            analyzer.left_workspace.current_spec = lambda: comparison
            analyzer._choose_export_path = lambda _title, _name: path
            analyzer.export_current_result()
            self.assertFalse(analyzer._export_allow_tabular)
            with np.load(path) as exported:
                np.testing.assert_allclose(exported["E_1"], [0, 1])
                np.testing.assert_allclose(exported["intensity_2"], [4, 5, 6])
                np.testing.assert_allclose(exported["energy_range_2"], [10, 30])

        comparison.params["x_match_policy"] = "shared"
        analyzer._update_export_button_states()
        self.assertFalse(analyzer.btn_tb_export.isEnabled())


if __name__ == "__main__":
    unittest.main()
