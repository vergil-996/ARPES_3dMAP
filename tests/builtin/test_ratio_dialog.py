"""四图联动窗口的真实鼠标事件、区间运算及提交边界。"""
from __future__ import annotations

import unittest

import numpy as np
from PyQt5.QtCore import QEvent, QPointF, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDoubleSpinBox, QLineEdit

from bandscope.builtin.data.drawing_ratio_dialog import DrawingRatioDialog
from bandscope.builtin.data.ui_controller import DrawingRatioSourceAdapter
from bandscope.core.drawing_ratio import DrawingRatio
from bandscope.ui.dual_range_slider import DualRangeSlider


class RatioDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_dialog(self, *, frames=7, ratio=None):
        shape = (12, 14, 17) + ((frames,) if frames else ())
        raw = np.arange(np.prod(shape), dtype=np.float32).reshape(shape)
        coords = {k: np.linspace(3, -2, n) for k, n in zip(("X", "Y", "E", "T"), shape)}
        source = DrawingRatioSourceAdapter(
            raw_data=raw, coords=coords, display_params={"colormap": "viridis"},
            scan_interval=(1, 3), source_name="示例",
        )
        dialog = DrawingRatioDialog(source, ratio)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        dialog.resize(920, 720)
        dialog.show()
        self.app.processEvents()
        return dialog

    def drag(self, widget, start, end):
        for kind, pos in (
            (QEvent.MouseButtonPress, start), (QEvent.MouseMove, (start + end) * 0.5),
            (QEvent.MouseMove, end), (QEvent.MouseButtonRelease, end),
        ):
            button = Qt.NoButton if kind == QEvent.MouseMove else Qt.LeftButton
            held = Qt.NoButton if kind == QEvent.MouseButtonRelease else Qt.LeftButton
            self.app.sendEvent(widget, QMouseEvent(kind, pos, button, held, Qt.NoModifier))

    def test_three_dimensional_no_input_or_scan_row_focus_does_not_resize(self):
        dialog = self.make_dialog(frames=0)
        self.assertIn("示例", dialog.windowTitle())
        self.assertFalse(dialog.isModal())
        self.assertIsNone(dialog.scan_slider)
        self.assertEqual(dialog.findChildren(DualRangeSlider), [dialog.slice_slider])
        for cls in (QDoubleSpinBox, QLineEdit):
            self.assertFalse(dialog.findChildren(cls))
        for btn in (dialog.reset_button, dialog.accept_button):
            self.assertEqual(btn.text(), "")
            self.assertFalse(btn.icon().isNull())
            self.assertTrue(btn.accessibleName())
        for size in ((540, 440), (932, 718)):
            dialog.resize(*size)
            self.app.processEvents()
            before = [view.geometry() for view in dialog._views.values()]
            for key in ("XZ", "YZ", "3D", "XY"):
                QTest.mouseClick(dialog._views[key], Qt.LeftButton)
                self.app.processEvents()
                self.assertEqual(dialog._active_key, key)
                self.assertEqual(before, [view.geometry() for view in dialog._views.values()])
                self.assertLessEqual(max(r.width() for r in before) - min(r.width() for r in before), 1)
                self.assertLessEqual(max(r.height() for r in before) - min(r.height() for r in before), 1)

    def test_shared_slider_keeps_three_ranges_and_plane_order(self):
        dialog = self.make_dialog()
        self.assertEqual(len(dialog.findChildren(DualRangeSlider)), 2)
        self.assertFalse(dialog.findChildren(QLineEdit))
        for key, axis, bounds in (("XY", "E", (2, 6)), ("XZ", "Y", (4, 9)), ("YZ", "X", (7, 9))):
            QTest.mouseClick(dialog.slice_views[key], Qt.LeftButton)
            self.assertEqual(dialog.slice_slider.axis_key, axis)
            dialog.slice_slider.set_indices(*bounds)
        QTest.mouseClick(dialog.preview, Qt.LeftButton)
        self.assertEqual(dialog.slice_slider.axis_key, "X")
        self.assertEqual(dialog.slice_slider.selected_indices(), (7, 9))
        np.testing.assert_allclose(dialog.preview._planes, (
            (7 / 11, 9 / 11), (4 / 13, 9 / 13), (2 / 16, 6 / 16),
        ))
        QTest.mouseClick(dialog.slice_views["XY"], Qt.LeftButton)
        self.assertEqual(dialog.slice_slider.selected_indices(), (2, 6))
        self.assertEqual(dialog.scan_slider.selected_indices(), (1, 3))
        volume = dialog.core.raw_data[..., 1:4].sum(axis=3)
        np.testing.assert_array_equal(dialog._volume, volume)
        np.testing.assert_array_equal(dialog._slice_image("XY"), volume[:, :, 2:7].mean(axis=2))
        np.testing.assert_array_equal(dialog._slice_image("XZ"), volume[:, 4:10].mean(axis=1))
        np.testing.assert_array_equal(dialog._slice_image("YZ"), volume[7:10].mean(axis=0))

    def test_slider_focus_keeps_plain_track_and_keyboard_control(self):
        dialog = self.make_dialog()
        for slider in (dialog.slice_slider, dialog.scan_slider):
            slider.set_indices(1, 3)
            dialog.accept_button.setFocus()
            plain = slider.grab().toImage()
            slider.setFocus(Qt.TabFocusReason)
            self.assertTrue(slider.hasFocus())
            self.assertEqual(slider.grab().toImage(), plain)
            QTest.keyClick(slider, Qt.Key_Right)
            self.assertEqual(slider.selected_indices(), (2, 4))

    def test_mouse_split_collapse_move_and_scan_commit(self):
        dialog = self.make_dialog()
        for slider in (dialog.slice_slider, dialog.scan_slider):
            slider.set_indices(2, 2)

            def pos(value):
                return QPointF(slider._x_for(value), slider.TRACK_Y)

            self.drag(slider, pos(2), pos(5))
            self.assertEqual(slider.selected_indices(), (2, 5))
            self.drag(slider, pos(3), pos(4))
            self.assertEqual(slider.selected_indices(), (3, 6))
            self.drag(slider, pos(6), pos(3))
            self.assertEqual(slider.selected_indices(), (3, 3))
            self.drag(slider, pos(3), pos(0))
            self.assertEqual(slider.selected_indices(), (0, 3))
        self.assertFalse(dialog._scan_timer.isActive())
        np.testing.assert_array_equal(dialog._volume, dialog.core.raw_data[..., :4].sum(axis=3))
        self.assertTrue(dialog.ratio().is_default())

    def test_linked_corner_drag_and_reset_preserve_independent_preview(self):
        dialog = self.make_dialog()
        view = dialog.slice_views["XZ"]
        corner = view.plot_rect().topRight()
        self.drag(view, corner, corner - QPointF(22, 0))
        self.assertTrue(dialog.ratio().is_default())
        self.assertEqual(dialog._active_key, "XZ")
        self.drag(view, view.plot_rect().center(), view.plot_rect().topRight())
        self.assertTrue(dialog.ratio().is_default())
        dialog.preview.set_angles(53, 24)
        dialog.slice_slider.set_indices(0, 2)
        dialog.scan_slider.set_indices(3, 5)
        start = view.plot_rect()
        xy = dialog.slice_views["XY"].plot_rect()
        yz = dialog.slice_views["YZ"].plot_rect()
        image = view._image.cacheKey()
        angle = dialog.preview.angles()
        delta = QPointF(-24, 35)
        self.drag(view, start.topRight(), start.topRight() + delta)
        self.assertEqual(start.bottomLeft(), view.plot_rect().bottomLeft())
        self.assertAlmostEqual(dialog.ratio().x, 1 - 24 / start.width())
        self.assertAlmostEqual(dialog.ratio().e, 1 - 35 / start.height())
        self.assertEqual(dialog.ratio().y, 1)
        self.assertEqual(dialog.preview._lengths, dialog._lengths)
        self.assertEqual(view._image.cacheKey(), image)
        # 奇数像素的网格可相差 1px，核对各自在原始画幅上的变化比例。
        self.assertAlmostEqual(dialog.slice_views["XY"].plot_rect().width() / xy.width(), dialog.ratio().x)
        self.assertAlmostEqual(dialog.slice_views["YZ"].plot_rect().height() / yz.height(), dialog.ratio().e)
        dialog.reset_button.click()
        self.assertEqual(dialog.ratio(), DrawingRatio())
        self.assertEqual(dialog._active_key, "XZ")
        self.assertEqual(dialog.preview.angles(), angle)
        self.assertEqual(dialog.scan_slider.selected_indices(), (3, 5))
        self.assertEqual(dialog.slice_slider.selected_indices(), (0, 2))

    def test_click_on_overlapping_handles_does_not_select_extra_layers(self):
        dialog = self.make_dialog()
        slider = dialog.slice_slider
        slider.bind("E", np.arange(800), "", (400, 400))
        for offset in (-5, 5):
            handle = QPointF(slider.handle_center("low") + offset, slider.TRACK_Y)
            self.drag(slider, handle, handle)
            self.assertEqual(slider.selected_indices(), (400, 400))

    def test_display_changes_do_not_replace_scan_or_orientation(self):
        dialog = self.make_dialog(ratio=DrawingRatio(y=0.8))
        dialog.scan_slider.set_indices(4, 6)
        dialog.slice_slider.set_indices(1, 5)
        view = dialog.slice_views["XZ"]
        old = view._image.cacheKey()
        before = view._extent
        dialog.set_display_style({"colormap": "plasma", "e_flipped": True, "display_smoothing": "soft"})
        self.assertNotEqual(old, view._image.cacheKey())
        self.assertEqual(view._extent, before[:2] + before[2:][::-1])
        self.assertTrue(view._smooth)
        self.assertEqual(dialog.preview._planes[2], (11 / 16, 15 / 16))
        self.assertEqual(dialog.slice_slider.selected_indices(), (1, 5))
        self.assertEqual(dialog.scan_slider.selected_indices(), (4, 6))
        self.assertEqual(dialog.ratio(), DrawingRatio(y=0.8))
        np.testing.assert_array_equal(dialog.preview._volume, dialog._volume[:, :, ::-1])
        self.assertEqual(dialog.preview._display.cmap.name, "plasma")

    def test_degenerate_scan_axis_stays_on_the_only_frame(self):
        dialog = self.make_dialog(frames=1)
        self.assertFalse(dialog.scan_slider.isEnabled())
        self.assertEqual(dialog.scan_slider.selected_indices(), (0, 0))
        np.testing.assert_array_equal(dialog._volume, dialog.core.raw_data[..., 0])
