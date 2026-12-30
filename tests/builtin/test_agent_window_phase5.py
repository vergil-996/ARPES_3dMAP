# -*- coding: utf-8 -*-
"""Phase 5 Agent 恢复验收（G6-001..G6-029，离屏 + 合成数据 + 确定性替身）。

复用 tests.builtin.test_agent_parity2.Parity2Case 的隔离 KernelRuntime 夹具：
- 不访问真实凭据管理器、真实模型或网络；
- 模型响应由可控离线替身 transport 提供；
- 每个条目独立用例，失败时可直接定位。
"""
from __future__ import annotations

import os
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5 import QtCore, QtGui, QtWidgets

from bandscope.builtin.agent.config import AgentConfig
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.dialog import AgentDialog, POLICY_WARNING
from bandscope.builtin.agent.tools import Rejected
from bandscope.builtin.agent.widgets import ChipWidget, ContextRing

from tests.builtin.test_agent_parity2 import Parity2Case


class Phase5AgentCase(Parity2Case):
    def make_dialog(self, *, show: bool = True) -> AgentDialog:
        dialog = AgentDialog(self.ar)
        self.addCleanup(self._close_dialog, dialog)
        if show:
            dialog.show()
            self.app.processEvents()
        return dialog

    @staticmethod
    def _close_dialog(dialog):
        try:
            dialog.close()
            dialog.deleteLater()
            QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
        except Exception:
            pass
        try:
            QtWidgets.QApplication.processEvents()
        except Exception:
            pass

    def seed_sessions(self, titles, *, entries=None, tokens=0, task=None):
        now = time.time()
        seeded = []
        for index, title in enumerate(titles):
            session = self.ar.create_session(title, persist=False, activate=False)
            session.updated = now + 1000 - index
            session.tokens = tokens
            if entries:
                for entry in entries(title, index) if callable(entries) else entries:
                    session.entries.append(dict(entry))
            if task is not None:
                session.task = dict(task)
            self.ar.sessions_store.save(session)
            seeded.append(session)
        return seeded

    @staticmethod
    def tool_entry(name, *, call_id="", ok=True, origin="agent", duration=None, summary="完成",
                   time_value=1000.0, result=None):
        entry = {
            "kind": "tool", "name": name, "args": {"probe": name},
            "result": result if result is not None else {"ok": ok},
            "summary": summary, "origin": origin, "time": time_value,
        }
        if call_id:
            entry["call_id"] = call_id
        if duration is not None:
            entry["duration"] = duration
        return entry


