# -*- coding: utf-8 -*-
"""视图拖放用的 MIME 常量与拖拽跟随体。

页面树 / 分组树与视图网格都要用同一套常量；单独放一个模块，避免
``page_tree`` 与 ``view_grid`` 互相导入成环。
"""
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QPainter, QPixmap

#: 页面树 / 分组树把页面拖出去时携带的 MIME；载荷是 ``page_id``（UTF-8）。
PAGE_MIME = "application/x-bandscope-page"
#: 视图标题条拖动时携带的 MIME；载荷是 ``view_id``（UTF-8）。
VIEW_MIME = "application/x-bandscope-view"
#: 拖拽时跟随光标的虚化复制体的不透明度。
GHOST_OPACITY = 0.65


def ghost_pixmap(pixmap, opacity: float = GHOST_OPACITY):
    """把一块画面做成半透明的拖拽跟随体；抓不到画面时返回 ``None``。"""
    if pixmap is None or pixmap.isNull():
        return None
    ghost = QPixmap(pixmap.size())
    ghost.fill(Qt.transparent)
    painter = QPainter(ghost)
    painter.setOpacity(float(opacity))
    painter.drawPixmap(0, 0, pixmap)
    painter.end()
    return ghost
