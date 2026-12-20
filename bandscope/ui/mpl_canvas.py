# -*- coding: utf-8 -*-
"""二维 Matplotlib 画布：修掉 Windows 分数缩放下局部重绘的 1px 白线。

上游 ```FigureCanvasQTAgg.paintEvent``` 每次局部脏区重绘都先用 widget palette
（默认纯白）执行 ```painter.eraseRect(rect)```，再按 ```event.rect() *
device_pixel_ratio``` 调 ```copy_from_bbox```。分数缩放（1.25 / 1.5 / 1.5625）下
Agg 的整数截断常比 Qt 擦除区域少 1 个物理像素，于是每次局部重绘都在露出边缘
留下一条永久白线；窗口遮挡、折叠展开、右键菜单收起都会触发。

这里改成整幅 Agg 缓冲零拷贝直绘：不再擦底、不再按脏区做浮点裁切，
```QPainter``` 自己按 ```event.region()``` 裁剪。局部 ```blit()``` 仍然照常可用
（```restore_region``` / ```copy_from_bbox``` / ```blit``` 都没动）。
"""
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg
from PyQt5.QtCore import QPoint, QRectF
from PyQt5.QtGui import QColor, QImage, QPainter, QPainterPath, QPalette

from bandscope.ui import theme


class BandScopeFigureCanvas(FigureCanvasQTAgg):
    """整幅 Agg 缓冲直绘的 ```FigureCanvasQTAgg```。"""

    def __init__(self, figure=None, *args, **kwargs):
        super().__init__(figure, *args, **kwargs)
        #: 四角圆角半径；0 是直角（对话框里的画布保持直角）。
        self._corner_radius = 0
        self.sync_background()

    # ------------------------------------------------------------------ 圆角
    @property
    def corner_radius(self) -> int:
        """画布四角的圆角半径（0 = 直角）。"""
        return self._corner_radius

    def set_corner_radius(self, radius: int):
        """把画布四角裁成圆角：视图里的画布要与单元格的圆角描边对齐。"""
        radius = max(0, int(radius))
        if radius == self._corner_radius:
            return
        self._corner_radius = radius
        self.update()

    # ------------------------------------------------------------------ 背景
    def sync_background(self):
        """把 widget palette 背景同步成当前主题画布色（兜底防闪白）。

        绘制本身不再擦底；这里只是让 Qt 在我们还没画到的地方（极端取整、
        首次显示前）用画布色而不是白色填充。
        """
        color = QColor(theme.CANVAS_BG)
        current = self.palette()
        if current.color(QPalette.Window) == color and current.color(QPalette.Background) == color:
            return
        palette = QPalette(current)
        palette.setColor(QPalette.Window, color)
        palette.setColor(QPalette.Background, color)
        self.setPalette(palette)

    def apply_theme(self):
        """主题刷新钩子：theme.apply_widget_theme 遍历子控件时会调用。"""
        self.sync_background()

    def background_color(self):
        """溢出条带用色：优先 figure 自己的底色，异常时退回主题画布色。"""
        try:
            red, green, blue, alpha = self.figure.get_facecolor()
            return QColor.fromRgbF(float(red), float(green), float(blue), float(alpha))
        except Exception:
            return QColor(theme.CANVAS_BG)

    # ------------------------------------------------------------------ 绘制
    def paintEvent(self, event):
        self._draw_idle()  # 有挂起的绘制才动手。
        # 还没有 renderer：等 FigureCanvasAgg.draw() 跑完再画。
        if not hasattr(self, "renderer"):
            return
        painter = QPainter(self)
        try:
            if self._corner_radius > 0:
                # 四角之外留给单元格的圆角描边：裁剪路径走抗锯齿，边缘不露锯齿。
                painter.setRenderHint(QPainter.Antialiasing, True)
                clip = QPainterPath()
                clip.addRoundedRect(
                    QRectF(self.rect()), self._corner_radius, self._corner_radius
                )
                painter.setClipPath(clip)
            # 零拷贝读整幅 Agg 缓冲：QPainter 自己按脏区裁剪，不做浮点裁切。
            buf = memoryview(self.buffer_rgba())
            qimage = QImage(
                buf, buf.shape[1], buf.shape[0], QImage.Format_RGBA8888
            )
            ratio = float(self.device_pixel_ratio)
            qimage.setDevicePixelRatio(ratio)
            painter.drawImage(QPoint(0, 0), qimage)
            self._fill_overflow(painter, qimage.width() / ratio, qimage.height() / ratio)
            self._draw_rect_callback(painter)
        finally:
            painter.end()

    def _fill_overflow(self, painter, image_width, image_height):
        """极端分数 DPI 下 widget 比缓冲的逻辑尺寸大 1px 时补色（绝不用白色）。"""
        widget_width = float(self.width())
        widget_height = float(self.height())
        if widget_width <= image_width and widget_height <= image_height:
            return
        color = self.background_color()
        if widget_width > image_width:
            painter.fillRect(
                QRectF(image_width, 0.0, widget_width - image_width, widget_height), color
            )
        if widget_height > image_height:
            painter.fillRect(
                QRectF(0.0, image_height, widget_width, widget_height - image_height), color
            )
