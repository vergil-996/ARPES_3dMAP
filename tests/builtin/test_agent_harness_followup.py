# -*- coding: utf-8 -*-
"""Regression tests for precondition cards and simplified Agent Harness acceptance (A1-A9)."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import QtWidgets

from bandscope.builtin.agent import operation_history
from bandscope.builtin.agent.cards import make_card
from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.deepseek import Settings, Turn
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.task_state import DONE, PAUSED, RUNNING, TaskRecord
from bandscope.builtin.agent.tools import Rejected, Tool

from tests.builtin.test_agent_harness_repro import (
    _FakeCtx,
    _make_harness,
    _pump,
    _resp,
)
from tests.builtin.test_agent_support import probe_manifest


class Stage1APreconditionCardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_german_skip_rejects_a_later_english_export_after_language_switch(self):
        from bandscope.core import i18n

        self.addCleanup(i18n.set_language, i18n.language_preference())
        with tempfile.TemporaryDirectory() as tmp_s:
            ctrl, rt, _ws, exp, queue, _reqs = _make_harness(Path(tmp_s), level="always", export_dir=None)
            try:
                def export(name):
                    return _resp(calls=[(name, "export_1d", {
                        "page_id": "pg-r1", "kind": "data", "fmt": "csv",
                        "filename": name + ".csv", "request_id": "req-" + name,
                    })])

                queue[:] = [export("first"), export("renamed"), _resp("Skipped.")]
                ctrl.send("Export the result as a CSV file.")
                _pump(ctrl)
                self.assertTrue(ctrl._precondition_hold)
                i18n.set_language("de")
                self.assertEqual(ctrl.send("Export überspringen").get("handled"), "intent")
                i18n.set_language("en")
                _pump(ctrl)
                self.assertIsNone(ctrl._precondition_hold)
                self.assertFalse(exp.calls)
                self.assertEqual(ctrl.task.skipped_steps[0]["action"], "export")
                self.assertFalse(queue)
            finally:
                ctrl.close()
                rt.close()

    def test_invalid_dir_retries_on_same_card_and_skip_cancels_only_this_step(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            ctrl, rt, _ws, exp, queue, _reqs = _make_harness(tmp, level="always", export_dir=None)
            try:
                queue[:] = [
                    _resp(calls=[(
                        "c-exp", "export_1d", {
                            "page_id": "pg-r1", "kind": "data", "fmt": "csv",
                            "filename": "out.csv", "request_id": "req-exp-1",
                        },
                    )]),
                    _resp("已取消导出并保留结果。"),
                ]
                ctrl.send("请把结果 A 导出为 out.csv。")
                _pump(ctrl)
                cards = [c for c in ctrl.cards.values() if c.get("family") == "precondition" and c.get("status") == "open"]
                self.assertEqual(len(cards), 1)
                card_id = cards[0]["card_id"]
                self.assertNotIn(str(tmp), json.dumps(cards[0], ensure_ascii=False))
                bad = ctrl.resolve_precondition(card_id, "select", path=str(tmp / "does-not-exist"))
                self.assertFalse(bad.get("ok"))
                self.assertEqual(bad.get("error_code"), "invalid_directory")
                self.assertEqual(ctrl.cards[card_id]["status"], "open")
                self.assertTrue(ctrl.cards[card_id].get("error_message"))
                self.assertEqual(len(exp.calls), 0)
                events = []
                w = make_card(ctrl.cards[card_id], lambda *a, **kw: events.append((a, kw)))
                self.assertEqual(w.confirm_button.text(), "选择目录…")
                self.assertEqual(w.cancel_button.text(), "跳过本次导出")
                self.assertTrue(w.error.text())
                w.deleteLater()
                skip_res = ctrl.resolve_precondition(card_id, "skip")
                _pump(ctrl)
                self.assertEqual(skip_res.get("error_code"), "skipped")
                self.assertEqual(skip_res.get("reason"), "cancelled_by_user")
                self.assertEqual(len(exp.calls), 0)
                notices = [e.get("text", "") for e in ctrl.session.entries if e.get("kind") == "notice"]
                self.assertTrue(any("已取消本次导出，文件未写出，已有结果已保留" in n for n in notices), notices)
            finally:
                ctrl.close()
                rt.close()

    def test_auth_downgrade_while_waiting_for_directory_reopens_permission_card(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            chosen = tmp / "dir"
            chosen.mkdir()
            ctrl, rt, _ws, exp, queue, _reqs = _make_harness(tmp, level="always", export_dir=None)
            try:
                queue[:] = [
                    _resp(calls=[(
                        "c-exp", "export_1d", {
                            "page_id": "pg-r1", "kind": "data", "fmt": "csv",
                            "filename": "out.csv", "request_id": "req-exp-1",
                        },
                    )]),
                    _resp("已完成。"),
                ]
                ctrl.send("导出 out.csv")
                _pump(ctrl)
                dir_card = next(
                    c for c in ctrl.cards.values()
                    if c.get("family") == "precondition" and c.get("status") == "open"
                )
                rt.auth.set_level("ask")
                res = ctrl.resolve_precondition(dir_card["card_id"], "select", path=str(chosen))
                self.assertTrue(res.get("requires_ui_confirm"), res)
                self.assertEqual(len(exp.calls), 0)
                perm_cards = [
                    c for c in ctrl.cards.values()
                    if c.get("kind") == "permission" and c.get("status") == "open"
                ]
                self.assertEqual(len(perm_cards), 1)
                self.assertEqual(ctrl.state, "waiting_permission")
                ctrl.approve_permission(perm_cards[0]["card_id"])
                _pump(ctrl)
                self.assertEqual(len(exp.calls), 1)
                self.assertTrue((chosen / "out.csv").is_file())
            finally:
                ctrl.close()
                rt.close()

    def test_config_change_while_waiting_revokes_precondition_card(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            chosen = tmp / "dir"
            chosen.mkdir()
            ctrl, rt, _ws, exp, queue, _reqs = _make_harness(tmp, level="always", export_dir=None)
            try:
                queue[:] = [
                    _resp(calls=[(
                        "c-exp", "export_1d", {
                            "page_id": "pg-r1", "kind": "data", "fmt": "csv",
                            "filename": "out.csv", "request_id": "req-exp-1",
                        },
                    )]),
                ]
                ctrl.send("导出 out.csv")
                _pump(ctrl)
                card = next(c for c in ctrl.cards.values() if c.get("family") == "precondition")
                ctrl._active_config_matches_turn = lambda: False  # type: ignore[method-assign]
                res = ctrl.resolve_precondition(card["card_id"], "select", path=str(chosen))
                self.assertFalse(res.get("ok"))
                self.assertEqual(res.get("error_code"), "revoked")
                self.assertEqual(len(exp.calls), 0)
                self.assertEqual(ctrl.cards[card["card_id"]]["status"], "cancelled")
            finally:
                ctrl.close()
                rt.close()


class HarnessSimplificationAcceptanceTests(unittest.TestCase):
    """Acceptance tests covering scenarios A1-A8 of docs/plans/agent-harness-simplification.md."""

    def _authoring_env(self, tmp: Path):
        rt = AgentRuntime(_FakeCtx(tmp / "agent-data"), session_root=tmp / "sessions")
        rt.auth.set_level("always")
        provider = Provider("1" * 16, "offline", "http://localhost", "deepseek-chat", "sk-test")
        rt.config.save(provider)
        rt.config.set_active(provider.id)
        queue: List[Any] = []
        requests: List[Dict[str, Any]] = []

        def transport(_settings, body, _timeout, on_delta=None, **_kw):
            requests.append({"messages": list(body.get("messages") or []), "tools": list(body.get("tools") or [])})
            item = queue.pop(0) if queue else _resp("完成。")
            return item(body) if callable(item) else item

        ctrl = ChatController(rt, config=rt.config, transport=transport)
        ctrl.set_work_mode("authoring")
        return ctrl, rt, queue, requests

    def _seed_project(self, rt: AgentRuntime, project_id: str, entry_code: str = "def hello():\n    return 1\n"):
        manifest = probe_manifest(project_id)
        r1 = rt.projects.write_file(project_id, "plugin.json", json.dumps(manifest), "")
        self.assertTrue(r1["ok"], r1)
        r2 = rt.projects.write_file(project_id, "entry.py", entry_code, r1["project_digest"])
        self.assertTrue(r2["ok"], r2)
        return rt.projects.project_dir(project_id)

    def test_a1_reference_project_read_and_search_never_binds_write_target(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            ctrl, rt, queue, _reqs = self._authoring_env(Path(tmp_s))
            try:
                self._seed_project(rt, "ref.demo", "def reference_fn():\n    return 42\n")
                new_pid = "new.plugin"
                queue[:] = [
                    _resp(calls=[
                        ("r-full", "read_project_file", {"project_id": "ref.demo", "path": "plugin.json"}),
                        ("r-range", "read_project_file", {"project_id": "ref.demo", "path": "entry.py", "start_line": 1, "end_line": 2}),
                        ("s-ref", "search_project_files", {"project_id": "ref.demo", "query": "reference_fn"}),
                    ]),
                    _resp(calls=[(
                        "w-new", "write_project_file", {
                            "project_id": new_pid, "path": "plugin.json",
                            "content": json.dumps(probe_manifest(new_pid)), "baseline": "", "request_id": "create-new",
                        },
                    )]),
                    _resp("已参考 ref.demo 创建 new.plugin。"),
                ]
                ctrl.send("参考 ref.demo 创建新插件 new.plugin")
                _pump(ctrl)
                self.assertEqual(ctrl.state, "idle", ctrl.last_error)
                self.assertEqual(ctrl.session.project_id, new_pid)
                self.assertTrue((rt.projects.project_dir(new_pid) / "plugin.json").is_file())
                tool_results = {e["name"]: e["result"] for e in ctrl.session.entries if e.get("kind") == "tool"}
                self.assertTrue(tool_results["read_project_file"]["ok"])
                self.assertTrue(tool_results["search_project_files"]["ok"])
                self.assertTrue(tool_results["write_project_file"]["ok"])
            finally:
                ctrl.close()
                rt.close()

    def test_a2_manifest_invalid_records_not_executed_and_allows_same_turn_retry(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            ctrl, rt, queue, _reqs = self._authoring_env(Path(tmp_s))
            try:
                pid = "probe.fix_manifest"
                bad_manifest = json.dumps({"id": pid})  # missing required fields
                good_manifest = json.dumps(probe_manifest(pid))
                queue[:] = [
                    _resp(calls=[(
                        "w-bad", "write_project_file", {
                            "project_id": pid, "path": "plugin.json",
                            "content": bad_manifest, "baseline": "", "request_id": "m-bad",
                        },
                    )]),
                    _resp(calls=[(
                        "w-good", "write_project_file", {
                            "project_id": pid, "path": "plugin.json",
                            "content": good_manifest, "baseline": "", "request_id": "m-good",
                        },
                    )]),
                    _resp("已修复清单并创建工程。"),
                ]
                ctrl.send("创建插件工程")
                _pump(ctrl)
                self.assertEqual(ctrl.state, "idle", ctrl.last_error)
                self.assertEqual(ctrl.task.state, DONE)
                self.assertTrue((rt.projects.project_dir(pid) / "plugin.json").is_file())
                writes = [e for e in ctrl.session.entries if e.get("kind") == "tool" and e.get("name") == "write_project_file"]
                self.assertEqual(len(writes), 2)
                self.assertEqual(writes[0]["result"]["error_code"], "manifest_invalid")
                self.assertIs(writes[0]["result"]["executed"], False)
                self.assertTrue(writes[1]["result"]["ok"])
                op_states = [op["state"] for op in ctrl.task.operations]
                self.assertIn(operation_history.NOT_EXECUTED, op_states)
                self.assertIn(operation_history.APPLIED, op_states)
                self.assertNotIn(operation_history.UNKNOWN, op_states)
                self.assertFalse(any(p.get("status") == "unverified" for p in (ctrl.task.pending or [])))
            finally:
                ctrl.close()
                rt.close()

    def test_a4_harness_forwards_repeated_calls_to_tool_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            ctrl, rt, queue, _reqs = self._authoring_env(Path(tmp_s))
            try:
                pid = "probe.idemp"
                pdir = self._seed_project(rt, pid, "x = 1\n")
                ctrl.session.project_id = pid
                digest = hashlib.sha256((pdir / "entry.py").read_bytes()).hexdigest()
                edit_args = {
                    "project_id": pid, "path": "entry.py", "baseline": digest, "request_id": "same-req",
                    "edits": [{"old_text": "x = 1", "new_text": "x = 2"}],
                }
                queue[:] = [
                    _resp(calls=[("e1", "edit_project_file", edit_args)]),
                    # Same request_id -> tool layer replays cached receipt!
                    _resp(calls=[("e2", "edit_project_file", edit_args)]),
                    # New request_id with old baseline -> tool layer directly sees stale_baseline (NOT harness reuse)!
                    _resp(calls=[("e3", "edit_project_file", dict(edit_args, request_id="new-req"))]),
                    _resp("完成。"),
                ]
                ctrl.send("修改 entry.py")
                _pump(ctrl)
                self.assertEqual(ctrl.state, "idle", ctrl.last_error)
                edits = [e["result"] for e in ctrl.session.entries if e.get("kind") == "tool" and e.get("name") == "edit_project_file"]
                self.assertEqual(len(edits), 3)
                self.assertTrue(edits[0]["ok"])
                self.assertTrue(edits[1]["ok"])
                self.assertTrue(edits[1].get("replayed"))
                self.assertFalse(edits[2]["ok"])
                self.assertEqual(edits[2]["error_code"], "conflict")
            finally:
                ctrl.close()
                rt.close()

    def test_a5_unknown_write_history_reported_without_blocking_restore_or_retry(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            ctrl, rt, queue, reqs = self._authoring_env(Path(tmp_s))
            try:
                pid = "probe.restore_unknown"
                task = TaskRecord(
                    id="task-unk-1",
                    session_id=ctrl.session_id,
                    work_mode="authoring",
                    goal="继续创建插件",
                    state=PAUSED,
                    pending=[{
                        "kind": "intent", "id": "intent-u1", "tool": "write_project_file",
                        "project_id": pid, "path": "plugin.json", "status": "unverified",
                    }],
                    operations=[{
                        "op_id": "op-u1", "tool": "write_project_file",
                        "state": operation_history.UNKNOWN,
                        "target": {"project_id": pid, "path": "plugin.json"},
                    }],
                )
                ctrl.session.task = task.to_dict()
                ctrl._save_session()
                ctrl.close()

                restored = ChatController(rt, session_id=ctrl.session_id, config=rt.config, transport=ctrl.transport)
                queue[:] = [
                    _resp(calls=[(
                        "w-retry", "write_project_file", {
                            "project_id": pid, "path": "plugin.json",
                            "content": json.dumps(probe_manifest(pid)), "baseline": "", "request_id": "retry-after-unk",
                        },
                    )]),
                    _resp("已核对并重新写入 plugin.json。"),
                ]
                res = restored.restore_continue()
                self.assertTrue(res.get("ok"), res)
                _pump(restored)
                self.assertEqual(restored.state, "idle", restored.last_error)
                self.assertTrue((rt.projects.project_dir(pid) / "plugin.json").is_file())
                self.assertTrue(any(e.get("code") == "write_unknown_history" for e in restored.session.entries))
                prompt_text = "\n".join(str(m.get("content") or "") for m in reqs[0]["messages"])
                self.assertIn("write_project_file", prompt_text)
                self.assertIn("plugin.json", prompt_text)
                restored.close()
            finally:
                rt.close()

    def test_a7_repeated_tool_errors_do_not_abort_turn_before_user_step_limit(self):
        settings = Settings("sk-test", "http://localhost", "deepseek-chat")
        tool = Tool("echo", {"text": {"type": "string"}}, ("text",))
        turn = Turn(settings, {"echo": tool}, "go", steps=12)
        responses = [
            _resp(calls=[(f"bad-{i}", "echo", {})]) for i in range(8)
        ] + [
            _resp(calls=[("ok-1", "echo", {"text": "recovered"})]),
            _resp("8 次错误后仍然成功恢复。"),
        ]

        def transport(_s, _b, _t, _cb=None):
            return responses.pop(0)

        class _Sess:
            def __init__(self):
                self.calls = []

            def call(self, name, args):
                self.calls.append((name, dict(args)))
                return {"ok": True, "text": args.get("text")}

        sess = _Sess()
        reply_text = None
        for _ in range(12):
            reply_text = turn.receive(turn.request(transport=transport))
            if reply_text is not None:
                break
            while turn.pending:
                turn.execute_next(sess)
        self.assertEqual(reply_text, "8 次错误后仍然成功恢复。")
        self.assertEqual(sess.calls, [("echo", {"text": "recovered"})])

        # Configured steps limit still enforces a hard bound.
        turn_limited = Turn(settings, {"echo": tool}, "go", steps=2)
        with self.assertRaises(Rejected) as caught:
            for i in range(5):
                turn_limited.receive(turn_limited.request(transport=lambda *a, **kw: _resp(calls=[(f"c-{i}", "echo", {})])))
                while turn_limited.pending:
                    turn_limited.execute_next(sess)
        self.assertEqual(caught.exception.code, "step_limit")

    def test_a8_legacy_session_with_old_fields_loads_without_locks(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            ctrl, rt, queue, _reqs = self._authoring_env(tmp)
            try:
                pid = "probe.legacy_reload"
                sid = ctrl.session_id
                ctrl.session.messages = [
                    {"role": "user", "content": "旧会话"},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{
                            "id": "chk-old",
                            "type": "function",
                            "function": {"name": "check_requirements", "arguments": json.dumps({"goal": "旧任务", "ready": True})},
                        }],
                    },
                    {"role": "tool", "tool_call_id": "chk-old", "content": json.dumps({"ok": True})},
                    {"role": "assistant", "content": "旧回复"},
                ]
                ctrl.session.task = {
                    "id": "old-task-id",
                    "session_id": sid,
                    "work_mode": "authoring",
                    "goal": "旧任务",
                    "state": "done",
                    "retry_state": {
                        "unknown_write_resources": [f"project:{pid}:plugin.json"],
                        "goal_paused_gaps": ["old-task-id:1:c1"],
                    },
                    "operations": [{"op_id": "op-old", "tool": "write_project_file", "state": "applied"}],
                }
                ctrl._save_session()
                ctrl.close()

                reloaded = ChatController(rt, session_id=sid, config=rt.config, transport=ctrl.transport)
                queue[:] = [
                    _resp(calls=[(
                        "w-after", "write_project_file", {
                            "project_id": pid, "path": "plugin.json",
                            "content": json.dumps(probe_manifest(pid)), "baseline": "", "request_id": "after-legacy",
                        },
                    )]),
                    _resp("旧会话加载后可直接写入。"),
                ]
                reloaded.send("继续新建插件")
                _pump(reloaded)
                self.assertEqual(reloaded.state, "idle", reloaded.last_error)
                self.assertTrue((rt.projects.project_dir(pid) / "plugin.json").is_file())
                reloaded.close()
            finally:
                rt.close()


if __name__ == "__main__":
    unittest.main()
