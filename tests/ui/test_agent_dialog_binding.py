# -*- coding: utf-8 -*-
"""Agent 窗口输入区与控制器绑定：工作模式/数据源气泡、Skill 气泡、斜杠候选、模式锁定、授权切换。"""
import json
import os
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtGui import QInputMethodEvent, QTextCursor
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import (
    QAbstractSpinBox, QApplication, QCheckBox, QComboBox, QLabel, QMenu, QPushButton, QWidget,
)

from bandscope.agent.credentials import Provider, ProviderStore
from bandscope.agent.deepseek import ENDPOINT, MODEL
from bandscope.agent.sessions import Session, SessionStore
from bandscope.agent.skills import SkillStore
from bandscope.ui.agent_config import AgentConfig
from bandscope.ui.agent_dialog import AgentDialog
from tests.support.agent import MemoryStore


class _Settings:
    def __init__(self):
        self.store = {}

    def value(self, key, default=None):
        return self.store.get(key, default)

    def setValue(self, key, value):
        self.store[key] = value


class _Toasts:
    def __init__(self):
        self.shown = []

    def show(self, text, level="info", title=None, duration_ms=None):
        self.shown.append((text, level, title))


class FakeSource:
    def __init__(self, alias, session_id):
        self.alias = alias
        self.session_id = session_id


class FakeSources:
    def __init__(self, *sources):
        self.items = list(sources)
        self.active_id = self.items[0].session_id if self.items else None

    def __iter__(self):
        return iter(self.items)

    def __len__(self):
        return len(self.items)


class FakeHost(QWidget):
    def __init__(self, config, *, sources=(), skill_store=None, settings=None):
        super().__init__()
        self.agent_config = config
        self.source_manager = FakeSources(*sources)
        self.skill_store = skill_store
        self.settings = settings or _Settings()
        self.toast_manager = _Toasts()
        self.opened = 0
        self.located = []
        self.agent_dialog = None

    def open_agent(self):
        self.opened += 1
        dialog = self.agent_dialog
        if dialog is not None:
            dialog.refresh_sources()
            dialog.showNormal()
            dialog.raise_()
            dialog.activateWindow()

    def open_settings(self):
        return None

    def locate_artifact(self, artifact):
        self.located.append(artifact)
        return True


class FakeController:
    """In-memory TaskController implementing the §8.6 command/event/snapshot contract."""

    def __init__(self, window, config, *, store=None, listener=None, clock=None, transport=None):
        self.window = window
        self.config = config
        self.store = store
        self.listener = listener
        self.clock = clock
        self.transport = transport
        self.calls = []
        self.cards = {}
        self.session_selects = []
        self.tick_count = 0
        self.send_ok = True
        self.skill_names = {}
        self.effort = None
        self.effort_calls = []
        self.mcp_grant_token = object()
        self.mcp_client = None
        self.pair_calls = []
        self.mcp_calls = []
        self.recent_projects_list = []
        self.recent_calls = 0
        self.open_directory_calls = 0
        self._sessions = {}
        self._session_id = None
        self._snapshot = {
            "running": False, "state": "idle", "work_mode": "analysis", "policy": "auto",
            "builtin": None, "skills": [], "sources": [], "source_count": 0, "usage": {},
            "can_send": True, "can_stop": False, "pending_cards": [], "restorable": False,
            "session_id": None, "title": None, "tokens": 0, "project": None,
            "target": {"status": "none", "source_id": "", "page_id": "", "page_title": "",
                       "sample_alias": "", "data_scope_id": None},
            "target_pages": [], "current_target": None,
        }

    # -- contract surface
    def snapshot(self):
        snap = dict(self._snapshot)
        snap["skills"] = list(snap["skills"])
        snap["sources"] = list(snap["sources"])
        snap["pending_cards"] = list(snap["pending_cards"])
        snap["usage"] = dict(snap["usage"]) if isinstance(snap["usage"], dict) else snap["usage"]
        if isinstance(snap.get("target"), dict):
            snap["target"] = dict(snap["target"])
        snap["target_pages"] = [
            dict(group, pages=[dict(page) for page in group.get("pages", [])])
            for group in (snap.get("target_pages") or []) if isinstance(group, dict)]
        if isinstance(snap.get("current_target"), dict):
            snap["current_target"] = dict(snap["current_target"])
        return snap

    def tick(self):
        self.tick_count += 1

    def emit(self, event):
        if callable(self.listener):
            self.listener(event)

    def update(self, **fields):
        self._snapshot.update(fields)
        self._push_state()

    def _push_state(self):
        self.emit({"type": "state", "snapshot": self.snapshot()})

    def _record(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))

    def push_entry(self, entry):
        self.emit({"type": "entry", "entry": entry})

    def push_card(self, card):
        self.cards[str(card.get("id"))] = card
        self.emit({"type": "card", "card": card})

    def push_notice(self, text, code=""):
        self.emit({"type": "notice", "text": text, "code": code})

    def commands(self, name=None):
        if name is None:
            return list(self.calls)
        return [call for call in self.calls if call[0] == name]

    def send(self, text):
        self._record("send", text)
        if not self.send_ok:
            return False
        names = []
        if self._snapshot["builtin"] in ("plan", "goal"):
            names.append("计划模式" if self._snapshot["builtin"] == "plan" else "目标模式")
        for sid in self._snapshot["skills"]:
            names.append(self.skill_names.get(sid, sid))
        self._snapshot["skills"] = []
        self.push_entry({"kind": "user", "text": text, "skills": names})
        self.update(running=True, state="running", can_stop=True)
        return True

    def stop(self):
        self._record("stop")
        self.update(running=False, state="stopped", can_stop=False)

    def pause(self):
        self._record("pause")
        self.update(running=True, state="paused", can_stop=True)

    def resume(self):
        self._record("resume")
        self.update(running=True, state="running", can_stop=True)

    def set_work_mode(self, mode):
        self._record("set_work_mode", mode)
        self.update(work_mode=mode)

    def set_policy(self, level):
        self._record("set_policy", level)
        self.update(policy=level)

    def set_builtin(self, name):
        self._record("set_builtin", name)
        self.update(builtin=name)

    def set_skills(self, ids):
        unique = []
        for item in ids or []:
            if item not in unique:
                unique.append(item)
        self._record("set_skills", list(ids))
        self.update(skills=unique)

    def toggle_source(self, source_id, on):
        self._record("toggle_source", source_id, bool(on))
        selected = list(self._snapshot["sources"])
        if on and source_id not in selected:
            selected.append(source_id)
        if not on and source_id in selected:
            selected.remove(source_id)
        self.update(sources=selected, source_count=len(selected))

    def set_directory(self, path):
        self._record("set_directory", path)
        self.config.set_directory(path)
        self._push_state()

    def set_target(self, source_id, page_id):
        self._record("set_target", source_id, page_id)

    def set_target_current(self):
        self._record("set_target_current")

    def open_result(self, page_id):
        self._record("open_result", page_id)

    def answer(self, card_id, answers):
        self._record("answer", card_id, answers)
        card = self.cards.get(str(card_id))
        if card is not None:
            updated = dict(card, status="answered", answers=answers)
            self.cards[str(card_id)] = updated
            self.emit({"type": "card", "card": updated})

    def cancel_card(self, card_id):
        self._record("cancel_card", card_id)
        card = self.cards.get(str(card_id))
        if card is not None and card.get("kind") in ("question", "choice", "skill_preview"):
            updated = dict(card, status="cancelled")
            self.cards[str(card_id)] = updated
            self.emit({"type": "card", "card": updated})

    def plan_action(self, card_id, version, action):
        self._record("plan_action", card_id, version, action)

    def skill_action(self, card_id, action, **edits):
        self._record("skill_action", card_id, action, **edits)

    def plugin_action(self, card_id, action):
        self._record("plugin_action", card_id, action)

    def choice_action(self, card_id, choice):
        self._record("choice_action", card_id, choice)

    def approve(self, card_id):
        self._record("approve", card_id)
        card = self.cards.get(str(card_id))
        if card is not None:
            updated = dict(card, status="approved")
            self.cards[str(card_id)] = updated
            self.emit({"type": "card", "card": updated})

    def decline(self, card_id):
        self._record("decline", card_id)
        card = self.cards.get(str(card_id))
        if card is not None:
            updated = dict(card, status="declined")
            self.cards[str(card_id)] = updated
            self.emit({"type": "card", "card": updated})

    def set_project(self, project_id):
        self._record("set_project", project_id)
        if project_id is None:
            self.update(project=None)
            return
        item = next((project for project in self.recent_projects_list
                     if str(project.get("project_id")) == str(project_id)), None)
        if item is not None:
            status = item.get("status") or ("ok" if item.get("complete", True) else "incomplete")
            project = {"project_id": str(item.get("project_id")),
                       "name": str(item.get("name") or ""),
                       "version": str(item.get("version") or ""),
                       "status": status}
        else:
            project = {"project_id": str(project_id), "name": "", "version": "",
                       "status": "missing"}
        self.update(project=project)

    def recent_projects(self):
        self.recent_calls += 1
        return [dict(item) for item in self.recent_projects_list]

    def set_effort(self, effort):
        self.effort = effort
        self.effort_calls.append(effort)
        self._record("set_effort", effort)

    def pair_mcp(self, client):
        self.mcp_client = client
        self.pair_calls.append(client)
        self._record("pair_mcp", client)
        return self.mcp_grant_token

    def mcp_grant(self, client):
        self.mcp_calls.append(client)
        self._record("mcp_grant", client)
        return self.mcp_grant_token

    def restore_continue(self):
        self._record("restore_continue")

    def restore_end(self):
        self._record("restore_end")

    def close(self):
        self._record("close")

    def select_session(self, session_id):
        self.session_selects.append(session_id)
        if self._session_id is not None:
            self._sessions[self._session_id] = {
                "builtin": self._snapshot["builtin"], "skills": list(self._snapshot["skills"]),
                "work_mode": self._snapshot["work_mode"],
            }
        self._session_id = session_id
        stored = self._sessions.get(session_id, {})
        self._snapshot["builtin"] = stored.get("builtin")
        self._snapshot["skills"] = list(stored.get("skills", []))
        self._snapshot["work_mode"] = stored.get("work_mode", "analysis")
        session = None
        if session_id:
            try:
                session = self.config.sessions.load(session_id)
            except Exception:
                session = None
        if session is not None:
            self._snapshot["session_id"] = session.id
            self._snapshot["title"] = session.title
            self._snapshot["tokens"] = session.tokens
            for entry in session.entries:
                self.push_entry(entry)
        else:
            self._snapshot["session_id"] = session_id
        self._push_state()


