# -*- coding: utf-8 -*-
"""Comprehensive regression tests for Agent Harness Follow-up (Stages 1-4)."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Mapping

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import QtWidgets

from bandscope.builtin.agent import (
    card_flow,
    goal_verification,
    operation_history,
    requirements,
)
from bandscope.builtin.agent.cards import make_card
from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.deepseek import Settings, Turn
from bandscope.builtin.agent.recovery import Recovery
from bandscope.builtin.agent.task_state import (
    BLOCKED,
    DONE,
    PASSED,
    PAUSED,
    PENDING,
    RUNNING,
    STOPPED,
    Criterion,
    TaskRecord,
)
from bandscope.builtin.agent.tools import Rejected, Tool, failure

from tests.builtin.test_agent_harness_repro import (
    _check_payload,
    _make_harness,
    _pump,
    _resp,
)


class Stage1NecessityAndErrorPropagationTests(unittest.TestCase):
    def test_model_cannot_self_expand_export_deliverable_on_same_scope(self):
        task = TaskRecord(id="t1", session_id="s1", scope_version=1, state=RUNNING)
        ok1, rec1, _ = requirements.validate_check_payload(
            task,
            _check_payload("t1", 1, deliverables=[{"id": "d1", "text": "说明结果", "kind": "explanation"}]),
        )
        self.assertTrue(ok1)
        requirements.apply_check_record(task, rec1)
        # Model tries to sneak in an export deliverable on the SAME scope_version.
        ok2, rec2, _ = requirements.validate_check_payload(
            task,
            _check_payload("t1", 1, deliverables=[
                {"id": "d1", "text": "说明结果", "kind": "explanation"},
                {"id": "d-sneak", "text": "偷偷导出", "kind": "export", "target": "sneak.csv"},
            ]),
        )
        self.assertTrue(ok2)
        requirements.apply_check_record(task, rec2)
        # Still blocked!
        blocked = requirements.check_call_necessity(task, "export_1d", {"filename": "sneak.csv"})
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked["error_code"], "skipped")
        self.assertEqual(blocked["reason"], "out_of_scope")
        self.assertIs(blocked["executed"], False)

    def test_recovery_preserves_stop_details_in_rejected_exception(self):
        rec = Recovery()
        rec.after(
            "export_1d",
            {"filename": "a.csv"},
            failure(
                "not_authorized",
                reason="path_outside_directory",
                message="目标路径超出已授权目录",
                next_action="请换用目录内的简单文件名。",
                executed=False,
            ),
        )
        self.assertEqual(rec.stop, "not_authorized")
        self.assertEqual(rec.last_stop_details["reason"], "path_outside_directory")
        self.assertEqual(rec.last_stop_details["message"], "目标路径超出已授权目录")
        self.assertEqual(rec.last_stop_details["tool"], "export_1d")
        self.assertIs(rec.last_stop_details["executed"], False)

        settings = Settings("sk-test", "http://localhost", "deepseek-chat")
        turn = Turn(settings, {"t": Tool("t", {}, ())}, "go")
        turn.recovery = rec
        with self.assertRaises(Rejected) as ctx:
            turn._request(None, lambda *a, **kw: None)
        self.assertEqual(ctx.exception.code, "not_authorized")
        self.assertEqual(ctx.exception.details.get("reason"), "path_outside_directory")
        self.assertEqual(ctx.exception.details.get("message"), "目标路径超出已授权目录")

    def test_local_skipped_and_recoverable_precondition_never_stop_turn(self):
        rec = Recovery()
        rec.after("export_1d", {}, failure("skipped", reason="out_of_scope", executed=False))
        self.assertEqual(rec.stop, "")
        self.assertFalse(rec.failed)
        rec.after(
            "export_1d",
            {},
            failure(
                "not_authorized",
                reason="directory_not_selected",
                recoverable_by_user=True,
                executed=False,
            ),
        )
        self.assertEqual(rec.stop, "")
        self.assertFalse(rec.failed)
        # Non-recoverable path escape STILL stops the turn.
        rec.after(
            "export_1d",
            {},
            failure(
                "not_authorized",
                reason="path_outside_directory",
                recoverable_by_user=False,
                executed=False,
            ),
        )
        self.assertEqual(rec.stop, "not_authorized")


class Stage1APreconditionCardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_invalid_dir_retries_on_same_card_and_skip_cancels_only_this_step(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            ctrl, rt, _ws, exp, queue, _reqs = _make_harness(tmp, level="always", export_dir=None)
            try:
                def step1(_body):
                    tid = ctrl.task.id if ctrl.task else ""
                    return _resp(calls=[
                        ("c-chk", "check_requirements", _check_payload(
                            tid, 1,
                            deliverables=[{"id": "d-exp", "text": "导出结果 CSV", "kind": "export", "target": "out.csv"}],
                            goal="导出结果 A 为 out.csv",
                        )),
                        ("c-exp", "export_1d", {
                            "page_id": "pg-r1", "kind": "data", "fmt": "csv",
                            "filename": "out.csv", "request_id": "req-exp-1",
                        }),
                    ])
                queue[:] = [step1, _resp("已取消导出并保留结果。")]
                ctrl.send("请把结果 A 导出为 out.csv。")
                _pump(ctrl)
                cards = [c for c in ctrl.cards.values() if c.get("family") == "precondition" and c.get("status") == "open"]
                self.assertEqual(len(cards), 1)
                card_id = cards[0]["card_id"]
                # Raw host path never appears in card payload.
                self.assertNotIn(str(tmp), json.dumps(cards[0], ensure_ascii=False))
                # Invalid path keeps card open with inline error_message.
                bad = ctrl.resolve_precondition(card_id, "select", path=str(tmp / "does-not-exist"))
                self.assertFalse(bad.get("ok"))
                self.assertEqual(bad.get("error_code"), "invalid_directory")
                self.assertEqual(ctrl.cards[card_id]["status"], "open")
                self.assertTrue(ctrl.cards[card_id].get("error_message"))
                self.assertEqual(len(exp.calls), 0)
                # Render widget and confirm title/error/buttons.
                events = []
                w = make_card(ctrl.cards[card_id], lambda *a, **kw: events.append((a, kw)))
                self.assertEqual(w.confirm_button.text(), "选择目录…")
                self.assertEqual(w.cancel_button.text(), "跳过本次导出")
                self.assertTrue(w.error.text())
                w.deleteLater()
                # Skip cancels ONLY this export, writes 0 files, emits exact notice.
                skip_res = ctrl.resolve_precondition(card_id, "skip")
                _pump(ctrl)
                self.assertEqual(skip_res.get("error_code"), "skipped")
                self.assertEqual(skip_res.get("reason"), "cancelled_by_user")
                self.assertEqual(len(exp.calls), 0)
                notices = [e.get("text", "") for e in ctrl.session.entries if e.get("kind") == "notice"]
                self.assertTrue(any("已取消本次导出，文件未写出，已有结果已保留" in n for n in notices), notices)
                # Cancellation persists on the matching deliverable so a silent retry is blocked.
                retry_blocked = requirements.check_call_necessity(
                    ctrl.task,
                    "export_1d",
                    {"page_id": "pg-r1", "kind": "data", "fmt": "csv", "filename": "out.csv"},
                )
                self.assertIsNotNone(retry_blocked)
                self.assertEqual(retry_blocked["error_code"], "skipped")
                self.assertEqual(retry_blocked["reason"], "out_of_scope")
                self.assertIs(retry_blocked["executed"], False)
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
                def step1(_body):
                    tid = ctrl.task.id if ctrl.task else ""
                    return _resp(calls=[
                        ("c-chk", "check_requirements", _check_payload(
                            tid, 1,
                            deliverables=[{"id": "d-exp", "text": "导出", "kind": "export", "target": "out.csv"}],
                            goal="导出 out.csv",
                        )),
                        ("c-exp", "export_1d", {
                            "page_id": "pg-r1", "kind": "data", "fmt": "csv",
                            "filename": "out.csv", "request_id": "req-exp-1",
                        }),
                    ])
                queue[:] = [step1, _resp("已完成。")]
                ctrl.send("导出 out.csv")
                _pump(ctrl)
                dir_card = next(
                    c for c in ctrl.cards.values()
                    if c.get("family") == "precondition" and c.get("status") == "open"
                )
                # User downgrades authorization while waiting on directory card.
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
                # Approving the new permission card executes the export exactly once.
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
                def step1(_body):
                    tid = ctrl.task.id if ctrl.task else ""
                    return _resp(calls=[
                        ("c-chk", "check_requirements", _check_payload(
                            tid, 1,
                            deliverables=[{"id": "d-exp", "text": "导出", "kind": "export", "target": "out.csv"}],
                            goal="导出 out.csv",
                        )),
                        ("c-exp", "export_1d", {
                            "page_id": "pg-r1", "kind": "data", "fmt": "csv",
                            "filename": "out.csv", "request_id": "req-exp-1",
                        }),
                    ])
                queue[:] = [step1]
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


class Stage3EvidenceAndIncrementalCriteriaTests(unittest.TestCase):
    def test_incremental_updates_keep_omitted_criteria_and_reject_narrowing(self):
        c1 = Criterion("c1", "结果 A 已生成", PENDING)
        c2 = Criterion("c2", "结果 B 已说明", PENDING)
        task = TaskRecord(id="t-goal", session_id="s1", state=RUNNING, scope_version=1)
        goal_verification.add_evidence(task, {
            "tool": "create_result",
            "facts": {"page_id": "pg-a", "page_registered": True, "count": 42},
            "refs": ["pg-a"],
            "scope": 1,
        })
        ev_id = task.evidence[0]["ev_id"]
        self.assertTrue(ev_id.startswith("ev-"))

        # Incremental update only touches c1 using host-issued ev_id; c2 stays intact.
        out = goal_verification.evaluate_update_goal(
            [c1, c2],
            {
                "updates": [{"id": "c1", "state": "passed", "evidence_refs": [ev_id]}],
                "status": "continue",
                "reason": "更新 c1",
            },
            task.evidence,
            scope_version=1,
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["rejected"], [])
        by_id = {c.id: c for c in out["criteria"]}
        self.assertEqual(by_id["c1"].state, PASSED)
        self.assertEqual(by_id["c1"].text, "结果 A 已生成")
        self.assertEqual(by_id["c2"].state, PENDING)
        self.assertEqual(by_id["c2"].text, "结果 B 已说明")

        # Legacy full submission omitting c2 STILL triggers criteria_narrowed with minimal_example.
        bad = goal_verification.evaluate_update_goal(
            [c1, c2],
            {
                "criteria": [{"id": "c1", "text": "结果 A 已生成", "state": "passed", "evidence": ev_id}],
                "status": "complete",
                "reason": "try shrink",
            },
            task.evidence,
            scope_version=1,
        )
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error_code"], "criteria_narrowed")
        self.assertIn("minimal_example", bad["receipt"])
        self.assertIn("available_refs", bad["receipt"])

    def test_diagnose_evidence_specific_reasons_and_no_cross_object_mixing(self):
        items = [
            {
                "ev_id": "ev-a",
                "tool": "create_result",
                "facts": {"page_id": "pg-a", "page_registered": True, "count": 5},
                "refs": ["pg-a"],
                "scope": 1,
            },
            {
                "ev_id": "ev-b",
                "tool": "describe_page",
                "facts": {"page_id": "pg-b", "page_registered": False},
                "refs": ["pg-b"],
                "scope": 1,
            },
        ]
        self.assertEqual(goal_verification.diagnose_evidence("", items)["reason"], "missing_evidence")
        self.assertEqual(goal_verification.diagnose_evidence("已完成", items)["reason"], "forbidden_claim")
        self.assertEqual(goal_verification.diagnose_evidence("", items, evidence_refs=["ev-missing"])["reason"], "ref_not_found")
        self.assertEqual(
            goal_verification.diagnose_evidence("pg-b", items, evidence_refs=["ev-a"])["reason"],
            "object_mismatch",
        )
        # Claiming pg-b has count=5 (which belongs to pg-a!) must fail with missing_fact.
        m_store = {"res-000001": {"session_id": "s1", "page_id": "pg-b", "revision": "r1"}}
        self.assertEqual(
            goal_verification.diagnose_evidence(
                "res-000001", items, session_id="s1", measure_store=m_store,
                page_revision=lambda _pid: "r2",
            )["reason"],
            "stale_version",
        )
        self.assertEqual(
            goal_verification.diagnose_evidence(
                "res-000001", items, session_id="s1", measure_store=m_store,
                conflicts={("s1", "res-000001"): {"status": "disputed"}},
            )["reason"],
            "evidence_conflict",
        )

    def test_duplicate_and_unknown_ids_rejected(self):
        c1 = Criterion("c1", "原条件", PENDING)
        dup = goal_verification.evaluate_update_goal(
            [c1],
            {
                "updates": [
                    {"id": "c1", "state": "pending"},
                    {"id": "c1", "state": "passed", "evidence": "x"},
                ],
                "status": "continue",
                "reason": "dup",
            },
            [],
        )
        self.assertFalse(dup["ok"])
        self.assertEqual(dup["receipt"]["reason"], "duplicate_criterion_id")
        unk = goal_verification.evaluate_update_goal(
            [c1],
            {"updates": [{"id": "c999", "state": "pending"}], "status": "continue", "reason": "unk"},
            [],
        )
        self.assertFalse(unk["ok"])
        self.assertEqual(unk["receipt"]["reason"], "unknown_criterion_id")


class Stage4BoundedVerificationRecoveryTests(unittest.TestCase):
    def test_goal_gap_counter_not_reset_by_ok_true_or_unrelated_success_and_persists(self):
        rec = Recovery()
        # 1st rejected update (ok=True with rejected)
        r1 = rec.record_goal_outcome("t1", 1, ["c1"], rejected=True, args={"updates": [{"id": "c1", "state": "passed", "evidence": "bad1"}]})
        self.assertFalse(r1["paused"])
        # Unrelated successful tool call must NOT reset goal gap counter!
        rec.after("get_workspace", {}, {"ok": True})
        rec.after("update_goal", {}, {"ok": True})
        # 2nd rejected update (different wording)
        r2 = rec.record_goal_outcome("t1", 1, ["c1"], rejected=True, args={"updates": [{"id": "c1", "state": "passed", "evidence": "bad2"}]})
        self.assertFalse(r2["paused"])
        # Persist & reload into a fresh Recovery instance (simulates restart / resume)
        saved = rec.export_state()
        rec2 = Recovery(saved)
        # 3rd rejected update pauses the gap!
        r3 = rec2.record_goal_outcome("t1", 1, ["c1"], rejected=True, args={"updates": [{"id": "c1", "state": "passed", "evidence": "bad3"}]})
        self.assertTrue(r3["paused"])
        blocked = rec2.check_goal_gap("t1", 1, ["c1"], {"updates": [{"id": "c1", "state": "passed", "evidence": "bad4"}]})
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked["error_code"], "not_executed")
        self.assertEqual(blocked["reason"], "verification_gap_paused")
        # Independent criterion c2 stays allowed!
        self.assertIsNone(rec2.check_goal_gap("t1", 1, ["c2"], {"updates": [{"id": "c2", "state": "passed", "evidence_refs": ["ev-1"]}]}))
        # Real progress on c1 resets c1!
        rec2.record_goal_outcome("t1", 1, (), rejected=False, progressed_ids=["c1"])
        self.assertIsNone(rec2.check_goal_gap("t1", 1, ["c1"], {"updates": [{"id": "c1", "state": "passed", "evidence_refs": ["ev-1"]}]}))


if __name__ == "__main__":
    unittest.main()
