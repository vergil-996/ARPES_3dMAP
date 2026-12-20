# -*- coding: utf-8 -*-
"""压在原生三维画布上面的圆角描边浮窗。

三维画布是原生 Win32 子窗口（VTK 的 ``QVTKRenderWindowInteractor`` 自己调
``winId()`` 并设 ``WA_PaintOnScreen``）：它不经过主窗口的绘制缓冲，单元格上的
描边压不住它，也裁不出抗锯齿圆角。这里用与悬浮工具条同一套做法——顶层无边框
透明浮窗、由 DWM 硬件合成——把单元格那一圈描边再画一遍盖在画布上面，四角因此
是圆角。

浮窗对鼠标与键盘完全透明（``Qt.WindowTransparentForInput``），不激活、不抢焦点；
除那一圈描边外保持逐像素透明。它跟着所属渲染面与宿主窗口移动 / 缩放 / 显隐，
模态对话框打开时收起（``Qt.Tool`` 浮窗在 Windows 上会压在它上面）。
"""
from PyQt5.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt
from PyQt5.QtGui import QPainter, QPainterPath, QPen
from PyQt5.QtWidgets import QApplication, QWidget

import bandscope.ui.theme as theme
from bandscope.ui.floating_layer import (
    defer,
    is_layer_event,
    is_layer_window,
    layer_blocked,
    stack_overlay_below_companions,
)

__all__ = ["ViewFrameOverlay"]


class ViewFrameOverlay(QWidget):
    """盖在原生渲染面上的单元格描边：聚焦时是强调色圆角环，否则是圆角细边框。

    画的就是单元格自己那一圈（外轮廓圆角 ``radius``、向内 ``ring_width`` 宽），
    只是画在渲染面上面：原生画布的直角尖角落在这一圈里，被它盖住。
    """

    def __init__(self, parent, *, inset, ring_width, radius):
        super().__init__(
            parent,
            Qt.Tool
            | Qt.FramelessWindowHint
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.NoFocus)
        #: 渲染面相对单元格画面区的内缩：浮窗要把渲染面外扩这么多才等于画面区。
        self._inset = max(0, int(inset))
        self._ring_width = max(1, int(ring_width))
        self._radius = max(1, int(radius))
        self._focused = False
        self._install_filters()

    # ------------------------------------------------------------------ 状态
    def set_focused(self, focused: bool):
        focused = bool(focused)
        if focused == self._focused:
            return
        self._focused = focused
        self.update()

    def is_focused(self) -> bool:
        return self._focused

    def apply_theme(self):
        """主题切换：描边颜色按新主题重画。"""
        self.update()

    # ------------------------------------------------------------------ 摆位
    def target_rect(self) -> QRect:
        """浮窗应当盖住的矩形（全局坐标）：渲染面外扩一圈内缩量 = 单元格画面区。"""
        parent = self.parentWidget()
        if parent is None:
            return QRect()
        margin = 2 * self._inset
        return QRect(
            parent.mapToGlobal(QPoint(-self._inset, -self._inset)),
            parent.size() + QSize(margin, margin),
        )

    def _can_show(self) -> bool:
        parent = self.parentWidget()
        if parent is None or not parent.isVisible():
            return False
        window = parent.window()
        if window is None or not window.isVisible() or window.isMinimized():
            return False
        # 模态对话框与宿主名下可见的其它顶层窗口都会压在描边上面：必须让位。
        # 弹出菜单（Qt.Popup）不算：右键菜单开着时描边必须留在原处。
        return not layer_blocked(window)

    def sync(self):
        """按所属渲染面的当前位置与宿主状态摆位 / 显隐。"""
        if not self._can_show():
            self.hide()
            return
        rect = self.target_rect()
        if rect.isEmpty():
            self.hide()
            return
        if self.geometry() != rect:
            self.setGeometry(rect)
        if not self.isVisible():
            self.show()
        parent = self.parentWidget()
        if parent is not None:
            stack_overlay_below_companions(self, parent.window())

    # ------------------------------------------------------------------ 跟随
    def _install_filters(self):
        parent = self.parentWidget()
        if parent is not None:
            parent.installEventFilter(self)
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

    def eventFilter(self, watched, event):
        try:
            return self._event_filter(watched, event)
        except RuntimeError:
            # 应用级过滤器：事件投递期间浮窗可能已被销毁；虚函数里未捕获的异常会被
            # PyQt5 转成 qFatal 中止整个进程。
            return False

    def _event_filter(self, watched, event):
        event_type = event.type()
        parent = self.parentWidget()
        if watched is self:
            if event_type == QEvent.ParentChange:
                # 换父控件后所属渲染面可能变了：下一拍按新的位置重新同步。
                defer(self, 0, self.sync)
            return False
        if watched is parent:
            if event_type in (QEvent.Move, QEvent.Resize, QEvent.Show, QEvent.Hide):
                self.sync()
                return False
        elif parent is not None:
            # 宿主顶层窗口每次现取：渲染面是先建的，构造时它自己还是顶层，
            # 缓存下来的话主窗口移动时浮窗就收不到 Move 事件。
            window = parent.window()
            if window is not None and window is not parent and watched is window:
                if event_type in (
                    QEvent.Move,
                    QEvent.Resize,
                    QEvent.Show,
                    QEvent.Hide,
                    QEvent.WindowStateChange,
                ):
                    self.sync()
                    return False
        if (
            is_layer_event(watched, event) and not is_layer_window(watched)
        ) or (
            event_type in (QEvent.Show, QEvent.Hide)
            and isinstance(watched, QWidget)
            and watched.isModal()
        ):
            # 顶层窗口开关或激活（含模态与非模态对话框）：下一拍按最新层级重新同步。
            defer(self, 0, self.sync)
        return False

    # ------------------------------------------------------------------ 绘制
    def paintEvent(self, _event):
        # 顶层透明浮窗：不擦底、不遮罩，直接画抗锯齿圆角环；环外与环内保持逐像素透明。
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        width = float(self._ring_width)
        radius = float(self._radius)
        outer = QRectF(self.rect())
        ring = QPainterPath()
        ring.addRoundedRect(outer, radius, radius)
        hole = QPainterPath()
        hole.addRoundedRect(
            outer.adjusted(width, width, -width, -width),
            max(0.0, radius - width),
            max(0.0, radius - width),
        )
        painter.setPen(Qt.NoPen)
        if self._focused:
            painter.setBrush(theme.token_color("ACCENT"))
            painter.drawPath(ring.subtracted(hole))
        else:
            # 非聚焦：单元格的画布底色 + 1px 圆角边框，盖住原生画布的直角尖角。
            painter.setBrush(theme.token_color("CANVAS_BG"))
            painter.drawPath(ring.subtracted(hole))
            border = QPainterPath()
            border.addRoundedRect(
                outer.adjusted(0.5, 0.5, -0.5, -0.5), radius - 0.5, radius - 0.5
            )
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(theme.token_color("BORDER_HEX"), 1))
            painter.drawPath(border)
        painter.end()