def _fake_models(key, endpoint, timeout=30):
    return [MODEL]


def make_dialog(case, *, providers=True, skills=(), sources=(), with_sessions=()):
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    root = Path(tmp.name)
    store = MemoryStore()
    if providers:
        store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "test-only"))
    settings = _Settings()
    skill_store = SkillStore(root / "skills")
    config = AgentConfig(settings, store=store, sessions=SessionStore(root / "sessions"),
                         skill_store=skill_store)
    for title in with_sessions:
        session = Session(title=title)
        session.entries.append({"kind": "user", "text": f"{title}的问题"})
        config.sessions.save(session)
    created = []
    for name, summary, body in skills:
        created.append(skill_store.save(name, summary, body))
    patcher = patch("bandscope.ui.agent_dialog.list_models", _fake_models)
    patcher.start()
    case.addCleanup(patcher.stop)
    host = FakeHost(config, sources=sources, skill_store=skill_store, settings=settings)
    controller = FakeController(host, config)
    panel = AgentDialog(host, controller=controller, skill_store=skill_store)
    controller.listener = panel._on_event
    controller.skill_names = {item.id: item.name for item in created}
    host.agent_dialog = panel
    case.addCleanup(panel.close)
    case.addCleanup(host.close)
    return SimpleNamespace(panel=panel, controller=controller, host=host, config=config,
                           store=store, skill_store=skill_store, root=root, skills=created,
                           settings=settings)


SKILLS = (("EDC 积分", "提取 EDC 并积分", "1. 读取数据。\n2. 导出结果。"),
          ("本底扣除", "扣除背景", "1. 扣除本底。"))
SOURCES = (FakeSource("WSe2", "src-1"), FakeSource("Map", "src-2"))


def _prompt_text(panel, text, cursor=None):
    panel.prompt.setPlainText(text)
    cursor_pos = len(text) if cursor is None else cursor
    cursor = panel.prompt.textCursor()
    cursor.setPosition(cursor_pos)
    panel.prompt.setTextCursor(cursor)
    QApplication.instance().processEvents()


def _key(widget, key, modifiers=Qt.NoModifier):
    QTest.keyClick(widget, key, modifiers)
    QApplication.instance().processEvents()


class InputAreaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.fx = make_dialog(self, skills=SKILLS, sources=SOURCES)
        self.panel = self.fx.panel
        self.controller = self.fx.controller
        self.skill_ids = [item.id for item in self.fx.skills]
        self.panel.resize(980, 720)
        self.panel.show()
        self.app.processEvents()

    def _menu(self, button, builder):
        opened = []
        with patch.object(QMenu, "exec_", lambda menu, *args: opened.append(menu)):
            button.click()
        return opened[-1] if opened else builder()

    def test_two_bubbles_sit_above_the_composer_and_legacy_controls_are_gone(self):
        panel = self.panel
        self.assertIsInstance(panel.work_bubble, QPushButton)
        self.assertIsInstance(panel.source_bubble, QPushButton)
        work_pos = panel.work_bubble.mapTo(panel, QPoint(0, 0))
        source_pos = panel.source_bubble.mapTo(panel, QPoint(0, 0))
        composer_pos = panel.composer.mapTo(panel, QPoint(0, 0))
        self.assertLess(work_pos.y(), composer_pos.y())
        self.assertLess(source_pos.y(), composer_pos.y())
        self.assertLess(work_pos.x(), source_pos.x())
        self.assertEqual(panel.findChildren(QCheckBox), [])
        texts = [button.text() for button in panel.findChildren(QPushButton)]
        self.assertNotIn("保存为流程", texts)
        self.assertFalse(hasattr(panel, "draft"))
        self.assertFalse(hasattr(panel, "synthetic"))
        self.assertFalse(hasattr(panel, "make_flow"))
        self.assertEqual([panel.mode.itemText(i) for i in range(panel.mode.count())],
                         ["每次询问", "自动授权", "始终允许"])
        self.assertEqual(panel.mode.currentData(), "auto")
        self.assertIn("处理分析", panel.work_bubble.text())
        self.assertIn("数据源 · 0", panel.source_bubble.text())
        for widget in panel.findChildren(QComboBox) + panel.findChildren(QAbstractSpinBox):
            self.assertIsInstance(widget, QComboBox, widget)

    def test_work_mode_bubble_is_a_single_select_with_two_checked_options(self):
        panel, controller = self.panel, self.controller
        menu = self._menu(panel.work_bubble, panel._work_menu)
        actions = menu.actions()
        self.assertEqual([action.text() for action in actions], ["处理分析", "插件制作"])
        self.assertTrue(all(action.isCheckable() for action in actions))
        self.assertEqual([action.isChecked() for action in actions], [True, False])
        actions[1].trigger()
        self.assertEqual(controller.commands("set_work_mode"),
                         [("set_work_mode", ("authoring",), {})])
        self.assertIn("插件制作", panel.work_bubble.text())
        menu = panel._work_menu()
        self.assertEqual([action.isChecked() for action in menu.actions()], [False, True])

    def test_work_mode_is_locked_while_running_and_switch_keeps_text(self):
        panel, controller = self.panel, self.controller
        _prompt_text(panel, "保留这段正文")
        controller.update(running=True, state="running", can_stop=True)
        menu = panel._work_menu()
        self.assertFalse(any(action.isEnabled() for action in menu.actions()))
        self.assertFalse(panel._choose_work_mode("authoring"))
        self.assertEqual(controller.commands("set_work_mode"), [])
        self.assertIn("处理分析", panel.work_bubble.text())
        self.assertEqual(panel.prompt.toPlainText(), "保留这段正文")
        controller.update(state="paused", running=True)
        menu = panel._work_menu()
        self.assertTrue(all(action.isEnabled() for action in menu.actions()))
        self.assertTrue(panel._choose_work_mode("authoring"))
        self.assertEqual(controller.commands("set_work_mode")[0][1], ("authoring",))
        self.assertIn("插件制作", panel.work_bubble.text())
        self.assertEqual(panel.prompt.toPlainText(), "保留这段正文")

    def test_source_bubble_is_multi_select_with_refresh_and_shows_count(self):
        panel, controller = self.panel, self.controller
        controller.update(sources=["src-1"], source_count=1)
        self.assertIn("数据源 · 1", panel.source_bubble.text())
        menu = self._menu(panel.source_bubble, panel._source_menu)
        actions = menu.actions()
        source_actions = [action for action in actions if action.text() and action.data() != "refresh"]
        self.assertEqual([action.text() for action in source_actions],
                         ["WSe2  ·  src-1", "Map  ·  src-2"])
        self.assertTrue(all(action.isCheckable() for action in source_actions))
        self.assertEqual([action.isChecked() for action in source_actions], [True, False])
        self.assertEqual(actions[-1].text(), "刷新列表")
        source_actions[1].setChecked(True)
        self.assertEqual(controller.commands("toggle_source")[0][1], ("src-2", True))
        self.assertIn("数据源 · 2", panel.source_bubble.text())
        source_actions[0].setChecked(False)
        self.assertEqual(controller.commands("toggle_source")[-1][1], ("src-1", False))
        self.assertIn("数据源 · 1", panel.source_bubble.text())
        calls = []
        panel.refresh_sources = lambda: calls.append(True)
        menu = panel._source_menu()
        menu.actions()[-1].trigger()
        self.assertEqual(calls, [True])

    def test_target_bubble_text_menu_and_running_notice(self):
        panel, controller = self.panel, self.controller
        self.assertEqual(panel.target_bubble.text(), "处理对象 · 未选择")
        self.assertIsInstance(panel.target_bubble, QPushButton)
        self.assertLess(panel.source_bubble.mapTo(panel, QPoint(0, 0)).x(),
                        panel.target_bubble.mapTo(panel, QPoint(0, 0)).x())
        self.assertLess(panel.target_bubble.mapTo(panel, QPoint(0, 0)).y(),
                        panel.composer.mapTo(panel, QPoint(0, 0)).y())
        ok_target = {"status": "ok", "source_id": "src-1", "page_id": "p-a",
                     "page_title": "XY 切片", "sample_alias": "样品 A", "data_scope_id": "full"}
        groups = [{"source_id": "src-1", "alias": "WSe2",
                   "pages": [{"page_id": "p-a", "title": "XY 切片"},
                             {"page_id": "p-b", "title": "原始视图"}]},
                  {"source_id": "src-2", "alias": "Map",
                   "pages": [{"page_id": "p-c", "title": "Map 切面"}]}]
        controller.update(target=ok_target, target_pages=groups)
        self.assertIn("处理对象 · 样品 A / XY 切片", panel.target_bubble.text())
        menu = self._menu(panel.target_bubble, panel._target_menu)
        actions = menu.actions()
        self.assertEqual(actions[0].text(), "使用当前显示的图")
        page_actions = [action for action in actions if action.data() and action.data() != "refresh"
                        and isinstance(action.data(), tuple)]
        self.assertEqual([action.text() for action in page_actions],
                         ["XY 切片", "原始视图", "Map 切面"])
        self.assertEqual([action.isChecked() for action in page_actions], [True, False, False])
        page_actions[1].trigger()
        self.assertEqual(controller.commands("set_target")[-1][1], ("src-1", "p-b"))
        actions[0].trigger()
        self.assertEqual(len(controller.commands("set_target_current")), 1)
        self.assertEqual(actions[-1].text(), "刷新列表")
        # While a task is running, choosing another target still dispatches and the notice is shown.
        controller.update(running=True, state="running", can_stop=True)
        page_actions[2].trigger()
        self.assertEqual(controller.commands("set_target")[-1][1], ("src-2", "p-c"))
        controller.push_notice("当前任务仍处理「样品 A / XY 切片」。", "target_changed_for_next")
        self.app.processEvents()
        labels = [label.text() for label in panel.feed.findChildren(QLabel)]
        self.assertTrue(any("当前任务仍处理「样品 A / XY 切片」。" in text for text in labels))
        # Unconfirmed targets explain the original target and offer a fresh choice.
        controller.update(target={"status": "unconfirmed", "source_id": "src-1", "page_id": "p-a",
                                  "page_title": "XY 切片", "sample_alias": "样品 A",
                                  "data_scope_id": None})
        self.assertIn("处理对象 · 需重新确认（原：样品 A / XY 切片）", panel.target_bubble.text())

    def test_result_notice_renders_view_result_button(self):
        panel, controller = self.panel, self.controller
        controller.push_entry({"kind": "notice", "text": "任务已完成，结果页「EDC 结果」已生成。",
                               "code": "result_ready", "result_page_id": "r" * 32,
                               "result_title": "EDC 结果", "time": 1.0})
        self.app.processEvents()
        buttons = [button for button in panel.feed.findChildren(QPushButton)
                   if button.text() == "查看结果"]
        self.assertEqual(len(buttons), 1)
        labels = [label.text() for label in panel.feed.findChildren(QLabel)]
        self.assertTrue(any("任务已完成，结果页「EDC 结果」已生成。" in text for text in labels))
        buttons[0].click()
        self.app.processEvents()
        self.assertEqual(controller.commands("open_result")[-1][1], ("r" * 32,))

    def test_plus_menu_lists_only_skills_in_order(self):
        panel, controller = self.panel, self.controller
        menu = self._menu(panel.plus, panel._skill_menu)
        texts = [action.text() for action in menu.actions()]
        expected = ["计划模式", "目标模式"] + [item.name for item in self.fx.skill_store.list()]
        self.assertEqual(texts, expected)
        forbidden = ("数据源", "保存为流程", "管理", "工程", "调试", "刷新")
        self.assertFalse(any(word in text for text in texts for word in forbidden))
        plan_action, goal_action = menu.actions()[0], menu.actions()[1]
        self.assertTrue(plan_action.isCheckable() and goal_action.isCheckable())
        plan_action.trigger()
        self.assertEqual(controller.commands("set_builtin")[-1][1], ("plan",))
        self.assertEqual(list(panel.chip_widgets), [("builtin", "plan")])
        goal_menu = panel._skill_menu()
        goal_menu.actions()[1].trigger()
        self.assertEqual(controller.commands("set_builtin")[-1][1], ("goal",))
        self.assertEqual(list(panel.chip_widgets), [("builtin", "goal")])
        self.assertNotIn(("builtin", "plan"), panel.chip_widgets)
        skill_menu = panel._skill_menu()
        skill_actions = [action for action in skill_menu.actions()
                         if isinstance(action.data(), tuple) and action.data()[0] == "skill"]
        self.assertEqual(len(skill_actions), 2)
        skill_actions[0].trigger()
        self.assertEqual(controller.commands("set_skills")[-1][1], ([self.skill_ids[0]],))
        skill_menu = panel._skill_menu()
        skill_actions = [action for action in skill_menu.actions()
                         if isinstance(action.data(), tuple) and action.data()[0] == "skill"]
        skill_actions[1].trigger()
        self.assertEqual(sorted(controller.commands("set_skills")[-1][1][0]),
                         sorted(self.skill_ids))
        before = len(controller.commands("set_skills"))
        panel._toggle_skill(self.skill_ids[0])
        after = controller.commands("set_skills")[-1][1][0]
        self.assertEqual(after, [self.skill_ids[1]])
        self.assertEqual(len(controller.commands("set_skills")), before + 1)

    def test_chips_close_never_duplicate_and_leave_no_empty_row(self):
        panel, controller = self.panel, self.controller
        self.assertEqual(panel.composer.layout().count(), 2)
        self.assertTrue(panel.chips_row.isHidden())
        controller.update(builtin="plan", skills=[self.skill_ids[0], self.skill_ids[0]])
        self.assertEqual(sorted(panel.chip_widgets.keys()),
                         [("builtin", "plan"), ("skill", self.skill_ids[0])])
        self.assertEqual(panel.chips_row.flow.count(), 2)
        self.assertEqual(panel.composer.layout().count(), 3)
        self.assertFalse(panel.chips_row.isHidden())
        chip = panel.chip_widgets[("skill", self.skill_ids[0])]
        self.assertEqual(chip.label_widget.text(), "EDC 积分")
        chip.close_button.click()
        self.assertEqual(controller.commands("set_skills")[-1][1], ([],))
        self.assertEqual(sorted(panel.chip_widgets.keys()), [("builtin", "plan")])
        builtin_chip = panel.chip_widgets[("builtin", "plan")]
        builtin_chip.close_button.click()
        self.assertEqual(controller.commands("set_builtin")[-1][1], (None,))
        self.assertEqual(panel.chip_widgets, {})
        self.assertEqual(panel.composer.layout().count(), 2)
        self.assertTrue(panel.chips_row.isHidden())

    def test_running_builtin_cannot_be_closed_until_paused(self):
        panel, controller = self.panel, self.controller
        controller.update(builtin="plan", running=True, state="running", can_stop=True)
        chip = panel.chip_widgets[("builtin", "plan")]
        self.assertFalse(chip.close_button.isEnabled())
        self.assertEqual(controller.commands("set_builtin"), [])
        self.assertFalse(panel._close_builtin("plan"))
        self.assertEqual(controller.commands("set_builtin"), [])
        self.assertEqual(panel._snapshot["builtin"], "plan")
        controller.update(state="paused")
        chip = panel.chip_widgets[("builtin", "plan")]
        self.assertTrue(chip.close_button.isEnabled())
        chip.close_button.click()
        self.assertEqual(controller.commands("set_builtin")[-1][1], (None,))
        self.assertEqual(panel._snapshot["builtin"], None)

    def test_long_chip_names_elide_with_tooltip_and_chips_wrap(self):
        panel, controller = self.panel, self.controller
        long_name = "超长名称的Skill用来检查省略和完整提示以及多个标签换行行为"
        self.assertLessEqual(len(long_name), 60)
        item = self.fx.skill_store.save(long_name, "简介", "1. 执行步骤。")
        controller.skill_names[item.id] = long_name
        controller.update(builtin="plan", skills=[self.skill_ids[0], self.skill_ids[1], item.id])
        long_chip = panel.chip_widgets[("skill", item.id)]
        self.assertEqual(long_chip.label_widget.toolTip(), long_name)
        self.assertTrue(long_chip.label_widget.text().endswith("…"))
        flow = panel.chips_row.flow
        narrow = flow.heightForWidth(160)
        wide = flow.heightForWidth(900)
        self.assertGreater(narrow, wide)
        panel.resize(640, 680)
        self.app.processEvents()
        self.assertGreaterEqual(panel.chips_row.height(), narrow if panel.chips_row.width() < 200 else 24)
        self.assertTrue(panel.prompt.isVisible())
        self.assertTrue(panel.go.isVisible())
        right = panel.go.mapTo(panel, QPoint(panel.go.width(), 0)).x()
        self.assertLessEqual(right, panel.width())
        self.assertGreater(panel.prompt.width(), 80)

    def test_narrow_window_keeps_input_and_send_usable(self):
        panel = self.panel
        panel.resize(620, 640)
        self.app.processEvents()
        self.assertTrue(panel.prompt.isVisible())
        self.assertTrue(panel.go.isVisible())
        self.assertTrue(panel.plus.isVisible())
        self.assertGreater(panel.prompt.width(), 60)
        self.assertGreater(panel.go.width(), 0)
        right = panel.go.mapTo(panel, QPoint(panel.go.width(), 0)).x()
        left = panel.plus.mapTo(panel, QPoint(0, 0)).x()
        self.assertGreaterEqual(left, 0)
        self.assertLessEqual(right, panel.width())

    def test_authorization_switches_any_time_and_warns_in_authoring_always(self):
        panel, controller = self.panel, self.controller
        controller.update(running=True, state="running", can_stop=True)
        index = panel.mode.findData("always")
        self.assertTrue(panel.mode.isEnabled())
        panel.mode.setCurrentIndex(index)
        self.assertEqual(controller.commands("set_policy")[-1][1], ("always",))
        self.assertEqual(controller.commands("stop"), [])
        self.assertTrue(panel._snapshot["running"])
        self.assertTrue(panel.policy_warning.isHidden())
        controller.update(work_mode="authoring")
        self.assertFalse(panel.policy_warning.isHidden())
        warning = panel.policy_warning.text()
        for word in ("Python", "主程序", "当前系统用户", "权限"):
            self.assertIn(word, warning)
        panel.mode.setCurrentIndex(panel.mode.findData("ask"))
        self.assertEqual(controller.commands("set_policy")[-1][1], ("ask",))
        self.assertTrue(panel.policy_warning.isHidden())
        panel.mode.setCurrentIndex(index)
        self.assertEqual(controller.commands("set_policy")[-1][1], ("always",))
        self.assertFalse(panel.policy_warning.isHidden())
        controller.update(work_mode="analysis")
        self.assertTrue(panel.policy_warning.isHidden())

    def test_pause_resume_stop_and_restore_bars_dispatch(self):
        panel, controller = self.panel, self.controller
        self.assertTrue(panel.restore_bar.isHidden())
        controller.update(restorable=True)
        self.assertFalse(panel.restore_bar.isHidden())
        panel.restore_continue_button.click()
        panel.restore_end_button.click()
        self.assertEqual(len(controller.commands("restore_continue")), 1)
        self.assertEqual(len(controller.commands("restore_end")), 1)
        controller.update(restorable=False, running=True, state="running", can_stop=True)
        self.assertFalse(panel.pause_button.isHidden())
        self.assertEqual(panel.pause_button.text(), "暂停")
        panel.pause_button.click()
        self.assertEqual(len(controller.commands("pause")), 1)
        self.assertEqual(panel.pause_button.text(), "继续")
        panel.pause_button.click()
        self.assertEqual(len(controller.commands("resume")), 1)
        self.assertEqual(panel.pause_button.text(), "暂停")
        panel.go.click()
        self.assertEqual(len(controller.commands("stop")), 1)

    def test_slash_filters_replaces_fragment_and_keys_go_to_selection(self):
        panel, controller = self.panel, self.controller
        _prompt_text(panel, "/")
        self.assertFalse(panel.suggest.isHidden())
        self.assertEqual([panel.suggest.item(i).text() for i in range(panel.suggest.count())],
                         ["计划模式", "目标模式", "EDC 积分", "本底扣除"])
        self.assertEqual(panel.suggest.currentRow(), 0)
        _key(panel.prompt, Qt.Key_Down)
        self.assertEqual(panel.suggest.currentRow(), 1)
        _key(panel.prompt, Qt.Key_Up)
        self.assertEqual(panel.suggest.currentRow(), 0)
        _key(panel.prompt, Qt.Key_Escape)
        self.assertTrue(panel.suggest.isHidden())
        _prompt_text(panel, "帮我 /e 分析", cursor=len("帮我 /e"))
        self.assertFalse(panel.suggest.isHidden())
        self.assertEqual([panel.suggest.item(i).text() for i in range(panel.suggest.count())],
                         ["EDC 积分"])
        _key(panel.prompt, Qt.Key_Return)
        self.assertEqual(controller.commands("send"), [])
        self.assertEqual(panel.prompt.toPlainText(), "帮我 /EDC 积分 分析")
        self.assertEqual(controller.commands("set_skills")[-1][1], ([self.skill_ids[0]],))
        self.assertTrue(panel.suggest.isHidden())
        _prompt_text(panel, "你好")
        _key(panel.prompt, Qt.Key_Return)
        self.assertEqual(controller.commands("send")[-1][1], ("你好",))

    def test_slash_choose_builtin_and_ime_and_shift_enter(self):
        panel, controller = self.panel, self.controller
        _prompt_text(panel, "/计")
        self.assertFalse(panel.suggest.isHidden())
        self.assertEqual(panel.suggest.count(), 1)
        _key(panel.prompt, Qt.Key_Return)
        self.assertEqual(controller.commands("set_builtin")[-1][1], ("plan",))
        self.assertEqual(panel.prompt.toPlainText(), "/计划模式")
        self.assertEqual(controller.commands("send"), [])
        # IME composition: preedit does not open candidates or send on Enter.
        _prompt_text(panel, "")
        event = QInputMethodEvent("/", [])
        QApplication.sendEvent(panel.prompt, event)
        self.app.processEvents()
        self.assertTrue(panel.prompt.is_composing())
        self.assertTrue(panel.suggest.isHidden())
        _key(panel.prompt, Qt.Key_Return)
        self.assertEqual(controller.commands("send"), [])
        self.assertEqual(controller.commands("set_builtin")[-1][1], ("plan",))
        self.assertEqual(controller.commands("set_skills"), [])
        _prompt_text(panel, "")
        commit = QInputMethodEvent()
        commit.setCommitString("计划")
        QApplication.sendEvent(panel.prompt, commit)
        self.app.processEvents()
        self.assertFalse(panel.prompt.is_composing())
        self.assertEqual(panel.prompt.toPlainText(), "计划")
        self.assertTrue(panel.suggest.isHidden())
        # Shift+Enter stays a newline; empty Enter while running never stops.
        _prompt_text(panel, "第一行")
        _key(panel.prompt, Qt.Key_Return, Qt.ShiftModifier)
        self.assertIn("\n", panel.prompt.toPlainText())
        self.assertEqual(controller.commands("send"), [])
        controller.update(running=True, state="running", can_stop=True)
        _prompt_text(panel, "")
        _key(panel.prompt, Qt.Key_Return)
        self.assertEqual(controller.commands("stop"), [])
        self.assertEqual(controller.commands("send"), [])

    def test_ordinary_skills_clear_on_success_and_stay_on_failure(self):
        panel, controller = self.panel, self.controller
        controller.update(builtin="plan", skills=[self.skill_ids[0], self.skill_ids[1]])
        _prompt_text(panel, "比较两个口袋")
        controller.send_ok = False
        self.assertFalse(panel.start())
        self.assertEqual(panel.prompt.toPlainText(), "比较两个口袋")
        self.assertIn(("builtin", "plan"), panel.chip_widgets)
        self.assertIn(("skill", self.skill_ids[0]), panel.chip_widgets)
        self.assertIn(("skill", self.skill_ids[1]), panel.chip_widgets)
        controller.send_ok = True
        self.assertTrue(panel.start())
        self.assertEqual(panel.prompt.toPlainText(), "")
        self.assertEqual(list(panel.chip_widgets.keys()), [("builtin", "plan")])
        labels = [label.text() for label in panel.feed.findChildren(QLabel)]
        self.assertTrue(any("比较两个口袋" in text for text in labels))
        self.assertTrue(any("计划模式" in text and "EDC 积分" in text and "本底扣除" in text
                            for text in labels))
        # Built-in stays while the task is running and leaves when it completes.
        self.assertEqual(list(panel.chip_widgets.keys()), [("builtin", "plan")])
        controller.update(running=False, state="done", can_stop=False, builtin=None)
        self.assertEqual(panel.chip_widgets, {})

    def test_ordinary_skills_clear_even_if_controller_leaves_selection(self):
        fx = make_dialog(self, skills=SKILLS)
        panel, controller = fx.panel, fx.controller
        controller.update(builtin="plan", skills=[fx.skills[0].id])

        def send_without_clear(text):
            controller._record("send", text)
            controller.push_entry({"kind": "user", "text": text, "skills": ["计划模式"]})
            return True

        controller.send = send_without_clear
        _prompt_text(panel, "继续分析")
        self.assertTrue(panel.start())
        self.assertEqual(panel._snapshot["skills"], [])
        self.assertEqual(list(panel.chip_widgets.keys()), [("builtin", "plan")])
        self.assertEqual(controller.commands("set_skills")[-1][1], ([],))
        self.assertEqual(panel.prompt.toPlainText(), "")

    def test_short_exchange_renders_no_goal_card(self):
        from bandscope.ui.agent_cards import GoalCard
        panel, controller = self.panel, self.controller
        controller.push_entry({"kind": "user", "text": "你好"})
        controller.push_entry({"kind": "assistant", "text": "你好，有什么可以帮你？"})
        self.assertEqual(panel._card_widgets, {})
        self.assertEqual(panel.feed.findChildren(GoalCard), [])

    def test_saved_flat_card_entries_restore_after_reload(self):
        fx = make_dialog(self, skills=SKILLS)
        panel, controller = fx.panel, fx.controller
        session = panel.current
        session.entries.append({
            "kind": "choice", "id": "saved-choice", "status": "open",
            "prompt": "选择后续做法", "context": "",
            "options": [{"id": "a", "label": "继续", "reason": "", "recommended": True,
                         "enabled": True, "disabled_reason": ""}],
            "allow_text": True, "time": 1.0,
        })
        session.entries.append({
            "kind": "skill", "id": "saved-skill", "skill_id": "a" * 32,
            "name": "EDC 积分", "summary": "简介", "body": "1. 步骤。",
            "status": "saved", "time": 2.0,
        })
        fx.config.sessions.save(session)
        panel._reload_sessions()
        self.assertIn("saved-choice", panel._card_widgets)
        self.assertIn("saved-skill", panel._card_widgets)
        self.assertEqual(panel._cards["saved-skill"]["kind"], "skill_preview")
        self.assertEqual(panel._cards["saved-choice"]["prompt"], "选择后续做法")
        self.assertIs(panel._waiting_widget, panel._card_widgets["saved-choice"])

    def test_selected_skills_do_not_carry_to_another_session(self):
        fx = make_dialog(self, skills=SKILLS, with_sessions=("第一段", "第二段"))
        panel, controller = fx.panel, fx.controller
        panel.resize(900, 700)
        panel.show()
        self.app.processEvents()
        controller.update(builtin="plan", skills=[fx.skills[0].id])
        self.assertIn(("builtin", "plan"), panel.chip_widgets)
        self.assertEqual(panel.sessions.count(), 2)
        panel.sessions.setCurrentRow(1)
        self.app.processEvents()
        self.assertEqual(panel.chip_widgets, {})
        panel.sessions.setCurrentRow(0)
        self.app.processEvents()
        self.assertIn(("builtin", "plan"), panel.chip_widgets)
        panel._new_session()
        self.app.processEvents()
        self.assertEqual(panel.chip_widgets, {})

    def test_tick_runs_every_50ms_and_card_events_restore_after_rerender(self):
        fx = make_dialog(self, skills=SKILLS)
        panel, controller = fx.panel, fx.controller
        self.assertEqual(panel.timer.interval(), 50)
        before = controller.tick_count
        deadline = time.monotonic() + 0.5
        while controller.tick_count < before + 2 and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertGreaterEqual(controller.tick_count, before + 1)
        question = {
            "kind": "question", "id": "q1", "status": "open",
            "questions": [{"id": "q", "prompt": "比较哪一种变化？", "context": "两个口袋面积不同",
                           "selection": "single",
                           "options": [{"id": "a", "label": "平均强度", "reason": "更适合比较局部亮度",
                                        "recommended": True},
                                       {"id": "b", "label": "总强度", "reason": "保留面积贡献",
                                        "recommended": False}],
                           "allow_text": True, "unit": "meV"}],
        }
        controller.push_card(question)
        self.assertIn("q1", panel._cards)
        widget = panel._card_widgets["q1"]
        self.assertEqual(widget.card["status"], "open")
        self.assertIs(panel._waiting_widget, widget)
        controller.answer("q1", {"q": {"selected": ["a"], "text": ""}})
        self.assertEqual(panel._cards["q1"]["status"], "answered")
        self.assertIsNotNone(panel._card_widgets.get("q1"))
        self.assertEqual(panel._card_widgets["q1"].card["status"], "answered")
        self.assertTrue(any(entry.get("kind") == "question" for entry in panel.current.entries))
        panel._render_current()
        self.assertIn("q1", panel._card_widgets)
        self.assertEqual(panel._card_widgets["q1"].card["status"], "answered")
        self.assertIsNone(panel._waiting_widget)
        # Existing entry kinds still render and raw tool details stay in the history panel.
        controller.push_entry({"kind": "assistant", "text": "说明文字"})
        controller.push_entry({"kind": "tool", "name": "describe_page",
                               "args": {"page_id": "p"}, "result": {"ok": True, "kind": "3d"},
                               "summary": "3d · 0 个选区", "origin": "agent", "time": time.time()})
        controller.push_notice("已压缩较早的对话记录。", "compacted")
        self.assertEqual(len(controller.commands("answer")), 1)
        self.assertEqual(controller.commands("answer")[0][1][0], "q1")
        self.assertIn("操作记录 (1)", panel.tools_toggle.text())
        panel._set_tools_visible(True)
        self.assertGreaterEqual(panel.tool_layout.count(), 2)
        self.assertTrue(any("已压缩" in label.text() for label in panel.feed.findChildren(QLabel)))
        from PyQt5.QtWidgets import QTextBrowser
        self.assertTrue(any("说明文字" in browser.toPlainText()
                            for browser in panel.feed.findChildren(QTextBrowser)))


