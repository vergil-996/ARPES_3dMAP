import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from bandscope.core.display_style import new_display_style
from bandscope.processing.local_enhancement import cumulative_histogram
from bandscope.ui import theme
from bandscope.builtin.display_controls.levels_controls import ColormapRangeEditor, LevelsEditor
from tests.support.pixels import render_unit_image


def drag_to(widget, position):
    event = QMouseEvent(
        QEvent.MouseMove, QPointF(position), Qt.NoButton, Qt.LeftButton, Qt.NoModifier,
    )
    QApplication.sendEvent(widget, event)


def grab_pixel(widget, x, y):
    # 以 1:1 逻辑像素渲染，避免系统缩放把相邻取样行混到同一物理行。
    image = render_unit_image(widget)
    return image.pixelColor(int(round(x)), int(round(y)))


class LevelsEditorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_editor(self):
        editor = LevelsEditor()
        editor.resize(300, editor.height())
        editor.set_statistics(cumulative_histogram(np.array([1.0, 2.0, 2.0, 5.0])), (1.0, 5.0))
        editor.show()
        self.addCleanup(editor.close)
        self.addCleanup(editor.deleteLater)
        return editor

    def assert_handle_focus_lifecycle(self, editor, handle_name):
        editor.activateWindow()
        QApplication.processEvents()
        position = editor._handle_positions()[handle_name]
        y = int(round(editor._handle_center_y()))
        point = QPoint(int(round(position)), y)
        QTest.mousePress(editor, Qt.LeftButton, pos=point)
        self.assertTrue(editor.hasFocus())
        QTest.mouseRelease(editor, Qt.LeftButton, pos=point)
        self.assertFalse(editor.hasFocus())

        editor.setFocus()
        self.assertTrue(editor.hasFocus())
        QApplication.sendEvent(editor, QEvent(QEvent.Leave))
        self.assertFalse(editor.hasFocus())

    def test_levels_handle_clears_focus_on_release_and_leave(self):
        editor = self.make_editor()
        self.assert_handle_focus_lifecycle(editor, "gray")

    def test_colormap_handle_clears_focus_on_release_and_leave(self):
        editor = ColormapRangeEditor("gray")
        editor.resize(300, editor.height())
        editor.show()
        self.addCleanup(editor.close)
        self.addCleanup(editor.deleteLater)
        self.assert_handle_focus_lifecycle(editor, "cmap_low")

    def test_black_white_drag_preserves_gamma_and_gray_keyboard_direction(self):
        editor = self.make_editor()
        positions = editor._handle_positions()
        self.assertLess(positions["black"], positions["gray"])
        self.assertLess(positions["gray"], positions["white"])

        start = positions["black"]
        original_gamma = editor.gray.value()
        target_x = int(round(start + 12))
        track_y = editor._track_rect().center().y()
        QTest.mousePress(editor, Qt.LeftButton, pos=QPoint(int(round(start)), track_y))
        drag_to(editor, QPoint(target_x, track_y))
        QTest.mouseRelease(editor, Qt.LeftButton, pos=QPoint(target_x, track_y))
        self.assertEqual(editor.gray.value(), original_gamma)
        self.assertGreater(editor.black.value(), 0)
        positions = editor._handle_positions()
        self.assertLessEqual(positions["black"], positions["gray"])
        self.assertLessEqual(positions["gray"], positions["white"])

        editor._active_name = "gray"
        editor.setFocus()
        before = editor._info()["gray_pos"]
        QTest.keyClick(editor, Qt.Key_Left)
        self.assertLess(editor._info()["gray_pos"], before)
        self.assertGreater(editor.gray.value(), original_gamma)

        gamma = editor.gray.value()
        white_x = int(round(editor._handle_positions()["white"]))
        QTest.mousePress(editor, Qt.LeftButton, pos=QPoint(white_x, track_y))
        drag_to(editor, QPoint(white_x - 12, track_y))
        QTest.mouseRelease(editor, Qt.LeftButton, pos=QPoint(white_x - 12, track_y))
        self.assertEqual(editor.gray.value(), gamma)

    def test_handle_fills_match_timeline_palette_in_both_themes(self):
        editor = self.make_editor()
        original = theme.current_theme()
        try:
            for name in ("dark", "light"):
                theme.set_theme(name)
                QApplication.processEvents()
                y = editor._track_rect().center().y()
                positions = editor._handle_positions()
                colors = {
                    handle: grab_pixel(editor, positions[handle], y)
                    for handle in ("black", "gray", "white")
                }
                self.assertEqual(colors["black"].name(), theme.RANGE_HANDLE_DARK_FILL.lower())
                self.assertEqual(colors["gray"].name(), theme.RANGE_HANDLE_MID_FILL.lower())
                self.assertEqual(colors["white"].name(), theme.RANGE_HANDLE_LIGHT_FILL.lower())
                self.assertLess(colors["black"].lightness(), colors["gray"].lightness())
                self.assertLess(colors["gray"].lightness(), colors["white"].lightness())
        finally:
            theme.set_theme(original)

    def test_input_handles_have_top_highlights_and_bottom_shading(self):
        editor = self.make_editor()
        QApplication.processEvents()
        positions = editor._handle_positions()
        y = editor._track_rect().center().y()

        for name in ("black", "gray"):
            with self.subTest(handle=name):
                center = grab_pixel(editor, positions[name], y)
                self.assertGreater(grab_pixel(editor, positions[name], y - 5).lightness(), center.lightness())
                self.assertLess(grab_pixel(editor, positions[name], y + 5).lightness(), center.lightness())
        white = grab_pixel(editor, positions["white"], y)
        self.assertLess(grab_pixel(editor, positions["white"], y + 5).lightness(), white.lightness())

    def test_black_to_gray_track_segment_stays_dark_inside_groove(self):
        editor = self.make_editor()
        original = theme.current_theme()
        try:
            for name in ("dark", "light"):
                theme.set_theme(name)
                QApplication.processEvents()
                y = editor._track_rect().center().y()
                positions = editor._handle_positions()
                black_x = (positions["black"] + positions["gray"]) / 2.0
                selected_x = (positions["gray"] + positions["white"]) / 2.0
                above = grab_pixel(editor, black_x, y - 1)
                center = grab_pixel(editor, black_x, y)
                below = grab_pixel(editor, black_x, y + 1)
                selected = grab_pixel(editor, selected_x, y)
                self.assertLess(center.lightness(), selected.lightness())
                self.assertLess(above.lightness(), center.lightness())
                self.assertGreaterEqual(len({above.getRgb(), center.getRgb(), below.getRgb()}), 2)
        finally:
            theme.set_theme(original)

    def test_gray_to_white_selection_retains_groove_shading(self):
        editor = self.make_editor()
        original = theme.current_theme()
        try:
            for name in ("dark", "light"):
                theme.set_theme(name)
                QApplication.processEvents()
                y = editor._track_rect().center().y()
                positions = editor._handle_positions()
                x = (positions["gray"] + positions["white"]) / 2.0
                above = grab_pixel(editor, x, y - 1)
                center = grab_pixel(editor, x, y)
                below = grab_pixel(editor, x, y + 1)
                self.assertLess(above.lightness(), center.lightness())
                self.assertGreaterEqual(len({above.getRgb(), center.getRgb(), below.getRgb()}), 3)
        finally:
            theme.set_theme(original)

    def test_output_range_handles_use_timeline_fills(self):
        editor = ColormapRangeEditor("gray")
        editor.resize(300, editor.height())
        editor.show()
        self.addCleanup(editor.close)
        self.addCleanup(editor.deleteLater)
        y = editor._handle_center_y()
        positions = editor._handle_positions()
        self.assertEqual(
            grab_pixel(editor, positions["cmap_low"], y).name(),
            theme.RANGE_HANDLE_DARK_FILL.lower(),
        )
        self.assertEqual(
            grab_pixel(editor, positions["cmap_high"], y).name(),
            theme.RANGE_HANDLE_LIGHT_FILL.lower(),
        )
        self.assertGreater(
            y - editor.HOUSE_HEIGHT / 2.0, editor._track_rect().bottom(),
        )
        self.assertGreaterEqual(editor.height(), editor.LABEL_TOP + 16)

    def test_output_handles_have_house_shaped_relief(self):
        editor = ColormapRangeEditor("gray")
        editor.resize(300, editor.height())
        editor.show()
        self.addCleanup(editor.close)
        self.addCleanup(editor.deleteLater)
        QApplication.processEvents()
        positions = editor._handle_positions()
        y = editor._handle_center_y()

        dark_center = grab_pixel(editor, positions["cmap_low"], y)
        self.assertGreater(
            grab_pixel(editor, positions["cmap_low"], y - 3).lightness(),
            dark_center.lightness(),
        )
        self.assertLess(
            grab_pixel(editor, positions["cmap_low"], y + 4).lightness(),
            dark_center.lightness(),
        )
        light_center = grab_pixel(editor, positions["cmap_high"], y)
        self.assertLess(
            grab_pixel(editor, positions["cmap_high"], y + 4).lightness(),
            light_center.lightness(),
        )

    def test_output_colormap_retains_gradient_masks_and_groove_shading(self):
        editor = ColormapRangeEditor("viridis")
        editor.resize(300, editor.height())
        editor.show()
        self.addCleanup(editor.close)
        self.addCleanup(editor.deleteLater)
        original = theme.current_theme()
        try:
            for name in ("dark", "light"):
                theme.set_theme(name)
                editor.cmap_low.setValue(0)
                editor.cmap_high.setValue(1000)
                QApplication.processEvents()
                track = editor._track_rect()
                y = track.center().y()
                low_x = track.left() + track.width() * 0.25
                middle_x = track.left() + track.width() * 0.5
                high_x = track.left() + track.width() * 0.75
                full_low = grab_pixel(editor, low_x, y)
                full_high = grab_pixel(editor, high_x, y)
                self.assertNotEqual(full_low.getRgb(), full_high.getRgb())
                above = grab_pixel(editor, middle_x, y - 5)
                center = grab_pixel(editor, middle_x, y)
                below = grab_pixel(editor, middle_x, y + 5)
                self.assertLess(above.lightness(), center.lightness())
                self.assertNotEqual(center.getRgb(), below.getRgb())
                editor.cmap_low.setValue(300)
                editor.cmap_high.setValue(700)
                QApplication.processEvents()
                self.assertNotEqual(grab_pixel(editor, low_x, y).getRgb(), full_low.getRgb())
                self.assertNotEqual(grab_pixel(editor, high_x, y).getRgb(), full_high.getRgb())
        finally:
            theme.set_theme(original)

    def test_output_range_survives_palette_switch_and_orders_mouse_drag(self):
        editor = ColormapRangeEditor("gray")
        editor.resize(300, editor.height())
        editor.show()
        self.addCleanup(editor.close)
        self.addCleanup(editor.deleteLater)
        editor.cmap_low.setValue(200)
        editor.cmap_high.setValue(800)
        editor.set_colormap("viridis")
        self.assertEqual(editor.get_range(), (0.2, 0.8))

        low_x = int(round(editor._handle_positions()["cmap_low"]))
        y = int(round(editor._handle_center_y()))
        QTest.mousePress(editor, Qt.LeftButton, pos=QPoint(low_x, y))
        drag_to(editor, QPoint(editor.width() - 2, y))
        QTest.mouseRelease(editor, Qt.LeftButton, pos=QPoint(editor.width() - 2, y))
        self.assertLessEqual(editor.cmap_low.value(), editor.cmap_high.value())
        self.assertEqual(editor.cmap_low.value(), 800)
        editor._active_name = "cmap_high"
        editor.setFocus()
        QTest.keyClick(editor, Qt.Key_Right)
        self.assertEqual(editor.cmap_high.value(), 801)

    def make_range_editor(self):
        editor = ColormapRangeEditor("gray")
        editor.resize(300, editor.height())
        editor.show()
        self.addCleanup(editor.close)
        self.addCleanup(editor.deleteLater)
        return editor

    def drag_overlapped_handles(self, editor, offsets, press_offset=0):
        """在黑色手柄位置（可偏心）按下，按像素位移序列移动后松手。"""
        position = int(round(editor._handle_positions()["cmap_low"])) + press_offset
        y = int(round(editor._handle_center_y()))
        start = QPoint(position, y)
        QTest.mousePress(editor, Qt.LeftButton, pos=start)
        self.assertTrue(editor._dragging)
        for offset in offsets:
            drag_to(editor, QPoint(position + offset, y))
        QTest.mouseRelease(editor, Qt.LeftButton, pos=QPoint(position + (offsets[-1] if offsets else 0), y))

    def test_overlapped_output_handles_separate_by_drag_direction(self):
        editor = self.make_range_editor()
        scenarios = (
            # 标签、起始值、位移序列、偏心按下、期望 (黑, 白)
            ("最左端重合向右拉", 0, (40,), 0, lambda low, high: low == 0 and high > 0),
            ("中段重合向右拉", 500, (40,), 0, lambda low, high: low == 500 and high > 500),
            ("中段重合向左拉", 500, (-40,), 0, lambda low, high: low < 500 and high == 500),
            ("最右端重合向左拉", 1000, (-40,), 0, lambda low, high: low < 1000 and high == 1000),
            # 端点处被拉的一侧已到边界，另一枚保持原位。
            ("最左端重合向左拉", 0, (-40,), 0, lambda low, high: low == 0 and high == 0),
            ("最右端重合向右拉", 1000, (40,), 0, lambda low, high: low == 1000 and high == 1000),
            # 偏心按下时仍按相对按下位置的方向判定，不会让手柄逆着光标走。
            ("偏右按下后向右拉", 500, (6,), 4, lambda low, high: low == 500 and high > 500),
            ("偏右按下后向左拉", 500, (-6,), 4, lambda low, high: low < 500 and high == 500),
            # 只在首次移动时判定：竖直移动不算方向。
            ("竖直移动不算方向", 500, (), 0, lambda low, high: low == 500 and high == 500),
        )
        for label, start, offsets, press_offset, check in scenarios:
            with self.subTest(label):
                editor.cmap_low.setValue(start)
                editor.cmap_high.setValue(start)
                self.drag_overlapped_handles(editor, offsets, press_offset)
                low, high = editor.cmap_low.value(), editor.cmap_high.value()
                self.assertTrue(check(low, high), (low, high))

    def test_overlapped_output_handles_keep_one_handle_per_drag(self):
        editor = self.make_range_editor()
        editor.cmap_low.setValue(500)
        editor.cmap_high.setValue(500)
        # 向右拉离后回到原位并继续向左：白色停在黑色处，不会把黑色顶走。
        self.drag_overlapped_handles(editor, (40, 0, -40))
        self.assertEqual((editor.cmap_low.value(), editor.cmap_high.value()), (500, 500))
        self.assertFalse(editor._dragging)
        self.assertIsNone(editor._pending_press_x)

    def test_overlapped_output_handles_emit_paired_pressed_and_released(self):
        editor = self.make_range_editor()
        events = []
        for name in ("cmap_low", "cmap_high"):
            slider = getattr(editor, name)
            slider.sliderPressed.connect(lambda name=name: events.append(("pressed", name)))
            slider.sliderReleased.connect(lambda name=name: events.append(("released", name)))

        editor.cmap_low.setValue(500)
        editor.cmap_high.setValue(500)
        self.drag_overlapped_handles(editor, (40,))
        self.assertEqual(events, [("pressed", "cmap_high"), ("released", "cmap_high")])

        events.clear()
        editor.cmap_low.setValue(500)
        editor.cmap_high.setValue(500)
        self.drag_overlapped_handles(editor, ())
        self.assertEqual(events, [])

        events.clear()
        editor.cmap_low.setValue(200)
        editor.cmap_high.setValue(800)
        self.drag_overlapped_handles(editor, (30,))
        self.assertEqual(events, [("pressed", "cmap_low"), ("released", "cmap_low")])
        self.assertGreater(editor.cmap_low.value(), 200)
        self.assertLessEqual(editor.cmap_low.value(), editor.cmap_high.value())

    def test_deleted_editor_does_not_receive_theme_callbacks(self):
        editor = LevelsEditor()
        editor.deleteLater()
        self.app.processEvents()
        original = theme.current_theme()
        try:
            theme.set_theme("dark" if original == "light" else "light")
        finally:
            theme.set_theme(original)

    def test_page_restores_range_and_old_recipe_defaults_to_full_palette(self):
        from bandscope.builtin.display_controls.state import DisplayControlsService

        service = DisplayControlsService()
        self.addCleanup(service.close)
        style = new_display_style((10, 60, 90), "线性", (0.2, 0.8))
        service.set_display_style("page-1", style)
        self.assertEqual(service.display_style("page-1")["colormap_range"], (0.2, 0.8))
        saved = service.display_style("page-1")
        service.load_page_state("page-1", {"display_style": saved})
        self.assertEqual(service.display_style("page-1")["colormap_range"], (0.2, 0.8))
        service.load_page_state("page-1", {
            "display_style": {"levels": (7.0, 61.0, 88.0), "opacity_mode": "线性"},
        })
        self.assertEqual(service.display_style("page-1")["colormap_range"], (0.0, 1.0))


if __name__ == "__main__":
    unittest.main()
