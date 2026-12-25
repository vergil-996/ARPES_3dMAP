# -*- coding: utf-8 -*-
"""内置 1D 渲染面在主题切换后的配色：已有曲线必须与新主题下新建的曲线一致。"""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

import bandscope.ui.theme as theme
from bandscope.builtin.canvas.surfaces import BuiltinSurface2D
from bandscope.contracts.canvas import OverlayStyle, Polyline2D


def _ensure_app():
    from PyQt5.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class CurveThemeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _ensure_app()

    def setUp(self):
        self.addCleanup(theme.set_theme, theme.current_theme())

    def make_surface(self, view_id="curve-theme"):
        surface = BuiltinSurface2D(view_id=view_id)
        self.addCleanup(surface.dispose)
        return surface

    @staticmethod
    def _render(surface):
        x = np.linspace(-1.0, 1.0, 21)
        surface.render_curve(x, np.sin(x), x_label="E (eV)", y_label="Intensity (a.u.)")
        surface.canvas.draw()

    @staticmethod
    def _snapshot(surface):
        return {
            "line": surface.ax.lines[0].get_color(),
            "facecolor": surface.ax.get_facecolor(),
            "tick": surface.ax.get_xticklabels()[0].get_color(),
            "xlabel": surface.ax.xaxis.label.get_color(),
            "ylabel": surface.ax.yaxis.label.get_color(),
        }

    def _assert_matches_fresh(self, switched, view_id):
        fresh = self.make_surface(view_id)
        self._render(fresh)
        self.assertEqual(self._snapshot(switched), self._snapshot(fresh))

    def _switch(self, surface, name):
        theme.set_theme(name)
        surface.apply_theme(name)

    def test_curve_created_in_dark_follows_switch_to_light(self):
        theme.set_theme("dark")
        surface = self.make_surface()
        self._render(surface)
        self.assertEqual(surface.ax.lines[0].get_color(), theme.PALETTES["dark"]["ACCENT"])

        self._switch(surface, "light")

        self.assertEqual(surface.ax.lines[0].get_color(), theme.PALETTES["light"]["ACCENT"])
        self._assert_matches_fresh(surface, "fresh-light")

    def test_curve_created_in_light_follows_switch_to_dark(self):
        theme.set_theme("light")
        surface = self.make_surface()
        self._render(surface)
        self.assertEqual(surface.ax.lines[0].get_color(), theme.PALETTES["light"]["ACCENT"])

        self._switch(surface, "dark")

        self.assertEqual(surface.ax.lines[0].get_color(), theme.PALETTES["dark"]["ACCENT"])
        self._assert_matches_fresh(surface, "fresh-dark")

    def test_switch_keeps_curve_data_and_recolors_only_the_curve(self):
        theme.set_theme("dark")
        surface = self.make_surface()
        self._render(surface)
        surface.set_overlay_items([
            Polyline2D(
                id="guide",
                points=((-0.5, -0.5), (0.5, 0.5)),
                style=OverlayStyle(color="#ff8a00", line_width=1.2),
            )
        ])
        curve = surface.ax.lines[0]
        overlay = surface.ax.lines[1]
        overlay_color = overlay.get_color()
        x_before = np.array(curve.get_xdata(), copy=True)
        y_before = np.array(curve.get_ydata(), copy=True)

        self._switch(surface, "light")

        self.assertIs(surface.ax.lines[0], curve)
        self.assertEqual(curve.get_color(), theme.PALETTES["light"]["ACCENT"])
        self.assertEqual(overlay.get_color(), overlay_color)
        np.testing.assert_array_equal(curve.get_xdata(), x_before)
        np.testing.assert_array_equal(curve.get_ydata(), y_before)

    def test_theme_refresh_without_curve_is_tolerated(self):
        theme.set_theme("dark")
        surface = self.make_surface()
        self._switch(surface, "light")
        self.assertIsNone(surface._curve_record)
        self.assertEqual(surface.ax.get_facecolor()[:3], tuple(int(theme.CANVAS_BG[i:i + 2], 16) / 255.0 for i in (1, 3, 5)))


if __name__ == "__main__":
    unittest.main()
