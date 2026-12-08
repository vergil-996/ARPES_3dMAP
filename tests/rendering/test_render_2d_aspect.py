"""2D 图像比例：由绘制比例给出的数值 aspect 决定，缺省时铺满画布。

回归背景：图像曾统一用 aspect='auto' 绘制，形状完全跟随窗口宽高比，小窗里看着
是圆的 Fermi 面一进全屏就被拉成横椭圆。现在比例由绘制比例统一给出，并且必须
进渲染签名——否则快速刷新会从旧底图里 blit 出过期的版式。
"""
import unittest
from unittest.mock import Mock

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

from bandscope.rendering.render_core import VisualEngine


def _figure(width_px, height_px, dpi=100):
    figure = Figure(figsize=(width_px / dpi, height_px / dpi), dpi=dpi, facecolor="#101014")
    return figure, FigureCanvasAgg(figure), figure.add_subplot(111)


def _coords(n_x=40, n_y=30, n_e=24):
    return {
        "X": np.linspace(-1.4, 1.4, n_x),
        "Y": np.linspace(-1.4, 1.4, n_y),
        "E": np.linspace(-0.4, 0.4, n_e),
    }


def _slice_for_axis(axis, coords):
    """按 _extract_slice_data 的排布返回 (data, slice_info)。"""
    shape = {
        0: (len(coords["E"]), len(coords["Y"])),
        1: (len(coords["E"]), len(coords["X"])),
        2: (len(coords["Y"]), len(coords["X"])),
    }[axis]
    # 固定梯度而不是随机数：预览用例按像素颜色比较，随机数据偶尔会让取样点
    # 恰好落在色阶最低端，与全零预览同色而误报失败（2026-11-27 全量复现）。
    data = np.linspace(0.05, 1.0, num=shape[0] * shape[1]).reshape(shape)
    return data, {"axis": axis, "mode": "slice", "index": 0}


def _scale_per_unit(axes):
    """(每数据单位占的像素宽, 高)。"""
    x0, x1 = axes.get_xlim()
    y0, y1 = axes.get_ylim()
    box = axes.bbox
    return box.width / (x1 - x0), box.height / (y1 - y0)


