# -*- coding: utf-8 -*-
"""阶段 4B：并行会话界面——随时切换/新建/搜索、列表状态、后台询问不弹模态框、浮球汇总。"""
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QAbstractButton, QApplication, QDialog, QLabel, QMessageBox, QPushButton, QTextBrowser,
    QWidget,
)

from bandscope.agent.credentials import Provider, ProviderStore
from bandscope.agent.deepseek import ENDPOINT, MODEL
from bandscope.agent.sessions import Session, SessionStore
from bandscope.agent.skills import SkillStore
from bandscope.ui import agent_dialog as agent_dialog_module
from bandscope.ui.agent_config import AgentConfig
from bandscope.ui.agent_dialog import AgentDialog, _SESSION_STATUS_ROLE
from bandscope.ui.agent_export_dialog import ExportDialog
from bandscope.ui.agent_pet import IDLE, UNREAD, WAITING, WORKING
from tests.support.agent import MemoryStore
from tests.ui.test_agent_dialog_binding import FakeController

_ENTRY_KINDS = {"question": "question", "plan": "plan", "goal": "goal",
                "plugin": "plugin", "skill_preview": "skill", "choice": "choice",
                "permission": "permission"}


def question_card(card_id, prompt="继续吗？"):
    return {
        "kind": "question", "id": card_id, "status": "open",
        "questions": [{
            "id": "q", "prompt": prompt, "context": "", "selection": "single",
            "options": [{"id": "a", "label": "继续", "reason": "", "recommended": True},
                          {"id": "b", "label": "暂停", "reason": "", "recommended": False}],
            "allow_text": False, "unit": "",
        }],
    }


class _FakeController(FakeController):
    """FakeController with per-session entries persisted to the session object."""

    def __init__(self, window, config, *, store=None, listener=None, clock=None,
                 transport=None, managed=None):
        super().__init__(window, config, store=store, listener=listener, clock=clock,
                         transport=transport)
        self.managed = managed
        self.closed = False
        self.session = None
        self.live_cards = set()
        self.confirm = None

    def _save(self):
        if self.session is None:
            return
        try:
            self.config.sessions.save(self.session)
        except Exception:
            pass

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
            self.session = session
            self._snapshot["session_id"] = session.id
            self._snapshot["title"] = session.title
            self._snapshot["tokens"] = session.tokens
        else:
            self.session = Session(id=session_id) if session_id else Session()
            self._snapshot["session_id"] = session_id
            self._snapshot["title"] = self.session.title
        self._push_state()
        return True

    def push_entry(self, entry):
        if self.session is not None:
            if not any(item is entry for item in self.session.entries):
                self.session.entries.append(entry)
                self._save()
        super().push_entry(entry)

    def push_card(self, card):
        cid = str(card.get("id") or "")
        self.live_cards.add(cid)
        if self.session is not None and cid:
            kind = _ENTRY_KINDS.get(card.get("kind"), "card")
            target = None
            for item in self.session.entries:
                if isinstance(item, dict) and item.get("kind") == kind \
                        and str(item.get("id") or "") == cid:
                    target = item
                    break
            if target is None:
                target = {"kind": kind, "id": cid, "card": dict(card),
                          "time": time.time(), "turn": 0}
                self.session.entries.append(target)
            else:
                target.update(card)
                target["kind"] = kind
            self._save()
        super().push_card(card)

    def answer(self, card_id, answers):
        super().answer(card_id, answers)
        self.live_cards.discard(str(card_id))
        self._save()

    def approve(self, card_id):
        super().approve(card_id)
        self.live_cards.discard(str(card_id))
        self._save()

    def decline(self, card_id):
        super().decline(card_id)
        self.live_cards.discard(str(card_id))
        self._save()

    def is_card_live(self, card_id):
        return str(card_id) in self.live_cards

    def close(self):
        super().close()
        self.closed = True


class _NoSources:
    active_id = None

    def __iter__(self):
        return iter(())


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


class _Host(QWidget):
    def __init__(self, config, settings):
        super().__init__()
        self.agent_config = config
        self.source_manager = _NoSources()
        self.settings = settings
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

    def locate_artifact(self, artifact):
        self.located.append(artifact)
        return True


def feed_text(panel):
    parts = [label.text() for label in panel.feed.findChildren(QLabel)]
    parts.extend(browser.toPlainText() for browser in panel.feed.findChildren(QTextBrowser))
    return "\n".join(parts)


