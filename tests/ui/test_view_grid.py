# -*- coding: utf-8 -*-
"""视图网格：布局策略、拖入 / 交换、点选激活、标题条关闭、空态与渲染面几何。

纯 Qt 控件测试，不需要 OpenGL：渲染面用一个普通 ``QWidget`` 顶替。
"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QEvent, QMimeData, QPoint, QPointF, QRect, QSize, Qt
from PyQt5.QtGui import (
    QColor,
    QDragMoveEvent,
    QDropEvent,
    QImage,
    QMouseEvent,
    QPaintEvent,
    QPixmap,
    QWheelEvent,
)
from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.ui import theme, view_grid
from bandscope.ui.view_grid import (
    EMPTY_HINT,
    MAX_VIEWS,
    PAGE_MIME,
    VIEW_MIME,
    ViewGrid,
    ViewGridEntry,
    grid_shape,
)


def entries(count):
    return [
        ViewGridEntry(view_id=f"v{index}", title=f"视图 {index}", page_kind="axis_integral")
        for index in range(1, count + 1)
    ]


class GridShapeTests(unittest.TestCase):
    def test_shape_follows_two_rows_and_growing_columns(self):
        self.assertEqual(grid_shape(0), (0, 0))
        self.assertEqual(grid_shape(1), (1, 1))
        self.assertEqual(grid_shape(2), (1, 2))
        self.assertEqual(grid_shape(3), (2, 2))
        self.assertEqual(grid_shape(4), (2, 2))
        self.assertEqual(grid_shape(5), (2, 3))
        self.assertEqual(grid_shape(6), (2, 3))

    def test_more_than_the_limit_is_rejected(self):
        self.assertEqual(MAX_VIEWS, 6)
        with self.assertRaises(ValueError):
            grid_shape(MAX_VIEWS + 1)


class _GridFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.apply_siui_palette()

    def setUp(self):
        self.grid = ViewGrid()
        self.grid.resize(900, 600)
        self.grid.show()
        self.stage = QWidget()
        self.grid.attach_stage(self.stage)
        self.clicked = []
        self.closed = []
        self.dropped = []
        self.swapped = []
        self.grid.view_clicked.connect(self.clicked.append)
        self.grid.view_close_requested.connect(self.closed.append)
        self.grid.page_drop_requested.connect(self.dropped.append)
        self.grid.view_swap_requested.connect(
            lambda source, target: self.swapped.append((source, target))
        )

    def tearDown(self):
        self.grid.hide()
        self.grid.deleteLater()

    def center_of(self, view_id):
        return self.grid.body_rect(view_id).center()

    def drop(self, mime_type, payload, position):
        mime = QMimeData()
        mime.setData(mime_type, str(payload).encode("utf-8"))
        event = QDropEvent(
            QPoint(position),
            Qt.CopyAction | Qt.MoveAction,
            mime,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        self.grid.dropEvent(event)
        return event

    def press(self, widget, position=None):
        point = QPoint(position if position is not None else widget.rect().center())
        widget.mousePressEvent(
            QMouseEvent(
                QMouseEvent.MouseButtonPress,
                point,
                Qt.LeftButton,
                Qt.LeftButton,
                Qt.NoModifier,
            )
        )


class ViewGridLayoutTests(_GridFixture):
    def test_row_major_fill_for_five_views(self):
        self.grid.set_views(entries(5), "v1")
        first_row = {self.grid.cell_rect(f"v{index}").top() for index in (1, 2, 3)}
        second_row = {self.grid.cell_rect(f"v{index}").top() for index in (4, 5)}
        self.assertEqual(len(first_row), 1)
        self.assertEqual(len(second_row), 1)
        self.assertLess(next(iter(first_row)), next(iter(second_row)))
        self.assertLess(self.grid.cell_rect("v1").left(), self.grid.cell_rect("v2").left())
        self.assertLess(self.grid.cell_rect("v2").left(), self.grid.cell_rect("v3").left())

    def test_two_views_sit_side_by_side_in_one_row(self):
        self.grid.set_views(entries(2), "v1")
        self.assertEqual(self.grid.cell_rect("v1").top(), self.grid.cell_rect("v2").top())
        self.assertLess(self.grid.cell_rect("v1").left(), self.grid.cell_rect("v2").left())

    def test_stage_follows_the_active_view_and_hides_without_views(self):
        inset = view_grid.FOCUS_RING_WIDTH
        self.grid.set_views(entries(2), "v2")
        self.assertTrue(self.stage.isVisible())
        # 渲染面相对单元格内缩一圈：给单元格上的聚焦描边留位置。
        self.assertEqual(
            self.stage.geometry(),
            self.grid.body_rect("v2").adjusted(inset, inset, -inset, -inset),
        )

        self.grid.set_active_view("v1")
        self.assertEqual(
            self.stage.geometry(),
            self.grid.body_rect("v1").adjusted(inset, inset, -inset, -inset),
        )

        self.grid.set_views([], None)
        self.assertFalse(self.stage.isVisible())

    def test_active_view_keeps_its_snapshot_hidden(self):
        self.grid.set_views(entries(2), "v1")
        pixmap = QPixmap(40, 30)
        pixmap.fill(Qt.red)
        self.grid.set_snapshot("v1", pixmap)
        self.grid.set_snapshot("v2", pixmap)

        self.assertFalse(self.grid._snapshots["v1"].isVisible())
        self.assertTrue(self.grid._snapshots["v2"].isVisible())

    def test_header_has_no_stale_badge(self):
        self.grid.set_views(entries(2), "v1")

        self.assertFalse(hasattr(self.grid._headers["v1"], "badge"))
        self.assertFalse(hasattr(self.grid._headers["v2"], "badge"))
        self.assertFalse(hasattr(view_grid, "STALE_BADGE"))

    def test_empty_state_paints_a_hint_without_views(self):
        self.grid.set_views([], None)
        self.assertEqual(self.grid.view_ids(), [])
        self.assertIsNone(self.grid.view_at(QPoint(10, 10)))
        self.assertIn("拖入", EMPTY_HINT)
        # 真的画一遍：空态提示走 QPainter，主题色是十六进制字符串，必须先转成 QColor。
        self.grid.paintEvent(QPaintEvent(self.grid.rect()))
        self.assertFalse(self.grid.grab().isNull())

    def test_painting_with_views_does_not_raise(self):
        self.grid.set_views(entries(3), "v1")
        self.grid.paintEvent(QPaintEvent(self.grid.rect()))
        self.assertFalse(self.grid.grab().isNull())

    def _body_image(self, view_id):
        """把某个单元格渲染成逻辑像素图（不经过设备像素比缩放）。"""
        body = self.grid._bodies[view_id]
        image = QImage(body.size(), QImage.Format_ARGB32)
        image.fill(Qt.transparent)
        body.render(image)
        return image

    def test_focus_ring_follows_the_active_view(self):
        self.grid.set_views(entries(2), "v1")
        self.assertTrue(self.grid._bodies["v1"].is_focused())
        self.assertFalse(self.grid._bodies["v2"].is_focused())

        self.grid.set_active_view("v2")

        self.assertFalse(self.grid._bodies["v1"].is_focused())
        self.assertTrue(self.grid._bodies["v2"].is_focused())
        # 描边真的画在活动格上：单元格四边那一圈是强调色，非活动格不是。
        accent = QColor(theme.ACCENT)
        active = self._body_image("v2")
        inactive = self._body_image("v1")
        self.assertEqual(active.pixelColor(1, active.height() // 2), accent)
        self.assertEqual(active.pixelColor(active.width() // 2, 1), accent)
        self.assertNotEqual(inactive.pixelColor(1, inactive.height() // 2), accent)

    def test_attached_surface_is_inset_to_expose_the_focus_ring(self):
        self.grid.set_views(entries(2), "v1")
        surface = QWidget()
        self.addCleanup(surface.deleteLater)
        inset = view_grid.FOCUS_RING_WIDTH

        self.grid.attach_surface("v1", surface)

        self.assertEqual(
            surface.geometry(),
            self.grid.body_rect("v1").adjusted(inset, inset, -inset, -inset),
        )


class ViewGridInteractionTests(_GridFixture):
    def test_dropping_a_page_requests_a_new_view(self):
        self.grid.set_views(entries(1), "v1")
        event = self.drop(PAGE_MIME, "p9", self.center_of("v1"))
        self.assertTrue(event.isAccepted())
        self.assertEqual(self.dropped, ["p9"])

    def test_dropping_an_unknown_mime_is_ignored(self):
        self.grid.set_views(entries(1), "v1")
        mime = QMimeData()
        mime.setText("nothing")
        event = QDropEvent(
            self.center_of("v1"),
            Qt.CopyAction,
            mime,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        self.grid.dropEvent(event)
        self.assertEqual(self.dropped, [])
        self.assertFalse(event.isAccepted())

    def test_dragging_a_view_onto_another_requests_a_swap(self):
        self.grid.set_views(entries(2), "v1")
        event = self.drop(VIEW_MIME, "v1", self.center_of("v2"))
        self.assertTrue(event.isAccepted())
        self.assertEqual(self.swapped, [("v1", "v2")])

    def test_dropping_a_view_on_itself_or_outside_is_ignored(self):
        self.grid.set_views(entries(2), "v1")
        self.drop(VIEW_MIME, "v1", self.center_of("v1"))
        self.drop(VIEW_MIME, "v1", QPoint(self.grid.width() + 50, self.grid.height() + 50))
        self.assertEqual(self.swapped, [])

    def test_view_drag_move_outside_any_cell_is_ignored(self):
        self.grid.set_views(entries(2), "v1")
        mime = QMimeData()
        mime.setData(VIEW_MIME, b"v1")
        event = QDragMoveEvent(
            QPoint(self.grid.width() + 40, 10),
            Qt.MoveAction,
            mime,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        self.grid.dragMoveEvent(event)
        self.assertFalse(event.isAccepted())

    def test_clicking_a_cell_body_or_header_requests_activation(self):
        self.grid.set_views(entries(2), "v1")
        self.press(self.grid._bodies["v2"])
        self.press(self.grid._headers["v1"])
        self.assertEqual(self.clicked, ["v2", "v1"])

    def test_close_button_requests_only_that_view(self):
        self.grid.set_views(entries(2), "v1")
        self.grid._headers["v2"].close_button.click()
        self.assertEqual(self.closed, ["v2"])

    def test_close_button_keeps_the_page_delete_button_look(self):
        self.grid.set_views(entries(1), "v1")
        header = self.grid._headers["v1"]
        button = header.close_button
        self.assertEqual(button.text(), "×")
        # 与原页眉删除按钮同一套代码：固定 28×28（Qt 会把最小高度抬到 30）。
        self.assertEqual(button.width(), 28)
        self.assertEqual(button.maximumSize(), QSize(28, 28))
        self.assertIn("不删除结果页", button.toolTip())
        # 按钮完整落在标题条里，不压到下面的画面区。
        self.assertLessEqual(button.geometry().bottom(), header.height())

    def test_switching_active_view_hides_the_stage_until_released(self):
        self.grid.set_views(entries(2), "v1")
        pixmap = QPixmap(60, 40)
        pixmap.fill(Qt.blue)
        self.grid.set_snapshot("v2", pixmap)

        self.grid.set_active_view("v2")

        # 切换的同一拍就收起实时画布：它此刻还画着上一个页面。
        self.assertTrue(self.grid._pending)
        self.assertFalse(self.stage.isVisible())
        # 新格显示自己的快照，旧格也显示自己的快照。
        self.assertTrue(self.grid._snapshots["v1"].isVisible())
        self.assertTrue(self.grid._snapshots["v2"].isVisible())

        self.grid.end_pending()

        self.assertFalse(self.grid._pending)
        self.assertTrue(self.stage.isVisible())
        inset = view_grid.FOCUS_RING_WIDTH
        self.assertEqual(
            self.stage.geometry(),
            self.grid.body_rect("v2").adjusted(inset, inset, -inset, -inset),
        )
        self.assertFalse(self.grid._snapshots["v2"].isVisible())

    def test_tool_window_clicks_are_not_swallowed_by_the_grid(self):
        self.grid.set_views(entries(2), "v1")
        body = self.grid.body_rect("v2")
        tool = QWidget(None, Qt.Tool | Qt.FramelessWindowHint)
        self.addCleanup(tool.deleteLater)
        tool.setGeometry(QRect(self.grid.mapToGlobal(body.topLeft()), QSize(60, 40)))
        tool.show()
        QApplication.processEvents()

        self.assertTrue(ViewGrid._is_floating_event(tool))
        center = tool.rect().center()
        tool_event = QMouseEvent(
            QMouseEvent.MouseButtonPress,
            center,
            tool.mapToGlobal(center),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        # 工具浮窗压在非活动视图上方：点它不能被网格当成「点了下面的视图」吞掉。
        self.assertFalse(self.grid._intercept_pointer(tool, tool_event))
        self.assertEqual(self.clicked, [])

        # 对照：普通子控件落在非活动视图上仍然会激活那个视图。
        plain = QWidget(self.grid)
        self.addCleanup(plain.deleteLater)
        plain.setGeometry(body)
        plain.show()
        QApplication.processEvents()
        plain_center = plain.rect().center()
        plain_event = QMouseEvent(
            QMouseEvent.MouseButtonPress,
            plain_center,
            plain.mapToGlobal(plain_center),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        self.assertTrue(self.grid._intercept_pointer(plain, plain_event))
        self.assertEqual(self.clicked, ["v2"])

    def test_no_pending_without_switching(self):
        self.grid.set_views(entries(2), "v1")

        self.grid.set_active_view("v1")

        self.assertFalse(self.grid._pending)
        self.assertTrue(self.stage.isVisible())

    def test_pending_fallback_can_be_disabled_for_host_control(self):
        self.grid.set_pending_fallback_enabled(False)
        self.grid.set_views(entries(2), "v1")

        self.grid.set_active_view("v2")

        self.assertTrue(self.grid._pending)
        self.assertFalse(self.grid._pending_timer.isActive())

    def test_header_drag_ghost_is_a_copy_of_the_header(self):
        self.grid.set_views(entries(1), "v1")
        header = self.grid._headers["v1"]

        ghost = header.drag_ghost_pixmap()

        self.assertIsNotNone(ghost)
        # 跟随体要盖住标题条本身（抓图按设备像素取整，允许略大）。
        self.assertGreaterEqual(ghost.width(), header.width())
        self.assertGreaterEqual(ghost.height(), header.height())

    def test_removed_views_dispose_their_cells(self):
        self.grid.set_views(entries(3), "v1")
        self.grid.set_views(entries(2), "v1")
        self.assertEqual(sorted(self.grid._headers), ["v1", "v2"])
        self.assertEqual(self.grid.view_ids(), ["v1", "v2"])


class ViewPlaceholderTests(_GridFixture):
    """空缺位：3 / 5 个视图时留一个虚线占位框，写着「拖入标签页」。"""

    def test_three_and_five_views_leave_one_placeholder(self):
        for count in (3, 5):
            with self.subTest(count=count):
                self.grid.set_views(entries(count), "v1")
                self.assertEqual(self.grid.placeholder_count(), 1)
                rects = self.grid.placeholder_rects()
                self.assertEqual(len(rects), 1)
                for index in range(1, count + 1):
                    self.assertFalse(
                        self.grid.cell_rect(f"v{index}").intersects(rects[0]),
                        f"占位框不能压在视图 {index} 上",
                    )

    def test_full_layouts_have_no_placeholder(self):
        for count in (1, 2, 4, 6):
            with self.subTest(count=count):
                self.grid.set_views(entries(count), "v1")
                self.assertEqual(self.grid.placeholder_count(), 0)
                self.assertEqual(self.grid.placeholder_rects(), [])

    def test_placeholder_shows_the_drag_hint(self):
        self.grid.set_views(entries(3), "v1")
        self.assertEqual(view_grid.PLACEHOLDER_HINT, "拖入标签页")
        self.assertEqual(self.grid._placeholders[0].text(), "拖入标签页")

    def test_dropping_a_page_on_the_placeholder_requests_a_new_view(self):
        self.grid.set_views(entries(3), "v1")
        position = self.grid.placeholder_rects()[0].center()

        event = self.drop(PAGE_MIME, "p9", position)

        self.assertTrue(event.isAccepted())
        self.assertEqual(self.dropped, ["p9"])

    def test_dragging_a_page_over_the_placeholder_highlights_it(self):
        self.grid.set_views(entries(3), "v1")
        mime = QMimeData()
        mime.setData(PAGE_MIME, b"p9")
        position = self.grid.placeholder_rects()[0].center()

        self.grid.dragMoveEvent(
            QDragMoveEvent(position, Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        )

        self.assertTrue(self.grid._placeholders[0].is_highlighted())
        self.grid._clear_placeholder_highlight()
        self.assertFalse(self.grid._placeholders[0].is_highlighted())

    def test_zero_views_keeps_the_empty_hint_without_placeholders(self):
        self.grid.set_views([], None)
        self.assertEqual(self.grid.placeholder_count(), 0)

    def test_placeholder_is_mouse_transparent(self):
        self.grid.set_views(entries(3), "v1")
        placeholder = self.grid._placeholders[0]
        # 占位框只是提示：不吃点击，真实点击与拖放都落到网格上。
        self.assertTrue(placeholder.testAttribute(Qt.WA_TransparentForMouseEvents))
        self.assertTrue(placeholder.label.testAttribute(Qt.WA_TransparentForMouseEvents))


class _PressRecorder(QWidget):
    """记录自己有没有收到鼠标事件：事件被过滤器吞掉时，这里应该是没收到。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pressed = False
        self.double_clicked = False
        self.wheeled = False

    def mousePressEvent(self, event):
        self.pressed = True
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        self.double_clicked = True
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event):
        self.wheeled = True
        super().wheelEvent(event)


