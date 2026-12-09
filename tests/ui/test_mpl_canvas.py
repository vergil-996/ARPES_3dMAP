# -*- coding: utf-8 -*-
"""二维 Matplotlib 画布：分数 DPI 局部重绘不留白线，blit 与缓冲直写照常可用。

上游 FigureCanvasQTAgg.paintEvent 先按 widget palette 擦底再按脏区裁切拷贝；
Windows 分数缩放下两者取整不一致，局部重绘会在边缘留下永久白线。
"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from matplotlib.figure import Figure
from PyQt5.QtCore import QPoint, QRect
from PyQt5.QtGui import QColor, QImage, QPainter, QPalette, QRegion
from PyQt5.QtWidgets import QApplication

from bandscope.app.qt_bootstrap import configure_qt_plugin_path

configure_qt_plugin_path()

from bandscope.ui import theme
from bandscope.ui.mpl_canvas import BandScopeFigureCanvas

#: 计划里点名的三档 Windows 分数缩放（外加整数倍做对照）。
FRACTIONAL_RATIOS = (1.0, 1.25, 1.5, 1.5625)


class BandScopeFigureCanvasTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_canvas(self, size=(240, 180), facecolor="#101418", ratio=1.0):
        figure = Figure(
            figsize=(size[0] / 100.0, size[1] / 100.0), dpi=100, facecolor=facecolor
        )
        canvas = BandScopeFigureCanvas(figure)
        canvas.resize(*size)
        # 先真正显示一次：没显示过的控件在 render() 时会补发 resize，触发整幅重绘，
        # 把随后写进缓冲的内容冲掉。
        canvas.show()
        QApplication.processEvents()
        # resizeEvent 会按真实屏幕重设像素比；这里在缩放之后再手动模拟分数 DPI。
        canvas._set_device_pixel_ratio(ratio)
        canvas.draw()
        QApplication.processEvents()
        self.addCleanup(canvas.deleteLater)
        return canvas

    @staticmethod
    def render(canvas, region=None):
        """真的走一遍 paintEvent；region 给定时只重绘那块脏区。"""
        image = QImage(canvas.size(), QImage.Format_ARGB32)
        image.fill(QColor(theme.CANVAS_BG))
        if region is None:
            canvas.render(image)
        else:
            # 脏区内容会画到 targetOffset：偏移取脏区左上角，落点才与整窗渲染一致。
            canvas.render(image, region.topLeft(), QRegion(region))
        return image

    def test_partial_repaint_matches_the_full_repaint(self):
        for ratio in FRACTIONAL_RATIOS:
            with self.subTest(ratio=ratio):
                canvas = self.make_canvas(ratio=ratio)
                region = QRect(17, 11, 61, 47)
                full = self.render(canvas)
                partial = self.render(canvas, region)
                for y in range(region.top(), region.bottom() + 1):
                    for x in range(region.left(), region.right() + 1):
                        self.assertEqual(
                            partial.pixelColor(x, y), full.pixelColor(x, y), (x, y)
                        )

    def test_partial_repaint_leaves_no_white_pixels(self):
        for ratio in FRACTIONAL_RATIOS:
            with self.subTest(ratio=ratio):
                canvas = self.make_canvas(ratio=ratio)
                region = QRect(3, 5, 199, 151)
                image = self.render(canvas, region)
                white = QColor(255, 255, 255)
                for y in range(region.top(), region.bottom() + 1):
                    for x in range(region.left(), region.right() + 1):
                        self.assertNotEqual(image.pixelColor(x, y), white, (x, y))

    def test_blit_still_refreshes_only_the_axes_region(self):
        canvas = self.make_canvas(facecolor="#000000")
        axes = canvas.figure.add_subplot(111)
        axes.set_facecolor("#000000")
        (line,) = axes.plot([0.0, 1.0, 2.0], [0.0, 1.0, 0.0], color="#ff0000")
        canvas.draw()

        background = canvas.copy_from_bbox(axes.bbox)
        line.set_ydata([1.0, 0.0, 1.0])
        canvas.restore_region(background)
        axes.draw_artist(line)
        canvas.blit(axes.bbox)

        image = self.render(canvas)
        red = QColor(255, 0, 0)
        self.assertTrue(
            any(
                image.pixelColor(x, y) == red
                for y in range(image.height())
                for x in range(image.width())
            ),
            "blit 之后的局部刷新没有出现在画布上",
        )

    def test_direct_buffer_writes_show_up_after_a_partial_repaint(self):
        canvas = self.make_canvas(facecolor="#000000")
        frame = np.asarray(canvas.buffer_rgba())
        self.assertTrue(frame.flags.writeable)
        frame[10:20, 10:20] = (255, 0, 0, 255)
        # 缓冲直写之后不能再有挂起的整幅重绘：paintEvent 开头会执行 _draw_idle()。
        canvas._draw_pending = False

        image = self.render(canvas, QRect(5, 5, 40, 40))

        self.assertEqual(image.pixelColor(15, 15), QColor(255, 0, 0))

    def test_widget_palette_follows_the_canvas_background(self):
        canvas = self.make_canvas()
        self.assertEqual(
            canvas.palette().color(QPalette.Window), QColor(theme.CANVAS_BG)
        )
        canvas.apply_theme()
        self.assertEqual(
            canvas.palette().color(QPalette.Window), QColor(theme.CANVAS_BG)
        )

    def test_corner_radius_clips_the_canvas_corners(self):
        canvas = self.make_canvas(facecolor="#ff0000")
        red = QColor("#ff0000")
        background = QColor(theme.CANVAS_BG)
        self.assertEqual(canvas.corner_radius, 0)
        self.assertEqual(self.render(canvas).pixelColor(0, 0), red)

        canvas.set_corner_radius(6)
        self.assertEqual(canvas.corner_radius, 6)

        image = self.render(canvas)
        # 四角之外不画：留给单元格的圆角描边；其余照常。
        self.assertEqual(image.pixelColor(0, 0), background)
        self.assertEqual(image.pixelColor(6, 6), red)
        self.assertEqual(image.pixelColor(0, canvas.height() // 2), red)
        # 局部重绘同样守住圆角。
        self.assertEqual(
            self.render(canvas, QRect(0, 0, 20, 20)).pixelColor(0, 0), background
        )

        canvas.set_corner_radius(0)
        self.assertEqual(self.render(canvas).pixelColor(0, 0), red)

    def test_overflow_strip_is_filled_with_the_figure_facecolor(self):
        canvas = self.make_canvas(facecolor="#101418")
        image = QImage(40, 30, QImage.Format_ARGB32)
        image.fill(QColor(255, 255, 255))
        painter = QPainter(image)
        # 缓冲的逻辑尺寸比 widget 小：右、下各留一条溢出带。
        canvas._fill_overflow(painter, 20.0, 10.0)
        painter.end()

        facecolor = QColor("#101418")
        self.assertEqual(image.pixelColor(30, 5), facecolor)
        self.assertEqual(image.pixelColor(5, 20), facecolor)
        # 没溢出的区域保持原样。
        self.assertEqual(image.pixelColor(5, 5), QColor(255, 255, 255))


if __name__ == "__main__":
    unittest.main()
