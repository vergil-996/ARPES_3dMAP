# -*- coding: utf-8 -*-
"""Phase 4A acceptance tests: card_flow, goal_verification, tool_dispatch (A1–A4)."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from bandscope.builtin.agent import card_flow, goal_verification, tool_dispatch
from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.task_state import PASSED, PENDING, Criterion, TaskRecord
from bandscope.builtin.agent.tools import Rejected
from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass, AuthorizationLevel
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.services import WorkspaceReceipt


def _fake_model_reply(content="", tool_calls=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {"choices": [{"message": msg, "finish_reason": "tool_calls" if tool_calls else "stop"}]}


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


def _make_runtime(tmp: Path, *, level: AuthorizationLevel = AuthorizationLevel.AUTO):
    rt = AgentRuntime(
        _FakeCtx(tmp / "agent-data"),
        session_root=tmp / "sessions",
    )
    rt.set_authorization_level(level)
    return rt


class CardFlowUnitTests(unittest.TestCase):
    """A1: pure card_flow decision rules."""

    def test_a1_question_supplement_and_validation(self):
        card = card_flow.build_question_card("c1", [{
            "id": "q1",
            "prompt": "选一个轴",
            "selection": "single",
            "allow_text": False,
            "options": [{"id": "E", "label": "E"}, {"id": "X", "label": "X"}],
        }])
        held = {"call_id": "c1", "name": "ask_user", "args": {}, "card_id": card["card_id"]}
        bad = card_flow.decide_answer_question(card, held, card["card_id"], {"q1": "free-text"})
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["receipt"]["error_code"], "invalid_arguments")

        ok = card_flow.decide_answer_question(
            card, held, card["card_id"], {"q1": "E"}, supplement="按能量轴处理"
        )
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["receipt"]["answers"], {"q1": ["E"]})
        self.assertEqual(ok["receipt"]["supplement"], "按能量轴处理")

    def test_a1_plan_edit_rejects_stale_version(self):
        plan, card = card_flow.build_plan_card("c1", {"goal": "g", "steps": []}, [])
        held = {"call_id": "c1", "name": "present_plan", "args": {}, "card_id": card["card_id"]}
        edited = card_flow.decide_plan_action(card, held, card["card_id"], 1, "edit", edits={"goal": "g2"})
        self.assertTrue(edited["ok"])
        self.assertEqual(edited["version"], 2)
        card.update(edited["card_updates"])
        stale = card_flow.decide_plan_action(card, held, card["card_id"], 1, "approve")
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["receipt"]["error_code"], "stale_plan")
        approved = card_flow.decide_plan_action(card, held, card["card_id"], 2, "approve")
        self.assertTrue(approved["ok"])
        self.assertEqual(approved["action"], "approve")

    def test_a1_permission_double_click_and_revoke(self):
        card = card_flow.build_permission_card("c1", "export_1d", {"a": 1}, {"message": "confirm"})
        held = {"call_id": "c1", "name": "export_1d", "args": {"a": 1}, "card_id": card["card_id"]}
        revoked = card_flow.decide_approve_permission(card, held, card["card_id"], config_valid=False)
        self.assertFalse(revoked["ok"])
        self.assertEqual(revoked["receipt"]["error_code"], "revoked")
        first = card_flow.decide_approve_permission(card, held, card["card_id"], config_valid=True)
        self.assertTrue(first["ok"])
        card.update(first["card_updates"])
        second = card_flow.decide_approve_permission(card, held, card["card_id"], config_valid=True)
        self.assertFalse(second["ok"])
        self.assertEqual(second["receipt"]["error_code"], "not_found")

    def test_a1_conflict_and_skill_and_plugin_cards(self):
        card, hold = card_flow.build_conflict_card("c1", "operate_control", {"x": 1}, {
            "conflict_action": "pause_ask", "message": "conflict"
        })
        self.assertEqual(card_flow.conflict_option_from_text("等待另一个会话", "pause_ask"), "wait")
        resolved = card_flow.decide_conflict_resolution(hold, card["card_id"], "跳过")
        self.assertTrue(resolved["ok"])
        self.assertEqual(resolved["choice"], "skip")
        self.assertEqual(resolved["receipt"]["error_code"], "skipped")

        pcard = {"kind": "plugin", "project_id": "demo", "project": {"digest": "abc"}}
        blocked = card_flow.decide_plugin_action(pcard, "install")
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked["receipt"]["requires_ui_confirm"])
        allowed = card_flow.decide_plugin_action(pcard, "reload")
        self.assertTrue(allowed["ok"])
        self.assertEqual(allowed["args"]["confirmed_content_sha256"], "abc")

        scard = card_flow.build_skill_card({"name": "S", "summary": "sum", "body": "b"})
        save = card_flow.decide_skill_action(scard, "save", {"name": "S2"})
        self.assertTrue(save["ok"])
        self.assertEqual(save["name"], "S2")
        bad_replace = card_flow.decide_skill_action(scard, "replace", {})
        self.assertFalse(bad_replace["ok"])
        cancel = card_flow.decide_skill_action(scard, "cancel", {})
        self.assertTrue(cancel["ok"])
        self.assertEqual(cancel["card_updates"]["status"], "cancelled")


class GoalVerificationUnitTests(unittest.TestCase):
    """A2: pure goal_verification rules including disputes and kept values."""

    def test_a2_artifact_verification_and_dispute_downgrade(self):
        entries = [{
            "kind": "tool",
            "turn": 1,
            "name": "commit_result",
            "result": {"ok": True, "result_page_id": "p-missing", "result_id": "res-abcdef123456"},
        }]
        report = goal_verification.verify_turn_outcomes(
            entries,
            turn_id=1,
            session_id="s1",
            get_page=lambda _pid: None,
            unresolved_conflicts_for=lambda _sid, rids: [
                {"result_id": rids[0], "review_id": "rev-111122223333", "status": "inconclusive",
                 "signal_mean": 1.0, "control_mean": 0.9, "delta_mean": 0.1}
            ],
        )
        self.assertFalse(report["verified"])
        self.assertEqual(report["mismatches"][0]["kind"], "page_missing")
        self.assertEqual(len(report["disputes"]), 1)

        # Self-asserted text rejected
        items = [{"tool": "measure", "facts": {"result_id": "res-abcdef123456"}, "refs": ["res-abcdef123456"]}]
        self.assertFalse(goal_verification.evidence_supported("已完成", items))
        # Disputed result_id rejected even when present in measure_store (kept numeric value)
        c_list = [Criterion("k1", "check", PASSED, "res-abcdef123456")]
        updated, downgraded = goal_verification.evaluate_goal_reply_criteria(
            c_list,
            items,
            verification={"mismatches": [], "disputes": report["disputes"]},
            session_id="s1",
            measure_store={"res-abcdef123456": {"session_id": "s1", "page_id": "p1", "revision": "r1"}},
            conflicts={("s1", "res-abcdef123456"): {"status": "inconclusive"}},
        )
        self.assertEqual(updated[0].state, PENDING)
        self.assertEqual(downgraded[0]["reason"], "review_dispute")

    def test_a2_update_goal_rejects_narrowing(self):
        old = [Criterion("k1", "must measure peak", PENDING, "")]
        res = goal_verification.evaluate_update_goal(old, {"criteria": []}, [])
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "criteria_narrowed")


class ToolDispatchIsolationTests(unittest.TestCase):
    """A3: explicit CallContext isolation, plugin action resolution, and job ownership."""

    def test_a3_call_context_isolated_across_threads(self):
        seen = {}
        barrier = threading.Barrier(2)

        def worker(tag):
            ctx = tool_dispatch.CallContext(session_id="s-" + tag, caller_id="caller-" + tag, record_call=(tag == "a"))
            with tool_dispatch.call_context_scope(ctx):
                barrier.wait(timeout=5.0)
                seen[tag] = (tool_dispatch.effective_caller_id(), tool_dispatch.current_call_context().record_call)

        t1 = threading.Thread(target=worker, args=("a",))
        t2 = threading.Thread(target=worker, args=("b",))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        self.assertEqual(seen["a"], ("caller-a", True))
        self.assertEqual(seen["b"], ("caller-b", False))

    def test_a3_task_status_and_stop_enforce_session_and_caller(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = _make_runtime(Path(tmp))
            try:
                s1 = rt.create_session("A")
                s2 = rt.create_session("B")
                gate = threading.Event()
                handle = rt.jobs.submit(
                    lambda tok, prog: gate.wait(timeout=5.0),
                    kind="test", heavy=False, session_id=s1.id, caller_id="caller-A",
                )
                # Cross-session blocked
                st_other = rt.execute_tool("task_status", {"task_id": handle.id},
                                           session_id=s2.id, caller_id="caller-A", record_call=False)
                self.assertFalse(st_other["ok"])
                self.assertEqual(st_other["error_code"], "not_authorized")
                stop_other = rt.execute_tool("task_stop", {"task_id": handle.id},
                                             session_id=s2.id, caller_id="caller-A", record_call=False)
                self.assertFalse(stop_other["ok"])
                self.assertEqual(stop_other["error_code"], "not_authorized")
                # Cross-caller blocked
                st_caller = rt.execute_tool("task_status", {"task_id": handle.id},
                                            session_id=s1.id, caller_id="caller-B", record_call=False)
                self.assertFalse(st_caller["ok"])
                self.assertEqual(st_caller["error_code"], "not_authorized")
                # Owner allowed
                st_ok = rt.execute_tool("task_status", {"task_id": handle.id},
                                        session_id=s1.id, caller_id="caller-A", record_call=False)
                self.assertTrue(st_ok["ok"])
                stop_ok = rt.execute_tool("task_stop", {"task_id": handle.id},
                                          session_id=s1.id, caller_id="caller-A", record_call=False)
                self.assertTrue(stop_ok["ok"])
                self.assertTrue(stop_ok["stopped"])
                gate.set()
            finally:
                rt.close()


if __name__ == "__main__":
    unittest.main()
