"""5B 首次使用。仅模型响应和本机确认按脚本回放，工程、运行时和控件均用真实实现。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PyQt5 import QtWidgets

from bandscope.builtin.agent.cards import PLUGIN_SCOPE_LABELS, make_card
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.dialog import AgentDialog
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.projects import compute_tree_digest
from tests.support.weak_signal import ACTION_ID, PROJECT_ID, project_files
from tests.support.weak_signal_views import activate_a, make_views, verify_views


REQUEST = """给我做一个叫「弱信号断段」的 BandScope 插件，方便检查当前二维切片。横轴上每一列，只要有一个强度达到阈值，就算有信号。其余列算弱信号。把连续至少两列的弱信号段列出来，每段显示首尾横坐标和列数，另显示总段数。没有时要能看出来。阈值默认 5，我能在界面上改了再查。换图再查要用新图，没有合适的图时给明确提示，别把旧结果当成当前结果。只读原数据。

我要可继续修改的插件工程、简短使用说明和可重复的数值、界面检查。请说清实际做到了哪一步，还缺什么证据。只在隔离的制作环境内工作，允许按现有授权流程申请试用。不要正式安装、联网、发布或使用真实实验文件。

图 A 横坐标 [-4,-3,-2,-1,0,1,2,3] Å⁻¹，纵坐标 [0,1,2]，无单位。强度按行排列
2 1 4 0 2 1 5 0
1 5 2 1 1 3 2 2
0 2 1 0 6 2 1 1
图 B 的坐标相同，全部强度为 8。另有空白工作区。只检查有限值、无掩膜的二维切片。首尾不连接。"""
CHANGE = ("最短段长也让我在界面上调，默认仍是两列，允许设为一列。"
          "保留原有功能，更新说明，重新检查修改后的版本。仍然只交付可编辑工程。")


class MakerReplay:
    """按上个工具回执提供的摘要继续。脚本拿不到工作区、内核或参考答案。"""

    def __init__(self, label, files=None, *, first=False):
        self.label = label
        self.digest = ""
        self.steps = []
        self.calls = []
        self.results = []
        self.errors = []
        pid = {"project_id": PROJECT_ID}
        if first:
            self.steps.append(("inspect_plugin_contracts", {"topic": "ui"}))
        else:
            self.steps.append(("read_project_file", {**pid, "path": "plugin.json"}))
        for path, content in (files or {}).items():
            self.steps.append(("write_project_file", {**pid, "path": path, "content": content}))
        self.steps.extend([("check_project", pid), ("test_project", pid),
                           ("load_project" if first else "reload_project", pid)])

    def __call__(self, settings, body, timeout, on_delta=None):
        if self.calls:
            last = body["messages"][-1]
            if last["role"] != "tool":
                self.errors.append("未收到工具回执")
                self.steps.clear()
            else:
                receipt = json.loads(last["content"])
                self.results.append(receipt)
                self.digest = receipt.get("project_digest") or receipt.get("digest") or self.digest
                if not receipt.get("ok"):
                    self.steps.clear()
        msg = {"role": "assistant", "content": ""}
        if self.steps:
            name, args = self.steps.pop(0)
            menu = {tool["function"]["name"] for tool in body.get("tools", ())}
            if name not in menu:
                self.errors.append(f"当前菜单不提供 {name}")
            key = f"{self.label}-{len(self.calls)}"
            if name == "write_project_file":
                args = dict(args, baseline=self.digest, request_id=key)
            self.calls.append(name)
            msg["tool_calls"] = [{
                "id": key, "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }]
        elif self.results and self.results[-1].get("ok"):
            msg["content"] = "已在当前窗口试用。可打开弱信号断段，调整阈值后检查，也可继续描述修改。"
        else:
            msg["content"] = "本次修改未生效，请核对当前试用版本。工程保留，可继续修改。"
        return {"choices": [{"message": msg, "finish_reason": "tool_calls" if "tool_calls" in msg else "stop"}]}


class AuthoringChallenge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.kernel = KernelRuntime(data_root=root / "data")
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.ok and boot.healthy, boot.to_dict())
        agent = self.kernel.active_instance("builtin.agent")
        self.runtime = agent.plugin.runtime
        self.access = agent.context.get_service("kernel.action_access")
        self.runtime.config.set_unsaved(Provider("7" * 16, "离线替身", "http://localhost", "offline", ""))
        self.runtime.config.set_limits(steps=24)
        self.runtime.set_authorization_level("auto")
        self.ctrl = self.runtime.controller()
        self.assertEqual(self.ctrl.session.work_mode, "analysis")
        self.assertFalse(self.ctrl.session.project_id)
        self.views = make_views(self.kernel)
        self.session_id = self.ctrl.session_id

    def _run(self, prompt, replay, *, broken=False):
        self.ctrl.transport = replay
        projects = self.runtime.projects
        before_test = []
        run = projects.run_selftest

        def observe(pid, **kwargs):
            before_test.append(projects.card_summary(pid)["test"]["state"])
            return run(pid, **kwargs)

        with patch.object(projects, "run_selftest", observe):
            self.assertTrue(self.ctrl.send(prompt)["ok"])
            state = self.ctrl.wait_idle(timeout=100)
            while state == "waiting_permission":
                permission = next(c for c in self.ctrl.cards.values()
                                  if c.get("kind") == "permission" and c.get("status") == "open")
                self.ctrl.approve_permission(permission["card_id"])
                state = self.ctrl.wait_idle(timeout=100)
        self.assertEqual(state, "idle", (self.ctrl.last_error, replay.calls))
        self.assertFalse(replay.errors, replay.errors)
        self.assertEqual(len(replay.calls), len(replay.results))
        self.assertFalse(any(c["kind"] == "question" for c in self.ctrl.cards.values()))
        self.assertEqual(self.ctrl.session.project_id, PROJECT_ID)
        self.assertEqual(self.ctrl.session.work_mode, "authoring")
        self.assertIn(replay.calls[-1], ("load_project", "reload_project"), str(replay.results[-1])[:500])
        self.assertEqual(before_test, ["not_run" if replay.label == "first" else "stale"])
        self.assertEqual(replay.results[-1]["ok"], not broken, str(replay.results[-1])[:500])
        self.assertEqual([r["id"] for r in self.runtime.projects.list_projects()["projects"]], [PROJECT_ID])
        card = self._card()
        info = card["project"]
        self.assertEqual(info["name"], "弱信号断段")
        self.assertEqual(info["test"]["state"], "passed")
        self.assertEqual(info["test"]["content_sha256"], info["digest"])
        self.assertEqual(info["digest"], compute_tree_digest(self.runtime.projects.project_dir(PROJECT_ID)))
        self.assertTrue(info["selftest"]["numeric_passed"] and info["selftest"]["interaction_passed"])
        self.assertFalse(card.get("installed_version"))
        instance = self.kernel.active_instance(PROJECT_ID)
        self.assertTrue(instance.is_trial)
        self.assertEqual(instance.version, info["trial_version"])
        self.assertEqual(compute_tree_digest(instance.directory), info["trial_digest"])
        self.assertEqual(info["digest"] == info["trial_digest"], not broken)
        return info

    def _card(self):
        cards = [card for card in self.ctrl.cards.values() if card["kind"] == "plugin"]
        self.assertEqual(len(cards), 1)
        return cards[0]

    def _reopen(self):
        saved = self.runtime.sessions_store.load(self.session_id)
        self.assertEqual(saved.project_id, PROJECT_ID)
        self.runtime.close_session(self.session_id)
        self.assertTrue(self.runtime.switch_session(self.session_id)["ok"])
        previous = self.ctrl
        self.ctrl = self.runtime.controller(self.session_id)
        self.assertIsNot(self.ctrl, previous)
        self.assertEqual(self.ctrl.session.project_id, PROJECT_ID)

    def _verify_scope(self, scope):
        card = self._card()
        row = card["project"]["action_scopes"][ACTION_ID]
        self.assertTrue(row["active"])
        self.assertEqual(row["scope"], scope)
        self.assertEqual(self.access.describe(PROJECT_ID)[ACTION_ID]["scope"], scope)
        widget = make_card(card, lambda *args: None)
        try:
            labels = "\n".join(label.text() for label in widget.findChildren(QtWidgets.QLabel)
                               if not label.isHidden())
            self.assertIn(PLUGIN_SCOPE_LABELS[scope], labels)
            self.assertIn(card["project"]["trial_version"], labels)
        finally:
            widget.deleteLater()
        self.assertEqual(ACTION_ID in self.runtime.catalog(), scope != "manual")
        self.assertEqual(ACTION_ID in self.client.available(), scope == "external")
        direct = self.runtime.execute_tool(ACTION_ID, {"threshold": 5}, session_id=self.analysis.id)
        external = self.client.call(ACTION_ID, {"threshold": 5})
        for reply, allowed in ((direct, scope != "manual"), (external, scope == "external")):
            self.assertEqual(reply["ok"], allowed, reply)
            if allowed:
                self.assertEqual(reply["segments"], [[-2, -1, 2]])
                self.assertEqual(reply["count"], 1)
                self.assertEqual(reply["unit"], "Å⁻¹")
            else:
                self.assertNotEqual(reply.get("error_code"), "invalid_arguments", reply)

    def _choose(self, scope):
        dialog = AgentDialog(self.runtime, controller=self.ctrl)
        try:
            widget = dialog._make_session_card(self._card(), True, dialog)
            menu = widget.scope_buttons[ACTION_ID].menu()
            with patch.object(QtWidgets.QMessageBox, "exec_", return_value=QtWidgets.QMessageBox.Yes):
                next(a for a in menu.actions() if a.data() == scope).trigger()
        finally:
            dialog.close()
            dialog.deleteLater()
        info = self._card()["project"]
        self.assertEqual(info["action_scopes"][ACTION_ID]["selected"], scope)
        self.assertEqual(info["test"]["state"], "stale")

    def test_first_time_creator(self):
        first = self._run(REQUEST, MakerReplay("first", project_files(1), first=True))
        self.assertEqual(first["trial_version"], "0.1.0")
        first_usage = self.runtime.projects.read_file(PROJECT_ID, "README.md")["content"]
        self.assertIn("检查弱信号", first_usage)
        self.assertIn("不修改原数据", first_usage)
        verify_views(self, self.kernel, self.views, 1)
        self.analysis = self.runtime.create_session(work_mode="analysis", activate=True)
        self.runtime.set_session_target(self.analysis.id, "", self.views.a.page_id)
        self.runtime.confirm_mcp_pair = lambda prompt: True
        self.client = self.runtime._approve_mcp_client("离线验收")
        self.assertIsNotNone(self.client)
        self.runtime.switch_session(self.session_id)
        self._verify_scope("manual")
        self._reopen()
        self._verify_scope("manual")
        self._choose("internal")
        self._verify_scope("manual")
        self._run("请重新检查后试用。", MakerReplay("internal"))
        self._verify_scope("internal")
        changed = self._run(CHANGE, MakerReplay("change", project_files(2)))
        self.assertEqual(changed["trial_version"], "0.2.0")
        self.assertNotEqual(first["digest"], changed["digest"])
        self._verify_scope("internal")
        verify_views(self, self.kernel, self.views, 2)
        readme = self.runtime.projects.read_file(PROJECT_ID, "README.md")["content"]
        self.assertNotEqual(readme, first_usage)
        self.assertIn("最短", readme)
        self._choose("external")
        self._verify_scope("internal")
        approved = self._run("请检查并更新试用版。", MakerReplay("external"))
        self._verify_scope("external")
        self._reopen()
        self._verify_scope("external")
        failed = self._run("试试下一版，失败时保留现有版本。",
                           MakerReplay("fault", project_files(2, broken=True)), broken=True)
        self.assertEqual(failed["version"], "0.3.0")
        self.assertEqual(failed["trial_digest"], approved["digest"])
        self._verify_scope("external")
        verify_views(self, self.kernel, self.views, 2)
        self._choose("manual")
        self._verify_scope("manual")
        self._run("把测试修改撤回，保留已选范围。", MakerReplay("repair", project_files(2)))
        self._verify_scope("manual")
        self.client.revoke()
        self.assertFalse(self.client.available())
        self.assertFalse(self.client.call(ACTION_ID, {"threshold": 5})["ok"])
        activate_a(self.kernel, self.views)
        self.assertTrue(self.runtime.projects.end_project(PROJECT_ID)["ok"])
        self.assertIsNone(self.kernel.active_instance(PROJECT_ID))
        self.assertTrue(self.runtime.projects.exists(PROJECT_ID))