class WindowLayoutSessionTests(Phase5AgentCase):
    def test_language_switch_relabels_agent_settings_without_reloading_draft(self):
        from bandscope.builtin.agent.settings import AgentSettingsPage
        from bandscope.core import i18n
        from bandscope.ui.i18n import refresh_windows

        page = AgentSettingsPage(runtime=self.ar)
        self.addCleanup(page.deleteLater)
        page.key_edit.setText("synthetic-draft")
        page.cap_tool_calling.toggle()
        checked = page.cap_tool_calling.isChecked()
        initial = i18n.language_preference()
        self.assertTrue(page._cap_dirty)
        try:
            for code in ("en", "de", "zh"):
                i18n.set_language(code)
                refresh_windows()
                for label in (page.cap_toggle, page.provider_details, page.cap_summary_label):
                    if code == "zh":
                        self.assertRegex(label.text(), "[一-龥]")
                    else:
                        self.assertNotRegex(label.text(), "[一-龥]")
                self.assertIn("api.deepseek.com", page.provider_details.text())
                self.assertEqual(page.key_edit.text(), "synthetic-draft")
                self.assertEqual(page.cap_tool_calling.isChecked(), checked)
                self.assertTrue(page._cap_dirty)
        finally:
            i18n.set_language(initial)
            refresh_windows()

    def test_language_switch_keeps_chat_input_answer_options_and_task_identity(self):
        from bandscope.core import i18n
        from bandscope.ui.i18n import refresh_windows

        initial = i18n.language_preference()
        self.addCleanup(i18n.set_language, initial)
        ctrl, requests = self.controller([{"calls": [("q", "ask_user", {
            "questions": [{"id": "q1", "prompt": "导出", "context": "保存",
                           "selection": "single", "allow_text": True,
                           "options": [{"id": "a", "label": "暂停", "reason": "终止", "recommended": True},
                                       {"id": "b", "label": "停止", "reason": "取消", "recommended": False}]}]
        })]}])
        ctrl.send("保存")
        self.assertEqual(ctrl.wait_idle(5), "waiting_question")
        task_id = ctrl.task.id
        dialog = self.make_dialog()
        dialog.prompt.setPlainText("确认")
        option = dialog.findChild(QtWidgets.QRadioButton, "agent_option_q1_a")
        self.assertIsNotNone(option)
        option.setChecked(True)
        try:
            for code, button, mode in (("en", "New chat", "Analysis ▾"),
                                       ("de", "Neuer Chat", "Analyse ▾"),
                                       ("zh", "新建会话", "处理分析 ▾")):
                i18n.set_language(code)
                refresh_windows()
                self.app.processEvents()
                self.assertEqual(dialog.fresh.text(), button)
                self.assertEqual(dialog.work_bubble.text(), mode)
                self.assertEqual(dialog.prompt.toPlainText(), "确认")
                self.assertEqual(dialog.findChild(QtWidgets.QLabel, "agent_message_user").text(), "保存")
                self.assertEqual(option.text(), "暂停")
                self.assertTrue(option.isChecked())
                self.assertEqual(ctrl.task.id, task_id)
                self.assertEqual(ctrl.state, "waiting_question")
                self.assertEqual(len(requests), 1)
        finally:
            i18n.set_language(initial)
            refresh_windows()

    def test_g6_001_005_layout_three_panes_and_no_delete_or_duplicate_new(self):
        dialog = self.make_dialog()
        sidebar = dialog.findChild(QtWidgets.QWidget, "agentSidebar")
        self.assertIsNotNone(sidebar)
        self.assertEqual(sidebar.width(), 236)
        center = dialog.composer.parentWidget()
        self.assertGreaterEqual(center.minimumWidth(), 320)
        self.assertIs(dialog.tool_panel.parentWidget(), dialog)
        self.assertEqual(dialog.tool_panel.width(), 330)
        self.assertFalse(dialog.tool_panel.isVisible())
        self.assertFalse(dialog.mcp_row.isVisible())
        # 工作模式气泡与数据源气泡在输入框上方；composer 内含输入框与芯片行。
        bubble_y = dialog.work_bubble.mapTo(dialog, QtCore.QPoint(0, 0)).y()
        input_y = dialog.input.mapTo(dialog, QtCore.QPoint(0, 0)).y()
        self.assertLess(bubble_y, input_y)
        self.assertIs(dialog.source_bubble.parentWidget(), dialog.composer.parentWidget())
        self.assertIs(dialog.chips_row.parentWidget(), dialog.composer)
        self.assertGreaterEqual(dialog.composer.layout().indexOf(dialog.input), 0)
        # 恢复条位于对话流下方、输入框上方（按中间列布局顺序判定）。
        center_layout = center.layout()
        self.assertLess(center_layout.indexOf(dialog.feed_scroll),
                        center_layout.indexOf(dialog.restore_bar))
        self.assertLess(center_layout.indexOf(dialog.restore_bar),
                        center_layout.indexOf(dialog.composer))
        # 左栏没有删除/重命名按钮，新建会话入口只有一处（G6-005）。
        buttons = [button.text() for button in dialog.findChildren(QtWidgets.QPushButton)]
        self.assertNotIn("删除", buttons)
        self.assertNotIn("重命名", buttons)
        self.assertEqual(buttons.count("新建会话"), 1)
        self.assertFalse(hasattr(dialog, "rename"))
        self.assertFalse(hasattr(dialog, "remove"))

    def test_sidebar_collapse_expand_shortcut_and_focus(self):
        dialog = self.make_dialog()
        dialog.resize(1180, 760)
        self.app.processEvents()
        sidebar = dialog.findChild(QtWidgets.QFrame, "agentSidebar")
        center = dialog.composer.parentWidget()
        self.assertIsNotNone(sidebar)
        self.assertFalse(dialog.is_sidebar_collapsed())
        self.assertTrue(sidebar.isVisible())
        self.assertEqual(sidebar.width(), 236)
        self.assertTrue(dialog.sidebar_toggle.isVisible())
        self.assertEqual(dialog.sidebar_toggle.focusPolicy(), QtCore.Qt.NoFocus)
        self.assertFalse(dialog.sidebar_toggle.icon().isNull())
        self.assertFalse(dialog.sidebar_toggle.has_badge())
        self.assertIn("收起侧边栏", dialog.sidebar_toggle.toolTip())
        expanded_center_width = center.width()

        # 聚焦搜索框后点击折叠：侧边栏隐藏、对话列扩宽、焦点转回输入框。
        dialog.search.setFocus()
        self.app.processEvents()
        dialog.sidebar_toggle.click()
        self.app.processEvents()
        self.assertTrue(dialog.is_sidebar_collapsed())
        self.assertFalse(sidebar.isVisible())
        self.assertGreaterEqual(center.width(), expanded_center_width + 200)
        self.assertIn("展开侧边栏", dialog.sidebar_toggle.toolTip())
        self.assertEqual(dialog.sidebar_toggle.accessibleName(), "展开侧边栏")
        self.assertIs(QtWidgets.QApplication.focusWidget(), dialog.input)
        self.assertFalse(dialog.sidebar_toggle.hasFocus())

        # 点击展开时同样不会把焦点抢到切换按钮上。
        dialog.sidebar_toggle.click()
        self.app.processEvents()
        self.assertFalse(dialog.is_sidebar_collapsed())
        self.assertTrue(sidebar.isVisible())
        self.assertEqual(sidebar.width(), 236)
        self.assertFalse(dialog.sidebar_toggle.hasFocus())
        self.assertIs(QtWidgets.QApplication.focusWidget(), dialog.input)

        # Ctrl+B 快捷键可再次收起与展开。
        dialog._sidebar_shortcut.activated.emit()
        self.app.processEvents()
        self.assertTrue(dialog.is_sidebar_collapsed())
        self.assertFalse(sidebar.isVisible())
        self.assertIn("展开侧边栏", dialog.sidebar_toggle.toolTip())

        dialog._sidebar_shortcut.activated.emit()
        self.app.processEvents()
        self.assertFalse(dialog.is_sidebar_collapsed())
        self.assertTrue(sidebar.isVisible())
        self.assertEqual(sidebar.width(), 236)
        self.assertIn("收起侧边栏", dialog.sidebar_toggle.toolTip())

    def test_sidebar_collapse_persistence_and_narrow_geometry_restore(self):
        dialog = self.make_dialog()
        dialog.sidebar_toggle.click()
        self.app.processEvents()
        dialog.resize(420, 700)
        self.app.processEvents()
        dialog._save_geometry()
        self.assertTrue(self.ar.settings.get("agent/sidebar_collapsed", False))
        dialog.close()
        self.app.processEvents()

        reopened = self.make_dialog()
        reopened.show()
        self.app.processEvents()
        sidebar = reopened.findChild(QtWidgets.QFrame, "agentSidebar")
        self.assertTrue(reopened.is_sidebar_collapsed())
        self.assertFalse(sidebar.isVisible())
        self.assertLessEqual(reopened.width(), 440)

    def test_sidebar_collapse_attention_badge_and_theme(self):
        from bandscope.ui import theme

        current, background = self.seed_sessions(["当前会话", "后台会话"])
        dialog = self.make_dialog()
        self.assertTrue(dialog._select_session(current.id))
        self.app.processEvents()

        # 标记后台会话未读：展开态下不亮角标，折叠态下亮角标。
        self.ar.mark_unread(background.id)
        dialog.refresh_sessions()
        self.app.processEvents()
        self.assertFalse(dialog.sidebar_toggle.has_badge())

        dialog.sidebar_toggle.click()
        self.app.processEvents()
        self.assertTrue(dialog.sidebar_toggle.has_badge())
        self.assertIn("未读", dialog.sidebar_toggle.toolTip())

        # 清除后台未读后角标自动消失。
        self.ar.clear_unread(background.id)
        dialog.refresh_sessions()
        self.app.processEvents()
        self.assertFalse(dialog.sidebar_toggle.has_badge())

        # 后台存在未完成任务时同样提示。
        background.task = {"state": "running", "goal": "运行中"}
        self.ar.sessions_store.save(background)
        dialog.refresh_sessions()
        self.app.processEvents()
        self.assertTrue(dialog.sidebar_toggle.has_badge())

        # 亮/暗主题切换后图标保持有效且折叠状态不变。
        original_theme = theme.current_theme()
        other_theme = "light" if original_theme == "dark" else "dark"
        self.addCleanup(theme.set_theme, original_theme)
        theme.set_theme(other_theme)
        dialog.apply_theme()
        self.app.processEvents()
        self.assertFalse(dialog.sidebar_toggle.icon().isNull())
        self.assertTrue(dialog.is_sidebar_collapsed())
        self.assertTrue(dialog.sidebar_toggle.has_badge())

    def test_g6_002_search_filters_keeps_order_and_current_row(self):
        titles = ["最新", "第二", "第三", "最旧"]
        self.seed_sessions(titles, entries=lambda title, i: [
            {"kind": "user", "text": f"{title}的问题"},
        ])
        dialog = self.make_dialog()
        shown = [dialog.sessions.item(i).text() for i in range(dialog.sessions.count())]
        self.assertEqual(shown[:4], titles)
        target = next(s for s in self.ar._sessions.values() if s.title == "第三")
        self.assertTrue(dialog._select_session(target.id))
        self.app.processEvents()
        self.assertEqual(dialog._session_id(), target.id)
        dialog.search.setText("第")
        self.app.processEvents()
        filtered = [dialog.sessions.item(i).text() for i in range(dialog.sessions.count())]
        self.assertEqual(filtered, ["第二", "第三"])
        self.assertEqual(dialog.sessions.currentRow(), 1)
        self.assertEqual(dialog._session_id(), target.id)
        # 搜索也匹配条目正文。
        oldest = next(s for s in self.ar._sessions.values() if s.title == "最旧")
        oldest.entries.append({"kind": "user", "text": "独有的检索正文"})
        self.ar.sessions_store.save(oldest)
        dialog.search.setText("独有")
        self.app.processEvents()
        rows = [dialog.sessions.item(i).text() for i in range(dialog.sessions.count())]
        self.assertEqual(rows, ["最旧"])
        dialog.search.clear()
        self.app.processEvents()

    def test_g6_003_switching_and_refresh_keep_scroll_position(self):
        titles = [f"会话{index:02d}" for index in range(44)]
        self.seed_sessions(titles)
        dialog = self.make_dialog()
        dialog.sessions.setFixedHeight(160)
        self.app.processEvents()
        bar = dialog.sessions.verticalScrollBar()
        self.assertGreater(bar.maximum(), 0)
        dialog.sessions.setCurrentRow(20)
        # 两行都在视口内时，切换高亮无需移动列表。旧版的 32 像素行高会把第 20 行放在顶部。
        dialog.sessions.scrollToItem(dialog.sessions.item(20), QtWidgets.QAbstractItemView.PositionAtCenter)
        self.app.processEvents()
        value = bar.value()
        self.assertGreater(value, 0)
        dialog.sessions.setCurrentRow(19)
        self.app.processEvents()
        self.assertEqual(bar.value(), value)
        self.assertEqual(dialog.sessions.currentRow(), 19)
        dialog.refresh_sessions()
        self.app.processEvents()
        self.assertEqual(bar.value(), value)
        self.assertEqual(dialog.sessions.currentRow(), 19)

    def test_g6_004_menu_ordering_blank_area_and_row_target(self):
        self.seed_sessions(["最新", "第二", "第三", "最旧"])
        dialog = self.make_dialog()
        before_id = dialog._session_id()
        row_item = next(dialog.sessions.item(i) for i in range(dialog.sessions.count())
                        if dialog.sessions.item(i).text() == "第三")
        menu = dialog._session_menu_for(dialog.sessions.visualItemRect(row_item).center())
        self.assertIsNotNone(menu)
        texts = [action.text() for action in menu.actions()]
        self.assertEqual(texts, ["重命名", "导出…", "归档", "删除"])
        # 右键不改当前会话；重命名作用于指针所在行。
        self.assertEqual(dialog._session_id(), before_id)
        with mock.patch.object(QtWidgets.QInputDialog, "getText", return_value=("改名后的第三", True)):
            menu.actions()[0].trigger()
        self.assertEqual(dialog._session_id(), before_id)
        renamed = next(s for s in self.ar._sessions.values() if s.title == "改名后的第三")
        self.assertEqual(self.ar.sessions_store.load(renamed.id).title, "改名后的第三")
        # 空白区不弹菜单。
        viewport = dialog.sessions.viewport()
        bottom = viewport.rect().bottomLeft() + QtCore.QPoint(4, -2)
        self.assertIsNone(dialog.sessions.itemAt(bottom))
        self.assertIsNone(dialog._session_menu_for(bottom))
        with mock.patch.object(QtWidgets.QMenu, "exec_") as exec_mock:
            dialog._session_menu(bottom)
        exec_mock.assert_not_called()
        # 未保存的新会话不弹菜单（G6-007 关联）。
        blank = dialog.new_session()
        self.app.processEvents()
        blank_item = next(dialog.sessions.item(i) for i in range(dialog.sessions.count())
                          if dialog.sessions.item(i).data(QtCore.Qt.UserRole) == blank.id)
        self.assertIsNone(dialog._session_menu_for(dialog.sessions.visualItemRect(blank_item).center()))

    def test_archive_and_restore_session(self):
        session, = self.seed_sessions(["历史记录"], entries=[{"kind": "user", "text": "问题"}])
        dialog = self.make_dialog()
        dialog._select_session(session.id)
        def toggle(label):
            rect = dialog.sessions.visualItemRect(dialog.sessions.currentItem())
            menu = dialog._session_menu_for(rect.center())
            next(action for action in menu.actions() if action.text() == label).trigger()
        toggle("归档")
        self.assertTrue(self.ar.sessions_store.load(session.id).archived)
        self.assertNotEqual(dialog._session_id(), session.id)
        self.assertFalse(dialog.sessions.findItems(session.title, QtCore.Qt.MatchExactly))
        dialog.archive_filter.click()
        self.assertEqual(dialog.sessions.count(), 1)
        dialog._select_session(session.id)
        toggle("取消归档")
        restored = self.ar.sessions_store.load(session.id)
        self.assertFalse(restored.archived)
        self.assertEqual(restored.entries[0]["text"], "问题")
        self.assertFalse(dialog.archive_filter.isChecked())

    def test_finished_legacy_reply_does_not_resume_interrupted_work(self):
        session, = self.seed_sessions(["旧会话"], task={"state": "running", "updated": 10},
                                      entries=[{"kind": "assistant", "text": "答复", "time": 12}])
        request = {"finish_reason": "stop", "ended": 11, "tool_calls": 0}
        session.turns = [{"requests": [request]}]
        for extra, expected in [({}, "done"), ({"updated": 13}, "running"),
                                ({"pending": [{"status": "unverified"}]}, "running"),
                                ({"state": "paused"}, "paused"), ({"phase": ""}, "running"),
                                ({"background": {"job": {"state": "running"}}}, "running")]:
            with self.subTest(extra=extra):
                session.task = {"state": "running", "updated": 10, **extra}
                self.ar.sessions_store.save(session)
                self.assertEqual(self.ar.sessions_store.load(session.id).task["state"], expected)

    def test_g6_006_delete_confirmation_accept_reject(self):
        seeded = self.seed_sessions(["保留", "待删"])
        victim = seeded[1]
        dialog = self.make_dialog()
        dialog._confirm = lambda text: False
        self.assertFalse(dialog.request_delete_session(victim.id))
        self.assertIsNotNone(self.ar.load_session(victim.id))
        self.assertIsNotNone(self.ar.sessions_store.load(victim.id))
        prompts = []

        def accept(text):
            prompts.append(text)
            return True

        dialog._confirm = accept
        self.assertTrue(dialog.request_delete_session(victim.id))
        self.assertEqual(prompts[0], "删除会话「待删」？此操作无法撤销。")
        self.assertIsNone(self.ar.sessions_store.load(victim.id))
        self.assertTrue(dialog._session_menu_for(dialog.sessions.visualItemRect(dialog.sessions.item(0)).center())
                        is None or dialog.sessions.count() >= 1)

    def test_g6_007_blank_sessions_not_persisted_or_stacked_and_dropped(self):
        saved = self.ar.create_session("已保存会话", persist=True)
        dialog = self.make_dialog()
        self.assertTrue(dialog._select_session(saved.id))
        self.app.processEvents()
        first = dialog.new_session()
        self.assertNotEqual(first.id, saved.id)
        self.assertFalse(getattr(first, "saved", False))
        self.assertIsNone(self.ar.sessions_store.load(first.id))
        count = dialog.sessions.count()
        again = dialog.new_session()
        self.assertEqual(again.id, first.id)
        self.assertEqual(dialog.sessions.count(), count)
        self.assertEqual(dialog.sessions.item(0).data(QtCore.Qt.UserRole), first.id)
        self.assertTrue(dialog._select_session(saved.id))
        self.app.processEvents()
        rows = [dialog.sessions.item(i).data(QtCore.Qt.UserRole) for i in range(dialog.sessions.count())]
        self.assertNotIn(first.id, rows)
        self.assertNotIn(first.id, self.ar._sessions)

    def test_g6_008_row_text_and_tooltip(self):
        now = time.time()
        plain = self.ar.create_session("普通会话", persist=False, activate=False)
        plain.updated = now
        plain.tokens = 12345
        plain.entries.append({"kind": "user", "text": "普通问题"})
        self.ar.sessions_store.save(plain)
        running = self.ar.create_session("未完成会话", persist=False, activate=False)
        running.updated = now - 1
        running.task = {"state": "running", "goal": "任务"}
        self.ar.sessions_store.save(running)
        unread = self.ar.create_session("未读会话", persist=False, activate=False)
        unread.updated = now - 2
        self.ar.sessions_store.save(unread)
        self.ar.mark_unread(unread.id)
        dialog = self.make_dialog()
        self.assertTrue(dialog._select_session(plain.id))
        self.app.processEvents()

        def row_for(session_id):
            for i in range(dialog.sessions.count()):
                item = dialog.sessions.item(i)
                if item.data(QtCore.Qt.UserRole) == session_id:
                    return item
            return None

        plain_row = row_for(plain.id)
        self.assertEqual(plain_row.text(), "普通会话")
        self.assertNotIn("处理分析", plain_row.text())
        self.assertNotIn("（当前）", plain_row.text())
        self.assertIn("12.3k tokens", plain_row.toolTip())
        self.assertIn(time.strftime("%Y-%m-%d", time.localtime(now)), plain_row.toolTip())
        self.assertIn("当前会话", plain_row.toolTip())
        running_row = row_for(running.id)
        self.assertEqual(running_row.text(), "未完成会话（未完成）")
        self.assertTrue(running_row.data(QtCore.Qt.UserRole + 1))
        self.assertFalse(plain_row.data(QtCore.Qt.UserRole + 1))
        self.assertIn("未完成任务", running_row.toolTip())
        self.assertIn("执行中", running_row.toolTip())
        unread_row = row_for(unread.id)
        self.assertEqual(unread_row.text(), "未读会话")
        self.assertTrue(unread_row.data(QtCore.Qt.UserRole + 1))
        self.assertIn("有新消息", unread_row.toolTip())
        self.assertIn("模式：", unread_row.toolTip())
        self.ar.clear_unread(unread.id)

    def test_switch_reuses_recent_transcript_without_scanning_other_sessions_or_projects(self):
        rows = [self.tool_entry("get_workspace", summary=f"第{i}步") for i in range(100)]
        rows.append({"kind": "reasoning", "text": "思考过程" * 50000})
        heavy, = self.seed_sessions(["长会话"], entries=rows)
        b, c, d = self.seed_sessions(["乙", "丙", "丁"], entries=[{"kind": "user", "text": "提问"}])
        dialog = self.make_dialog()
        with mock.patch.object(self.ar.projects, "list_projects", wraps=self.ar.projects.list_projects) as projects, \
                mock.patch.object(self.ar.sessions_store, "load", wraps=self.ar.sessions_store.load) as read:
            self.assertTrue(dialog._select_session(heavy.id))
            self.app.processEvents()
            self.app.processEvents()
            feed = dialog.feed_scroll
            fold = dialog.feed.findChild(QtWidgets.QWidget, "agent_message_reasoning")
            self.assertIsNone(fold.body)
            self.assertFalse(dialog._tool_items)
            bar = feed.verticalScrollBar()
            self.assertGreater(bar.maximum(), 100)
            bar.setValue(80)
            self.assertTrue(dialog._select_session(b.id))
            heavy.entries.append({"kind": "assistant", "text": "后台新回复"})
            with mock.patch.object(dialog, "_entry_widget", wraps=dialog._entry_widget) as build:
                self.assertTrue(dialog._select_session(heavy.id))
                self.app.processEvents()
                build.assert_called_once_with(heavy.entries[-1])
            self.assertIs(dialog.feed_scroll, feed)
            self.assertEqual(bar.value(), 80)
            self.assertIsNone(fold.body)
            projects.assert_not_called()
            read.assert_not_called()
        for session in (b, c, d):
            self.assertTrue(dialog._select_session(session.id))
            self.app.processEvents()
        self.assertEqual(len(dialog._recent_feeds), 2)
        self.assertNotIn(heavy.id, dialog._recent_feeds)
        self.assertTrue(dialog._select_session(heavy.id))
        self.assertEqual(dialog._feed_rendered_entries, len(heavy.entries))

    def test_g6_028_seventy_sessions_all_reachable_and_searchable(self):
        titles = [f"会话{index:03d}" for index in range(70)]
        seeded = self.seed_sessions(titles)
        target = seeded[68]
        target.entries.append({"kind": "user", "text": "深层关键词落在此处"})
        self.ar.sessions_store.save(target)
        dialog = self.make_dialog()
        self.assertGreaterEqual(dialog.sessions.count(), 70)
        shown = [dialog.sessions.item(i).text() for i in range(dialog.sessions.count())]
        self.assertIn("会话000", shown)
        self.assertIn("会话069", shown)
        dialog.search.setText("会话065")
        self.app.processEvents()
        self.assertEqual(dialog.sessions.count(), 1)
        self.assertEqual(dialog.sessions.item(0).text(), "会话065")
        dialog.search.setText("深层关键词")
        self.app.processEvents()
        self.assertEqual(dialog.sessions.count(), 1)
        self.assertEqual(dialog.sessions.item(0).data(QtCore.Qt.UserRole), target.id)
        dialog.search.clear()
        self.app.processEvents()

    def test_g6_030_031_settings_jump_and_collapsible_mcp(self):
        dialog = self.make_dialog()
        self.assertFalse(dialog.mcp_row.isVisible())
        def toggle_mcp(menu, _point):
            actions = menu.actions()
            self.assertEqual([a.text() for a in actions], ["刷新服务", "导出目录…", "外部 MCP"])
            actions[-1].trigger()
        with mock.patch.object(QtWidgets.QMenu, "exec_", toggle_mcp):
            dialog.gear.customContextMenuRequested.emit(QtCore.QPoint())
            self.app.processEvents()
            self.assertTrue(dialog.mcp_row.isVisible())
            dialog.gear.customContextMenuRequested.emit(QtCore.QPoint())
            self.app.processEvents()
            self.assertFalse(dialog.mcp_row.isVisible())
        with mock.patch.object(self.ar, "open_settings_page", return_value=True) as opener:
            dialog.gear.click()
        opener.assert_called_once()
        self.assertIsInstance(dialog.mode, QtWidgets.QComboBox)


