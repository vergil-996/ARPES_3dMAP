# -*- coding: utf-8 -*-
"""画布浮窗让位规则：哪些顶层窗口会挡住浮窗。"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import sip
from PyQt5.QtCore import QEvent, Qt
from PyQt5.QtWidgets import QApplication, QDialog, QLabel, QMenu, QWidget

from bandscope.ui.floating_layer import (
    blocking_windows,
    defer,
    foreign_windows,
    is_layer_event,
    is_layer_window,
    is_owned_by,
    layer_blocked,
)


class FloatingLayerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.host = QWidget()
        self.addCleanup(self.host.deleteLater)

    def test_layer_windows_are_not_foreign(self):
        for flags in (Qt.Tool, Qt.ToolTip, Qt.Popup):
            with self.subTest(flags=flags):
                window = QWidget(self.host, flags)
                self.addCleanup(window.deleteLater)
                self.assertTrue(is_layer_window(window))
        self.assertFalse(is_layer_window(self.host))
        self.assertFalse(is_layer_window(QDialog(self.host)))
        self.assertFalse(is_layer_window(None))

    def test_ownership_follows_the_parent_chain(self):
        dialog = QDialog(self.host)
        nested = QDialog(dialog)
        self.addCleanup(nested.deleteLater)
        self.assertTrue(is_owned_by(dialog, self.host))
        self.assertTrue(is_owned_by(nested, self.host))
        self.assertFalse(is_owned_by(QDialog(), self.host))
        self.assertFalse(is_owned_by(dialog, None))

    def test_visible_owned_dialog_blocks_and_hidden_one_does_not(self):
        self.assertFalse(layer_blocked(self.host))
        dialog = QDialog(self.host)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        self.assertTrue(layer_blocked(self.host))
        self.assertEqual(foreign_windows(self.host), (dialog,))
        dialog.hide()
        self.assertFalse(layer_blocked(self.host))

    def test_unowned_and_layer_windows_do_not_block(self):
        other = QDialog()
        self.addCleanup(other.deleteLater)
        other.show()
        tool = QWidget(self.host, Qt.Tool | Qt.FramelessWindowHint)
        self.addCleanup(tool.deleteLater)
        tool.show()
        self.assertEqual(foreign_windows(self.host), ())
        self.assertFalse(layer_blocked(self.host))

    def test_modal_dialog_blocks_even_without_an_owner(self):
        modal = QDialog()
        modal.setModal(True)
        self.addCleanup(modal.deleteLater)
        modal.show()
        self.assertTrue(layer_blocked(self.host))
        self.assertIn(modal, blocking_windows(self.host))
        modal.close()

    def test_popup_menu_does_not_block(self):
        menu = QMenu(self.host)
        menu.addAction("x")
        self.addCleanup(menu.deleteLater)
        menu.popup(self.host.mapToGlobal(self.host.rect().center()))
        self.assertFalse(layer_blocked(self.host))
        menu.close()

    def test_layer_events_are_top_level_window_changes_only(self):
        child = QLabel(self.host)
        self.assertTrue(is_layer_event(self.host, QEvent(QEvent.Show)))
        self.assertTrue(is_layer_event(self.host, QEvent(QEvent.WindowActivate)))
        self.assertFalse(is_layer_event(child, QEvent(QEvent.Show)))
        self.assertFalse(is_layer_event(self.host, QEvent(QEvent.Resize)))
        self.assertFalse(is_layer_event(object(), QEvent(QEvent.Show)))

    def test_defer_runs_for_a_live_owner_and_skips_a_destroyed_one(self):
        calls = []
        owner = QWidget()
        defer(owner, 0, lambda: calls.append("live"))
        for _ in range(3):
            QApplication.processEvents()
        self.assertEqual(calls, ["live"])

        # 延迟回调执行前对象已销毁：必须跳过，不能抛异常（会被 PyQt 转成 qFatal）。
        destroyed = QWidget()
        defer(destroyed, 0, lambda: calls.append("destroyed"))
        sip.delete(destroyed)
        for _ in range(3):
            QApplication.processEvents()
        self.assertEqual(calls, ["live"])


if __name__ == "__main__":
    unittest.main()
