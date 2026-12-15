"""Real Qt window, local stdio subprocess, synthetic model. No API key required."""
import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QContextMenuEvent, QTextCursor
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import (
    QApplication, QLabel, QMenu, QPlainTextEdit, QPushButton, QTextBrowser, QToolButton, QWidget,
)

from bandscope.agent import deepseek
from bandscope.agent.credentials import Provider, ProviderStore
from bandscope.agent.deepseek import ENDPOINT, MODEL, SUMMARY_INSTRUCTION, SUMMARY_PREFIX, Settings
from bandscope.agent.sessions import SessionStore
from bandscope.agent.tools import Rejected, toolset
from bandscope.core.crop_model import CropSelection
from bandscope.ui.agent_common import _Approval, _Fold
from bandscope.ui.agent_config import AgentConfig
from bandscope.ui.agent_settings import AgentSettingsPanel
from tests.support.agent import MemoryStore, isolated_agent
from tests.support.view_recipe import control_window, synthetic_npz


def feed_text(dialog):
    parts = []
    for widget in dialog.feed.findChildren(QWidget):
        if isinstance(widget, (QLabel, QPushButton, QToolButton)):
            parts.append(widget.text())
        elif isinstance(widget, QTextBrowser):
            parts.append(widget.toPlainText())
        elif isinstance(widget, QPlainTextEdit):
            parts.append(widget.toPlainText())
    return "\n".join(parts)


def answer(text, **usage):
    return {"choices": [{"message": {"content": text}}], "usage": usage}


def tool_reply(name, args, call_id="1"):
    return {"choices": [{"message": {"role": "assistant", "tool_calls": [
        {"id": call_id, "function": {"name": name, "arguments": json.dumps(args)}}]}}]}


def titles(list_widget):
    return [list_widget.item(row).text() for row in range(list_widget.count())]


def model_row(dialog, provider_id, model):
    """Row of one model in the grouped model list; provider captions carry no (provider, model)."""
    return next(i for i in range(dialog.model.count())
                if dialog.model.itemData(i) == (provider_id, model))


def session_menu(dialog, title):
    """Right-click the session row with this title; its menu actions, or None when none opens."""
    row = next((i for i in range(dialog.sessions.count())
                if dialog.sessions.item(i).text() == title), None)
    if row is None:
        return None
    dialog.resize(1180, 760)
    QApplication.instance().processEvents()
    viewport = dialog.sessions.viewport()
    pos = dialog.sessions.visualItemRect(dialog.sessions.item(row)).center()
    opened = []
    with patch.object(QMenu, "exec_", lambda self, *args: opened.append(self)):
        QApplication.sendEvent(viewport, QContextMenuEvent(QContextMenuEvent.Mouse, pos,
                                                           viewport.mapToGlobal(pos)))
    return opened[-1].actions() if opened else None


