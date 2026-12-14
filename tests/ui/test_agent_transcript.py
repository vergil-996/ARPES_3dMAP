# -*- coding: utf-8 -*-
"""Agent 对话记录：可复制文本的光标与选区、流式重绘保留选区、用户气泡宽度。"""
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtGui import QColor, QGuiApplication, QPalette, QTextCursor
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

from bandscope.agent.sessions import SessionStore
from bandscope.ui import theme
from bandscope.ui.agent_common import _Markdown, _bubble, _mono
from bandscope.ui.agent_config import AgentConfig
from bandscope.ui.agent_dialog import AgentDialog
from tests.support.agent import MemoryStore

#: 短消息、多行消息与超过最大宽度的消息。
BUBBLES = ("你好", "好的", "你好世界", "hi\n第二行",
           "这是一段大约二十个字的消息用来检查最后会不会多折一行", "这一段消息超过了气泡的最大宽度，" * 6)


class _NoSources:
    """没有打开任何数据源：Agent 窗口只需要可迭代的列表与活动标识。"""

    active_id = None

    def __iter__(self):
        return iter(())


class _Host(QWidget):
    """Agent 窗口的宿主替身：只给配置与数据源列表，不启动主窗口。"""

    def __init__(self, config):
        super().__init__()
        self.agent_config = config
        self.source_manager = _NoSources()


def _scaled(style, factor):
    """把样式表里的 px 放大 factor 倍：模拟高 DPI 下样式表长度的缩放。"""
    return re.sub(r"(-?\d+(?:\.\d+)?)px",
                  lambda match: f"{round(float(match.group(1)) * factor)}px", style)


class _ScaledLabel(QLabel):
    """样式表长度按 1.5 倍解析的标签；离屏环境的逻辑 DPI 固定为 96，无法用环境变量触发真实缩放。"""

    def setStyleSheet(self, style):
        super().setStyleSheet(_scaled(style, 1.5))


def _select(widget, start, end):
    cursor = widget.textCursor()
    cursor.setPosition(start)
    cursor.setPosition(end, QTextCursor.KeepAnchor)
    widget.setTextCursor(cursor)


class TranscriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        # 应用样式表决定了选区的默认颜色，测试需要在真实样式下进行；结束后恢复原样。
        cls._theme = theme.current_theme()
        cls._style = cls.app.styleSheet()
        cls._palette = QPalette(cls.app.palette())
        cls._font = cls.app.font()
        theme.apply_app_font()
        theme.apply_application_style()

    @classmethod
    def tearDownClass(cls):
        if theme.current_theme() != cls._theme:
            theme.set_theme(cls._theme)
        cls.app.setFont(cls._font)
        cls.app.setStyleSheet(cls._style)
        cls.app.setPalette(cls._palette)

    def _reply(self, text="see [link](https://example.com) and text"):
        widget = _Markdown()
        widget.setOpenLinks(False)  # 点击链接只发信号，测试里不能真的打开浏览器
        widget.text = text
        widget.resize(400, 60)
        widget.show()
        widget.render()
        self.app.processEvents()
        self.addCleanup(widget.hide)
        return widget

    def _link_point(self, widget):
        hits = [x for x in range(0, widget.viewport().width(), 2) if widget.anchorAt(QPoint(x, 8))]
        self.assertTrue(hits, "回复里应当有一个可悬停的链接")
        return QPoint((hits[0] + hits[-1]) // 2, 8)

    def _bubble_label(self, text):
        holder = _bubble(text)
        feed = QWidget()
        layout = QVBoxLayout(feed)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(holder)
        layout.addStretch(1)  # 与真实对话区一样：气泡只占自然高度
        feed.resize(600, 300)
        feed.show()
        self.app.processEvents()
        self.addCleanup(feed.hide)
        return holder.findChild(QLabel)

    def _assert_bubble_fits(self, text):
        label = self._bubble_label(text)
        self.assertEqual(label.cursor().shape(), Qt.IBeamCursor)
        self.assertEqual(label.width(), min(440, label.sizeHint().width()))
        if label.sizeHint().width() <= 440:
            # 没有折行：高度等于不折行时的自然高度。
            self.assertEqual(label.height(), label.sizeHint().height())

    def test_reply_shows_the_i_beam_and_keeps_it_around_links_and_focus_changes(self):
        widget = self._reply()
        viewport = widget.viewport()
        link = self._link_point(widget)
        plain = QPoint(viewport.width() - 10, link.y())
        shapes = []
        for point in (plain, link, plain):
            QTest.mouseMove(viewport, point)
            self.app.processEvents()
            shapes.append(viewport.cursor().shape())
        widget.setFocus()
        self.app.processEvents()
        widget.clearFocus()
        self.app.processEvents()
        shapes.append(viewport.cursor().shape())
        QTest.mouseMove(viewport, link)
        self.app.processEvents()
        QTest.mouseClick(viewport, Qt.LeftButton, Qt.NoModifier, link)
        self.app.processEvents()
        shapes.append(viewport.cursor().shape())
        QTest.mouseMove(viewport, plain)
        self.app.processEvents()
        shapes.append(viewport.cursor().shape())
        self.assertEqual(shapes, [Qt.IBeamCursor, Qt.PointingHandCursor, Qt.IBeamCursor,
                                  Qt.IBeamCursor, Qt.PointingHandCursor, Qt.IBeamCursor])

    def test_reply_and_tool_details_select_with_the_theme_highlight(self):
        reply = self._reply("hello")
        details = _mono("tool detail")
        holder = _bubble("你好")
        self.addCleanup(holder.deleteLater)
        bubble = holder.findChild(QLabel)
        # 应用样式表给文本控件的选区是 BG_4；这里要的必须是与它不同的高亮色。
        self.assertNotEqual(QColor(theme.ACCENT), QColor(theme.BG_4))
        for widget in (reply, details, bubble):
            self.assertEqual(widget.palette().color(QPalette.Highlight), QColor(theme.ACCENT))
            self.assertEqual(widget.palette().color(QPalette.HighlightedText), QColor(theme.ACCENT_ON))

    def test_selection_colours_follow_the_theme(self):
        reply = self._reply("hello")
        details = _mono("tool detail")
        self.addCleanup(theme.set_theme, theme.current_theme())
        theme.set_theme("dark")
        self.assertNotEqual(QColor(theme.ACCENT), QColor(theme.BG_4))
        for widget in (reply, details):
            self.assertEqual(widget.palette().color(QPalette.Highlight), QColor(theme.ACCENT))
            self.assertEqual(widget.palette().color(QPalette.HighlightedText), QColor(theme.ACCENT_ON))

    def test_selection_survives_a_streaming_refresh(self):
        widget = self._reply("hello world this is a model answer")
        _select(widget, 0, 5)
        self.assertEqual(widget.textCursor().selectedText(), "hello")
        widget.text += " and more text arrives"
        widget.render()
        self.assertEqual(widget.textCursor().selectedText(), "hello")
        QGuiApplication.clipboard().clear()
        widget.copy()
        self.assertEqual(QGuiApplication.clipboard().text(), "hello")
        # 没有选区时重绘也不能凭空造出一个选区。
        cursor = widget.textCursor()
        cursor.clearSelection()
        widget.setTextCursor(cursor)
        widget.text += " again"
        widget.render()
        self.assertFalse(widget.textCursor().hasSelection())

    def test_bubble_hugs_its_natural_width(self):
        for text in BUBBLES:
            with self.subTest(text=text):
                self._assert_bubble_fits(text)

    def test_bubble_stays_unwrapped_when_the_stylesheet_lengths_scale(self):
        style = self.app.styleSheet()
        self.addCleanup(self.app.setStyleSheet, style)
        self.app.setStyleSheet(_scaled(style, 1.5))
        with patch("bandscope.ui.agent_common.QLabel", _ScaledLabel):
            for text in BUBBLES:
                with self.subTest(text=text):
                    self._assert_bubble_fits(text)


class StreamingFollowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = AgentConfig(store=MemoryStore(), sessions=SessionStore(Path(tmp.name) / "sessions"))
        self.host = _Host(self.config)
        self.addCleanup(self.host.close)
        self.panel = panel = AgentDialog(self.host)
        self.addCleanup(panel.close)

    def test_a_selection_in_a_streaming_reply_is_not_scrolled_away(self):
        panel = self.panel
        panel.resize(1180, 420)
        panel.show()
        self.app.processEvents()
        for index in range(12):
            panel._record({"kind": "assistant", "text": f"第 {index} 段回复，用来把对话区撑到出现滚动条。" * 3})
        entry = {"kind": "assistant", "text": "hello world this is a model answer"}
        reply = panel._record(entry)
        panel._live.append((reply, entry))
        panel.feed.updateGeometry()  # 让滚动区按内容重新定高
        self.app.processEvents()
        bar = panel.scroll.verticalScrollBar()
        self.assertGreater(bar.maximum(), 0)
        calls = []
        panel._to_end = lambda: calls.append(True)
        bar.setValue(0)
        _select(reply, 0, 5)
        reply.text += " and more text arrives"
        panel._dirty.append(reply)
        panel._flush()
        self.assertEqual(panel._dirty, [])
        self.assertEqual(reply.textCursor().selectedText(), "hello")
        panel._follow = True
        panel._follow_range(0, bar.maximum())
        self.app.processEvents()
        self.assertEqual(calls, [])
        self.assertEqual(bar.value(), 0)
        # 选区取消后，视图重新跟随新内容。
        cursor = reply.textCursor()
        cursor.clearSelection()
        reply.setTextCursor(cursor)
        reply.text += " again"
        panel._dirty.append(reply)
        panel._flush()
        panel._follow_range(0, bar.maximum())
        self.app.processEvents()
        self.assertEqual(calls, [True])
        self.assertEqual(bar.value(), bar.maximum())


if __name__ == "__main__":
    unittest.main()
