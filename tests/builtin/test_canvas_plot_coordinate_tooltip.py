import math
import unittest
from unittest.mock import Mock

import numpy as np
from matplotlib.backend_bases import MouseEvent
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

import bandscope.ui.theme as theme
from bandscope.builtin.canvas.plot_coordinate_tooltip import PlotCoordinateTooltip


class PlotCoordinateTooltipTests(unittest.TestCase):
    def setUp(self):
        self.figure = Figure(figsize=(4, 3), dpi=100)
        self.canvas = FigureCanvasAgg(self.figure)
        self.axes = self.figure.add_subplot(111)
        self.axes.set_xlim(-2.0, 2.0)
        self.axes.set_ylim(-3.0, 3.0)
        self.context = {"view": "1d", "xlabel": "Energy (eV)"}
        self.active = True
        self.tooltip = PlotCoordinateTooltip(
            self.canvas,
            self.axes,
            context_provider=lambda: self.context,
            active_provider=lambda: self.active,
        )
        self.canvas.draw()

    def _motion_event(self, x_data=0.5, y_data=-1.25):
        x_pixel, y_pixel = self.axes.transData.transform((x_data, y_data))
        return MouseEvent("motion_notify_event", self.canvas, x_pixel, y_pixel)

    def test_every_2d_and_1d_view_type_shows_white_coordinate_bubble(self):
        contexts = (
            {"view": "2d", "plot_axes": {"x_label": "kx", "y_label": "E"}},
            {"view": "1d", "xlabel": "Delay (ps)"},
            {"view": "1d_comparison", "xlabel": "Energy (eV)", "ylabel": "Intensity (a.u.)"},
            {"view": "waterfall", "xlabel": "Intensity", "ylabel": "Energy (eV)"},
        )

        for context in contexts:
            with self.subTest(view=context["view"]):
                self.context = context
                self.tooltip._on_motion(self._motion_event())
                annotation = self.tooltip.annotation
                self.assertTrue(annotation.get_visible())
                self.assertEqual(annotation.get_color(), theme.TEXT_1)
                self.assertIn("0.5", annotation.get_text())
                self.assertIn("-1.25", annotation.get_text())

    def test_bubble_hides_outside_plot_or_when_left_canvas_is_inactive(self):
        self.tooltip._on_motion(self._motion_event())
        self.assertTrue(self.tooltip.annotation.get_visible())

        outside_event = MouseEvent("motion_notify_event", self.canvas, 0, 0)
        self.tooltip._on_motion(outside_event)
        self.assertFalse(self.tooltip.annotation.get_visible())

        self.active = False
        self.tooltip._on_motion(self._motion_event())
        self.assertFalse(self.tooltip.annotation.get_visible())

    def test_bubble_is_recreated_after_axes_are_cleared(self):
        self.tooltip._on_motion(self._motion_event())
        old_annotation = self.tooltip.annotation

        self.axes.clear()
        self.axes.set_xlim(-2.0, 2.0)
        self.axes.set_ylim(-3.0, 3.0)
        self.canvas.draw()
        self.tooltip._on_motion(self._motion_event())

        self.assertIsNot(self.tooltip.annotation, old_annotation)
        self.assertTrue(self.tooltip.annotation.get_visible())

    def test_motion_uses_blit_without_scheduling_a_full_canvas_draw(self):
        self.assertIsNotNone(self.tooltip._background)
        self.canvas.draw_idle = Mock()
        self.canvas.blit = Mock()

        self.tooltip._on_motion(self._motion_event())

        self.canvas.blit.assert_called_once()
        self.canvas.draw_idle.assert_not_called()
        self.assertTrue(self.tooltip.annotation.get_animated())

    def test_hide_restores_cached_background_with_blit(self):
        self.tooltip._on_motion(self._motion_event())
        self.canvas.draw_idle = Mock()
        self.canvas.blit = Mock()

        self.tooltip.hide()

        self.assertFalse(self.tooltip.annotation.get_visible())
        self.canvas.blit.assert_called_once()
        self.canvas.draw_idle.assert_not_called()

    def test_external_blit_updates_annotation_without_drawing_twice(self):
        self.tooltip.external_blit_provider = lambda _event: True
        self.canvas.draw_idle = Mock()
        self.canvas.blit = Mock()

        self.tooltip._on_motion(self._motion_event(1.25, 2.5))

        self.assertAlmostEqual(self.tooltip.annotation.xy[0], 1.25)
        self.assertAlmostEqual(self.tooltip.annotation.xy[1], 2.5)
        self.assertIn("1.25", self.tooltip.annotation.get_text())
        self.assertIn("2.5", self.tooltip.annotation.get_text())
        self.canvas.blit.assert_not_called()
        self.canvas.draw_idle.assert_not_called()

    def test_resize_invalidates_background_until_the_next_draw(self):
        self.assertIsNotNone(self.tooltip._background)

        self.tooltip._on_resize(None)
        self.assertIsNone(self.tooltip._background)

        self.canvas.draw()
        self.assertIsNotNone(self.tooltip._background)

    def _overflow_harness(self, width=300, height=220):
        """多视图小格子量级：气泡必然画到坐标轴框外。"""
        figure = Figure(figsize=(width / 100.0, height / 100.0), dpi=100)
        canvas = FigureCanvasAgg(figure)
        axes = figure.add_subplot(111)
        image = axes.imshow(np.linspace(0.0, 1.0, 400).reshape(20, 20), aspect="auto")
        figure.colorbar(image, ax=axes)
        axes.set_xlabel("kx (1/A)")
        axes.set_ylabel("E (eV)")
        tooltip = PlotCoordinateTooltip(
            canvas,
            axes,
            context_provider=lambda: {
                "view": "2d",
                "plot_axes": {"x_label": "kx (1/A)", "y_label": "E (eV)"},
            },
        )
        canvas.draw()
        return canvas, axes, tooltip

    @staticmethod
    def _move(canvas, axes, index):
        bounds = axes.bbox
        x = bounds.x0 + bounds.width * (0.5 + 0.48 * math.sin(index * 0.9))
        y = bounds.y0 + bounds.height * (0.5 + 0.45 * math.cos(index * 0.7))
        canvas.callbacks.process(
            "motion_notify_event", MouseEvent("motion_notify_event", canvas, x, y)
        )

    def test_bubbles_painted_outside_the_axes_do_not_pile_up(self):
        """快速来回移动后，缓冲里只能剩当前这一只气泡。

        气泡不受坐标轴裁剪，局部重绘又只还原坐标轴框：画到框外的像素若不还原，
        每个鼠标事件留一片，下一次整格重绘时就是一片叠在一起的旧提示。
        """
        canvas, axes, tooltip = self._overflow_harness()
        for index in range(150):
            self._move(canvas, axes, index)
        after_burst = np.array(canvas.buffer_rgba()).copy()

        canvas.draw()
        self._move(canvas, axes, 149)
        expected = np.array(canvas.buffer_rgba()).copy()

        self.assertTrue(tooltip.annotation.get_visible())
        np.testing.assert_array_equal(after_burst, expected)

    def test_clear_drops_painted_pixels_even_when_the_bubble_is_hidden(self):
        canvas, axes, tooltip = self._overflow_harness()
        clean = np.array(canvas.buffer_rgba()).copy()

        self._move(canvas, axes, 7)
        tooltip.hide(redraw=False)
        self.assertFalse(tooltip.annotation.get_visible())
        self.assertTrue((np.array(canvas.buffer_rgba()) != clean).any())

        tooltip.clear()

        np.testing.assert_array_equal(np.array(canvas.buffer_rgba()), clean)

    def test_bubble_painted_by_an_external_blitter_is_restored_on_the_next_pass(self):
        """拖动裁剪框时由选框代画的气泡，下一次自己重绘时必须连轴外一起还原。"""
        canvas, axes, tooltip = self._overflow_harness()
        tooltip.external_blit_provider = lambda _event: True
        self._move(canvas, axes, 3)
        axes.draw_artist(tooltip.annotation)  # 选框只还原坐标轴框，替我们把气泡画上去
        tooltip.external_blit_provider = None

        self._move(canvas, axes, 4)
        after = np.array(canvas.buffer_rgba()).copy()

        canvas.draw()
        self._move(canvas, axes, 4)
        expected = np.array(canvas.buffer_rgba()).copy()

        np.testing.assert_array_equal(after, expected)


if __name__ == "__main__":
    unittest.main()