class Render2DAspectTests(unittest.TestCase):
    def test_unit_aspect_keeps_physical_one_to_one_scale(self):
        coords = _coords()
        data, slice_info = _slice_for_axis(2, coords)

        for width_px, height_px in ((760, 560), (1900, 980), (820, 1000)):
            with self.subTest(window=f"{width_px}x{height_px}"):
                figure, canvas, axes = _figure(width_px, height_px)
                VisualEngine.render_2d_slice(
                    axes, canvas, data, slice_info, (0, 50, 100), coords, aspect=1.0
                )
                canvas.draw()
                scale_x, scale_y = _scale_per_unit(axes)
                self.assertAlmostEqual(scale_x, scale_y, delta=0.02 * scale_x)

    def test_numeric_aspect_stretches_the_vertical_axis(self):
        coords = _coords()
        data, slice_info = _slice_for_axis(1, coords)
        figure, canvas, axes = _figure(1200, 900)
        VisualEngine.render_2d_slice(
            axes, canvas, data, slice_info, (0, 50, 100), coords, aspect=2.0
        )
        canvas.draw()
        scale_x, scale_y = _scale_per_unit(axes)
        self.assertAlmostEqual(scale_y / scale_x, 2.0, delta=0.02)

    def test_aspect_keeps_its_shape_when_the_window_grows(self):
        coords = _coords()
        data, slice_info = _slice_for_axis(2, coords)
        figure, canvas, axes = _figure(760, 560)
        VisualEngine.render_2d_slice(
            axes, canvas, data, slice_info, (0, 50, 100), coords, aspect=1.0
        )
        canvas.draw()
        small = axes.bbox.bounds

        figure.set_size_inches(19.0, 9.8)
        canvas.draw()
        wide = axes.bbox.bounds
        self.assertAlmostEqual(small[2] / small[3], wide[2] / wide[3], delta=0.01)
        # 全屏下只是变大，不再被横向拉扁
        self.assertGreater(wide[2], small[2])

    def test_missing_aspect_still_fills_the_panel(self):
        coords = _coords()
        data, slice_info = _slice_for_axis(1, coords)
        figure, canvas, axes = _figure(1900, 980)
        VisualEngine.render_2d_slice(axes, canvas, data, slice_info, (0, 50, 100), coords)
        canvas.draw()
        self.assertEqual(axes.get_aspect(), "auto")
        slot = axes.get_position(original=True)
        self.assertAlmostEqual(
            axes.bbox.width, slot.width * figure.get_figwidth() * figure.dpi, delta=1.5
        )

    def test_changing_aspect_forces_a_full_rebuild(self):
        """比例进渲染签名：改了比例就不能走快速刷新的旧底图。"""

        coords = _coords()
        data, slice_info = _slice_for_axis(2, coords)
        figure, canvas, axes = _figure(1200, 900)
        VisualEngine.render_2d_slice(
            axes, canvas, data, slice_info, (0, 50, 100), coords, aspect=1.0
        )
        canvas.draw()
        self.assertAlmostEqual(float(axes.get_aspect()), 1.0)

        canvas.draw_idle = Mock()
        VisualEngine.render_2d_slice(
            axes, canvas, data, slice_info, (0, 50, 100), coords,
            quality="preview", aspect=2.0,
        )
        self.assertAlmostEqual(float(axes.get_aspect()), 2.0)

    def test_colorbar_is_glued_to_the_image_in_both_modes(self):
        coords = _coords()
        for axis, aspect in ((1, 2.0), (2, 1.0)):
            with self.subTest(axis=axis):
                data, slice_info = _slice_for_axis(axis, coords)
                figure, canvas, axes = _figure(1900, 980)
                VisualEngine.render_2d_slice(
                    axes, canvas, data, slice_info, (0, 50, 100), coords, aspect=aspect
                )
                canvas.draw()
                colorbar = axes._arpes_colorbar
                self.assertIsNotNone(colorbar)
                image_box = axes.bbox
                colorbar_box = colorbar.ax.bbox
                gap = colorbar_box.x0 - image_box.x1
                self.assertGreater(gap, 0.0)
                self.assertLess(gap, image_box.width * 0.06)
                self.assertAlmostEqual(colorbar_box.height, image_box.height, delta=1.5)
                self.assertAlmostEqual(colorbar_box.y0, image_box.y0, delta=1.5)

    def test_colorbar_follows_the_image_after_a_resize(self):
        coords = _coords()
        data, slice_info = _slice_for_axis(2, coords)
        figure, canvas, axes = _figure(1200, 900)
        VisualEngine.render_2d_slice(
            axes, canvas, data, slice_info, (0, 50, 100), coords, aspect=1.0
        )
        canvas.draw()
        colorbar = axes._arpes_colorbar

        figure.set_size_inches(19.0, 9.8)
        canvas.draw()
        self.assertAlmostEqual(colorbar.ax.bbox.height, axes.bbox.height, delta=1.5)
        self.assertLess(colorbar.ax.bbox.x0 - axes.bbox.x1, axes.bbox.width * 0.06)

    def test_leaving_the_2d_view_releases_the_aspect(self):
        coords = _coords()
        data, slice_info = _slice_for_axis(2, coords)
        figure, canvas, axes = _figure(1200, 900)
        VisualEngine.render_2d_slice(
            axes, canvas, data, slice_info, (0, 50, 100), coords, aspect=1.0
        )
        canvas.draw()
        self.assertEqual(float(axes.get_aspect()), 1.0)

        # 1D 曲线页走的就是这条路径：撤销 2D 图像 → 重建画布
        VisualEngine.clear_2d_colorbar(axes)
        axes.clear()
        axes.plot([0.0, 1.0], [0.0, 1.0])
        canvas.draw()
        self.assertEqual(axes.get_aspect(), "auto")
        self.assertEqual(len(axes.child_axes), 0)
        self.assertEqual(len(figure.axes), 1)

    def test_switching_back_to_a_2d_page_restores_the_policy(self):
        coords = _coords()
        kx_ky_data, kx_ky_info = _slice_for_axis(2, coords)
        ek_data, ek_info = _slice_for_axis(1, coords)
        figure, canvas, axes = _figure(1400, 900)
        VisualEngine.render_2d_slice(
            axes, canvas, ek_data, ek_info, (0, 50, 100), coords
        )
        canvas.draw()
        self.assertEqual(axes.get_aspect(), "auto")

        VisualEngine.render_2d_slice(
            axes, canvas, kx_ky_data, kx_ky_info, (0, 50, 100), coords, aspect=1.0
        )
        canvas.draw()
        scale_x, scale_y = _scale_per_unit(axes)
        self.assertAlmostEqual(scale_x, scale_y, delta=0.02 * scale_x)

    def test_preview_blit_only_covers_the_letterboxed_image(self):
        coords = _coords(n_x=60, n_y=60, n_e=24)
        data, slice_info = _slice_for_axis(2, coords)
        figure, canvas, axes = _figure(1900, 980)
        VisualEngine.render_2d_slice(
            axes, canvas, data, slice_info, (0, 50, 100), coords, aspect=1.0
        )
        canvas.draw()
        image_box = axes.bbox
        outside_x = int(max(image_box.x0 - 30, 1))
        before_outside = np.asarray(canvas.buffer_rgba())[400, outside_x].copy()
        before_inside = np.asarray(canvas.buffer_rgba())[400, int(image_box.x1) - 30].copy()

        canvas.draw_idle = Mock()
        VisualEngine.render_2d_slice(
            axes,
            canvas,
            data * 0.0,
            {**slice_info, "index": 1},
            (0, 0, 1),
            coords,
            quality="preview",
            aspect=1.0,
        )

        frame = np.asarray(canvas.buffer_rgba())
        np.testing.assert_array_equal(frame[400, outside_x], before_outside)
        self.assertFalse(np.array_equal(frame[400, int(image_box.x1) - 30], before_inside))


if __name__ == "__main__":
    unittest.main()
