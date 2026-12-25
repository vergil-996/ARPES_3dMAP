# -*- coding: utf-8 -*-
"""EDC 瀑布图页控制器的曲线缩放 / 平移 / 缩略图接入。"""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from matplotlib.backend_bases import MouseEvent
from PyQt5.QtWidgets import QApplication, QWidget

from plugins.edc_waterfall.waterfall_page import WaterfallPageProvider
from tests.plugins.edc_waterfall.test_waterfall_page import make_page, valid_params


def _send(canvas, axes, name, data_x, data_y, **kwargs):
    px, py = axes.transData.transform((data_x, data_y))
    event = MouseEvent(name, canvas, float(px), float(py), **kwargs)
    canvas.callbacks.process(name, event)
    return event


class WaterfallCurveZoomTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        provider = WaterfallPageProvider()
        self.parent = QWidget()
        self.addCleanup(self.parent.deleteLater)
        self.controller = provider.create_view_controller(
            "v", make_page(valid_params()), self.parent, None
        )
        self.addCleanup(self.controller.dispose)
        self.base_x = tuple(self.controller._axes.get_xlim())
        self.base_y = tuple(self.controller._axes.get_ylim())

    def test_zoom_pan_ratio_and_reset(self):
        snapshot = self.controller.curve_zoom_snapshot()
        self.assertTrue(snapshot["available"])
        self.assertEqual(snapshot["baseline"], [*self.base_x, *self.base_y])
        _send(
            self.controller._canvas, self.controller._axes,
            "scroll_event", 0.5, 0.0, step=1.0, button="up",
        )
        x0, x1 = self.controller._axes.get_xlim()
        self.assertAlmostEqual(x1 - x0, (self.base_x[1] - self.base_x[0]) / 1.25)
        self.assertFalse(self.controller._curve_zoom.thumbnail.isHidden())
        _send(self.controller._canvas, self.controller._axes, "button_press_event", 0.5, 0.0, button=1)
        _send(self.controller._canvas, self.controller._axes, "motion_notify_event", 0.2, 0.0, button=1)
        _send(self.controller._canvas, self.controller._axes, "button_release_event", 0.2, 0.0, button=1)
        self.assertGreater(self.controller.curve_zoom_snapshot()["window"][0], x0)
        self.assertTrue(self.controller.set_curve_zoom_ratio(2.0, 0.5))
        self.assertEqual(self.controller.curve_zoom_snapshot()["requested"], [2.0, 1.0])
        self.assertTrue(self.controller.reset_curve_zoom())
        self.assertAlmostEqual(self.controller._axes.get_xlim()[0], self.base_x[0])
        self.assertAlmostEqual(self.controller._axes.get_xlim()[1], self.base_x[1])
        self.assertAlmostEqual(self.controller._axes.get_ylim()[0], self.base_y[0])
        self.assertAlmostEqual(self.controller._axes.get_ylim()[1], self.base_y[1])
        self.assertEqual(self.controller.curve_zoom_snapshot()["requested"], [2.0, 1.0])

    def test_same_page_refresh_keeps_ratio_and_invalid_params_clear_zoom(self):
        self.controller.set_curve_zoom_ratio(2.0, 2.0)
        self.controller.on_page_updated(self.controller._page)
        self.assertEqual(self.controller.curve_zoom_snapshot()["requested"], [2.0, 2.0])
        self.controller._last_result = None
        self.controller._page = make_page({"k": [1.0]})
        self.controller.render()
        self.assertFalse(self.controller.curve_zoom_snapshot()["available"])

    def test_listener_reports_changes(self):
        seen = []
        self.controller.set_curve_zoom_listener(seen.append)
        _send(
            self.controller._canvas, self.controller._axes,
            "scroll_event", 0.5, 0.0, step=1.0, button="up",
        )
        self.assertTrue(seen)
        self.assertAlmostEqual(seen[-1]["effective"][0], 1.25)
        self.assertIsInstance(seen[-1]["window"], list)
        self.assertTrue(np.isfinite(seen[-1]["window"]).all())


if __name__ == "__main__":
    unittest.main()
