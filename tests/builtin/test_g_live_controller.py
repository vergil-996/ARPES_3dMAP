"""Concurrent agent tasks with deterministic transports and synthetic snapshots."""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from bandscope.builtin.agent import card_flow, operations
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.jobs import JobRunner
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.tools import Rejected
from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot, ScanAxisSpec


def _change(value, source="s"):
    return "run_plugin_action", {
        "tool_id": "builtin.denoise:sample", "params": {"source_id": source, "value": value},
        "request_id": "req-" + value,
    }


class LiveControllerTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.writes = []
        self.handler = lambda params: {"ok": True}

        def record(params):
            self.writes.append(params["value"])
            return self.handler(params)

        action = AgentToolContribution(
            tool_id="builtin.denoise:sample", title="源级处理", description_plain="处理一个源",
            handler=record, op_class=AuthorizationClass.SENSITIVE,
            parameters_schema={"type": "object", "properties": {
                "source_id": {"type": "string"}, "value": {"type": "string"},
            }, "required": ["source_id", "value"]},
        )
        ctx = SimpleNamespace(data_dir=Path(root), settings_store=lambda: None,
                              contributions=lambda ext: (action,), publish=lambda *_: None)
        sources = [SimpleNamespace(source_id=s, display_name=s) for s in ("s", "other")]
        page = SimpleNamespace(source_id="s", page_id="p", page_kind="builtin:volume3d",
                               state_version=1, title="Sample", provenance={"params": {}})
        workspace = SimpleNamespace(
            list_sources=lambda: sources, list_views=lambda: [], active_view=lambda: None,
            list_pages=lambda source_id=None: [page], active_page=lambda: page,
            get_page=lambda pid: page if pid == "p" else None,
            get_source=lambda sid: next((s for s in sources if s.source_id == sid), None),
        )
        self.rt = AgentRuntime(ctx, workspace=workspace,
                               provider_store=SimpleNamespace(list=lambda: ([], None)))
        self.addCleanup(self.rt.close)
        self.rt.config.set_unsaved(Provider("2" * 16, "fixture", "http://localhost", "offline", ""))
        self.rt.set_authorization_level("auto")
        self.rt.config.set_limits(steps=8)

    def client(self, title):
        session = self.rt.create_session(title, activate=False)
        for source in ("s", "other"):
            self.rt.toggle_source(session.id, source, True)
        return self.rt.controller(session.id)

    def send(self, ctrl, *calls, hold=False, interrupt=False):
        sent = []
        waiting = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def transport(settings, body, timeout, on_delta=None):
            sent.append(body)
            if len(sent) == 1:
                message = {"role": "assistant", "content": "", "tool_calls": [
                    {"id": f"c{i}", "type": "function", "function": {
                        "name": name, "arguments": json.dumps(args, ensure_ascii=False),
                    }} for i, (name, args) in enumerate(calls)
                ]}
                return {"choices": [{"message": message, "finish_reason": "tool_calls"}]}
            waiting.set()
            if interrupt and len(sent) == 2:
                raise Rejected("incomplete_response")
            if hold and not release.wait(6):
                raise TimeoutError("transport not released")
            return {"choices": [{"message": {"role": "assistant", "content": "已收到回执。"},
                                 "finish_reason": "stop"}]}

        ctrl.transport = transport
        self.assertTrue(ctrl.send("请按指定目标进行分析。"))
        if hold:
            self.pump(ctrl, waiting.is_set)
        return sent, release

    def pump(self, ctrl, ready):
        until = time.monotonic() + 4
        while not ready() and time.monotonic() < until:
            ctrl.tick()
            time.sleep(0.002)
        self.assertTrue(ready(), (ctrl.state, ctrl.last_error, ctrl.session.entries[-2:]))

    def waiting_pair(self):
        a, b = self.client("A"), self.client("B")
        _, release = self.send(a, _change("a"), hold=True)
        self.send(b, _change("b"))
        self.assertEqual(b.wait_idle(), "waiting_question", b.session.entries[-1])
        card = next(c for c in b.cards.values() if c.get("family") == "conflict")
        self.assertTrue(b.resolve_conflict(card["card_id"], "wait"))
        self.assertFalse(b.resolve_conflict(card["card_id"], "apply"))
        return a, b, release

    def test_wait_pauses_only_requester_and_completed_claim_is_released(self):
        a, b, release = self.waiting_pair()
        b.tick()
        b.pause()
        c = self.client("C")
        self.send(c, _change("c", "other"))
        self.assertEqual(c.wait_idle(), "idle")
        release.set()
        self.assertEqual(a.wait_idle(), "idle")
        b.tick()
        self.assertEqual(self.writes, ["a", "c"])
        b.resume()
        self.assertEqual(b.wait_idle(), "idle")
        self.assertEqual(self.writes, ["a", "c", "b"])
        stale = self.rt.execute_tool(*_change("late"), session_id=a.session_id, task_id=a.task.id)
        self.assertEqual(stale["error_code"], "task_stopped")
        self.assertEqual(self.writes, ["a", "c", "b"])

    def test_stop_waiter_settles_once_and_never_runs_after_owner_stops(self):
        a, b, _ = self.waiting_pair()
        b.stop()
        a.stop()
        b.tick()
        entries = [e for e in b.session.entries if e.get("kind") == "tool"]
        self.assertEqual([e["result"]["error_code"] for e in entries], ["cancelled"])
        self.assertFalse(entries[0]["result"]["executed"])
        self.assertEqual(self.writes, ["a"])

    def test_failed_wait_probe_is_not_permission_to_write(self):
        a, b, _ = self.waiting_pair()
        a.stop()
        with patch.object(self.rt, "conflict_block", side_effect=RuntimeError("probe")):
            self.assertEqual(b.wait_idle(), "idle")
        self.assertEqual(self.writes, ["a"])
        self.assertEqual(next(e for e in b.session.entries if e.get("kind") == "tool")
                         ["result"]["error_code"], "conflict_check_failed")

    def test_revoke_and_regrant_does_not_wake_an_old_waiter(self):
        a, b, _ = self.waiting_pair()
        self.rt.toggle_source(b.session_id, "s", False)
        self.rt.toggle_source(b.session_id, "s", True)
        a.stop()
        self.assertEqual(b.wait_idle(), "error")
        self.assertEqual(b.last_error, "revoked")
        self.assertEqual(self.writes, ["a"])

    def test_reentrant_stop_and_next_turn_cannot_settle_the_old_call_into_new_history(self):
        ctrl = self.client("replace")
        replacement = []

        def switch(params):
            if params["value"] == "old":
                ctrl.stop()
                requests, _ = self.send(ctrl, _change("new", "other"))
                replacement.append(requests)
            return {"ok": True, "stored": params["value"]}

        self.handler = switch
        self.send(ctrl, _change("old"))
        self.assertEqual(ctrl.wait_idle(), "idle")
        self.assertEqual(self.writes, ["old", "new"])
        self.assertEqual(len(replacement[0]), 2)
        # Both turns used c0. A tool-call ID alone cannot identify a turn.
        replies = [json.loads(msg["content"]) for msg in replacement[0][-1]["messages"]
                   if msg["role"] == "tool" and msg["tool_call_id"] == "c0"]
        self.assertEqual([row["stored"] for row in replies], ["new"])

    def test_failed_turn_releases_source_and_resume_does_not_reapply_unknown_write(self):
        ctrl = self.client("interrupted")
        self.handler = lambda _: {"ok": False, "error_code": "write_unknown", "retryable": False}
        requests, _ = self.send(ctrl, _change("unknown"), interrupt=True)
        self.assertEqual(ctrl.wait_idle(), "error")
        task_id = ctrl.task.id
        self.assertEqual(ctrl.task.operations[-1]["state"], "unknown")
        self.handler = lambda _: {"ok": True}
        other = self.client("other")
        self.send(other, _change("after"))
        self.assertEqual(other.wait_idle(), "idle")
        with patch.object(self.rt, "start_conflict_task", wraps=self.rt.start_conflict_task) as start:
            self.assertTrue(ctrl.restore_continue())
            self.assertEqual(ctrl.wait_idle(), "idle")
            start.assert_called_once_with(ctrl.session_id, task_id)
        self.assertIn("结果不明时不要重复写入", requests[-1]["messages"][-1]["content"])
        self.assertEqual(self.writes, ["unknown", "after"])

    def test_approved_shared_conflict_still_needs_a_separate_explicit_decision(self):
        owner = self.client("owner")
        _, release = self.send(owner, _change("a"), hold=True)
        self.rt.set_authorization_level("ask")
        ctrl = self.client("writer")
        self.send(ctrl, _change("b"))
        self.assertEqual(ctrl.wait_idle(), "waiting_permission")
        permission = next(c for c in ctrl.cards.values() if c["kind"] == "permission")
        ctrl.approve_permission(permission["card_id"])
        self.assertEqual(ctrl.wait_idle(), "waiting_question")
        self.assertEqual(self.writes, ["a"])
        card = next(c for c in ctrl.cards.values() if c.get("family") == "conflict")
        self.assertTrue(ctrl.resolve_conflict(card["card_id"], "apply"))
        self.assertEqual(ctrl.wait_idle(), "idle")
        self.assertEqual(self.writes, ["a", "b"])
        release.set()
        self.assertEqual(owner.wait_idle(), "idle")

    def test_approval_does_not_escape_to_second_session_or_reentrant_click(self):
        self.rt.set_authorization_level("ask")
        a, b = self.client("A"), self.client("B")
        self.send(a, _change("a"))
        self.assertEqual(a.wait_idle(), "waiting_permission")
        card = next(c for c in a.cards.values() if c["kind"] == "permission")
        nested = []

        def on_write(params):
            nested.append(a.approve_permission(card["card_id"]))
            nested.append(self.rt.execute_tool(*_change("b", "other"), session_id=b.session_id))
            return {"ok": True}

        self.handler = on_write
        self.assertTrue(a.approve_permission(card["card_id"])["ok"])
        self.assertEqual(a.wait_idle(), "idle")
        self.assertEqual(self.writes, ["a"])
        self.assertFalse(nested[0]["ok"])
        self.assertTrue(nested[1]["requires_ui_confirm"])

    def test_partial_effect_and_unknown_are_never_turned_into_permission_to_retry(self):
        for code in ("conflict_hold", "write_unknown"):
            with self.subTest(code=code):
                ctrl = self.client(code)
                self.handler = lambda params: {
                    "ok": False, "error_code": code, "conflict_action": "pause_ask",
                    "requires_ui_confirm": True, "partial": code == "conflict_hold",
                }
                self.send(ctrl, _change(code))
                self.assertEqual(ctrl.wait_idle(), "idle")
                self.assertEqual(self.writes.count(code), 1)
                self.assertFalse(any(c.get("status") == "open" for c in ctrl.cards.values()))
                result = next(e["result"] for e in ctrl.session.entries if e.get("kind") == "tool")
                self.assertEqual(result["error_code"], code)

    def test_conflict_text_needs_an_explicit_decision(self):
        self.assertEqual(card_flow.conflict_option_from_text("不要仍然应用", "pause_ask"), "skip")
        self.assertEqual(card_flow.conflict_option_from_text("可以继续其他工作吗？", "ask"), "")
        self.assertEqual(card_flow.conflict_option_from_text("同意替换试用版本", "ask"), "apply")

    def snapshot(self):
        array = np.zeros((2, 2, 3, 4))
        array[:, :, 1, :] = 9
        axes = tuple(AxisSpec(role, role, unit, np.arange(n, dtype=float), True, True)
                     for role, unit, n in (("X", "Å⁻¹", 2), ("Y", "Å⁻¹", 2), ("E", "eV", 3)))
        raw = DataSnapshot(DataScope.SOURCE_RAW, DataKind.VOLUME_4D, "s", array, axes, 1,
                           page_id="p", scan=ScanAxisSpec("time", "T", "fs", np.arange(4.), True, 4),
                           mask=np.ones(array.shape, dtype=bool))
        display = DataSnapshot(DataScope.DISPLAYED_CURRENT, DataKind.VOLUME_3D, "s",
                               array[..., 0], axes, 1, page_id="p")
        self.rt.data = SimpleNamespace(capture_view_data=lambda **kw:
                                       raw if kw.get("scope") == "source_raw" else display)
        return raw

    def test_scans_register_on_controller_thread_and_charge_pinned_frames(self):
        raw = self.snapshot()
        main = threading.get_ident()
        registrations = []
        register = operations.register_deferred_measurement

        def observed(*args, **kwargs):
            registrations.append(threading.get_ident())
            return register(*args, **kwargs)

        for operation in ("scan", "scan_peaks"):
            with self.subTest(operation=operation), patch.object(
                    operations, "register_deferred_measurement", side_effect=observed):
                ctrl = self.client(operation)
                args = {"page_id": "p", "operation": operation}
                if operation == "scan_peaks":
                    args.update(axis="E", units="physical", ranges={"E": [0, 2]},
                                regions=[{"id": "peak", "ranges": {"X": [0, 1]}}])
                self.send(ctrl, ("measure", args))
                self.assertEqual(ctrl.wait_idle(), "idle")
                job, = self.rt.jobs.list(session_id=ctrl.session_id)
                self.assertGreater(job.estimate_bytes, raw.array.nbytes + raw.mask.nbytes)
                result = next(e["result"] for e in ctrl.session.entries if e.get("kind") == "tool")
                self.assertTrue(result["ok"], result)
                self.assertIn(result["result_id"], self.rt._measure_results)
                self.assertIsNone(job.result)
        self.assertEqual(registrations, [main, main])

    def test_stop_after_worker_success_before_delivery_drops_scan_without_registering(self):
        self.snapshot()
        ctrl = self.client("cancel scan")
        self.send(ctrl, ("measure", {"page_id": "p", "operation": "scan"}))
        self.pump(ctrl, lambda: ctrl.state == "waiting_background")
        ctrl.pause()
        job, = self.rt.jobs.list(session_id=ctrl.session_id)
        self.pump(ctrl, job.done)
        self.assertEqual(job.state, "succeeded")
        self.assertFalse(self.rt._measure_results)
        ctrl.stop()
        self.assertFalse(ctrl.paused)
        self.assertIsNone(job._result)
        self.assertIsNone(job._fn)
        ctrl.tick()
        self.assertFalse(self.rt._measure_results)

    def test_approved_measurement_runs_in_worker_and_grants_only_one_call(self):
        self.snapshot()
        self.rt.set_authorization_level("ask")
        ctrl = self.client("single approval")
        workers = []
        compute = operations.compute_deferred_measurement

        def observed(*args, **kwargs):
            workers.append(threading.get_ident())
            return compute(*args, **kwargs)

        call = ("measure", {"page_id": "p", "operation": "stats"})
        with patch.object(operations, "compute_deferred_measurement", side_effect=observed):
            self.send(ctrl, call, call)
            self.assertEqual(ctrl.wait_idle(), "waiting_permission")
            card = next(c for c in ctrl.cards.values() if c["kind"] == "permission")
            self.assertTrue(ctrl.approve_permission(card["card_id"])["ok"])
            self.assertEqual(ctrl.wait_idle(), "waiting_permission")
            self.assertEqual(len(workers), 1)
            self.assertNotEqual(workers[0], threading.get_ident())
            result = next(e["result"] for e in ctrl.session.entries if e.get("kind") == "tool")
            self.assertTrue(result["ok"], result)
            self.assertEqual(len(self.rt._measure_results), 1)
            ctrl.stop()


class JobPayloadTests(unittest.TestCase):
    def test_queued_cancel_and_running_timeout_clear_buffers_before_late_completion(self):
        clock = [0.0]
        jobs = JobRunner(max_heavy=1, clock=lambda: clock[0])
        self.addCleanup(jobs.close)
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow(token, progress):
            started.set()
            release.wait(4)
            return bytearray(256)

        running = jobs.submit(slow, kind="active", heavy=True, timeout=1, estimate_bytes=256)
        self.assertTrue(started.wait(2))
        queued = jobs.submit(slow, kind="queued", heavy=True, estimate_bytes=256)
        self.assertTrue(queued.cancel())
        self.assertIsNone(queued._fn)
        clock[0] = 2.0
        self.assertEqual(jobs.reap(), [running])
        self.assertIsNone(running._fn)
        self.assertEqual(jobs.stats()["running_bytes"], 256)
        release.set()
        deadline = time.monotonic() + 2
        while jobs.stats()["running_bytes"] and time.monotonic() < deadline:
            time.sleep(0.002)
        self.assertEqual(jobs.stats()["running_bytes"], 0)
        self.assertIsNone(running._result)
        self.assertEqual(jobs.drain(), [])
