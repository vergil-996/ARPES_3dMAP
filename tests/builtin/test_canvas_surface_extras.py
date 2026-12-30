# -*- coding: utf-8 -*-
"""BuiltinSurface2D 的坐标提示、轴标题与切片定位器宿主接线。"""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from matplotlib.backend_bases import MouseEvent

from bandscope.builtin.canvas.axis_title_controller import AxisTitleState, axis_title_key
from bandscope.builtin.canvas.surfaces import BuiltinSurface2D
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot


def _ensure_app():
    from PyQt5.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _map_snapshot(*, page_id="page-1"):
    x_values = np.linspace(0.0, 1.0, 4, dtype=np.float64)
    y_values = np.linspace(-2.0, 2.0, 5, dtype=np.float64)
    array = (np.arange(20, dtype=np.float32).reshape(5, 4) + 1.0) / 20.0
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.MAP_2D,
        source_id="synth-source",
        array=array,
        axes=(
            AxisSpec("x", "kx", "1/A", x_values, True, True),
            AxisSpec("e", "E", "eV", y_values, True, True),
        ),
        data_generation=1,
        page_id=page_id,
    )


class SurfaceExtrasTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _ensure_app()

    def make_surface(self, **kwargs):
        surface = BuiltinSurface2D(view_id="extras-view", **kwargs)
        self.addCleanup(surface.dispose)
        return surface

    def test_grid_resize_preserves_plot_labels_and_coordinate_mapping(self):
        surface = self.make_surface()
        surface.set_page_context("page-1")
        surface.canvas.show()
        for kind in ("map", "curve"):
            if kind == "map":
                surface.render_map_snapshot(_map_snapshot())
            else:
                surface.render_curve([0., .5, 1.], [1., 0., 1.], x_label="kx (1/A)", y_label="E (eV)")
            limits = (surface.ax.get_xlim(), surface.ax.get_ylim())
            for width, height in ((372, 245), (110, 54), (1050, 720), (295, 170)):
                with self.subTest(kind=kind, size=(width, height)):
                    surface.canvas.resize(width, height)
                    self.app.processEvents()
                    surface.canvas.draw()
                    self.assertEqual((surface.ax.get_xlim(), surface.ax.get_ylim()), limits)
                    self.assertTrue(surface.ax.get_xlabel() and surface.ax.get_ylabel())
                    if height == 54:
                        self.assertFalse(surface.ax.xaxis.get_visible())
                        self.assertFalse(surface.ax.yaxis.get_visible())
                        continue
                    renderer = surface.canvas.get_renderer()
                    figure = surface.figure.bbox
                    for axis in (surface.ax.xaxis, surface.ax.yaxis):
                        self.assertTrue(axis.get_visible() and axis.label.get_visible())
                        bounds = axis.get_tightbbox(renderer)
                        self.assertTrue(figure.contains(bounds.x0, bounds.y0))
                        self.assertTrue(figure.contains(bounds.x1, bounds.y1))
                    point = surface.map_data_to_viewport(.5, .5)
                    np.testing.assert_allclose(surface.map_viewport_to_data(*point), (.5, .5))

    def test_coordinate_tooltip_shows_labels_and_values_on_motion(self):
        surface = self.make_surface()
        surface.set_page_context("page-1")
        surface.render_map_snapshot(_map_snapshot())
        x_pixel, y_pixel = surface.ax.transData.transform((0.5, 1.0))
        event = MouseEvent("motion_notify_event", surface.canvas, x_pixel, y_pixel)
        surface.canvas.callbacks.process("motion_notify_event", event)
        annotation = surface.plot_coordinate_tooltip.annotation
        self.assertIsNotNone(annotation)
        self.assertTrue(annotation.get_visible())
        self.assertIn("kx (1/A)", annotation.get_text())
        self.assertIn("E (eV)", annotation.get_text())
        self.assertIn("0.5", annotation.get_text())
        surface.set_focused(False)
        self.assertFalse(annotation.get_visible())

    def test_axis_titles_resolve_overrides_positions_and_share_state(self):
        state = AxisTitleState()
        surface = self.make_surface(axis_title_state=state)
        self.assertIs(surface.axis_title_state, state)
        surface.set_page_context("page-1")
        snapshot = _map_snapshot()
        surface.render_map_snapshot(snapshot)
        self.assertEqual(surface.ax.get_xlabel(), "kx (1/A)")
        self.assertEqual(surface.ax.get_ylabel(), "E (eV)")
        key = axis_title_key("page-1", "2d", ("X", "E"))
        self.assertEqual(
            surface.axis_title_controller.context(),
            {"key": key, "defaults": {"x": "kx (1/A)", "y": "E (eV)"}},
        )

        state.set_text(key, "x", "Binding energy")
        surface.render_map_snapshot(snapshot)
        self.assertEqual(surface.ax.get_xlabel(), "Binding energy")
        self.assertEqual(surface.ax.get_ylabel(), "E (eV)")

        state.set_position(key, "x", (0.2, -0.4))
        surface.render_map_snapshot(snapshot)
        np.testing.assert_allclose(surface.ax.xaxis.label.get_position(), (0.2, -0.4))
        self.assertFalse(bool(surface.ax.xaxis._autolabelpos))
        state.reset_positions(key)
        surface.render_map_snapshot(snapshot)
        self.assertTrue(bool(surface.ax.xaxis._autolabelpos))
        self.assertEqual(surface.ax.get_xlabel(), "Binding energy")

        other = self.make_surface(axis_title_state=state)
        other.set_page_context("page-1")
        other.render_map_snapshot(snapshot)
        self.assertEqual(other.ax.get_xlabel(), "Binding energy")

    def test_page_switch_isolates_axis_title_and_state_reset_helper(self):
        state = AxisTitleState()
        surface = self.make_surface(axis_title_state=state)
        surface.set_page_context("page-1")
        snapshot = _map_snapshot()
        surface.render_map_snapshot(snapshot)
        key = axis_title_key("page-1", "2d", ("X", "E"))
        state.set_text(key, "x", "custom")
        surface.render_map_snapshot(snapshot)
        self.assertEqual(surface.ax.get_xlabel(), "custom")
        surface.set_page_context("page-2")
        surface.render_map_snapshot(_map_snapshot(page_id="page-2"))
        self.assertEqual(surface.ax.get_xlabel(), "kx (1/A)")

    def test_slice_locator_host_is_created_lazily_and_disposed_with_surface(self):
        surface = self.make_surface()
        self.assertIsNone(surface.slice_locator)
        host = surface.ensure_slice_locator_host()
        self.assertIs(surface.ensure_slice_locator_host(), host)
        self.assertIs(surface.slice_locator, host.widget)
        self.assertIs(host.widget.parentWidget(), surface.canvas)
        surface.dispose()
        self.assertIsNone(surface.slice_locator)


if __name__ == "__main__":
    unittest.main()
