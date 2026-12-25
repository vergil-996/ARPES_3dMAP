# -*- coding: utf-8 -*-
"""按钮型控件聚焦框屏蔽样式的回归测试。"""
import unittest

from PyQt5.QtGui import QPainter, QPixmap
from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QLabel, QLineEdit, QProxyStyle, QPushButton,
    QRadioButton, QStyle, QStyleOptionFocusRect, QToolButton, QWidget,
)

import bandscope.ui.theme as theme
from bandscope.ui.focus_style import (
    NoButtonFocusRectStyle, install_no_button_focus_rect, suppresses_focus_rect,
)


class _RecordingStyle(QProxyStyle):
    """记录真正落到基础样式上的图元绘制。"""

    def __init__(self):
        super().__init__()
        self.elements = []

    def drawPrimitive(self, element, option, painter, widget=None):
        self.elements.append(element)
        super().drawPrimitive(element, option, painter, widget)


class FocusRectSuppressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_button_like_widgets_are_suppressed(self):
        for widget in (QPushButton(), QToolButton(), QCheckBox(), QRadioButton()):
            self.addCleanup(widget.deleteLater)
            self.assertTrue(
                suppresses_focus_rect(QStyle.PE_FrameFocusRect, widget),
                msg=type(widget).__name__,
            )

    def test_other_widgets_and_other_elements_are_untouched(self):
        for widget in (QLineEdit(), QLabel(), QWidget(), None):
            self.assertFalse(
                suppresses_focus_rect(QStyle.PE_FrameFocusRect, widget),
                msg=type(widget).__name__,
            )
        button = QPushButton()
        self.addCleanup(button.deleteLater)
        self.assertFalse(suppresses_focus_rect(QStyle.PE_PanelButtonCommand, button))

    def test_base_style_is_not_called_for_button_focus_rect(self):
        recording = _RecordingStyle()
        style = NoButtonFocusRectStyle(recording)
        pixmap = QPixmap(32, 32)
        painter = QPainter(pixmap)
        option = QStyleOptionFocusRect()

        button = QPushButton()
        self.addCleanup(button.deleteLater)
        style.drawPrimitive(QStyle.PE_FrameFocusRect, option, painter, button)
        self.assertEqual(recording.elements, [])

        line_edit = QLineEdit()
        self.addCleanup(line_edit.deleteLater)
        style.drawPrimitive(QStyle.PE_FrameFocusRect, option, painter, line_edit)
        self.assertEqual(recording.elements, [QStyle.PE_FrameFocusRect])
        painter.end()


class FocusRectInstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_applying_application_style_installs_proxy_once(self):
        theme.apply_application_style()
        self.assertFalse(install_no_button_focus_rect(self.app))
        self.assertFalse(install_no_button_focus_rect(self.app))
        self.assertTrue(self.app.property("bsNoButtonFocusRect"))

    def test_repeated_theme_switch_keeps_single_proxy(self):
        theme.set_theme("dark")
        theme.set_theme("light")
        theme.set_theme("dark")
        self.assertFalse(install_no_button_focus_rect(self.app))

    def test_button_qss_no_longer_draws_focus_border(self):
        for qss in (
            theme.action_button_qss("primary"),
            theme.action_button_qss("secondary"),
            theme.action_button_qss("quiet"),
            theme.action_button_qss("danger"),
            theme.tool_button_qss("quiet"),
            theme.tool_button_qss("primary", raised=True),
        ):
            self.assertNotIn(":focus", qss)


if __name__ == "__main__":
    unittest.main()
