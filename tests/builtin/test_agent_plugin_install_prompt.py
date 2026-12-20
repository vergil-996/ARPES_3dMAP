# -*- coding: utf-8 -*-
"""Regression tests for plugin install prompting, bottom-anchored card, and persistent bar."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5 import QtWidgets

from bandscope.contracts.agent import AuthorizationClass
from bandscope.kernel.lifecycle import KernelRuntime

from bandscope.builtin.agent.cards import PluginCard, view_payload
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.dialog import AgentDialog
from bandscope.builtin.agent.tools import toolset

from tests.builtin.test_agent_support import write_probe_project


def ensure_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class _IsolatedProviderStore:
    def __init__(self) -> None:
        self.providers: List[Any] = []
        self.active = None

    def list(self):
        return list(self.providers), self.active

    def get(self, provider_id):
        return next((item for item in self.providers if item.id == provider_id), None)

    def save(self, provider, *, active=None):
        self.providers = [item for item in self.providers if item.id != provider.id] + [provider]
        if active is not None:
            self.active = active
        elif self.active is None:
            self.active = provider.id

    def set_active(self, provider_id):
        self.active = provider_id

    def delete(self, provider_id):
        self.providers = [item for item in self.providers if item.id != provider_id]
        if self.active == provider_id:
            self.active = self.providers[0].id if self.providers else None


class _Receipt:
    def __init__(self, ok: bool, result: Any = None, message: str = "") -> None:
        self.ok = ok
        self.result = result
        self.message = message


class _FakeShell:
    def __init__(self, installed_versions: Dict[str, str] | None = None, install_ok: bool = True) -> None:
        self.installed_versions: Dict[str, str] = dict(installed_versions or {})
        self.install_ok = install_ok
        self.commands: List[tuple[str, Dict[str, Any]]] = []

    def execute_command(self, command_id: str, **kwargs: Any) -> _Receipt:
        self.commands.append((command_id, dict(kwargs)))
        if command_id == "builtin.shell:project_versions":
            ids = kwargs.get("project_ids") or ()
            return _Receipt(True, {pid: self.installed_versions.get(pid, "") for pid in ids})
        if command_id == "builtin.shell:review_project_install":
            pid = str(kwargs.get("project_id") or "")
            if self.install_ok:
                self.installed_versions[pid] = "1.0.0"
                return _Receipt(True, {"ok": True, "version": "1.0.0", "message": "已安装"})
            return _Receipt(True, {"ok": False, "error_code": "declined", "message": "已取消"})
        return _Receipt(False, None, f"unknown command {command_id}")


class PluginInstallPromptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = ensure_app()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-install-prompt-")
        self.tmp = Path(self._tmp.name)
        data_root = self.tmp / "data"
        settings_dir = data_root / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(self.tmp / "derived")}, ensure_ascii=False),
            encoding="utf-8",
        )
        self._boot()

    def _boot(self):
        self.kernel = KernelRuntime(data_root=self.tmp / "data")
        receipt = self.kernel.boot()
        self.assertTrue(receipt.ok and receipt.healthy, receipt.to_dict())
        self.instance = self.kernel.active_instance("builtin.agent")
        self.assertIsNotNone(self.instance)
        self.agent_runtime = self.instance.plugin.runtime
        self.agent_runtime.set_provider_store(_IsolatedProviderStore())
        self.agent_runtime.config.set_unsaved(
            Provider("0" * 16, "offline", "http://localhost", "deepseek-flash", "")
        )
        self.fake_shell = _FakeShell()
        self.orig_shell = self.agent_runtime.shell
        self.agent_runtime.shell = self.fake_shell

    def tearDown(self) -> None:
        self.agent_runtime.shell = self.orig_shell
        try:
            self.kernel.shutdown()
        except Exception:
            pass
        self._tmp.cleanup()

    def _reply(self, content: str = "", calls=None) -> Dict[str, Any]:
        message: Dict[str, Any] = {"role": "assistant", "content": content}
        finish = "stop"
        if calls:
            message["tool_calls"] = [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                }
                for call_id, name, args in calls
            ]
            finish = "tool_calls"
        return {
            "choices": [{"message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
        }

    def _scripted(self, steps):
        requests: List[Dict[str, Any]] = []

        def transport(settings, body, timeout, on_delta=None):
            requests.append(body)
            index = len(requests) - 1
            item = steps[index] if index < len(steps) else self._reply("完成。")
            if callable(item):
                item = item(index, body)
            if isinstance(item, str):
                return self._reply(content=item)
            if isinstance(item, dict) and "choices" in item:
                return item
            return self._reply(content=str(item.get("content", "")), calls=item.get("calls"))

        return transport, requests

    def _write_project(self, project_id: str = "probe.install.demo", version: str = "1.0.0") -> str:
        prev_cb = self.agent_runtime.confirm_callback
        self.agent_runtime.confirm_callback = lambda _prompt: True
        try:
            res = write_probe_project(self.agent_runtime, project_id=project_id, version=version)
        finally:
            self.agent_runtime.confirm_callback = prev_cb
        self.assertTrue(res.get("digest"), res)
        return project_id

    def test_toolset_scope_and_choice_gate(self) -> None:
        self.assertIn("request_install_project", toolset("authoring"))
        self.assertNotIn("request_install_project", toolset("analysis"))
        self.assertNotIn("request_install_project", toolset("authoring", "plan"))
        self.assertNotIn("request_install_project", toolset("authoring", chat_only=True))

        spec = toolset("authoring")["request_install_project"]
        self.assertTrue(spec.interaction)
        self.assertIs(spec.op_class, AuthorizationClass.CHOICE)

        pid = self._write_project()
        for level in ("ask", "auto", "always"):
            self.agent_runtime.set_authorization_level(level)
            res = self.agent_runtime.execute_tool("request_install_project", {"project_id": pid})
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("requires_user_choice"))
            self.assertFalse(
                any(cmd == "builtin.shell:review_project_install" for cmd, _ in self.fake_shell.commands)
            )

    def test_plugin_card_shows_install_reason_when_requested(self) -> None:
        card_data = view_payload({
            "kind": "plugin",
            "card_id": "plugin-1",
            "project_id": "probe.install.demo",
            "project": {"name": "演示插件", "version": "1.0.0", "complete": True, "digest": "abc"},
            "installed_version": "",
            "install_requested": True,
            "install_reason": "已完成自测并试用正常",
        })
        widget = PluginCard(card_data, lambda *a, **k: None)
        self.assertIsNotNone(widget.install_request_label)
        self.assertIn("已完成自测并试用正常", widget.install_request_label.text())

        not_req = view_payload({
            "kind": "plugin",
            "card_id": "plugin-2",
            "project_id": "probe.install.demo",
            "project": {"name": "演示插件", "version": "1.0.0", "complete": True, "digest": "abc"},
            "installed_version": "",
            "install_requested": False,
        })
        widget2 = PluginCard(not_req, lambda *a, **k: None)
        self.assertIsNone(widget2.install_request_label)

    def test_reanchor_pause_turn_and_persistent_bar_lifecycle(self) -> None:
        pid = self._write_project("probe.install.flow", version="1.0.0")
        ctrl = self.agent_runtime.controller()
        ctrl.set_work_mode("authoring")
        dlg = AgentDialog(self.agent_runtime, controller=ctrl)
        try:
            # 1. Create the initial plugin card early in the conversation, followed by chat messages.
            ctrl._maybe_plugin_card("check_project", {"project_id": pid}, {"ok": True})
            plugin_cards = [c for c in ctrl.cards.values() if c.get("kind") == "plugin"]
            self.assertEqual(len(plugin_cards), 1)
            card_id = plugin_cards[0]["card_id"]
            ctrl._record_entry({"kind": "assistant", "text": "过程消息 1"})
            ctrl._record_entry({"kind": "assistant", "text": "过程消息 2"})
            dlg.refresh_all()

            card_widget = dlg._feed_cards[card_id]
            self.assertEqual(dlg.feed_layout.indexOf(card_widget), -1, "待安装插件卡应停靠在 card_dock 中")
            self.assertFalse(dlg.card_dock.isHidden())
            self.assertEqual(dlg._dock_card_id, card_id)
            self.assertFalse(dlg.card_dock_dismiss.isHidden())
            self.assertEqual(card_widget.install_button.text(), "安装")
            self.assertFalse(hasattr(dlg, "plugin_install_bar"))

            # 2. Agent calls request_install_project: card reanchors to bottom and turn stops without extra LLM call.
            transport, requests = self._scripted([
                {"calls": [
                    ("chk-inst-1", "check_requirements", {
                        "scope_version": 1, "goal": "请求安装插件",
                        "completion_basis": "发起安装确认卡", "key_choices": [], "ready": True,
                    }),
                    ("c1", "request_install_project", {"project_id": pid, "reason": "试用通过，是否安装？"}),
                ]},
                {"content": "这条后续输出不应被请求！"},
            ])
            ctrl.transport = transport
            sent = ctrl.send("把这个插件装到已安装插件里")
            self.assertTrue(sent.get("ok"), sent)
            self.assertEqual(ctrl.wait_idle(5), "idle")
            self.assertEqual(len(requests), 1, "调用 request_install_project 后应立即暂停等待用户，不再多发一次模型请求")

            plugin_cards = [c for c in ctrl.cards.values() if c.get("kind") == "plugin"]
            self.assertEqual(len(plugin_cards), 1, "不应重复创建插件卡")
            self.assertTrue(plugin_cards[0].get("install_requested"))
            self.assertEqual(ctrl._card_order[-1], card_id)

            # Card remains docked above composer with install prompt text.
            dlg.refresh_all()
            self.assertFalse(dlg.card_dock.isHidden())
            self.assertEqual(dlg._dock_card_id, card_id)
            self.assertEqual(dlg.card_dock_title.text(), "待确认安装插件")
            self.assertIn("试用通过", dlg._feed_cards[card_id].install_request_label.text())

            # Even after more messages, the card stays docked above the composer.
            ctrl._record_entry({"kind": "assistant", "text": "后续聊天 1"})
            ctrl._record_entry({"kind": "assistant", "text": "后续聊天 2"})
            dlg.refresh_all()
            self.assertFalse(dlg.card_dock.isHidden())
            self.assertEqual(dlg._dock_card_id, card_id)
            self.assertEqual(dlg.feed_layout.indexOf(dlg._feed_cards[card_id]), -1)

            # 3. Clicking dismiss (×) hides the card from card_dock back into the feed for the same digest.
            dlg.card_dock_dismiss.click()
            self.assertTrue(dlg.card_dock.isHidden())
            pos_dismissed = dlg.feed_layout.indexOf(dlg._feed_cards[card_id])
            self.assertGreaterEqual(pos_dismissed, 0)

            # 4. Calling request_install_project again re-docks the card.
            ctrl.transport, req2 = self._scripted([
                {"calls": [
                    ("chk-inst-2", "check_requirements", {
                        "scope_version": 1, "goal": "再次请求安装插件",
                        "completion_basis": "重新展开安装确认卡", "key_choices": [], "ready": True,
                    }),
                    ("c2", "request_install_project", {"project_id": pid, "reason": "再次请求安装"}),
                ]},
            ])
            ctrl.send("再给我安装按钮")
            self.assertEqual(ctrl.wait_idle(5), "idle")
            self.assertEqual(len(req2), 1)
            dlg.refresh_all()
            self.assertFalse(dlg.card_dock.isHidden())
            self.assertEqual(dlg._dock_card_id, card_id)

            # 5. Clicking install button on the docked PluginCard invokes shell review_project_install,
            # hides card_dock, and drops the card back into the feed.
            dlg._feed_cards[card_id].install_button.click()
            self.assertTrue(
                any(cmd == "builtin.shell:review_project_install" and kw.get("project_id") == pid
                    for cmd, kw in self.fake_shell.commands)
            )
            self.assertEqual(ctrl.cards[card_id].get("installed_version"), "1.0.0")
            self.assertFalse(ctrl.cards[card_id].get("install_requested"))
            self.assertTrue(dlg.card_dock.isHidden())
            self.assertGreaterEqual(dlg.feed_layout.indexOf(dlg._feed_cards[card_id]), 0)

            # 6. Calling request_install_project when already installed & unchanged reports already_installed.
            ctrl.transport, req3 = self._scripted([
                {"calls": [
                    ("chk-inst-3", "check_requirements", {
                        "scope_version": 1, "goal": "检查已安装插件版本",
                        "completion_basis": "返回 already_installed", "key_choices": [], "ready": True,
                    }),
                    ("c3", "request_install_project", {"project_id": pid}),
                ]},
                {"content": "已经是最新版本。"},
            ])
            ctrl.send("再安装一次")
            self.assertEqual(ctrl.wait_idle(5), "idle")
            self.assertEqual(len(req3), 2)
            self.assertTrue(dlg.card_dock.isHidden())
        finally:
            dlg.close()

    def test_incomplete_project_rejected(self) -> None:
        incomplete_dir = self.agent_runtime.projects.root / "probe.incomplete"
        incomplete_dir.mkdir(parents=True, exist_ok=True)
        (incomplete_dir / "README.md").write_text("hi", encoding="utf-8")
        ctrl = self.agent_runtime.controller()
        ctrl.set_work_mode("authoring")
        ctrl.transport, requests = self._scripted([
            {"calls": [
                ("chk-inc", "check_requirements", {
                    "scope_version": 1, "goal": "检查不完整工程安装请求",
                    "completion_basis": "工程不完整应被拒绝", "key_choices": [], "ready": True,
                }),
                ("c1", "request_install_project", {"project_id": "probe.incomplete"}),
            ]},
            {"content": "工程不完整。"},
        ])
        ctrl.send("安装这个空工程")
        self.assertEqual(ctrl.wait_idle(5), "idle")
        self.assertEqual(len(requests), 2)
        self.assertIsNone(ctrl.pending_install_card())

    def test_failed_selftest_blocks_and_missing_selftest_warns(self) -> None:
        from bandscope.contracts.agent import SelfTestReport

        pid = self._write_project("probe.install.gate", version="1.0.0")
        summary = self.agent_runtime.projects.summary(pid)
        digest = str(summary.get("digest") or "")

        # 1. Missing selftest warns on card payload and label, still allows user decision.
        ctrl = self.agent_runtime.controller()
        ctrl.set_work_mode("authoring")
        ctrl.transport, _reqs = self._scripted([
            {"calls": [
                ("chk-gate-1", "check_requirements", {
                    "scope_version": 1, "goal": "安装未自测插件",
                    "completion_basis": "卡片提示尚未完成自测", "key_choices": [], "ready": True,
                }),
                ("c1", "request_install_project", {"project_id": pid}),
            ]},
        ])
        ctrl.send("安装未自测插件")
        self.assertEqual(ctrl.wait_idle(5), "idle")
        card = ctrl.pending_install_card()
        self.assertIsNotNone(card)
        self.assertEqual(card.get("selftest_status"), "not_run")
        self.assertTrue(card.get("selftest_warning"))
        widget = PluginCard(view_payload(card), lambda *a, **k: None)
        self.assertIn("尚未完成", widget.install_request_label.text())

        # 2. Failed content-bound smoke/selftest blocks request_install_project.
        self.agent_runtime.projects.reports[pid] = SelfTestReport(
            project_id=pid,
            content_sha256=digest,
            numeric_passed=False,
            interaction_passed=False,
            static_check_passed=True,
            details={"smoke_state": "failed", "smoke_error": "boom"},
        )
        ctrl.transport, reqs2 = self._scripted([
            {"calls": [
                ("chk-inst-fail", "check_requirements", {
                    "scope_version": 1, "goal": "请求安装插件",
                    "completion_basis": "自测通过方可安装", "key_choices": [], "ready": True,
                }),
                ("c2", "request_install_project", {"project_id": pid}),
            ]},
            {"content": "自测未通过。"},
        ])
        ctrl.send("强行安装失败插件")
        self.assertEqual(ctrl.wait_idle(5), "idle")
        self.assertEqual(len(reqs2), 2, "自测失败时不应暂停弹安装条，应返回失败给模型修正")

    def test_authoring_output_disables_docked_plugin_card_until_idle(self) -> None:
        pid = self._write_project("probe.install.busy", version="1.0.0")
        ctrl = self.agent_runtime.controller()
        ctrl.set_work_mode("authoring")
        dlg = AgentDialog(self.agent_runtime, controller=ctrl)
        try:
            ctrl._maybe_plugin_card("check_project", {"project_id": pid}, {"ok": True})
            plugin_card = next(c for c in ctrl.cards.values() if c.get("kind") == "plugin")
            cid = plugin_card["card_id"]
            ctrl.state = "running"
            dlg.refresh_all()

            widget = dlg._feed_cards[cid]
            self.assertFalse(dlg.card_dock.isHidden())
            self.assertEqual(dlg._dock_card_id, cid)
            self.assertEqual(dlg.feed_layout.indexOf(widget), -1)
            self.assertFalse(widget.output_busy_label.isHidden())
            self.assertIn("模型正在输出", widget.output_busy_label.text())
            for btn in (widget.open_button, widget.install_button, widget.export_button, widget.more_button):
                self.assertFalse(btn.isEnabled())
            for action in widget.menu_actions.values():
                self.assertFalse(action.isEnabled())
            blocked = dlg._dispatch("plugin_action", cid, "install")
            self.assertEqual(blocked.get("error_code"), "busy")

            for state in ("waiting_question", "waiting_permission", "waiting_plan",
                          "waiting_background", "paused", "recovering", "error"):
                with self.subTest(state=state):
                    ctrl.state = state
                    dlg.refresh_all()
                    self.assertFalse(widget.install_button.isEnabled())
                    self.assertFalse(dlg.card_dock_dismiss.isEnabled())
                    self.assertEqual(dlg._dispatch("plugin_action", cid, "install")["error_code"], "busy")
                    self.assertEqual(ctrl.plugin_action(cid, "load")["error_code"], "busy")

            # Model stops outputting -> docked PluginCard buttons re-enable and busy hint hides.
            ctrl.state = "idle"
            dlg.refresh_all()
            self.assertTrue(widget.output_busy_label.isHidden())
            self.assertTrue(widget.install_button.isEnabled())
            self.assertTrue(widget.export_button.isEnabled())
            self.assertTrue(widget.more_button.isEnabled())

            # Streaming delta alone in authoring mode also locks buttons until cleared.
            dlg._apply_delta({"kind": "content", "text": "继续解释插件用法"})
            self.assertFalse(widget.output_busy_label.isHidden())
            self.assertFalse(widget.install_button.isEnabled())
            dlg._clear_live_widgets()
            self.assertTrue(widget.output_busy_label.isHidden())
            self.assertTrue(widget.install_button.isEnabled())

            # Non-authoring mode is unaffected by running state.
            ctrl.set_work_mode("analysis")
            ctrl.state = "running"
            dlg.refresh_all()
            self.assertTrue(widget.output_busy_label.isHidden())
            self.assertTrue(widget.install_button.isEnabled())
        finally:
            dlg.close()

    def test_pending_question_survives_host_restart_and_blocks_install_until_reply(self):
        pid = self._write_project("probe.install.restart")
        ctrl = self.agent_runtime.controller()
        self.assertTrue(ctrl.set_work_mode("authoring")["ok"])
        self.assertTrue(ctrl.set_project(pid))
        ctrl._maybe_plugin_card("check_project", {"project_id": pid}, {"ok": True})
        plugin_id = ctrl.pending_install_card()["card_id"]
        question = {"id": "mode", "prompt": "如何显示？", "context": "选择布局",
                    "selection": "single", "allow_text": False,
                    "options": [{"id": "a", "label": "并排", "reason": "对比", "recommended": True},
                                {"id": "b", "label": "叠加", "reason": "对齐", "recommended": False}]}
        ctrl.transport, _ = self._scripted([{"calls": [("ask1", "ask_user", {"questions": [question]})]}])
        self.assertTrue(ctrl.send("调整显示方式")["ok"])
        self.assertEqual(ctrl.wait_idle(), "waiting_question")
        sid, tid = ctrl.session_id, ctrl.task.id
        cid = ctrl._held_call["card_id"]
        self.assertEqual(self.agent_runtime.sessions_store.load(sid).task["state"], "waiting_answer")
        self.assertTrue(ctrl.plugin_actions_locked)
        self.agent_runtime.shell = self.orig_shell
        self.kernel.shutdown()
        self._boot()
        self.assertTrue(self.agent_runtime.switch_session(sid)["ok"])
        ctrl = self.agent_runtime.controller(sid)
        ctrl.transport, requests = self._scripted(["已按选择完成。"])
        dlg = AgentDialog(self.agent_runtime, controller=ctrl)
        self.addCleanup(dlg.deleteLater)
        self.assertFalse(requests)
        self.assertTrue(ctrl.restored_question)
        self.assertIsNone(ctrl._turn)
        self.assertEqual(dlg._dock_card_id, cid)
        self.assertTrue(dlg.restore_bar.isHidden())
        self.assertFalse(dlg._feed_cards[plugin_id].install_button.isEnabled())
        self.assertEqual(dlg._dispatch("plugin_action", plugin_id, "install")["error_code"], "busy")
        self.assertFalse(any(cmd == "builtin.shell:review_project_install" for cmd, _ in self.fake_shell.commands))
        widget = dlg._feed_cards[cid]
        self.assertTrue(widget.isEnabled())
        widget.option_widgets["mode"]["b"].click()
        widget.submit_button.click()
        self.assertFalse(dlg._feed_cards[plugin_id].install_button.isEnabled())
        self.assertEqual(ctrl.wait_idle(), "idle")
        dlg.refresh_all()
        self.assertEqual(ctrl.task.id, tid)
        self.assertEqual(ctrl.task.state, "done")
        self.assertEqual(len(requests), 1)
        self.assertIn("如何显示？ 叠加", json.dumps(requests[0]["messages"], ensure_ascii=False))
        self.assertFalse(any(m.get("role") == "tool" for m in requests[0]["messages"]))
        self.assertTrue(dlg._feed_cards[plugin_id].install_button.isEnabled())
        self.assertFalse(ctrl.answer_question(cid, {"mode": ["b"]})["ok"])
        self.assertIsNone(self.agent_runtime.sessions_store.load(sid).pending_question())
        dlg.close()


if __name__ == "__main__":
    unittest.main()