def row_for(panel, session_id):
    for row in range(panel.sessions.count()):
        if str(panel.sessions.item(row).data(Qt.UserRole)) == str(session_id):
            return row
    return -1


def row_status(panel, session_id):
    row = row_for(panel, session_id)
    if row < 0:
        return None
    return panel.sessions.item(row).data(_SESSION_STATUS_ROLE)


def row_text(panel, session_id):
    row = row_for(panel, session_id)
    return panel.sessions.item(row).text() if row >= 0 else None


class ParallelSwitchingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        store = MemoryStore()
        store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "test-only"))
        self.skill_store = SkillStore(self.root / "skills")
        self.store = SessionStore(self.root / "sessions")
        self.settings = _Settings()
        self.config = AgentConfig(self.settings, store=store, sessions=self.store,
                                  skill_store=self.skill_store)
        now = time.time()
        self.a = self._save("会话甲", now)
        self.b = self._save("会话乙", now - 10)
        self.c = self._save("会话丙", now - 20)
        self.host = _Host(self.config, self.settings)
        self.host.resize(1200, 800)
        self.host.show()
        self.addCleanup(self.host.close)
        patcher = patch("bandscope.ui.agent_dialog.list_models",
                        lambda key, endpoint, timeout=30: [MODEL])
        patcher.start()
        self.addCleanup(patcher.stop)
        controller_patch = patch("bandscope.app.agent_session_host.TaskController", _FakeController)
        controller_patch.start()
        self.addCleanup(controller_patch.stop)
        self.panel = panel = AgentDialog(self.host, skill_store=self.skill_store)
        self.host.agent_dialog = panel
        self.addCleanup(panel.close)
        self.app.processEvents()
        panel.pet._app_active = lambda: True
        panel.resize(1000, 720)
        panel.show()
        self.app.processEvents()
        self.ctrl_a = panel.controller
        self.assertEqual(panel.current.id, self.a.id)

    def _save(self, title, updated):
        session = Session(title=title, created=updated - 5, updated=updated)
        session.entries.append({"kind": "user", "text": f"{title}的初始问题",
                                "time": updated, "turn": 0})
        self.store.save(session)
        return session

    def _select(self, session):
        row = row_for(self.panel, session.id)
        self.assertGreaterEqual(row, 0)
        self.panel.sessions.setCurrentRow(row)
        self.app.processEvents()

    def _background_controller(self, session):
        controller = self.panel.session_host.controller_for(str(session.id))
        self.assertIsNotNone(controller)
        self.panel.session_host.clear_unread(str(session.id))
        self.panel._session_summaries.pop(str(session.id), None)
        self.panel._bind_session_controllers()
        self.panel._refresh_session_statuses()
        return controller

    def _answer_card(self, card_id, answers=None):
        self.panel._card_dispatch(
            "answer", card_id, answers or {"q": {"selected": ["a"], "text": ""}})
        self.app.processEvents()

    # ------------------------------------------------------------- 1. parallel work

    def test_waiting_in_a_does_not_block_typing_and_sending_in_b(self):
        panel, ctrl_a = self.panel, self.ctrl_a
        ctrl_a.push_card(question_card("q-a", "A 的提问"))
        ctrl_a.update(running=True, state="waiting_answer", can_stop=True)
        self.app.processEvents()
        self.assertEqual(row_status(panel, self.a.id), "等你确认")
        self.assertIn("A 的提问", feed_text(panel))

        self._select(self.b)
        ctrl_b = panel.controller
        self.assertIsNot(ctrl_b, ctrl_a)
        self.assertNotIn("q-a", panel._cards)
        self.assertNotIn("q-a", panel._card_widgets)
        self.assertNotIn("A 的提问", feed_text(panel))
        self.assertTrue(panel.prompt.isEnabled())
        panel.prompt.setPlainText("给 B 的任务")
        self.assertTrue(panel.start())
        self.app.processEvents()
        self.assertEqual([call[1] for call in ctrl_b.commands("send")], [("给 B 的任务",)])
        self.assertEqual(ctrl_a.commands("send"), [])
        self.assertIn("给 B 的任务", feed_text(panel))
        self.assertNotIn("给 B 的任务", "\n".join(
            entry.get("text", "") for entry in self.a.entries if isinstance(entry, dict)))

        self._select(self.a)
        self.assertIn("q-a", panel._cards)
        self.assertIn("A 的提问", feed_text(panel))
        self.assertNotIn("给 B 的任务", feed_text(panel))
        self._answer_card("q-a")
        self.assertEqual(panel._cards["q-a"]["status"], "answered")
        self.assertNotIn("给 B 的任务", feed_text(panel))

    # ------------------------------------------------------------- 2. switching

    def test_switching_new_and_search_work_while_a_session_runs(self):
        panel, ctrl_a = self.panel, self.ctrl_a
        ctrl_a.update(running=True, state="running", can_stop=True)
        self.app.processEvents()
        self.assertEqual(row_status(panel, self.a.id), "运行中")
        self.assertTrue(panel.sessions.isEnabled())
        self.assertTrue(panel.fresh.isEnabled())
        self.assertTrue(panel.search.isEnabled())
        self._select(self.b)
        self.assertEqual(panel.current.id, self.b.id)
        self._select(self.a)
        self.assertEqual(panel.current.id, self.a.id)
        self.assertTrue(ctrl_a.snapshot()["running"])
        panel.fresh.click()
        self.app.processEvents()
        self.assertEqual(panel.sessions.item(0).text(), "新对话")
        self.assertEqual(panel.current.entries, [])
        self._select(self.a)
        self.assertTrue(any(entry.get("text") == "会话甲的初始问题"
                            for entry in panel.current.entries))
        self.assertTrue(ctrl_a.snapshot()["running"])
        panel.search.setText("乙")
        self.app.processEvents()
        texts = [panel.sessions.item(i).text() for i in range(panel.sessions.count())]
        self.assertIn("会话乙", texts)
        self.assertTrue(panel.search.isEnabled())

    def test_fast_switching_keeps_drafts_events_and_no_duplicate_submit(self):
        panel, host = self.panel, self.host
        self._select(self.b)
        ctrl_b = panel.controller
        panel.prompt.setPlainText("B 的草稿")
        self._select(self.a)
        panel.prompt.setPlainText("A 的草稿")
        ctrl_a = self.ctrl_a
        for _ in range(3):
            self._select(self.b)
            self.assertEqual(panel.prompt.toPlainText(), "B 的草稿")
            self._select(self.a)
            self.assertEqual(panel.prompt.toPlainText(), "A 的草稿")
        self.assertEqual(panel.session_host.draft_for(self.a.id), "A 的草稿")
        self.assertEqual(panel.session_host.draft_for(self.b.id), "B 的草稿")

        self._select(self.b)
        ctrl_b.push_entry({"kind": "assistant", "text": "B 的后台回复"})
        self.assertIn("B 的后台回复", feed_text(panel))
        ctrl_a.push_entry({"kind": "assistant", "text": "A 的后台回复"})
        self.assertNotIn("A 的后台回复", feed_text(panel))
        self._select(self.a)
        self.assertIn("A 的后台回复", feed_text(panel))
        self.assertNotIn("B 的后台回复", feed_text(panel))
        self.assertEqual(feed_text(panel).count("A 的后台回复"), 1)
        self._select(self.b)
        self.assertIn("B 的后台回复", feed_text(panel))
        self.assertNotIn("A 的后台回复", feed_text(panel))
        self.assertEqual(feed_text(panel).count("B 的后台回复"), 1)

        panel.prompt.setPlainText("只发一次")
        panel.go.click()
        panel.go.click()
        self.app.processEvents()
        sends = ctrl_b.commands("send")
        self.assertEqual(len([c for c in sends if c[1] == ("只发一次",)]), 1)
        self.assertEqual(host.located, [])
        self.assertEqual(ctrl_a.commands("open_result") + ctrl_b.commands("open_result"), [])

    # ------------------------------------------------------------- 3. status/pet

    def test_background_status_badges_and_pet_pending_summary(self):
        panel = self.panel
        self.assertEqual(row_status(panel, self.a.id), "空闲")
        self.assertEqual(row_status(panel, self.b.id), "空闲")
        ctrl_b = self._background_controller(self.b)
        ctrl_c = self._background_controller(self.c)
        ctrl_b.update(running=True, state="running", can_stop=True)
        self.assertEqual(row_status(panel, self.b.id), "运行中")
        self.assertEqual(panel.activity()[0], WORKING)
        self.assertIn("1 个会话正在运行", panel.activity()[1])
        ctrl_b.update(running=True, state="paused", can_stop=True)
        self.assertEqual(row_status(panel, self.b.id), "已暂停")
        ctrl_b.update(running=False, state="done", can_stop=False)
        self.assertEqual(row_status(panel, self.b.id), "已完成")
        self.assertTrue(panel.session_summary(self.b.id)["unread"])
        self.assertEqual(panel.activity()[0], UNREAD)
        self.assertIn("已完成", panel.activity()[1])

        ctrl_c.push_card(question_card("q-c", "后台提问"))
        ctrl_c.update(running=True, state="waiting_answer", can_stop=True)
        self.assertEqual(row_status(panel, self.c.id), "等你确认")
        self.assertEqual(panel.activity()[0], WAITING)
        self.assertIn("1 个会话在等你确认", panel.activity()[1])
        ctrl_b.push_card(question_card("q-b", "另一个后台提问"))
        ctrl_b.update(running=True, state="waiting_answer", can_stop=True)
        self.assertEqual(row_status(panel, self.b.id), "等你确认")
        self.assertEqual(panel.activity()[0], WAITING)
        self.assertIn("2 个会话在等你确认", panel.activity()[1])
        waiting_ids = {item["session_id"] for item in panel.waiting_sessions()}
        self.assertEqual(waiting_ids, {self.b.id, self.c.id})
        self.assertIn("2 个会话在等你确认", panel.pet.toolTip())

        # Clicking the pet returns to the window and locates a waiting session/card.
        panel.collapse()
        self.app.processEvents()
        panel.pet.open_requested.emit()
        self.app.processEvents()
        self.assertEqual(panel.surface, "window")
        self.assertTrue(panel.isVisible())
        self.assertIn(panel.current.id, {self.b.id, self.c.id})
        self.assertTrue(panel._cards)
        self.assertIsNotNone(panel._waiting_widget)

    # ------------------------------------------------------------- 4. hide/restore

    def test_hide_and_restore_keep_tasks_status_and_cards(self):
        panel, ctrl_a = self.panel, self.ctrl_a
        ctrl_a.push_card(question_card("q-a", "等待中的问题"))
        ctrl_a.update(running=True, state="waiting_answer", can_stop=True)
        ctrl_b = self._background_controller(self.b)
        ctrl_b.update(running=True, state="running", can_stop=True)
        before_a, before_b = ctrl_a.tick_count, ctrl_b.tick_count
        panel.collapse()
        self.app.processEvents()
        self.assertFalse(panel.isVisible())
        self.assertEqual(panel.surface, "pet")
        for _ in range(3):
            panel._tick()
        self.assertGreater(ctrl_a.tick_count, before_a)
        self.assertGreater(ctrl_b.tick_count, before_b)
        self.assertEqual(panel.controller.snapshot()["state"], "waiting_answer")
        self.assertIn("q-a", panel._cards)
        self.assertEqual(row_status(panel, self.a.id), "等你确认")
        self.assertEqual(row_status(panel, self.b.id), "运行中")
        panel.show()
        self.app.processEvents()
        self.assertTrue(panel.isVisible())
        self.assertEqual(panel.surface, "window")
        self.assertEqual(panel.current.id, self.a.id)
        self.assertIn("q-a", panel._card_widgets)
        self.assertIn("等待中的问题", feed_text(panel))
        self.assertEqual(row_status(panel, self.b.id), "运行中")
        self.assertTrue(ctrl_b.snapshot()["running"])

    # ------------------------------------------------------------- 5. background confirm

    def test_background_confirm_never_opens_modal_and_stays_in_own_session(self):
        panel = self.panel
        ctrl_b = self._background_controller(self.b)
        modals = []

        def forbidden(*args, **kwargs):
            modals.append(args)
            raise AssertionError("后台确认不应构造模态 QMessageBox")

        with patch.object(agent_dialog_module, "QMessageBox", forbidden):
            result = ctrl_b.confirm("export_map", {"filename": "b.csv"})
        self.assertFalse(result)
        self.assertEqual(modals, [])
        self.assertEqual(row_status(panel, self.b.id), "等你确认")
        self.assertIn("1 个会话在等你确认", panel.activity()[1])
        records = panel._pending_confirms.get(str(self.b.id)) or {}
        self.assertEqual(len(records), 1)
        card_id = next(iter(records))
        self.assertTrue(any(isinstance(entry, dict) and entry.get("id") == card_id
                            for entry in ctrl_b.session.entries))
        self.assertFalse(any(isinstance(card, dict) and card.get("id") == card_id
                             for card in panel._cards.values()))

        self._select(self.b)
        self.assertIn(card_id, panel._cards)
        widget = panel._card_widgets[card_id]
        buttons = widget.findChildren(QAbstractButton)
        self.assertTrue(buttons)
        self.assertTrue(all(button.isEnabled() for button in buttons))
        self.assertTrue(panel._card_dispatch("approve", card_id))
        self.assertNotIn(str(self.b.id), panel._pending_confirms)
        self.assertEqual(panel._cards[card_id]["status"], "approved")
        self.assertIn("已确认后台请求", feed_text(panel))
        self.assertEqual(modals, [])

        # Only the visible current session may use the window-level confirm dialog.
        self._select(self.a)
        seen = []

        def accept(self):
            seen.append(self.text())
            return QMessageBox.Yes

        with patch.object(QMessageBox, "exec_", accept):
            self.assertTrue(self.ctrl_a.confirm("export_map", {"filename": "a.csv"}))
        self.assertEqual(len(seen), 1)
        self.assertIn("filename=a.csv", seen[0])

    # ------------------------------------------------------------- 6. result entry

    def test_result_button_remains_and_opens_only_on_click(self):
        panel, ctrl_a = self.panel, self.ctrl_a
        for index in range(6):
            ctrl_a.push_entry({"kind": "assistant", "text": f"历史回复 {index}"})
        ctrl_a.emit({"type": "notice", "text": "切片结果已生成",
                     "result_page_id": "page-result-1", "result_title": "三向切片"})
        self.app.processEvents()
        buttons = [button for button in panel.feed.findChildren(QPushButton)
                   if button.objectName() == "resultButton"]
        self.assertEqual(len(buttons), 1)
        self.assertEqual(ctrl_a.commands("open_result"), [])
        self._select(self.b)
        self._select(self.a)
        buttons = [button for button in panel.feed.findChildren(QPushButton)
                   if button.objectName() == "resultButton"]
        self.assertEqual(len(buttons), 1)
        self.assertEqual(ctrl_a.commands("open_result"), [])
        buttons[0].click()
        self.app.processEvents()
        self.assertEqual([call[1] for call in ctrl_a.commands("open_result")],
                         [("page-result-1",)])

    # ------------------------------------------------------------- 7. export/close

    def test_export_single_session_and_close_cleanup(self):
        panel = self.panel
        self.ctrl_a.update(running=True, state="running", can_stop=True)
        target = str(self.root / "single.zip")
        done = []
        panel._export_done = done.append
        with patch.object(ExportDialog, "exec_",
                          lambda self: (self.note.setPlainText("只导出乙"), QDialog.Accepted)[1]), \
                patch("bandscope.ui.agent_dialog.QFileDialog.getSaveFileName",
                      return_value=(target, "")):
            panel._export_session(self.b)
        deadline = time.monotonic() + 5.0
        while not done and time.monotonic() < deadline:
            self.app.processEvents()
            panel._tick()
            time.sleep(0.01)
        self.assertEqual(done, [target])
        self.assertEqual(panel.current.id, self.a.id)
        with zipfile.ZipFile(target) as archive:
            body = archive.read("session.json").decode("utf-8")
            self.assertIn("会话乙", body)
            self.assertNotIn("会话甲", body)
        self.assertTrue(self.ctrl_a.snapshot()["running"])

        ctrl_b = self._background_controller(self.b)
        with patch.object(agent_dialog_module, "QMessageBox", lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("no modal"))):
            ctrl_b.confirm("export_map", {"filename": "b.csv"})
        self.assertIn(str(self.b.id), panel._pending_confirms)
        panel._confirm = lambda text: True
        panel._delete_session(self.b)
        self.app.processEvents()
        self.assertIsNone(self.store.load(self.b.id))
        self.assertIsNone(panel.session_host.peek_controller(str(self.b.id)))
        self.assertTrue(ctrl_b.closed)
        self.assertNotIn(str(self.b.id), panel._pending_confirms)
        self.assertEqual(panel.current.id, self.a.id)
        self.assertIs(panel.controller, self.ctrl_a)
        self.assertFalse(self.ctrl_a.closed)
        self.assertTrue(any(entry.get("text") == "会话甲的初始问题"
                            for entry in panel.current.entries))

        remaining = panel.session_host.controllers()
        self.assertIn(self.ctrl_a, remaining)
        panel.close()
        self.assertTrue(panel.session_host.closed)
        self.assertTrue(self.ctrl_a.closed)
        self.assertEqual(panel._pending_confirms, {})


if __name__ == "__main__":
    unittest.main()