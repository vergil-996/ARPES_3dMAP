# -*- coding: utf-8 -*-
"""Regression tests for factual operation history and simplified goal card state."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bandscope.builtin.agent import (
    goal_verification,
    operation_history,
    sessions as sessions_module,
)
from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.task_state import (
    PASSED,
    PENDING,
    RUNNING,
    Criterion,
    TaskRecord,
)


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


class GoalCardStateTests(unittest.TestCase):
    def test_apply_update_goal_accepts_criteria_and_incremental_updates(self):
        out = goal_verification.apply_update_goal(
            [],
            {
                "criteria": [
                    {"id": "c1", "text": "创建结果页", "state": "passed", "evidence": "pg-1 已生成"},
                    {"id": "c2", "text": "说明与原结果的差异", "state": "pending"},
                ],
                "status": "continue",
                "reason": "首轮汇报",
            },
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["status"], "continue")
        self.assertEqual([c.state for c in out["criteria"]], [PASSED, PENDING])

        # Incremental update marks c2 passed while preserving c1.
        out2 = goal_verification.apply_update_goal(
            out["criteria"],
            {
                "updates": [{"id": "c2", "state": "passed", "evidence": "已说明"}],
                "status": "complete",
                "reason": "全部完成",
            },
        )
        self.assertTrue(out2["ok"])
        self.assertEqual(out2["status"], "complete")
        self.assertEqual([c.state for c in out2["criteria"]], [PASSED, PASSED])

    def test_receipt_facts_and_goal_artifacts_record_partial_receipts(self):
        task = TaskRecord(id="t-art", session_id="s1", state=RUNNING, scope_version=1)
        facts = goal_verification.receipt_facts({
            "ok": False, "page_id": "pg-1", "page_registered": True, "view_opened": False, "focused": False,
        })
        self.assertTrue(facts["page_registered"])
        self.assertFalse(facts["view_opened"])
        goal_verification.add_evidence(task, {
            "tool": "create_result",
            "facts": facts,
            "refs": ["pg-1"],
            "scope": 1,
            "partial": True,
        })
        artifacts = goal_verification.goal_artifacts(task)
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(artifacts[0]["ref"], "pg-1")


class OperationHistoryTests(unittest.TestCase):
    def test_factual_settlement_states_and_compaction_preserve_unknown(self):
        task = TaskRecord(id="t-ops", session_id="s1")

        # Pre-execution validation failure (manifest_invalid / executed=False) -> NOT_EXECUTED.
        op_manifest = operation_history.record_intent(
            task, "write_project_file", {"project_id": "p1", "path": "plugin.json", "request_id": "r-bad"}
        )
        self.assertIsNotNone(op_manifest)
        self.assertEqual(op_manifest["state"], operation_history.IN_PROGRESS)
        operation_history.settle_operation(
            task,
            op_manifest["op_id"],
            {"ok": False, "error_code": "manifest_invalid", "executed": False},
            tool="write_project_file",
            args={"project_id": "p1", "path": "plugin.json", "request_id": "r-bad"},
        )
        self.assertEqual(op_manifest["state"], operation_history.NOT_EXECUTED)

        # Definite execution failure (not pre-execution / not write_unknown) -> FAILED.
        op_fail = operation_history.record_intent(
            task, "export_1d", {"filename": "a.csv", "request_id": "r-fail"}
        )
        operation_history.settle_operation(
            task, op_fail["op_id"], {"ok": False, "error_code": "action_failed"}
        )
        self.assertEqual(op_fail["state"], operation_history.FAILED)

        # Partial effect (ok=False but page_registered=True) -> PARTIAL.
        op_partial = operation_history.record_intent(
            task, "create_result", {"page_id": "p0", "request_id": "r-partial"}
        )
        operation_history.settle_operation(
            task, op_partial["op_id"], {"ok": False, "page_id": "p-out", "page_registered": True}
        )
        self.assertEqual(op_partial["state"], operation_history.PARTIAL)

        # Success -> APPLIED.
        op_ok = operation_history.record_intent(
            task, "create_result", {"page_id": "p1", "request_id": "r-ok"}
        )
        operation_history.settle_operation(
            task, op_ok["op_id"], {"ok": True, "page_id": "p-ok", "page_registered": True}
        )
        self.assertEqual(op_ok["state"], operation_history.APPLIED)
        self.assertIn("p-ok", op_ok["artifacts"])

        # ONLY write_unknown (or missing receipt) -> UNKNOWN, and survives compaction.
        op_u = operation_history.record_intent(task, "export_1d", {"filename": "out.csv", "request_id": "req-u"})
        operation_history.settle_operation(task, op_u["op_id"], {"ok": False, "error_code": "write_unknown"})
        self.assertEqual(op_u["state"], operation_history.UNKNOWN)
        for i in range(40):
            o_s = operation_history.record_intent(task, "create_result", {"page_id": f"px{i}", "request_id": f"rs-{i}"})
            operation_history.settle_operation(task, o_s["op_id"], {"ok": True, "page_id": f"py{i}"})
        operation_history.compact_operations(task, max_settled=10)
        self.assertTrue(any(o["op_id"] == op_u["op_id"] and o["state"] == operation_history.UNKNOWN for o in task.operations))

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

    def test_save_failure_stops_writes_for_one_turn_without_disclosing_local_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            ar = AgentRuntime(_FakeCtx(Path(tmp) / "data"), session_root=Path(tmp) / "sessions")
            self.addCleanup(ar.close)
            ctrl = ar.controller()
            ctrl.task = TaskRecord(id="t-save", session_id=ctrl.session_id, state=RUNNING)
            error = PermissionError(13, "Access denied", r"C:\Users\private-user\session.json")
            with mock.patch.object(ar, "execute_tool", return_value={"ok": True}) as dispatch:
                with mock.patch.object(ar.sessions_store, "save", side_effect=error) as save:
                    for index in range(11):
                        result = ctrl._execute_tool("write_project_file", {
                            "project_id": "p1", "path": "a.py", "content": "x", "request_id": f"r{index}"})
                        self.assertEqual(result["error_code"], "intent_persist_failed")
                        self.assertFalse(result["executed"])
                        self.assertFalse(result["retryable"])
                        self.assertTrue(result["requires_user"])
                        self.assertNotIn("private-user", str(result))
                        self.assertIn("重试保存", result["next_action"])
                    self.assertEqual(save.call_count, 1)
                    self.assertFalse(ctrl.task.pending)
                    self.assertFalse(ctrl.task.operations)
                    dispatch.assert_not_called()
                    self.assertTrue(ctrl._execute_tool("get_workspace", {})["ok"])
                    dispatch.assert_called_once()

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


if __name__ == "__main__":
    unittest.main()