def _widget_labels(widget):
    return [label.text() for label in widget.findChildren(QLabel)]


def _permission_payload(**overrides):
    card = {
        "kind": "permission", "id": "perm-1", "status": "open",
        "title": "导出结果数据到文件", "target": "out/edc.csv",
        "impact": "将在授权目录新建一个文件",
        "preview": {"image": "page-1 缩略图", "values": ["总强度 12.3"], "files": ["edc.csv"]},
        "details": {"name": "export_1d", "args": {"filename": "edc.csv"}},
        "forced": False, "note": "",
    }
    card.update(overrides)
    return card


class PermissionCardDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.fx = make_dialog(self, skills=SKILLS)
        self.panel = self.fx.panel
        self.controller = self.fx.controller
        self.panel.resize(980, 720)
        self.panel.show()
        self.app.processEvents()

    def test_open_card_approve_updates_in_place_and_collapses(self):
        panel, controller = self.panel, self.controller
        controller.push_card(_permission_payload(forced=True))
        widget = panel._card_widgets["perm-1"]
        self.assertIs(panel._waiting_widget, widget)
        self.assertEqual(panel.activity()[0], "waiting")
        self.assertIsNotNone(widget.forced_label)
        self.assertIn("不能自动放行", widget.forced_label.text())
        labels = "\n".join(_widget_labels(widget))
        for expected in ("导出结果数据到文件", "out/edc.csv", "page-1 缩略图", "edc.csv"):
            self.assertIn(expected, labels)
        index_before = panel.feed_layout.indexOf(widget)
        updated = _permission_payload(impact="更新后的影响说明", forced=False)
        controller.push_card(updated)
        self.app.processEvents()
        self.assertIs(panel._card_widgets["perm-1"], widget)
        self.assertEqual(panel.feed_layout.indexOf(widget), index_before)
        self.assertIn("更新后的影响说明", "\n".join(_widget_labels(widget)))
        self.assertIsNone(widget.forced_label)
        widget.allow_button.setFocus()
        QTest.keyClick(widget.allow_button, Qt.Key_Space)
        self.app.processEvents()
        self.assertEqual(controller.commands("approve"),
                         [("approve", ("perm-1",), {})])
        self.assertIs(panel._card_widgets["perm-1"], widget)
        self.assertIsNotNone(widget.record_label)
        self.assertIn("已允许", widget.record_label.text())
        self.assertIsNone(widget.allow_button)
        self.assertIsNone(panel._waiting_widget)
        self.assertEqual(panel.activity()[0], "idle")

    def test_decline_collapses_and_auto_status_shows_note(self):
        panel, controller = self.panel, self.controller
        controller.push_card(_permission_payload(id="perm-deny"))
        widget = panel._card_widgets["perm-deny"]
        widget.deny_button.click()
        self.app.processEvents()
        self.assertEqual(controller.commands("decline"), [("decline", ("perm-deny",), {})])
        self.assertIn("已拒绝", widget.record_label.text())
        self.assertIsNone(widget.deny_button)
        controller.push_card(_permission_payload(id="perm-auto", status="auto",
                                                 note="按新授权继续"))
        self.assertIn("已按新授权继续", panel._card_widgets["perm-auto"].record_label.text())
        self.assertIn("按新授权继续", panel._card_widgets["perm-auto"].record_label.text())
        self.assertIsNone(panel._card_widgets["perm-auto"].allow_button)

    def test_permission_card_entry_mirrors_status_for_rerender(self):
        panel, controller = self.panel, self.controller
        controller.push_card(_permission_payload())
        panel._render_current()
        self.assertIn("perm-1", panel._card_widgets)
        self.assertEqual(panel._card_widgets["perm-1"].card["status"], "open")


class SingleWriterAndHookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_view_does_not_save_mirrored_entry_or_card_events(self):
        fx = make_dialog(self, skills=SKILLS)
        panel, controller, config = fx.panel, fx.controller, fx.config
        original = config.sessions.save
        saved = []

        def spy(session):
            saved.append(session)
            return original(session)

        with patch.object(config.sessions, "save", side_effect=spy):
            controller.push_entry({"kind": "user", "text": "问题"})
            controller.push_entry({"kind": "assistant", "text": "回答"})
            controller.push_entry({"kind": "tool", "name": "describe_page", "args": {},
                                   "result": {"ok": True}, "summary": "摘要",
                                   "origin": "agent", "time": time.time()})
            controller.push_card({
                "kind": "question", "id": "sw-card", "status": "open",
                "questions": [{"id": "q", "prompt": "选？", "context": "", "selection": "single",
                               "options": [{"id": "a", "label": "A", "reason": "",
                                            "recommended": True}],
                               "allow_text": False, "unit": ""}],
            })
            controller.push_card({"kind": "question", "id": "sw-card", "status": "cancelled",
                                  "questions": []})
            controller.push_notice("提示", "code")
        self.assertEqual(saved, [])
        self.assertTrue(any(entry.get("text") == "回答" for entry in panel.current.entries))
        self.assertTrue(any(entry.get("kind") == "question" for entry in panel.current.entries))
        self.assertEqual(panel._cards["sw-card"]["status"], "cancelled")
        self.assertTrue(any(entry.get("kind") == "notice" for entry in panel.current.entries))
        # View-owned session persistence (rename / delete / export helpers) still writes.
        panel.current.entries.append({"kind": "user", "text": "视图操作"})
        with patch.object(config.sessions, "save", side_effect=spy):
            self.assertTrue(panel._persist(panel.current))
        self.assertEqual(len(saved), 1)

    def test_state_event_refreshes_session_list_and_session_fields(self):
        fx = make_dialog(self, with_sessions=("初始标题",))
        panel, controller, config = fx.panel, fx.controller, fx.config
        stored = config.sessions.load(panel.current.id)
        self.assertIsNotNone(stored)
        stored.title = "控制器改名"
        stored.tokens = 1234
        stored.updated = time.time() + 5
        stored.entries.append({"kind": "user", "text": "由控制器保存"})
        config.sessions.save(stored)
        controller.update(session_id=stored.id, title="控制器改名", tokens=1234, state="idle")
        self.app.processEvents()
        self.assertEqual(panel.sessions.item(0).text(), "控制器改名")
        self.assertIn("用量 1.23K", panel.sessions.item(0).toolTip())
        self.assertEqual(panel.current.title, "控制器改名")
        self.assertEqual(panel.current.tokens, 1234)
        self.assertEqual(panel._snapshot["session_id"], stored.id)
        self.assertEqual(panel._snapshot["title"], "控制器改名")
        self.assertEqual(panel._snapshot["tokens"], 1234)

    def test_select_session_hook_emits_entries_rendered_without_duplicates(self):
        fx = make_dialog(self, skills=SKILLS, with_sessions=("第一段", "第二段"))
        panel, controller = fx.panel, fx.controller
        panel.resize(900, 700)
        panel.show()
        self.app.processEvents()
        self.assertEqual(panel.sessions.count(), 2)
        other_row = next(row for row in range(panel.sessions.count())
                         if panel.sessions.item(row).data(Qt.UserRole) != panel.current.id)
        target_id = panel.sessions.item(other_row).data(Qt.UserRole)
        target_text = panel.sessions.item(other_row).text()
        original = controller.select_session

        def select_and_emit(session_id):
            controller.push_entry({"kind": "user", "text": "控制器补充条目"})
            original(session_id)

        controller.select_session = select_and_emit
        panel.sessions.setCurrentRow(other_row)
        self.app.processEvents()
        self.assertEqual(panel.current.id, target_id)
        self.assertIn(target_id, controller.session_selects)
        labels = [label.text() for label in panel.feed.findChildren(QLabel)]
        self.assertTrue(any("控制器补充条目" in text for text in labels))
        self.assertEqual(sum(1 for text in labels if f"{target_text}的问题" in text), 1)
        self.assertEqual(sum(1 for entry in panel.current.entries
                             if entry.get("text") == "控制器补充条目"), 1)
        self.assertEqual(sum(1 for entry in panel.current.entries
                             if entry.get("text") == f"{target_text}的问题"), 1)
        before = len(controller.session_selects)
        panel._new_session()
        self.assertEqual(len(controller.session_selects), before + 1)
        self.assertEqual(controller.session_selects[-1], panel.current.id)

    def test_effort_and_mcp_hooks_are_used_when_present(self):
        fx = make_dialog(self, skills=SKILLS)
        panel, controller = fx.panel, fx.controller
        panel.effort.setCurrentIndex(2)
        self.app.processEvents()
        self.assertEqual(panel.effort.currentData(), "medium")
        self.assertEqual(controller.effort, "medium")
        self.assertEqual(controller.effort_calls[-1], "medium")
        self.assertEqual(fx.config.effort, "medium")
        panel._confirm = lambda *args, **kwargs: True
        grant = panel._pair("客户甲")
        self.assertIs(grant, controller.mcp_grant_token)
        self.assertEqual(controller.pair_calls, ["客户甲"])
        self.assertEqual(controller.mcp_calls, [])
        self.assertIn("已授权 客户甲", panel.external_state()[0])
        controller.pair_mcp = None
        grant2 = panel._pair("客户乙")
        self.assertIs(grant2, controller.mcp_grant_token)
        self.assertEqual(controller.mcp_calls, ["客户乙"])


class ProjectBindingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    PROJECTS = [
        {"project_id": "proj-a", "name": "背景扣除与积分", "version": "1.0.0",
         "modified": 1700000000.0, "installed_version": "", "complete": True},
        {"project_id": "proj-b", "name": "带面板的去噪", "version": "0.2.0",
         "modified": 1700000100.0, "installed_version": "0.2.0", "complete": False},
    ]

    def setUp(self):
        self.fx = make_dialog(self, skills=SKILLS)
        self.panel = self.fx.panel
        self.controller = self.fx.controller
        self.host = self.fx.host
        self.controller.recent_projects_list = [dict(item) for item in self.PROJECTS]
        self.panel.resize(980, 720)

    def test_recent_works_blank_page_in_authoring_mode_includes_uninstalled(self):
        panel, controller = self.panel, self.controller
        controller.update(work_mode="authoring", state="idle")
        self.app.processEvents()
        self.assertFalse(panel.recent_panel.isHidden())
        self.assertEqual([row["project"]["project_id"] for row in panel._recent_rows],
                         ["proj-a", "proj-b"])
        texts = _widget_labels(panel.recent_panel)
        joined = "\n".join(texts)
        self.assertIn("最近作品", joined)
        self.assertIn("背景扣除与积分", joined)
        self.assertIn("v1.0.0", joined)
        self.assertIn("未安装", joined)
        self.assertIn("带面板的去噪", joined)
        self.assertIn("已安装 v0.2.0", joined)
        self.assertIn("工程不完整", joined)
        for row in panel._recent_rows:
            self.assertEqual(row["button"].text(), "继续")
        controller.push_entry({"kind": "user", "text": "开始制作"})
        self.assertTrue(panel.recent_panel.isHidden())

    def test_recent_works_hidden_in_analysis_mode_without_calling_controller(self):
        panel, controller = self.panel, self.controller
        before = controller.recent_calls
        controller.update(work_mode="analysis", state="idle")
        self.assertTrue(panel.recent_panel.isHidden())
        self.assertEqual(controller.recent_calls, before)

    def test_continue_binds_project_shows_indicator_and_can_be_cleared(self):
        panel, controller = self.panel, self.controller
        controller.update(work_mode="authoring", state="idle")
        self.app.processEvents()
        button_a = next(row["button"] for row in panel._recent_rows
                        if row["project"]["project_id"] == "proj-a")
        button_a.click()
        self.app.processEvents()
        self.assertEqual(controller.commands("set_project"),
                         [("set_project", ("proj-a",), {})])
        self.assertFalse(panel.project_chip.isHidden())
        self.assertIn("背景扣除与积分", panel.project_label.text())
        self.assertIn("v1.0.0", panel.project_label.text())
        self.assertEqual(panel.project_label.toolTip(), "proj-a")
        self.assertEqual(panel.project_chip.toolTip(), "proj-a")
        # Recent list marks the bound work; clearing releases the binding.
        texts = "\n".join(_widget_labels(panel.recent_panel))
        self.assertIn("当前绑定", texts)
        panel.project_clear_button.click()
        self.app.processEvents()
        self.assertEqual(controller.commands("set_project")[-1][1], (None,))
        self.assertTrue(panel.project_chip.isHidden())

    def test_missing_bound_project_is_shown_with_full_id_tooltip(self):
        panel, controller = self.panel, self.controller
        controller.update(work_mode="authoring", state="idle",
                          project={"project_id": "gone-project-1234567890",
                                   "name": "已删除的作品", "version": "0.1.0",
                                   "status": "missing"})
        self.app.processEvents()
        self.assertFalse(panel.project_chip.isHidden())
        self.assertIn("缺失", panel.project_label.text())
        self.assertIn("已删除的作品", panel.project_label.text())
        self.assertEqual(panel.project_label.toolTip(), "gone-project-1234567890")
        self.assertTrue(panel.project_clear_button.isEnabled())
        panel.project_clear_button.click()
        self.app.processEvents()
        self.assertTrue(panel.project_chip.isHidden())

    def test_open_projects_directory_hook_and_recent_only_fallback(self):
        panel, controller = self.panel, self.controller
        controller.update(work_mode="authoring", state="idle")
        self.app.processEvents()
        self.assertEqual(panel.open_projects_dir_button.text(), "打开制作目录")
        before = controller.recent_calls
        panel.open_projects_dir_button.click()
        self.app.processEvents()
        self.assertEqual(controller.recent_calls, before + 1)
        self.assertFalse(hasattr(controller, "open_projects_directory"))
        opened = []
        controller.open_projects_directory = lambda: opened.append(True)
        panel.open_projects_dir_button.click()
        self.app.processEvents()
        self.assertEqual(opened, [True])
        self.assertEqual(controller.recent_calls, before + 1)

    def test_continue_authoring_switches_shows_window_and_binds_project(self):
        panel, controller, host = self.panel, self.controller, self.host
        controller.update(work_mode="analysis", state="idle")
        self.assertFalse(panel.isVisible())
        self.assertTrue(panel.continue_authoring("proj-a"))
        self.app.processEvents()
        self.assertTrue(panel.isVisible())
        self.assertGreaterEqual(host.opened, 1)
        self.assertEqual(controller.commands("set_work_mode")[-1][1], ("authoring",))
        self.assertEqual(controller.commands("set_project")[-1][1], ("proj-a",))
        self.assertEqual(panel._snapshot["work_mode"], "authoring")
        self.assertIn("背景扣除与积分", panel.project_label.text())
        self.assertFalse(panel.recent_panel.isHidden())

    def test_continue_authoring_asks_to_pause_or_end_running_task_first(self):
        panel, controller = self.panel, self.controller
        controller.update(running=True, state="running", can_stop=True)
        self.assertFalse(panel.continue_authoring("proj-b"))
        self.app.processEvents()
        self.assertEqual(controller.commands("set_project"), [])
        self.assertEqual(controller.commands("set_work_mode"), [])
        self.assertTrue(panel.isVisible())
        notice_texts = [label.text() for label in panel.feed.findChildren(QLabel)]
        self.assertTrue(any("暂停或结束" in text for text in notice_texts))
        controller.update(state="paused", running=True, can_stop=True)
        self.assertTrue(panel.continue_authoring("proj-b"))
        self.assertEqual(controller.commands("set_work_mode")[-1][1], ("authoring",))
        self.assertEqual(controller.commands("set_project")[-1][1], ("proj-b",))
        self.assertEqual(panel._snapshot["work_mode"], "authoring")


