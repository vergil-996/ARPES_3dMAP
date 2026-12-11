"""裁剪工具（CropController / CropPopup）与宿主接线的契约。

裁剪工具每页最多一个无编号草稿，浮窗底部并排「裁剪」「置空」一键执行；框选工具另有
自己的控制器（tests/ui/test_selection_box_controls.py）。两工具互斥：打开一个时另一个
按钮主动置灰、浮窗收起。
"""
import os
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtCore import QEvent, QPoint, Qt
from PyQt5.QtGui import QKeyEvent, QMouseEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog, QPushButton, QWidget

from bandscope.app.crop_integration import CROP_BOX_KEY, CropInteractionMixin
from bandscope.ui.crop_controls import CropController
from bandscope.ui.result_workspace import AnalysisPageSpec
from bandscope.ui.selection_box_controls import SelectionBoxController
from bandscope.ui.timeline_bar import TimelineBar


def _line_context():
    return {
        "view": "1d",
        "x_data": np.arange(5.),
        "y_data": np.arange(5.),
        "xlabel": "Delay (ps)",
    }


class CropControlTests(unittest.TestCase):
    """控制器与浮窗：草稿、数值编辑、浮窗行为。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.parent = QWidget()
        self.controller = CropController(self.parent)
        self.context = _line_context()
        self.controller.activate("a", self.context)

    def tearDown(self):
        self.controller.popup.hide()
        self.controller.clear()
        self.parent.close()
        self.parent.deleteLater()

    def test_six_fields_use_plot_labels_and_disable_unrelated_axis(self):
        popup = self.controller.popup
        self.controller.enabled = True
        self.controller.ensure_draft()
        self.assertEqual(len(popup.edits), 6)
        self.assertIn("Delay", popup.labels[0].text())
        self.assertIn("Intensity", popup.labels[2].text())
        self.assertTrue(all(edit.isEnabled() for edit in popup.edits[:4]))
        self.assertFalse(any(edit.isEnabled() for edit in popup.edits[4:]))
        self.assertEqual(popup.title_label.text(), "裁剪范围")

    def test_popup_offers_crop_and_erase_only(self):
        popup = self.controller.popup
        self.controller.enabled = True
        self.controller.ensure_draft()
        # 底部并排「裁剪」「置空」：一键直接执行，没有「移除选区」。
        self.assertEqual(popup.crop_button.text(), "裁剪")
        self.assertEqual(popup.erase_button.text(), "置空")
        self.assertTrue(popup.crop_button.isEnabled())
        self.assertTrue(popup.erase_button.isEnabled())
        self.assertFalse(hasattr(popup, "remove_button"))
        self.assertFalse(hasattr(popup, "apply_button"))

        applied = []
        self.controller.apply_requested.connect(applied.append)
        popup.crop_button.click()
        popup.erase_button.click()
        self.assertEqual(applied, ["crop", "erase"])

        # 没有草稿时两个动作都置灰（仍然可点不到）。
        self.controller.set_selection(None)
        self.assertFalse(popup.crop_button.isEnabled())
        self.assertFalse(popup.erase_button.isEnabled())

    def test_valid_edits_emit_once_and_invalid_edits_never_apply(self):
        changes, applications = [], []
        self.controller.enabled = True
        self.controller.ensure_draft()
        self.controller.selection_changed.connect(lambda: changes.append(True))
        self.controller.apply_requested.connect(applications.append)
        self.controller.popup.edits[0].setText("1")
        self.assertTrue(self.controller.commit_edits())
        self.assertEqual(changes, [True])
        self.assertEqual(self.controller.selection.bounds[0], 1)
        self.controller.popup.edits[1].setText("nan")
        self.controller.popup.crop_button.click()
        self.assertEqual(applications, [])
        self.assertEqual(self.controller.selection.bounds[1], 4)
        self.assertTrue(self.controller.popup.error_label.text())

    def test_activate_only_restores_and_ensure_draft_creates_one_draft(self):
        # activate 只恢复：这一页还没有草稿，不会顺手新建。
        self.assertIsNone(self.controller.selection)
        draft = self.controller.ensure_draft()
        self.assertIsNotNone(draft)
        self.assertEqual(self.controller.selection, draft)
        self.assertEqual(draft.bounds, (0, 4, 0, 4))
        # 再补一次拿到同一个草稿：每页最多一个。
        self.assertEqual(self.controller.ensure_draft(), draft)

        self.controller.activate("b", self.context)
        self.assertIsNone(self.controller.selection)
        self.controller.activate("a", self.context)
        self.assertEqual(self.controller.selection, draft)

    def test_drafts_are_per_page_while_mode_is_global(self):
        self.controller.enabled = True
        original = replace(self.controller.ensure_draft(), bounds=(1, 3, 1, 3))
        self.controller.set_selection(original)
        self.controller.activate("b", self.context)
        self.assertIsNone(self.controller.selection)
        other = self.controller.ensure_draft()
        self.assertEqual(other.bounds, (0, 4, 0, 4))
        self.controller.activate("a", self.context, e_flip=True)
        self.assertEqual(self.controller.selection.bounds, original.bounds)
        self.assertTrue(self.controller.selection.e_flip)
        # 模式是窗口级开关，换页不改它。
        self.assertTrue(self.controller.enabled)

    def test_ensure_draft_uses_the_cached_context_after_a_contextless_activate(self):
        context = {
            "view": "2d",
            "data": np.ones((11, 11)),
            "slice_info": {"axis": 1},
            "coords": {"X": np.arange(11.), "E": np.arange(11.)},
        }
        self.controller.activate("image", context, e_flip=True)
        self.assertIsNone(self.controller.selection)
        draft = self.controller.ensure_draft()
        # 二维草稿内缩一成：整幅选框贴在坐标轴上没法拖。
        self.assertEqual(draft.bounds, (1, 9, 1, 9))
        self.assertTrue(draft.e_flip)
        for _ in range(3):
            self.controller.activate("image", context, e_flip=True)
            self.assertEqual(self.controller.selection, draft)

        # 上下文为 None 时保留缓存：再补草稿仍按这一页的坐标系。
        self.controller.activate("image", None, e_flip=True)
        self.assertEqual(self.controller.selection, draft)
        self.controller.set_selection(None, notify=False)
        restored = self.controller.ensure_draft()
        self.assertIsNotNone(restored)
        self.assertEqual(restored.bounds, (1, 9, 1, 9))

        self.controller.activate("missing", None)
        self.assertIsNone(self.controller.selection)
        self.assertIsNotNone(self.controller.selection_for_page("image"))

    def test_remove_page_and_clear_drop_drafts(self):
        self.controller.enabled = True
        first = replace(self.controller.ensure_draft(), bounds=(1, 3, 1, 3))
        self.controller.set_selection(first, notify=False)
        self.controller.activate("b", self.context)
        self.assertIsNotNone(self.controller.ensure_draft())

        self.controller.remove_page("a")
        self.assertIsNone(self.controller.selection_for_page("a"))
        self.assertIsNotNone(self.controller.selection_for_page("b"))

        self.controller.remove_page("b")
        self.assertIsNone(self.controller.page_id)
        self.assertIsNone(self.controller.selection)
        self.assertFalse(self.controller.enabled)

        self.controller.clear()
        self.assertEqual(self.controller.selection_for_page("a"), None)
        self.controller.activate("a", self.context)
        self.assertIsNone(self.controller.selection)

    def test_popup_clamps_to_screen_and_escape_preserves_draft(self):
        popup = self.controller.popup
        self.controller.enabled = True
        self.controller.ensure_draft()
        screen = self.app.primaryScreen().availableGeometry()
        popup.show_at(screen.bottomRight())
        self.assertLessEqual(popup.geometry().right(), screen.right())
        self.assertLessEqual(popup.geometry().bottom(), screen.bottom())
        selection = self.controller.selection
        QTest.keyClick(popup.edits[0], Qt.Key_Escape)
        self.assertFalse(popup.isVisible())
        # Esc 只收浮窗，草稿原样保留。
        self.assertEqual(self.controller.selection, selection)
        self.assertTrue(self.controller.enabled)

    def test_popup_yields_to_a_host_owned_dialog_and_comes_back(self):
        popup = self.controller.popup
        popup.show_at(QPoint(10, 10))
        self.assertTrue(popup.isVisible())

        dialog = QDialog(self.parent)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        for _ in range(3):
            QApplication.processEvents()
        # 非模态对话框在前：范围浮窗不能让位压到它上面。
        self.assertFalse(popup.isVisible())

        dialog.close()
        for _ in range(3):
            QApplication.processEvents()
        self.assertTrue(popup.isVisible())

    def test_canvas_bar_state_has_no_legacy_crop_widgets_or_serialized_mode(self):
        bar = TimelineBar()
        self.assertFalse(hasattr(bar, "switch_coord"))
        self.assertFalse(hasattr(bar, "btn_cut"))
        self.assertNotIn("switch_coord", bar.export_state())
        self.assertNotIn("slice_values", bar.export_state())
        self.assertTrue(hasattr(bar, "edit_rotation"))
        bar.deleteLater()


class _CropToolHost(CropInteractionMixin):
    """最小宿主：混入 + 只填被调用到的属性（不需要 OpenGL / 完整主窗口）。"""

    def __init__(self):
        # 浮窗按视图让位：宿主窗口得先存在，浮窗才有可让位的对象。
        self._parent = QWidget()
        self._parent.resize(640, 480)
        self._parent.show()
        self.crop_controller = CropController(self._parent)
        self.selection_controller = SelectionBoxController(self._parent)
        self.btn_tb_crop = QPushButton()
        self.btn_tb_crop.setCheckable(True)
        self.btn_tb_crop.toggled.connect(self.on_toggle_interactive_box)
        self.selection_button = QPushButton()
        self.selection_button.setCheckable(True)
        self.selection_button.toggled.connect(self.on_selection_toggled)
        self.canvas_tool_overlay = SimpleNamespace(selection_button=self.selection_button)
        self.canvas_2d = QWidget()
        self.plotter = SimpleNamespace(interactor=QWidget(), render=Mock())
        self.current_render_context = None
        self.timeline_bar = SimpleNamespace(
            switch_flip=SimpleNamespace(isChecked=lambda: False)
        )
        self._can_show_interactive_box = lambda: False
        self._restore_volume_opacity_if_dimmed = Mock()
        self._clear_interactive_box = Mock()
        self._refresh_axis_crop_interaction = Mock()
        self._update_crop_cursor = Mock()
        self._show_axis_title_menu = Mock()
        self.context = _line_context()
        self.source = AnalysisPageSpec("src", "源", "home", "data")
        self.pages = []
        self.left_workspace = SimpleNamespace(
            current_spec=lambda: self.source, add_page=self.pages.append
        )
        self._render_exact_ready = True
        self._compute_render_context = lambda spec: dict(self.context)
        self._persist_active_page_state = Mock()
        self._make_unique_page_title = lambda title: title
        self._make_page_id = Mock(side_effect=["child1", "child2", "child3"])

    def activate_page(self, page_id, context=None):
        context = self.context if context is None else context
        self.current_render_context = context
        self._activate_crop_context(SimpleNamespace(page_id=page_id), context)

    def close(self):
        self.crop_controller.clear()
        self.selection_controller.clear()
        self.crop_controller.popup.hide()
        self.selection_controller.popup.hide()
        self._parent.close()
        self._parent.deleteLater()


class CropToolHostTests(unittest.TestCase):
    """宿主接线：工具互斥、草稿时机、自动退场、事件过滤。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_opening_the_tool_gives_one_unnamed_draft_and_the_range_popup(self):
        host = _CropToolHost()
        self.addCleanup(host.close)
        host.activate_page("p1")
        self.assertIsNone(host.crop_controller.selection)

        host.btn_tb_crop.click()

        self.assertEqual(host._box_mode(), "crop")
        self.assertIsNotNone(host.crop_controller.selection)
        self.assertTrue(host.crop_controller.popup.isVisible())
        self.assertEqual(host._active_box_key(), CROP_BOX_KEY)
        entries = host._visible_box_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][0], CROP_BOX_KEY)
        # 裁剪草稿没有标号（标号只属于框选盒框）。
        self.assertEqual(entries[0][2], "")

        host.btn_tb_crop.click()
        self.assertEqual(host._box_mode(), "none")
        self.assertFalse(host.crop_controller.popup.isVisible())

    def test_page_activation_never_creates_a_draft_while_the_tool_is_off(self):
        host = _CropToolHost()
        self.addCleanup(host.close)
        host.activate_page("p1")
        self.assertIsNone(host.crop_controller.selection)
        self.assertIsNone(host.selection_controller.active_selection_id)

        # 开一次再关掉：模式复位后换页，新页首帧不能分到草稿盒。
        host.btn_tb_crop.click()
        host.btn_tb_crop.click()
        host.activate_page("p2")

        self.assertIsNone(host.crop_controller.selection)
        self.assertIsNone(host.crop_controller.selection_for_page("p2"))
        self.assertIsNone(host.selection_controller.active_selection_id)

    def test_crop_and_erase_exit_the_tool_after_success(self):
        host = _CropToolHost()
        self.addCleanup(host.close)
        host.activate_page("p1")
        host.btn_tb_crop.click()
        host.crop_controller.set_selection(
            replace(host.crop_controller.selection, bounds=(1, 3, 1, 3)), notify=False
        )

        host.on_cut("crop")

        self.assertEqual(len(host.pages), 1)
        self.assertTrue(host.pages[0].title.startswith("裁剪 - 源"))
        # 执行成功后自动退出源视图的裁剪模式。
        self.assertEqual(host._box_mode(), "none")
        self.assertFalse(host.crop_controller.enabled)
        self.assertFalse(host.btn_tb_crop.isChecked())
        self.assertFalse(host.crop_controller.popup.isVisible())

        host.source = AnalysisPageSpec("src2", "源二", "home", "data")
        host.activate_page("p2")
        host.btn_tb_crop.click()
        host.on_cut("erase")

        self.assertEqual(len(host.pages), 2)
        self.assertTrue(host.pages[1].title.startswith("置空 - 源二"))
        self.assertEqual(host._box_mode(), "none")
        self.assertFalse(host.crop_controller.enabled)

    def test_escape_closes_the_popup_then_leaves_the_tool(self):
        host = _CropToolHost()
        self.addCleanup(host.close)
        host.activate_page("p1")
        host.btn_tb_crop.click()
        popup = host.crop_controller.popup
        self.assertTrue(popup.isVisible())

        escape = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        self.assertTrue(host._crop_event_filter(host.canvas_2d, escape))
        self.assertFalse(popup.isVisible())
        self.assertEqual(host._box_mode(), "crop")

        self.assertTrue(host._crop_event_filter(host.plotter.interactor, escape))
        self.assertEqual(host._box_mode(), "none")

        # 工具关掉之后 Esc 不再被吞：交回给窗口。
        self.assertFalse(host._crop_event_filter(host.canvas_2d, escape))

    def test_right_click_never_opens_the_range_popup(self):
        host = _CropToolHost()
        self.addCleanup(host.close)
        host.activate_page("p1")
        host.btn_tb_crop.click()
        popup = host.crop_controller.popup
        popup.hide()
        self.assertFalse(popup.isVisible())

        press = QMouseEvent(
            QEvent.MouseButtonPress, QPoint(2, 3), QPoint(20, 30),
            Qt.RightButton, Qt.RightButton, Qt.NoModifier,
        )
        self.assertTrue(host._crop_event_filter(host.canvas_2d, press))
        QApplication.processEvents()

        self.assertFalse(popup.isVisible())
        host._show_axis_title_menu.assert_called_once()
        self.assertIs(host._show_axis_title_menu.call_args[0][0], host.canvas_2d)

    def test_light_click_on_the_3d_canvas_opens_that_box(self):
        host = _CropToolHost()
        self.addCleanup(host.close)
        host.activate_page("p1")
        host.btn_tb_crop.click()
        popup = host.crop_controller.popup
        popup.hide()
        host._crop_box_selection_at_event = Mock(return_value=CROP_BOX_KEY)
        press = QMouseEvent(
            QEvent.MouseButtonPress, QPoint(2, 3), QPoint(20, 30),
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier,
        )
        release = QMouseEvent(
            QEvent.MouseButtonRelease, QPoint(2, 3), QPoint(21, 31),
            Qt.LeftButton, Qt.NoButton, Qt.NoModifier,
        )

        self.assertFalse(host._crop_event_filter(host.plotter.interactor, press))
        self.assertFalse(host._crop_event_filter(host.plotter.interactor, release))
        host._crop_box_selection_at_event.assert_called_once()
        self.assertTrue(popup.isVisible())

        # 拖动（位移超过阈值）不误弹。
        popup.hide()
        dragged = QMouseEvent(
            QEvent.MouseButtonRelease, QPoint(2, 3), QPoint(60, 60),
            Qt.LeftButton, Qt.NoButton, Qt.NoModifier,
        )
        host._crop_event_filter(host.plotter.interactor, press)
        host._crop_event_filter(host.plotter.interactor, dragged)
        self.assertFalse(popup.isVisible())

    def test_2d_canvas_light_click_is_left_to_the_selector(self):
        host = _CropToolHost()
        self.addCleanup(host.close)
        host.activate_page("p1")
        host.btn_tb_crop.click()
        popup = host.crop_controller.popup
        popup.hide()
        host._crop_box_selection_at_event = Mock(return_value=CROP_BOX_KEY)
        press = QMouseEvent(
            QEvent.MouseButtonPress, QPoint(2, 3), QPoint(20, 30),
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier,
        )
        release = QMouseEvent(
            QEvent.MouseButtonRelease, QPoint(2, 3), QPoint(21, 31),
            Qt.LeftButton, Qt.NoButton, Qt.NoModifier,
        )

        # 二维选框自己判定轻点：事件过滤器不在 2D 画布的抬起上做命中。
        self.assertFalse(host._crop_event_filter(host.canvas_2d, press))
        self.assertFalse(host._crop_event_filter(host.canvas_2d, release))
        host._crop_box_selection_at_event.assert_not_called()
        self.assertFalse(popup.isVisible())

    def test_both_tools_use_the_same_cross_cursor(self):
        host = _CropToolHost()
        self.addCleanup(host.close)
        self.assertEqual(host.crop_controller.cursor.shape(), Qt.CrossCursor)
        self.assertEqual(host.selection_controller.cursor.shape(), Qt.CrossCursor)

    def test_range_window_keeps_the_user_position_and_follows_the_toggle(self):
        host = _CropToolHost()
        self.addCleanup(host.close)
        host.activate_page("p1")
        popup = host.crop_controller.popup
        host.btn_tb_crop.click()
        # 落到屏幕中部，拖动后的位置不会被屏幕边缘夹住。
        popup.show_at(QPoint(120, 120), view_key=None)
        start = popup.pos()

        delta = QPoint(20, 20)
        self._drag(popup, delta)
        self.assertEqual(popup.pos(), start + delta)

        # 关掉再打开回到用户拖到的位置，而不是工具条默认落点。
        host.btn_tb_crop.click()
        self.assertFalse(popup.isVisible())
        host.btn_tb_crop.click()
        self.assertEqual(popup.pos(), start + delta)

    @staticmethod
    def _drag(popup, delta):
        origin = QPoint(10, 10)
        start = popup.mapToGlobal(origin)
        for event in (
            QMouseEvent(QEvent.MouseButtonPress, origin, start,
                        Qt.LeftButton, Qt.LeftButton, Qt.NoModifier),
            QMouseEvent(QEvent.MouseMove, origin + delta, start + delta,
                        Qt.NoButton, Qt.LeftButton, Qt.NoModifier),
            QMouseEvent(QEvent.MouseButtonRelease, origin + delta, start + delta,
                        Qt.LeftButton, Qt.NoButton, Qt.NoModifier),
        ):
            QApplication.sendEvent(popup, event)


if __name__ == "__main__":
    unittest.main()
