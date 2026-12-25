"""绘制比例二维预览的像素方向、手柄和联动反馈回归。"""
import unittest

import numpy as np
from PyQt5.QtCore import QEvent, QPointF, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.data.drawing_ratio_slice import SliceView
from bandscope.core.drawing_ratio import RATIO_MIN
from tests.support.pixels import render_unit_image


class RatioSliceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.view = SliceView("X", "E")
        self.addCleanup(self.view.deleteLater)
        self.view.resize(420, 330)
        self.view.set_reference_lengths(200, 160)
        self.view.set_lengths(200, 160)
        self.view.set_active(True)
        self.events = []
        self.view.stretchRequested.connect(lambda x, y: self.events.append((x, y)))
        self.view.stretchRequested.connect(self.view.set_lengths)

    def _mouse(self, kind, point):
        button = Qt.NoButton if kind == QEvent.MouseMove else Qt.LeftButton
        held = Qt.NoButton if kind == QEvent.MouseButtonRelease else Qt.LeftButton
        self.app.sendEvent(self.view, QMouseEvent(kind, point, button, held, Qt.NoModifier))

    def test_noncontiguous_rgba_with_y_up(self):
        pixels = np.arange(3 * 4 * 4, dtype=np.uint8).reshape(3, 4, 4)
        pixels[:, :, 3] = 255
        data = pixels[:, ::2]
        self.view.set_image(data, (-1, 1, 0.4, -0.4), ("Å⁻¹", "eV"))
        image = render_unit_image(self.view)
        box = self.view.plot_rect()
        for x in range(3):
            for y in range(2):
                px = int(box.left() + box.width() * (x + 0.5) / 3)
                py = int(box.bottom() - box.height() * (y + 0.5) / 2)
                self.assertEqual(image.pixelColor(px, py).getRgb(), tuple(data[x, y]))

    def test_only_active_corner_accepts_drag(self):
        box = self.view.plot_rect()
        for active, pos in (
            (False, box.topRight()), (True, box.center()),
            (True, QPointF(box.center().x(), box.top())),
            (True, QPointF(box.right(), box.center().y())),
        ):
            self.view.set_active(active)
            self._mouse(QEvent.MouseButtonPress, pos)
            self._mouse(QEvent.MouseMove, pos + QPointF(10, -10))
            self._mouse(QEvent.MouseButtonRelease, pos + QPointF(10, -10))
        self.assertFalse(self.events)
        self.assertEqual(self.view.plot_rect(), box)

    def test_drag_uses_press_baseline_with_live_feedback(self):
        origin = self.view.plot_rect()
        point = origin.topRight() + QPointF(10, 2)
        self._mouse(QEvent.MouseButtonPress, point)
        self.assertEqual(self.view.cursor().shape(), Qt.SizeBDiagCursor)
        for delta in (QPointF(10, 0), QPointF(0, -10), QPointF(-37, -26), QPointF()):
            self._mouse(QEvent.MouseMove, point + delta)
            box = self.view.plot_rect()
            self.assertEqual(box.bottomLeft(), origin.bottomLeft())
            self.assertEqual(box.topRight(), origin.topRight() + delta)
        self._mouse(QEvent.MouseButtonRelease, point)
        self.assertEqual(len(self.events), 4)
        self.assertEqual(self.events[-1], (200, 160))

    def test_outside_drag_is_bounded_and_revocable(self):
        box = self.view.plot_rect()
        self._mouse(QEvent.MouseButtonPress, box.topRight())
        self._mouse(QEvent.MouseMove, QPointF(-1e7, -1e7))
        self.assertEqual(self.events[-1][0], 200 * RATIO_MIN)
        self.assertGreater(self.events[-1][1], 160)
        self.assertGreater(self.view.plot_rect().top(), 0)
        self._mouse(QEvent.MouseButtonRelease, box.topRight())
        self.assertEqual(self.view.plot_rect(), box)

    def test_horizontal_overdrag_preserves_height_and_anchor(self):
        self.view.resize(510, 330)
        box = self.view.plot_rect()
        start = box.topRight()
        self._mouse(QEvent.MouseButtonPress, start)
        self._mouse(QEvent.MouseMove, start + QPointF(57, 0))
        self.assertEqual(self.view.plot_rect().topRight(), start + QPointF(57, 0))
        self._mouse(QEvent.MouseMove, start + QPointF(900, 0))
        limit = self.view.plot_rect()
        self.assertLess(limit.right(), self.view.width())
        self.assertEqual(limit.height(), box.height())
        self.assertEqual(limit.bottomLeft(), box.bottomLeft())
        self._mouse(QEvent.MouseButtonRelease, start + QPointF(900, 0))
        self.assertEqual(self.view.plot_rect(), limit)

    def test_preloaded_ratio_fits_after_resize(self):
        self.view.set_lengths(900, 1200)
        for size in ((800, 246), (225, 490)):
            self.view.resize(*size)
            box = self.view.plot_rect()
            self.assertTrue(self.view.rect().contains(box.toAlignedRect()))
            self.assertAlmostEqual(box.width() / box.height(), 0.75)

    def test_preloaded_ratio_can_shrink_and_follow_passive_update(self):
        self.view.set_lengths(900, 1200)
        box = self.view.plot_rect()
        end = box.topRight() + QPointF(-12, 32)
        self._mouse(QEvent.MouseButtonPress, box.topRight())
        self._mouse(QEvent.MouseButtonRelease, end)
        self.assertEqual(self.view.plot_rect().topRight(), end)
        self.view.set_active(False)
        self.view.set_lengths(170, 150)
        self.assertGreater(self.view.plot_rect().width(), 150)

    def test_diagonal_only_shown_on_active_default_handle(self):
        data = np.zeros((4, 8, 4), dtype=np.uint8)
        data[:, :, 3] = 255
        self.view.set_image(data, (0, 3, 1, 1), ("", ""))
        box = self.view.plot_rect()
        center = box.adjusted(16, 16, -16, -16).toAlignedRect()
        plain = render_unit_image(self.view).copy(center)
        self._mouse(QEvent.MouseMove, box.topRight())
        self.assertNotEqual(plain, render_unit_image(self.view).copy(center))
        self.view.set_default_ratio(False)
        self.assertEqual(plain, render_unit_image(self.view).copy(center))
        self.view.set_default_ratio(True)
        self.view.set_active(False)
        self.assertEqual(plain, render_unit_image(self.view).copy(center))
