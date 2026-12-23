# -*- coding: utf-8 -*-
"""Tests for Agent catalog boundaries, legacy session compatibility, task state, and attention."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from PyQt5 import QtWidgets

from bandscope.builtin.agent import (
    mcp as mcp_module,
    pet,
    sessions as sessions_module,
    tools as tools_module,
)
from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.task_state import (
    ATTENTION_ERROR,
    ATTENTION_RECOVERING,
    ATTENTION_WAITING_ANSWER,
    ATTENTION_WAITING_CONFIRM,
    ATTENTION_WORKING,
    BLOCKED,
    DONE,
    PHASE_NONE,
    PHASE_RECOVERING,
    RUNNING,
    STOPPED,
    TaskRecord,
    classify_attention,
    pick_primary_attention,
    set_phase,
)
from bandscope.builtin.agent.tools import Rejected
from scripts.diagnostics import agent_session_report


class _FakeCtx:
    def __init__(self, data_dir: Path) -> None:
        self.plugin_id = "builtin.agent"
        self.data_dir = data_dir

    def settings_store(self):
        return None

    def contributions(self, _ext_id: str):
        return ()

    def publish(self, *_args, **_kwargs):
        return None


def _make_runtime(tmp: Path) -> AgentRuntime:
    return AgentRuntime(_FakeCtx(tmp / "agent-data"), session_root=tmp / "sessions")


def _fake_response(content="", calls=None, finish_reason=None):
    msg = {"role": "assistant", "content": content}
    if calls:
        msg["tool_calls"] = [
            {
                "id": cid,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }
            for cid, name, args in calls
        ]
    reason = finish_reason or ("tool_calls" if calls else "stop")
    return {
        "choices": [{"message": msg, "finish_reason": reason}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


class TestCatalogAndLegacyHistoryBoundary(unittest.TestCase):
    def test_check_requirements_removed_from_tools_chat_and_mcp(self):
        self.assertNotIn("check_requirements", tools_module.TOOLS)
        self.assertNotIn("check_requirements", tools_module.toolset("analysis"))
        self.assertNotIn("check_requirements", tools_module.toolset("authoring"))
        self.assertNotIn("check_requirements", tools_module.chat_toolset("analysis"))
        self.assertNotIn("check_requirements", tools_module.chat_toolset("authoring"))
        self.assertNotIn("check_requirements", tools_module.chat_toolset("analysis", chat_only=True))
        self.assertNotIn("check_requirements", tools_module.chat_toolset("analysis", tool_calling=False))
        with tempfile.TemporaryDirectory() as tmp:
            ar = _make_runtime(Path(tmp))
            try:
                session = mcp_module.McpSession(ar, client="test")
                self.assertNotIn("check_requirements", session.available())
                res = session.call("check_requirements", {"goal": "x"})
                self.assertFalse(res["ok"])
            finally:
                ar.close()

    def test_legacy_check_requirements_is_non_replayable_in_session_history(self):
        history = [
            {"role": "user", "content": "开始"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "chk-1",
                        "type": "function",
                        "function": {
                            "name": "check_requirements",
                            "arguments": json.dumps({"goal": "旧历史记录", "ready": True}),
                        },
                    },
                    {
                        "id": "ws-1",
                        "type": "function",
                        "function": {"name": "get_workspace", "arguments": "{}"},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "chk-1", "content": json.dumps({"ok": True})},
            {"role": "tool", "tool_call_id": "ws-1", "content": json.dumps({"ok": True})},
        ]
        cleaned = sessions_module.clean_history(history)
        tool_names = [
            call["function"]["name"]
            for msg in cleaned
            for call in (msg.get("tool_calls") or [])
        ]
        self.assertNotIn("check_requirements", tool_names)
        self.assertIn("get_workspace", tool_names)


class TestTaskStateAndAttention(unittest.TestCase):
    def test_legacy_task_record_loads_with_safe_defaults(self):
        legacy = {
            "id": "old-task",
            "state": "running",
            "goal": "旧任务",
            "decisions": ["d1"],
            "retry_state": {
                "unknown_write_resources": ["project:demo:entry.py"],
                "goal_paused_gaps": ["t1:1:c1"],
            },
        }
        rec = TaskRecord.from_dict(legacy)
        self.assertEqual(rec.scope_version, 1)
        self.assertEqual(rec.assumptions, [])
        self.assertEqual(rec.open_questions, [])
        self.assertEqual(rec.deliverables, [])
        self.assertEqual(rec.phase, PHASE_NONE)
        self.assertEqual(rec.stop_code, "")
        self.assertEqual(rec.next_action, "")
        self.assertEqual(rec.decisions, ["d1"])

    def test_attention_priority_and_tie_breaking(self):
        err = classify_attention("error", session_id="s-err", pending_since=100.0)
        perm_old = classify_attention("waiting_permission", session_id="s-perm-old", pending_since=10.0)
        perm_new = classify_attention("waiting_permission", session_id="s-perm-new", pending_since=20.0)
        q = classify_attention("waiting_question", session_id="s-q", pending_since=5.0)
        recov = classify_attention("running", phase=PHASE_RECOVERING, session_id="s-rec", pending_since=1.0)
        work = classify_attention("running", session_id="s-work", pending_since=1.0)
        unread = classify_attention("idle", unread=True, session_id="s-unread")

        self.assertEqual(err["kind"], ATTENTION_ERROR)
        self.assertEqual(err["pet_state"], "error")
        self.assertEqual(q["kind"], ATTENTION_WAITING_ANSWER)
        self.assertEqual(q["label"], "Agent 等待回答")
        self.assertEqual(perm_old["kind"], ATTENTION_WAITING_CONFIRM)
        self.assertEqual(perm_old["label"], "Agent 等待确认")
        self.assertEqual(recov["kind"], ATTENTION_RECOVERING)
        self.assertEqual(recov["pet_state"], "recovering")
        self.assertEqual(recov["label"], "Agent 正在恢复")

        self.assertEqual(
            pick_primary_attention([unread, work, recov, q, perm_new, perm_old, err])["session_id"],
            "s-err",
        )
        self.assertEqual(
            pick_primary_attention([unread, work, recov, q, perm_new, perm_old])["session_id"],
            "s-perm-old",
        )
        self.assertEqual(
            pick_primary_attention([unread, work, recov, q])["session_id"],
            "s-q",
        )
        self.assertEqual(
            pick_primary_attention([unread, work, recov])["session_id"],
            "s-rec",
        )
        self.assertEqual(
            pick_primary_attention([unread, work])["session_id"],
            "s-work",
        )

    def test_pet_palettes_distinguish_recovering_waiting_working_error_both_themes(self):
        for theme_name in ("dark", "light"):
            pal = pet._PALETTES[theme_name]
            colors = {
                pal[pet.WORKING],
                pal[pet.RECOVERING],
                pal[pet.WAITING],
                pal[pet.ERROR],
                pal[pet.IDLE],
            }
            self.assertEqual(len(colors), 5, f"{theme_name} palette colors must all differ")
        self.assertIn(pet.RECOVERING, pet._STATES)
        self.assertEqual(pet._SHORT_LABELS[pet.RECOVERING], "正在恢复")

    def test_agent_session_report_distinguishes_missing_from_zero(self):
        record = {
            "id": "abc",
            "title": "诊断测试",
            "entries": [],
            "turns": [{
                "index": 1,
                "model": "m",
                "endpoint_host": "local",
                "effort": "max",
                "requests": [],
                "tokens": None,
                "tool_calls": 0,
                "tool_failures": None,
                "images_approved": None,
                "compactions": [],
                "recovery_rounds": None,
                "stop_code": "",
            }],
        }
        rendered = agent_session_report.render(agent_session_report.summarize(record))
        self.assertIn("tokens 未知", rendered)
        self.assertIn("工具 0（失败 未知）", rendered)
        self.assertIn("恢复 未知", rendered)
        self.assertNotIn("None", rendered)


class TestControllerIntegration(unittest.TestCase):
    def setUp(self):
        from bandscope.builtin.agent.credentials import Provider

        self._tmp = tempfile.TemporaryDirectory()
        self.ar = _make_runtime(Path(self._tmp.name))
        provider = Provider("1" * 16, "offline", "http://localhost", "deepseek-chat", "sk-test")
        self.ar.config.save(provider)
        self.ar.config.set_active(provider.id)

    def tearDown(self):
        try:
            self.ar.close()
        finally:
            self._tmp.cleanup()

    def _run_to_idle(self, ctrl, max_ticks=40):
        for _ in range(max_ticks):
            ctrl.tick()
            if ctrl.state in ("idle", "error", "paused"):
                return
            if ctrl._worker is not None:
                ctrl._worker.join(timeout=2.0)

    def test_controller_not_authorized_is_error_not_user_cancel(self):
        session = self.ar.active_session()
        ctrl = self.ar.controller(session.id)
        ctrl._begin_turn("测试", self.ar.config.settings())
        ctrl._handle_error(Rejected("not_authorized", reason="policy_denied", message="缺少导出权限"))
        self.assertEqual(ctrl.state, "error")
        self.assertEqual(ctrl.task.state, BLOCKED)
        self.assertEqual(ctrl.task.stop_code, "not_authorized")
        notices = [e["text"] for e in ctrl.session.entries if e.get("kind") == "notice"]
        self.assertTrue(any("权限或目标校验未通过" in n and "下一步" in n for n in notices))

    def test_controller_user_cancelled_is_stopped_not_error(self):
        session = self.ar.active_session()
        ctrl = self.ar.controller(session.id)
        ctrl._begin_turn("测试", self.ar.config.settings())
        ctrl._cancelled = True
        ctrl._handle_error(Rejected("cancelled"))
        self.assertEqual(ctrl.state, "idle")
        self.assertEqual(ctrl.task.state, STOPPED)

    def test_controller_normal_reply_completes_without_forced_continuation(self):
        calls = {"n": 0}

        def fake_transport(_settings, _body, _timeout, _on_delta, **_kw):
            calls["n"] += 1
            return _fake_response("已完成并说明结论。")

        session = self.ar.active_session()
        ctrl = ChatController(self.ar, session.id, transport=fake_transport)
        res = ctrl.send("帮我完成交付项 d1")
        self.assertTrue(res["ok"])
        ctrl.task.deliverables = [{"id": "d1", "text": "必须完成的结果"}]
        ctrl.session.task = ctrl.task.to_dict()
        self._run_to_idle(ctrl, max_ticks=40)
        self.assertEqual(ctrl.state, "idle")
        self.assertEqual(ctrl.task.state, DONE)
        self.assertEqual(ctrl.task.stop_code, "")
        self.assertEqual(calls["n"], 1)

    def test_buoy_click_focuses_highest_priority_and_clears_search(self):
        from bandscope.builtin.agent.dialog import AgentDialog

        _app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])
        s_err = self.ar.create_session("错误会话", work_mode="analysis", activate=False, persist=True)
        s_q = self.ar.create_session("提问会话", work_mode="analysis", activate=False, persist=True)
        s_ok = self.ar.create_session("正常会话", work_mode="analysis", activate=True, persist=True)

        c_err = self.ar.controller(s_err.id)
        c_q = self.ar.controller(s_q.id)
        c_err.state = "error"
        c_err._pending_since = 100.0
        c_q.state = "waiting_question"
        c_q._pending_since = 10.0

        # Error beats waiting_question regardless of wait time.
        state, text = self.ar._aggregate_pet_state()
        self.assertEqual(state, "error")
        self.assertEqual(text, "Agent 需要检查")
        self.assertEqual(self.ar.primary_attention()["session_id"], s_err.id)

        panel = AgentDialog(self.ar)
        try:
            self.ar._panel = panel
            panel.search.setText("正常")
            self.ar.open_panel(animate=False, focus_attention=True)
            self.assertEqual(panel.controller.session_id, s_err.id)
            self.assertEqual(panel.search.text(), "")

            # Resolve error -> next click targets waiting_question.
            c_err.state = "idle"
            state2, text2 = self.ar._aggregate_pet_state()
            self.assertEqual(state2, "waiting")
            self.assertEqual(text2, "Agent 等待回答")
            self.ar.open_panel(animate=False, focus_attention=True)
            self.assertEqual(panel.controller.session_id, s_q.id)

            # Recovering state displays orange recovering lamp.
            c_q.state = "running"
            c_q.task = TaskRecord(id="tr", session_id=s_q.id, state=RUNNING)
            set_phase(c_q.task, PHASE_RECOVERING)
            state3, text3 = self.ar._aggregate_pet_state()
            self.assertEqual(state3, "recovering")
            self.assertEqual(text3, "Agent 正在恢复")
        finally:
            panel.close()


if __name__ == "__main__":
    unittest.main()