class RunningInputTests(Phase5AgentCase):
    def test_g6_009_010_work_mode_locked_while_running_bubble_and_menu(self):
        dialog = self.make_dialog()
        controller = dialog.controller
        self.assertIsInstance(dialog.work_bubble, QtWidgets.QPushButton)
        self.assertEqual(dialog.work_bubble.text(), "处理分析 ▾")
        self.assertIn("工作模式", dialog.work_bubble.accessibleName())
        menu = dialog._work_menu()
        actions = menu.actions()
        self.assertEqual([a.text() for a in actions], ["处理分析", "插件制作"])
        self.assertTrue(all(a.isCheckable() for a in actions))
        self.assertTrue(actions[0].isChecked())

        controller.state = "running"
        dialog.refresh_all()
        self.assertTrue(dialog.work_bubble.property("locked"))
        self.assertIn("请先暂停或结束任务", dialog.work_bubble.toolTip())
        locked_menu = dialog._work_menu()
        self.assertTrue(all(not a.isEnabled() for a in locked_menu.actions()))
        with mock.patch.object(QtWidgets.QMenu, "exec_") as exec_mock:
            dialog._open_work_menu()
        exec_mock.assert_not_called()
        result = dialog.set_mode("authoring")
        self.assertFalse(result.get("ok"))
        self.assertEqual(controller.session.work_mode, "analysis")
        self.assertEqual(dialog.work_bubble.text(), "处理分析 ▾")
        self.assertFalse(controller.set_work_mode("authoring").get("ok"))
        self.assertEqual(controller.session.work_mode, "analysis")

        controller.state = "paused"
        dialog.refresh_all()
        self.assertFalse(bool(dialog.work_bubble.property("locked")))
        allowed = dialog.set_mode("authoring")
        self.assertTrue(allowed.get("ok"), allowed)
        self.assertEqual(controller.session.work_mode, "authoring")
        self.assertEqual(dialog.work_bubble.text(), "插件制作 ▾")
        menu = dialog._work_menu()
        menu.actions()[1].trigger()
        self.assertEqual(controller.session.work_mode, "authoring")
        menu.actions()[0].trigger()
        self.assertEqual(controller.session.work_mode, "analysis")

    def test_g6_011_builtin_chip_cannot_close_while_running(self):
        dialog = self.make_dialog()
        controller = dialog.controller
        self.assertTrue(controller.set_builtin("plan").get("ok"))
        dialog.refresh_all()
        self.app.processEvents()
        chip = dialog._chip_widgets[("builtin", "plan")]
        self.assertTrue(chip.close_button.isEnabled())

        controller.state = "running"
        dialog.refresh_all()
        self.app.processEvents()
        chip = dialog._chip_widgets[("builtin", "plan")]
        self.assertFalse(chip.close_button.isEnabled())
        self.assertIn("请先暂停或结束任务", chip.close_button.toolTip())
        self.assertFalse(dialog._close_builtin_chip("plan"))
        self.assertEqual(controller.builtin, "plan")

        controller.state = "paused"
        dialog.refresh_all()
        self.app.processEvents()
        chip = dialog._chip_widgets[("builtin", "plan")]
        self.assertTrue(chip.close_button.isEnabled())
        self.assertTrue(dialog._close_builtin_chip("plan"))
        self.assertIsNone(controller.builtin)
        self.assertFalse(dialog.chips_row.isVisible())

    def test_g6_012_013_pause_resume_cycle_go_toggle_and_context_ring(self):
        dialog = self.make_dialog()
        controller = dialog.controller
        recorded = []
        original_pause, original_resume, original_stop = controller.pause, controller.resume, controller.stop
        controller.pause = lambda: (recorded.append("pause"), original_pause())[1]
        controller.resume = lambda: (recorded.append("resume"), original_resume())[1]
        controller.stop = lambda: (recorded.append("stop"), original_stop())[1]
        self.assertEqual(dialog.go_button.property("goState"), "send")
        self.assertEqual(dialog.go_button.toolTip(), "发送 (Enter)")

        controller.state = "running"
        dialog.refresh_all()
        self.assertTrue(dialog.pause_button.isVisible())
        self.assertEqual(dialog.pause_button.text(), "暂停")
        self.assertEqual(dialog.go_button.property("goState"), "stop")
        self.assertEqual(dialog.go_button.toolTip(), "停止")
        dialog.pause_button.click()
        self.app.processEvents()
        self.assertEqual(recorded[-1], "pause")
        self.assertTrue(controller.paused)
        self.assertEqual(dialog.pause_button.text(), "继续")
        self.assertEqual(dialog.pause_button.toolTip(), "继续任务")
        self.assertEqual(dialog.go_button.property("goState"), "stop")
        dialog.pause_button.click()
        self.app.processEvents()
        self.assertEqual(recorded[-1], "resume")
        self.assertFalse(controller.paused)
        self.assertEqual(dialog.pause_button.text(), "暂停")
        dialog.go_button.click()
        self.app.processEvents()
        self.assertEqual(recorded[-1], "stop")
        self.assertEqual(controller.state, "idle")
        self.assertEqual(dialog.go_button.property("goState"), "send")

        controller.transport = lambda settings, body, timeout, on_delta=None: self.reply(content="发送成功")
        sent = []
        original_send = controller.send
        controller.send = lambda text: (sent.append(text), original_send(text))[1]
        dialog.input.setPlainText("点击发送")
        dialog.go_button.click()
        self.assertEqual(sent, ["点击发送"])
        self.assertEqual(controller.wait_idle(5), "idle")
        session = controller.session
        session.context_tokens = 250000
        self.ar.config.context_tokens = 1_000_000
        dialog.refresh_status()
        self.assertEqual(dialog.context_usage(), (250000, 1_000_000))
        self.assertAlmostEqual(dialog.usage_ring.share, 0.25)
        self.assertEqual(dialog.usage_ring.label, "25%")
        self.assertIn("上下文", dialog.usage_ring.toolTip())

    def test_g6_014_015_tool_row_plus_menu_policy_and_effort(self):
        skill = self.ar.skill_store.save("我的技能", "摘要", "步骤")
        dialog = self.make_dialog()
        dialog.resize(900, 650)
        self.app.processEvents()
        ordered = [dialog.plus, dialog.model_combo, dialog.effort_combo,
                   dialog.mode, dialog.usage_ring, dialog.go_button]
        xs = [widget.mapTo(dialog, QtCore.QPoint(0, 0)).x() for widget in ordered]
        self.assertEqual(xs, sorted(xs))
        self.assertTrue(all(widget.isVisible() for widget in ordered))
        menu = dialog._skill_menu()
        self.assertEqual([action.text() for action in menu.actions()],
                         ["计划模式", "目标模式", "我的技能"])
        menu.actions()[0].trigger()
        self.assertEqual(dialog.controller.builtin, "plan")
        menu.actions()[2].trigger()
        self.assertEqual(dialog.controller.skills, [skill.id])
        menu.actions()[2].trigger()
        self.assertEqual(dialog.controller.skills, [])
        self.assertEqual([dialog.mode.itemText(i) for i in range(dialog.mode.count())],
                         ["每次询问", "自动授权", "始终允许"])
        for policy in ("ask", "always", "auto"):
            dialog.mode.setCurrentIndex(dialog.mode.findData(policy))
            self.assertEqual(self.ar.auth.level_value(), policy)
        # 思考强度六档、默认 max、持久化、官方服务启禁。
        combo = dialog.effort_combo
        self.assertEqual(combo.count(), 6)
        self.assertEqual([combo.itemData(i) for i in range(6)],
                         ["off", "low", "medium", "high", "xhigh", "max"])
        self.assertEqual([combo.itemText(i) for i in range(6)],
                         ["关闭", "low", "medium", "high", "xhigh", "max"])
        self.assertEqual(combo.currentData(), "max")
        self.assertFalse(combo.isEnabled())
        official = Provider("1" * 16, "官方服务", "https://api.deepseek.com", "deepseek-chat", "sk-official-key")
        self.provider_store.save(official, active=official.id)
        dialog.refresh_providers()
        self.app.processEvents()
        self.assertTrue(combo.isEnabled())
        self.assertEqual(combo.toolTip(), "思考强度")
        combo.setCurrentIndex(combo.findData("xhigh"))
        self.app.processEvents()
        self.assertEqual(self.ar.config.effort, "xhigh")
        self.assertEqual(dialog.controller.effort, "xhigh")
        self.assertEqual(AgentConfig(settings=self.ar.settings).effort, "xhigh")
        reopened = AgentDialog(self.ar)
        self.addCleanup(self._close_dialog, reopened)
        self.assertEqual(reopened.effort_combo.currentData(), "xhigh")
        local = Provider("2" * 16, "本地服务", "http://localhost", "local-model", "")
        self.provider_store.save(local, active=local.id)
        dialog.refresh_providers()
        self.app.processEvents()
        self.assertFalse(combo.isEnabled())
        self.assertIn("仅适用于 DeepSeek 官方服务", combo.toolTip())

    def test_g6_016_policy_label_risk_warning_and_auth_switch_no_stop(self):
        dialog = self.make_dialog()
        controller = dialog.controller
        self.ar.set_authorization_level("always")
        self.assertTrue(dialog.set_mode("authoring").get("ok"))
        dialog.refresh_all()
        self.app.processEvents()
        self.assertTrue(dialog.policy_warning.isVisible())
        text = dialog.policy_warning.text()
        for keyword in ("Python", "主程序", "当前系统用户", "权限"):
            self.assertIn(keyword, text)
        self.assertIn("始终允许", dialog.mode.currentText())
        stopped = []
        original_stop = controller.stop
        controller.stop = lambda: (stopped.append(True), original_stop())[1]
        controller.state = "running"
        dialog.refresh_all()
        self.ar.set_authorization_level("ask")
        dialog.refresh_all()
        self.assertEqual(stopped, [])
        self.assertIn("每次询问", dialog.mode.currentText())
        self.assertFalse(dialog.policy_warning.isVisible())
        self.ar.set_authorization_level("auto")

    def test_policy_warning_close_and_never_show_again(self):
        # 1. 「关闭」仅本次窗口隐藏，不持久化；重新打开窗口仍提示。
        dialog = self.make_dialog()
        self.ar.set_authorization_level("always")
        self.assertTrue(dialog.set_mode("authoring").get("ok"))
        dialog.refresh_all()
        self.app.processEvents()
        self.assertTrue(dialog.policy_warning_bar.isVisible())
        self.assertTrue(dialog.policy_warning.isVisible())
        self.assertTrue(dialog.policy_warning_close_button.isVisible())
        self.assertTrue(dialog.policy_warning_dismiss_button.isVisible())
        self.assertEqual(dialog.policy_warning_close_button.text(), "关闭")
        self.assertEqual(dialog.policy_warning_dismiss_button.text(), "不再提示")

        dialog.policy_warning_close_button.click()
        self.app.processEvents()
        self.assertFalse(dialog.policy_warning_bar.isVisible())
        self.assertFalse(dialog.policy_warning.isVisible())
        # 刷新、切换授权或模式后本次会话内仍保持关闭。
        self.ar.set_authorization_level("ask")
        dialog.refresh_all()
        self.ar.set_authorization_level("always")
        dialog.refresh_all()
        self.app.processEvents()
        self.assertFalse(dialog.policy_warning_bar.isVisible())

        # 重开窗口未写入永久忽略，应再次提示。
        reopened = self.make_dialog()
        self.assertTrue(reopened.set_mode("authoring").get("ok"))
        reopened.refresh_all()
        self.app.processEvents()
        self.assertTrue(reopened.policy_warning_bar.isVisible())
        self.assertTrue(reopened.policy_warning.isVisible())

        # 2. 「不再提示」持久化到 settings；重开窗口（含字符串 "true"）永不提示。
        reopened.policy_warning_dismiss_button.click()
        self.app.processEvents()
        self.assertFalse(reopened.policy_warning_bar.isVisible())
        self.assertFalse(reopened.policy_warning.isVisible())
        self.assertIn(
            self.ar.settings.get("agent/hide_authoring_always_warning", False),
            (True, "true", "1", 1),
        )

        # 模拟 QSettings 读回字符串 "true" 的场景。
        self.ar.settings.set("agent/hide_authoring_always_warning", "true")
        later = self.make_dialog()
        self.assertTrue(later.set_mode("authoring").get("ok"))
        later.refresh_all()
        self.app.processEvents()
        self.assertFalse(later.policy_warning_bar.isVisible())
        self.assertFalse(later.policy_warning.isVisible())
        self.ar.set_authorization_level("ask")
        later.refresh_all()
        self.ar.set_authorization_level("always")
        later.refresh_all()
        self.app.processEvents()
        self.assertFalse(later.policy_warning_bar.isVisible())
        self.ar.set_authorization_level("auto")

    def test_g6_017_038_slash_replaces_fragment_adds_skill_and_keeps_focus_and_keys(self):
        skill = self.ar.skill_store.save("EDC 积分", "积分", "步骤")
        dialog = self.make_dialog()
        dialog.activateWindow()
        self.app.processEvents()
        dialog.input.setFocus()
        self.app.processEvents()
        dialog.input.setPlainText("帮我 /e 分析")
        cursor = dialog.input.textCursor()
        cursor.setPosition(5)
        dialog.input.setTextCursor(cursor)
        dialog._update_suggest()
        self.assertTrue(dialog._suggest_open())
        self.assertTrue(dialog._choose_suggest(0))
        self.assertEqual(dialog.input.toPlainText(), "帮我 /EDC 积分 分析")
        self.assertEqual(dialog.controller.skills, [skill.id])
        self.assertIs(dialog.focusWidget(), dialog.input)
        # 再次选择同一 Skill 只替换文本，不取消已选 Skill。
        dialog.input.setPlainText("帮我 /EDC")
        cursor = dialog.input.textCursor()
        cursor.movePosition(QtGui.QTextCursor.End)
        dialog.input.setTextCursor(cursor)
        dialog._update_suggest()
        self.assertTrue(dialog._choose_suggest(0))
        self.assertEqual(dialog.controller.skills, [skill.id])
        # 中文标点后的斜杠可触发候选；英文单词中间的斜杠不触发。
        dialog.input.setPlainText("你好，/e")
        cursor = dialog.input.textCursor()
        cursor.movePosition(QtGui.QTextCursor.End)
        dialog.input.setTextCursor(cursor)
        dialog._update_suggest()
        self.assertTrue(dialog._suggest_open())
        dialog.input.setPlainText("http/e")
        cursor = dialog.input.textCursor()
        cursor.movePosition(QtGui.QTextCursor.End)
        dialog.input.setTextCursor(cursor)
        dialog._update_suggest()
        self.assertFalse(dialog._suggest_open())
        # 上/下/回车/Esc 给候选；Shift+Enter 换行；空回车不发送。
        dialog.input.setPlainText("/计划")
        cursor = dialog.input.textCursor()
        cursor.movePosition(QtGui.QTextCursor.End)
        dialog.input.setTextCursor(cursor)
        dialog._update_suggest()
        event = QtGui.QKeyEvent(QtCore.QEvent.KeyPress, QtCore.Qt.Key_Return, QtCore.Qt.NoModifier)
        self.assertTrue(dialog._prompt_key(event))
        self.assertEqual(dialog.controller.builtin, "plan")
        dialog.input.setPlainText("第一行")
        cursor = dialog.input.textCursor()
        cursor.movePosition(QtGui.QTextCursor.End)
        dialog.input.setTextCursor(cursor)
        shift_return = QtGui.QKeyEvent(QtCore.QEvent.KeyPress, QtCore.Qt.Key_Return,
                                       QtCore.Qt.ShiftModifier, "\r")
        QtWidgets.QApplication.sendEvent(dialog.input, shift_return)
        self.assertIn("\n", dialog.input.toPlainText())
        before = len(dialog.controller.session.entries)
        dialog.input.setPlainText("")
        dialog.input.keyPressEvent(QtGui.QKeyEvent(QtCore.QEvent.KeyPress, QtCore.Qt.Key_Return,
                                                   QtCore.Qt.NoModifier, "\r"))
        self.assertEqual(len(dialog.controller.session.entries), before)
        dialog.input.setPlainText("/e")
        cursor = dialog.input.textCursor()
        cursor.movePosition(QtGui.QTextCursor.End)
        dialog.input.setTextCursor(cursor)
        dialog._update_suggest()
        self.assertTrue(dialog._suggest_open())
        ime = QtGui.QInputMethodEvent("ni", [])
        QtWidgets.QApplication.sendEvent(dialog.input, ime)
        self.assertTrue(dialog.input.is_composing())
        self.assertFalse(dialog._suggest_open())
        commit = QtGui.QInputMethodEvent()
        commit.setCommitString("拟")
        QtWidgets.QApplication.sendEvent(dialog.input, commit)
        self.assertFalse(dialog.input.is_composing())

    def test_g6_018_ordinary_skills_clear_on_success_keep_on_failure(self):
        skill = self.ar.skill_store.save("保留技能", "摘要", "步骤")
        dialog = self.make_dialog()
        controller = dialog.controller
        controller.set_skills([skill.id])
        controller.set_builtin("plan")
        controller.transport = lambda settings, body, timeout, on_delta=None: self.reply(content="回复")
        dialog.refresh_all()
        self.app.processEvents()
        dialog.input.setPlainText("第一条消息")
        result = dialog.send_message()
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(controller.skills, [])
        self.assertEqual(controller.builtin, "plan")
        self.assertEqual(controller.wait_idle(5), "idle")
        dialog.refresh_all()
        self.app.processEvents()
        self.assertNotIn(("skill", skill.id), dialog._chip_widgets)
        self.assertIn(("builtin", "plan"), dialog._chip_widgets)
        dialog.input.setPlainText("第二条消息")
        second = dialog.send_message()
        self.assertTrue(second.get("ok"), second)
        controller.wait_idle(5)
        user_entries = [e for e in controller.session.entries if e.get("kind") == "user"]
        self.assertNotIn("skills", user_entries[-1])
        # 失败时保留输入与 Skill，并给出提示。
        controller.set_skills([skill.id])
        dialog.refresh_all()
        dialog.input.setPlainText("失败也保留")
        with mock.patch.object(controller, "send",
                               return_value={"ok": False, "error_code": "busy", "message": "忙"}):
            failed = dialog.send_message()
        self.assertFalse(failed.get("ok"))
        self.assertEqual(controller.skills, [skill.id])
        self.assertEqual(dialog.input.toPlainText(), "失败也保留")
        self.assertIn("上一项操作尚未完成", dialog.send_hint.text())

    def test_g6_019_chips_elide_tooltip_wrap_and_hide_without_space(self):
        names = [
            "这是一个非常非常长的技能名称用于测试省略显示效果一",
            "这是一个非常非常长的技能名称用于测试省略显示效果二",
            "这是一个非常非常长的技能名称用于测试省略显示效果三",
        ]
        skills = [self.ar.skill_store.save(name, "摘要", "步骤") for name in names]
        dialog = self.make_dialog()
        dialog.resize(1000, 650)
        self.app.processEvents()
        controller = dialog.controller
        controller.set_skills([skill.id for skill in skills])
        dialog.refresh_all()
        self.app.processEvents()
        self.assertIs(dialog.chips_row.parentWidget(), dialog.composer)
        self.assertEqual(dialog.composer.layout().indexOf(dialog.chips_row), 1)
        for skill, full in zip(skills, names):
            chip = dialog._chip_widgets[("skill", skill.id)]
            self.assertIsInstance(chip, ChipWidget)
            self.assertTrue(chip.label_widget.text().endswith("…"))
            self.assertEqual(chip.label_widget.toolTip(), full)
            self.assertLess(len(chip.label_widget.text()), len(full))
        wide_height = dialog.chips_row.height()
        dialog.resize(620, 650)
        self.app.processEvents()
        dialog.chips_row._sync_height()
        self.app.processEvents()
        narrow_height = dialog.chips_row.height()
        self.assertGreater(narrow_height, wide_height)
        controller.set_skills([])
        dialog.refresh_all()
        self.app.processEvents()
        self.assertTrue(dialog.chips_row.isHidden())
        self.assertEqual(dialog.composer.layout().count(), 2)
        self.assertEqual(dialog.chips_row.height(), 0)

    def test_g6_020_narrow_window_keeps_input_plus_and_go_usable(self):
        dialog = self.make_dialog()
        dialog.resize(620, 640)
        self.app.processEvents()
        self.app.processEvents()
        for widget in (dialog.input, dialog.plus, dialog.go_button):
            self.assertTrue(widget.isVisible(), widget.objectName())
            top_left = widget.mapTo(dialog, QtCore.QPoint(0, 0))
            rect = QtCore.QRect(top_left, widget.size())
            self.assertTrue(dialog.rect().intersects(rect), (widget.objectName(), rect, dialog.rect()))
            self.assertGreaterEqual(rect.left(), 0)
            self.assertGreaterEqual(rect.top(), 0)
            self.assertLessEqual(rect.right(), dialog.width())
            self.assertLessEqual(rect.bottom(), dialog.height())
        self.assertGreater(dialog.input.width(), 60)

    def test_g6_025_send_failure_hints_and_settings_jump(self):
        dialog = self.make_dialog()
        controller = dialog.controller
        with mock.patch.object(dialog, "_open_settings", return_value=True) as opener:
            with mock.patch.object(controller, "send",
                                   return_value={"ok": False, "error_code": "missing_credentials",
                                                 "message": "缺少凭据"}):
                dialog.input.setPlainText("测试消息")
                result = dialog.send_message()
        self.assertFalse(result.get("ok"))
        self.assertIn("还没有配置模型服务", dialog.send_hint.text())
        self.assertTrue(dialog.send_hint.isVisible())
        self.assertEqual(dialog.input.toPlainText(), "测试消息")
        opener.assert_called_once()
        with mock.patch.object(dialog, "_open_settings", return_value=True) as opener2:
            with mock.patch.object(controller, "send",
                                   return_value={"ok": False, "error_code": "busy", "message": "忙"}):
                dialog.send_message()
        self.assertIn("上一项操作尚未完成", dialog.send_hint.text())
        opener2.assert_not_called()
        with mock.patch.object(controller, "send", side_effect=Rejected("missing_key")), \
                mock.patch.object(dialog, "_open_settings", return_value=True) as opener3:
            result = dialog.send_message()
        self.assertFalse(result.get("ok"))
        self.assertIn("请填写 API 密钥", dialog.send_hint.text())
        opener3.assert_called_once()

    def test_g6_037_queued_followup_shows_pending_and_is_adopted(self):
        dialog = self.make_dialog()
        controller = dialog.controller
        gate = threading.Event()
        counter = {"n": 0}

        def transport(settings, body, timeout, on_delta=None):
            counter["n"] += 1
            if counter["n"] == 1:
                gate.wait(3.0)
                return self.reply(content="第一轮完成")
            return self.reply(content="补充完成")

        controller.transport = transport
        first = controller.send("开始任务")
        self.assertTrue(first.get("ok"), first)
        queued = controller.send("补充指令")
        self.assertTrue(queued.get("ok"), queued)
        self.assertTrue(queued.get("queued"))
        dialog.refresh_all()
        self.app.processEvents()
        labels = [label.text() for label in dialog.feed.findChildren(QtWidgets.QLabel, "agent_message_user")]
        self.assertTrue(any("待处理" in text and "补充指令" in text for text in labels), labels)
        gate.set()
        self.assertEqual(controller.wait_idle(5), "idle")
        dialog.refresh_all()
        self.app.processEvents()
        queued_entries = [e for e in controller.session.entries
                          if e.get("kind") == "user" and e.get("text") == "补充指令"]
        self.assertTrue(queued_entries)
        self.assertFalse(any(e.get("pending") for e in queued_entries))
        assistants = [e.get("text") for e in controller.session.entries if e.get("kind") == "assistant"]
        self.assertIn("第一轮完成", assistants)
        self.assertIn("补充完成", assistants)
        labels = [label.text() for label in dialog.feed.findChildren(QtWidgets.QLabel, "agent_message_user")]
        self.assertFalse(any("待处理" in text for text in labels))


