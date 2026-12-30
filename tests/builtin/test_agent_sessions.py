# -*- coding: utf-8 -*-
"""迁移到 builtin.agent 的纯行为：会话、任务状态、意图、授权范围、运行记录、作业与技能。"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

from bandscope.builtin.agent import grants, jobs, runs, skills, task_state
from bandscope.builtin.agent import export as agent_export
from bandscope.builtin.agent.intent import (
    BLANK_VIEW_MESSAGE,
    INTENT_AMBIGUOUS,
    INTENT_CANCEL_STEP,
    INTENT_NONE,
    INTENT_PAUSE,
    INTENT_RESUME,
    INTENT_STOP,
    IntentContext,
    blank_view_request,
    classify,
    has_blank_view_intent,
)
from bandscope.builtin.agent.sessions import (
    Session,
    SessionStore,
    auto_title,
    clean_history,
    jsonable,
    replayable,
)


class SessionStoreTests(unittest.TestCase):
    def test_execution_plan_requires_current_task_recipient_and_settled_card(self):
        session = Session(recipient_key="a" * 32)
        session.task = {"session_id": session.id, "id": "task1", "state": "paused"}
        plan = {"goal": "核对数据", "steps": [{"text": "查看工作区"}]}
        receipt = {"kind": "tool", "name": "present_plan", "origin": "agent",
                   "recipient_key": session.recipient_key, "task_id": "task1",
                   "result": {"ok": True, "approved": True, "plan": plan}}
        session.entries = [receipt]
        self.assertEqual(session.task_execution_plan(), plan)
        for newer in ({"kind": "plan", "status": "open"}, dict(receipt, task_id="task2"),
                      dict(receipt, recipient_key="b" * 32), dict(receipt, origin="mcp"),
                      dict(receipt, result={"ok": True, "decision": "revise"})):
            with self.subTest(newer=newer):
                session.entries = [receipt, newer]
                self.assertIsNone(session.task_execution_plan())

    def test_disk_list_reuses_only_unchanged_unloaded_session_summaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            store, writer = SessionStore(tmp), SessionStore(tmp)
            live, old = Session(), Session(title="旧记录")
            writer.save(live)
            writer.save(old)
            with mock.patch.object(store, "load", wraps=store.load) as load:
                for _ in range(3):
                    rows = store.disk_summaries({live.id})
                    self.assertEqual([row["title"] for row in rows], ["旧记录"])
                    self.assertNotIn("entries", rows[0])
                load.assert_called_once_with(old.id)
                old.title = "外部更新后的记录"
                writer.save(old)
                self.assertEqual(store.disk_summaries({live.id})[0]["title"], old.title)
                self.assertEqual(load.call_count, 2)
                writer.delete(old.id)
                self.assertEqual(store.disk_summaries({live.id}), [])

    def test_only_unanswered_tail_question_after_legacy_goal_completion_is_live(self):
        session = Session()
        session.task = {"session_id": session.id, "id": "task1", "state": "done",
                        "created": 10, "updated": 20}
        card = {"kind": "question", "card_id": "q", "time": 21, "status": "open",
                "call_id": "call-q", "questions": [{
                    "id": "scale", "selection": "single", "prompt": "选择标度", "context": "绘图",
                    "options": [{"id": "a", "label": "线性", "reason": "直观"},
                                {"id": "b", "label": "对数", "reason": "动态范围大"}],
                }]}
        session.entries = [card, {"kind": "notice", "code": "waiting_question", "text": "请回答"}]
        restored = Session.from_dict(session.to_dict(), session.id)
        self.assertEqual(restored.task["state"], "waiting_answer")
        self.assertFalse(restored.pending_question()["questions"][0]["allow_text"])
        for overrides in ({"time": 19}, {"status": "answered"}, {"kind": "permission"},
                          {"task_id": "other"}, {"questions": []}):
            with self.subTest(overrides=overrides):
                session.entries = [dict(card, **overrides)]
                self.assertIsNone(Session.from_dict(session.to_dict(), session.id).pending_question())
        session.entries = [card, {"kind": "assistant", "text": "结束"}]
        self.assertIsNone(session.pending_question())
        session.entries = [card]
        session.task["state"] = "stopped"
        self.assertIsNone(session.pending_question())
        session.task["state"] = "waiting_answer"
        card.update(task_id="task1", recipient_key="a" * 32)
        self.assertIsNone(session.pending_question())

    def test_session_roundtrip_target_work_mode_project_and_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp) / "sessions")
            session = Session(title=auto_title("  帮我看一下能带结构和峰位  "), work_mode="authoring",
                              project_id="my_band_fitter")
            session.target = {
                "source_id": "src-1", "page_id": "page-1", "page_title": "首页",
                "sample_alias": "WSe2", "data_scope_id": None, "pinned_at": 123.5,
            }
            session.entries.append({"kind": "user", "text": "帮我看一下能带", "time": 1.0})
            session.entries.append({
                "kind": "tool", "name": "get_workspace", "args": {}, "result": {"ok": True, "pages": []},
                "summary": "ok", "origin": "agent", "time": 2.0,
            })
            store.save(session)
            loaded = store.load(session.id)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.title, session.title)
            self.assertEqual(loaded.work_mode, "authoring")
            self.assertEqual(loaded.project_id, "my_band_fitter")
            self.assertEqual(loaded.target, session.target)
            self.assertEqual(len(loaded.entries), 2)
            self.assertTrue(store.search("能带"))
            self.assertEqual(store.search("不存在的关键词"), [])
            self.assertEqual(len(store.list()), 1)
            store.delete(session.id)
            self.assertIsNone(store.load(session.id))

    def test_history_cleanup_and_jsonable(self):
        messages = [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "", "tool_calls": [{
                "id": "c1", "type": "function",
                "function": {"name": "get_workspace", "arguments": "{}"},
            }]},
            {"role": "tool", "tool_call_id": "c1", "content": "{\"ok\": true}"},
            {"role": "assistant", "content": "完成"},
        ]
        self.assertEqual(len(clean_history(messages)), 4)
        # 非配对工具调用不能进入重放历史。
        broken = [
            {"role": "assistant", "content": "", "tool_calls": [{
                "id": "c1", "type": "function", "function": {"name": "get_workspace", "arguments": "{}"},
            }]},
            {"role": "user", "content": "你好"},
        ]
        self.assertEqual(replayable(broken), [])
        payload = jsonable({"bad": float("nan"), "values": [1, 2], "nested": {"ok": True}})
        self.assertIsNone(payload["bad"])
        json.dumps(payload, allow_nan=False)


class TaskStateTests(unittest.TestCase):
    def test_transitions_criteria_and_progress(self):
        record = task_state.TaskRecord(goal="验证迁移后的任务状态")
        task_state.transition(record, task_state.RUNNING)
        task_state.transition(record, task_state.WAITING_PLAN)
        with self.assertRaises(ValueError):
            task_state.transition(record, task_state.DONE)
        task_state.transition(record, task_state.RUNNING)
        before = task_state.TaskRecord.from_dict(record.to_dict())
        record.evidence.append({"kind": "receipt", "tool": "check_project", "ok": True})
        self.assertTrue(task_state.is_progress(before, record))
        # 重复的文字总结不算进展。
        summary_only = task_state.TaskRecord.from_dict(before.to_dict())
        summary_only.evidence.append({"kind": "summary", "text": "做完了"})
        self.assertFalse(task_state.is_progress(before, summary_only))
        criterion = task_state.Criterion.from_dict({"id": "c1", "text": "静态检查通过", "state": "passed",
                                                    "evidence": "check_project ok"})
        self.assertEqual(criterion.state, task_state.PASSED)
        record.criteria.append(criterion)
        self.assertTrue(task_state.is_progress(before, record))
        self.assertEqual(task_state.STATE_LABELS[task_state.DONE], "完成")


class IntentRuleTests(unittest.TestCase):
    def test_stop_pause_resume_cancel_step_and_quoted_text(self):
        ctx = IntentContext(task_active=True, pending_steps=("去噪", "再切片"))
        self.assertEqual(classify("算了不做了", ctx).kind, INTENT_STOP)
        self.assertEqual(classify("取消这次任务", ctx).kind, INTENT_STOP)
        quoted = classify("为什么我说‘算了不做了’你还给计划？", ctx)
        self.assertEqual(quoted.kind, INTENT_NONE)
        self.assertIn("quoted", quoted.reason)
        self.assertEqual(classify("不去噪了", ctx).kind, INTENT_CANCEL_STEP)
        self.assertEqual(classify("先停一下", ctx).kind, INTENT_PAUSE)
        paused = IntentContext(task_active=True, state="paused")
        self.assertEqual(classify("继续", paused).kind, INTENT_RESUME)
        self.assertEqual(classify("继续", IntentContext(task_active=True)).kind, INTENT_NONE)
        self.assertEqual(classify("算了", ctx).kind, INTENT_AMBIGUOUS)
        self.assertEqual(classify("进度怎么样？", ctx).kind, INTENT_NONE)

    def test_arithmetic_operands_are_not_a_request_to_skip_a_step(self):
        for active in (False, True):
            ctx = IntentContext(task_active=active, pending_steps=("积分",) if active else ())
            for request in (
                "制作可继续编辑的工具，分别累加强度 P 和 N，算(P-N)/(P+N)。",
                "先算 （左峰＋右峰）／2，然后保留原始精度。",
                "请算 [x - min(x)] / max(x)，接着用原单位显示。",
                "先算 -3.5 + 2 * 4，继续处理剩下的数据。",
                "其余参数照旧，算 A 和 B 的平均值。",
            ):
                with self.subTest(active=active, request=request):
                    self.assertEqual(classify(request, ctx).kind, INTENT_NONE)
            for phrase in ("算", "算了", "算了吧"):
                with self.subTest(active=active, phrase=phrase):
                    self.assertEqual(classify(phrase, ctx).kind, INTENT_AMBIGUOUS)
            self.assertEqual(classify("算(P-N)，算了不做了", ctx).kind, INTENT_STOP)
        pending = IntentContext(task_active=True, pending_steps=("积分",))
        for phrase in ("算，继续导出", "算了，继续导出", "取消，其他照旧"):
            with self.subTest(phrase=phrase):
                self.assertEqual(classify(phrase, pending).kind, INTENT_CANCEL_STEP)

    def test_blank_view_intent_no_longer_blocked_by_old_guard(self):
        self.assertTrue(blank_view_request("请帮我新建一个空白视图"))
        self.assertTrue(has_blank_view_intent("开一个空视图格子"))
        self.assertFalse(blank_view_request("不要空白视图，复制当前页"))
        self.assertNotIn("没有空白视图", BLANK_VIEW_MESSAGE)
        self.assertIn("支持空白视图", BLANK_VIEW_MESSAGE)
        self.assertIn("Level 1", BLANK_VIEW_MESSAGE)


class GrantsRunsJobsTests(unittest.TestCase):
    def test_grants_and_run_log(self):
        scopes = grants.default_scopes(["src"], "C:/out", "model")
        self.assertEqual(scopes, frozenset({grants.REAL, grants.WRITE, grants.SEND}))
        self.assertEqual(grants.missing_scopes(scopes, frozenset({grants.DRAFT})), (grants.DRAFT,))
        self.assertTrue(grants.allows(scopes, frozenset({grants.REAL, grants.WRITE})))
        self.assertFalse(grants.allows(scopes, frozenset({grants.SYNTHETIC})))
        with self.assertRaises(ValueError):
            grants.checked(["unknown"])

        log = runs.RunLog("run-1", goal="合成验收")
        log.grant(1, sources=("src-1",), has_directory=True, mode="analysis", scopes=scopes)
        step = runs.StepRecord(
            step_id=log.next_step_id(), tool="get_workspace", tool_version=1,
            params_digest="abc", scopes=tuple(sorted(scopes)), grant_epoch=1,
            status=runs.status_of(True, True), executed=True,
        )
        log.record(step)
        described = log.describe()
        self.assertEqual(described["run_id"], "run-1")
        self.assertEqual(len(described["steps"]), 1)
        self.assertEqual(described["steps"][0]["status"], runs.SUCCEEDED)
        self.assertEqual(runs.status_of(False, False), runs.NOT_EXECUTED)
        self.assertEqual(runs.status_of(False, True), runs.FAILED)
        self.assertEqual(runs.status_of(False, None), runs.UNCERTAIN)

    def test_job_runner_success_failure_cancel_and_timeout(self):
        runner = jobs.JobRunner(max_heavy=1)
        done = []
        handle = runner.submit(lambda token, progress: {"value": 42}, kind="probe")
        deadline = time.time() + 5
        while not handle.done() and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(handle.done())
        delivered = runner.drain()
        self.assertIn(handle, delivered)
        self.assertEqual(handle.result, {"value": 42})
        self.assertTrue(any(job.kind == "probe" for job in runner.list()))

        gate = threading.Event()
        slow = runner.submit(lambda token, progress: gate.wait(2.0), kind="slow")
        time.sleep(0.05)
        self.assertTrue(runner.cancel(slow.id))
        self.assertEqual(slow.state, jobs.CANCELLED)
        gate.set()

        timed = runner.submit(lambda token, progress: time.sleep(0.15), kind="timeout", timeout=0.01)
        time.sleep(0.05)
        reaped = runner.reap()
        self.assertIn(timed, reaped)
        self.assertEqual(timed.state, jobs.TIMED_OUT)
        runner.close()


class SkillStoreTests(unittest.TestCase):
    def test_skill_save_list_get_delete_and_export_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = skills.SkillStore(Path(tmp) / "skills")
            saved = store.save("能带拟合流程", "在 2D 能带上拖点拟合", "1. 读取当前页\n2. 运行拟合")
            self.assertEqual(saved.name, "能带拟合流程")
            listed = store.list()
            self.assertEqual(len(listed), 1)
            self.assertEqual(store.get(saved.id).name, "能带拟合流程")
            self.assertTrue(store.delete(saved.id))
            self.assertEqual(store.list(), [])

        text = agent_export.redact_text(
            "key sk-1234567890abcdef path C:\\Users\\alice\\secret.txt",
            secrets=("sk-1234567890abcdef",),
        )
        self.assertNotIn("sk-1234567890abcdef", text)
        self.assertNotIn("alice", text)


if __name__ == "__main__":
    unittest.main()
