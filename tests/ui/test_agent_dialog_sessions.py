# -*- coding: utf-8 -*-
"""Agent 窗口左侧会话列表：切换会话只移动高亮；重命名与删除在会话的右键菜单里。"""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtGui import QContextMenuEvent
from PyQt5.QtWidgets import QApplication, QLabel, QMenu, QPushButton, QWidget

from bandscope.agent.sessions import Session, SessionStore
from bandscope.ui.agent_config import AgentConfig
from bandscope.ui.agent_dialog import AgentDialog
from tests.support.agent import MemoryStore

ORDER = ("最新", "第二", "第三", "最旧")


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


def titles(list_widget):
    return [list_widget.item(row).text() for row in range(list_widget.count())]


def feed_text(dialog):
    return "\n".join(label.text() for label in dialog.feed.findChildren(QLabel))


def right_click(dialog, pos):
    """Open the menu at one point of the session list the way the pointer does; None when none opens."""
    dialog.resize(1180, 760)
    QApplication.instance().processEvents()  # lay the list out without showing the window
    viewport = dialog.sessions.viewport()
    opened = []
    with patch.object(QMenu, "exec_", lambda self, *args: opened.append(self)):
        QApplication.sendEvent(viewport, QContextMenuEvent(QContextMenuEvent.Mouse, pos,
                                                           viewport.mapToGlobal(pos)))
    return opened[-1] if opened else None


def row_menu(dialog, row):
    item = dialog.sessions.item(row)
    return right_click(dialog, dialog.sessions.visualItemRect(item).center())


class AgentSessionListTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SessionStore(self.root / "sessions")
        self.config = AgentConfig(store=MemoryStore(), sessions=self.store)
        self.saved = [self._save(title, index) for index, title in enumerate(ORDER)]
        self.host = _Host(self.config)
        self.addCleanup(self.host.close)
        self.panel = panel = AgentDialog(self.host)
        self.addCleanup(panel.close)

    def _save(self, title, index):
        """写入一条带提问的会话；index 越小越新，存储顺序即最近更新在前。"""
        now = time.time()
        session = Session(title=title, created=now - 100 - index, updated=now - index)
        session.entries.append({"kind": "user", "text": f"{title}的问题"})
        self.store.save(session)
        return session

    def _menu(self, row):
        return row_menu(self.panel, row)

    def test_switching_keeps_the_stored_order_and_the_clicked_row(self):
        p = self.panel
        self.assertEqual(titles(p.sessions), list(ORDER))
        self.assertEqual(p.sessions.currentRow(), 0)
        p.sessions.setCurrentRow(2)
        self.assertEqual(p.current.title, "第三")
        self.assertEqual(titles(p.sessions), list(ORDER))
        self.assertEqual(p.sessions.currentRow(), 2)
        self.assertIn("第三的问题", feed_text(p))
        self.assertNotIn("最新的问题", feed_text(p))
        self.assertEqual([action.text() for action in self._menu(2).actions()], ["重命名", "导出…", "删除"])
        self.assertEqual(p.current.title, "第三")

    def test_switching_does_not_touch_the_stored_sessions(self):
        p = self.panel
        before = {session.id: self.store.load(session.id).updated for session in self.saved}
        p.sessions.setCurrentRow(3)
        p.sessions.setCurrentRow(1)
        self.assertEqual(p.current.title, "第二")
        after = {session.id: self.store.load(session.id).updated for session in self.saved}
        self.assertEqual(after, before)

    def test_new_session_is_listed_first_and_dropped_when_leaving_it(self):
        p = self.panel
        p.fresh.click()
        self.assertEqual(titles(p.sessions), ["新对话"] + list(ORDER))
        self.assertEqual(p.sessions.currentRow(), 0)
        self.assertIsNone(self._menu(0))  # 还没有保存的对话：没有可重命名或删除的对象
        p.sessions.setCurrentRow(3)
        self.assertEqual(p.current.title, "第三")
        self.assertEqual(titles(p.sessions), list(ORDER))
        self.assertEqual(p.sessions.currentRow(), 2)
        self.assertEqual([action.text() for action in self._menu(2).actions()], ["重命名", "导出…", "删除"])

    def test_search_keeps_the_stored_order(self):
        p = self.panel
        p.sessions.setCurrentRow(2)
        p.search.setText("第")
        self.assertEqual(titles(p.sessions), ["第二", "第三"])
        self.assertEqual(p.sessions.currentRow(), 1)

    def test_reopening_keeps_the_stored_order_and_the_current_row(self):
        p = self.panel
        p.sessions.setCurrentRow(2)
        p._reload_sessions()
        self.assertEqual(titles(p.sessions), list(ORDER))
        self.assertEqual(p.sessions.currentRow(), 2)
        self.assertEqual(p.current.title, "第三")

    def test_switching_keeps_the_scroll_position(self):
        p = self.panel
        for index in range(len(ORDER), 44):
            self._save(f"会话{index:02d}", index)
        p._reload_sessions()
        p.sessions.setFixedHeight(160)
        p.show()
        self.app.processEvents()
        bar = p.sessions.verticalScrollBar()
        self.assertGreater(bar.maximum(), 0)
        p.sessions.setCurrentRow(20)
        value = bar.value()
        self.assertGreater(value, 0)
        p.sessions.setCurrentRow(19)
        self.assertEqual(bar.value(), value)
        self.assertEqual(p.sessions.currentRow(), 19)
        self.assertEqual(p.current.title, p.sessions.item(19).text())

    def test_rename_and_delete_buttons_are_gone(self):
        p = self.panel
        buttons = [button.text() for button in p.findChildren(QPushButton)]
        self.assertNotIn("重命名", buttons)
        self.assertNotIn("删除", buttons)
        self.assertFalse(hasattr(p, "rename"))
        self.assertFalse(hasattr(p, "remove"))

    def test_right_click_renames_the_clicked_session_in_place(self):
        p = self.panel
        with patch("bandscope.ui.agent_dialog.QInputDialog.getText", return_value=("改过的名字", True)):
            self._menu(3).actions()[0].trigger()
        self.assertEqual(titles(p.sessions), ["最新", "第二", "第三", "改过的名字"])
        self.assertEqual(p.current.title, "最新")
        self.assertNotIn("改过的名字", feed_text(p))
        stored = self.store.load(self.saved[3].id)
        self.assertEqual((stored.title, stored.updated), ("改过的名字", self.saved[3].updated))

    def test_right_click_deletes_the_clicked_session_only(self):
        p = self.panel
        p.sessions.setCurrentRow(1)
        p._confirm = lambda text: False
        self._menu(3).actions()[2].trigger()
        self.assertEqual(len(titles(p.sessions)), 4)
        p._confirm = lambda text: True
        self._menu(3).actions()[2].trigger()
        self.assertEqual(titles(p.sessions), ["最新", "第二", "第三"])
        self.assertEqual(p.current.title, "第二")
        self.assertIsNone(self.store.load(self.saved[3].id))

    def test_right_click_on_empty_space_opens_nothing(self):
        p = self.panel
        p.resize(1180, 760)
        self.app.processEvents()
        bottom = p.sessions.viewport().rect().bottomLeft() + QPoint(4, -2)
        self.assertGreater(bottom.y(), 32 * len(ORDER))
        self.assertIsNone(right_click(p, bottom))


if __name__ == "__main__":
    unittest.main()
