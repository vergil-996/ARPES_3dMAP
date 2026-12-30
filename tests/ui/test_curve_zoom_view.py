# -*- coding: utf-8 -*-
"""曲线缩放 Qt 薄壳与缩略图的单测（离屏）。"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from matplotlib.backend_bases import MouseEvent
from matplotlib.figure import Figure
from PyQt5.QtCore import QEvent, QPointF, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtWidgets import QApplication

from bandscope.ui.curve_zoom_view import (
    THUMBNAIL_IMAGE_SIZE,
    THUMBNAIL_MARGIN,
    THUMBNAIL_PADDING,
    CurveZoomController,
)
from bandscope.ui.mpl_canvas import BandScopeFigureCanvas


def _make_canvas():
    figure = Figure(figsize=(4.0, 3.0), dpi=100)
    canvas = BandScopeFigureCanvas(figure)
    canvas.resize(400, 300)
    axes = figure.add_subplot(111)
    x = np.linspace(0.0, 10.0, 201)
    y = np.sin(x)
    axes.plot(x, y)
    canvas.draw()
    return canvas, axes, x, y


def _send(canvas, axes, name, data_x, data_y, **kwargs):
    """在数据坐标处合成一个 matplotlib 事件并派发。"""
    px, py = axes.transData.transform((data_x, data_y))
    event = MouseEvent(name, canvas, float(px), float(py), **kwargs)
    canvas.callbacks.process(name, event)
    return event


def _send_outside(canvas, name, **kwargs):
    event = MouseEvent(name, canvas, 1.0, 1.0, **kwargs)
    canvas.callbacks.process(name, event)
    return event


class CurveZoomControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.canvas, self.axes, self.x, self.y = _make_canvas()
        self.addCleanup(self.canvas.deleteLater)
        self.auto_x = tuple(self.axes.get_xlim())
        self.auto_y = tuple(self.axes.get_ylim())
        self.controller = CurveZoomController(self.canvas, self.axes)
        self.addCleanup(self.controller.dispose)
        self.assertTrue(
            self.controller.capture_baseline(new_page=True, series=[(self.x, self.y)])
        )

    def _window(self):
        return (*self.axes.get_xlim(), *self.axes.get_ylim())

    def test_capture_uses_axes_auto_range(self):
        snapshot = self.controller.snapshot()
        self.assertTrue(snapshot["available"])
        self.assertEqual(snapshot["baseline"], [*self.auto_x, *self.auto_y])
        self.assertEqual(snapshot["window"], [*self.auto_x, *self.auto_y])

    def test_wheel_zooms_about_cursor_and_returns_on_wheel_out(self):
        width = self.auto_x[1] - self.auto_x[0]
        anchor_x = self.auto_x[0] + 0.2 * width
        _send(self.canvas, self.axes, "scroll_event", anchor_x, 0.0, step=1.0, button="up")
        x0, x1 = self.axes.get_xlim()
        self.assertAlmostEqual(x1 - x0, width / 1.25)
        self.assertAlmostEqual((anchor_x - x0) / (x1 - x0), 0.2, places=6)
        self.assertEqual(self.controller.snapshot()["requested"], [1.0, 1.0])
        _send(self.canvas, self.axes, "scroll_event", anchor_x, 0.0, step=-1.0, button="down")
        self.assertAlmostEqual(self.axes.get_xlim()[0], self.auto_x[0])
        self.assertAlmostEqual(self.axes.get_xlim()[1], self.auto_x[1])

    def test_wheel_outside_axes_is_ignored(self):
        event = _send_outside(self.canvas, "scroll_event", step=1.0, button="up")
        self.assertIsNone(event.inaxes)
        self.assertEqual(self._window(), (*self.auto_x, *self.auto_y))

    def test_left_drag_pans_and_release_ends_pan(self):
        _send(self.canvas, self.axes, "scroll_event", 5.0, 0.0, step=4.0, button="up")
        press = _send(self.canvas, self.axes, "button_press_event", 5.0, 0.0, button=1)
        self.assertTrue(self.controller.panning)
        # 按下时光标下的数据点（事件坐标是整数像素，取光标真实位置换算）。
        grabbed = self.axes.transData.inverted().transform((press.x, press.y))
        event = _send(self.canvas, self.axes, "motion_notify_event", 3.0, 0.0, button=1)
        # 被抓住的数据点跟着光标走。
        px, py = self.axes.transData.transform(grabbed)
        self.assertAlmostEqual(px, event.x, places=6)
        self.assertAlmostEqual(py, event.y, places=6)
        self.assertGreater(self.axes.get_xlim()[0], self.auto_x[0])
        _send(self.canvas, self.axes, "button_release_event", 3.0, 0.0, button=1)
        self.assertFalse(self.controller.panning)
        before = self._window()
        _send(self.canvas, self.axes, "motion_notify_event", 1.0, 0.0, button=1)
        self.assertEqual(self._window(), before)

    def test_drag_stops_at_baseline_edge(self):
        _send(self.canvas, self.axes, "button_press_event", 5.0, 0.0, button=1)
        for _ in range(6):
            _send(self.canvas, self.axes, "motion_notify_event", -50.0, 0.0, button=1)
        x0, x1, _y0, _y1 = self._window()
        self.assertGreaterEqual(x0, self.auto_x[0] - 1e-9)
        self.assertLessEqual(x1, self.auto_x[1] + 1e-9)
        self.assertAlmostEqual(x0, self.auto_x[0])

    def test_press_outside_axes_or_other_buttons_do_not_pan(self):
        before = self._window()
        _send_outside(self.canvas, "button_press_event", button=1)
        self.assertFalse(self.controller.panning)
        _send(self.canvas, self.axes, "motion_notify_event", 3.0, 0.0, button=1)
        self.assertEqual(self._window(), before)
        for button in (2, 3):
            _send(self.canvas, self.axes, "button_press_event", 5.0, 0.0, button=button)
            self.assertFalse(self.controller.panning)
            _send(self.canvas, self.axes, "motion_notify_event", 3.0, 0.0, button=button)
            self.assertEqual(self._window(), before)

    def test_set_ratio_applies_and_reset_keeps_requested(self):
        self.assertTrue(self.controller.set_ratio(4.0, 1.0))
        x0, x1 = self.axes.get_xlim()
        self.assertAlmostEqual(x1 - x0, (self.auto_x[1] - self.auto_x[0]) / 4.0)
        self.assertAlmostEqual(self.axes.get_ylim()[0], self.auto_y[0])
        self.assertAlmostEqual(self.axes.get_ylim()[1], self.auto_y[1])
        self.assertEqual(self.controller.snapshot()["requested"], [4.0, 1.0])
        self.assertTrue(self.controller.reset())
        self.assertAlmostEqual(self.axes.get_xlim()[0], self.auto_x[0])
        self.assertAlmostEqual(self.axes.get_xlim()[1], self.auto_x[1])
        self.assertEqual(self.controller.snapshot()["requested"], [4.0, 1.0])

    def test_ratio_below_one_is_clamped(self):
        self.controller.set_ratio(0.2, -1.0)
        self.assertEqual(self.controller.snapshot()["requested"], [1.0, 1.0])

    def test_listener_receives_snapshots_on_change(self):
        seen = []
        self.controller.set_listener(seen.append)
        _send(self.canvas, self.axes, "scroll_event", 5.0, 0.0, step=1.0, button="up")
        self.assertTrue(seen)
        self.assertAlmostEqual(seen[-1]["effective"][0], 1.25)
        count = len(seen)
        self.controller.reset()
        self.assertEqual(len(seen), count + 1)
        self.controller.set_listener(None)
        self.controller.set_ratio(2.0, 2.0)
        self.assertEqual(len(seen), count + 1)

    def test_clear_disables_zoom_and_hides_thumbnail(self):
        self.controller.clear()
        self.assertFalse(self.controller.snapshot()["available"])
        self.assertTrue(self.controller.thumbnail.isHidden())
        before = self._window()
        _send(self.canvas, self.axes, "scroll_event", 5.0, 0.0, step=1.0, button="up")
        _send(self.canvas, self.axes, "button_press_event", 5.0, 0.0, button=1)
        _send(self.canvas, self.axes, "motion_notify_event", 3.0, 0.0, button=1)
        self.assertEqual(self._window(), before)
        self.assertFalse(self.controller.set_ratio(2.0, 2.0))
        self.assertFalse(self.controller.reset())

    def test_same_page_recapture_keeps_ratio_and_new_page_resets(self):
        self.controller.set_ratio(2.0, 2.0)
        self.assertTrue(self.controller.capture_baseline(series=[(self.x, self.y)]))
        self.assertEqual(self.controller.snapshot()["requested"], [2.0, 2.0])
        self.assertTrue(self.controller.capture_baseline(new_page=True, series=[(self.x, self.y)]))
        self.assertEqual(self.controller.snapshot()["requested"], [1.0, 1.0])

    def test_thumbnail_rect_tracks_window_and_is_mouse_transparent(self):
        thumbnail = self.controller.thumbnail
        self.assertIsNotNone(thumbnail)
        self.assertTrue(thumbnail.testAttribute(Qt.WA_TransparentForMouseEvents))
        self.assertEqual(
            (thumbnail.width(), thumbnail.height()),
            (THUMBNAIL_IMAGE_SIZE + 2 * THUMBNAIL_PADDING, THUMBNAIL_IMAGE_SIZE + 2 * THUMBNAIL_PADDING),
        )
        self.assertFalse(thumbnail.isHidden())
        self.assertEqual(thumbnail.pos().x(), THUMBNAIL_MARGIN)
        self.assertEqual(thumbnail.pos().y(), THUMBNAIL_MARGIN)
        full = thumbnail.window_rect
        self.assertAlmostEqual(full[0], THUMBNAIL_PADDING)
        self.assertAlmostEqual(full[1], THUMBNAIL_PADDING)
        self.assertAlmostEqual(full[2], THUMBNAIL_IMAGE_SIZE)
        self.assertAlmostEqual(full[3], THUMBNAIL_IMAGE_SIZE)
        # 窗口缩到一半并居中：矩形框同步缩小、仍居中。
        self.assertTrue(self.controller.state.wheel(2.0, 5.0, 0.0))
        self.controller.apply()
        left, top, width, height = thumbnail.window_rect
        # 纵轴自动范围不完全对称于 0，窗口中心与 0 有 1e-4 像素量级的偏差。
        self.assertAlmostEqual(width, THUMBNAIL_IMAGE_SIZE / 2.0, places=2)
        self.assertAlmostEqual(height, THUMBNAIL_IMAGE_SIZE / 2.0, places=2)
        self.assertAlmostEqual(left, THUMBNAIL_PADDING + THUMBNAIL_IMAGE_SIZE / 4.0, places=2)
        self.assertAlmostEqual(top, THUMBNAIL_PADDING + THUMBNAIL_IMAGE_SIZE / 4.0, places=2)
        # 缩略图可以真实绘制（不抛异常）。
        pixmap = thumbnail.grab()
        self.assertFalse(pixmap.isNull())

    def _press_canvas(self, x, y):
        """向画布发送一个真实的左键按下事件（走缩略图的事件过滤器）。"""
        event = QMouseEvent(
            QEvent.MouseButtonPress,
            QPointF(float(x), float(y)),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        return QApplication.sendEvent(self.canvas, event)

    def test_thumbnail_collapse_button_toggles_and_resets_on_new_page(self):
        thumbnail = self.controller.thumbnail
        self.assertIsNotNone(thumbnail)
        self.assertFalse(thumbnail.collapsed)
        button = thumbnail._collapse_button_rect()
        # 按钮之外按下不切换（面板其余部分对鼠标透明）。
        self.assertFalse(thumbnail.toggle_button_at(QPointF(2.0, 2.0)))
        self._press_canvas(thumbnail.pos().x() + 2.0, thumbnail.pos().y() + 2.0)
        self.assertFalse(thumbnail.collapsed)
        # 按在右下角收起按钮上：收起成左上角的展开按钮。
        self._press_canvas(
            thumbnail.pos().x() + button.center().x(),
            thumbnail.pos().y() + button.center().y(),
        )
        self.assertTrue(thumbnail.collapsed)
        self.assertEqual(
            (thumbnail.width(), thumbnail.height()),
            (thumbnail.EXPAND_BUTTON_SIZE, thumbnail.EXPAND_BUTTON_SIZE),
        )
        self.assertIsNone(thumbnail.window_rect)
        self.assertFalse(thumbnail.grab().isNull())
        # 收起后整个控件就是展开按钮。
        self._press_canvas(thumbnail.pos().x() + 4.0, thumbnail.pos().y() + 4.0)
        self.assertFalse(thumbnail.collapsed)
        self.assertIsNotNone(thumbnail.window_rect)
        # 收起状态只属于当前页：换页恢复展开。
        thumbnail.set_collapsed(True)
        self.assertTrue(
            self.controller.capture_baseline(new_page=True, series=[(self.x, self.y)])
        )
        self.assertFalse(thumbnail.collapsed)

    def test_multiple_curves_in_a_small_grid_respect_manual_overview_choice(self):
        thumbnail = self.controller.thumbnail
        traces = [(self.x, self.y + i) for i in range(6)]
        self.canvas.resize(420, 400)
        self.assertTrue(self.controller.capture_baseline(new_page=True, series=traces))
        self.assertTrue(thumbnail.collapsed)
        self.assertEqual(thumbnail.width(), thumbnail.EXPAND_BUTTON_SIZE)
        self.assertFalse(thumbnail.isHidden())
        self.canvas.resize(840, 600)
        thumbnail.reposition()
        self.assertFalse(thumbnail.collapsed)
        self.canvas.resize(420, 400)
        thumbnail.reposition()
        self.assertTrue(thumbnail.collapsed)
        self._press_canvas(thumbnail.x() + 4, thumbnail.y() + 4)
        self.assertFalse(thumbnail.collapsed)
        self.assertTrue(self.controller.capture_baseline(new_page=False, series=traces))
        self.assertFalse(thumbnail.collapsed)
        self.assertTrue(self.controller.capture_baseline(new_page=True, series=traces))
        self.assertTrue(thumbnail.collapsed)
        self.assertTrue(self.controller.capture_baseline(new_page=True, series=[(self.x, self.y)]))
        self.assertFalse(thumbnail.collapsed)

    def test_hidden_thumbnail_does_not_consume_press(self):
        """画布太小缩略图隐藏后，原按钮位置不得再吞按下事件。"""
        thumbnail = self.controller.thumbnail
        self.assertFalse(thumbnail.isHidden())
        button = thumbnail._collapse_button_rect()
        target_x = thumbnail.pos().x() + button.center().x()
        target_y = thumbnail.pos().y() + button.center().y()
        self.canvas.resize(thumbnail.width() + 2 * THUMBNAIL_MARGIN - 1, 400)
        thumbnail.reposition()
        self.assertTrue(thumbnail.isHidden())
        self._press_canvas(target_x, target_y)
        self.assertFalse(thumbnail.collapsed)
        self.assertIsNone(thumbnail._hover)

    def test_dispose_stops_handling_events(self):
        self.controller.dispose()
        before = self._window()
        _send(self.canvas, self.axes, "scroll_event", 5.0, 0.0, step=1.0, button="up")
        self.assertEqual(self._window(), before)
        self.controller.dispose()


if __name__ == "__main__":
    unittest.main()
