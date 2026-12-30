# -*- coding: utf-8 -*-
"""右侧视图网格：把页面拖进来就多一个视图，标题条可拖动交换，× 只关视图。

视图记录与准入由工作区管理。网格按行优先摆放各视图的实时渲染面，
兼容单活动画布与快照。前六格沿用原布局，更多视图按需增加行列。
"""
from dataclasses import dataclass
from math import isqrt
from typing import Dict, List, Optional, Sequence, Tuple
from weakref import ref

from PyQt5 import sip
from PyQt5.QtCore import (
    QEvent,
    QMimeData,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSignalBlocker,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt5.QtGui import QColor, QDrag, QPainter, QPainterPath, QPen, QPixmap, QWindow
from PyQt5.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollBar,
    QSizePolicy,
    QToolButton,
    QWidget,
)

import bandscope.ui.theme as theme
from bandscope.contracts.services import MAX_VIEWS  # 仅兼容旧导入，不作数量限制
from bandscope.ui.fluent_icon import FluentIconLabel
from bandscope.ui.frame_overlay import ViewFrameOverlay
from bandscope.ui.surface_style import (
    FOCUS_RING_WIDTH,
    FOCUS_RING_RADIUS,
    NATIVE_SURFACE_INSET,
    SURFACE_CORNER_RADIUS,
)

from .page_tree import page_icon_name
from .view_mime import PAGE_MIME, VIEW_MIME, ghost_pixmap

__all__ = [
    "PAGE_MIME",
    "VIEW_MIME",
    "MAX_VIEWS",
    "PLACEHOLDER_HINT",
    "SURFACE_CORNER_RADIUS",
    "NATIVE_SURFACE_INSET",
    "surface_inset",
    "cell_body_rect",
    "ViewGrid",
    "ViewGridEntry",
    "ViewCellHeader",
    "ViewCellBody",
    "ViewFocusLed",
    "ViewPlaceholder",
    "grid_shape",
]

#: 单元格标题条高度、单元格之间的间距与最小尺寸。
#: 标题条高度取 30：关闭按钮沿用页眉删除按钮的 28×28，实际渲染高度是 30。
HEADER_HEIGHT = 30
CELL_GAP = 6
CELL_MIN_WIDTH = 160
CELL_MIN_HEIGHT = 120
# 窗口很窄时保留标题操作区和可点击的画面区，超出可用高度时按行滚动。
COMPACT_CELL_WIDTH = 108
COMPACT_CELL_HEIGHT = HEADER_HEIGHT + 36
#: 聚焦描边宽度、圆角与原生渲染面内缩统一由共享库 ``bandscope.ui.surface_style`` 提供，
#: 本模块按原导出名再导出，供同目录与网格消费者使用。
#: 一个视图都没有时的空态提示。
EMPTY_HINT = "从左侧页面树或分组拖入页面以创建视图"
#: 空缺视图位（还没放视图的格子）上的提示文案。
PLACEHOLDER_HINT = "拖入标签页"
NO_PREVIEW = "（无预览）"
#: 挂起状态的兜底放行时间：宿主没有来放行（裸工作区、测试）时自己放行。
PENDING_FALLBACK_MS = 400


def _is_alive(widget) -> bool:
    """Qt 控件是否仍然存活（未被 C++ 侧销毁）。"""
    if widget is None:
        return False
    try:
        return not sip.isdeleted(widget)
    except TypeError:
        return True


def _is_native(widget) -> bool:
    """控件是不是原生窗口：它不经过主窗口的绘制缓冲，裁不出抗锯齿圆角。"""
    if not _is_alive(widget):
        return False
    return widget.testAttribute(Qt.WA_NativeWindow) or widget.testAttribute(
        Qt.WA_PaintOnScreen
    )


def _has_native_window(widget) -> bool:
    """渲染面当前页上是否有原生窗口（VTK 三维画布）。

    VTK 的 ``QVTKRenderWindowInteractor`` 构造时调 ``winId()`` 建原生 Win32
    子窗口并设 ``WA_PaintOnScreen``；它压在单元格上面，描边盖不住它。
    子控件只看没被显式隐藏的：二维画布 / 空白页在页上时，隐藏着的三维画布不算。
    """
    if not _is_alive(widget):
        return False
    if _is_native(widget):
        # 渲染面自己就是原生窗口：不管此刻有没有显示，都按原生处理。
        return True
    try:
        children = widget.findChildren(QWidget)
    except RuntimeError:
        return False
    return any(
        _is_alive(child) and _is_native(child) and not child.isHidden()
        for child in children
    )


def surface_inset(widget) -> int:
    """渲染面相对单元格画面区的内缩：原生渲染面多收 1px，其余按描边宽度。"""
    return NATIVE_SURFACE_INSET if _has_native_window(widget) else FOCUS_RING_WIDTH


def cell_body_rect(cell: QRect) -> QRect:
    """单元格画面区：整格去掉标题条那一截。

    聚焦描边画在这里，空缺位的虚线占位框也取同一块——两者外轮廓等大。
    """
    return QRect(
        cell.left(),
        cell.top() + HEADER_HEIGHT,
        cell.width(),
        max(1, cell.height() - HEADER_HEIGHT),
    )


def grid_shape(count) -> Tuple[int, int]:
    """按行填充近方形网格，先加列再加行，返回 (行数, 列数)。"""
    number = int(count)
    if number <= 0:
        return 0, 0
    columns = isqrt(number - 1) + 1
    return (number - 1) // columns + 1, columns


@dataclass
class ViewGridEntry:
    """一个视图在网格里的展示数据；页面记录不在本模块。"""

    view_id: str
    title: str = ""
    page_kind: str = ""
    scope_label: str = ""
    #: 页型提供者声明的 SiUI 图标名；空串使用默认页面图标。
    icon_name: str = ""


