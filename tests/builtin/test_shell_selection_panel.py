# -*- coding: utf-8 -*-
"""框选次栏定位回归：全局坐标定位、障碍避让、紧凑布局、让位延迟与异常不逃逸。

背景：次栏是顶层 ``Qt.Tool`` 浮窗，锚点按钮在另一个顶层 Tool 窗口里，两者互不为祖先。
``QWidget.mapTo(非祖先)`` 在本机 Qt 5.15.2 上直接访问违例中止进程（真实窗口复现与最小
探针已证实），所以这里既做行为断言，也用 AST 静态守护禁止再引入 mapTo / mapFrom。
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

from PyQt5.QtCore import QPoint, QRect
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QDialog, QWidget

from bandscope.contracts.ui import SlotContribution
from tests.builtin.test_shell_phase3_toolbar import (
    _Phase3ToolbarCase,
    _button_factory,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SHELL_SOURCES = (
    REPO_ROOT / "bandscope" / "builtin" / "shell" / "floating_toolbar.py",
    REPO_ROOT / "bandscope" / "builtin" / "shell" / "window.py",
)


def _ancestor_coordinate_calls(path: Path):
    """源码里对 mapTo / mapFrom 的真实调用（AST 解析，注释与文档字符串不算）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        (node.lineno, node.attr)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr in ("mapTo", "mapFrom")
    ]


