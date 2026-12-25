# -*- coding: utf-8 -*-
"""输出色带区间滑条的拖动保护：拖动期间不下发显示更新，松手提交一次。"""
from __future__ import annotations

import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.display_controls.widgets import LevelsCard


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def _drag_to(widget, position) -> None:
    event = QMouseEvent(
        QEvent.MouseMove, QPointF(position), Qt.NoButton, Qt.LeftButton, Qt.NoModifier,
    )
    QApplication.sendEvent(widget, event)


class _FakeService:
    """只记录显示控制服务调用的最小替身。"""

    def __init__(self) -> None:
        self.active_page_id = "p-1"
        self.range_calls = []
        self.level_calls = []
        self._listeners = []

    def add_listener(self, callback) -> None:
        self._listeners.append(callback)

    def remove_listener(self, callback) -> None:
        if callback in self._listeners:
            self._listeners.remove(callback)

    def display_style(self, page_id):
        return {"levels": (0.0, 50.0, 100.0), "colormap_range": (0.0, 1.0)}

    def colormap(self, page_id):
        return "magma"

    def display_target(self, page_id):
        return None

    def histogram(self, page_id):
        return None

    def set_colormap_range(self, page_id, low, high, *, quality="exact", cause="", display_only=False):
        self.range_calls.append(
            (str(page_id), float(low), float(high), str(quality), str(cause), bool(display_only))
        )
        return {}

    def set_levels(self, page_id, low, gray, high, *, quality="exact", cause="", display_only=False):
        self.level_calls.append(
            (str(page_id), float(low), float(gray), float(high), str(quality), str(cause))
        )
        return {}


class RangeDragGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _ensure_app()

    def make_card(self):
        service = _FakeService()
        card = LevelsCard(None, service=service)
        card.resize(320, 460)
        card.show()
        self.addCleanup(card.close)
        self.addCleanup(card.deleteLater)
        card.bind_page("p-1")
        QApplication.processEvents()
        return card, service

    def _handle_point(self, editor, name):
        x = int(round(editor._handle_positions()[name]))
        y = int(round(editor._handle_center_y()))
        return QPoint(x, y)

    def test_range_drag_does_not_dispatch_until_release(self):
        card, service = self.make_card()
        editor = card.colormap_range_editor
        start = self._handle_point(editor, "cmap_low")
        QTest.mousePress(editor, Qt.LeftButton, pos=start)
        for offset in (20, 60, 120):
            _drag_to(editor, QPoint(start.x() + offset, start.y()))
        QApplication.processEvents()
        self.assertEqual(service.range_calls, [])
        self.assertGreater(editor.cmap_low.value(), 0)
        QTest.mouseRelease(editor, Qt.LeftButton, pos=QPoint(start.x() + 120, start.y()))
        QApplication.processEvents()
        self.assertEqual(len(service.range_calls), 1)
        page_id, low, high, quality, cause, display_only = service.range_calls[0]
        self.assertEqual(page_id, "p-1")
        self.assertAlmostEqual(low, editor.cmap_low.value() / 1000.0, places=6)
        self.assertAlmostEqual(high, editor.cmap_high.value() / 1000.0, places=6)
        self.assertEqual(quality, "exact")
        self.assertEqual(cause, "colormap_range")
        self.assertTrue(display_only)

    def test_range_keyboard_change_still_applies_immediately(self):
        card, service = self.make_card()
        editor = card.colormap_range_editor
        editor.setFocus()
        editor._active_name = "cmap_low"
        QTest.keyClick(editor, Qt.Key_Right)
        QApplication.processEvents()
        self.assertGreaterEqual(len(service.range_calls), 1)

    def test_input_levels_still_preview_while_dragging(self):
        card, service = self.make_card()
        editor = card.levels_editor
        start = self._handle_point(editor, "gray")
        QTest.mousePress(editor, Qt.LeftButton, pos=start)
        _drag_to(editor, QPoint(start.x() + 30, start.y()))
        QApplication.processEvents()
        self.assertGreaterEqual(len(service.level_calls), 1)
        QTest.mouseRelease(editor, Qt.LeftButton, pos=QPoint(start.x() + 30, start.y()))
        QApplication.processEvents()


if __name__ == "__main__":
    unittest.main()