class ViewFocusLed(QLabel):
    """标题条上的聚焦指示灯：活动视图是实心圆，其余是空心细环。

    只是提示，不吃鼠标事件：鼠标穿透后按在灯上等同于按在标题条上。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("view_cell_led")
        self.setFixedSize(8, 8)
        self.setStyleSheet("background: transparent;")
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._active = False
        #: 供外部（测试、验收脚本）读取的公开状态。
        self.active = False
        self.setToolTip("点击聚焦")

    def is_active(self) -> bool:
        return self._active

    def set_active(self, active: bool):
        active = bool(active)
        if active == self._active:
            return
        self._active = active
        self.active = active
        self.setProperty("active", active)
        self.setToolTip("当前聚焦视图" if active else "点击聚焦")
        self.update()

    def apply_theme(self):
        """主题切换：灯的颜色按新主题重画。"""
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        # 圆心取连续坐标的中心：8×8 的整数 center() 是 (3,3)，圆环描边会压在控件
        # 边界上被裁掉一半，看着像缺口而不是环。
        width = float(self.width())
        height = float(self.height())
        center = QPointF(width / 2.0, height / 2.0)
        # 半径留 1.5px 边距：描边与外发光都完整落在灯里。
        radius = max(1.0, min(width, height) / 2.0 - 1.5)
        if self._active:
            glow = theme.token_color("ACCENT")
            glow.setAlpha(70)
            painter.setPen(Qt.NoPen)
            painter.setBrush(glow)
            painter.drawEllipse(center, radius + 1.0, radius + 1.0)
            painter.setBrush(theme.token_color("ACCENT"))
            painter.drawEllipse(center, radius, radius)
        else:
            pen = QPen(theme.token_color("TEXT_3"))
            pen.setWidthF(1.0)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(center, radius, radius)
        painter.end()


class ViewCellHeader(QWidget):
    """视图标题条：拖动手柄 + 聚焦灯 + 图标 + 标题 + ×。"""

    clicked = pyqtSignal(str)
    close_requested = pyqtSignal(str)

    def __init__(self, view_id, entry: ViewGridEntry, parent=None):
        super().__init__(parent)
        self.view_id = str(view_id)
        self.setObjectName("view_cell_header")
        self.setFixedHeight(HEADER_HEIGHT)
        self.setCursor(Qt.PointingHandCursor)
        self.setAcceptDrops(True)
        self._press_pos: Optional[QPoint] = None
        self._active = False

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 6, 0)
        layout.setSpacing(6)

        self.handle = QLabel("⋮⋮", self)
        self.handle.setStyleSheet(
            f"color: {theme.TEXT_3}; background: transparent; font-size: 11px;"
        )
        self.handle.setToolTip("拖动可与其他视图交换位置")
        layout.addWidget(self.handle)

        self.led = ViewFocusLed(self)
        layout.addWidget(self.led)

        self.icon = FluentIconLabel(self)
        self.icon.setFixedSize(16, 16)
        layout.addWidget(self.icon)

        self.title = QLabel(self)
        self.title.setProperty("i18nSkip", True)  # page name, including user overrides
        self.title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.title.setStyleSheet(
            f"color: {theme.TEXT_1}; background: transparent; font-size: 11px; font-weight: 600;"
        )
        layout.addWidget(self.title, 1)

        self.close_button = QToolButton(self)
        self.close_button.setObjectName("view_cell_close")
        self.close_button.setText("×")
        self.close_button.setToolTip("关闭视图（不删除结果页）")
        self.close_button.setCursor(Qt.PointingHandCursor)
        # 与原页眉的页面删除按钮同一套外观；语义改为只关视图。
        self.close_button.setFixedSize(28, 28)
        # 标题条只有 28 高：不让布局按按钮自身的高度提示把它撑高。
        self.close_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.close_button.clicked.connect(lambda: self.close_requested.emit(self.view_id))
        layout.addWidget(self.close_button)

        self._icon_name = ""
        self.set_entry(entry)

    # ---------------------------------------------------------------- 展示
    def set_entry(self, entry: ViewGridEntry):
        title = str(entry.title or "")
        scope = str(entry.scope_label or "")
        label = (title, scope, entry.icon_name)
        if getattr(self, "_entry_label", None) == label:
            return
        self._entry_label = label
        self._icon_name = str(entry.icon_name or "")
        self.title.setText(title)
        self.title.setToolTip(title)
        self.icon.set_fluent_icon(page_icon_name(self._icon_name), 14, theme.TEXT_2)
        self.setToolTip(f"{title}\n数据范围：{scope}" if scope else title)

    def apply_theme(self):
        """主题切换：图标颜色是设置时按当时的主题定的，这里按新主题重画。"""
        self.icon.set_fluent_icon(page_icon_name(self._icon_name), 14, theme.TEXT_2)
        self.led.apply_theme()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 窄分隔栏下先让出装饰空间，关闭按钮仍留在本格内。
        width = self.width()
        self.handle.setVisible(width >= COMPACT_CELL_WIDTH)
        self.icon.setVisible(width >= 88)
        self.led.setVisible(width >= 68)
        self.title.setVisible(width >= 56)

    def set_active(self, active: bool):
        if self._active == bool(active) and self.property("active") is not None:
            return
        self._active = bool(active)
        self.led.set_active(self._active)
        self.setProperty("active", self._active)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    # ---------------------------------------------------------------- 交互
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._press_pos = event.pos()
            self.clicked.emit(self.view_id)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._press_pos is not None and (event.buttons() & Qt.LeftButton):
            distance = (event.pos() - self._press_pos).manhattanLength()
            if distance >= QApplication.startDragDistance():
                self._press_pos = None
                self._start_drag()
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._press_pos = None
        super().mouseReleaseEvent(event)

    def drag_ghost_pixmap(self):
        """拖拽时跟随光标的虚化复制体（标题条自身）。"""
        return ghost_pixmap(self.grab())

    def _start_drag(self):
        mime = QMimeData()
        mime.setData(VIEW_MIME, self.view_id.encode("utf-8"))
        mime.setText(self.view_id)
        drag = QDrag(self)
        drag.setMimeData(mime)
        ghost = self.drag_ghost_pixmap()
        if ghost is not None:
            drag.setPixmap(ghost)
            drag.setHotSpot(QPoint(ghost.width() // 2, ghost.height() // 2))
        else:
            drag.setHotSpot(self.rect().topLeft())
        drag.exec_(Qt.MoveAction)


class _RoundedSnapshotLabel(QLabel):
    """非活动视图的静态快照：按画布可见区域的圆角裁剪。

    快照铺满整个单元格，不裁的话它的直角会压到单元格的圆角框上。
    """

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        clip = QPainterPath()
        clip.addRoundedRect(
            QRectF(self.rect()).adjusted(
                FOCUS_RING_WIDTH,
                FOCUS_RING_WIDTH,
                -FOCUS_RING_WIDTH,
                -FOCUS_RING_WIDTH,
            ),
            SURFACE_CORNER_RADIUS,
            SURFACE_CORNER_RADIUS,
        )
        painter.setClipPath(clip)
        pixmap = self.pixmap()
        if pixmap is None or pixmap.isNull():
            painter.setPen(QColor(theme.TEXT_3))
            painter.drawText(self.rect(), Qt.AlignCenter, self.text())
        else:
            size = pixmap.size()
            painter.drawPixmap(
                QPoint(
                    (self.width() - size.width()) // 2,
                    (self.height() - size.height()) // 2,
                ),
                pixmap,
            )
        painter.end()


class ViewCellBody(QFrame):
    """视图画面区：非活动视图显示快照，按下即请求激活。

    聚焦视图的整格强调色描边也画在这里：渲染面相对本控件内缩一圈，
    描边落在露出来的那一圈上。描边外沿与单元格自己的圆角框共用同一套
    外轮廓，所以画布可见区域是圆角。

    描边不能画进渲染栈——三维画布是原生 Win32 子窗口，普通控件盖不住
    它：原生渲染面改由 ``ViewFrameOverlay`` 把同一圈描边画在它上面。
    """

    clicked = pyqtSignal(str)

    def __init__(self, view_id, parent=None):
        super().__init__(parent)
        self.view_id = str(view_id)
        self.setObjectName("view_cell_body")
        self.setAcceptDrops(True)
        self._focused = False

    def set_focused(self, focused: bool):
        focused = bool(focused)
        if focused == self._focused:
            return
        self._focused = focused
        self.update()

    def is_focused(self) -> bool:
        return self._focused

    def paintEvent(self, event):
        # 底板、边框与聚焦描边都自己用抗锯齿画：QSS 的圆角在这里画不圆，
        # 四角仍是直角底色，会和描边的圆角对不上。
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(self.rect())
        painter.setPen(Qt.NoPen)
        painter.setBrush(theme.token_color("CANVAS_BG"))
        painter.drawRoundedRect(rect, FOCUS_RING_RADIUS, FOCUS_RING_RADIUS)
        painter.setBrush(Qt.NoBrush)
        if self._focused:
            # 描边外沿对齐单元格圆角框的外轮廓：路径内缩半个画笔宽，圆角同步收半个。
            radius = FOCUS_RING_RADIUS - FOCUS_RING_WIDTH / 2.0
            painter.setPen(QPen(theme.token_color("ACCENT"), FOCUS_RING_WIDTH))
            painter.drawRoundedRect(
                rect.adjusted(1.0, 1.0, -1.0, -1.0), radius, radius
            )
        else:
            painter.setPen(QPen(theme.token_color("BORDER_HEX"), 1))
            painter.drawRoundedRect(
                rect.adjusted(0.5, 0.5, -0.5, -0.5),
                FOCUS_RING_RADIUS - 0.5,
                FOCUS_RING_RADIUS - 0.5,
            )
        painter.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.view_id)
        super().mousePressEvent(event)


class ViewPlaceholder(QFrame):
    """空缺视图位：虚线圆角边框 + 「拖入标签页」提示。

    虚线框的外轮廓与视图画面区的聚焦描边一致（同大、同圆角）。
    鼠标穿透：它只是提示，真实点击与拖放都交给下面的网格处理。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("view_placeholder")
        self.setStyleSheet("background: transparent;")
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._highlighted = False
        self.label = QLabel(PLACEHOLDER_HINT, self)
        self.label.setObjectName("view_placeholder_text")
        self.label.setAlignment(Qt.AlignCenter)
        self.label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.addWidget(self.label)
        self.apply_theme()

    def text(self) -> str:
        return self.label.text()

    def is_highlighted(self) -> bool:
        return self._highlighted

    def set_highlighted(self, highlighted: bool):
        highlighted = bool(highlighted)
        if highlighted == self._highlighted:
            return
        self._highlighted = highlighted
        self.apply_theme()

    def apply_theme(self):
        """主题切换：边框与文字颜色按新主题重画。"""
        accent = theme._qss_color("ACCENT") if self._highlighted else theme._qss_color("TEXT_3")
        theme.set_stylesheet_if_changed(
            self.label,
            f"color: {accent}; background: transparent; font-size: 11px;",
        )
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        # 外沿贴着控件边缘：1px 画笔内缩半个笔宽，圆角同步收半个。
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        pen = QPen(Qt.DashLine)
        pen.setWidthF(1.0)
        pen.setColor(theme.token_color("ACCENT" if self._highlighted else "BORDER_HEX"))
        painter.setPen(pen)
        if self._highlighted:
            painter.setBrush(theme.token_color("ACCENT_SOFT"))
        else:
            painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(
            rect, FOCUS_RING_RADIUS - 0.5, FOCUS_RING_RADIUS - 0.5
        )
        painter.end()