class ViewPointerFocusTests(_GridFixture):
    """点击视图画面区的任何位置都能聚焦那个视图；标题条、× 与活动视图不受影响。"""

    def setUp(self):
        super().setUp()
        self.grid.set_views(entries(2), "v1")
        self.child = _PressRecorder(self.grid)
        self.child.setGeometry(self.grid.body_rect("v2"))
        self.child.show()

    def _send(self, widget, kind=QEvent.MouseButtonPress, button=Qt.LeftButton):
        point = widget.rect().center()
        event = QMouseEvent(
            kind, point, widget.mapToGlobal(point), button, button, Qt.NoModifier,
        )
        QApplication.sendEvent(widget, event)

    def test_press_inside_an_inactive_view_focuses_it_and_swallows_the_event(self):
        self._send(self.child)

        self.assertEqual(self.clicked, ["v2"])
        # 被吞掉：控件自己没有收到这次按下。
        self.assertFalse(self.child.pressed)

    def test_right_press_inside_an_inactive_view_also_focuses_it(self):
        self._send(self.child, button=Qt.RightButton)

        self.assertEqual(self.clicked, ["v2"])
        self.assertFalse(self.child.pressed)

    def test_double_click_inside_an_inactive_view_focuses_it(self):
        self._send(self.child, kind=QEvent.MouseButtonDblClick)

        self.assertEqual(self.clicked, ["v2"])
        self.assertFalse(self.child.double_clicked)

    def test_wheel_inside_an_inactive_view_focuses_it(self):
        point = self.child.rect().center()
        event = QWheelEvent(
            QPointF(point),
            QPointF(self.child.mapToGlobal(point)),
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.NoButton,
            Qt.NoModifier,
            Qt.NoScrollPhase,
            False,
        )

        QApplication.sendEvent(self.child, event)

        self.assertEqual(self.clicked, ["v2"])
        self.assertFalse(self.child.wheeled)

    def test_press_inside_the_active_view_is_not_intercepted(self):
        active_child = _PressRecorder(self.grid)
        active_child.setGeometry(self.grid.body_rect("v1"))
        active_child.show()

        self._send(active_child)

        self.assertEqual(self.clicked, [])
        # 活动视图里照常收到事件：不被拦截。
        self.assertTrue(active_child.pressed)

    def test_click_outside_the_grid_is_not_intercepted(self):
        outside = _PressRecorder()
        outside.setGeometry(2000, 2000, 80, 60)
        outside.show()
        self.addCleanup(outside.hide)
        point = outside.rect().center()

        QApplication.sendEvent(
            outside,
            QMouseEvent(
                QEvent.MouseButtonPress,
                point,
                outside.mapToGlobal(point),
                Qt.LeftButton,
                Qt.LeftButton,
                Qt.NoModifier,
            ),
        )

        self.assertEqual(self.clicked, [])
        self.assertTrue(outside.pressed)

    def test_hidden_grid_does_not_intercept(self):
        self.grid.hide()

        self._send(self.child)

        self.assertEqual(self.clicked, [])
        self.assertTrue(self.child.pressed)

    def test_app_filter_is_removed_when_the_grid_closes(self):
        self.assertIsNotNone(self.grid._filter_app)

        self.grid.close()

        self.assertIsNone(self.grid._filter_app)

    def test_header_and_close_button_presses_are_not_swallowed(self):
        header = self.grid._headers["v1"]

        self._send(header)
        # 标题条自己的点击激活照常工作。
        self.assertEqual(self.clicked, ["v1"])
        self.clicked.clear()

        self._send(header.close_button)
        self.assertEqual(self.clicked, [])
        header.close_button.click()
        self.assertEqual(self.closed, ["v1"])


class ViewFocusLedTests(_GridFixture):
    """顶部栏状态指示灯：只有活动视图是实心圆。"""

    def test_only_the_active_header_led_is_lit(self):
        self.grid.set_views(entries(3), "v2")

        for view_id, header in self.grid._headers.items():
            self.assertEqual(header.led.is_active(), view_id == "v2")

        self.grid.set_active_view("v3")

        for view_id, header in self.grid._headers.items():
            self.assertEqual(header.led.is_active(), view_id == "v3")

