"""The offscreen self-test driver must act on the intended copy of a control."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication, QLineEdit, QPushButton

from bandscope.kernel.selftest_runner import SelftestDriver


class SelftestWidgetTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.driver = SelftestDriver(None, plugin_id="lab.controls")
        self.widgets = []
        self.hits = []
        # Only make iteration order deterministic. QWidget state and signals are real.
        ordered = SimpleNamespace(allWidgets=lambda: list(self.widgets))
        self.enterContext(patch.object(self.driver, "_ensure_app", return_value=ordered))

    def tearDown(self):
        for widget in self.widgets:
            widget.close()
            widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def control(self, name, *, field=False, visible=False, enabled=True):
        widget = QLineEdit() if field else QPushButton("Save table")
        if not field:
            widget.clicked.connect(lambda: self.hits.append(widget))
        widget.setObjectName(name)
        widget.setEnabled(enabled)
        widget.setVisible(visible)
        self.widgets.append(widget)
        return widget

    def test_a_hidden_copy_cannot_steal_the_click_or_the_input(self):
        old = self.control("export", enabled=False)
        hidden = self.control("name", field=True)
        current = self.control("export", visible=True)
        field = self.control("name", field=True, visible=True)
        for index in range(2):
            self.assertTrue(self.driver.click_widget("export"))
            self.assertTrue(self.driver.set_control_value("name", index))
            self.assertEqual(field.text(), str(index))
            self.assertEqual(hidden.text(), "")
            old.setEnabled(True)
            self.widgets.reverse()
        self.assertEqual(self.hits, [current, current])

    def test_disabled_and_blank_targets_are_never_reported_as_success(self):
        self.control("export", visible=True, enabled=False)
        field = self.control("name", field=True, enabled=False)
        self.control("", visible=True)
        self.assertFalse(self.driver.click_widget("export"))
        self.control("export")
        self.assertFalse(self.driver.click_widget("export"))
        self.assertFalse(self.driver.set_control_value("name", "changed"))
        self.assertFalse(self.driver.click_widget(""))
        self.assertFalse(self.driver.click_widget("   "))
        self.assertFalse(self.driver.set_control_value("", "changed"))
        self.assertEqual(field.text(), "")
        self.assertEqual(self.hits, [])

    def test_duplicate_visible_controls_require_a_unique_target(self):
        first = self.control("export", visible=True)
        self.control("export", visible=True)
        self.control("name", field=True, visible=True)
        self.control("name", field=True, visible=True)
        self.assertFalse(self.driver.click_widget("export"))
        self.assertFalse(self.driver.click_widget("Save table"))
        self.assertFalse(self.driver.set_control_value("name", "ambiguous"))
        self.assertEqual(self.hits, [])
        first.setObjectName("specific")
        self.assertTrue(self.driver.click_widget("specific"))
        self.assertEqual(self.hits, [first])

    def test_offscreen_hidden_fallback_requires_one_enabled_candidate(self):
        button = self.control("export")
        field = self.control("name", field=True)
        self.assertTrue(self.driver.click_widget("Save table"))
        self.assertTrue(self.driver.set_control_value("name", 5))
        self.assertEqual(field.text(), "5")
        self.control("export")
        self.control("name", field=True)
        self.assertFalse(self.driver.click_widget("export"))
        self.assertFalse(self.driver.set_control_value("name", "wrong"))
        self.assertEqual(self.hits, [button])
        self.assertEqual(field.text(), "5")
