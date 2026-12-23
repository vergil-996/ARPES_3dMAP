# -*- coding: utf-8 -*-
"""End-to-end controller reproduction & regression suite.

Drives the real ``ChatController.send -> hold_batch -> _continue_batch ->
settle -> _finish_reply`` pipeline (plus ``_handle_error``, text "继续",
button ``restore_continue()``, and controller restart) with scripted model
responses, synthetic workspace/export stubs, and isolated temp sessions.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Tuple

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.task_state import (
    BLOCKED,
    DONE,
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


class _FakeWorkspace:
    def __init__(self) -> None:
        self.sources = [SimpleNamespace(source_id="src-1", display_name="Synthetic")]
        self.pages: Dict[str, Any] = {
            "pg-1": SimpleNamespace(
                page_id="pg-1", source_id="src-1", title="Main",
                page_kind="builtin:home", state_version=1, provenance={},
            ),
            "pg-r1": SimpleNamespace(
                page_id="pg-r1", source_id="src-1", title="Result A",
                page_kind="builtin:edc", state_version=1,
                provenance={"parent_page_id": "pg-1"},
            ),
            "pg-r2": SimpleNamespace(
                page_id="pg-r2", source_id="src-1", title="Result B",
                page_kind="builtin:edc", state_version=1,
                provenance={"parent_page_id": "pg-1"},
            ),
        }
        self.views = [
            SimpleNamespace(view_id="v-1", source_id="src-1", page_id="pg-1", view_state="active", is_focused=True)
        ]

    def list_sources(self):
        return list(self.sources)

    def list_pages(self, source_id=None):
        if source_id:
            return [p for p in self.pages.values() if p.source_id == source_id]
        return list(self.pages.values())

    def list_views(self):
        return list(self.views)

    def get_page(self, page_id):
        return self.pages.get(str(page_id))

    def active_view(self):
        return self.views[0]

    def active_page(self):
        return self.pages["pg-1"]


class _FakeExportService:
    def __init__(self) -> None:
        self.calls: List[Tuple[str, str, str]] = []

    def list_formats(self, _page_id: str):
        return ["csv", "json"]

    def export_page(self, page_id: str, fmt: str, target_path: str, overwrite: bool = False):
        self.calls.append((page_id, fmt, Path(target_path).name))
        target = Path(target_path)
        if target.exists() and not overwrite:
            return {"ok": False, "error_code": "file_exists", "message": "exists"}
        target.write_text(f"page,fmt\n{page_id},{fmt}\n", encoding="utf-8")
        return {"ok": True, "filename": target.name, "fmt": fmt, "page_id": page_id, "summary": f"已导出 {target.name}"}


def _resp(content: str = "", calls: Optional[List[Tuple[str, str, Dict[str, Any]]]] = None, finish: Optional[str] = None):
    msg: Dict[str, Any] = {"role": "assistant", "content": content}
    if calls:
        msg["tool_calls"] = [
            {
                "id": cid,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }
            for cid, name, args in calls
        ]
    return {
        "choices": [{"message": msg, "finish_reason": finish or ("tool_calls" if calls else "stop")}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
    }


def _make_harness(tmp: Path, *, level: str = "ask", export_dir: Optional[Path] = None):
    ws = _FakeWorkspace()
    exp = _FakeExportService()
    runtime = AgentRuntime(
        _FakeCtx(tmp / "agent-data"),
        workspace=ws,
        export=exp,
        session_root=tmp / "sessions",
    )
    runtime.auth.set_level(level)
    if export_dir is not None:
        runtime.set_export_directory(str(export_dir))
    provider = Provider("1" * 16, "offline", "http://localhost", "deepseek-chat", "sk-test")
    runtime.config.save(provider)
    runtime.config.set_active(provider.id)
    if export_dir is not None:
        runtime.config.directory = str(export_dir)
    queue: List[Any] = []
    requests: List[Dict[str, Any]] = []

    def transport(_settings, body, _timeout, on_delta=None, **_kw):
        requests.append({"messages_len": len(body.get("messages") or []), "messages": list(body.get("messages") or [])})
        if not queue:
            return _resp("已完成当前说明。")
        item = queue.pop(0)
        return item(body) if callable(item) else item

    controller = ChatController(runtime, config=runtime.config, transport=transport)
    runtime.toggle_source(controller.session_id, "src-1", True)
    return controller, runtime, ws, exp, queue, requests


def _pump(ctrl: ChatController, max_ticks: int = 80) -> None:
    for _ in range(max_ticks):
        ctrl.tick()
        if ctrl.state in ("idle", "error", "paused", "waiting_permission", "waiting_question", "waiting_plan", "waiting_precondition"):
            return
        if ctrl._worker is not None:
            ctrl._worker.join(timeout=2.0)
        deferred = getattr(ctrl, "_deferred", None)
        if isinstance(deferred, dict) and deferred.get("handle") is not None:
            try:
                deferred["handle"].wait(timeout=2.0)
            except Exception:
                pass
        read_batch = getattr(ctrl, "_read_batch", None)
        if isinstance(read_batch, dict):
            for entry in (read_batch.get("handles") or read_batch.get("jobs") or ()):
                handle = entry.get("handle") if isinstance(entry, Mapping) else entry
                if handle is not None and hasattr(handle, "wait"):
                    try:
                        handle.wait(timeout=2.0)
                    except Exception:
                        pass
            time.sleep(0.01)
        elif ctrl.state == "waiting_background":
            time.sleep(0.02)
        ctrl.tick()
        if ctrl.state in ("idle", "error", "paused", "waiting_permission", "waiting_question", "waiting_plan", "waiting_precondition"):
            return


def _trace_summary(controller: ChatController, exp: _FakeExportService, requests: List[Dict[str, Any]]) -> Dict[str, Any]:
    task = controller.task
    tool_entries = [e for e in (controller.session.entries or []) if isinstance(e, Mapping) and e.get("kind") == "tool"]
    return {
        "task_id": task.id if task else "",
        "task_state": task.state if task else "",
        "scope_version": task.scope_version if task else 0,
        "stop_code": task.stop_code if task else "",
        "controller_state": controller.state,
        "last_error": controller.last_error,
        "model_requests": len(requests),
        "export_writes": len(exp.calls),
        "tool_calls": [
            {
                "name": e.get("name"),
                "ok": (e.get("result") or {}).get("ok"),
                "error_code": (e.get("result") or {}).get("error_code"),
                "reason": (e.get("result") or {}).get("reason"),
                "executed": (e.get("result") or {}).get("executed"),
            }
            for e in tool_entries
        ],
        "open_cards": [
            {"kind": c.get("kind"), "family": c.get("family"), "status": c.get("status")}
            for c in controller.cards.values()
            if isinstance(c, Mapping) and c.get("status") == "open"
        ],
    }


class HarnessFollowupReproTests(unittest.TestCase):
    """End-to-end tests covering export authorization/precondition, task resume, and goal updates."""

    def test_export_in_ask_mode_declined_writes_nothing_and_finishes_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            exp_dir = tmp / "exports"
            exp_dir.mkdir()
            ctrl, rt, _ws, exp, queue, reqs = _make_harness(tmp, level="ask", export_dir=exp_dir)
            try:
                queue[:] = [
                    _resp(calls=[(
                        "c-exp", "export_1d", {
                            "page_id": "pg-r1", "kind": "data", "fmt": "csv",
                            "filename": "unwanted.csv", "request_id": "req-unwanted",
                        },
                    )]),
                    _resp("已取消导出，保留当前结果。"),
                ]
                res = ctrl.send("尝试导出")
                _pump(ctrl)
                self.assertTrue(res.get("ok"))
                perm_cards = [c for c in ctrl.cards.values() if c.get("kind") == "permission" and c.get("status") == "open"]
                self.assertEqual(len(perm_cards), 1, _trace_summary(ctrl, exp, reqs))
                ctrl.decline_permission(perm_cards[0]["card_id"])
                _pump(ctrl)
                self.assertEqual(len(exp.calls), 0)
                self.assertEqual(ctrl.state, "idle", _trace_summary(ctrl, exp, reqs))
                self.assertEqual(ctrl.last_error, "")
            finally:
                ctrl.close()
                rt.close()

    def test_required_export_missing_directory_shows_card_and_resumes_once(self):
        """User-requested export with missing directory prompts permission (ask/auto) then dir card, writes once."""
        for level in ("ask", "auto", "always"):
            with self.subTest(level=level), tempfile.TemporaryDirectory() as tmp_s:
                tmp = Path(tmp_s)
                chosen_dir = tmp / "chosen"
                chosen_dir.mkdir()
                ctrl, rt, _ws, exp, queue, reqs = _make_harness(tmp, level=level, export_dir=None)
                try:
                    queue[:] = [
                        _resp(calls=[(
                            "c-exp", "export_1d", {
                                "page_id": "pg-r1", "kind": "data", "fmt": "csv",
                                "filename": "out.csv", "request_id": "req-exp-1",
                            },
                        )]),
                        _resp("已导出 out.csv。"),
                    ]
                    ctrl.send("请把结果 A 导出为 out.csv。")
                    _pump(ctrl)
                    if level in ("ask", "auto"):
                        perm_cards = [c for c in ctrl.cards.values() if c.get("kind") == "permission" and c.get("status") == "open"]
                        self.assertEqual(len(perm_cards), 1, _trace_summary(ctrl, exp, reqs))
                        self.assertEqual(perm_cards[0].get("tool"), "export_1d")
                        self.assertEqual(len(exp.calls), 0)
                        ctrl.approve_permission(perm_cards[0]["card_id"])
                        _pump(ctrl)
                    reqs_at_wait = len(reqs)
                    dir_cards = [
                        c for c in ctrl.cards.values()
                        if c.get("kind") == "choice" and c.get("family") == "precondition" and c.get("status") == "open"
                    ]
                    self.assertEqual(len(dir_cards), 1, _trace_summary(ctrl, exp, reqs))
                    self.assertEqual(len(exp.calls), 0)
                    tid_before = ctrl.task.id
                    cont = ctrl.send("继续")
                    _pump(ctrl)
                    self.assertEqual(ctrl.task.id, tid_before)
                    self.assertEqual(len(reqs), reqs_at_wait)
                    self.assertEqual(len(exp.calls), 0)
                    self.assertTrue(cont.get("ok"), cont)
                    resolve_res = ctrl.resolve_precondition(dir_cards[0]["card_id"], "select", path=str(chosen_dir))
                    _pump(ctrl)
                    self.assertTrue(resolve_res.get("ok"), resolve_res)
                    self.assertEqual(len(exp.calls), 1, _trace_summary(ctrl, exp, reqs))
                    self.assertTrue((chosen_dir / "out.csv").is_file())
                    self.assertEqual(ctrl.state, "idle", _trace_summary(ctrl, exp, reqs))
                    dup = ctrl.resolve_precondition(dir_cards[0]["card_id"], "select", path=str(chosen_dir))
                    self.assertFalse(dup.get("ok"))
                    self.assertEqual(len(exp.calls), 1)
                finally:
                    ctrl.close()
                    rt.close()

    def test_blocked_task_text_continue_preserves_task_identity_and_history(self):
        """Text '继续' on a BLOCKED task must NOT spawn a new task_id or discard deliverables/evidence/ops."""
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            ctrl, rt, _ws, exp, queue, reqs = _make_harness(tmp, level="always", export_dir=None)
            try:
                original_task = TaskRecord(
                    id="task-orig-1234",
                    session_id=ctrl.session_id,
                    work_mode="analysis",
                    goal="保留原任务并继续核验",
                    scope_version=1,
                    state=BLOCKED,
                    stop_code="not_authorized",
                    reason="权限校验未通过",
                    deliverables=[{"id": "d1", "text": "创建结果 A", "kind": "result", "target": "pg-r1"}],
                    criteria=[Criterion("c1", "结果 A 已创建", "pending")],
                    evidence=[{"tool": "create_result", "facts": {"page_id": "pg-r1", "page_registered": True}, "refs": ["pg-r1"], "scope": 1}],
                    operations=[{
                        "op_id": "op-1", "tool": "create_result",
                        "args_digest": "ad-1", "scope": 1, "state": "applied",
                        "artifacts": ["pg-r1"], "target": {"page_id": "pg-r1"},
                    }],
                    usage={"scope_version": 1, "requirement_check": {"goal": "legacy"}},
                )
                ctrl.task = original_task
                ctrl.session.task = original_task.to_dict()
                ctrl._save_session()
                queue[:] = [_resp("已保留原任务和已有结果 pg-r1。")]
                ctrl.send("继续")
                _pump(ctrl)
                self.assertEqual(ctrl.task.id, "task-orig-1234", _trace_summary(ctrl, exp, reqs))
                self.assertTrue(ctrl.task.deliverables)
                self.assertTrue(ctrl.task.operations)
                self.assertTrue(ctrl.task.evidence)
            finally:
                ctrl.close()
                rt.close()

    def test_update_goal_completes_cleanly_without_rejection_loops(self):
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            ctrl, rt, _ws, exp, queue, reqs = _make_harness(tmp, level="always", export_dir=None)
            try:
                ctrl.set_builtin("goal")
                queue[:] = [
                    _resp(calls=[("d1", "describe_page", {"page_id": "pg-r1"})]),
                    _resp(calls=[(
                        "g1", "update_goal", {
                            "criteria": [
                                {"id": "c1", "text": "结果 A 已确认", "state": "passed", "evidence": "pg-r1"},
                                {"id": "c2", "text": "结果 B 已确认", "state": "passed", "evidence": "pg-r2"},
                            ],
                            "status": "complete",
                            "reason": "两项均已核对完成",
                        },
                    )]),
                    _resp("结果 A 与 B 均已核对完成。"),
                ]
                ctrl.send("/goal 确认结果 A 和 B")
                _pump(ctrl)
                self.assertEqual(ctrl.state, "idle", _trace_summary(ctrl, exp, reqs))
                self.assertEqual(ctrl.task.state, DONE, _trace_summary(ctrl, exp, reqs))
                goal_card = next(c for c in ctrl.cards.values() if c.get("kind") == "goal")
                self.assertEqual(goal_card["status"], "complete")
                self.assertEqual([c["state"] for c in goal_card["criteria"]], ["passed", "passed"])
                self.assertTrue(goal_card.get("artifacts"))
            finally:
                ctrl.close()
                rt.close()


if __name__ == "__main__":
    unittest.main()