class SelectionPanelPositioningTests(_Phase3ToolbarCase):
    def setUp(self):
        super().setUp()
        self._widgets = []
        self.addCleanup(self._close_widgets)
        self.activate(
            [
                SlotContribution(
                    item_id="anchor:sel.edc",
                    slot_id="canvas.selection_toolbar",
                    widget_factory=_button_factory("生成 EDC"),
                ),
                SlotContribution(
                    item_id="anchor:sel.slice_dos",
                    slot_id="canvas.selection_toolbar",
                    widget_factory=_button_factory("切片内强度积分"),
                ),
                SlotContribution(
                    item_id="anchor:sel.new_region",
                    slot_id="canvas.selection_toolbar",
                    widget_factory=_button_factory("新增框选范围"),
                ),
            ]
        )
        self.shell.refresh_slots()
        self.app.processEvents()
        self.panel = self.window.floating_selection_panel
        self.overlay = self.window.floating_toolbar_overlay

    def _close_widgets(self):
        for widget in reversed(self._widgets):
            try:
                widget.close()
                widget.deleteLater()
            except RuntimeError:
                continue
        self.app.processEvents()

    def _target(self, *, width=600, height=400):
        widget = QWidget()
        widget.resize(width, height)
        widget.move(100, 100)
        widget.show()
        self._widgets.append(widget)
        return widget

    def _anchor_in_other_window(self, target, *, local=(10, 40)):
        """锚点放在另一个顶层窗口里——与真实布局一致：锚点与视图互不为祖先。"""
        host = QWidget()
        host.resize(60, 300)
        origin = target.mapToGlobal(QPoint(0, 0))
        host.move(origin.x() + 300, origin.y())
        host.show()
        self._widgets.append(host)
        anchor = QWidget(host)
        anchor.setGeometry(local[0], local[1], 28, 26)
        anchor.show()
        self.app.processEvents()
        return anchor

    # -- 静态守护 ---------------------------------------------------------
    def test_shell_sources_never_call_map_to_or_map_from(self):
        for path in SHELL_SOURCES:
            with self.subTest(path=path.name):
                self.assertEqual(_ancestor_coordinate_calls(path), [])

    def test_shell_sources_queue_callbacks_through_defer(self):
        for path in SHELL_SOURCES:
            with self.subTest(path=path.name):
                source = path.read_text(encoding="utf-8")
                self.assertNotIn("QTimer.singleShot(0, self.", source)

    # -- 定位 -------------------------------------------------------------
    def test_panel_sits_left_of_anchor_in_another_top_level_window(self):
        target = self._target()
        anchor = self._anchor_in_other_window(target)
        self.panel.update_state(visible=True, target=target, anchor=anchor)
        self.assertIsNotNone(self.panel.last_local_position)
        target_origin = target.mapToGlobal(QPoint(0, 0))
        anchor_origin = anchor.mapToGlobal(QPoint(0, 0))
        anchor_local_x = anchor_origin.x() - target_origin.x()
        local_x, local_y = self.panel.last_local_position
        self.assertLessEqual(local_x + self.panel.width() + 8, anchor_local_x)
        self.assertGreaterEqual(local_x, 0)
        self.assertLessEqual(local_x + self.panel.width(), target.width())
        self.assertGreaterEqual(local_y, 0)
        self.assertLessEqual(local_y + self.panel.height(), target.height())

    def test_panel_avoids_visible_selection_popup(self):
        target = self._target()
        anchor = self._anchor_in_other_window(target)
        self.panel.update_state(visible=True, target=target, anchor=anchor)
        preferred = self.panel.last_local_position
        self.assertIsNotNone(preferred)
        popup = QWidget()
        popup.setObjectName("selection_box_popup")
        popup.resize(self.panel.width(), self.panel.height())
        popup.move(target.mapToGlobal(QPoint(preferred[0], preferred[1])))
        popup.show()
        self._widgets.append(popup)
        self.app.processEvents()
        self.panel.update_state(visible=True, target=target, anchor=anchor)
        placed = QRect(
            target.mapToGlobal(QPoint(*self.panel.last_local_position)),
            self.panel.size(),
        )
        self.assertFalse(placed.intersects(popup.geometry()))

    def test_panel_switches_to_compact_layout_when_target_is_short(self):
        target = self._target(height=40)
        anchor = self._anchor_in_other_window(target, local=(10, 4))
        self.panel.update_state(visible=True, target=target, anchor=anchor)
        self.assertTrue(self.panel._compact)
        self.assertEqual(self.panel._layout.spacing(), 0)

    def test_blocked_host_hides_panel_and_schedules_recheck(self):
        target = self._target()
        anchor = self._anchor_in_other_window(target)
        dialog = QDialog(self.window)
        dialog.show()
        self._widgets.append(dialog)
        self.app.processEvents()
        self.panel.update_state(visible=True, target=target, anchor=anchor)
        self.assertTrue(self.panel._visible_requested)
        self.assertTrue(self.panel._recheck_scheduled)
        self.assertFalse(self.panel.isVisible())

    def test_panel_stays_hidden_while_host_window_minimized(self):
        """最小化主窗口后，次栏不得被恢复定位重新显示到桌面上。"""
        target = self._target()
        anchor = self._anchor_in_other_window(target)
        self.panel.update_state(visible=True, target=target, anchor=anchor)
        before = self.panel.last_local_position
        self.assertIsNotNone(before)

        self.window.showMinimized()
        self.app.processEvents()
        QTest.qWait(20)
        self.app.processEvents()
        self.assertTrue(self.window.isMinimized())
        self.assertTrue(self.window.isVisible())

        other = self._target()
        other.move(500, 300)
        other_anchor = self._anchor_in_other_window(other)
        self.panel.update_state(visible=True, target=other, anchor=other_anchor)
        self.assertEqual(self.panel.last_local_position, before)

        self.window.showNormal()
        self.app.processEvents()
        QTest.qWait(20)
        self.app.processEvents()
        self.assertFalse(self.window.isMinimized())
        self.assertNotEqual(self.panel.last_local_position, before)

    def test_hidden_request_clears_pending_recheck(self):
        target = self._target()
        anchor = self._anchor_in_other_window(target)
        dialog = QDialog(self.window)
        dialog.show()
        self._widgets.append(dialog)
        self.app.processEvents()
        self.panel.update_state(visible=True, target=target, anchor=anchor)
        self.panel.update_state(visible=False, target=target, anchor=anchor)
        self.assertFalse(self.panel._visible_requested)
        self.assertFalse(self.panel._recheck_scheduled)

    # -- 异常不逃逸 -------------------------------------------------------
    def test_reposition_never_raises(self):
        def _boom():
            raise ValueError("boom")

        self.panel._reposition = _boom
        self.panel.reposition()
        self.overlay._reposition = _boom
        self.overlay.reposition()

    def test_window_sync_and_deferred_sync_never_raise(self):
        def _boom():
            raise ValueError("boom")

        self.window._sync_floating_toolbar = _boom
        self.window.sync_floating_toolbar()
        self.window._deferred_sync_floating_toolbar()


if __name__ == "__main__":
    unittest.main()