class StreamToolsExportRuntimeTests(Phase5AgentCase):
    def test_live_reasoning_bounds_layout_and_keeps_earlier_sections(self):
        dialog = self.make_dialog()
        source = "计算步骤\n\n" * 3200
        dialog._apply_delta({"kind": "reasoning_content", "text": source})
        view = dialog._live_reasoning_view
        self.assertLessEqual(len(view.tail.source_text()), view._CHUNK)
        dialog._live_reasoning_fold.set_open(False)
        dialog._apply_delta({"kind": "reasoning_content", "text": "补充"})
        self.assertEqual(view.source_text(), source)
        dialog._live_reasoning_fold.set_open(True)
        parts = []
        for index in range(view.layout().count() - 1):
            section = view.layout().itemAt(index).widget()
            self.assertIsNone(section.body)
            section.set_open(True)
            parts.append(section.body.source_text())
        self.assertEqual("".join(parts) + view.tail.source_text(), source + "补充")

    def test_drag_feed_outside_track_during_stream(self):
        from PyQt5.QtTest import QTest

        dialog = self.make_dialog()
        dialog.feed.setMinimumHeight(5000)
        self.app.processEvents()
        bar = dialog.feed_scroll.verticalScrollBar()
        bar.setValue(bar.maximum())
        self.assertGreaterEqual(bar.width(), 16)
        self.assertGreaterEqual(dialog.sessions.verticalScrollBar().sizeHint().width(), 16)
        start = QtCore.QPoint(bar.width() // 2, bar.height() - 12)
        QTest.mousePress(bar, QtCore.Qt.LeftButton, pos=start)
        try:
            self.assertTrue(bar.isSliderDown())
            before = bar.value()
            dialog.feed.setMinimumHeight(6000)
            self.app.processEvents()
            dialog._safe_to_end()
            self.assertGreater(bar.maximum(), before)
            self.assertEqual(bar.value(), before)
            outside = QtCore.QPoint(-35, bar.height() // 2)
            move = QtGui.QMouseEvent(QtCore.QEvent.MouseMove, outside, bar.mapToGlobal(outside),
                                     QtCore.Qt.NoButton, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier)
            self.app.sendEvent(bar, move)
            self.assertTrue(bar.isVisible() and bar.isSliderDown())
            self.assertLess(bar.value(), before)
        finally:
            QTest.mouseRelease(bar, QtCore.Qt.LeftButton, pos=start)
        self.assertFalse(dialog._follow)

    def test_g6_021_follow_scroll_selection_and_incremental_feed(self):
        dialog = self.make_dialog()
        controller = dialog.controller
        session = controller.session
        for index in range(80):
            session.entries.append({"kind": "assistant", "text": f"历史消息 {index} " + "内容 " * 12})
        dialog.resize(920, 600)
        dialog.refresh_all()
        self.app.processEvents()
        self.app.processEvents()
        bar = dialog.feed_scroll.verticalScrollBar()
        self.assertGreater(bar.maximum(), 100)
        self.assertGreaterEqual(bar.value(), bar.maximum() - 5)
        # 用户上滚后不再自动跟随。
        bar.setValue(max(0, bar.maximum() - 120))
        self.app.processEvents()
        value = bar.value()
        self.assertFalse(dialog._follow)
        dialog._apply_delta({"kind": "content", "text": "新增增量内容 "})
        dialog.refresh_feed()
        self.app.processEvents()
        self.assertEqual(bar.value(), value)
        # 流式回复中选中文本，追加增量不丢选区也不被拉到底。
        view = dialog._live_assistant_view
        self.assertIsNotNone(view)
        cursor = view.textCursor()
        cursor.setPosition(0)
        cursor.setPosition(4, QtGui.QTextCursor.KeepAnchor)
        view.setTextCursor(cursor)
        selected = view.textCursor().selectedText()
        self.assertTrue(selected)
        dialog._apply_delta({"kind": "content", "text": "更多增量 "})
        self.app.processEvents()
        self.assertTrue(view.textCursor().hasSelection())
        self.assertEqual(view.textCursor().selectedText(), selected)
        self.assertLess(bar.value(), bar.maximum())
        # 增量刷新不整体重建已有控件，且保留折叠展开状态。
        existing = dialog.feed.findChildren(QtWidgets.QTextBrowser, "agent_message_assistant")[0]
        count_before = len(dialog.feed.findChildren(QtWidgets.QTextBrowser, "agent_message_assistant"))
        session.entries.append({"kind": "reasoning", "text": "折叠推理内容"})
        dialog.refresh_feed()
        self.app.processEvents()
        folds = dialog.feed.findChildren(QtWidgets.QWidget, "agent_message_reasoning")
        self.assertTrue(folds)
        fold = folds[-1]
        fold.set_open(True)
        session.entries.append({"kind": "assistant", "text": "新增历史回复"})
        dialog.refresh_feed()
        self.app.processEvents()
        after = dialog.feed.findChildren(QtWidgets.QTextBrowser, "agent_message_assistant")
        self.assertEqual(len(after), count_before + 1)
        self.assertTrue(any(widget is existing for widget in after))
        self.assertTrue(fold.is_open())

    def test_g6_022_tool_row_clicks_reveal_and_refresh_keeps_selection(self):
        dialog = self.make_dialog()
        controller = dialog.controller
        session = controller.session
        session.entries.append(self.tool_entry("alpha", call_id="call-1", summary="第一步"))
        session.entries.append(self.tool_entry("beta", call_id="call-2", summary="第二步"))
        dialog.refresh_all()
        self.app.processEvents()
        self.assertFalse(dialog._tool_items)
        dialog.tools_toggle.click()
        self.assertEqual(len(dialog._tool_items), 2)
        first, second = dialog._tool_items.values()
        first.toggle.click()
        self.app.processEvents()
        self.assertTrue(first.is_open())
        self.assertIn("alpha", first.body.toPlainText())
        dialog.refresh_all()
        self.app.processEvents()
        self.assertTrue(first.is_open())
        self.assertIn("alpha", first.body.toPlainText())
        buttons = dialog.feed.findChildren(QtWidgets.QPushButton, "agent_feed_tool")
        self.assertEqual(len(buttons), 2)
        dialog.tool_collapse_button.click()
        self.assertFalse(dialog.tool_panel.isVisible())
        buttons[1].click()
        self.app.processEvents()
        self.assertTrue(dialog.tool_panel.isVisible())
        self.assertTrue(first.is_open())
        self.assertTrue(second.is_open())
        self.assertIn("beta", second.body.toPlainText())

    def test_g6_023_tool_panel_hidden_by_default_toggle_origin_duration_and_full_detail(self):
        dialog = self.make_dialog()
        self.assertFalse(dialog.tool_panel.isVisible())
        self.assertEqual(dialog.tools_toggle.text(), "工具调用")
        self.assertIn("还没有工具调用", dialog.tool_empty.text())
        session = dialog.controller.session
        blob = "a" * 9000 + "END_MARKER"
        session.entries.append(self.tool_entry("long_tool", call_id="call-long", origin="mcp",
                                               duration=1.25, summary="很长的返回",
                                               result={"ok": True, "blob": blob}))
        dialog.refresh_all()
        self.app.processEvents()
        self.assertEqual(dialog.tools_toggle.text(), "工具调用 (1)")
        self.assertFalse(dialog.tool_empty.isVisible())
        self.assertFalse(dialog.tool_panel.isVisible())
        self.assertFalse(dialog._tool_items)
        dialog.tools_toggle.click()
        self.app.processEvents()
        fold = next(iter(dialog._tool_items.values()))
        row_text = fold.toggle.text()
        self.assertIn("外部 MCP", row_text)
        self.assertIn("1.25s", fold.toggle.toolTip())
        self.assertIn("long_tool", row_text)
        self.assertTrue(dialog.tool_panel.isVisible())
        self.assertFalse(fold.is_open())
        self.assertIsNone(fold.body)
        fold.toggle.click()
        self.app.processEvents()
        self.assertIn("long_tool", fold.body.toPlainText())
        self.assertIn("END_MARKER", fold.body.toPlainText())
        dialog.tool_collapse_button.click()
        self.app.processEvents()
        self.assertFalse(dialog.tool_panel.isVisible())

    def test_handoff_preview_cancellation_and_edited_text(self):
        dialog = self.make_dialog()
        review = {"ok": False, "error_code": "handoff_required", "draft": "原任务",
                  "recipient": "other", "session_id": "session"}
        with mock.patch.object(dialog.controller, "send_handoff", return_value={"ok": True}) as send:
            QtCore.QTimer.singleShot(0, lambda: self.app.activeModalWidget().reject())
            self.assertFalse(dialog._review_handoff(review)["ok"])
            send.assert_not_called()

            def confirm():
                modal = self.app.activeModalWidget()
                modal.findChild(QtWidgets.QPlainTextEdit).setPlainText("编辑后的摘要")
                modal.accept()

            QtCore.QTimer.singleShot(0, confirm)
            self.assertTrue(dialog._review_handoff(review)["ok"])
            send.assert_called_once_with("编辑后的摘要", "other", "session")

    def test_g6_024_restore_bar_text_and_position(self):
        dialog = self.make_dialog()
        controller = dialog.controller
        controller._restorable_pending = True
        controller._restore_differences = ["差异 A", "差异 B"]
        dialog.refresh_restore()
        self.app.processEvents()
        self.assertEqual(dialog.restore_continue_button.text(), "继续")
        self.assertEqual(dialog.restore_end_button.text(), "结束任务")
        label = dialog.restore_label.text()
        self.assertIn("上次的任务尚未完成", label)
        self.assertIn("差异 A", label)
        self.assertEqual(dialog.restore_bar.minimumWidth() >= 0, True)
        restore_y = dialog.restore_bar.mapTo(dialog, QtCore.QPoint(0, 0)).y()
        feed_bottom = dialog.feed_scroll.mapTo(dialog, QtCore.QPoint(0, 0)).y() + dialog.feed_scroll.height()
        input_y = dialog.input.mapTo(dialog, QtCore.QPoint(0, 0)).y()
        self.assertGreaterEqual(restore_y, feed_bottom)
        self.assertLess(restore_y, input_y)
        with mock.patch.object(controller, "restore_continue", return_value={"ok": True}) as cont:
            dialog.restore_continue_button.click()
        cont.assert_called_once()
        with mock.patch.object(controller, "restore_end", return_value={"ok": True}) as end:
            dialog.restore_end_button.click()
        end.assert_called_once()

    def test_g6_026_running_session_export_uses_consistent_snapshot(self):
        dialog = self.make_dialog()
        controller = dialog.controller
        session = controller.session
        session.entries.append({"kind": "user", "text": "导出前消息", "time": 1.0})
        self.ar.sessions_store.save(session)
        controller.state = "running"
        export_dialog = dialog.open_export_dialog(session.id)
        self.addCleanup(export_dialog.close)
        self.assertIsNot(export_dialog.session, session)
        session.entries.append({"kind": "user", "text": "开放后追加条目 SHOULD_NOT_APPEAR", "time": 2.0})
        bundle = export_dialog.bundle()
        self.assertIn("manifest.json", bundle.files)
        session_md = bundle.text("session.md")
        self.assertIn("导出前消息", session_md)
        self.assertNotIn("SHOULD_NOT_APPEAR", session_md)
        # 半写状态：活动会话运行中点击导出不阻塞且快照不随后续追加变化。
        controller.state = "idle"

    def test_g6_027_deleting_or_closing_running_session_finalizes_controller(self):
        dialog = self.make_dialog()
        controller = dialog.controller
        session_id = controller.session_id
        self.ar.sessions_store.save(controller.session)
        calls = []
        original_stop, original_close = controller.stop, controller.close
        controller.stop = lambda: (calls.append("stop"), original_stop())[1]
        controller.close = lambda: (calls.append("close"), original_close())[1]
        controller.state = "running"
        closed = self.ar.close_session(session_id)
        self.assertTrue(closed.get("ok"))
        self.assertEqual(calls, ["stop", "close"])
        self.assertTrue(controller._closed)
        self.assertNotIn(session_id, self.ar._controllers)
        # 对话框删除运行中会话：收尾旧控制器并绑定新的活动会话。
        second = dialog.new_session(title="运行中可删")
        second_ctrl = self.ar.controller(second.id)
        self.ar.sessions_store.save(second_ctrl.session)
        second_ctrl.state = "running"
        self.assertTrue(dialog.delete_session(second.id))
        self.assertTrue(second_ctrl._closed)
        self.assertNotIn(second.id, self.ar._controllers)
        self.assertNotEqual(dialog.controller.session_id, second.id)
        self.assertNotIn(second.id, self.ar._sessions)

    def test_g6_029_parallel_sessions_advance_while_b_focused_and_after_dialog_close(self):
        source_id, page_id, _view_id = self.load_home_data()
        dialog = self.make_dialog()
        session_a = dialog.new_session(title="会话 A")
        self.assertTrue(self.ar.set_session_target(session_a.id, source_id, page_id).get("ok"))
        self.assertTrue(dialog._select_session(session_a.id))
        self.app.processEvents()
        controller_a = self.ar.controller(session_a.id)
        gate = threading.Event()
        counter = {"n": 0}

        def transport(settings, body, timeout, on_delta=None):
            gate.wait(4.0)
            counter["n"] += 1
            if counter["n"] == 1:
                return self.reply(calls=[("c1", "describe_page", {})])
            return self.reply(content="A 后台完成")

        controller_a.transport = transport
        started = controller_a.send("在图甲上后台分析")
        self.assertTrue(started.get("ok"), started)
        self.assertEqual(controller_a.state, "running")
        # 切到 B，保持 B 为焦点且保留 B 的草稿。
        session_b = dialog.new_session(title="会话 B")
        self.assertTrue(dialog._select_session(session_b.id))
        self.app.processEvents()
        self.assertEqual(self.ar.active_session_id, session_b.id)
        dialog.input.setPlainText("B 的草稿内容")
        self.app.processEvents()
        gate.set()
        deadline = time.time() + 6.0
        while time.time() < deadline and controller_a.state != "idle":
            self.app.processEvents()
            time.sleep(0.02)
        self.assertEqual(controller_a.state, "idle")
        loaded_a = self.ar.load_session(session_a.id)
        assistants = [e.get("text") for e in loaded_a.entries if e.get("kind") == "assistant"]
        self.assertIn("A 后台完成", assistants, loaded_a.entries)
        tools = [e for e in loaded_a.entries if e.get("kind") == "tool"]
        self.assertTrue(tools, loaded_a.entries)
        self.assertTrue(tools[0]["result"].get("ok"), tools[0])
        self.assertEqual(tools[0]["result"].get("page_id"), page_id)
        # B 保持焦点，结果不串到 B，A 的会话状态在列表更新。
        self.assertEqual(self.ar.active_session_id, session_b.id)
        self.assertEqual(dialog._session_id(), session_b.id)
        self.assertEqual(dialog.input.toPlainText(), "B 的草稿内容")
        self.assertEqual(self.ar.load_session(session_b.id).entries, [])
        dialog.close()
        # 关闭对话框后 A 仍能由运行时调度器继续推进完成。
        session_c = self.ar.create_session("会话 C")
        controller_c = self.ar.controller(session_c.id)
        gate2 = threading.Event()

        def transport2(settings, body, timeout, on_delta=None):
            gate2.wait(4.0)
            return self.reply(content="关闭窗口后完成")

        controller_c.transport = transport2
        self.assertTrue(controller_c.send("窗口关闭继续")["ok"])
        self.assertEqual(controller_c.state, "running")
        gate2.set()
        deadline = time.time() + 6.0
        while time.time() < deadline and controller_c.state != "idle":
            self.app.processEvents()
            time.sleep(0.02)
        self.assertEqual(controller_c.state, "idle")
        loaded_c = self.ar.load_session(session_c.id)
        self.assertIn("关闭窗口后完成",
                      [e.get("text") for e in loaded_c.entries if e.get("kind") == "assistant"])

    def test_g6_041_provider_refresh_and_model_switch(self):
        local = Provider("1" * 16, "本地服务", "http://localhost", "model-a", "")
        self.provider_store.save(local, active=local.id)
        dialog = self.make_dialog()
        self.assertEqual(dialog.model_combo.itemData(1), (local.id, "model-a"))
        self.assertEqual(dialog.model_combo.currentText(), "model-a")
        official = Provider("2" * 16, "官方服务", "https://api.deepseek.com", "deepseek-chat", "sk-official-key")
        self.provider_store.save(official)
        dialog.refresh_providers()
        self.app.processEvents()
        model = dialog.model_combo
        self.assertEqual([model.itemText(i) for i in range(model.count())],
                         ["本地服务", "model-a", "官方服务", "deepseek-chat"])
        self.assertFalse(model.model().item(2).isSelectable())
        self.assertEqual(model.itemData(3), (official.id, "deepseek-chat"))
        model.setCurrentIndex(3)
        model.activated.emit(3)
        self.app.processEvents()
        self.assertEqual(self.ar.config.active_id, official.id)
        self.assertEqual(dialog.model_combo.currentText(), "deepseek-chat")
        self.assertTrue(dialog.effort_combo.isEnabled())


class ReferenceDialogTests(Phase5AgentCase):
    """用实际控制器检查 v1.28 的控件和操作路径，防止隐藏替身控件通过验收。"""

    def test_single_header_and_original_composer(self):
        dialog = self.make_dialog()
        dialog.resize(1180, 760)
        self.app.processEvents()
        sidebar = dialog.findChild(QtWidgets.QFrame, "agentSidebar")
        self.assertEqual(sidebar.geometry(), QtCore.QRect(0, 0, 236, 760))
        self.assertEqual(dialog.tools_toggle.mapTo(dialog, QtCore.QPoint()).y(), 8)
        self.assertFalse(dialog.gear.icon().isNull())
        self.assertFalse(dialog.fresh.icon().isNull())
        self.assertEqual(dialog.prompt.placeholderText(), "描述你想进行的分析…")
        self.assertEqual(dialog.prompt.maximumHeight(), 132)
        self.assertEqual(dialog.composer.objectName(), "composer")
        self.assertEqual(dialog.feed_layout.spacing(), 10)
        self.assertEqual(dialog.sessions.item(0).sizeHint().height(), 32)
        self.assertEqual(dialog.model.maxVisibleItems(), 14)
        self.assertIsNone(dialog.model.completer())
        self.assertEqual(dialog.model.view().minimumWidth(), 260)
        self.assertEqual(dialog.mode.currentData(), "auto")
        self.assertEqual(dialog.findChildren(QtWidgets.QComboBox), [dialog.model, dialog.effort, dialog.mode])
        for name in ("agent_window_title", "agent_provider_combo", "agent_target_label",
                     "agent_directory_button", "agent_export_button", "agent_policy_label"):
            self.assertIsNone(dialog.findChild(QtWidgets.QWidget, name), name)

    def test_authoring_recent_projects_continue_and_clear(self):
        from tests.builtin.test_agent_support import write_probe_project

        self.ar.set_authorization_level("always")
        write_probe_project(self.ar, project_id="probe.dialog")
        self.ar.create_session("制作新作品")
        dialog = self.make_dialog()
        self.app.processEvents()
        # 左侧栏「制作的插件」常驻显示，且不随工作模式或会话内容隐藏。
        self.assertTrue(dialog.recent_panel.isVisible())
        self.assertEqual(dialog.projects_title.text(), "制作的插件")
        sidebar = dialog.findChild(QtWidgets.QFrame, "agentSidebar")
        self.assertTrue(sidebar.isAncestorOf(dialog.recent_panel))
        self.assertTrue(dialog.new_project_group_button.isVisible())
        self.assertTrue(dialog.open_projects_dir_button.isVisible())

        row = next(r for r in dialog._recent_rows if r["project"]["project_id"] == "probe.dialog")
        item = row["item"]
        # 树节点保持极简名称，完整描述与状态通过 Tooltip 呈现。
        self.assertNotIn("v0.1.0", item.text(0))
        tip = item.toolTip(0)
        self.assertIn("probe.dialog", tip)
        self.assertIn("v0.1.0", tip)
        self.assertIn("双击回到最近会话", tip)

        dialog._work_menu().actions()[1].trigger()
        self.app.processEvents()
        self.assertTrue(dialog.recent_panel.isVisible())
        self.assertTrue(dialog._continue_project("probe.dialog"))
        session = dialog.controller.session
        self.assertEqual(session.project_id, "probe.dialog")
        self.assertTrue(dialog.project_chip.isVisible())
        self.assertIn("v0.1.0", dialog.project_label.text())
        self.assertEqual(self.ar.sessions_store.load(session.id).project_id, "probe.dialog")
        dialog.project_clear_button.click()
        self.assertFalse(dialog.project_chip.isVisible())
        self.assertEqual(session.project_id, "")
        self.assertFalse(dialog._continue_project("missing.project"))
        self.assertFalse(dialog._continue_project("../invalid"))
        dialog._work_menu().actions()[0].trigger()
        self.assertTrue(dialog.recent_panel.isVisible())

    def test_authored_plugins_grouping_and_session_jump(self):
        from bandscope.builtin.agent.dialog import _PROJECT_ID_ROLE, _PROJECT_KIND_ROLE
        from tests.builtin.test_agent_support import write_probe_project

        self.ar.set_authorization_level("always")
        write_probe_project(self.ar, project_id="probe.alpha")
        write_probe_project(self.ar, project_id="probe.beta")

        # 创建两个会话：一个旧的分析会话，一个较新的绑定到 probe.alpha 的分析会话（模拟曾切回分析模式）。
        s_old = self.ar.create_session("旧会话", work_mode="authoring", activate=False, persist=True)
        s_old.project_id = "probe.alpha"
        s_old.updated = 100.0
        self.ar.sessions_store.save(s_old)

        s_recent = self.ar.create_session("最近会话", work_mode="analysis", activate=False, persist=True)
        s_recent.project_id = "probe.alpha"
        s_recent.updated = 200.0
        self.ar.sessions_store.save(s_recent)

        s_other = self.ar.create_session("分析聊天", work_mode="analysis", activate=True, persist=True)
        dialog = self.make_dialog()
        self.app.processEvents()
        self.assertEqual(dialog.controller.session.id, s_other.id)
        self.assertEqual(dialog.controller.session.work_mode, "analysis")

        # 创建分组并把 probe.alpha 移入分组。
        group = self.ar.project_groups.create_group("光谱工具")
        self.assertIsNotNone(group)
        self.assertTrue(dialog._move_project_to_group("probe.alpha", group["id"]))
        self.app.processEvents()
        top_group = next(
            dialog.project_tree.topLevelItem(i)
            for i in range(dialog.project_tree.topLevelItemCount())
            if dialog.project_tree.topLevelItem(i).data(0, _PROJECT_KIND_ROLE) == "group"
        )
        self.assertIn("光谱工具 (1)", top_group.text(0))
        child = top_group.child(0)
        self.assertEqual(child.data(0, _PROJECT_ID_ROLE), "probe.alpha")

        # 确认分组持久化到 Agent 数据目录，未污染插件工程目录。
        self.assertTrue((self.ar.data_dir / "project_groups.json").is_file())
        self.assertFalse((self.ar.projects.project_dir("probe.alpha") / "project_groups.json").exists())

        # 右键菜单同时包含「回到最近会话」「新建会话」和「移到分组」。
        rect = dialog.project_tree.visualItemRect(child)
        menu = dialog._project_menu_for(rect.center())
        labels = [a.text() for a in menu.actions() if a.text()]
        self.assertIn("回到最近会话", labels)
        self.assertIn("新建会话", labels)
        self.assertIn("移到分组", labels)

        # 双击 probe.alpha → 回到最近的 s_recent 并自动切为插件制作模式。
        dialog._on_project_double_clicked(child, 0)
        self.app.processEvents()
        self.assertEqual(dialog.controller.session.id, s_recent.id)
        self.assertEqual(dialog.controller.session.work_mode, "authoring")
        self.assertEqual(dialog.controller.session.project_id, "probe.alpha")
        self.assertIn("插件制作", dialog.work_bubble.text())

        # 右键「新建会话」→ 为 probe.alpha 创建全新的 authoring 会话并绑定工程。
        new_act = next(a for a in menu.actions() if a.text() == "新建会话")
        new_act.trigger()
        self.app.processEvents()
        self.assertNotEqual(dialog.controller.session.id, s_recent.id)
        self.assertEqual(dialog.controller.session.work_mode, "authoring")
        self.assertEqual(dialog.controller.session.project_id, "probe.alpha")

        # probe.beta 没有历史会话 → 双击自动新建并切为插件制作模式。
        beta_row = next(r for r in dialog._recent_rows if r["project"]["project_id"] == "probe.beta")
        dialog._on_project_double_clicked(beta_row["item"], 0)
        self.app.processEvents()
        self.assertEqual(dialog.controller.session.work_mode, "authoring")
        self.assertEqual(dialog.controller.session.project_id, "probe.beta")

        # 重命名分组 & 删除分组（保留插件回到顶层）。
        self.assertTrue(self.ar.project_groups.rename_group(group["id"], "常用工具"))
        dialog._sync_projects(force=True)
        top_group = next(
            dialog.project_tree.topLevelItem(i)
            for i in range(dialog.project_tree.topLevelItemCount())
            if dialog.project_tree.topLevelItem(i).data(0, _PROJECT_KIND_ROLE) == "group"
        )
        self.assertIn("常用工具 (1)", top_group.text(0))
        self.assertTrue(dialog._delete_project_group(group["id"]))
        self.assertEqual(self.ar.project_groups.group_of("probe.alpha"), "")
        self.assertTrue(any(r["project"]["project_id"] == "probe.alpha" for r in dialog._recent_rows))

        # 拖拽归组：直接模拟 _ProjectTree 的 project_dropped 信号。
        g2 = self.ar.project_groups.create_group("导出")
        dialog.project_tree.project_dropped.emit("probe.beta", g2["id"])
        self.assertEqual(self.ar.project_groups.group_of("probe.beta"), g2["id"])
        dialog.project_tree.project_dropped.emit("probe.beta", "")
        self.assertEqual(self.ar.project_groups.group_of("probe.beta"), "")

    def test_authored_plugin_recent_session_inference_autobind_and_delete_fallback(self):
        from bandscope.builtin.agent.sessions import tool_entry
        from tests.builtin.test_agent_support import write_probe_project

        self.ar.set_authorization_level("always")
        write_probe_project(self.ar, project_id="probe.alpha")
        write_probe_project(self.ar, project_id="probe.beta")

        # 旧会话未写入 project_id，仅包含成功的插件工具记录。
        s_tool = self.ar.create_session("工具旧会话", work_mode="authoring", activate=False, persist=True)
        s_tool.entries.append(
            tool_entry("write_project_file", {"project_id": "probe.alpha", "path": "entry.py"}, {"ok": True})
        )
        s_tool.updated = 100.0
        self.ar.sessions_store.save(s_tool)

        # 更近的旧会话未写入 project_id，仅包含插件卡记录。
        s_card = self.ar.create_session("卡片最近会话", work_mode="authoring", activate=False, persist=True)
        s_card.entries.append({"kind": "plugin", "card_id": "plugin-1", "project_id": "probe.alpha"})
        s_card.updated = 200.0
        self.ar.sessions_store.save(s_card)

        # 失败的插件工具调用不应被当作关联会话。
        s_fail = self.ar.create_session("失败调用会话", work_mode="authoring", activate=False, persist=True)
        s_fail.entries.append(
            tool_entry("write_project_file", {"project_id": "probe.alpha", "path": "entry.py"}, {"ok": False})
        )
        s_fail.updated = 300.0
        self.ar.sessions_store.save(s_fail)

        s_active = self.ar.create_session("当前分析", work_mode="analysis", activate=True, persist=True)
        dialog = self.make_dialog()
        self.app.processEvents()
        self.assertEqual(dialog.controller.session.id, s_active.id)

        def alpha_tip() -> str:
            row = next(r for r in dialog._recent_rows if r["project"]["project_id"] == "probe.alpha")
            return row["item"].toolTip(0)

        self.assertIn("关联会话：2 个", alpha_tip())

        # 搜索框过滤掉目标会话时，「回到最近会话」仍能正确切换并清理未读状态。
        self.ar._summary(s_card.id)["unread"] = True
        dialog.search.setText("不存在的关键词")
        self.app.processEvents()
        self.assertTrue(dialog._open_project_recent_session("probe.alpha"))
        self.app.processEvents()
        self.assertEqual(dialog.controller.session.id, s_card.id)
        self.assertEqual(dialog.controller.session.project_id, "probe.alpha")
        self.assertFalse(self.ar._summary(s_card.id).get("unread"))
        dialog.search.clear()
        self.app.processEvents()

        # 删除最新关联会话后，tooltip 计数立即更新，再点「回到最近会话」退回到次新会话。
        self.assertTrue(dialog.delete_session(s_card.id))
        self.app.processEvents()
        self.assertIn("关联会话：1 个", alpha_tip())
        self.assertTrue(dialog._open_project_recent_session("probe.alpha"))
        self.app.processEvents()
        self.assertEqual(dialog.controller.session.id, s_tool.id)
        self.assertEqual(dialog.controller.session.project_id, "probe.alpha")

        # 删除最后一个关联会话后，再点「回到最近会话」自动新建 authoring 会话。
        self.assertTrue(dialog.delete_session(s_tool.id))
        self.app.processEvents()
        self.assertIn("关联会话：0 个", alpha_tip())
        self.assertTrue(dialog._open_project_recent_session("probe.alpha"))
        self.app.processEvents()
        created = dialog.controller.session
        self.assertNotIn(created.id, {s_tool.id, s_card.id, s_fail.id})
        self.assertEqual(created.work_mode, "authoring")
        self.assertEqual(created.project_id, "probe.alpha")

        # 控制器在工具成功触发插件卡时自动绑定空的 project_id，且不覆盖已有显式绑定。
        s_auto = self.ar.create_session("自动绑定测试", work_mode="authoring", activate=True, persist=True)
        ctrl = self.ar.controller(s_auto.id)
        self.assertEqual(ctrl.session.project_id, "")
        ctrl._maybe_plugin_card("write_project_file", {"project_id": "probe.alpha"}, {"ok": True})
        self.assertEqual(ctrl.session.project_id, "probe.alpha")
        self.assertEqual(self.ar.sessions_store.load(s_auto.id).project_id, "probe.alpha")
        ctrl._maybe_plugin_card("write_project_file", {"project_id": "probe.beta"}, {"ok": True})
        self.assertEqual(ctrl.session.project_id, "probe.alpha")

    def test_source_menu_filters_the_workspace_and_revokes_page_access(self):
        source_id, page_id, view_id = self.load_home_data()
        dialog = self.make_dialog()
        session_id = dialog.controller.session_id

        def workspace():
            return self.ar.execute_tool("get_workspace", {}, session_id=session_id)

        self.assertEqual(dialog.selected_sources(), [])
        self.assertEqual(workspace()["sources"], [])
        action = next(action for action in dialog._source_menu().actions() if action.data() == source_id)
        self.assertIn(self.ar.workspace.list_sources()[0].display_name, action.text())
        action.trigger()
        self.assertIn(source_id, {source["source_id"] for source in workspace()["sources"]})
        self.assertTrue(self.ar.execute_tool("describe_page", {"page_id": page_id}, session_id=session_id)["ok"])
        self.assertTrue(self.ar.set_session_target(session_id, source_id, page_id)["ok"])
        action.trigger()
        hidden = workspace()
        self.assertEqual(hidden["sources"], [])
        self.assertEqual(hidden["pages"], [])
        self.assertNotIn(view_id, {view["view_id"] for view in hidden["views"]})
        self.assertIsNone(hidden["active_page"])
        self.assertIsNone(self.ar.session_binding(dialog.controller.session))
        for name, args in (("describe_page", {}), ("describe_page", {"page_id": page_id}),
                           ("manage_view", {"action": "activate_view", "view_id": view_id})):
            result = self.ar.execute_tool(name, args, session_id=session_id)
            self.assertEqual(result.get("error_code"), "not_authorized", result)
        dialog.new_session(title="另一个会话")
        dialog.toggle_source(source_id, True)
        self.assertEqual(workspace()["sources"], [])

    def _make_project_card(self, *, include_selftest=False):
        from tests.builtin.test_agent_support import write_probe_project

        self.ar.set_authorization_level("always")
        pid = "probe.dialog"
        self.ar.create_session("制作卡片", work_mode="authoring")
        write_probe_project(self.ar, project_id=pid, include_selftest=include_selftest)
        dialog = self.make_dialog()
        dialog.controller._maybe_plugin_card("check_project", {"project_id": pid}, self.ar.projects.check(pid))
        dialog.refresh_all()
        cid = next(key for key, value in dialog.controller.cards.items() if value.get("project_id") == pid)
        return dialog, pid, cid

    def test_project_card_viewers_and_reopen(self):
        from bandscope.builtin.agent.controller import ChatController

        dialog, pid, cid = self._make_project_card()
        previews = []

        def capture(preview):
            editor = preview.findChild(QtWidgets.QPlainTextEdit)
            previews.append((preview.windowTitle(), preview.size(), editor.isReadOnly(), editor.toPlainText()))

        with mock.patch.object(QtWidgets.QDialog, "exec_", capture):
            for action in ("source", "diff"):
                dialog._feed_cards[cid].menu_actions[action].trigger()
        self.assertEqual(len(previews), 2)
        self.assertTrue(previews[0][0].endswith(" · 源码"))
        self.assertIn("===== entry.py =====", previews[0][3])
        self.assertIn("===== plugin.json =====", previews[0][3])
        self.assertTrue(previews[1][0].endswith(" · 与上次成功修订的差异"))
        for _, size, read_only, _ in previews:
            self.assertEqual(size, QtCore.QSize(900, 640))
            self.assertTrue(read_only)
        restored = ChatController(self.ar, dialog.controller.session_id)
        self.addCleanup(restored.close)
        self.assertEqual(restored.cards[cid]["project_id"], pid)
        self.assertFalse(restored.cards[cid]["trial_loaded"])

    def test_project_card_opens_its_own_trial_panel_and_ends_trial(self):
        from bandscope.contracts.services import CORE_SHELL

        dialog, pid, cid = self._make_project_card(include_selftest=True)
        report = self.ar.test_plugin_interaction(pid, timeout=60)
        self.assertTrue(report.passed, report.details)
        result = dialog._dispatch("plugin_action", cid, "reload")
        self.assertTrue(result["ok"], result)
        window = self.runtime.services.lookup(CORE_SHELL)._ensure_window_raw()
        self.app.processEvents()
        panel = window.findChild(QtWidgets.QPushButton, "probe_button")
        self.assertIsNotNone(panel)
        self.assertTrue(dialog._feed_cards[cid].open_button.isEnabled())
        with mock.patch.object(window.right_scroll, "ensureWidgetVisible") as reveal:
            result = dialog._dispatch("plugin_action", cid, "open")
        self.assertTrue(result["ok"], result)
        reveal.assert_called_once_with(panel)
        self.assertEqual(panel.property("probe_click_count"), 0)
        result = dialog._dispatch("plugin_action", cid, "end_trial")
        self.assertTrue(result["ok"], result)
        self.assertFalse(dialog._feed_cards[cid].open_button.isEnabled())
        self.assertIsNone(self.runtime.active_instance(pid))

    def test_project_card_review_cancel_install_and_update(self):
        from tests.builtin.test_agent_support import write_probe_project

        dialog, pid, cid = self._make_project_card()
        def installed():
            return {item["plugin_id"]: item["version"] for item in self.runtime.plugin_manager().list_installed()}

        box = QtWidgets.QMessageBox
        self.assertNotIn(pid, installed())
        self.assertTrue(dialog._feed_cards[cid].install_button.isEnabled())
        self.assertFalse(dialog.controller.plugin_action(cid, "install")["ok"])
        with mock.patch.object(box, "question", return_value=box.No) as decline:
            result = dialog._dispatch("plugin_action", cid, "install")
        self.assertEqual(result.get("error_code"), "declined", result)
        self.assertIn(pid, decline.call_args.args[2])
        self.assertNotIn(pid, installed())
        with mock.patch.object(box, "question", return_value=box.Yes):
            result = dialog._dispatch("plugin_action", cid, "install")
        self.assertTrue(result["ok"], result)
        self.assertEqual(installed()[pid], "0.1.0")
        self.assertFalse(dialog._feed_cards[cid].install_button.isEnabled())
        write_probe_project(self.ar, project_id=pid, version="0.2.0", include_selftest=False)
        dialog.controller._maybe_plugin_card("check_project", {"project_id": pid}, self.ar.projects.check(pid))
        dialog.refresh_all()
        self.assertEqual(dialog._feed_cards[cid].install_button.text(), "更新安装")
        with mock.patch.object(box, "question", return_value=box.Yes) as update:
            result = dialog._dispatch("plugin_action", cid, "install")
        self.assertTrue(result["ok"], result)
        self.assertIn("0.1.0", update.call_args.args[2])
        self.assertEqual(installed()[pid], "0.2.0")
        dialog.new_session(title="跨会话核对已安装作品", work_mode="authoring")
        dialog.refresh_all()
        recent = next(row for row in dialog._recent_projects_cache if row["project_id"] == pid)
        self.assertEqual(recent["installed_version"], "0.2.0")
        with mock.patch.object(self.ar.projects.store, "list", side_effect=AssertionError("不应扫描所有工程")):
            dialog.controller._maybe_plugin_card("check_project", {"project_id": pid}, self.ar.projects.check(pid))
            dialog.refresh_all()
        widget = next(iter(dialog._feed_cards.values()))
        self.assertIn("已安装 v0.2.0", widget.install_caption.text())
        self.assertFalse(widget.install_button.isEnabled())

    def test_model_groups_typed_name_and_late_network_result(self):
        dialog = self.make_dialog()
        dialog.model.setCurrentText("custom-local")
        dialog.model.lineEdit().editingFinished.emit()
        self.assertEqual(self.ar.config.current().model, "custom-local")
        provider = self.ar.config.current()
        dialog._apply_models(provider.id, provider.endpoint, ["model-1", "model-2"])
        self.assertEqual(dialog.model.currentText(), "custom-local")
        self.assertEqual(dialog.model.itemText(0), "临时服务")
        self.assertEqual(dialog.model.itemData(2), (provider.id, "model-1"))
        self.assertFalse(dialog.model.model().item(0).isSelectable())
        dialog._apply_models(provider.id, "http://obsolete", ["stale"])
        self.assertEqual(dialog.model.findText("stale"), -1)

    def test_model_width_tracks_current_text_and_popup_tracks_the_catalog(self):
        dialog = self.make_dialog()
        dialog.resize(1280, 760)
        combo = dialog.model
        editor = combo.lineEdit()
        provider = dialog.config.current()
        name = "provider/" + "W" * 20
        combo.setCurrentText("tiny")
        dialog._apply_models(provider.id, provider.endpoint, ["tiny", name])
        self.app.processEvents()
        short_width = combo.width()

        combo.showPopup()
        try:
            self.app.processEvents()
            view = combo.view()
            self.assertGreater(view.width(), short_width)
            self.assertGreaterEqual(view.viewport().width(), view.fontMetrics().horizontalAdvance(name))
        finally:
            combo.hidePopup()

        combo.setCurrentIndex(combo.findText(name))
        self.app.processEvents()
        self.assertGreater(combo.width(), short_width)
        self.assertGreaterEqual(editor.width(), editor.fontMetrics().horizontalAdvance(name))
        self.assertEqual(combo.toolTip(), name)

        dialog.resize(800, 720)
        editor.setText(name * 8)
        self.app.processEvents()
        self.assertEqual(dialog.width(), 800)
        self.assertEqual(combo.currentText(), name * 8)
        self.assertLess(combo.geometry().right(), dialog.effort.x())
        self.assertGreaterEqual(dialog.effort.width(), dialog.effort.sizeHint().width())
        self.assertLess(dialog.go.geometry().right(), dialog.composer.width())

        combo.setCurrentText("tiny")
        self.app.sendEvent(combo, QtCore.QEvent(QtCore.QEvent.StyleChange))
        self.app.processEvents()
        self.assertEqual(combo.width(), short_width)
        dialog._apply_models(provider.id, provider.endpoint, ["tiny"])
        self.app.processEvents()
        combo.showPopup()
        try:
            self.assertEqual(combo.view().minimumWidth(), 260)
        finally:
            combo.hidePopup()

    def test_short_query_still_shows_full_model_suggestion(self):
        dialog = self.make_dialog()
        provider = dialog.config.current()
        name = "vendor/" + "W" * 20
        dialog._apply_models(provider.id, provider.endpoint, [name, "tiny"])
        self.app.processEvents()
        editor = dialog.model.lineEdit()
        editor.setText("ven")
        completer = editor.completer()
        completer.setCompletionPrefix(editor.text())
        completer.complete()
        popup = completer.popup()
        try:
            self.app.processEvents()
            self.assertTrue(popup.isVisible())
            self.assertEqual(completer.completionCount(), 1)
            self.assertGreaterEqual(popup.viewport().width(), popup.fontMetrics().horizontalAdvance(name))
        finally:
            popup.hide()

    def test_stream_batch_and_session_boundary(self):
        dialog = self.make_dialog()
        controller = dialog.controller
        controller.state = "running"
        dialog.refresh_all()
        self.assertTrue(dialog.sessions.isEnabled())
        self.assertTrue(dialog.search.isEnabled())
        self.assertTrue(dialog.fresh.isEnabled())
        self.assertTrue(dialog.busy.isVisible())
        with mock.patch.object(dialog, "_apply_delta", wraps=dialog._apply_delta) as paint:
            for i in range(100):
                controller._emit("delta", {"kind": "content", "text": str(i)})
            dialog._tick()
            self.assertEqual(paint.call_count, 1)
            self.assertEqual(dialog._live_assistant_view.source_text(), "".join(map(str, range(100))))
        controller._emit("delta", {"kind": "content", "text": "上一会话未绘制的内容"})
        def new_session(menu, _):
            parallel = menu.actions()[-1].menu()
            self.assertEqual(parallel.title(), "并行会话")
            parallel.actions()[0].trigger()
        with mock.patch.object(QtWidgets.QMenu, "exec_", new_session):
            dialog.gear.customContextMenuRequested.emit(QtCore.QPoint())
        self.assertNotEqual(controller.session_id, dialog.controller.session_id)
        dialog._tick()
        self.assertIsNone(dialog._live_assistant_view)
        self.assertTrue(dialog.sessions.isEnabled())

    def test_plan_card_revise_then_approve_in_place(self):
        def offer(name):
            call_id = "plan-1" if name == "初版" else "plan-2"
            return {"calls": [(call_id, "present_plan", {
                "goal": name, "deliverables": ["报告"], "scope": "只读", "excluded": [],
                "choices": [], "assumptions": [], "steps": [{"id": "s", "text": "检查", "milestone": True}],
                "changes": [], "verification": "复核"})]}
        controller, requests = self.controller([offer("初版"), offer("终版"), "已完成"])
        controller.set_builtin("plan")
        dialog = self.make_dialog()
        dialog.send_message("制定计划")
        self.assertEqual(controller.wait_idle(5), "waiting_plan")
        dialog.refresh_all()
        first = next(iter(dialog._feed_cards.values()))
        self.assertTrue(first.execute_button.isEnabled())
        self.assertEqual(first.card["goal"], "初版")
        first.revise_button.click()
        self.assertTrue(dialog.send_message("加入第二条能带的核对")["ok"])
        self.assertEqual(controller.wait_idle(5), "waiting_plan")
        dialog.refresh_all()
        self.assertEqual(len(requests), 2)
        self.assertEqual(len(dialog._feed_cards), 2)
        self.assertFalse(first.execute_button.isEnabled())
        final = list(dialog._feed_cards.values())[-1]
        self.assertEqual(final.card["version"], 2)
        self.assertTrue(final.execute_button.isEnabled())
        final.execute_button.click()
        self.assertEqual(controller.wait_idle(5), "idle")
        dialog.refresh_all()
        self.assertEqual(final.card["status"], "approved")
        self.assertFalse(final.execute_button.isEnabled())
        self.assertLess(dialog.feed_layout.indexOf(first), dialog.feed_layout.indexOf(final))

    def test_choice_and_skill_controls_dispatch_to_live_controller(self):
        dialog = self.make_dialog()
        ctrl = dialog.controller
        ctrl._record_card({"kind": "choice", "card_id": "c1", "prompt": "请选择",
                           "options": [{"id": "a", "label": "选项一"}], "allow_text": False})
        ctrl._record_card({"kind": "skill", "card_id": "s1", "name": "测试技能",
                           "summary": "测试", "body": "步骤一"})
        self.ar.skill_store.save("测试技能", "摘要", "旧步骤")
        dialog.refresh_all()
        choice = dialog._feed_cards["c1"]
        choice.option_widgets["a"].click()
        choice.confirm_button.click()
        self.assertEqual(ctrl.cards["c1"]["choice"]["option"], "a")
        self.assertEqual(choice.card["status"], "resolved")
        skill = dialog._feed_cards["s1"]
        skill.body_edit.setPlainText("已编辑的新步骤")
        skill.save_button.click()
        self.assertIsNotNone(skill.replace_button)
        self.assertEqual(skill.body_edit.toPlainText(), "已编辑的新步骤")
        skill.replace_button.click()
        self.assertEqual(ctrl.cards["s1"]["status"], "saved")
        self.assertEqual(self.ar.skill_store.get(ctrl.cards["s1"]["skill_id"]).body, "已编辑的新步骤")

    def test_export_error_never_falls_back_to_live_or_unrelated_session(self):
        dialog = self.make_dialog()
        with mock.patch("bandscope.builtin.agent.dialog.ExportDialog") as factory:
            dialog._request_export("removed-session")
            self.assertEqual(dialog._last_hint_code, "export_failed")
            with mock.patch("bandscope.builtin.agent.dialog.copy.deepcopy", side_effect=ValueError("快照失败")):
                dialog._request_export()
            self.assertIn("快照失败", dialog.send_hint.text())
        factory.assert_not_called()

    def test_export_preview_redacts_temporary_key_and_freezes_transcript(self):
        dialog = self.make_dialog()
        session = dialog.controller.session
        key = "temporary-model-secret"
        self.ar.config.set_unsaved(Provider("2" * 16, "本地", "http://localhost", "model", key))
        session.entries.append({"kind": "user", "text": "原始问题 " + key, "time": 1234.0})
        preview = dialog.open_export_dialog()
        self.addCleanup(preview.close)
        self.assertEqual(preview.size(), QtCore.QSize(760, 620))
        self.assertIn("原始问题", preview.preview.toPlainText())
        self.assertNotIn(key, preview.preview.toPlainText())
        self.assertEqual(preview.save_button.text(), "导出…")
        preview.note.setPlainText("测试备注")
        self.assertEqual(preview.bundle().text("note.txt"), "测试备注")
        self.assertEqual(preview.bundle().text("session.md"), preview.preview.toPlainText())

    def test_card_dock_priority_switching_collapse_and_fall_back_to_feed(self):
        dialog = self.make_dialog()
        ctrl = dialog.controller
        ctrl._record_card({"kind": "skill", "card_id": "sk1", "name": "示例技能",
                           "summary": "摘要", "body": "步骤"})
        ctrl._record_card({"kind": "plan", "card_id": "pl1", "version": 1,
                           "plan": {"goal": "计划目标", "steps": []}, "status": "open"})
        ctrl._record_card({"kind": "choice", "card_id": "ch1", "prompt": "请选择路径",
                           "options": [{"id": "a", "label": "路径 A"}], "allow_text": False})
        ctrl._record_card({"kind": "question", "card_id": "qu1", "status": "open",
                           "questions": [{"id": "q1", "prompt": "问题一", "options": [{"id": "x", "label": "X"}]}]})
        ctrl._record_card({"kind": "permission", "card_id": "pm1", "status": "open",
                           "tool": "export_1d", "message": "确认导出"})
        # Subsequent assistant messages must not push docked cards into scrollback.
        ctrl._record_entry({"kind": "assistant", "text": "后续输出 1"})
        ctrl._record_entry({"kind": "assistant", "text": "后续输出 2"})
        dialog.refresh_all()

        self.assertFalse(dialog.card_dock.isHidden())
        self.assertEqual(dialog._dock_card_ids, ["pm1", "qu1", "ch1", "pl1", "sk1"])
        self.assertEqual(dialog._dock_card_id, "pm1")
        self.assertEqual(dialog.card_dock_title.text(), "等待操作许可")
        self.assertEqual(dialog.card_dock_count.text(), "1/5")
        self.assertFalse(dialog.card_dock_prev.isHidden())
        self.assertFalse(dialog.card_dock_next.isHidden())
        for cid in ("pm1", "qu1", "ch1", "pl1", "sk1"):
            self.assertEqual(dialog.feed_layout.indexOf(dialog._feed_cards[cid]), -1, cid)

        # Cycle dock to question -> placeholder reflects open question.
        dialog.card_dock_next.click()
        self.assertEqual(dialog._dock_card_id, "qu1")
        self.assertEqual(dialog.card_dock_count.text(), "2/5")
        self.assertIn("回答", dialog.prompt.placeholderText())

        # Cycle to choice -> placeholder reflects choice.
        dialog.card_dock_next.click()
        self.assertEqual(dialog._dock_card_id, "ch1")
        self.assertIn("选择", dialog.prompt.placeholderText())

        # Collapse and expand dock scroll container.
        dialog.card_dock_toggle.click()
        self.assertTrue(dialog.card_dock_scroll.isHidden())
        self.assertEqual(dialog.card_dock_toggle.text(), "展开")
        dialog.card_dock_toggle.click()
        self.assertFalse(dialog.card_dock_scroll.isHidden())
        self.assertEqual(dialog.card_dock_toggle.text(), "收起")

        # Mark non-live historical open card in entries only: must stay disabled in feed, never dock.
        ctrl.session.entries.append({
            "kind": "question", "card_id": "stale-q", "status": "open",
            "questions": [{"id": "s1", "prompt": "旧问题", "options": [{"id": "o1", "label": "O1"}]}],
        })
        # Close all live cards -> all live cards fall back to feed and dock hides.
        ctrl._update_card("pm1", status="approved")
        ctrl._update_card("qu1", status="answered", answers={"q1": {"selected": ["x"], "text": ""}})
        ctrl._update_card("ch1", status="resolved", choice={"option": "a", "text": ""})
        ctrl._update_card("pl1", status="approved")
        ctrl._update_card("sk1", status="saved")
        dialog.refresh_all()

        self.assertTrue(dialog.card_dock.isHidden())
        self.assertEqual(dialog.prompt.placeholderText(), "描述你想进行的分析…")
        for cid in ("pm1", "qu1", "ch1", "pl1", "sk1"):
            self.assertGreaterEqual(dialog.feed_layout.indexOf(dialog._feed_cards[cid]), 0, cid)
        stale_widget = dialog._feed_cards["stale-q"]
        self.assertGreaterEqual(dialog.feed_layout.indexOf(stale_widget), 0)
        self.assertFalse(stale_widget.isEnabled())

    def test_card_dock_follows_session_switch_and_returns_question_supplement(self):
        dialog = self.make_dialog()
        ctrl_a = dialog.controller
        sid_a = ctrl_a.session_id
        card = ctrl_a._record_card({
            "kind": "question", "card_id": "q-sup", "status": "open", "call_id": "call-1",
            "questions": [
                {"id": "q1", "prompt": "选一个", "options": [{"id": "a", "label": "A"}], "allow_text": False},
                {"id": "q2", "prompt": "选另一个", "options": [{"id": "b", "label": "B"}], "allow_text": False},
            ],
        })
        ctrl_a._held_call = {"call_id": "call-1", "name": "ask_user", "args": {}, "card_id": card["card_id"]}
        ctrl_a._set_state("waiting_question")
        self.assertTrue(ctrl_a._supplement_open_question("补充说明内容"))
        dialog.refresh_all()
        self.assertFalse(dialog.card_dock.isHidden())
        self.assertEqual(dialog._dock_card_id, "q-sup")
        question = dialog._feed_cards["q-sup"]
        question.option_widgets["q1"]["a"].click()
        question.next_button.click()

        # Switching to a fresh session hides the dock cleanly.
        dialog.new_session(title="空会话", work_mode="analysis")
        dialog.refresh_all()
        self.assertTrue(dialog.card_dock.isHidden())
        self.assertEqual(dialog._dock_card_id, "")
        self.assertEqual(question.dispatch("cancel_card", "q-sup")["error_code"], "stale_instance")

        # Switching back restores the docked question card.
        self.assertTrue(dialog._select_session(sid_a))
        dialog.refresh_all()
        self.assertFalse(dialog.card_dock.isHidden())
        self.assertEqual(dialog._dock_card_id, "q-sup")
        self.assertIs(dialog._feed_cards["q-sup"], question)
        self.assertTrue(question.option_widgets["q1"]["a"].isChecked())
        self.assertEqual(question.step_label.text(), "2/2")

        # Answering includes the stored supplement and closes the card.
        res = ctrl_a.answer_question("q-sup", {"q1": {"selected": ["a"]}, "q2": {"selected": ["b"]}})
        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("supplement"), "补充说明内容")
        dialog.refresh_all()
        self.assertTrue(dialog.card_dock.isHidden())

    def test_sidebar_click_switch_while_active_states(self):
        """Real mouse clicks switch sidebar sessions across active states without disturbing tasks."""
        from PyQt5 import QtTest

        dialog = self.make_dialog()
        dialog.show()
        QtWidgets.QApplication.processEvents()
        session_a = dialog.controller.session
        session_a.title = "会话Alpha"
        self.ar.sessions_store.save(session_a)
        ctrl_a = dialog.controller
        session_b = self.ar.create_session("会话Beta", work_mode="analysis", activate=False, persist=True)
        dialog.refresh_sessions()
        QtWidgets.QApplication.processEvents()

        def click_session(target_id):
            for row in range(dialog.sessions.count()):
                item = dialog.sessions.item(row)
                if item.data(QtCore.Qt.UserRole) == target_id:
                    rect = dialog.sessions.visualItemRect(item)
                    QtTest.QTest.mouseClick(dialog.sessions.viewport(), QtCore.Qt.LeftButton, pos=rect.center())
                    QtWidgets.QApplication.processEvents()
                    return True
            return False

        # Save draft in B first, then return to A.
        self.assertTrue(click_session(session_b.id))
        dialog.input.setPlainText("B 的草稿")
        self.assertTrue(click_session(session_a.id))
        dialog.input.setPlainText("A 的草稿")

        # Every active/waiting state keeps sidebar navigation enabled and clickable.
        for active_state in ("running", "waiting_background", "waiting_question", "waiting_permission"):
            ctrl_a.state = active_state
            dialog.refresh_all()
            self.assertTrue(dialog.sessions.isEnabled(), active_state)
            self.assertTrue(dialog.search.isEnabled(), active_state)
            self.assertTrue(dialog.fresh.isEnabled(), active_state)
            self.assertEqual(dialog.go.property("goState"), "stop", active_state)
            self.assertTrue(click_session(session_b.id), active_state)
            self.assertEqual(dialog.controller.session_id, session_b.id)
            self.assertEqual(dialog.input.toPlainText(), "B 的草稿")
            self.assertEqual(dialog.go.property("goState"), "send")
            self.assertEqual(ctrl_a.state, active_state)
            # Search filtering remains usable while A is active.
            dialog.search.setText("Alpha")
            QtWidgets.QApplication.processEvents()
            visible_ids = [
                dialog.sessions.item(r).data(QtCore.Qt.UserRole)
                for r in range(dialog.sessions.count())
                if not dialog.sessions.item(r).isHidden()
            ]
            self.assertEqual(visible_ids, [session_a.id])
            dialog.search.clear()
            QtWidgets.QApplication.processEvents()
            self.assertTrue(click_session(session_a.id), active_state)
            self.assertEqual(dialog.controller.session_id, session_a.id)
            self.assertEqual(dialog.input.toPlainText(), "A 的草稿")

        # Work mode lock remains enforced on the running session A while B stays unlocked.
        ctrl_a.state = "running"
        dialog.refresh_all()
        self.assertTrue(bool(dialog.work_bubble.property("locked")))
        self.assertTrue(click_session(session_b.id))
        dialog.refresh_all()
        self.assertFalse(bool(dialog.work_bubble.property("locked")))
        # Recovering state stays active on A without disabling navigation.
        ctrl_a.state = "recovering"
        self.assertTrue(click_session(session_a.id))
        dialog.refresh_all()
        self.assertTrue(dialog.sessions.isEnabled())
        self.assertTrue(dialog.search.isEnabled())
        self.assertTrue(dialog.fresh.isEnabled())
        self.assertTrue(bool(dialog.work_bubble.property("locked")))
        ctrl_a.state = "idle"


if __name__ == "__main__":
    unittest.main()