class ViewGrid(QWidget):
    """视图网格容器：布局、标题条、拖入 / 交换、点选激活、空态。"""

    page_drop_requested = pyqtSignal(str)
    view_clicked = pyqtSignal(str)
    view_close_requested = pyqtSignal(str)
    view_swap_requested = pyqtSignal(str, str)
    #: 网格尺寸变了（窗口 / 分割条 / 布局）：双视图迁移的方向与视口逃逸距离已过期。
    geometry_changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("view_grid")
        self.setAcceptDrops(True)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumSize(CELL_MIN_WIDTH, CELL_MIN_HEIGHT)

        self._entries: Dict[str, ViewGridEntry] = {}
        self._order: List[str] = []
        self._active_id: Optional[str] = None
        self._headers: Dict[str, ViewCellHeader] = {}
        self._bodies: Dict[str, ViewCellBody] = {}
        self._snapshots: Dict[str, QLabel] = {}
        self._pixmaps: Dict[str, Optional[QPixmap]] = {}
        self._cell_rects: Dict[str, QRect] = {}
        self._body_rects: Dict[str, QRect] = {}
        self._row_scroll = QScrollBar(Qt.Vertical, self)
        self._row_scroll.setAccessibleName("浏览视图行")
        self._row_scroll.setFocusPolicy(Qt.NoFocus)
        self._row_scroll.hide()
        self._row_scroll.valueChanged.connect(self._scroll_rows)
        #: 空缺视图位（还没放视图的格子）：虚线占位框。
        self._placeholders: List[ViewPlaceholder] = []
        self._placeholder_rects: List[QRect] = []
        #: 装了本网格事件过滤器的控件：拖放事件由网格统一处理。
        self._filter_targets: List[QWidget] = []
        self._stage: Optional[QWidget] = None
        #: 第二期：每个视图自己的实时渲染面（没有就用快照）。
        self._surfaces: Dict[str, QWidget] = {}
        #: 未聚焦视图收到按下时的补充处理（聚焦之后调用）；见 set_inactive_press_handler。
        self._inactive_press_handler = None
        #: 视图关掉后停靠在这里的渲染面：始终挂在网格下，不换父控件、不销毁。
        self._parked: List[QWidget] = []
        #: 原生渲染面的描边浮窗：按渲染面对象索引（浮窗挂在渲染面上跟着它走）。
        self._frames: Dict[int, ViewFrameOverlay] = {}
        #: 放大只改可见范围。显式指定其他视图时保留当前焦点。
        self._zoom_target: Optional[str] = None
        # 切换活动视图时，新页面渲染完成前先把实时画布收起来：它还画着上一个页面。
        self._pending = False
        self._pending_timer = QTimer(self)
        self._pending_timer.setSingleShot(True)
        self._pending_timer.timeout.connect(self.end_pending)
        self._pending_fallback_enabled = True
        self._filter_app: Optional[QApplication] = None
        self._apply_style()
        self._install_app_filter()

    # ---------------------------------------------------------------- 事件过滤器
    def _install_filter(self, widget: QWidget):
        """给子控件装上本网格的事件过滤器：拖放事件由网格统一处理。"""
        widget.installEventFilter(self)
        if not any(existing is widget for existing in self._filter_targets):
            self._filter_targets.append(widget)

    def _install_app_filter(self):
        """装应用级事件过滤器：点视图画面区的任何位置都能聚焦那个视图。

        渲染面里的子控件（切片定位器、空白控制页、坐标提示）与原生 VTK 窗口
        都会吞掉按下事件，光靠 ViewCellBody 的点击激活不够。
        """
        app = QApplication.instance()
        if app is None:
            return
        app.installEventFilter(self)
        self._filter_app = app
        self.destroyed.connect(self._on_destroyed)

    def _remove_app_filter(self):
        app = getattr(self, "_filter_app", None)
        if app is None:
            return
        self._filter_app = None
        try:
            app.removeEventFilter(self)
        except RuntimeError:
            pass

    def _on_destroyed(self, *args):
        self._remove_app_filter()

    def closeEvent(self, event):
        self._remove_app_filter()
        super().closeEvent(event)

    # ---------------------------------------------------------------- 外观
    def _apply_style(self):
        theme.set_stylesheet_if_changed(
            self,
            """
            QWidget#view_grid {
                background-color: %(BG0)s;
            }
            QFrame#view_cell_body {
                background: transparent;
                border: none;
            }
            QWidget#view_cell_header {
                background-color: %(BG2)s;
                border: 1px solid %(BORD)s;
                border-radius: 6px;
            }
            QWidget#view_cell_header[active="true"] {
                border: 1px solid %(ACC)s;
            }
            QToolButton#view_cell_close {
                background-color: transparent;
                color: %(T2)s;
                border: none;
                border-radius: 6px;
                font-weight: 500;
            }
            QToolButton#view_cell_close:hover {
                background-color: %(DANGER_SOFT)s;
                color: %(DANGER)s;
            }
            QLabel#view_cell_snapshot {
                background-color: transparent;
                color: %(T3)s;
                font-size: 11px;
            }
            """
            % {
                "BG0": theme._qss_color("BG_0"),
                "BG2": theme._qss_color("BG_2"),
                "BORD": theme._qss_color("BORDER_HEX"),
                "T2": theme._qss_color("TEXT_2"),
                "T3": theme._qss_color("TEXT_3"),
                "ACC": theme._qss_color("ACCENT"),
                "DANGER": theme.DANGER,
                "DANGER_SOFT": theme.DANGER_SOFT,
            },
        )

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._order:
            return
        painter = QPainter(self)
        painter.setPen(QColor(theme.TEXT_3))
        from bandscope.ui.i18n import display_text
        painter.drawText(self.rect(), Qt.AlignCenter, display_text(EMPTY_HINT))
        painter.end()

    # ---------------------------------------------------------------- 渲染面
    def _watch_surface_pages(self, widget):
        """渲染面换页（二维 / 三维 / 空白）时重新布局。

        当前页是不是原生画布决定内缩与描边浮窗：三维画布要浮窗盖住四角，
        二维画布与空白页自己裁圆角。
        """
        signal = getattr(widget, "currentChanged", None)
        connect = getattr(signal, "connect", None)
        if callable(connect):
            try:
                connect(self._on_surface_page_changed, Qt.UniqueConnection)
            except (TypeError, RuntimeError):
                pass

    def _on_surface_page_changed(self, *_args):
        self._relayout()

    def _forget_surface(self, view_id):
        """只解除网格侧引用。实际渲染面由画布服务释放。"""
        widget = self._surfaces.pop(view_id, None)
        if widget is None or widget is self._stage or widget in self._surfaces.values():
            return
        frame = self._frames.pop(id(widget), None)
        if _is_alive(frame):
            frame.hide()
            frame.deleteLater()
        if _is_alive(widget):
            widget.hide()
            signal = getattr(widget, "currentChanged", None)
            if signal is not None:
                try:
                    signal.disconnect(self._on_surface_page_changed)
                except (AttributeError, TypeError, RuntimeError):
                    pass

    def attach_stage(self, widget: Optional[QWidget]):
        """把唯一的实时渲染面收成自己的子控件；之后只在视图之间移动几何。"""
        if widget is None:
            return
        self._stage = widget
        widget.setParent(self)
        self._install_filter(widget)
        self._watch_surface_pages(widget)
        widget.hide()
        self._relayout()

    @property
    def stage(self) -> Optional[QWidget]:
        return self._stage

    def attach_surface(self, view_id, widget: Optional[QWidget]):
        """把视图自己的实时渲染面放进它的格子；没有渲染面时退回快照显示。

        渲染面始终是网格的子控件、只改几何：换父控件会让 VTK 的原生窗口重建，
        在 Windows 上会报 ``wglMakeCurrent`` / 像素格式错误。
        """
        view_id = str(view_id)
        previous = self._surfaces.get(view_id)
        if previous is widget and (widget is None or (_is_alive(widget) and widget.parentWidget() is self)):
            # 工作区同步会逐个重交已有渲染面；无需为每个不变的格子再布局整个网格。
            return
        if previous is not None:
            self._forget_surface(view_id)
        if not _is_alive(widget):
            self._relayout()
            return
        if widget.parentWidget() is not self:
            widget.setParent(self)
        self._watch_surface_pages(widget)
        # 一套渲染面只归一个视图：换主后旧视图的键不能再留着。视图全关掉再打开时
        # 网格没被通知停靠，旧键还指着这套渲染面；按键隐藏时会把活动视图的渲染面
        # 一并藏掉。停靠列表同理：已经重新挂出来的渲染面不再算停靠。
        for other_id, other in list(self._surfaces.items()):
            if other is widget and other_id != view_id:
                self._surfaces.pop(other_id, None)
        if any(parked is widget for parked in self._parked):
            self._parked = [parked for parked in self._parked if parked is not widget]
        self._surfaces[view_id] = widget
        self._relayout()

    def park_surface(self, view_id):
        """视图关了：把它的渲染面留在网格里停靠（隐藏、不销毁、不换父控件）。"""
        widget = self._surfaces.pop(str(view_id), None)
        if not _is_alive(widget):
            return
        widget.hide()
        widget.setGeometry(QRect(0, 0, 1, 1))
        self._parked.append(widget)
        self._sync_frames()

    def take_parked_surface(self) -> Optional[QWidget]:
        """取一个停靠着的渲染面给新视图复用。"""
        while self._parked:
            widget = self._parked.pop()
            if _is_alive(widget):
                return widget
        return None

    def has_surfaces(self) -> bool:
        """是否所有视图都有自己的实时渲染面（第二期）。"""
        return bool(self._order) and all(
            view_id in self._surfaces for view_id in self._order
        )

    # ---------------------------------------------------------------- 数据
    def set_views(self, entries: Sequence[ViewGridEntry], active_view_id=None):
        previous_active = self._active_id
        self._entries = {str(entry.view_id): entry for entry in entries}
        self._order = [str(entry.view_id) for entry in entries]
        self._active_id = str(active_view_id) if active_view_id else None
        if self._active_id not in self._entries:
            self._active_id = None
        if self.is_zoomed() and previous_active != self._active_id:
            self._zoom_target = self._active_id
        self._rebuild_cells()
        self._relayout(reveal=previous_active != self._active_id or self._active_id in self._cell_rects)
        self._pending_on_change(previous_active)

    def set_snapshot(self, view_id, pixmap):
        view_id = str(view_id)
        if view_id not in self._entries:
            return
        self._pixmaps[view_id] = pixmap if isinstance(pixmap, QPixmap) else None
        self._apply_snapshot_label(view_id)

    def set_active_view(self, view_id):
        previous_active = self._active_id
        self._active_id = str(view_id) if view_id else None
        if self._active_id not in self._entries:
            self._active_id = None
        if self.is_zoomed():
            self._zoom_target = self._active_id
        for candidate, header in self._headers.items():
            header.set_active(candidate == self._active_id)
        for candidate, body in self._bodies.items():
            body.set_focused(candidate == self._active_id)
        self._relayout(reveal=True)
        self._pending_on_change(previous_active)

    def view_ids(self) -> List[str]:
        return list(self._order)

    # ---------------------------------------------------------------- 放大
    def can_zoom(self) -> bool:
        """至少两个视图才有「放大 / 恢复」可切。"""
        return len(self._order) >= 2 and self._active_id is not None

    def is_zoomed(self) -> bool:
        return self._zoom_target is not None

    def set_zoomed(self, zoomed: bool, *, view_id=None) -> bool:
        """放大模式开关：只改显示，视图记录、顺序与渲染面的父子关系都不动。

        未指定目标时放大当前活动视图；切换活动视图后放大画面跟着换。
        视图不足两个时不能放大；返回是否真的处于放大状态。
        """
        target = self._active_id if view_id is None else str(view_id)
        if not zoomed or len(self._order) < 2 or target not in self._entries:
            target = None
        if target != self._zoom_target:
            self._zoom_target = target
            self._relayout(reveal=True)
        return self.is_zoomed()

    def visible_view_ids(self) -> List[str]:
        """当前有画面区的视图。放大、滚动不会改变工作区中的完整顺序。"""
        return list(self._cell_rects)

    @property
    def active_view_id(self) -> Optional[str]:
        return self._active_id

    def cell_rect(self, view_id) -> QRect:
        return QRect(self._cell_rects.get(str(view_id), QRect()))

    def body_rect(self, view_id) -> QRect:
        return QRect(self._body_rects.get(str(view_id), QRect()))

    def view_body_rect(self, view_id) -> Optional[QRect]:
        """单元格画面区的只读几何（网格坐标）；视图不在网格里时返回 None。

        双视图迁移用它算 V1→V2 的 2D 屏幕方向向量：两个矩形的中心差就是粒子在
        屏幕上要飞的方向，再投影到各自相机基底。
        """
        rect = self._body_rects.get(str(view_id))
        if rect is None or rect.isEmpty():
            return None
        return QRect(rect)

    def placeholder_rects(self) -> List[QRect]:
        """空缺视图位（还没放视图的格子）的虚线框矩形，网格坐标：与视图画面区同大。"""
        return [QRect(rect) for rect in self._placeholder_rects]

    def placeholder_count(self) -> int:
        """空缺视图位的数量。"""
        return len(self._placeholder_rects)

    def view_at(self, pos) -> Optional[str]:
        point = QPoint(pos)
        for view_id in self._order:
            if self._cell_rects.get(view_id, QRect()).contains(point):
                return view_id
        return None

    # ---------------------------------------------------------------- 单元格
    def _rebuild_cells(self):
        wanted = set(self._order)
        for view_id in list(self._headers):
            if view_id not in wanted:
                self._dispose_cell(view_id)
        for view_id in self._order:
            entry = self._entries[view_id]
            header = self._headers.get(view_id)
            if header is None:
                header = ViewCellHeader(view_id, entry, self)
                header.clicked.connect(self.view_clicked)
                header.close_requested.connect(self.view_close_requested)
                self._install_filter(header)
                self._headers[view_id] = header
                body = ViewCellBody(view_id, self)
                body.clicked.connect(self.view_clicked)
                self._install_filter(body)
                self._bodies[view_id] = body
                snapshot = _RoundedSnapshotLabel(body)
                snapshot.setObjectName("view_cell_snapshot")
                snapshot.setAlignment(Qt.AlignCenter)
                snapshot.setAttribute(Qt.WA_TransparentForMouseEvents, True)
                self._snapshots[view_id] = snapshot
            else:
                header.set_entry(entry)
            header.set_active(view_id == self._active_id)
            self._bodies[view_id].set_focused(view_id == self._active_id)

    def _dispose_cell(self, view_id):
        self._forget_surface(view_id)
        for store in (self._headers, self._bodies, self._snapshots):
            widget = store.pop(view_id, None)
            if widget is not None:
                widget.hide()
                self._filter_targets = [
                    existing for existing in self._filter_targets if existing is not widget
                ]
                widget.setParent(None)
                widget.deleteLater()
        self._pixmaps.pop(view_id, None)
        self._cell_rects.pop(view_id, None)
        self._body_rects.pop(view_id, None)

    def _apply_snapshot_label(self, view_id, show=None):
        label = self._snapshots.get(view_id)
        if label is None:
            return
        active = view_id == self._active_id
        if show is None:
            # 挂起期间实时画布是收起的：活动格也要显示自己的快照，不能空着。
            show = self._pending or not active
        label.setVisible(bool(show))
        pixmap = self._pixmaps.get(view_id)
        if pixmap is None or pixmap.isNull():
            label.clear()
            label.setText(NO_PREVIEW)
            return
        label.setText("")
        size = label.size()
        if size.width() <= 0 or size.height() <= 0:
            label.setPixmap(pixmap)
            return
        label.setPixmap(
            pixmap.scaled(size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        )

    # ---------------------------------------------------------------- 空缺位
    def _sync_placeholders(self, rects: List[QRect]):
        """按空缺位数量维护占位框控件。"""
        while len(self._placeholders) > len(rects):
            placeholder = self._placeholders.pop()
            placeholder.hide()
            self._filter_targets = [
                existing for existing in self._filter_targets if existing is not placeholder
            ]
            placeholder.setParent(None)
            placeholder.deleteLater()
        while len(self._placeholders) < len(rects):
            placeholder = ViewPlaceholder(self)
            placeholder.setAcceptDrops(True)
            self._install_filter(placeholder)
            self._placeholders.append(placeholder)
        self._placeholder_rects = [QRect(rect) for rect in rects]
        for placeholder, rect in zip(self._placeholders, self._placeholder_rects):
            placeholder.setGeometry(rect)
            placeholder.show()

    def _clear_placeholders(self):
        self._sync_placeholders([])

    def _update_placeholder_highlight(self, position: Optional[QPoint]):
        """页面拖过空缺位时高亮它。"""
        point = QPoint(position) if position is not None else QPoint()
        for placeholder, rect in zip(self._placeholders, self._placeholder_rects):
            placeholder.set_highlighted(rect.contains(point))

    def _clear_placeholder_highlight(self):
        for placeholder in self._placeholders:
            placeholder.set_highlighted(False)

    # ---------------------------------------------------------------- 布局
    @staticmethod
    def _surface_rect(body: QRect, inset: int = FOCUS_RING_WIDTH) -> QRect:
        """渲染面相对单元格内缩一圈：把单元格上的聚焦描边露出来。"""
        if body.width() <= 2 * inset or body.height() <= 2 * inset:
            return QRect(body)
        return body.adjusted(inset, inset, -inset, -inset)

    def _frame_for(self, surface) -> ViewFrameOverlay:
        """原生渲染面的描边浮窗：每个渲染面一份，挂在渲染面上跟着它走。"""
        key = id(surface)
        frame = self._frames.get(key)
        if frame is None:
            frame = ViewFrameOverlay(
                surface,
                inset=NATIVE_SURFACE_INSET,
                ring_width=FOCUS_RING_WIDTH,
                radius=FOCUS_RING_RADIUS,
            )
            # 同一渲染面可能在旧描边的延迟删除事件到达前已经重新挂载。
            previous = ref(frame)

            def release_frame(*_args):
                if self._frames.get(key) is previous():
                    self._frames.pop(key, None)

            frame.destroyed.connect(release_frame)
            self._frames[key] = frame
        return frame

    def _sync_frames(self):
        """原生渲染面的描边浮窗：按当前布局摆位、聚焦与显隐。

        光栅渲染面（二维画布、空白页）不需要浮窗——它们的四角由各自的绘制
        裁成圆角；只有原生窗口裁不出圆角，才要把描边画在它上面。
        """
        stage_live = (
            not self.has_surfaces()
            and self._stage is not None
            and self._surfaces.get(self._active_id) is None
        )
        placed = {}
        if stage_live:
            placed[id(self._stage)] = (self._stage, True)
        for view_id in self.visible_view_ids():
            surface = self._surfaces.get(view_id)
            if surface is None or (stage_live and view_id == self._active_id):
                continue
            if not _is_alive(surface):
                self._surfaces.pop(view_id, None)
                continue
            placed[id(surface)] = (surface, view_id == self._active_id)
        native = {
            key
            for key, (surface, _focused) in placed.items()
            if _has_native_window(surface)
        }
        for key, frame in list(self._frames.items()):
            if key not in native:
                frame.hide()
        for key in native:
            surface, focused = placed[key]
            frame = self._frame_for(surface)
            frame.set_focused(focused)
            frame.sync()

    def _hide_cells_outside(self, visible):
        """把不在 ``visible`` 里的视图收起来：标题条、单元格、预览与渲染面。

        放大模式只隐藏、不销毁、不换父控件：渲染面换父控件会让 VTK 的原生窗口重建。
        """
        for store in (self._headers, self._bodies, self._snapshots):
            for view_id, widget in store.items():
                if view_id not in visible:
                    widget.hide()
        # 渲染面按「有没有被可见视图引用」判断，不只看键：旧键万一还指着活动视图那一套，
        # 按键隐藏会把正在显示的画布一起藏掉。
        shown = {
            id(self._surfaces[view_id])
            for view_id in visible
            if view_id in self._surfaces and _is_alive(self._surfaces[view_id])
        }
        for view_id, surface in list(self._surfaces.items()):
            if not _is_alive(surface):
                self._surfaces.pop(view_id, None)
                continue
            if view_id not in visible and id(surface) not in shown:
                try:
                    surface.hide()
                except RuntimeError:
                    self._surfaces.pop(view_id, None)

    def _scroll_rows(self, _row):
        self._relayout()
        self.geometry_changed.emit()

    def _layout_window(self, area, ids, *, reveal):
        """有限屏幕放不下操作区时整行滚动，不裁断标题、改动焦点或换原生控件的父级。"""
        rows, cols = grid_shape(len(ids))
        scroll = self._row_scroll
        if rows <= 2:
            scroll.hide()
            return rows, cols, ids
        # 窄窗口减少列数，矮窗口优先利用空余的宽度，仍放不下才显示滚动条。
        capacity = max(1, (area.height() + CELL_GAP) // (COMPACT_CELL_HEIGHT + CELL_GAP))
        max_cols = max(1, (area.width() + CELL_GAP) // (COMPACT_CELL_WIDTH + CELL_GAP))
        needed = (len(ids) - 1) // capacity + 1
        cols = min(max_cols, max(cols, needed))
        rows = (len(ids) - 1) // cols + 1
        if rows <= capacity:
            scroll.hide()
            return rows, cols, ids

        extent = scroll.sizeHint().width()
        scroll.setGeometry(area.right() - extent + 1, area.top(), extent, area.height())
        area.setRight(scroll.x() - CELL_GAP - 1)
        cols = min(cols, max(1, (area.width() + CELL_GAP) // (COMPACT_CELL_WIDTH + CELL_GAP)))
        rows = (len(ids) - 1) // cols + 1
        blocker = QSignalBlocker(scroll)
        scroll.setRange(0, rows - capacity)
        scroll.setPageStep(capacity)
        if reveal and self._active_id in ids:
            row = ids.index(self._active_id) // cols
            scroll.setValue(max(row - capacity + 1, min(row, scroll.value())))
        del blocker
        scroll.show()
        first = scroll.value() * cols
        return capacity, cols, ids[first:first + capacity * cols]

    def _relayout(self, *, reveal=False):
        if len(self._order) < 2 or self._zoom_target not in self._entries:
            self._zoom_target = None
        ids = [self._zoom_target] if self.is_zoomed() else self._order
        self._cell_rects = {}
        self._body_rects = {}
        if not ids:
            self._pending = False
            self._pending_timer.stop()
            self._row_scroll.hide()
            self._clear_placeholders()
            if self._stage is not None:
                self._stage.hide()
            self._hide_cells_outside(set())
            self.update()
            return

        area = self.contentsRect().adjusted(CELL_GAP, CELL_GAP, -CELL_GAP, -CELL_GAP)
        if area.width() <= 0 or area.height() <= 0:
            area = QRect(0, 0, max(1, self.width()), max(1, self.height()))
        rows, cols, visible = self._layout_window(area, ids, reveal=reveal)
        cell_width = max(1, (area.width() - CELL_GAP * (cols - 1)) // cols)
        cell_height = max(1, (area.height() - CELL_GAP * (rows - 1)) // rows)

        for index, view_id in enumerate(visible):
            row, column = divmod(index, cols)
            left = area.left() + column * (cell_width + CELL_GAP)
            top = area.top() + row * (cell_height + CELL_GAP)
            cell = QRect(left, top, cell_width, cell_height)
            body = cell_body_rect(cell)
            self._cell_rects[view_id] = cell
            self._body_rects[view_id] = body

            header = self._headers.get(view_id)
            if header is not None:
                header.setGeometry(QRect(cell.left(), cell.top(), cell.width(), HEADER_HEIGHT))
                # 放大时收起的标题条 / 单元格在恢复多视图时要重新显示。
                header.show()
            cell_body = self._bodies.get(view_id)
            if cell_body is not None:
                cell_body.setGeometry(body)
                cell_body.show()
            snapshot = self._snapshots.get(view_id)
            if snapshot is not None:
                snapshot.setGeometry(QRect(0, 0, body.width(), body.height()))
            surface = self._surfaces.get(view_id)
            if surface is not None:
                if not _is_alive(surface):
                    self._surfaces.pop(view_id, None)
                else:
                    try:
                        if surface.parentWidget() is not self:
                            surface.setParent(self)
                        # 先显示再算内缩：原生窗口的判定看的是「有没有被显式隐藏」。
                        surface.show()
                        surface.setGeometry(self._surface_rect(body, surface_inset(surface)))
                    except RuntimeError:
                        self._surfaces.pop(view_id, None)

        # 空缺位：网格里还有没放视图的格子，给它们摆虚线占位框。
        # 占位框只占画面区（整格去掉标题条）：虚线外轮廓与视图的聚焦描边等大。
        placeholder_rects: List[QRect] = []
        for index in range(len(visible), rows * cols):
            row, column = divmod(index, cols)
            left = area.left() + column * (cell_width + CELL_GAP)
            top = area.top() + row * (cell_height + CELL_GAP)
            placeholder_rects.append(
                cell_body_rect(QRect(left, top, cell_width, cell_height))
            )
        self._sync_placeholders(placeholder_rects)
        self._hide_cells_outside(set(visible))

        if self.has_surfaces():
            # 第二期：每个视图自己就是实时画面，没有需要收起 / 遮住的东西。
            if self._stage is not None:
                self._stage.hide()
            for view_id in visible:
                self._apply_snapshot_label(view_id, show=False)
        elif self._pending:
            # 实时画布还画着上一个页面：先收起来，各格都显示自己的快照。
            if self._stage is not None:
                self._stage.hide()
            for view_id in visible:
                self._apply_snapshot_label(view_id, show=True)
        else:
            if self._stage is not None:
                active_body = self._body_rects.get(self._active_id)
                if active_body is None or active_body.isEmpty() or self._active_id in self._surfaces:
                    self._stage.hide()
                else:
                    self._stage.show()
                    self._stage.setGeometry(
                        self._surface_rect(active_body, surface_inset(self._stage))
                    )
                    self._stage.raise_()
            for view_id in visible:
                self._apply_snapshot_label(view_id)
        for view_id in visible:
            surface = self._surfaces.get(view_id)
            if surface is None:
                continue
            if not _is_alive(surface):
                self._surfaces.pop(view_id, None)
                continue
            try:
                surface.raise_()
            except RuntimeError:
                self._surfaces.pop(view_id, None)
        for view_id in visible:
            header = self._headers.get(view_id)
            if header is not None:
                header.raise_()
        self._sync_frames()
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._relayout(reveal=self._active_id in self._cell_rects)
        # 画面区几何变了：正在按旧几何播放的双视图迁移必须成对收尾（宿主监听）。
        self.geometry_changed.emit()

    # ---------------------------------------------------------------- 过渡
    def apply_theme(self):
        """主题切换：重铺样式与标题条图标。"""
        self._apply_style()
        for header in self._headers.values():
            header.apply_theme()
        for placeholder in self._placeholders:
            placeholder.apply_theme()
        for body in self._bodies.values():
            body.update()
        for frame in self._frames.values():
            frame.apply_theme()
        self.update()

    def _pending_on_change(self, previous_active):
        if self.has_surfaces():
            return
        """活动视图换了：新页面渲染完成前先收起实时画布，各格都显示自己的快照。

        唯一的实时画布换格时是瞬移的，而且在新页面渲染完成之前它还画着上一个页面的
        画面——这就是「先跳到上一个视图再跳回来」。三维画布是原生窗口，盖在上面的
        普通控件挡不住它，所以直接把画布收起来，等宿主渲染完再放回新格。
        """
        if previous_active is None or previous_active == self._active_id:
            return
        self._pending = True
        self._relayout()
        if self._pending_fallback_enabled:
            self._pending_timer.start(PENDING_FALLBACK_MS)

    def set_pending_fallback_enabled(self, enabled: bool):
        """宿主接管放行时关掉兜底：渲染没完成前不能把实时画布放回新格。"""
        self._pending_fallback_enabled = bool(enabled)
        if not self._pending_fallback_enabled:
            self._pending_timer.stop()

    def is_pending(self) -> bool:
        """当前是否处于「新页面尚未渲染完成、实时画布暂收」状态。"""
        return bool(self._pending)

    def end_pending(self):
        """宿主确认新页面已经渲染完成：把实时画布放回活动格。"""
        if not self._pending:
            return
        self._pending = False
        self._pending_timer.stop()
        self._relayout()

    # ---------------------------------------------------------------- 指针拦截
    #: 应用级拦截的指针事件：按下、双击、滚轮。
    _POINTER_EVENTS = (
        QEvent.MouseButtonPress,
        QEvent.MouseButtonDblClick,
        QEvent.Wheel,
    )

    def _pointer_candidates(self, watched, event) -> List[QPoint]:
        """事件落点映射到网格坐标的候选值。

        网格内部的控件用相对映射：它就是网格坐标，不受全局坐标是否可信的影响。
        其余情况用全局坐标：原生窗口的控件不在网格的坐标系里，
        但落点仍然是屏幕上的同一个位置。
        """
        candidates: List[QPoint] = []
        if watched is self:
            try:
                candidates.append(QPoint(event.pos()))
            except (AttributeError, TypeError):
                pass
        elif isinstance(watched, QWidget) and self.isAncestorOf(watched):
            try:
                candidates.append(watched.mapTo(self, event.pos()))
            except (AttributeError, TypeError, RuntimeError):
                pass
        else:
            getter = getattr(event, "globalPos", None)
            if getter is None:
                getter = getattr(event, "globalPosition", None)
            if getter is not None:
                try:
                    global_pos = getter()
                except (TypeError, RuntimeError):
                    global_pos = None
                if global_pos is not None:
                    if hasattr(global_pos, "toPoint"):
                        global_pos = global_pos.toPoint()
                    try:
                        candidates.append(self.mapFromGlobal(global_pos))
                    except (TypeError, RuntimeError):
                        pass
        return candidates

    def _inactive_view_at(self, point) -> Optional[str]:
        """点到的非活动视图：落在它的画面区里才算，标题条不算。"""
        for view_id in self._order:
            if view_id == self._active_id:
                continue
            rect = self._body_rects.get(view_id)
            if rect is not None and rect.contains(point):
                return view_id
        return None

    def _intercept_pointer(self, watched, event) -> bool:
        """点在非活动视图的画面区：聚焦那个视图，并吞掉这次事件。

        吞掉是为了不让 VTK / Matplotlib 收到半截拖拽：
        按下被渲染面里的子控件或原生窗口吃掉、又没走到释放，
        画布会停在拖动状态。
        """
        if not self.isVisible():
            return False
        if not self._is_view_event(watched):
            # 浮窗、对话框、菜单与主窗口里浮在网格上方的控件：按下不属于任何视图。
            return False
        for point in self._pointer_candidates(watched, event):
            if self._covered_by_other_window(point):
                # 落点上压着别的顶层窗口：这下点击是给它的。
                return False
            view_id = self._inactive_view_at(point)
            if view_id is None:
                continue
            action = self._resolve_inactive_press(view_id, point, event)
            self.view_clicked.emit(view_id)
            self._run_inactive_press_action(action)
            return True
        return False

    def set_inactive_press_handler(self, handler):
        """注册未聚焦视图按下时的补充处理：``handler(view_id, point, event)``。

        点在未聚焦视图的画面区本来会被整个吞掉（只聚焦）。宿主可以借此让某个控件
        的这一次点击照常生效——例如缩略图的收起 / 展开按钮。处理在聚焦**之前**调用
        （判断要用聚焦前的状态：聚焦会重绘、隐藏那个控件），要补做就返回一个无参
        回调，网格在 ``view_clicked`` 之后调用它；返回 None 表示照常只聚焦。
        ``point`` 是网格坐标；处理与回调里的异常都不影响聚焦。
        """

        self._inactive_press_handler = handler

    def _resolve_inactive_press(self, view_id, point, event):
        handler = self._inactive_press_handler
        if handler is None:
            return None
        try:
            return handler(view_id, QPoint(point), event)
        except Exception as exc:
            # 应用级过滤器里不能抛：PyQt5 会把未捕获的异常转成 qFatal 中止进程。
            print(f"Inactive press handler failed: {type(exc).__name__}: {exc}")
            return None

    @staticmethod
    def _run_inactive_press_action(action):
        if action is None:
            return
        try:
            action()
        except Exception as exc:
            print(f"Inactive press action failed: {type(exc).__name__}: {exc}")

    def _is_view_event(self, watched) -> bool:
        """按下是否落在网格自己的画面区里。

        只有网格自己和它的子控件（单元格、渲染面、渲染面里的控件与原生窗口）由网格
        裁决。别的顶层窗口（工具浮窗、对话框、菜单、提示）与主窗口里浮在网格上方的
        控件（提示条等）都不属于任何视图：它们的按下要照常送达，不能因为落点正好压在
        某个视图上就被网格吞掉。按「是不是网格自己的控件」判断，而不是按窗口类型枚举。
        """
        if watched is self:
            return True
        if not isinstance(watched, QWidget):
            # 原生窗口的 QWindow 接收者没有控件链可查：只有主窗口自身窗口树里的原生
            # 窗口属于视图；独立顶层的工具浮窗 / 菜单不是（见 _owns_native_window）。
            return self._owns_native_window(watched)
        return self.isAncestorOf(watched)

    def _owns_native_window(self, window) -> bool:
        """原生 QWindow 是否属于网格所在的主窗口树。

        沿 QWindow 的父链往上找：窗口句柄最终挂到主窗口句柄上；顶层控件自己的句柄
        直接以那个控件为父——只有主窗口本身或网格自己的子控件才算视图。独立顶层浮窗
        （Qt.Tool / Qt.Popup）的句柄以浮窗自己为父，不属于任何视图，按下要照常送达。
        """
        main = self.window()
        main_handle = main.windowHandle() if main is not None else None
        seen = set()
        current = window
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if main_handle is not None and current is main_handle:
                return True
            parent = current.parent()
            if isinstance(parent, QWidget):
                return parent is main or self.isAncestorOf(parent)
            current = parent if isinstance(parent, QWindow) else None
        return False

    def _covered_by_other_window(self, point) -> bool:
        """落点上此刻是否压着别的顶层窗口（浮窗、对话框、菜单）。

        顶层命中测试交给平台（Windows 上是 WindowFromPoint）：被禁用的浮窗不接收点击，
        按下会穿到下面的窗口——那时网格不能把它当成点了视图。输入穿透的浮层
        （描边浮窗）与鼠标穿透的控件不算遮挡。
        """
        try:
            window = self._top_level_at(self.mapToGlobal(QPoint(point)))
        except (TypeError, RuntimeError):
            return False
        if window is None or window is self.window():
            return False
        if window.testAttribute(Qt.WA_TransparentForMouseEvents):
            return False
        if window.windowFlags() & Qt.WindowTransparentForInput:
            return False
        return True

    @staticmethod
    def _top_level_at(global_pos):
        """落点上的顶层窗口；测试可换成固定答案（离屏平台不做层级命中）。"""
        return QApplication.topLevelAt(global_pos)
    # ---------------------------------------------------------------- 拖放
    def eventFilter(self, watched, event):
        try:
            return self._event_filter(watched, event)
        except RuntimeError:
            # 应用级过滤器：事件投递期间本网格可能已被销毁，Qt 不会把它从正在遍历的
            # 过滤器列表里摘掉。虚函数里未捕获的异常会被 PyQt5 转成 qFatal 中止进程。
            return False

    def _event_filter(self, watched, event):
        event_type = event.type()
        if event_type in self._POINTER_EVENTS and self._intercept_pointer(watched, event):
            # 点在非活动视图的画面区：聚焦那个视图，并吞掉这次按下。
            return True
        if (
            watched is not self
            and event_type in (
                QEvent.DragEnter,
                QEvent.DragMove,
                QEvent.Drop,
            )
            and any(existing is watched for existing in self._filter_targets)
        ):
            try:
                if self.isAncestorOf(watched):
                    position = watched.mapTo(self, event.pos())
                else:
                    # mapTo(非祖先) 在本机 Qt 上直接访问违例：改用全局坐标往返。
                    position = self.mapFromGlobal(watched.mapToGlobal(event.pos()))
            except (AttributeError, TypeError, RuntimeError):
                position = QPoint(0, 0)
            if event_type == QEvent.DragEnter:
                self._handle_drag_enter(event, position)
            elif event_type == QEvent.DragMove:
                self._handle_drag_move(event, position)
            else:
                self._handle_drop(event, position)
            return True
        return super().eventFilter(watched, event)

    def dragEnterEvent(self, event):
        self._handle_drag_enter(event, event.pos())

    def dragLeaveEvent(self, event):
        self._clear_placeholder_highlight()
        super().dragLeaveEvent(event)

    def dragMoveEvent(self, event):
        self._handle_drag_move(event, event.pos())

    def dropEvent(self, event):
        self._handle_drop(event, event.pos())

    @staticmethod
    def _payload(mime, mime_type) -> str:
        if mime is None or not mime.hasFormat(mime_type):
            return ""
        try:
            return bytes(mime.data(mime_type)).decode("utf-8").strip()
        except (UnicodeDecodeError, AttributeError, TypeError):
            return ""

    def _handle_drag_enter(self, event, position):
        mime = event.mimeData()
        if self._payload(mime, PAGE_MIME):
            event.setDropAction(Qt.CopyAction)
            event.accept()
            self._update_placeholder_highlight(position)
            return
        if self._payload(mime, VIEW_MIME):
            event.setDropAction(Qt.MoveAction)
            event.accept()
            return
        event.ignore()

    def _handle_drag_move(self, event, position):
        mime = event.mimeData()
        if self._payload(mime, PAGE_MIME):
            event.setDropAction(Qt.CopyAction)
            event.accept()
            self._update_placeholder_highlight(position)
            return
        if self._payload(mime, VIEW_MIME):
            if self.view_at(position) is None:
                event.ignore()
                return
            event.setDropAction(Qt.MoveAction)
            event.accept()
            return
        event.ignore()

    def _handle_drop(self, event, position):
        mime = event.mimeData()
        page_id = self._payload(mime, PAGE_MIME)
        if page_id:
            event.setDropAction(Qt.CopyAction)
            event.accept()
            self._clear_placeholder_highlight()
            self.page_drop_requested.emit(page_id)
            return
        view_id = self._payload(mime, VIEW_MIME)
        if view_id:
            target = self.view_at(position)
            if target is None or target == view_id:
                event.ignore()
                return
            event.setDropAction(Qt.MoveAction)
            event.accept()
            self.view_swap_requested.emit(view_id, target)
            return
        event.ignore()
