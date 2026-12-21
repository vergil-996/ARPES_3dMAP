# -*- coding: utf-8 -*-
"""Stage 0 end-to-end harness reproduction & regression suite.

Drives the real ``ChatController.send -> hold_batch -> _continue_batch ->
settle -> _finish_reply`` pipeline (plus ``_handle_error``, text "继续",
button ``restore_continue()``, and controller restart) with scripted model
responses, synthetic workspace/export stubs, and isolated temp sessions.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Tuple

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from bandscope.builtin.agent import (
    goal_verification,
    operation_history,
    requirements,
    sessions as sessions_module,
)
from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.deepseek import Settings
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.task_state import (
    BLOCKED,
    DONE,
    PAUSED,
    RUNNING,
    Criterion,
    TaskRecord,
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


class _FakeProviderStore:
    def __init__(self, provider: Provider) -> None:
        self.provider = provider

    def list(self):
        return [self.provider], self.provider.id

    def get(self, provider_id):
        return self.provider if provider_id == self.provider.id else None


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


def _check_payload(
    task_id: str,
    scope_version: int = 1,
    deliverables: Optional[List[Dict[str, Any]]] = None,
    goal: str = "完成两项指定分析并说明结果",
) -> Dict[str, Any]:
    return {
        "task_id": task_id,
        "scope_version": scope_version,
        "goal": goal,
        "target": "pg-1",
        "constraints": ["保留原始页面"],
        "deliverables": deliverables if deliverables is not None else [
            {"id": "d1", "text": "生成结果页 A", "kind": "result", "target": "pg-r1"},
            {"id": "d2", "text": "说明两项结果差异", "kind": "explanation"},
        ],
        "completion_basis": "工具回执确认且说明完整",
        "key_choices": [],
        "ready": True,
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
        requests.append({"messages_len": len(body.get("messages") or [])})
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
    """End-to-end tests covering all 4 reproduced defects across real ChatController."""

    def test_extra_export_skipped_across_levels_and_directories(self):
        """Out-of-scope export must never pop cards, dispatch, or write — even when authorized & dir exists."""
        for level in ("ask", "auto", "always"):
            for with_dir in (False, True):
                with self.subTest(level=level, with_dir=with_dir), tempfile.TemporaryDirectory() as tmp_s:
                    tmp = Path(tmp_s)
                    exp_dir = (tmp / "exports") if with_dir else None
                    if exp_dir is not None:
                        exp_dir.mkdir()
                    ctrl, rt, _ws, exp, queue, reqs = _make_harness(tmp, level=level, export_dir=exp_dir)
                    try:
                        def step1(_body):
                            tid = ctrl.task.id if ctrl.task else ""
                            return _resp(calls=[
                                ("c-chk", "check_requirements", _check_payload(
                                    tid, 1,
                                    deliverables=[{"id": "d2", "text": "说明两项结果差异", "kind": "explanation"}],
                                )),
                                ("c-exp", "export_1d", {
                                    "page_id": "pg-r1", "kind": "data", "fmt": "csv",
                                    "filename": "unwanted.csv", "request_id": "req-unwanted",
                                }),
                            ])
                        queue[:] = [step1, _resp("已跳过未要求的导出，主任务完成。")]
                        res = ctrl.send("请帮我查看当前结果并说明差异，不要导出。")
                        _pump(ctrl)
                        trace = _trace_summary(ctrl, exp, reqs)
                        self.assertTrue(res.get("ok"), trace)
                        self.assertEqual(len(exp.calls), 0, trace)
                        self.assertEqual(trace["open_cards"], [], trace)
                        self.assertNotIn("not_authorized", [t["error_code"] for t in trace["tool_calls"]], trace)
                        self.assertEqual(ctrl.last_error, "", trace)
                        self.assertEqual(ctrl.state, "idle", trace)
                        exp_tool = next(t for t in trace["tool_calls"] if t["name"] == "export_1d")
                        self.assertEqual(exp_tool["error_code"], "skipped", trace)
                        self.assertEqual(exp_tool["executed"], False, trace)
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
                    def step1(_body):
                        tid = ctrl.task.id if ctrl.task else ""
                        return _resp(calls=[
                            ("c-chk", "check_requirements", _check_payload(
                                tid, 1,
                                deliverables=[
                                    {"id": "d-exp", "text": "导出结果 CSV", "kind": "export", "target": "out.csv"},
                                ],
                                goal="导出结果 A 为 out.csv",
                            )),
                            ("c-exp", "export_1d", {
                                "page_id": "pg-r1", "kind": "data", "fmt": "csv",
                                "filename": "out.csv", "request_id": "req-exp-1",
                            }),
                        ])
                    queue[:] = [step1, _resp("已导出 out.csv。")]
                    ctrl.send("请把结果 A 导出为 out.csv。")
                    _pump(ctrl)
                    if level in ("ask", "auto"):
                        # First a permission card must appear for export_1d.
                        perm_cards = [c for c in ctrl.cards.values() if c.get("kind") == "permission" and c.get("status") == "open"]
                        self.assertEqual(len(perm_cards), 1, _trace_summary(ctrl, exp, reqs))
                        self.assertEqual(perm_cards[0].get("tool"), "export_1d")
                        self.assertEqual(len(exp.calls), 0)
                        ctrl.approve_permission(perm_cards[0]["card_id"])
                        _pump(ctrl)
                    # Now a directory precondition card must appear (no model polling, zero writes).
                    reqs_at_wait = len(reqs)
                    dir_cards = [
                        c for c in ctrl.cards.values()
                        if c.get("kind") == "choice" and c.get("family") == "precondition" and c.get("status") == "open"
                    ]
                    self.assertEqual(len(dir_cards), 1, _trace_summary(ctrl, exp, reqs))
                    self.assertEqual(len(exp.calls), 0)
                    # Sending "继续" while card is open keeps the same task and locates the open card.
                    tid_before = ctrl.task.id
                    cont = ctrl.send("继续")
                    _pump(ctrl)
                    self.assertEqual(ctrl.task.id, tid_before)
                    self.assertEqual(len(reqs), reqs_at_wait)
                    self.assertEqual(len(exp.calls), 0)
                    self.assertTrue(cont.get("ok"), cont)
                    # Selecting a valid directory automatically resumes the original call and writes once.
                    resolve_res = ctrl.resolve_precondition(dir_cards[0]["card_id"], "select", path=str(chosen_dir))
                    _pump(ctrl)
                    self.assertTrue(resolve_res.get("ok"), resolve_res)
                    self.assertEqual(len(exp.calls), 1, _trace_summary(ctrl, exp, reqs))
                    self.assertTrue((chosen_dir / "out.csv").is_file())
                    self.assertEqual(ctrl.state, "idle", _trace_summary(ctrl, exp, reqs))
                    # Duplicate click must NOT write a second time.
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
                        "op_id": "op-1", "tool": "create_result", "logical_key": "lk-1",
                        "args_digest": "ad-1", "scope": 1, "state": "applied",
                        "artifacts": ["pg-r1"], "target": {"page_id": "pg-r1"},
                    }],
                    usage={
                        "scope_version": 1,
                        "requirement_check": _check_payload("task-orig-1234", 1, deliverables=[
                            {"id": "d1", "text": "创建结果 A", "kind": "result", "target": "pg-r1"},
                        ]),
                    },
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

    def test_update_goal_repeated_rejections_bounded_with_interleaved_reads(self):
        """Repeated criteria_narrowed or rejected-evidence updates stop after 3 no-progress submissions."""
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            ctrl, rt, _ws, exp, queue, reqs = _make_harness(tmp, level="always", export_dir=None)
            try:
                ctrl.set_builtin("goal")
                # Turn 1: register criteria c1 and c2.
                queue.append(_resp(calls=[
                    ("g0", "update_goal", {
                        "criteria": [
                            {"id": "c1", "text": "结果 A 已确认", "state": "pending", "evidence": ""},
                            {"id": "c2", "text": "结果 B 已确认", "state": "pending", "evidence": ""},
                        ],
                        "status": "continue",
                        "reason": "登记验收条件",
                    }),
                ]))
                # Next 6 responses keep sending narrowed criteria interleaved with get_workspace success.
                for i in range(1, 7):
                    queue.append(_resp(calls=[
                        (f"r-{i}", "get_workspace", {}),
                        (f"g-{i}", "update_goal", {
                            "criteria": [
                                {"id": "c1", "text": f"缩减后的条件 {i}", "state": "passed", "evidence": "done"},
                            ],
                            "status": "complete",
                            "reason": "try close",
                        }),
                    ]))
                queue.append(_resp("已暂停，无法反复提交无效验收更新。"))
                ctrl.send("/goal 确认结果 A 和 B")
                _pump(ctrl)
                g_calls = [
                    e for e in ctrl.session.entries
                    if isinstance(e, Mapping) and e.get("kind") == "tool" and e.get("name") == "update_goal"
                ]
                # Initial registration (1) + at most 3 rejected narrowing attempts (3) = <= 4 actual evaluations,
                # and never an unbounded 11+8 sequence!
                narrowed = [
                    e for e in g_calls
                    if (e.get("result") or {}).get("error_code") == "criteria_narrowed"
                ]
                self.assertLessEqual(len(narrowed), 3, _trace_summary(ctrl, exp, reqs))
            finally:
                ctrl.close()
                rt.close()


if __name__ == "__main__":
    unittest.main()
