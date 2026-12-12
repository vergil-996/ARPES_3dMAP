"""Real Qt window, local stdio subprocess, synthetic model. No API key required."""
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PyQt5.QtWidgets import QApplication

from bandscope.agent.deepseek import ENDPOINT, MODEL, Settings
from bandscope.agent.tools import Rejected
from bandscope.core.crop_model import CropSelection
from tests.support.view_recipe import control_window, synthetic_npz


class AgentClients(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        store = patch("bandscope.ui.agent_dialog.ProfileStore", autospec=True)
        self.store = store.start().return_value
        self.addCleanup(store.stop)
        self.store.load.return_value = None
        self.store.save.side_effect = lambda settings: setattr(self.store.load, "return_value", settings)
        self.store.delete.side_effect = lambda: setattr(self.store.load, "return_value", None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.window = w = control_window()
        self.addCleanup(w.close)
        path = self.root/"secret.npz"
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

    def spin(self, done, timeout=20):
        deadline = time.monotonic() + timeout
        while not done() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.01)
        self.assertTrue(done(), self.panel.transcript.toPlainText()[-300:])

    def test_save_restore_rotate_and_delete(self):
        p = self.panel
        p.key.setText("test-only-1")
        p.save_api.click()
        self.assertEqual(self.store.load(), Settings("test-only-1", ENDPOINT, MODEL))
        self.assertFalse(p.key.text())
        self.assertTrue(p.forget_api.isEnabled())
        p.close()
        self.window.open_agent()
        self.assertEqual(p.tabs.currentIndex(), 0)
        self.assertEqual(p._settings().key, "test-only-1")
        p.key.setText("test-only-2")
        p.model.setText("alternate")
        p.save_api.click()
        other = control_window()
        self.addCleanup(other.close)
        other.open_agent()
        q = other.agent_dialog
        self.assertEqual(q.model.text(), "alternate")
        self.assertFalse(q.key.text())
        q.prompt.setPlainText("Hello")
        q.start()
        self.assertEqual(q.turn.settings.key, "test-only-2")
        q.cancel()
        self.assertNotIn("test-only", q.transcript.toPlainText() + q.key.placeholderText())
        p._confirm = lambda _: False
        p.forget_api.click()
        self.assertIsNotNone(self.store.load())
        p._confirm = lambda _: True
        p.forget_api.click()
        self.assertIsNone(self.store.load())
        with self.assertRaisesRegex(Rejected, "profile_changed"):
            q._settings()
        p.close()
        self.window.open_agent()
        self.assertFalse(p.forget_api.isEnabled())
        with self.assertRaisesRegex(Rejected, "missing_key"):
            p._settings()

    def test_saved_secret_never_crosses_endpoints(self):
        p = self.panel
        p.endpoint.setText("https://example.invalid/v1")
        p.model.setText("custom")
        p.key.setText("fixture-only")
        p.save_api.click()
        p.close()
        p.endpoint.setText(ENDPOINT)
        self.window.open_agent()
        self.assertEqual(p._settings(), Settings("fixture-only", "https://example.invalid/v1", "custom"))
        for url in ("https://example.invalid/v2", "http://localhost:9034", "https://another.invalid"):
            p.endpoint.setText(url)
            self.assertFalse(p._settings().key)
            self.assertFalse(p.forget_api.isEnabled())
        p.endpoint.setText(ENDPOINT)
        with self.assertRaisesRegex(Rejected, "missing_key"):
            p._settings()

    def test_store_unavailable_does_not_leak_or_claim_saved(self):
        p = self.panel
        self.store.save.side_effect = OSError("fixture-only")
        p.key.setText("fixture-only")
        p.save_api.click()
        self.assertIn("保存失败", p.notice.text())
        self.assertNotIn("fixture-only", p.notice.text())
        self.assertFalse(p.forget_api.isEnabled())
        p.close()
        self.store.load.side_effect = OSError("fixture-only")
        self.window.open_agent()
        self.assertIn("无法读取", p.notice.text())
        self.assertNotIn("fixture-only", p.notice.text())
        self.assertEqual(p.key.text(), "")

    def test_stdio(self):
        p = self.panel
        p._enable()
        config = json.loads(p.config.toPlainText())["mcpServers"]["bandscope"]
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
        self.spin(lambda: "describe_page" in p.transcript.toPlainText() or proc.poll() is not None)
        self.assertIsNone(proc.poll())
        self.spin(lambda: not p.bridge.socket.bytesToWrite())
        time.sleep(.12)
        p._disconnect()
        stdout, stderr = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, stderr[-300:])
        replies = [json.loads(line) for line in stdout.splitlines()]
        from bandscope.agent.tools import TOOLS
        self.assertEqual({t["name"] for t in replies[1]["result"]["tools"]}, set(TOOLS))
        self.assertIn("revision", replies[2]["result"]["content"][0]["text"])

    def test_assistant(self):
        p = self.panel
        p.key.setText("test-only")
        p.prompt.setPlainText("EDC and CSV")
        def reply(turn):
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
            p.start()
            self.spin(lambda: p.turn is None)
        self.assertIn("done", p.transcript.toPlainText())
        self.assertTrue((self.root/"test.csv").exists())
        p.close()
        self.assertEqual(p.key.text(), "")

    def test_queued_tool_is_cancelled_and_background_reply_is_ignored(self):
        p = self.panel
        p.key.setText("fixture")
        p.prompt.setPlainText("request")
        p.start()
        p._pause()
        self.assertFalse(p.timer.isActive())
        p.turn.pending.append(("id", "get_workspace", {}))
        grant = p.session
        p.cancel()
        self.assertFalse(grant.active)
        self.assertFalse(p.records)
        p.endpoint.setText("http://localhost:8111")
        self.assertFalse(p.key.text())
        p.prompt.setPlainText("request")
        with patch("bandscope.agent.deepseek.Turn.request", side_effect=TimeoutError("private")):
            p.start()
            self.spin(lambda: not p.turn)
        self.assertIn("超时", p.transcript.toPlainText())
        self.assertNotIn("private", p.transcript.toPlainText())

    def test_reconnect_replays_receipt_only_after_approval(self):
        p = self.panel
        p._enable()
        first = p._grant("MCP")
        first.history["id"] = ("digest", {"ok": True})
        bridge = p.bridge
        bridge.pair = lambda name: p._grant("MCP")
        bridge._authorize("client")
        bridge._completed.update(first.history)
        bridge.pair = lambda name: None
        self.assertIsNone(bridge._authorize("client"))
        bridge.pair = lambda name: p._grant("MCP")
        self.assertEqual(bridge._authorize("client").history, first.history)
        self.assertFalse(bridge._authorize("other").history)
        p._disconnect()
        self.assertFalse(bridge._completed)

    def test_two_windows_have_distinct_servers_and_grants(self):
        other = control_window()
        self.addCleanup(other.close)
        path = self.root/"second.npz"
        synthetic_npz(path, seed=31)
        self.assertTrue(other.load_data(str(path)))
        other.core.source_identity.future.result(timeout=15)
        other.open_agent()
        self.panel._enable()
        other.agent_dialog._enable()
        first = self.panel.bridge.server
        second = other.agent_dialog.bridge.server
        self.assertTrue(first.isListening() and second.isListening())
        self.assertNotEqual(first.serverName(), second.serverName())
        denied = other.agent_dialog._grant("MCP").call("describe_page", self.target)
        self.assertEqual(denied["error_code"], "not_authorized")
        self.panel.reject()
        self.assertFalse(first.isListening())
        self.assertTrue(second.isListening())
