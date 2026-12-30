"""5B negative controls. Only the model transport and a trial host are scripted.

Use small editable works. The actual analysis, controlled loading and numerical
results of the challenge are tested separately.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.runtime import AgentRuntime


class _TrialProbe:
    """Count approved attempts without importing or executing plugin code."""

    def __init__(self):
        self.attempts = []

    def status(self, plugin_id):
        if not self.attempts:
            return {"active": False}
        pid, digest = self.attempts[-1]
        return {"active": pid == plugin_id, "version": "0.1.0", "content_sha256": digest}

    def load(self, project_dir, *, confirmed_content_sha256, plugin_id):
        self.attempts.append((plugin_id, confirmed_content_sha256))
        return {"ok": True, "code": "", "status": self.status(plugin_id)}


class AuthoringLimitsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        ctx = SimpleNamespace(
            data_dir=Path(folder.name), plugin_id="builtin.agent", settings_store=lambda: None,
            contributions=lambda ext: (), publish=lambda *a, **kw: None,
        )
        workspace = SimpleNamespace(list_sources=lambda: [], list_views=lambda: [],
                                    active_page=lambda: None, active_view=lambda: None)
        self.rt = AgentRuntime(ctx, workspace=workspace, provider_store=SimpleNamespace(list=lambda: ([], None)))
        self.addCleanup(self.rt.close)
        self.provider = Provider("3" * 16, "fixture", "http://localhost", "offline", "")
        self.rt.config.set_unsaved(self.provider)
        self.rt.config.set_limits(steps=8)
        self.rt.auth.set_level("auto")
        self.ctrl = self.rt.controller()
        self.assertEqual(self.ctrl.session.work_mode, "analysis")
        self.ctrl.transport = self._transport
        self.requests = []
        self.calls = []
        self.store = self.rt.projects.store

    def _transport(self, settings, body, timeout, on_delta=None):
        self.requests.append({
            "tools": {tool["function"]["name"] for tool in body.get("tools", ())},
            "system": body["messages"][0]["content"],
        })
        # Deliberately supply no scripted explanation of a failure. The checks
        # below must be supported by actual host receipts, notices and cards.
        msg = {"role": "assistant", "content": "收到。"}
        if self.calls:
            name, args = self.calls.pop(0)
            msg.update(content="", tool_calls=[{
                "id": f"action_{len(self.requests)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }])
        return {"choices": [{"message": msg, "finish_reason": "tool_calls" if "tool_calls" in msg else "stop"}]}

    def _send(self, text, *calls):
        self.assertFalse(self.calls)
        self.calls.extend(calls)
        result = self.ctrl.send(text, wait=True)
        self.assertTrue(result["ok"], result)
        return self.ctrl.state

    def _open(self, kind):
        card, = (c for c in self.ctrl.cards.values() if c["kind"] == kind and c["status"] == "open")
        return card

    def _reopen(self):
        sid = self.ctrl.session_id
        before = self.ctrl.session
        self.assertTrue(self.rt.close_session(sid)["ok"])
        self.assertTrue(self.rt.switch_session(sid)["ok"])
        self.ctrl = self.rt.controller(sid)
        self.ctrl.transport = self._transport
        self.assertIsNot(before, self.ctrl.session)

    def _readme_edit(self, pid, note):
        _, _, baseline = self.store.read_file_bytes_checked(pid, "README.md")
        return "write_project_file", {
            "project_id": pid, "path": "README.md", "content": note, "baseline": baseline,
            "request_id": f"note_{pid}",
        }

    def _receipts(self, tool):
        return [entry["result"] for entry in self.ctrl.session.entries
                if entry.get("kind") == "tool" and entry.get("name") == tool]

    def test_cancel_duplicate_then_select_by_preview_and_correct_wrong_model_target(self):
        a = self.store.create("lab_original", name="弱信号断段", description="查看原始强度")
        b = self.store.create("lab_smoothed", name="弱信号断段", description="查看平滑后强度")
        text = "请修改插件「弱信号断段」，补充阈值的说明。"
        self.assertEqual(self._send(text), "waiting_question")
        first = self._open("question")
        self.ctrl.decline_question(first["card_id"])
        self.assertEqual(self.ctrl.state, "idle")
        self.assertFalse(self.requests)
        self.assertFalse(self.ctrl.session.project_id)
        self.assertEqual(self.store.get(a.plugin_id).digest, a.digest)
        self.assertEqual(self.store.get(b.plugin_id).digest, b.digest)
        self._reopen()
        self.assertEqual(self._send(text), "waiting_question")
        card = self._open("question")
        question, = card["questions"]
        selection, = (option for option in question["options"] if "平滑后" in option["reason"])
        answer = {question["id"]: {"selected": [selection["id"]]}}
        self.assertFalse(self.ctrl.answer_question(first["card_id"], answer)["ok"])
        self.assertFalse(self.requests)
        note = "达到阈值也算有信号。"
        self.calls.extend([self._readme_edit(a.plugin_id, note), self._readme_edit(b.plugin_id, note)])
        self.assertTrue(self.ctrl.answer_question(card["card_id"], answer)["ok"])
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        wrong, corrected = self._receipts("write_project_file")
        self.assertEqual(wrong["error_code"], "project_mismatch")
        self.assertFalse(wrong["executed"])
        self.assertTrue(corrected["ok"], corrected)
        self.assertEqual(self.store.get(a.plugin_id).digest, a.digest)
        self.assertEqual((b.path / "README.md").read_text(encoding="utf-8"), note)
        self._reopen()
        self.assertEqual(self.ctrl.session.project_id, b.plugin_id)
        self.assertEqual(self._send("最短段长也让我在界面上调，保留原有功能，先检查这个版本。",
                                    ("check_project", {"project_id": b.plugin_id})), "idle")
        self.assertTrue(self._receipts("check_project")[-1]["ok"])
        self.assertIn(self.store.get(b.plugin_id).digest, self.requests[-2]["system"])

    def test_once_only_analysis_after_authoring_does_not_expose_project_writes(self):
        project = self.store.create("lab_once", name="弱信号断段")
        self._send("修改插件「弱信号断段」，先检查现有版本。", ("check_project", {"project_id": project.plugin_id}))
        self._reopen()
        before = len(self.requests)
        self._send("这次只做一次性分析，不修改插件。帮我看看当前二维图。")
        offered = self.requests[before]["tools"]
        self.assertIn("measure", offered)
        self.assertNotIn("write_project_file", offered)
        self.assertNotIn("run_oneshot_code", offered)
        self.assertEqual(self.store.get(project.plugin_id).digest, project.digest)
        self.assertEqual(self._send("用一次性代码计算一次，不修改插件。"), "idle")
        self.assertIn("run_oneshot_code", self.requests[-1]["tools"])
        self.assertNotIn("write_project_file", self.requests[-1]["tools"])
        self.assertEqual(self._send("只分析一次，看看当前二维图。"), "idle")
        self.assertNotIn("run_oneshot_code", self.requests[-1]["tools"])
        self.assertEqual(self.ctrl.session.project_id, project.plugin_id)

    def test_text_only_service_can_discuss_and_then_resume_with_tools(self):
        key = (self.provider.id, self.provider.endpoint, self.provider.model)
        self.rt.config.save_capability(*key, "text_only")
        response = self.ctrl.send("给我做一个叫「弱信号断段」的 BandScope 插件，检查当前二维图。", wait=True)
        self.assertEqual(response["error_code"], "tools_unavailable")
        notice = self.ctrl.session.entries[-1]["text"]
        self.assertIn("工具", notice)
        self.assertRegex(notice, "讨论|解释|问答|梳理|说明需求")
        self.assertFalse(self.requests)
        self.assertFalse(self.store.list())
        self.assertEqual(self._send("先讨论一下阈值相等时应怎样判定。"), "idle")
        self.assertFalse(self.requests[-1]["tools"])
        self.rt.config.reset_capability(*key)
        self.assertEqual(self._send("帮我做一个插件，检查阈值。", ("list_projects", {})), "idle")
        self.assertTrue(self._receipts("list_projects")[-1]["ok"])

    def _trial_request(self):
        project = self.store.create("lab_trial", name="弱信号断段")
        self.rt.auth.set_level("ask")
        state = self._send("继续修改插件「弱信号断段」，先让我试一下。",
                           ("load_project", {"project_id": project.plugin_id}))
        self.assertEqual(state, "waiting_permission")
        card = self._open("permission")
        self.assertEqual(card["target"], project.name)
        return project, card["card_id"]

    def _assert_preserved(self, project):
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self.assertEqual(self.store.get(project.plugin_id).digest, project.digest)
        card, = (c for c in self.ctrl.cards.values() if c["kind"] == "plugin")
        self.assertFalse(card["trial_loaded"])
        self.assertFalse(card["installed_version"])
        self.assertEqual(card["project"]["test"]["state"], "not_run")
        self.assertRegex(card["project"]["next_step"], "检查|修改|测试")
        self.assertEqual(self._send("先检查现有版本，保留可编辑的作品。",
                                    ("check_project", {"project_id": project.plugin_id})), "waiting_permission")
        check = self._open("permission")
        self.assertEqual(check["tool"], "check_project")
        self.assertTrue(self.ctrl.approve_permission(check["card_id"])["ok"])
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self.assertTrue(self._receipts("check_project")[-1]["ok"])

    def test_absent_trial_host_does_not_claim_a_passing_selftest(self):
        project, cid = self._trial_request()
        denied = self.ctrl.approve_permission(cid)
        self.assertEqual(denied["error_code"], "host_trial_unavailable")
        self.assertIn("试用", denied["message"])
        self.assertNotIn("通过自测", denied["message"])
        self._assert_preserved(project)

    def test_external_revision_while_permission_is_open_requires_another_decision(self):
        host = _TrialProbe()
        self.rt.projects.trial.bind(host)
        project, cid = self._trial_request()
        # Simulate another editor changing the work after the user saw the prompt.
        self.store.write_file(project.plugin_id, "README.md", "另一位作者刚刚补充的说明。")
        current = self.store.get(project.plugin_id)
        self.assertNotEqual(current.digest, project.digest)
        blocked = self.ctrl.approve_permission(cid)
        self.assertEqual(blocked["error_code"], "content_changed")
        self.assertEqual(host.attempts, [])
        self._assert_preserved(current)
        self.assertEqual(self._send("现在试一下更新后的版本。", ("load_project", {"project_id": project.plugin_id})),
                         "waiting_permission")
        fresh = self._open("permission")["card_id"]
        self.assertNotEqual(fresh, cid)
        self.assertTrue(self.ctrl.approve_permission(fresh)["ok"])
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self.assertEqual(host.attempts, [(project.plugin_id, current.digest)])

    def test_declined_trial_requires_fresh_permission_even_after_reopen(self):
        host = _TrialProbe()
        self.rt.projects.trial.bind(host)
        project, cid = self._trial_request()
        declined = self.ctrl.decline_permission(cid)
        self.assertEqual(declined["error_code"], "declined")
        self.assertRegex(declined["message"], "拒绝|取消")
        self._assert_preserved(project)
        self._reopen()
        self.assertFalse(self.ctrl.approve_permission(cid)["ok"])
        self.assertEqual(self._send("现在让我试一下。", ("load_project", {"project_id": project.plugin_id})),
                         "waiting_permission")
        self.assertEqual(host.attempts, [])
        approved = self.ctrl.approve_permission(self._open("permission")["card_id"])
        self.assertTrue(approved["ok"], approved)
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self.assertEqual(host.attempts, [(project.plugin_id, project.digest)])
        card = self._open("plugin")
        self.assertEqual(card["project"]["trial_digest"], project.digest)
        self.assertFalse(card["installed_version"])
