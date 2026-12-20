# -*- coding: utf-8 -*-
"""Tests for Stage 2-5 universal agent interaction, requirement check, recovery, and attention."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PyQt5 import QtCore, QtGui, QtWidgets

from bandscope.builtin.agent import (
    mcp as mcp_module,
    pet,
    requirements,
    sessions as sessions_module,
    task_state,
    tools as tools_module,
)
from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.recovery import Recovery
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.task_state import (
    ATTENTION_ERROR,
    ATTENTION_IDLE,
    ATTENTION_PAUSED,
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
    bump_scope_version,
    classify_attention,
    pick_primary_attention,
    set_phase,
    transition,
)
from bandscope.builtin.agent.tools import Rejected, failure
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


def _valid_check(task_id="", scope_version=1, *, ready=True, choices=None, deliverables=None):
    return {
        "task_id": task_id,
        "scope_version": scope_version,
        "goal": "完成用户请求的验证操作",
        "target": "当前绑定对象",
        "constraints": ["保留原始输入"],
        "deliverables": deliverables if deliverables is not None else [
            {"id": "d1", "text": "生成验证结果", "kind": "result"}
        ],
        "completion_basis": "工具回执确认成功且产物核对一致",
        "key_choices": choices if choices is not None else [],
        "ready": ready,
    }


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


class TestRequirementsAndCatalogBoundary(unittest.TestCase):
    def test_internal_check_not_in_public_tools_or_mcp(self):
        self.assertNotIn(requirements.INTERNAL_CHECK_TOOL_NAME, tools_module.TOOLS)
        public_analysis = tools_module.toolset("analysis")
        public_authoring = tools_module.toolset("authoring")
        self.assertNotIn(requirements.INTERNAL_CHECK_TOOL_NAME, public_analysis)
        self.assertNotIn(requirements.INTERNAL_CHECK_TOOL_NAME, public_authoring)
        chat_analysis = tools_module.chat_toolset("analysis")
        self.assertIn(requirements.INTERNAL_CHECK_TOOL_NAME, chat_analysis)
        # chat_only and tool_calling=False must not expose check_requirements.
        self.assertNotIn(requirements.INTERNAL_CHECK_TOOL_NAME, tools_module.chat_toolset("analysis", chat_only=True))
        self.assertNotIn(requirements.INTERNAL_CHECK_TOOL_NAME, tools_module.chat_toolset("analysis", tool_calling=False))

    def test_mcp_rejects_internal_check_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            ar = _make_runtime(Path(tmp))
            try:
                session = mcp_module.McpSession(ar, client="test")
                self.assertNotIn(requirements.INTERNAL_CHECK_TOOL_NAME, session.available())
                res = session.call(requirements.INTERNAL_CHECK_TOOL_NAME, _valid_check())
                self.assertFalse(res["ok"])
                self.assertEqual(res["error_code"], "not_authorized")
                self.assertFalse(res.get("executed", True))
            finally:
                ar.close()

    def test_internal_check_is_non_replayable_in_session_history(self):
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
                            "name": requirements.INTERNAL_CHECK_TOOL_NAME,
                            "arguments": json.dumps(_valid_check()),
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
        self.assertNotIn(requirements.INTERNAL_CHECK_TOOL_NAME, tool_names)
        self.assertIn("get_workspace", tool_names)

    def test_evaluate_batch_explore_and_missing_check(self):
        task = TaskRecord(id="t1", session_id="s1")
        # Read-only exploration is allowed before any check.
        dec_read = requirements.evaluate_batch(task, [("c1", "get_workspace", {})])
        self.assertTrue(dec_read.allowed)
        self.assertEqual(dec_read.outcome, "allow_explore")

        # Impact tool without check is blocked for the model to supply check_requirements.
        dec_write = requirements.evaluate_batch(task, [("w1", "write_project_file", {"path": "a.py"})])
        self.assertFalse(dec_write.allowed)
        self.assertEqual(dec_write.outcome, "need_check")
        self.assertEqual(dec_write.blocked_call_ids, {"w1"})
        receipt = requirements.build_blocked_receipt(dec_write, "write_project_file")
        self.assertEqual(receipt["error_code"], "requirements_check_required")
        self.assertFalse(receipt["executed"])

    def test_evaluate_batch_mixed_ask_user_both_orders(self):
        task = TaskRecord(id="t1", session_id="s1")
        ask = ("q1", "ask_user", {"questions": [{"id": "k1"}]})
        act = ("w1", "commit_result", {})
        meas = ("m1", "measure", {})
        for batch in ([ask, act, meas], [act, meas, ask], [meas, ask, act]):
            dec = requirements.evaluate_batch(task, batch)
            self.assertEqual(dec.outcome, "wait_user")
            self.assertEqual(dec.blocked_call_ids, {"w1", "m1"})

    def test_validate_check_rejects_bad_scope_and_ungrounded_assumption(self):
        task = TaskRecord(id="t1", session_id="s1", scope_version=2)
        ok, _rec, err = requirements.validate_check_payload(task, _valid_check("t1", scope_version=1))
        self.assertFalse(ok)
        self.assertEqual(err["reason"], "scope_version_mismatch")

        ok, _rec, err = requirements.validate_check_payload(task, _valid_check("wrong-task", scope_version=2))
        self.assertFalse(ok)
        self.assertEqual(err["reason"], "task_id_mismatch")

        bad_choice = [{
            "id": "axis",
            "question": "保留哪条轴？",
            "status": "resolved",
            "source": "assumption",
            "basis": "默认选能量轴",
            "affects_execution": True,
        }]
        ok, _rec, err = requirements.validate_check_payload(
            task, _valid_check("t1", scope_version=2, choices=bad_choice)
        )
        self.assertFalse(ok)
        self.assertEqual(err["reason"], "ungrounded_assumption")

    def test_scope_version_bump_invalidates_old_check(self):
        task = TaskRecord(id="t1", session_id="s1")
        ok, rec, _ = requirements.validate_check_payload(task, _valid_check("t1", scope_version=1))
        self.assertTrue(ok)
        requirements.apply_check_record(task, rec)
        self.assertTrue(
            requirements.evaluate_batch(task, [("w1", "manage_view", {})]).allowed
        )
        # User changes mind / answers a question -> scope version increments -> re-check required.
        bump_scope_version(task)
        dec = requirements.evaluate_batch(task, [("w2", "manage_view", {})])
        self.assertEqual(dec.outcome, "need_check")
        self.assertEqual(dec.blocked_call_ids, {"w2"})

    def test_same_batch_check_and_execute_succeeds_and_separates_assumptions(self):
        task = TaskRecord(id="t1", session_id="s1")
        choices = [
            {
                "id": "fmt",
                "question": "默认浮点格式",
                "status": "resolved",
                "source": "assumption",
                "basis": "不影响结论的展示格式",
                "affects_execution": False,
            },
        ]
        batch = [
            ("chk1", requirements.INTERNAL_CHECK_TOOL_NAME, _valid_check("t1", 1, choices=choices)),
            ("w1", "manage_view", {"action": "focus"}),
        ]
        dec = requirements.evaluate_batch(task, batch)
        self.assertEqual(dec.outcome, "allow_execute")
        self.assertFalse(dec.blocked_call_ids)
        requirements.apply_check_record(task, dec.checked_record)
        self.assertEqual(len(task.assumptions), 1)
        self.assertEqual(task.decisions, [])


class TestTaskStateRecoveryAndAttention(unittest.TestCase):
    def test_legacy_task_record_loads_with_safe_defaults(self):
        legacy = {
            "id": "old-task",
            "state": "running",
            "goal": "旧任务",
            "decisions": ["d1"],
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

    def test_recovery_classifies_not_authorized_and_write_unknown(self):
        # User declined inside not_authorized -> stops as declined.
        rec = Recovery()
        rec.after("manage_view", {}, failure("not_authorized", reason="user_declined", executed=False))
        self.assertEqual(rec.stop, "declined")

        # Recoverable target mismatch confirmed non-executed -> allows bounded self-correction.
        rec2 = Recovery()
        rec2.after("manage_view", {"source_id": "s1"}, failure(
            "not_authorized", reason="target_mismatch", executed=False,
        ))
        self.assertEqual(rec2.stop, "")
        self.assertEqual(rec2.rounds, 1)

        # Missing permission -> stops as not_authorized (NOT declined).
        rec3 = Recovery()
        rec3.after("export_1d", {}, failure("not_authorized", reason="policy_denied", executed=False))
        self.assertEqual(rec3.stop, "not_authorized")

        # Write unknown -> stops immediately to prevent duplicate writes.
        rec4 = Recovery()
        rec4.after("write_project_file", {}, failure("write_unknown", executed=True))
        self.assertEqual(rec4.stop, "write_unknown")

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


class TestControllerIntegrationStages2To5(unittest.TestCase):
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

    def test_controller_continues_and_pauses_after_three_no_progress_rounds(self):
        replies = [
            _fake_response("先说下一步，还没执行"),
            _fake_response("再说一次，还是没执行"),
            _fake_response("第三次，还是没执行"),
            _fake_response("第四次，应该已暂停"),
        ]
        idx = {"n": 0}

        def fake_transport(_settings, _body, _timeout, _on_delta, **_kw):
            i = idx["n"]
            idx["n"] += 1
            return replies[min(i, len(replies) - 1)]

        session = self.ar.active_session()
        ctrl = ChatController(self.ar, session.id, transport=fake_transport)
        res = ctrl.send("帮我完成交付项 d1")
        self.assertTrue(res["ok"])
        ctrl.task.deliverables = [{"id": "d1", "text": "必须完成的结果"}]
        ctrl.session.task = ctrl.task.to_dict()
        self._run_to_idle(ctrl, max_ticks=60)
        self.assertEqual(ctrl.state, "paused")
        self.assertEqual(ctrl.task.stop_code, "no_progress")
        self.assertEqual(ctrl.task.no_progress, 3)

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