class _ScriptedTransport:
    """Offline model double for the real TaskController (deepseek.stream signature)."""

    def __init__(self):
        self.replies = []
        self.lock = threading.Lock()
        self.calls = 0

    def push(self, *replies):
        with self.lock:
            self.replies.extend(replies)

    def __call__(self, settings, body, timeout, on_delta):
        with self.lock:
            self.calls += 1
            if not self.replies:
                raise RuntimeError("no scripted reply queued")
            item = self.replies.pop(0)
        if callable(item):
            item = item(body)
        return item


def _tool_reply(name, args, call_id="call-1"):
    calls = [{"id": call_id, "function": {"name": name,
                                          "arguments": json.dumps(args, ensure_ascii=False)}}]
    return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": calls}}],
            "usage": {"total_tokens": 10}}


def _text_reply(text):
    return {"choices": [{"message": {"content": text}}],
            "usage": {"total_tokens": 10, "prompt_tokens": 8, "completion_tokens": 2}}


class RealControllerSkillSaveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from bandscope.app.agent_task_controller import TaskController
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = MemoryStore()
        store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "test-only"))
        self.skill_store = SkillStore(root / "skills")
        self.config = AgentConfig(_Settings(), store=store,
                                  sessions=SessionStore(root / "sessions"),
                                  skill_store=self.skill_store)
        self.host = FakeHost(self.config, skill_store=self.skill_store)
        patcher = patch("bandscope.ui.agent_dialog.list_models", _fake_models)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.transport = _ScriptedTransport()
        self.controller = TaskController(self.host, self.config, transport=self.transport)
        self.panel = AgentDialog(self.host, controller=self.controller,
                                 skill_store=self.skill_store)
        self.controller.listener = self.panel._on_event
        self.host.agent_dialog = self.panel
        self.addCleanup(self.panel.close)
        self.addCleanup(self.host.close)
        self.panel.resize(1000, 760)
        self.panel.show()
        self.app.processEvents()
        self.panel._activate_session(self.panel.current)
        self.panel._read_snapshot()
        self._pump(lambda: True, timeout=0.2)

    def _pump(self, condition, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            try:
                self.panel._tick()
            except RuntimeError:
                break
            if condition():
                self.app.processEvents()
                return True
            time.sleep(0.01)
        self.app.processEvents()
        return bool(condition())

    def _proposal_reply(self, name, summary, body):
        controller = self.controller

        def make(_body):
            source_id = ""
            try:
                messages = controller._user_messages()
                if messages:
                    source_id = str(messages[-1].get("id") or "")
            except Exception:
                source_id = ""
            if not source_id:
                session = getattr(controller, "session", None)
                for entry in reversed(list(getattr(session, "entries", []) or [])):
                    if isinstance(entry, dict) and entry.get("kind") == "user":
                        try:
                            source_id = str(controller._user_message_id(entry) or "")
                        except Exception:
                            source_id = ""
                        if source_id:
                            break
            return _tool_reply("propose_skill", {
                "source_message_id": source_id,
                "name": name,
                "summary": summary,
                "body": body,
            })
        return make

    def test_clicking_real_save_button_with_real_controller_saves_once(self):
        panel, controller = self.panel, self.controller
        self.transport.push(self._proposal_reply("探针 Skill", "探针简介",
                                                 "1. 读取数据。\n2. 导出结果。"))
        self.transport.push(_text_reply("好的，已生成 Skill 预览。"))
        panel.prompt.setPlainText("把刚才的流程保存为 Skill")
        self.assertTrue(panel.start())
        self.assertTrue(self._pump(
            lambda: any(card.get("kind") == "skill_preview" and card.get("status") == "open"
                        for card in panel._cards.values()), timeout=15))
        card = next(card for card in panel._cards.values()
                    if card.get("kind") == "skill_preview" and card.get("status") == "open")
        widget = panel._card_widgets[card["id"]]
        widget.name_edit.setText("探针 Skill 已编辑")
        widget.summary_edit.setText("编辑后的简介")
        widget.body_edit.setPlainText("1. 新的步骤。\n2. 核对结果。")
        self.assertIsNotNone(widget.save_button)
        widget.save_button.click()
        self._pump(lambda: panel._cards[card["id"]].get("status") == "saved", timeout=10)
        self.assertEqual(panel._cards[card["id"]].get("status"), "saved")
        names = [item.name for item in self.skill_store.list()]
        self.assertEqual(names, ["探针 Skill 已编辑"])
        labels = [label.text() for label in panel.feed.findChildren(QLabel)]
        self.assertTrue(any("已保存 Skill" in text for text in labels))
        self.assertEqual(panel._card_widgets[card["id"]].card["status"], "saved")
        self.assertIsNone(panel._card_widgets[card["id"]].save_button)


class SessionMarkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def _row(panel, session_id):
        for index in range(panel.sessions.count()):
            item = panel.sessions.item(index)
            if item.data(Qt.UserRole) == session_id:
                return item
        return None

    def _save_task_session(self, config, title, state, updated):
        session = Session(title=title)
        session.updated = updated
        session.entries.append({"kind": "user", "text": f"{title}的问题"})
        session.task = {"id": "task-" + title, "session_id": session.id, "state": state,
                        "goal": f"{title}的目标", "work_mode": "analysis"}
        config.sessions.save(session)
        return session

    def test_unfinished_sessions_are_marked_and_finished_ones_are_not(self):
        fx = make_dialog(self)
        config = fx.config
        base = time.time()
        paused = self._save_task_session(config, "暂停的任务", "paused", base + 1)
        waiting = self._save_task_session(config, "等待许可的任务", "waiting_permission",
                                          base + 2)
        done = self._save_task_session(config, "完成的任务", "done", base + 3)
        stopped = self._save_task_session(config, "停止的任务", "stopped", base + 4)
        fx.panel._reload_sessions()
        self.app.processEvents()
        for session, state_word in ((paused, "暂停"), (waiting, "等待操作许可")):
            item = self._row(fx.panel, session.id)
            self.assertIsNotNone(item)
            self.assertIn("未完成", item.text())
            self.assertIn("●", item.text())
            self.assertIn(session.title, item.text())
            self.assertIn("未完成", item.toolTip())
            self.assertIn(state_word, item.toolTip())
        for session in (done, stopped):
            item = self._row(fx.panel, session.id)
            self.assertIsNotNone(item)
            self.assertEqual(item.text(), session.title)
            self.assertNotIn("未完成", item.toolTip())

    def test_marker_survives_reopening_dialog_and_full_restart(self):
        fx = make_dialog(self)
        config = fx.config
        paused = self._save_task_session(config, "待继续的任务", "paused", time.time())
        fx.panel._reload_sessions()
        self.app.processEvents()
        # Close and reopen the Agent dialog against the same window/config.
        fx.panel.close()
        controller2 = FakeController(fx.host, config)
        panel2 = AgentDialog(fx.host, controller=controller2, skill_store=fx.skill_store)
        controller2.listener = panel2._on_event
        fx.host.agent_dialog = panel2
        self.addCleanup(panel2.close)
        self.app.processEvents()
        item = self._row(panel2, paused.id)
        self.assertIsNotNone(item)
        self.assertIn("未完成", item.text())
        self.assertIn("未完成", item.toolTip())
        panel2.close()
        # Simulate a full main-window restart with fresh config/host objects sharing the store.
        config2 = AgentConfig(_Settings(), store=fx.store, sessions=config.sessions,
                              skill_store=fx.skill_store)
        host2 = FakeHost(config2, skill_store=fx.skill_store)
        self.addCleanup(host2.close)
        controller3 = FakeController(host2, config2)
        panel3 = AgentDialog(host2, controller=controller3, skill_store=fx.skill_store)
        controller3.listener = panel3._on_event
        host2.agent_dialog = panel3
        self.addCleanup(panel3.close)
        self.app.processEvents()
        item3 = self._row(panel3, paused.id)
        self.assertIsNotNone(item3)
        self.assertIn("未完成", item3.text())
        self.assertIn("未完成", item3.toolTip())

    def test_state_event_refreshes_unfinished_marker(self):
        fx = make_dialog(self)
        panel, controller, config = fx.panel, fx.controller, fx.config
        session = Session(title="刚保存的任务")
        session.entries.append({"kind": "user", "text": "做一件事"})
        config.sessions.save(session)
        panel._reload_sessions()
        self.app.processEvents()
        item = self._row(panel, session.id)
        self.assertNotIn("未完成", item.text())
        stored = config.sessions.load(session.id)
        stored.task = {"id": "t1", "session_id": session.id, "state": "running",
                       "goal": "做一件事"}
        config.sessions.save(stored)
        controller.update(state="idle")
        self.app.processEvents()
        item = self._row(panel, session.id)
        self.assertIn("未完成", item.text())
        self.assertIn("执行中", item.toolTip())


if __name__ == "__main__":
    unittest.main()
