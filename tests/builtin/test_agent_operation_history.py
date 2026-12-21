# -*- coding: utf-8 -*-
"""Regression tests for generic Agent Harness Phases 1, 2, 4, and 5.

Covers:
- Unified task completion assessment (ordinary & goal mode parity, create+explain,
  partial WorkspaceReceipt effects, weak/empty evidence rejection, scope changes,
  UI idle never marking running->done).
- Durable operation history (intent persistence failure aborts write, settlement
  save failure keeps unknown intent, logical dedup across new request_id,
  request_conflict on reused request_id with changed args, compaction protection).
- Dependency-scoped blocking (A unknown pauses B and transitive D while allowing
  independent C once; read-only reconciliation allowed; ambiguous write paused).
- Bounded autonomous error recovery (deterministic repeat blocked and counted,
  unrelated success never resets failing gap, 3-strike pause, persisted across reload).
- Parameter-independence (swapping tool names, object IDs, and param order).
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bandscope.builtin.agent import (
    goal_verification,
    operation_history,
    recovery,
    sessions as sessions_module,
    task_completion,
)
from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.task_state import (
    BLOCKED,
    DONE,
    PASSED,
    PAUSED,
    PENDING,
    RUNNING,
    STOPPED,
    WAITING_ANSWER,
    Criterion,
    TaskRecord,
    bump_scope_version,
)
from bandscope.builtin.agent.tools import failure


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


class UnifiedCompletionTests(unittest.TestCase):
    def test_empty_evidence_and_single_token_collisions_rejected(self):
        # Empty items never support objective claims.
        self.assertFalse(goal_verification.evidence_supported("result_page_id=p1 created", []))
        out = goal_verification.evaluate_update_goal(
            [],
            {
                "criteria": [{"id": "c1", "text": "create result", "state": "passed", "evidence": "created successfully"}],
                "status": "complete",
                "reason": "done",
            },
            [],
        )
        self.assertEqual(out["host_status"], "continue")
        self.assertFalse(out["all_passed"])
        self.assertEqual(out["rejected"][0]["id"], "c1")

        # Single-number collision (1 matching view_count=1 while 0.5 is unsupported).
        items = [{"tool": "get_workspace", "facts": {"view_count": 1, "empty_view_count": 0}, "refs": [], "scope": 1}]
        self.assertFalse(goal_verification.evidence_supported("exported 1 peak at 0.5 eV", items))
        # Substring number collision ("1" inside "10").
        items_sub = [{"tool": "get_workspace", "facts": {"view_count": 10}, "refs": [], "scope": 1}]
        self.assertFalse(goal_verification.evidence_supported("found 1 peak", items_sub))

        # Generic single-word collision ("ready" matching status="ready").
        items_word = [{"tool": "get_workspace", "facts": {"status": "ready"}, "refs": [], "scope": 1}]
        self.assertFalse(goal_verification.evidence_supported("result is ready and verified", items_word))

        # Real attributed ref + fact passes.
        items_ok = [{"tool": "create_result", "facts": {"page_id": "pg-abc123", "page_registered": True}, "refs": ["pg-abc123"], "scope": 1}]
        self.assertTrue(goal_verification.evidence_supported("pg-abc123", items_ok))

    def test_create_and_explain_split_and_partial_receipt(self):
        task = TaskRecord(id="t-split", session_id="s1", state=RUNNING, scope_version=1)
        task.deliverables = [
            {"id": "d_create", "text": "创建结果页", "kind": "result", "target": "pg-1"},
            {"id": "d_explain", "text": "说明与原结果的差异", "kind": "explanation"},
        ]
        # Partial WorkspaceReceipt: ok=False, but page_registered=True, view_opened=False.
        facts = goal_verification.receipt_facts({
            "ok": False, "page_id": "pg-1", "page_registered": True, "view_opened": False, "focused": False,
        })
        self.assertTrue(facts["page_registered"])
        self.assertFalse(facts["view_opened"])
        ev = [{"tool": "create_result", "facts": facts, "refs": ["pg-1"], "scope": 1, "partial": True}]

        # Only creation done, reply missing -> only d_explain remains pending.
        a1 = task_completion.assess_completion(task, evidence=ev, reply_text="")
        self.assertFalse(a1.satisfied)
        self.assertEqual([d.status for d in a1.deliverables], ["satisfied", "pending"])
        self.assertEqual(len(a1.executable_gaps), 1)
        self.assertIn("d_explain", a1.executable_gaps[0])

        # Add explanation reply -> both satisfied, target_state=DONE.
        a2 = task_completion.assess_completion(task, evidence=ev, reply_text="新结果 pg-1 相对于原结果有以下差异。")
        self.assertTrue(a2.satisfied)
        self.assertEqual(a2.target_state, DONE)
        self.assertEqual(a2.executable_gaps, [])

        # If task also required view_opened, only opening remains pending.
        task.deliverables.append({"id": "d_open", "text": "打开视图", "kind": "open", "target": "pg-1"})
        a3 = task_completion.assess_completion(task, evidence=ev, reply_text="差异说明。")
        self.assertFalse(a3.satisfied)
        self.assertEqual([d.status for d in a3.deliverables], ["satisfied", "satisfied", "pending"])
        self.assertIn("d_open", a3.executable_gaps[0])

    def test_pure_qa_and_waiting_and_ui_idle(self):
        # Pure Q&A with reply text finishes cleanly.
        qa_task = TaskRecord(id="t-qa", session_id="s1", state=RUNNING)
        a_qa = task_completion.assess_completion(qa_task, evidence=[], reply_text="这是纯文字回答。")
        self.assertTrue(a_qa.satisfied)
        self.assertEqual(a_qa.target_state, DONE)

        # No reply text -> UI idle alone MUST NOT become DONE.
        a_idle = task_completion.assess_completion(qa_task, evidence=[], reply_text="")
        self.assertFalse(a_idle.satisfied)
        self.assertNotEqual(a_idle.target_state, DONE)

        # Passed criteria + open question -> stays WAITING_ANSWER.
        q_task = TaskRecord(id="t-q", session_id="s1", state=RUNNING)
        q_task.criteria = [Criterion("c1", "核对完成", PASSED, "pg-1")]
        ev = [{"tool": "describe_page", "facts": {"page_id": "pg-1"}, "refs": ["pg-1"], "scope": 1}]
        a_wait = task_completion.assess_completion(q_task, evidence=ev, reply_text="ok", waiting_question=True)
        self.assertFalse(a_wait.satisfied)
        self.assertEqual(a_wait.target_state, WAITING_ANSWER)

        # Stopped stays STOPPED (terminal).
        s_task = TaskRecord(id="t-s", session_id="s1", state=STOPPED)
        a_stop = task_completion.assess_completion(s_task, evidence=ev, reply_text="ok")
        self.assertFalse(a_stop.satisfied)
        self.assertEqual(a_stop.target_state, STOPPED)

    def test_scope_change_removes_cancelled_and_preserves_valid(self):
        task = TaskRecord(id="t-sc", session_id="s1", state=RUNNING)
        task.deliverables = [
            {"id": "d1", "text": "创建 A", "kind": "result", "target": "pg-a"},
            {"id": "d2", "text": "创建 B", "kind": "result", "target": "pg-b"},
        ]
        affected = task_completion.apply_scope_change(task, cancelled_ids=["d2"])
        self.assertEqual(affected, ["d2"])
        ev = [{"tool": "create_result", "facts": {"page_id": "pg-a", "page_registered": True}, "refs": ["pg-a"], "scope": 1}]
        a = task_completion.assess_completion(task, evidence=ev, reply_text="已完成 A，B 已取消。")
        self.assertTrue(a.satisfied)
        self.assertEqual(a.target_state, DONE)
        self.assertEqual([d.status for d in a.deliverables], ["satisfied", "cancelled"])

    def test_parameter_independence_across_names_and_order(self):
        verdicts = []
        for tool_name, obj_id, args_order in [
            ("create_result", "alpha-001", {"page_id": "alpha-001", "page_registered": True}),
            ("custom_writer_x", "beta-999", {"page_registered": True, "page_id": "beta-999"}),
        ]:
            t = TaskRecord(id="t-indep", session_id="s1", state=RUNNING)
            t.deliverables = [{"id": "d", "text": "target output", "kind": "result", "target": obj_id}]
            ev = [{"tool": tool_name, "facts": args_order, "refs": [obj_id], "scope": 1}]
            a = task_completion.assess_completion(t, evidence=ev, reply_text="done")
            verdicts.append((a.satisfied, a.target_state, a.deliverables[0].status))
        self.assertEqual(verdicts[0], verdicts[1])
        self.assertEqual(verdicts[0], (True, DONE, "satisfied"))


class OperationHistoryTests(unittest.TestCase):
    def test_dedup_conflict_unknown_and_compaction(self):
        task = TaskRecord(id="t-ops", session_id="s1")
        args_a = {"page_id": "p1", "title": "Out", "request_id": "req-1"}
        op = operation_history.record_intent(task, "create_result", args_a, before_pages=["p0"])
        self.assertIsNotNone(op)
        self.assertEqual(op["state"], operation_history.IN_PROGRESS)

        # While in_progress, same logical op with NEW request_id is flagged unknown (never re-run).
        act_unk, _ = operation_history.check_duplicate(task, "create_result", {**args_a, "request_id": "req-2"})
        self.assertEqual(act_unk, "unknown")

        # Settle as APPLIED.
        operation_history.settle_operation(
            task, op["op_id"], {"ok": True, "page_id": "p-out", "page_registered": True},
            tool="create_result", args=args_a,
        )
        # Same logical op with NEW request_id -> reuse!
        act_reuse, found = operation_history.check_duplicate(task, "create_result", {**args_a, "request_id": "req-3"})
        self.assertEqual(act_reuse, "reuse")
        self.assertEqual(found["artifacts"][0], "p-out")

        # Same request_id with DIFFERENT arguments -> conflict!
        act_conf, _ = operation_history.check_duplicate(
            task, "create_result", {"page_id": "p1", "title": "DIFFERENT", "request_id": "req-1"}
        )
        self.assertEqual(act_conf, "conflict")

        # Explicit user repeat (force_new=True) -> allow!
        act_rep, _ = operation_history.check_duplicate(
            task, "create_result", {**args_a, "request_id": "req-4"}, force_new=True
        )
        self.assertEqual(act_rep, "allow")

        # Unverified op survives compaction and unknown reconciliation never assumes not_executed.
        op_u = operation_history.record_intent(task, "export_1d", {"filename": "out.csv", "request_id": "req-u"})
        operation_history.settle_operation(task, op_u["op_id"], {"ok": False, "error_code": "timeout"})
        self.assertEqual(op_u["state"], operation_history.UNKNOWN)
        for i in range(40):
            o_s = operation_history.record_intent(task, "create_result", {"page_id": f"px{i}", "request_id": f"rs-{i}"})
            operation_history.settle_operation(task, o_s["op_id"], {"ok": True, "page_id": f"py{i}"})
        operation_history.compact_operations(task, max_settled=10)
        self.assertTrue(any(o["op_id"] == op_u["op_id"] and o["state"] == operation_history.UNKNOWN for o in task.operations))

        # Inconclusive reconciliation keeps state UNKNOWN.
        operation_history.reconcile_operation(task, op_u["op_id"], confirmed=False)
        still_u = next(o for o in task.operations if o["op_id"] == op_u["op_id"])
        self.assertEqual(still_u["state"], operation_history.UNKNOWN)

    def test_intent_persist_failure_aborts_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            ar = AgentRuntime(_FakeCtx(Path(tmp) / "data"), session_root=Path(tmp) / "sessions")
            try:
                session = ar.active_session()
                ctrl = ChatController(ar, session.id)
                ctrl.task = TaskRecord(id="t-pf", session_id=session.id, state=RUNNING)
                called = {"n": 0}

                def spy_execute(*_a, **_kw):
                    called["n"] += 1
                    return {"ok": True}

                with mock.patch.object(ar, "execute_tool", side_effect=spy_execute):
                    with mock.patch.object(ar.sessions_store, "save", side_effect=OSError("disk full")):
                        receipt = ctrl._execute_tool(
                            "write_project_file",
                            {"project_id": "p1", "path": "a.py", "content": "x", "request_id": "r1"},
                        )
                self.assertFalse(receipt["ok"])
                self.assertEqual(receipt["error_code"], "intent_persist_failed")
                self.assertFalse(receipt["executed"])
                self.assertEqual(called["n"], 0)
            finally:
                ar.close()

    def test_session_snapshot_compaction_keeps_unknown_ops(self):
        big_ops = [
            {"op_id": "op-unk", "tool": "export_1d", "state": "unknown", "target": {"filename": "keep.csv"}},
        ] + [
            {"op_id": f"op-{i}", "tool": "create_result", "state": "applied", "before_pages": [f"p-{j}" for j in range(120)]}
            for i in range(250)
        ]
        cleaned = sessions_module._task({"id": "t-big", "state": "paused", "operations": big_ops, "evidence": [], "errors": []})
        self.assertIsNotNone(cleaned)
        self.assertTrue(any(o.get("op_id") == "op-unk" and o.get("state") == "unknown" for o in cleaned["operations"]))


class DependencyAndRecoveryTests(unittest.TestCase):
    def test_unknown_write_pauses_b_and_transitive_d_allows_independent_c(self):
        rec = recovery.Recovery()
        # A write outcome is unknown on project_id=p1, path=a.py.
        rec.after(
            "write_project_file",
            {"project_id": "p1", "path": "a.py"},
            failure("write_unknown"),
        )
        self.assertEqual(rec.stop, "")  # does NOT halt independent work!

        # B touches p1:a.py -> paused (write_unknown_dependency), propagates p1:b.py.
        b_block = rec.before("c-b", "write_project_file", {"project_id": "p1", "path": "a.py", "other_page_id": "b_out"})
        self.assertIsNotNone(b_block)
        self.assertEqual(b_block["error_code"], "not_executed")
        self.assertEqual(b_block["reason"], "write_unknown_dependency")

        # D depends transitively on B's output (b_out) -> also paused!
        d_block = rec.before("c-d", "write_project_file", {"page_id": "b_out", "project_id": "p1", "path": "d.py"})
        self.assertIsNotNone(d_block)
        self.assertEqual(d_block["error_code"], "not_executed")

        # Independent C on p1:c.py -> ALLOWED!
        c_block = rec.before("c-c", "write_project_file", {"project_id": "p1", "path": "c.py"})
        self.assertIsNone(c_block)

        # Read-only reconciliation tool stays ALLOWED!
        r_block = rec.before("c-r", "read_project_file", {"project_id": "p1", "path": "a.py"})
        self.assertIsNone(r_block)

        # Ambiguous write with NO target identifiers -> paused conservatively!
        amb_block = rec.before("c-amb", "run_oneshot_code", {"code": "print(1)"})
        self.assertIsNotNone(amb_block)
        self.assertEqual(amb_block["error_code"], "not_executed")

        # After read-only reconciliation confirms A, clear its block -> B can proceed.
        rec.clear_resource_block(recovery.resource_keys("write_project_file", {"project_id": "p1", "path": "a.py"}))
        self.assertIsNone(rec.before("c-b2", "write_project_file", {"project_id": "p1", "path": "a.py"}))

    def test_interleaved_unrelated_success_cannot_reset_failing_gap(self):
        rec = recovery.Recovery()
        bad_args = {"project_id": "p1", "path": "broken.py", "content": "bad", "request_id": "r0"}
        # 1st deterministic failure.
        rec.after("write_project_file", bad_args, failure("invalid_arguments", reason="syntax", executed=False))
        # Insert unrelated successful read.
        rec.after("get_workspace", {}, {"ok": True})
        # 2nd attempt (verbatim with NEW request_id): blocked AND counted!
        b2 = rec.before("c2", "write_project_file", {**bad_args, "request_id": "r1"})
        self.assertIsNotNone(b2)
        self.assertEqual(b2["reason"], "identical_failure_blocked")
        self.assertEqual(b2["attempts"], 2)
        # Another unrelated success still does NOT reset!
        rec.after("get_workspace", {}, {"ok": True})
        # 3rd attempt hits MAX_GAP_CORRECTIONS=3 -> gap paused!
        b3 = rec.before("c3", "write_project_file", {**bad_args, "request_id": "r2"})
        self.assertIsNotNone(b3)
        self.assertEqual(b3["attempts"], 3)

        # Persisted across restart: a fresh Recovery loaded from export_state keeps the pause.
        saved = rec.export_state()
        reloaded = recovery.Recovery(saved)
        b4 = reloaded.before("c4", "write_project_file", {"project_id": "p1", "path": "broken.py", "content": "other"})
        self.assertIsNotNone(b4)
        self.assertEqual(b4["error_code"], "not_executed")
        # Independent file p1:ok.py is unaffected!
        self.assertIsNone(reloaded.before("c-ok", "write_project_file", {"project_id": "p1", "path": "ok.py", "content": "good"}))


if __name__ == "__main__":
    unittest.main()