class AgentClients(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        for target in ("bandscope.ui.agent_dialog.list_models", "bandscope.ui.agent_settings.list_models"):
            models = patch(target, return_value=["deepseek-flash", "alternate"])
            models.start()
            self.addCleanup(models.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.window = w = control_window()
        self.addCleanup(w.close)
        self.store = MemoryStore()
        w.settings.remove("agent")
        self.config = isolated_agent(w, self.root, store=self.store)
        path = self.root / "secret.npz"
        synthetic_npz(path)
        self.assertTrue(w.load_data(str(path)))
        w.core.source_identity.future.result(timeout=15)
        self.target = dict(source_id=w.source_manager.active_id, page_id=w.left_workspace.current_page_id)
        for x in [-1., .5]:
            w.selection_controller.page_selections.add(
                self.target["page_id"], CropSelection("3d", ("X", "Y", "E"), (x, x+.5, -2., 2., -1., 1.)))
        w.open_agent()
        self.panel = p = w.agent_dialog
        p.mode.setCurrentIndex(2)
        p._set_folder(str(self.root))
        p._confirm = lambda text: True
        p.controller.toggle_source(self.target["source_id"], True)

    def configure(self, key="test-only", endpoint=ENDPOINT, model=MODEL, name="DeepSeek"):
        self.store.save(Provider(ProviderStore.new_id(), name, endpoint, model, key))
        self.config.reload()

    def spin(self, done, timeout=20):
        deadline = time.monotonic() + timeout
        while not done() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.01)
        self.assertTrue(done(), feed_text(self.panel)[-300:])

    def ask(self, text, replies):
        """Run one turn against canned replies and wait for it to end."""
        p = self.panel
        pending = list(replies)
        p.prompt.setPlainText(text)
        with patch("bandscope.agent.deepseek.Turn.request",
                   lambda turn, on_delta=None: pending.pop(0)):
            self.assertTrue(p.start())
            self.spin(lambda: p.controller.snapshot()["state"] in ("done", "stopped", "paused")
                      and p.controller._request is None)
        return p.current

    # ------------------------------------------------------------------ settings

    def test_providers_are_saved_switched_and_deleted(self):
        p = self.panel
        dialog = self.window.open_settings()
        page = dialog.agent
        self.assertTrue(dialog.select_page("agent"))
        page.name.setText("DeepSeek")
        page.endpoint.setText(ENDPOINT)
        page.model.setCurrentText(MODEL)
        page.key.setText("test-only-1")
        page.save_api.click()
        providers, active = self.store.list()
        self.assertEqual([(x.name, x.endpoint, x.model, x.key) for x in providers],
                         [("DeepSeek", ENDPOINT, MODEL, "test-only-1")])
        self.assertEqual(active, providers[0].id)
        self.assertEqual(p._settings(), Settings("test-only-1", ENDPOINT, MODEL))
        self.assertFalse(page.key.text())
        self.assertIn("已保存", page.key.placeholderText())
        self.assertEqual(titles(page.list), ["● DeepSeek"])
        page.key.setText("test-only-2")
        page.save_api.click()
        self.assertEqual(p._settings().key, "test-only-2")
        p.model.setCurrentText("alternate")
        p.model.lineEdit().editingFinished.emit()
        self.assertEqual(p._settings().model, "alternate")
        # A second provider keeps its own address, model and key.
        page._add()
        page.preset.setCurrentIndex(3)
        page.name.setText("本机")
        page.model.setCurrentText("qwen")
        page.save_api.click()
        providers, active = self.store.list()
        self.assertEqual([(x.name, x.key) for x in providers], [("DeepSeek", "test-only-2"), ("本机", "")])
        self.assertEqual(active, providers[0].id)
        self.assertEqual(titles(page.list), ["● DeepSeek", "本机"])
        p._config_changed()
        self.spin(lambda: p.config.models.get(providers[1].id) is not None)
        p.model.activated[int].emit(model_row(p, providers[1].id, "qwen"))
        self.assertEqual(p._settings(), Settings("", "http://localhost:11434/v1", "qwen"))
        self.assertFalse(p.effort.isEnabled())
        self.assertEqual(p.model.currentText(), "qwen")
        page.list.setCurrentRow(0)
        page._confirm = lambda text: False
        page._delete()
        self.assertEqual(len(self.store.list()[0]), 2)
        page._confirm = lambda text: True
        page._delete()
        self.assertEqual([x.name for x in self.store.list()[0]], ["本机"])
        self.assertNotIn("test-only", feed_text(p) + page.notice.text() + page.key.placeholderText())

    def test_saved_key_never_follows_a_changed_address(self):
        p = self.panel
        page = self.window.open_settings().agent
        page.name.setText("DeepSeek")
        page.key.setText("fixture-only")
        page.save_api.click()
        page.endpoint.setText("https://example.invalid/v1")
        page.save_api.click()
        self.assertIn("请填写 API 密钥", page.notice.text())
        self.assertEqual(self.store.list()[0][0].endpoint, ENDPOINT)
        page.key.setText("other-fixture")
        page.save_api.click()
        self.assertEqual(p._settings(), Settings("other-fixture", "https://example.invalid/v1", MODEL))
        self.assertNotIn("fixture-only", repr(self.store.list()[0][0]))

    def test_store_failure_keeps_the_service_usable_for_this_session(self):
        p = self.panel
        page = self.window.open_settings().agent
        self.store.save = Mock(side_effect=OSError("fixture-only"))
        page.name.setText("DeepSeek")
        page.key.setText("fixture-only")
        page.save_api.click()
        self.assertIn("保存失败", page.notice.text())
        self.assertNotIn("fixture-only", page.notice.text() + page.key.text())
        self.assertEqual(p._settings(), Settings("fixture-only", ENDPOINT, MODEL))
        self.assertEqual(p.model.itemText(0), "临时服务")
        blocker = threading.Event()
        def blocking(turn, on_delta=None):
            blocker.wait(5)
            return answer("ok")
        with patch("bandscope.agent.deepseek.Turn.request", blocking):
            p.prompt.setPlainText("hello")
            self.assertTrue(p.start())
            self.spin(lambda: p.controller._request is not None)
            self.assertEqual(p.controller._turn.settings.key, "fixture-only")
            p.controller.stop()
            blocker.set()
        p.close()
        with self.assertRaisesRegex(Rejected, "no_provider"):
            p._settings()

    def test_start_without_provider_opens_agent_settings(self):
        p = self.panel
        self.assertIn("还没有配置模型服务", p.hint.text())
        self.assertTrue(p.hint.isVisible())
        p.prompt.setPlainText("hi")
        self.assertFalse(p.start())
        self.assertIsNone(p.controller._turn)
        self.assertIsNone(p.controller.task)
        self.assertIn("还没有配置模型服务", feed_text(p))
        self.assertIsNotNone(self.window.settings_dialog)
        self.assertEqual(self.window.settings_dialog.navigation.currentItem().text(0), "Agent")

    def test_hint_sentence_is_removed(self):
        self.configure()
        p = self.panel
        labels = "\n".join(label.text() for label in p.findChildren(QLabel))
        self.assertNotIn("新建视图、切片", labels + feed_text(p))
        self.assertFalse(p.hint.isVisible())
        self.assertEqual(p.hint.text(), "")

    def test_model_list_and_settings_page(self):
        self.configure()
        p = self.panel
        self.spin(lambda: p.model.count() == 3)
        self.assertEqual([p.model.itemText(i) for i in range(3)], ["DeepSeek", MODEL, "alternate"])
        self.assertEqual(p.model.currentText(), MODEL)
        p.gear.click()
        self.assertTrue(self.window.settings_dialog.select_page("agent"))
        self.assertIsInstance(self.window.settings_dialog.agent, AgentSettingsPanel)

    def test_limits_are_persisted_and_applied(self):
        self.configure()
        p = self.panel
        page = self.window.open_settings().agent
        self.assertEqual(page.context.value(), 1_000_000)
        self.assertEqual((page.steps.value(), page.steps.text()), (0, "不限"))
        self.assertEqual(page.session_tokens.value(), 0)
        page.context.setValue(64000)
        page.steps.setValue(25)
        page.session_tokens.setValue(5000)
        page.chat_only.setChecked(True)
        self.assertEqual((p.config.context_tokens, p.config.steps, p.config.session_tokens,
                          p.config.chat_only), (64000, 25, 5000, True))
        again = AgentConfig(self.window.settings, store=self.store,
                            sessions=SessionStore(self.root / "sessions"))
        self.assertEqual((again.context_tokens, again.steps, again.session_tokens, again.chat_only),
                         (64000, 25, 5000, True))
        blocker = threading.Event()
        def blocking(turn, on_delta=None):
            blocker.wait(5)
            return answer("ok")
        with patch("bandscope.agent.deepseek.Turn.request", blocking):
            p.prompt.setPlainText("hello")
            self.assertTrue(p.start())
            self.spin(lambda: p.controller._request is not None)
            turn = p.controller._turn
            self.assertEqual((turn.window, turn.remaining, turn.budget), (64000, 25, 5000))
            self.assertEqual(set(turn.tools), set(toolset("analysis", chat_only=True)))
            p.controller.stop()
            blocker.set()
        p.current.tokens = 5000
        p.controller._ensure_session().tokens = 5000
        p.prompt.setPlainText("again")
        self.assertFalse(p.start())
        self.assertIn("上限", feed_text(p))

    # ------------------------------------------------------------------ sessions

    def test_sessions_are_listed_searched_renamed_and_deleted(self):
        self.configure()
        p = self.panel
        self.ask("第一个问题", [answer("回答")])
        p.fresh.click()
        self.ask("第二个问题", [answer("回答")])
        self.assertEqual(titles(p.sessions), ["第二个问题", "第一个问题"])
        self.assertTrue(p.fresh.text().startswith("新建会话"))
        p.fresh.click()
        self.assertEqual(titles(p.sessions), ["新对话", "第二个问题", "第一个问题"])
        self.assertEqual(p.current.entries, [])
        self.assertNotIn("第一个问题", feed_text(p))
        self.assertIsNone(session_menu(p, "新对话"))  # 还没有保存的对话没有右键菜单
        p.search.setText("第一个")
        self.assertEqual(titles(p.sessions), ["第一个问题"])
        p.search.clear()
        p.sessions.setCurrentRow(2)
        self.assertEqual(p.current.title, "第一个问题")
        self.assertIn("第一个问题", feed_text(p))
        with patch("bandscope.ui.agent_dialog.QInputDialog.getText", return_value=("改名了", True)):
            session_menu(p, "第一个问题")[0].trigger()
        self.assertEqual(titles(p.sessions), ["第二个问题", "改名了"])
        p._confirm = lambda text: False
        session_menu(p, "改名了")[2].trigger()
        self.assertEqual(len(titles(p.sessions)), 2)
        p._confirm = lambda text: True
        session_menu(p, "改名了")[2].trigger()
        self.assertEqual(titles(p.sessions), ["第二个问题"])
        self.assertIn("第二个问题", feed_text(p))
        p.close()
        self.window.open_agent()
        self.assertEqual(titles(p.sessions), ["第二个问题"])
        self.assertIn("回答", feed_text(p))

    def test_tool_calls_go_to_the_collapsible_right_panel(self):
        self.configure()
        p = self.panel
        self.ask("看看当前页", [tool_reply("describe_page", self.target), answer("完成")])
        self.assertIn("describe_page", feed_text(p))
        self.assertIn("完成", feed_text(p))
        self.assertFalse(p.tool_panel.isVisible())
        self.assertEqual(p.tools_toggle.text(), "工具调用 (1)")
        p.tools_toggle.click()
        self.assertTrue(p.tool_panel.isVisible())
        folds = p.tool_list.findChildren(_Fold)
        self.assertEqual(len(folds), 1)
        self.assertIn("describe_page", folds[0].toggle.text())
        self.assertFalse(folds[0].body.isVisible())
        folds[0].toggle.click()
        self.assertTrue(folds[0].body.isVisible())
        self.assertIn("revision", folds[0].body.toPlainText())
        p.tools_toggle.click()
        self.assertFalse(p.tool_panel.isVisible())

    def test_history_is_replayed_within_the_context_window(self):
        self.configure()
        p = self.panel
        self.assertEqual(p.config.context_tokens, 1_000_000)
        seen = []

        def reply(turn, on_delta=None):
            seen.append(json.loads(json.dumps(turn.messages)))
            if len(seen) == 1:
                return tool_reply("get_workspace", {})
            return answer("ok", prompt_tokens=40, completion_tokens=2, total_tokens=42)

        with patch("bandscope.agent.deepseek.Turn.request", reply):
            for text in ("第一问", "第二问"):
                p.prompt.setPlainText(text)
                self.assertTrue(p.start())
                self.spin(lambda: p.controller.snapshot()["state"] in ("done", "stopped", "paused")
                          and p.controller._request is None)
        self.assertEqual([m["role"] for m in seen[0]], ["system", "user"])
        self.assertEqual([m["role"] for m in seen[1]], ["system", "user", "assistant", "tool"])
        self.assertEqual([m["role"] for m in seen[2][1:]],
                         ["user", "assistant", "tool", "assistant", "user"])
        self.assertEqual([seen[2][1]["content"], seen[2][4]["content"], seen[2][5]["content"]],
                         ["第一问", "ok", "第二问"])
        self.assertTrue(seen[2][3]["content"].startswith('{"ok": true'))
        self.assertNotIn("reasoning_content", json.dumps(seen[2]))
        p._read_snapshot()
        self.assertIn("上下文 42 / 1M", p.usage.toolTip())
        self.assertIn("本会话累计 84 tokens", p.usage.toolTip())
        self.assertEqual(p.usage.label, "<1%")

    def test_compaction_runs_inside_a_turn_and_is_announced(self):
        self.configure()
        p = self.panel
        p.config.set_limits(context_tokens=12000)
        real = deepseek.Turn.request
        bodies = []

        def transport(settings, body, timeout, on_delta):
            bodies.append(json.loads(json.dumps(body)))
            if body["messages"][0]["content"] == SUMMARY_INSTRUCTION:
                return answer("摘要：用户想改色带")
            return answer("好的", prompt_tokens=30, completion_tokens=2, total_tokens=32)

        def request(turn, on_delta=None):
            return real(turn, on_delta, transport=transport)

        with patch("bandscope.agent.deepseek.Turn.request", request):
            for text in ("把色带改成 inferno " * 1000, "再把相机转一下 " * 1000):
                p.prompt.setPlainText(text)
                self.assertTrue(p.start())
                self.spin(lambda: p.controller.snapshot()["state"] in ("done", "stopped", "paused")
                          and p.controller._request is None)
        self.assertEqual(len(bodies), 3)
        self.assertEqual([m["role"] for m in bodies[2]["messages"]], ["system", "user", "user"])
        self.assertTrue(bodies[2]["messages"][1]["content"].startswith(SUMMARY_PREFIX))
        self.assertIn("已自动压缩较早的 2 条对话记录。", feed_text(p))
        self.assertEqual([m["role"] for m in p.current.messages], ["user", "user", "assistant"])

    # ----------------------------------------------------------------- old flows

    def test_stdio(self):
        p = self.panel
        p._enable()
        config = json.loads(p.external_state()[1])["mcpServers"]["bandscope"]
        proc = subprocess.Popen([config["command"], *config["args"]], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(proc.kill)
        messages = [
            {"id": 0, "method": "initialize", "params": {"clientInfo": {"name": "fixture"}}},
            {"method": "notifications/initialized"},
            {"id": 1, "method": "tools/list"},
            {"id": 2, "method": "tools/call",
             "params": {"name": "describe_page", "arguments": self.target}},
        ]
        for message in messages:
            proc.stdin.write(json.dumps(dict(message, jsonrpc="2.0")).encode()+b"\n")
        proc.stdin.flush()
        self.spin(lambda: "describe_page" in feed_text(p) or proc.poll() is not None)
        self.assertIsNone(proc.poll())
        self.spin(lambda: not p.bridge.socket.bytesToWrite())
        time.sleep(.12)
        expected = set(p.bridge.protocol.session.available())
        p._disconnect()
        stdout, stderr = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, stderr[-300:])
        replies = [json.loads(line) for line in stdout.splitlines()]
        # MCP only exposes analysis tools and loaded-plugin actions; never authoring or one-shot tools.
        offered = {t["name"] for t in replies[1]["result"]["tools"]}
        self.assertEqual(offered, expected)
        self.assertTrue(offered <= set(toolset("analysis")))
        for absent in ("write_project_file", "delete_project_file", "load_project", "reload_project",
                       "test_project", "query_plugin_api", "run_oneshot_code", "ask_user"):
            self.assertNotIn(absent, offered)
        for present in ("describe_page", "export_1d", "list_plugin_actions", "run_plugin_action"):
            self.assertIn(present, offered)
        self.assertIn("revision", replies[2]["result"]["content"][0]["text"])
        self.assertEqual(p.tools_toggle.text(), "工具调用 (1)")
        self.assertEqual(p.current.entries[0]["origin"], "mcp")
        self.assertTrue(p.current.saved)

    def test_assistant(self):
        self.configure()
        p = self.panel
        p.prompt.setPlainText("EDC and CSV")

        def reply(turn, on_delta=None):
            messages = turn.messages
            n = sum(item["role"] == "tool" for item in messages)
            if n == 4:
                return {"choices": [{"message": {"content": "done"}}]}
            last = json.loads(messages[-1]["content"]) if n else {}
            args = self.target.copy()
            action = "describe_page"
            if n == 1:
                action = "run_selection_edc"
                args.update(revision=last["revision"], register=True, request_id="edc")
            if n == 2:
                args.update(page_id=last["result_page_id"])
            if n == 3:
                action = "export_1d"
                args.update(page_id=last["page_id"], revision=last["revision"], kind="data",
                            fmt="csv", filename="test.csv", request_id="out")
            fn = {"name": action, "arguments": json.dumps(args)}
            return {"choices": [{"message": {"role": "assistant",
                    "tool_calls": [{"id": str(n), "function": fn}]}}]}

        with patch("bandscope.agent.deepseek.Turn.request", reply):
            self.assertTrue(p.start())
            self.spin(lambda: p.controller.snapshot()["state"] in ("done", "stopped", "paused")
                      and p.controller._request is None)
        self.assertIn("done", feed_text(p))
        self.assertTrue((self.root / "test.csv").exists())
        self.assertEqual(p.current.messages[-1], {"role": "assistant", "content": "done"})
        self.assertEqual(sum(1 for e in p.current.entries if e["kind"] == "tool"), 4)
        p.close()
        self.window.open_agent()
        self.assertIn("done", feed_text(p))

    def test_queued_tool_is_cancelled_and_background_reply_is_ignored(self):
        self.configure()
        p = self.panel
        blocker = threading.Event()

        def blocking(turn, on_delta=None):
            blocker.wait(5)
            return answer("late reply")

        with patch("bandscope.agent.deepseek.Turn.request", blocking):
            p.prompt.setPlainText("request")
            self.assertTrue(p.start())
            self.spin(lambda: p.controller._request is not None)
            grant = p.controller._grant
            p.controller.stop()
            blocker.set()
            self.spin(lambda: p.controller.snapshot()["state"] == "stopped")
        self.assertFalse(grant.active)
        self.assertTrue(p.sessions.isEnabled())
        with patch("bandscope.agent.deepseek.Turn.request", side_effect=TimeoutError("private")):
            p.prompt.setPlainText("request")
            self.assertTrue(p.start())
            self.spin(lambda: p.controller.snapshot()["state"] in ("paused", "stopped", "done")
                      and p.controller._request is None)
        self.assertIn("超时", feed_text(p))
        self.assertNotIn("private", feed_text(p))

    def test_inline_approval_allow_deny_and_stop(self):
        self.configure()
        p = self.panel
        p.mode.setCurrentIndex(0)

        def reply(turn, on_delta=None):
            if turn.messages[-1].get("role") == "user":
                return tool_reply("get_workspace", {})
            return {"choices": [{"message": {"content": "ok"}}]}

        with patch("bandscope.agent.deepseek.Turn.request", reply):
            for kind, expected in (("approve", "已允许"), ("decline", "已拒绝"),
                                   ("stop", "已停止")):
                p.prompt.setPlainText("hello")
                self.assertTrue(p.start())
                self.spin(lambda: p.controller.snapshot()["state"] == "waiting_permission")
                cards = [card_id for card_id in p.controller.snapshot()["pending_cards"]]
                self.assertTrue(cards)
                if kind == "stop":
                    p.go.click()
                else:
                    self.assertTrue(p._cmd(kind, cards[0]))
                expected_state = "stopped" if kind in ("decline", "stop") else "done"
                self.spin(lambda: p.controller.snapshot()["state"] == expected_state
                          and p.controller._request is None)
                self.assertIn(expected, feed_text(p))
        self.assertIn("ok", feed_text(p))
        approvals = [e["approved"] for e in p.controller._ensure_session().entries
                     if e.get("kind") == "approval"]
        self.assertEqual(approvals, [True, False, False])

    def test_budget_stop_shows_verified_artifacts_once(self):
        self.configure()
        panel = self.panel
        blocker = threading.Event()

        def blocking(turn, on_delta=None):
            blocker.wait(5)
            return answer("late")

        with patch("bandscope.agent.deepseek.Turn.request", blocking):
            panel.prompt.setPlainText("核对结果")
            self.assertTrue(panel.start())
            self.spin(lambda: panel.controller._request is not None)
            controller = panel.controller
            for _ in range(2):
                controller.task.evidence.append({
                    "tool": "create_result", "refs": ["kept-page"],
                    "facts": {"result_page_id": "kept-page"}, "scope": 1, "summary": "kept"})
            controller._handle_segment_timeout()
            blocker.set()
        self.spin(lambda: panel.controller.snapshot()["state"] == "paused")
        texts = [entry.get("text", "") for entry in panel.controller._ensure_session().entries
                 if entry.get("kind") == "notice"]
        notice = next(text for text in reversed(texts) if "kept-page" in text)
        self.assertEqual(notice.count("kept-page"), 1)
        self.assertIn("继续", notice)
        self.assertIn("kept-page", feed_text(panel))

    def test_closing_during_inline_approval_ends_the_turn(self):
        self.configure()
        p = self.panel
        p.mode.setCurrentIndex(0)

        def reply(turn, on_delta=None):
            return tool_reply("get_workspace", {})

        with patch("bandscope.agent.deepseek.Turn.request", reply):
            p.prompt.setPlainText("hello")
            self.assertTrue(p.start())
            self.spin(lambda: p.controller.snapshot()["state"] == "waiting_permission")
            session_id = p.controller.snapshot()["session_id"]
            p.reject()
        self.assertFalse(p.isVisible())
        self.assertTrue(p.controller.closed)
        stored = self.config.sessions.load(session_id)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.task["state"], "paused")
        self.assertFalse(any(entry.get("kind") == "tool"
                             for entry in p.controller._ensure_session().entries))

    def test_enter_sends_and_conversation_survives_close(self):
        self.configure()
        p = self.panel
        blocker = threading.Event()

        def blocking(turn, on_delta=None):
            blocker.wait(5)
            return answer("ok")

        p.prompt.setPlainText("first")
        with patch("bandscope.agent.deepseek.Turn.request", blocking):
            QTest.keyClick(p.prompt, Qt.Key_Return)
            self.spin(lambda: p.controller._request is not None)
            self.assertEqual(p.controller.snapshot()["state"], "running")
            p.controller.stop()
            blocker.set()
            self.spin(lambda: p.controller.snapshot()["state"] == "stopped")
        p.prompt.setPlainText("a")
        p.prompt.moveCursor(QTextCursor.End)
        QTest.keyClick(p.prompt, Qt.Key_Return, Qt.ShiftModifier)
        self.assertEqual(p.prompt.toPlainText(), "a\n")
        self.assertEqual(p.controller.snapshot()["state"], "stopped")
        p.close()
        self.window.open_agent()
        self.assertIn("first", feed_text(self.window.agent_dialog))

    def test_grant_changes_apply_to_the_running_turn(self):
        self.configure()
        p = self.panel
        blocker = threading.Event()

        def blocking(turn, on_delta=None):
            blocker.wait(5)
            return answer("ok")

        with patch("bandscope.agent.deepseek.Turn.request", blocking):
            p.prompt.setPlainText("hello")
            self.assertTrue(p.start())
            self.spin(lambda: p.controller._request is not None)
            grant = p.controller._grant
            self.assertEqual(grant.policy, "always")
            p.mode.setCurrentIndex(0)
            self.assertEqual(grant.policy, "ask")
            self.assertTrue(grant.active)
            grant.history["probe"] = ("digest", {"ok": True})
            p.effort.setCurrentIndex(1)
            self.assertEqual(p.config.effort, "low")
            p.model.setCurrentText("alternate")
            p.model.lineEdit().editingFinished.emit()
            p._toggle_source(next(iter(p.sources)), False)
            self.assertEqual(p.controller.snapshot()["sources"], [])
            self.assertEqual(grant.history, {})
            self.assertEqual(grant.policy, "ask")
            p.controller.stop()
            blocker.set()
        self.assertEqual(self.store.list()[0][0].model, "alternate")

    def test_reconnect_replays_receipt_only_after_approval(self):
        p = self.panel
        p._enable()
        first = p._mcp_grant("MCP")
        first.history["id"] = ("digest", {"ok": True})
        bridge = p.bridge
        bridge.pair = lambda name: p._mcp_grant("MCP")
        bridge._authorize("client")
        bridge._completed.update(first.history)
        bridge.pair = lambda name: None
        self.assertIsNone(bridge._authorize("client"))
        bridge.pair = lambda name: p._mcp_grant("MCP")
        self.assertEqual(bridge._authorize("client").history, first.history)
        self.assertFalse(bridge._authorize("other").history)
        p._disconnect()
        self.assertFalse(bridge._completed)

    def test_two_windows_have_distinct_servers_and_grants(self):
        other = control_window()
        self.addCleanup(other.close)
        isolated_agent(other, self.root / "other")
        path = self.root / "second.npz"
        synthetic_npz(path, seed=31)
        self.assertTrue(other.load_data(str(path)))
        other.core.source_identity.future.result(timeout=15)
        other.open_agent()
        other.agent_dialog.controller.toggle_source(other.source_manager.active_id, True)
        self.panel._enable()
        other.agent_dialog._enable()
        first = self.panel.bridge.server
        second = other.agent_dialog.bridge.server
        self.assertTrue(first.isListening() and second.isListening())
        self.assertNotEqual(first.serverName(), second.serverName())
        denied = other.agent_dialog._mcp_grant("MCP").call("describe_page", self.target)
        self.assertEqual(denied["error_code"], "not_authorized")
        self.panel.reject()
        self.assertFalse(first.isListening())
        self.assertTrue(second.isListening())


if __name__ == "__main__":
    unittest.main()
