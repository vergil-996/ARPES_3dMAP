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
    QWindow,
)
from PyQt5.QtWidgets import (
    QApplication,
    QDialog,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from bandscope.ui import theme
from bandscope.builtin.workspace import view_grid
from tests.support.pixels import render_unit_image
from bandscope.builtin.workspace.view_grid import (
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

    def test_shape_grows_without_treating_legacy_constant_as_a_limit(self):
        self.assertEqual(MAX_VIEWS, 6)
        for count, shape in ((7, (3, 3)), (9, (3, 3)), (12, (3, 4)), (13, (4, 4)),
                             (17, (4, 5)), (101, (10, 11)), (10001, (100, 101))):
            self.assertEqual(grid_shape(count), shape)
        for n in (10**20, 10**20 + 1):
            rows, cols = grid_shape(n)
            self.assertLess((rows - 1) * cols, n)
            self.assertLessEqual(n, rows * cols)
            self.assertIn(cols - rows, (0, 1))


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
    def test_extended_grid_covers_all_views_and_supports_drag_focus_and_close(self):
        for count in (7, 9, 12, 13, 17, 37):
            with self.subTest(count=count):
                cells = entries(count)
                cells[-1].title = "very long title " * 30
                self.grid.set_views(cells, "v1")
                self.app.processEvents()
                rows, cols = grid_shape(count)
                self.assertEqual(self.grid.active_view_id, "v1")
                self.assertEqual(self.grid.visible_view_ids(), [item.view_id for item in cells])
                self.assertEqual(self.grid.placeholder_count(), rows * cols - count)
                rects = self.grid.placeholder_rects()
                for entry in cells:
                    key = entry.view_id
                    cell = self.grid.cell_rect(key)
                    self.assertTrue(self.grid.rect().contains(cell))
                    self.assertFalse(any(cell.intersects(other) for other in rects))
                    rects.append(cell)
                    self.assertTrue(cell.contains(self.grid.body_rect(key)))
                    header = self.grid._headers[key]
                    self.assertTrue(cell.contains(header.geometry()))
                    self.assertTrue(header.rect().contains(header.close_button.geometry()))
                    self.assertEqual(self.grid.view_at(self.center_of(key)), key)
                target = f"v{count}"
                self.assertTrue(self.drop(VIEW_MIME, "v2", self.center_of(target)).isAccepted())
                self.assertEqual(self.swapped[-1], ("v2", target))
                self.press(self.grid._bodies[target])
                self.assertEqual(self.clicked[-1], target)
                self.grid._headers[target].close_button.click()
                self.assertEqual(self.closed[-1], target)

    def test_wide_shallow_grid_uses_available_width_before_scrolling(self):
        self.grid.resize(900, 170)
        self.grid.set_views(entries(13), "v7")
        self.app.processEvents()
        self.assertTrue(self.grid._row_scroll.isHidden())
        self.assertEqual(self.grid.visible_view_ids(), self.grid.view_ids())
        self.assertEqual(self.grid.cell_rect("v1").top(), self.grid.cell_rect("v7").top())
        self.assertGreater(self.grid.cell_rect("v8").top(), self.grid.cell_rect("v7").top())

    def test_tiny_grid_scroll_reaches_last_view_without_implicit_activation(self):
        self.grid.resize(380, 240)
        self.grid.set_views(entries(101), "v101")
        self.app.processEvents()
        scroll = self.grid._row_scroll
        self.assertTrue(scroll.isVisible())
        self.assertEqual(len(self.grid.view_ids()), 101)
        self.assertIn("v101", self.grid.visible_view_ids())
        seen = set()
        for row in range(scroll.maximum() + 1):
            scroll.setValue(row)
            for key in self.grid.visible_view_ids():
                rect = self.grid.cell_rect(key)
                self.assertTrue(self.grid.rect().contains(rect))
                self.assertFalse(rect.intersects(scroll.geometry()))
                self.assertEqual(self.grid.view_at(self.center_of(key)), key)
                seen.add(key)
        self.assertEqual(seen, set(self.grid.view_ids()))
        scroll.setValue(0)
        self.assertEqual(self.grid.active_view_id, "v101")
        self.assertEqual(self.clicked, [])
        self.assertTrue(self.grid.set_zoomed(True))
        self.assertTrue(scroll.isHidden())
        self.assertEqual(self.grid.visible_view_ids(), ["v101"])
        self.grid.set_zoomed(False)
        self.assertIn("v101", self.grid.visible_view_ids())
        self.grid.set_active_view("v1")
        self.assertIn("v1", self.grid.visible_view_ids())
        self.grid.resize(160, 120)
        self.grid.set_views(entries(6), "v1")
        self.app.processEvents()
        self.assertTrue(scroll.isHidden())
        for header in self.grid._headers.values():
            self.assertTrue(header.rect().contains(header.close_button.geometry()))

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
        # 落点命中测试由平台做（离屏平台不做层级命中）：这里固定成「没有别的窗口压着」。
        self.grid._top_level_at = lambda _pos: self.grid.window()
        tool = QWidget(None, Qt.Tool | Qt.FramelessWindowHint)
        self.addCleanup(tool.deleteLater)
        tool.setGeometry(QRect(self.grid.mapToGlobal(body.topLeft()), QSize(60, 40)))
        tool.show()
        QApplication.processEvents()

        self.assertFalse(self.grid._is_view_event(tool))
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

        # 其它顶层窗口（Qt.Window 型呼出窗口）同样放行：不按窗口类型枚举。
        for popup in (
            QWidget(None),
            QDialog(None, Qt.Window | Qt.WindowCloseButtonHint | Qt.WindowTitleHint),
        ):
            with self.subTest(popup=type(popup).__name__):
                self.addCleanup(popup.deleteLater)
                popup.setGeometry(QRect(self.grid.mapToGlobal(body.topLeft()), QSize(60, 40)))
                popup.show()
                QApplication.processEvents()
                self.assertFalse(self.grid._is_view_event(popup))
                popup_center = popup.rect().center()
                popup_event = QMouseEvent(
                    QMouseEvent.MouseButtonPress,
                    popup_center,
                    popup.mapToGlobal(popup_center),
                    Qt.LeftButton,
                    Qt.LeftButton,
                    Qt.NoModifier,
                )
                self.assertFalse(self.grid._intercept_pointer(popup, popup_event))
                self.assertEqual(self.clicked, [])
                popup.hide()

        # 对照：普通子控件落在非活动视图上仍然会激活那个视图。
        plain = QWidget(self.grid)
        self.addCleanup(plain.deleteLater)
        plain.setGeometry(body)
        plain.show()
        QApplication.processEvents()
        self.assertTrue(self.grid._is_view_event(plain))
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

    def test_host_overlay_above_the_grid_is_not_swallowed(self):
        """主窗口里浮在网格上方的控件（提示条）：点它不能被当成点了下面的视图。"""
        host = QWidget()
        self.addCleanup(host.deleteLater)
        layout = QVBoxLayout(host)
        layout.setContentsMargins(0, 0, 0, 0)
        grid = ViewGrid(host)
        layout.addWidget(grid)
        clicked = []
        grid.view_clicked.connect(clicked.append)
        host.resize(900, 600)
        host.show()
        grid.set_views(entries(2), "v1")
        QApplication.processEvents()

        body = grid.body_rect("v2")
        overlay = QWidget(host)
        self.addCleanup(overlay.deleteLater)
        overlay.setGeometry(QRect(grid.mapTo(host, body.topLeft()), body.size()))
        overlay.show()
        QApplication.processEvents()

        point = overlay.rect().center()
        event = QMouseEvent(
            QMouseEvent.MouseButtonPress,
            point,
            overlay.mapToGlobal(point),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        self.assertFalse(grid._is_view_event(overlay))
        self.assertFalse(grid._intercept_pointer(overlay, event))
        self.assertEqual(clicked, [])
        host.close()

    def test_press_under_a_floating_window_never_focuses_the_view(self):
        """落点上压着别的顶层窗口时，按下即使落到单元格上也不能聚焦那个视图。"""
        self.grid.set_views(entries(2), "v1")
        cell = self.grid._bodies["v2"]
        point = self.center_of("v2")
        event = QMouseEvent(
            QMouseEvent.MouseButtonPress,
            cell.mapFrom(self.grid, point),
            self.grid.mapToGlobal(point),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        tool = QWidget(None, Qt.Tool | Qt.FramelessWindowHint)
        self.addCleanup(tool.deleteLater)
        tool.setGeometry(
            QRect(self.grid.mapToGlobal(self.grid.body_rect("v2").topLeft()), QSize(60, 40))
        )
        tool.show()
        QApplication.processEvents()

        self.grid._top_level_at = lambda _pos: tool
        self.assertFalse(self.grid._intercept_pointer(cell, event))
        self.assertEqual(self.clicked, [])

        # 输入穿透的浮层（描边浮窗）不算遮挡：照常聚焦。
        tool.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.assertTrue(self.grid._intercept_pointer(cell, event))
        self.assertEqual(self.clicked, ["v2"])

        # 没有别的顶层窗口压着：照常聚焦。
        self.clicked.clear()
        self.grid._top_level_at = lambda _pos: self.grid.window()
        self.assertTrue(self.grid._intercept_pointer(cell, event))
        self.assertEqual(self.clicked, ["v2"])

        # 平台上查不到顶层窗口时按没有遮挡处理。
        self.clicked.clear()
        self.grid._top_level_at = lambda _pos: None
        self.assertTrue(self.grid._intercept_pointer(cell, event))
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

    def test_placeholder_frame_is_the_view_body_outline(self):
        self.grid.set_views(entries(3), "v1")
        rect = self.grid.placeholder_rects()[0]
        # 3 个视图时占位框在第二行右侧：同列的 v2 与同行的 v3 给出它所在的整格。
        same_column = self.grid.cell_rect("v2")
        same_row = self.grid.cell_rect("v3")
        cell = QRect(
            same_column.left(), same_row.top(), same_column.width(), same_row.height()
        )

        # 虚线框与视图画面区同大：同一个画面区矩形，顶边在标题条下面。
        self.assertEqual(rect, view_grid.cell_body_rect(cell))
        self.assertEqual(rect.top(), cell.top() + view_grid.HEADER_HEIGHT)
        self.assertEqual(rect.height(), cell.height() - view_grid.HEADER_HEIGHT)
        self.assertEqual(self.grid._placeholders[0].geometry(), rect)

    def test_placeholder_border_outer_edge_sits_on_the_frame_edge(self):
        self.grid.set_views(entries(3), "v1")
        placeholder = self.grid._placeholders[0]
        image = render_unit_image(placeholder)
        width, height = image.width(), image.height()

        def edge_alpha(pixels):
            return max(image.pixelColor(x, y).alpha() for x, y in pixels)

        # 虚线贴着控件边缘：四条边最外一排都有完全不透明的线。
        # 往里收半个笔宽时这一排只有半透明像素。
        self.assertEqual(edge_alpha((x, 0) for x in range(width)), 255)
        self.assertEqual(edge_alpha((x, height - 1) for x in range(width)), 255)
        self.assertEqual(edge_alpha((0, y) for y in range(height)), 255)
        self.assertEqual(edge_alpha((width - 1, y) for y in range(height)), 255)
        # 圆角之外是透明的：外轮廓的圆角半径与聚焦描边一致。
        self.assertEqual(image.pixelColor(0, 0).alpha(), 0)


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

    def test_inactive_press_handler_decides_before_focus_and_acts_after_it(self):
        order = []

        def handler(view_id, point, event):
            order.append(
                ("decide", view_id, QPoint(point), event.type(), list(self.clicked))
            )
            return lambda: order.append(("act", list(self.clicked)))

        self.grid.set_inactive_press_handler(handler)

        self._send(self.child)

        self.assertEqual([item[0] for item in order], ["decide", "act"])
        # 判定在聚焦之前；落点给的是网格坐标，落在那个未聚焦视图的画面区里。
        self.assertEqual(order[0][1], "v2")
        self.assertEqual(order[0][4], [])
        self.assertTrue(self.grid.body_rect("v2").contains(order[0][2]))
        self.assertEqual(order[0][3], QEvent.MouseButtonPress)
        # 补做的那一下发生在聚焦之后。
        self.assertEqual(order[1][1], ["v2"])
        # 事件仍然被吞掉：控件自己没有收到这次按下。
        self.assertFalse(self.child.pressed)

    def test_inactive_press_handler_without_an_action_only_focuses(self):
        seen = []
        self.grid.set_inactive_press_handler(
            lambda view_id, point, event: seen.append(view_id)
        )

        self._send(self.child)

        self.assertEqual(self.clicked, ["v2"])
        self.assertEqual(seen, ["v2"])
        self.assertFalse(self.child.pressed)

    def test_inactive_press_handler_is_not_called_for_the_active_view_or_headers(self):
        seen = []
        self.grid.set_inactive_press_handler(lambda *args: seen.append(args))
        active_child = _PressRecorder(self.grid)
        active_child.setGeometry(self.grid.body_rect("v1"))
        active_child.show()

        self._send(active_child)
        self._send(self.grid._headers["v1"])

        self.assertEqual(seen, [])

    def test_failing_inactive_press_handler_does_not_break_focus(self):
        def boom(*_args):
            raise RuntimeError("boom")

        self.grid.set_inactive_press_handler(boom)

        self._send(self.child)

        self.assertEqual(self.clicked, ["v2"])
        self.assertFalse(self.child.pressed)

    def test_failing_inactive_press_action_does_not_break_focus(self):
        def boom():
            raise RuntimeError("boom")

        self.grid.set_inactive_press_handler(lambda *_args: boom)

        self._send(self.child)

        self.assertEqual(self.clicked, ["v2"])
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


class _NativeSurface(QWidget):
    """顶替三维画布：报告自己是原生窗口。

    离屏平台设不上 ``WA_PaintOnScreen``，真去设 ``WA_NativeWindow`` 又会把同级
    控件连坐升级成原生窗口（应用里靠 ``AA_DontCreateNativeWidgetSiblings`` 挡住）。
    这里只让判定用的两个标志返回真，其余行为与普通控件一致。
    """

    def testAttribute(self, attribute):
        if attribute in (Qt.WA_NativeWindow, Qt.WA_PaintOnScreen):
            return True
        return super().testAttribute(attribute)


class _FakeChild:
    """``_has_native_window`` 用的替身：只回答「是不是原生窗口」与「有没有被隐藏」。"""

    def __init__(self, native, hidden):
        self._native = bool(native)
        self._hidden = bool(hidden)

    def testAttribute(self, attribute):
        return self._native and attribute in (Qt.WA_NativeWindow, Qt.WA_PaintOnScreen)

    def isHidden(self):
        return self._hidden


class _FakeSurface:
    def __init__(self, children):
        self._children = list(children)

    def testAttribute(self, attribute):
        return False

    def isHidden(self):
        return False

    def findChildren(self, _type):
        return list(self._children)


class ViewRoundedCornerTests(_GridFixture):
    """圆角：描边外沿对齐单元格圆角框；光栅面自己裁圆角，原生面由描边浮窗盖住。"""

    @staticmethod
    def _closer_to(color, reference, other):
        """颜色是否更接近 reference（按 RGB 距离比）。"""

        def distance(target):
            return sum(
                abs(a - b) for a, b in zip(color.getRgb()[:3], target.getRgb()[:3])
            )

        return distance(reference) < distance(other)

    def _native_surface(self):
        surface = _NativeSurface()
        self.addCleanup(surface.deleteLater)
        return surface

    def test_ring_outer_edge_is_the_cell_rounded_contour(self):
        self.grid.set_views(entries(2), "v1")
        image = render_unit_image(self.grid._bodies["v1"])
        accent = QColor(theme.ACCENT)
        canvas = QColor(theme.CANVAS_BG)

        # 外轮廓圆角 8、圆心 (8,8)，描边带是半径 6~8 的圆环：
        # 对角线上 (2,2) 落在环里，(1,1) 与 (1,2) 已经在环外。
        self.assertTrue(self._closer_to(image.pixelColor(2, 2), accent, canvas))
        self.assertEqual(image.pixelColor(1, 1).alpha(), 0)
        # (1,2) 只有一小角落在外轮廓里：抗锯齿后几乎全透明。
        self.assertLess(image.pixelColor(1, 2).alpha(), 64)
        # 环内侧是画布底色。
        self.assertTrue(self._closer_to(image.pixelColor(5, 5), canvas, accent))

    def test_snapshot_is_clipped_to_the_rounded_canvas_area(self):
        self.grid.set_views(entries(2), "v1")
        body = self.grid.body_rect("v2")
        pixmap = QPixmap(body.size())
        pixmap.fill(Qt.red)
        self.grid.set_snapshot("v2", pixmap)

        image = render_unit_image(self.grid._bodies["v2"])

        # 四角之外留给单元格的圆角框，中间的画面照常显示。
        self.assertNotEqual(image.pixelColor(0, 0), QColor(Qt.red))
        self.assertNotEqual(image.pixelColor(2, 2), QColor(Qt.red))
        self.assertEqual(image.pixelColor(8, 8), QColor(Qt.red))
        self.assertEqual(
            image.pixelColor(body.width() // 2, body.height() // 2), QColor(Qt.red)
        )

    def test_deferred_frame_delete_preserves_new_frame_for_same_surface(self):
        self.grid.set_views(entries(7), "v7")
        surface = self._native_surface()
        self.grid.attach_surface("v7", surface)
        old = self.grid._frames[id(surface)]
        self.grid.attach_surface("v7", None)
        self.grid.attach_surface("v7", surface)
        new = self.grid._frames[id(surface)]
        self.assertIsNot(new, old)
        QApplication.sendPostedEvents(old, QEvent.DeferredDelete)
        self.assertIs(self.grid._frames[id(surface)], new)
        self.assertTrue(new.is_focused())

    def test_native_surface_is_inset_further_and_gets_a_frame(self):
        self.grid.set_views(entries(2), "v1")
        plain = QWidget()
        self.addCleanup(plain.deleteLater)
        native = self._native_surface()

        self.assertEqual(view_grid.surface_inset(plain), view_grid.FOCUS_RING_WIDTH)
        self.assertEqual(view_grid.surface_inset(native), view_grid.NATIVE_SURFACE_INSET)

        self.grid.attach_surface("v1", native)
        self.grid.attach_surface("v2", plain)
        QApplication.processEvents()

        inset = view_grid.NATIVE_SURFACE_INSET
        body = self.grid.body_rect("v1")
        self.assertEqual(
            native.geometry(), body.adjusted(inset, inset, -inset, -inset)
        )
        self.assertEqual(
            plain.geometry(),
            self.grid.body_rect("v2").adjusted(
                view_grid.FOCUS_RING_WIDTH,
                view_grid.FOCUS_RING_WIDTH,
                -view_grid.FOCUS_RING_WIDTH,
                -view_grid.FOCUS_RING_WIDTH,
            ),
        )
        # 只有原生渲染面有描边浮窗，而且它盖在画面区上。
        self.assertEqual(list(self.grid._frames), [id(native)])
        frame = self.grid._frames[id(native)]
        self.assertTrue(frame.is_focused())
        self.assertTrue(frame.isVisible())
        self.assertEqual(
            frame.geometry(),
            QRect(self.grid.mapToGlobal(body.topLeft()), body.size()),
        )

    def test_frame_is_input_transparent_and_never_activates(self):
        self.grid.set_views(entries(1), "v1")
        native = self._native_surface()
        self.grid.attach_surface("v1", native)
        QApplication.processEvents()
        frame = self.grid._frames[id(native)]

        flags = frame.windowFlags()
        self.assertTrue(flags & Qt.Tool)
        self.assertTrue(flags & Qt.FramelessWindowHint)
        self.assertTrue(flags & Qt.WindowTransparentForInput)
        self.assertTrue(flags & Qt.WindowDoesNotAcceptFocus)
        self.assertTrue(frame.testAttribute(Qt.WA_ShowWithoutActivating))
        self.assertTrue(frame.testAttribute(Qt.WA_TransparentForMouseEvents))
        self.assertEqual(frame.focusPolicy(), Qt.NoFocus)

    def test_frame_yields_to_a_host_owned_dialog(self):
        self.grid.set_views(entries(1), "v1")
        native = self._native_surface()
        self.grid.attach_surface("v1", native)
        QApplication.processEvents()
        frame = self.grid._frames[id(native)]
        self.assertTrue(frame.isVisible())

        dialog = QDialog(self.grid)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        for _ in range(3):
            QApplication.processEvents()
        # 非模态对话框在前：描边浮窗也要让位，不能画在它上面。
        self.assertFalse(frame.isVisible())

        dialog.close()
        for _ in range(3):
            QApplication.processEvents()
        self.assertTrue(frame.isVisible())

    def test_frame_paints_the_ring_above_the_canvas(self):
        self.grid.set_views(entries(2), "v1")
        native = self._native_surface()
        self.grid.attach_surface("v1", native)
        QApplication.processEvents()
        frame = self.grid._frames[id(native)]
        accent = QColor(theme.ACCENT)
        canvas = QColor(theme.CANVAS_BG)
        border = QColor(theme.BORDER_HEX)

        focused = render_unit_image(frame)
        self.assertTrue(self._closer_to(focused.pixelColor(2, 2), accent, canvas))
        self.assertEqual(focused.pixelColor(1, 1).alpha(), 0)
        # 环内保持透明：浮窗只画那一圈，不盖住画布。
        self.assertEqual(
            focused.pixelColor(frame.width() // 2, frame.height() // 2).alpha(), 0
        )

        self.grid.set_active_view("v2")
        QApplication.processEvents()

        self.assertFalse(frame.is_focused())
        blurred = render_unit_image(frame)
        # 非聚焦：单元格的画布底色 + 1px 圆角边框，盖住原生画布的直角尖角。
        self.assertEqual(blurred.pixelColor(0, frame.height() // 2), border)
        self.assertTrue(self._closer_to(blurred.pixelColor(3, 3), canvas, accent))
        self.assertEqual(blurred.pixelColor(1, 1).alpha(), 0)
        self.assertEqual(
            blurred.pixelColor(frame.width() // 2, frame.height() // 2).alpha(), 0
        )

    def test_frame_follows_its_surface_and_hides_with_it(self):
        self.grid.set_views(entries(1), "v1")
        native = self._native_surface()
        self.grid.attach_surface("v1", native)
        QApplication.processEvents()
        frame = self.grid._frames[id(native)]
        first = frame.geometry()

        self.grid.resize(700, 500)
        QApplication.processEvents()

        body = self.grid.body_rect("v1")
        self.assertNotEqual(frame.geometry(), first)
        self.assertEqual(
            frame.geometry(),
            QRect(self.grid.mapToGlobal(body.topLeft()), body.size()),
        )

        native.hide()
        QApplication.processEvents()

        self.assertFalse(frame.isVisible())

    def test_hidden_native_child_does_not_make_the_surface_native(self):
        # 当前页是二维画布 / 空白页时，隐藏着的三维画布不算：按光栅面处理。
        self.assertFalse(view_grid._has_native_window(_FakeSurface([])))
        self.assertFalse(
            view_grid._has_native_window(_FakeSurface([_FakeChild(True, True)]))
        )
        self.assertFalse(
            view_grid._has_native_window(_FakeSurface([_FakeChild(False, False)]))
        )
        self.assertTrue(
            view_grid._has_native_window(_FakeSurface([_FakeChild(True, False)]))
        )
        self.assertEqual(view_grid.surface_inset(None), view_grid.FOCUS_RING_WIDTH)

    def test_page_switch_relayouts_the_grid(self):
        # 换页会改「当前页是不是原生画布」：渲染面换页时网格必须重新布局。
        self.grid.set_views(entries(1), "v1")
        stack = QStackedWidget()
        self.addCleanup(stack.deleteLater)
        stack.addWidget(QWidget())
        stack.addWidget(QWidget())
        self.grid.attach_surface("v1", stack)
        QApplication.processEvents()
        calls = []
        original = self.grid._relayout

        def counting():
            calls.append(True)
            original()

        self.grid._relayout = counting
        stack.setCurrentIndex(1)
        QApplication.processEvents()

        self.assertTrue(calls)


class ViewGridZoomTests(_GridFixture):
    """放大模式：只摆活动视图这一格，其余视图原样保留；恢复后布局与放大前一致。"""

    def _attach(self, count):
        surfaces = {}
        for index in range(1, count + 1):
            surface = QWidget()
            self.addCleanup(surface.deleteLater)
            self.grid.attach_surface(f"v{index}", surface)
            surfaces[f"v{index}"] = surface
        return surfaces

    def test_zoom_shows_only_the_active_view_and_restores_the_layout(self):
        self.grid.set_views(entries(3), "v2")
        surfaces = self._attach(3)
        before = {view_id: self.grid.cell_rect(view_id) for view_id in ("v1", "v2", "v3")}

        self.assertTrue(self.grid.set_zoomed(True))

        self.assertTrue(self.grid.is_zoomed())
        self.assertEqual(self.grid.visible_view_ids(), ["v2"])
        # 视图记录与顺序不动：恢复时原样摆回去。
        self.assertEqual(self.grid.view_ids(), ["v1", "v2", "v3"])
        area = self.grid.contentsRect().adjusted(
            view_grid.CELL_GAP, view_grid.CELL_GAP, -view_grid.CELL_GAP, -view_grid.CELL_GAP
        )
        self.assertEqual(self.grid.cell_rect("v2"), area)
        self.assertEqual(self.grid.view_at(before["v1"].center()), "v2")
        for view_id in ("v1", "v3"):
            self.assertTrue(self.grid.cell_rect(view_id).isEmpty())
            self.assertTrue(self.grid.body_rect(view_id).isEmpty())
            self.assertTrue(self.grid._headers[view_id].isHidden())
            self.assertTrue(self.grid._bodies[view_id].isHidden())
            self.assertTrue(surfaces[view_id].isHidden())
            # 只隐藏：不销毁、不换父控件（换父控件会让 VTK 原生窗口重建）。
            self.assertIs(self.grid._surfaces[view_id], surfaces[view_id])
            self.assertIs(surfaces[view_id].parentWidget(), self.grid)
        self.assertFalse(surfaces["v2"].isHidden())
        self.assertEqual(self.grid.placeholder_count(), 0)

        self.assertFalse(self.grid.set_zoomed(False))

        self.assertFalse(self.grid.is_zoomed())
        self.assertEqual(self.grid.visible_view_ids(), ["v1", "v2", "v3"])
        for view_id in ("v1", "v2", "v3"):
            self.assertEqual(self.grid.cell_rect(view_id), before[view_id])
            self.assertFalse(self.grid._headers[view_id].isHidden())
            self.assertFalse(self.grid._bodies[view_id].isHidden())
            self.assertFalse(surfaces[view_id].isHidden())

    def test_stale_surface_key_never_hides_the_active_view(self):
        # 旧键还指着活动视图那一套渲染面时（视图全关掉再打开的路径），放大不能把它藏掉。
        self.grid.set_views(entries(2), "v1")
        surfaces = self._attach(2)
        self.grid._surfaces["stale"] = surfaces["v1"]

        self.grid.set_zoomed(True)

        self.assertFalse(surfaces["v1"].isHidden())
        self.assertTrue(surfaces["v2"].isHidden())

    def test_attaching_a_surface_to_another_view_drops_the_stale_key(self):
        self.grid.set_views(entries(1), "v1")
        surface = QWidget()
        self.addCleanup(surface.deleteLater)
        self.grid.attach_surface("v1", surface)

        self.grid.attach_surface("v2", surface)

        self.assertEqual(list(self.grid._surfaces), ["v2"])

    def test_explicit_zoom_target_does_not_steal_focus(self):
        self.grid.set_views(entries(13), "v1")
        surfaces = self._attach(13)
        for target in ("v7", "v13"):
            self.assertTrue(self.grid.set_zoomed(True, view_id=target))
            self.grid.set_views(entries(13), "v1")
            self.assertEqual(self.grid.active_view_id, "v1")
            self.assertEqual(self.grid.visible_view_ids(), [target])
            self.assertTrue(surfaces[target].isVisible())
            self.assertTrue(surfaces["v1"].isHidden())
            self.assertEqual(self.clicked, [])
        self.grid.set_active_view("v3")
        self.assertEqual(self.grid.visible_view_ids(), ["v3"])
        self.assertFalse(self.grid.set_zoomed(False))
        self.assertEqual(self.grid.visible_view_ids(), self.grid.view_ids())

    def test_zoom_follows_the_active_view(self):
        self.grid.set_views(entries(3), "v1")
        surfaces = self._attach(3)
        self.grid.set_zoomed(True)

        self.grid.set_active_view("v3")

        self.assertTrue(self.grid.is_zoomed())
        self.assertEqual(self.grid.visible_view_ids(), ["v3"])
        self.assertFalse(surfaces["v3"].isHidden())
        self.assertTrue(surfaces["v1"].isHidden())
        self.assertTrue(surfaces["v2"].isHidden())

    def test_zoom_needs_two_views_and_drops_when_views_close(self):
        self.grid.set_views(entries(1), "v1")
        self.assertFalse(self.grid.can_zoom())
        self.assertFalse(self.grid.set_zoomed(True))
        self.assertFalse(self.grid.is_zoomed())

        self.grid.set_views(entries(2), "v1")
        self.assertTrue(self.grid.set_zoomed(True))

        self.grid.set_views(entries(1), "v1")
        self.assertFalse(self.grid.is_zoomed())
        self.assertEqual(self.grid.visible_view_ids(), ["v1"])

        self.grid.set_views(entries(2), "v1")
        self.grid.set_zoomed(True)
        self.grid.set_views([], None)
        self.assertFalse(self.grid.is_zoomed())
        self.assertEqual(self.grid.visible_view_ids(), [])

    def test_zoom_does_not_intercept_presses_for_hidden_views(self):
        self.grid.set_views(entries(2), "v1")
        self._attach(2)
        event = QMouseEvent(
            QMouseEvent.MouseButtonPress,
            QPoint(5, 5),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        self.assertTrue(self.grid._intercept_pointer(self.grid._bodies["v2"], event))
        self.assertEqual(self.clicked, ["v2"])

        self.grid.set_zoomed(True)
        self.clicked.clear()

        self.assertFalse(self.grid._intercept_pointer(self.grid._bodies["v2"], event))
        self.assertEqual(self.clicked, [])

    def test_frame_of_a_hidden_native_surface_is_hidden_while_zoomed(self):
        self.grid.set_views(entries(2), "v1")
        plain = QWidget()
        self.addCleanup(plain.deleteLater)
        native = _NativeSurface()
        self.addCleanup(native.deleteLater)
        self.grid.attach_surface("v1", plain)
        self.grid.attach_surface("v2", native)
        QApplication.processEvents()
        frame = self.grid._frames[id(native)]
        self.assertTrue(frame.isVisible())

        self.grid.set_zoomed(True)
        QApplication.processEvents()

        self.assertFalse(frame.isVisible())
        self.assertIs(native.parentWidget(), self.grid)

        self.grid.set_zoomed(False)
        QApplication.processEvents()

        self.assertTrue(frame.isVisible())

    def test_zoom_relayout_does_not_raise_hidden_surfaces_above_active(self):
        self.grid.set_views(entries(3), "v1")
        surfaces = self._attach(3)
        self.grid.set_zoomed(True)

        # 重新触发 _relayout（例如更新视图列表或重新挂接末位渲染面）
        self.grid.attach_surface("v3", surfaces["v3"])

        self.assertFalse(surfaces["v1"].isHidden())
        self.assertTrue(surfaces["v2"].isHidden())
        self.assertTrue(surfaces["v3"].isHidden())
        children = self.grid.children()
        self.assertGreater(children.index(surfaces["v1"]), children.index(surfaces["v2"]))
        self.assertGreater(children.index(surfaces["v1"]), children.index(surfaces["v3"]))


class ViewSurfaceOwnershipTests(_GridFixture):
    """一套渲染面只归一个视图：换主后旧键不能留着（按键隐藏会把它藏掉）。"""

    def test_repeated_sync_does_not_multiply_layout_or_surface_connections(self):
        from unittest.mock import patch
        self.grid.set_views(entries(13), "v7")
        stack = QStackedWidget(self.grid)
        stack.addWidget(QWidget())
        stack.addWidget(QWidget())
        self.grid.attach_surface("v13", stack)
        with patch.object(self.grid, "_relayout", wraps=self.grid._relayout) as layout:
            for _ in range(13):
                self.grid.attach_surface("v13", stack)
            self.assertEqual(layout.call_count, 0)
            stack.setCurrentIndex(1)
            self.assertEqual(layout.call_count, 1)
            self.grid.set_views(entries(12), "v7")
            self.assertNotIn("v13", self.grid._surfaces)
            self.assertTrue(stack.isHidden())
            layout.reset_mock()
            stack.setCurrentIndex(0)
            self.assertEqual(layout.call_count, 0)

    def test_reattaching_the_same_widget_under_a_new_view_drops_the_old_key(self):
        self.grid.set_views(entries(1), "v1")
        surface = QWidget()
        self.addCleanup(surface.deleteLater)
        self.grid.attach_surface("v1", surface)
        self.assertEqual(list(self.grid._surfaces), ["v1"])

        # 视图关掉：网格没被通知停靠，旧键还指着这套渲染面；新视图接手同一套。
        self.grid.set_views([], None)
        self.grid.attach_surface("v2", surface)
        self.grid.set_views([ViewGridEntry(view_id="v2", title="视图 2")], "v2")

        self.assertEqual(list(self.grid._surfaces), ["v2"])
        self.assertFalse(surface.isHidden())

    def test_reattaching_a_parked_surface_removes_it_from_the_parked_list(self):
        self.grid.set_views(entries(1), "v1")
        surface = QWidget()
        self.addCleanup(surface.deleteLater)
        self.grid.attach_surface("v1", surface)
        self.grid.park_surface("v1")
        self.assertEqual(self.grid._parked, [surface])

        self.grid.attach_surface("v2", surface)

        self.assertEqual(self.grid._parked, [])
        self.assertEqual(list(self.grid._surfaces), ["v2"])


class ViewNativeWindowOwnershipTests(_GridFixture):
    """原生 QWindow 接收者：只有主窗口自身窗口树里的才归视图裁决。"""

    def test_the_grids_own_window_handle_is_owned(self):
        handle = self.grid.window().windowHandle()
        self.assertIsNotNone(handle)
        self.assertTrue(self.grid._is_view_event(handle))
        self.assertTrue(self.grid._owns_native_window(handle))

    def test_an_independent_tool_window_handle_is_never_intercepted(self):
        self.grid.set_views(entries(2), "v1")
        tool = QWidget(None, Qt.Tool | Qt.FramelessWindowHint)
        self.addCleanup(tool.deleteLater)
        tool.resize(80, 60)
        tool.show()
        QApplication.processEvents()
        handle = tool.windowHandle()
        self.assertIsNotNone(handle)
        # 独立顶层浮窗（裁剪 / 框选范围浮窗就是这种）：按下照常送达，不能被网格吞掉。
        self.assertFalse(self.grid._owns_native_window(handle))
        self.assertFalse(self.grid._is_view_event(handle))
        tool.hide()

    def test_a_window_handle_parented_under_the_grid_window_is_owned(self):
        main_handle = self.grid.window().windowHandle()
        child = QWindow()
        child.setParent(main_handle)
        self.addCleanup(child.deleteLater)
        self.assertTrue(self.grid._owns_native_window(child))
        self.assertTrue(self.grid._is_view_event(child))

    def test_a_standalone_window_without_a_parent_is_not_owned(self):
        orphan = QWindow()
        self.addCleanup(orphan.deleteLater)
        self.assertFalse(self.grid._owns_native_window(orphan))
        self.assertFalse(self.grid._is_view_event(orphan))


class ViewGridDeletedSurfaceTests(_GridFixture):
    """已销毁的渲染面控件在布局、隐藏与重挂时应被安全摘除而非抛 RuntimeError。"""

    def test_deleted_surface_is_pruned_during_relayout_and_attach(self):
        from PyQt5 import sip
        from PyQt5.QtCore import QCoreApplication

        self.grid.set_views(entries(2), "v1")
        dead = QWidget(self.grid)
        live = QWidget(self.grid)
        self.addCleanup(live.deleteLater)
        self.grid.attach_surface("v1", dead)
        self.grid.attach_surface("v2", live)

        dead.setParent(None)
        dead.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QApplication.processEvents()
        self.assertTrue(sip.isdeleted(dead))

        # 触发 resize / relayout / attach：不得抛 RuntimeError，且死引用应被清理。
        self.grid.resize(self.grid.width() + 20, self.grid.height() + 10)
        self.grid._relayout()
        self.grid._hide_cells_outside(set())
        self.grid.attach_surface("v1", dead)

        self.assertNotIn("v1", self.grid._surfaces)
        self.assertIn("v2", self.grid._surfaces)


