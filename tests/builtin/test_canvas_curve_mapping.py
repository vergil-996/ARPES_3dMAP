# -*- coding: utf-8 -*-
"""内置 1D 渲染面（曲线）的视口↔数据坐标映射。"""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

from bandscope.builtin.canvas.surfaces import BuiltinSurface2D


def _ensure_app():
    from PyQt5.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class CurveSurfaceMappingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _ensure_app()

    def make_surface(self):
        surface = BuiltinSurface2D(view_id="curve-view")
        self.addCleanup(surface.dispose)
        return surface

    def test_curve_model_maps_viewport_and_data_roundtrip(self):
        surface = self.make_surface()
        x = np.linspace(-1.0, 1.0, 41)
        y = np.sin(x)
        surface.render_curve(x, y, x_label="E (eV)", y_label="Intensity")
        for data in ((-0.5, float(np.sin(-0.5))), (0.0, 0.0), (0.75, float(np.sin(0.75)))):
            vp = surface.map_data_to_viewport(*data)
            self.assertIsNotNone(vp)
            back = surface.map_viewport_to_data(*vp)
            self.assertIsNotNone(back)
            self.assertAlmostEqual(back[0], data[0], places=6)
            self.assertAlmostEqual(back[1], data[1], places=6)
        # 轴外：受限映射返回 None，非受限映射仍给出数据坐标。
        self.assertIsNone(surface.map_viewport_to_data(-500.0, -500.0))
        self.assertIsNotNone(surface.map_viewport_to_data_unconstrained(-500.0, -500.0))
        center = surface.map_data_to_viewport(0.0, 0.0)
        tol = surface.pixel_tolerance_data(*center)
        self.assertGreater(tol[0], 0.0)
        self.assertGreater(tol[1], 0.0)
        self.assertLess(tol[0], 0.5)

    def test_mirrored_x_is_mapped_as_plotted(self):
        surface = self.make_surface()
        x = np.linspace(-1.0, 1.0, 21)
        mirrored = (x.min() + x.max()) - x  # E 翻转后的显示横轴
        surface.render_curve(mirrored, np.cos(x))
        vp = surface.map_data_to_viewport(float(mirrored[3]), float(np.cos(x[3])))
        back = surface.map_viewport_to_data(*vp)
        self.assertIsNotNone(back)
        self.assertAlmostEqual(back[0], float(mirrored[3]), places=6)
        self.assertAlmostEqual(back[1], float(np.cos(x[3])), places=6)


if __name__ == "__main__":
    unittest.main()
