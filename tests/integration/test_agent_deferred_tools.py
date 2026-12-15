# -*- coding: utf-8 -*-
"""Stage 3B: slow tools leave the UI thread and run on the shared JobRunner.

Uses real windows with synthetic data for data tools and controllable stand-ins
for the plugin project host / numeric session / one-shot phase functions so the
parallelism, cancellation, timeout and late-result rules are deterministic.
"""
import json
import os
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.agent.credentials import Provider, ProviderStore
from bandscope.agent.deepseek import ENDPOINT, MODEL
from bandscope.agent.sessions import SessionStore
from bandscope.app.agent_jobs import JobRunner
from bandscope.app.agent_operations import AgentSession
from bandscope.app.agent_session_host import AgentSessionHost
from bandscope.core.crop_model import CropSelection
from tests.integration.test_agent_task_controller import (
    FakeClock, ScriptedTransport, answer, tool_reply,
)
from tests.support.agent import MemoryStore, isolated_agent
from tests.support.view_recipe import control_window, synthetic_npz

ONESHOT_ARGS = {
    "request_id": "os-1",
    "inputs": [{"name": "curve", "kind": "curve"}],
    "code": "result = 1",
    "outputs": [{"name": "out", "kind": "curve"}],
}


class StagedProjectHost:
    """ProjectHost stand-in exposing the three-phase selftest API."""

    def __init__(self):
        self.slow = False
        self.gate = None
        self.started = threading.Event()
        self.thread_ids = []
        self.prepare_calls = []
        self.finish_calls = []
        self.order = None

    def handlers(self):
        return {"test_project": lambda args: {"ok": True, "summary": "sync handler"}}

    def plugin_handlers(self):
        return {}

    def plugin_actions(self):
        return []

    def prepare_test_project(self, args):
        self.prepare_calls.append(dict(args))
        self.started.clear()
        return None, SimpleNamespace(
            args=dict(args),
            project_id=str(args.get("project_id") or "demo"),
            version="1.0.0",
            digest="digest-1",
            request_id=str(args.get("request_id") or ""),
            base={"project_id": str(args.get("project_id") or "demo"),
                  "version": "1.0.0", "digest": "digest-1"},
            files={"entry.py": b"def run(inputs, params):\n    return {}\n"},
            declaration={"cases": [{"name": "c1"}], "timeout": 5},
            roots=[],
        )

    def run_test_project_cases(self, plan, *, cancel_token=None, progress=None):
        self.thread_ids.append(threading.current_thread().ident)
        if self.order is not None:
            self.order.append("selftest-start")
        self.started.set()
        gate = self.gate
        if self.slow:
            while not cancel_token.cancelled:
                if gate is not None and gate.wait(0.01):
                    break
            if cancel_token.cancelled:
                if self.order is not None:
                    self.order.append("selftest-cancelled")
                return {"samples": [{"sample": "c1", "ok": False, "error_code": "cancelled"}],
                        "ran_any": False, "launch_failed": False, "cancelled": True, "total": 1}
        progress(1.0, "完成")
        if self.order is not None:
            self.order.append("selftest-end")
        return {"samples": [{"sample": "c1", "ok": True}], "ran_any": True,
                "launch_failed": False, "cancelled": False, "total": 1}

    def finish_test_project(self, plan, outcome):
        self.finish_calls.append(dict(outcome))
        base = dict(plan.base)
        if outcome.get("cancelled"):
            return {"ok": False, "error_code": "cancelled", **base, "status": "cancelled",
                    "state": "cancelled", "passed": False, "executed": False,
                    "samples": list(outcome.get("samples") or []), "detail": "测试已取消"}
        return {"ok": True, **base, "status": "passed", "state": "passed", "passed": True,
                "executed": True, "samples": list(outcome.get("samples") or []),
                "detail": "已通过 1/1 个合成测试用例"}


class FakeNumericHandle:
    def __init__(self, task_id="num-task-1", plugin_id="demo"):
        self.task_id = task_id
        self.plugin_id = plugin_id
        self.status = "running"
        self.progress = 0.2
        self.progress_message = "计算中"
        self.receipt = None
        self._done = False

    def done(self):
        return self._done

    def finish(self, receipt):
        self.receipt = receipt
        self.status = "succeeded" if receipt.get("ok") else str(receipt.get("status") or "failed")
        self.progress = 1.0
        self._done = True


class FakeNumericSession:
    def __init__(self, action=None, handle=None):
        self.action = action or {
            "action_id": "plugin:demo:work", "plugin_id": "demo",
            "plugin_action_id": "work", "plugin_version": "1.0",
            "title": "演示", "description": "", "input_kinds": ["map2d"],
            "parameters": [], "output_kind": "map2d", "side_effect": "read_only",
        }
        self.handle = handle or FakeNumericHandle()
        self.describe_calls = []
        self.capture_calls = []
        self.submit_calls = []
        self.cancel_calls = []
        self.status_calls = 0

    def describe_action(self, action_id):
        self.describe_calls.append(action_id)
        return {"ok": True, "action": dict(self.action)}

    def capture_numeric_input(self, plugin_id, kind, **kwargs):
        self.capture_calls.append((plugin_id, kind, dict(kwargs)))
        return SimpleNamespace(kind=kind)

    def submit_numeric_task(self, plugin_id, action_id, inputs, params=None, *,
                            trial=False, timeout=None, request_id="", **kwargs):
        self.submit_calls.append({"plugin_id": plugin_id, "action_id": action_id,
                                  "params": dict(params or {}), "trial": trial,
                                  "timeout": timeout, "request_id": request_id})
        return self.handle

    def numeric_task_status(self, handle):
        self.status_calls += 1
        return {"task_id": handle.task_id, "status": handle.status,
                "done": handle.done(), "progress": handle.progress,
                "message": handle.progress_message}

    def cancel_numeric_task(self, plugin_id, handle):
        self.cancel_calls.append((plugin_id, getattr(handle, "task_id", "")))
        return True


class FakePluginHost:
    def __init__(self, session):
        self.session = session
        self.sync_calls = []

    def handlers(self):
        return {}

    def plugin_handlers(self):
        return {"run_plugin_action": self._sync_run}

    def _sync_run(self, args):
        self.sync_calls.append(dict(args))
        return {"ok": True, "should_not_run": True}

    def plugin_actions(self):
        return ["plugin:demo:work"]


class EmptyProjectHost:
    def handlers(self):
        return {}

    def plugin_handlers(self):
        return {}

    def plugin_actions(self):
        return []


class DeferredHarness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "out"
        self.out.mkdir()
        self.window = control_window()
        self.addCleanup(self.window.close)
        self.source_path = self.root / "source.npz"
        synthetic_npz(self.source_path, seed=1)
        self.assertTrue(self.window.load_data(str(self.source_path)))
        identity = getattr(self.window.core, "source_identity", None)
        if identity is not None and getattr(identity, "future", None) is not None:
            identity.future.result(timeout=20)
        self.source_id = self.window.source_manager.active_id
        self.home_id = self.window.left_workspace.current_spec().page_id
        store = MemoryStore()
        store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "test-key"))
        self.config = isolated_agent(self.window, self.root / "agent", store=store)
        self.config.reload()
        self.config.directory = str(self.out)
        self.transports = {}
        self.events = []
        self.timestamps = []
        self.project_host = StagedProjectHost()
        self.resource_gates = []
        self.host = self._make_host()
        self.addCleanup(self._close_host)

    def _listen(self, event):
        self.events.append(event)
        self.timestamps.append((time.monotonic(), event))

    def _make_host(self, **kwargs):
        return AgentSessionHost(
            self.window, self.config, listener=self._listen,
            transport_factory=lambda sid: self._transport_for(sid),
            clock_factory=lambda sid: FakeClock(),
            project_host=kwargs.get("project_host", self.project_host),
            bridge=kwargs.get("bridge"))

    def _close_host(self):
        for gate in self.resource_gates:
            gate.set()
        try:
            self.host.close()
        except Exception:
            pass

    def _transport_for(self, sid):
        key = str(sid or "")
        transport = self.transports.get(key)
        if transport is not None:
            return transport
        transport = ScriptedTransport()
        self.transports[key] = transport
        return transport

    def new_session(self, transport=None, bind=False):
        sid = uuid.uuid4().hex
        if transport is not None:
            self.transports[sid] = transport
        controller = self.host.controller_for(sid)
        controller.confirm = lambda name, args: True
        controller.approve_image = lambda png, page: True
        controller.set_policy("always")
        self.assertTrue(controller.toggle_source(self.source_id, True))
        controller.set_directory(str(self.out))
        if bind:
            self.assertTrue(controller.set_target(self.source_id, self.home_id))
        return controller, sid

    def tick_until(self, cond, timeout=8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.host.tick()
            self.app.processEvents()
            if cond():
                return True
            time.sleep(0.004)
        return cond()

    def events_for(self, sid, kind=None):
        out = []
        for event in self.events:
            if event.get("session_id") != sid:
                continue
            if kind is not None and event.get("type") != kind:
                continue
            out.append(event)
        return out

    def tool_entries(self, controller, name=None):
        entries = []
        for entry in list(getattr(controller.session, "entries", []) or []):
            if not isinstance(entry, dict) or entry.get("kind") != "tool":
                continue
            if name is not None and entry.get("name") != name:
                continue
            entries.append(entry)
        return entries

    def make_curve_result_page(self):
        selections = self.window.selection_controller.page_selections
        boxes = [CropSelection("3d", ("X", "Y", "E"), (x, x + .5, -1., 1., -.5, .5))
                 for x in (-1., .5)]
        for box in boxes:
            selections.add(self.home_id, box)
        page_id = self.window._create_edc_result_from_selections()
        self.assertIsNotNone(page_id)
        return page_id

    def make_map_result_page(self):
        source = self.window.source_manager.get(self.source_id)
        page = self.window.add_plugin_map_page(
            title="测试二维图",
            source_page_id=self.home_id,
            source_title="测试源",
            data_scope_id=self.window.FULL_SCOPE_ID,
            params={
                "plugin_analysis": {"plugin_id": "fixture", "title": "测试二维图"},
                "map": {
                    "x": [-1.0, 0.0, 1.0], "y": [2.0, 1.0, 0.0, -1.0],
                    "data": [[1.0, 2.0, 3.0, 4.0], [5.0, 6.0, 7.0, 8.0],
                             [9.0, 10.0, 11.0, 12.0]],
                    "xlabel": "k", "ylabel": "E", "value_label": "强度",
                    "value_unit": "counts", "x_unit": "1/A", "y_unit": "eV",
                },
            })
        self.assertIsNotNone(page)
        self.assertIsNotNone(source)
        return page.page_id

    def revision_for(self, page_id):
        session = AgentSession(self.window, [self.source_id], self.out, mode="always")
        try:
            page = session.call("describe_page", {"source_id": self.source_id,
                                                  "page_id": page_id})
            self.assertTrue(page.get("ok"), page)
            return page["revision"], page
        finally:
            session.revoke()

    def start_slow_selftest(self, transport=None):
        self.project_host.slow = True
        gate = threading.Event()
        self.resource_gates.append(gate)
        self.project_host.gate = gate
        controller, sid = self.new_session(transport)
        controller.set_work_mode("authoring")
        controller._oneshot_available_fn = lambda: True
        self.transports[sid].push(tool_reply("test_project", {"project_id": "demo",
                                                               "request_id": "slow-1"}))
        self.assertTrue(controller.send("测试插件"))
        self.assertTrue(self.tick_until(
            lambda: controller.snapshot()["state"] == "waiting_background"
            and self.project_host.started.is_set()
            and controller._deferred is not None))
        return controller, sid, gate


class ParallelDeferredTests(DeferredHarness):
    def test_01_parallel_selftest_a_while_b_receives_reply(self):
        order = []
        self.project_host.order = order
        transport_a = ScriptedTransport()
        controller_a, sid_a, gate = self.start_slow_selftest(transport_a)
        transport_a.push(answer("A 完成"))

        class LoggingTransport(ScriptedTransport):
            def __call__(self, settings, body, timeout, on_delta):
                order.append("b-request-start")
                result = super().__call__(settings, body, timeout, on_delta)
                order.append("b-response")
                return result

        transport_b = LoggingTransport()
        transport_b.push(answer("B 完成"))
        controller_b, sid_b = self.new_session(transport_b)
        self.assertTrue(controller_b.send("任务 B"))
        self.assertTrue(self.tick_until(lambda: controller_b.snapshot()["state"] == "done"))
        # B finished while A is still blocked inside its background selftest.
        self.assertEqual(controller_a.snapshot()["state"], "waiting_background")
        self.assertNotIn("A 完成", json.dumps(controller_a.session.messages, ensure_ascii=False))
        self.assertEqual(order[:3], ["selftest-start", "b-request-start", "b-response"])
        # The selftest ran on a worker thread, not the UI thread.
        self.assertNotIn(threading.main_thread().ident, self.project_host.thread_ids)

        gate.set()
        transport_a.push(answer("A 最终完成"))
        self.assertTrue(self.tick_until(lambda: controller_a.snapshot()["state"] == "done"))
        self.assertEqual(order[-1], "selftest-end")
        receipt = self.tool_entries(controller_a, "test_project")[-1]["result"]
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["status"], "passed")
        self.assertEqual(receipt["project_id"], "demo")
        texts_b = [e.get("text", "") for e in controller_b.session.entries if isinstance(e, dict)]
        texts_a = [e.get("text", "") for e in controller_a.session.entries if isinstance(e, dict)]
        self.assertIn("B 完成", texts_b)
        self.assertNotIn("B 完成", texts_a)
        self.assertNotIn("A 最终完成", texts_b)

    def test_02_stop_a_cancels_only_a_and_settles_cancelled(self):
        transport_a = ScriptedTransport()
        controller_a, sid_a, gate_a = self.start_slow_selftest(transport_a)
        transport_a.push(answer("A 迟到"))

        gate_b = threading.Event()
        self.resource_gates.append(gate_b)
        transport_b = ScriptedTransport()
        transport_b.gate = gate_b
        transport_b.push(answer("B 完成"))
        controller_b, sid_b = self.new_session(transport_b)
        self.assertTrue(controller_b.send("任务 B"))
        self.assertTrue(self.tick_until(lambda: controller_b._request is not None))
        self.assertTrue(controller_a.stop())
        self.assertEqual(controller_a.snapshot()["state"], "stopped")
        handle_a = next(iter(self.host.jobs.list(session_id=sid_a)))
        self.assertEqual(handle_a.state, "cancelled")
        # The in-flight turn was settled with a cancelled receipt.
        cancelled = self.tool_entries(controller_a, "test_project")[-1]["result"]
        self.assertEqual(cancelled["error_code"], "cancelled")
        tool_messages = []
        for message in controller_a.session.messages:
            if isinstance(message, dict) and message.get("role") == "tool":
                try:
                    tool_messages.append(json.loads(message.get("content") or "{}"))
                except ValueError:
                    pass
        self.assertTrue(any(item.get("error_code") == "cancelled" for item in tool_messages))
        self.assertEqual(controller_b.snapshot()["state"], "running")
        gate_b.set()
        self.assertTrue(self.tick_until(lambda: controller_b.snapshot()["state"] == "done"))
        gate_a.set()
        for _ in range(30):
            self.host.tick()
            self.app.processEvents()
            time.sleep(0.005)
        self.assertEqual(controller_a.snapshot()["state"], "stopped")
        self.assertFalse(any(entry["result"].get("ok") is True
                             for entry in self.tool_entries(controller_a, "test_project")))
        texts_b = [e.get("text", "") for e in controller_b.session.entries if isinstance(e, dict)]
        texts_a = [e.get("text", "") for e in controller_a.session.entries if isinstance(e, dict)]
        self.assertIn("B 完成", texts_b)
        self.assertNotIn("A 迟到", texts_a)
        self.assertNotIn("B 完成", texts_a)

    def test_03_tick_returns_while_job_runs_and_user_input_works(self):
        transport_a = ScriptedTransport()
        controller_a, sid_a, gate = self.start_slow_selftest(transport_a)
        started = time.perf_counter()
        for _ in range(20):
            controller_a.tick()
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 0.5)
        self.assertEqual(controller_a.snapshot()["state"], "waiting_background")
        transport_b = ScriptedTransport()
        transport_b.push(answer("B 即时完成"))
        controller_b, sid_b = self.new_session(transport_b)
        started_b = time.perf_counter()
        self.assertTrue(controller_b.send("任务 B"))
        self.assertTrue(self.tick_until(lambda: controller_b.snapshot()["state"] == "done",
                                        timeout=4.0))
        self.assertLess(time.perf_counter() - started, 5.0)
        gate.set()

    def test_04_task_status_and_task_stop_control_deferred_job(self):
        transport_a = ScriptedTransport()
        controller_a, sid_a, gate = self.start_slow_selftest(transport_a)
        handle = next(iter(self.host.jobs.list(session_id=sid_a, active_only=True)))
        grant = controller_a._grant
        status = grant.call("task_status", {"task_id": handle.id})
        self.assertTrue(status.get("ok"), status)
        self.assertIn(status.get("state"), ("queued", "running"))
        self.assertIn("progress", status)
        self.assertIn("phase", status)
        self.assertTrue(grant.call("task_stop", {"task_id": handle.id}).get("ok"))
        transport_a.push(answer("已取消"))
        self.assertTrue(self.tick_until(lambda: controller_a.snapshot()["state"] == "done"))
        receipt = self.tool_entries(controller_a, "test_project")[-1]["result"]
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["error_code"], "cancelled")
        self.assertEqual(handle.state, "cancelled")
        gate.set()

    def test_05_close_session_and_window_cancel_jobs_and_discard_late_results(self):
        order = []
        self.project_host.order = order
        transport_a = ScriptedTransport()
        controller_a, sid_a, gate_a = self.start_slow_selftest(transport_a)
        gate_b = threading.Event()
        self.resource_gates.append(gate_b)
        self.project_host.gate = gate_b
        transport_b = ScriptedTransport()
        transport_b.push(tool_reply("test_project", {"project_id": "demo",
                                                     "request_id": "slow-b"}))
        controller_b, sid_b = self.new_session(transport_b)
        controller_b.set_work_mode("authoring")
        self.assertTrue(controller_b.send("另一个慢自测"))
        self.assertTrue(self.tick_until(lambda: controller_b._deferred is not None))
        handle_a = next(iter(self.host.jobs.list(session_id=sid_a)))
        handle_b = next(iter(self.host.jobs.list(session_id=sid_b)))
        self.assertTrue(self.host.close_session(sid_a))
        self.assertEqual(handle_a.state, "cancelled")
        self.assertEqual(handle_b.state, "running")
        self.assertTrue(controller_a.closed)
        self.assertFalse(controller_b.closed)
        gate_a.set()
        order.clear()
        for _ in range(10):
            self.host.tick()
            self.app.processEvents()
            time.sleep(0.005)
        stored = self.config.sessions.load(sid_a)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.task["state"], "paused")
        texts = [entry.get("text", "") for entry in stored.entries if isinstance(entry, dict)]
        self.assertFalse(any("已通过" in text for text in texts))
        self.assertTrue(self.host.close())
        self.assertEqual(handle_b.state, "cancelled")
        gate_b.set()


class DeferredToolCompletionTests(DeferredHarness):
    def test_02_test_project_completion_and_short_timeout(self):
        controller, sid = self.new_session(ScriptedTransport())
        controller.set_work_mode("authoring")
        transport = self.transports[sid]
        transport.push(tool_reply("test_project", {"project_id": "demo", "request_id": "tp-1"}),
                       answer("完成"))
        self.assertTrue(controller.send("测试插件"))
        self.assertTrue(self.tick_until(lambda: controller.snapshot()["state"] == "done"))
        receipt = self.tool_entries(controller, "test_project")[-1]["result"]
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["status"], "passed")
        self.assertEqual(receipt["project_id"], "demo")
        self.assertEqual(receipt["version"], "1.0.0")
        self.assertEqual(receipt["digest"], "digest-1")
        self.assertEqual(len(receipt["samples"]), 1)

        # timeout -> error_code timeout
        self.project_host.slow = True
        gate = threading.Event()
        self.resource_gates.append(gate)
        self.project_host.gate = gate
        controller.deferred_timeouts["test_project"] = 0.05
        transport.push(tool_reply("test_project", {"project_id": "demo", "request_id": "tp-2"}),
                       answer("超时后继续"))
        self.assertTrue(controller.send("再次测试"))
        self.assertTrue(self.tick_until(lambda: controller.snapshot()["state"] == "done"))
        timeout = self.tool_entries(controller, "test_project")[-1]["result"]
        self.assertFalse(timeout["ok"])
        self.assertEqual(timeout["error_code"], "timeout")
        gate.set()

    def test_03_oneshot_five_phases_thread_split_and_timeout(self):
        from bandscope.app import agent_oneshot
        calls = []
        main_id = threading.main_thread().ident
        stage = SimpleNamespace(request_id="os-1", executed=False, saved_files=[], closed=False)

        def prepare_run(window, args, *, sources, directory, cancelled=None, progress=None):
            calls.append(("prepare", threading.current_thread().ident, sorted(sources)))
            return None, stage

        def run_synthetic(st, *, cancel_token=None, progress=None):
            calls.append(("synthetic", threading.current_thread().ident, None))
            progress(0.4, "合成")
            return None

        def load_real_inputs(st, window=None, *, cancel_token=None, progress=None):
            calls.append(("load", threading.current_thread().ident, None))
            return None

        def run_real(st, *, cancel_token=None, progress=None):
            calls.append(("real", threading.current_thread().ident, None))
            progress(0.9, "实际")
            return None

        def finish_run(st, window=None, *, cancel_token=None, progress=None, directory=None):
            calls.append(("finish", threading.current_thread().ident, str(directory)))
            return {"ok": True, "request_id": "os-1", "executed": True,
                    "outputs": [{"name": "out"}], "summary": "ok"}

        def abort_run(st):
            calls.append(("abort", threading.current_thread().ident, None))

        transport = ScriptedTransport()
        controller, sid = self.new_session(transport, bind=True)
        controller._oneshot_enabled = True
        transport.push(tool_reply("run_oneshot_code", ONESHOT_ARGS), answer("完成"))
        with patch.object(agent_oneshot, "prepare_run", side_effect=prepare_run), \
                patch.object(agent_oneshot, "run_synthetic", side_effect=run_synthetic), \
                patch.object(agent_oneshot, "load_real_inputs", side_effect=load_real_inputs), \
                patch.object(agent_oneshot, "run_real", side_effect=run_real), \
                patch.object(agent_oneshot, "finish_run", side_effect=finish_run), \
                patch.object(agent_oneshot, "abort_run", side_effect=abort_run):
            self.assertTrue(controller.send("请用一次性代码计算"))
            ok = self.tick_until(lambda: controller.snapshot()["state"] == "done")
            self.assertTrue(ok, (controller.snapshot(), controller.session.entries[-6:]))
            receipt = self.tool_entries(controller, "run_oneshot_code")[-1]["result"]
            self.assertTrue(receipt["ok"], receipt)
            self.assertEqual(receipt["request_id"], "os-1")
            names = [item[0] for item in calls]
            self.assertEqual(names, ["prepare", "synthetic", "load", "real", "finish"])
            for name, tid, _ in calls:
                if name in ("prepare", "load", "finish"):
                    self.assertEqual(tid, main_id, name)
                else:
                    self.assertNotEqual(tid, main_id, name)

            # timeout on a background phase -> error_code timeout and abort cleanup
            calls.clear()
            controller.deferred_timeouts["run_oneshot_code"] = 0.05

            def slow_synthetic(st, *, cancel_token=None, progress=None):
                calls.append(("synthetic", threading.current_thread().ident, None))
                while not cancel_token.cancelled:
                    time.sleep(0.005)
                return None

            transport.push(tool_reply("run_oneshot_code", dict(ONESHOT_ARGS, request_id="os-2")),
                           answer("超时后继续"))
            with patch.object(agent_oneshot, "prepare_run", side_effect=prepare_run), \
                    patch.object(agent_oneshot, "run_synthetic", side_effect=slow_synthetic), \
                    patch.object(agent_oneshot, "load_real_inputs", side_effect=load_real_inputs), \
                    patch.object(agent_oneshot, "run_real", side_effect=run_real), \
                    patch.object(agent_oneshot, "finish_run", side_effect=finish_run), \
                    patch.object(agent_oneshot, "abort_run", side_effect=abort_run):
                self.assertTrue(controller.send("请用一次性代码再算一次"))
                ok = self.tick_until(lambda: controller.snapshot()["state"] in
                                      ("waiting_answer", "done"))
                self.assertTrue(ok, controller.snapshot())
            timeout = self.tool_entries(controller, "run_oneshot_code")[-1]["result"]
            self.assertFalse(timeout["ok"], (timeout, controller.session.entries[-6:],
                                             [item[0] for item in calls]))
            self.assertEqual(timeout["error_code"], "timeout")
            self.assertIn("abort", [item[0] for item in calls])
            controller.stop()

    def test_04_measure_completion_cancel_and_timeout(self):
        transport = ScriptedTransport()
        controller, sid = self.new_session(transport, bind=True)
        revision, _page = self.revision_for(self.home_id)
        args = {"source_id": self.source_id, "page_id": self.home_id,
                "revision": revision, "operation": "stats"}
        transport.push(tool_reply("measure", args), answer("量好了"))
        self.assertTrue(controller.send("测量"))
        self.assertTrue(self.tick_until(lambda: controller.snapshot()["state"] == "done"))
        receipt = self.tool_entries(controller, "measure")[-1]["result"]
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["source_id"], self.source_id)
        self.assertEqual(receipt["page_id"], self.home_id)
        self.assertEqual(receipt["revision"], revision)
        self.assertIn("result_id", receipt)
        self.assertEqual(receipt["measured"]["operation"], "stats")
        self.assertTrue(receipt["result_id"])

        # timeout -> error_code timeout (compute_measure patched to outlive the limit)
        controller.deferred_timeouts["measure"] = 0.05
        transport.push(tool_reply("measure", args), answer("继续"))

        from bandscope.app import agent_analysis

        def slow_compute(source, options, *, cancel_token=None, progress=None,
                         timeout=45, clock=time.monotonic):
            while not getattr(cancel_token, "cancelled", False):
                time.sleep(0.005)
            raise Exception("late")

        with patch.object(agent_analysis, "compute_measure", side_effect=slow_compute):
            self.assertTrue(controller.send("再测量"))
            self.assertTrue(self.tick_until(lambda: controller.snapshot()["state"] == "done"))
        timeout_receipt = self.tool_entries(controller, "measure")[-1]["result"]
        self.assertFalse(timeout_receipt["ok"])
        self.assertEqual(timeout_receipt["error_code"], "timeout")

        # stop cancels a running measure job with a cancelled receipt
        controller.deferred_timeouts["measure"] = 45.0

        def blocking_compute(source, options, *, cancel_token=None, progress=None,
                             timeout=45, clock=time.monotonic):
            while not getattr(cancel_token, "cancelled", False):
                time.sleep(0.005)
            raise Exception("late")

        transport.push(tool_reply("measure", args), answer("不应到达"))
        with patch.object(agent_analysis, "compute_measure", side_effect=blocking_compute):
            self.assertTrue(controller.send("再量一次"))
            ok = self.tick_until(lambda: controller._deferred is not None)
            self.assertTrue(ok, (controller.snapshot(), controller.session.entries[-5:]))
            self.assertTrue(controller.stop())
        self.assertEqual(controller.snapshot()["state"], "stopped")
        cancelled = self.tool_entries(controller, "measure")[-1]["result"]
        self.assertEqual(cancelled["error_code"], "cancelled")

    def test_05_export_1d_and_map_completion_and_file_exists(self):
        curve_page = self.make_curve_result_page()
        revision, _page = self.revision_for(curve_page)
        transport = ScriptedTransport()
        controller, sid = self.new_session(transport)
        self.assertTrue(controller.set_target(self.source_id, curve_page))
        controller.set_directory(str(self.out))
        csv_args = {"source_id": self.source_id, "page_id": curve_page,
                    "revision": revision, "request_id": "e1", "kind": "data",
                    "fmt": "csv", "filename": "curve.csv"}
        pdf_args = dict(csv_args, request_id="e2", kind="figure", fmt="pdf",
                        filename="curve.pdf")
        transport.push(tool_reply("export_1d", csv_args),
                       tool_reply("export_1d", pdf_args), answer("导出完成"))
        self.assertTrue(controller.send("导出曲线"))
        self.assertTrue(self.tick_until(lambda: controller.snapshot()["state"] == "done"))
        entries = self.tool_entries(controller, "export_1d")
        self.assertEqual(len(entries), 2)
        for entry in entries:
            self.assertTrue(entry["result"]["ok"], entry["result"])
        csv_file = self.out / "curve.csv"
        pdf_file = self.out / "curve.pdf"
        self.assertTrue(csv_file.is_file())
        self.assertTrue(pdf_file.is_file())
        self.assertTrue(pdf_file.read_bytes().startswith(b"%PDF"))
        values = np.loadtxt(csv_file, delimiter=",", skiprows=1)
        self.assertGreater(values.shape[1], 1)

        # A named existing file asks first; continuing still refuses file_exists and keeps it intact.
        before = csv_file.read_bytes()
        transport.push(tool_reply("export_1d", dict(csv_args, request_id="e3")),
                       answer("已存在"))
        self.assertTrue(controller.send("再导出"))
        def open_cards():
            return [entry["card"] for entry in controller.session.entries
                    if isinstance(entry, dict) and entry.get("kind") == "choice"
                    and isinstance(entry.get("card"), dict)
                    and entry["card"].get("status") == "open"]
        self.assertTrue(self.tick_until(lambda: bool(open_cards())))
        conflict_card = open_cards()[0]
        self.assertIn("curve.csv", conflict_card["prompt"])
        self.assertTrue(controller.choice_action(conflict_card["id"], {"option": "apply"}))
        self.assertTrue(self.tick_until(lambda: controller.snapshot()["state"] == "done"))
        refused = self.tool_entries(controller, "export_1d")[-1]["result"]
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["error_code"], "file_exists")
        self.assertEqual(csv_file.read_bytes(), before)

        # export_map completion (data + figure)
        map_page = self.make_map_result_page()
        map_revision, _info = self.revision_for(map_page)
        self.assertTrue(controller.set_target(self.source_id, map_page))
        map_args = {"source_id": self.source_id, "page_id": map_page,
                    "revision": map_revision, "request_id": "map-1", "kind": "data",
                    "fmt": "csv", "filename": "map.csv"}
        transport.push(tool_reply("export_map", map_args),
                       tool_reply("export_map", dict(map_args, request_id="map-2",
                                                     kind="figure", fmt="pdf",
                                                     filename="map.pdf")),
                       answer("导出图完成"))
        self.assertTrue(controller.send("导出二维图"))
        self.assertTrue(self.tick_until(lambda: controller.snapshot()["state"] == "done"))
        map_entries = self.tool_entries(controller, "export_map")
        self.assertEqual(len(map_entries), 2)
        for entry in map_entries:
            self.assertTrue(entry["result"]["ok"], entry["result"])
            self.assertIn("shape", entry["result"])
            self.assertEqual(entry["result"]["shape"], [3, 4])
        self.assertTrue((self.out / "map.csv").is_file())
        self.assertTrue((self.out / "map.pdf").read_bytes().startswith(b"%PDF"))

    def test_06_export_cancel_and_timeout_cleanup(self):
        curve_page = self.make_curve_result_page()
        revision, _page = self.revision_for(curve_page)
        transport = ScriptedTransport()
        controller, sid = self.new_session(transport)
        self.assertTrue(controller.set_target(self.source_id, curve_page))
        controller.set_directory(str(self.out))
        args = {"source_id": self.source_id, "page_id": curve_page,
                "revision": revision, "request_id": "slow-export", "kind": "data",
                "fmt": "csv", "filename": "slow.csv"}
        from bandscope.app import result_export_operations as reo
        gate = threading.Event()
        self.resource_gates.append(gate)
        started = threading.Event()

        def slow_write(model, fmt, path):
            started.set()
            gate.wait(2.0)
            Path(path).write_text("after-cancel", encoding="utf-8")

        def slow_shared(model, path):
            slow_write(model, "csv", path)

        transport.push(tool_reply("export_1d", args))
        with patch.object(reo, "_write_data", side_effect=slow_write), \
                patch.object(reo, "_write_shared_energy_csv", side_effect=slow_shared):
            self.assertTrue(controller.send("慢导出"))
            ok = self.tick_until(lambda: started.is_set() and controller._deferred is not None)
            self.assertTrue(ok, (controller.snapshot(), controller.session.entries[-4:],
                                 [ (e.get("name"), e.get("result")) for e in self.tool_entries(controller)]))
            self.assertTrue(controller.stop())
            self.assertEqual(controller.snapshot()["state"], "stopped")
            receipt = self.tool_entries(controller, "export_1d")[-1]["result"]
            self.assertEqual(receipt["error_code"], "cancelled")
            gate.set()
            for _ in range(20):
                self.host.tick()
                self.app.processEvents()
                time.sleep(0.01)
        self.assertFalse((self.out / "slow.csv").exists())

        # timeout discards the late worker result and writes no file
        gate2 = threading.Event()
        self.resource_gates.append(gate2)
        started2 = threading.Event()

        def slow_write2(model, fmt, path):
            started2.set()
            gate2.wait(2.0)
            Path(path).write_text("late", encoding="utf-8")

        def slow_shared2(model, path):
            slow_write2(model, "csv", path)

        controller.deferred_timeouts["export_1d"] = 0.05
        transport2 = self.transports[sid]
        transport2.replies.clear()
        transport2.push(tool_reply("export_1d", dict(args, request_id="timeout-export",
                                                     filename="timeout.csv")),
                        answer("超时后继续"))
        with patch.object(reo, "_write_data", side_effect=slow_write2), \
                patch.object(reo, "_write_shared_energy_csv", side_effect=slow_shared2):
            self.assertTrue(controller.send("再导出一份"))
            self.assertTrue(self.tick_until(lambda: controller.snapshot()["state"] == "done"))
            timeout = self.tool_entries(controller, "export_1d")[-1]["result"]
            self.assertFalse(timeout["ok"], timeout)
            self.assertEqual(timeout["error_code"], "timeout", timeout)
            gate2.set()
            for _ in range(20):
                self.host.tick()
                self.app.processEvents()
                time.sleep(0.01)
        self.assertFalse((self.out / "timeout.csv").exists())

    def test_07_plugin_action_async_completion_cancel_and_timeout(self):
        # async completion uses describe_action/capture_numeric_input/submit_numeric_task
        session = FakeNumericSession()
        host = FakePluginHost(session)
        transport = ScriptedTransport()
        controller, sid = self.new_session(transport, bind=True)
        controller.project_host = host
        args = {"action_id": "plugin:demo:work", "request_id": "pa-1", "params": {"gain": 2}}
        transport.push(tool_reply("run_plugin_action", args), answer("完成"))
        self.assertTrue(controller.send("运行插件动作"))
        ok = self.tick_until(lambda: bool(session.submit_calls)
                             and controller._deferred is not None)
        self.assertTrue(ok, (controller.snapshot(), controller.session.entries[-6:],
                             host.sync_calls))
        self.assertEqual(host.sync_calls, [])
        self.assertEqual(session.describe_calls, ["plugin:demo:work"])
        self.assertEqual(session.capture_calls[0][0], "demo")
        self.assertEqual(session.capture_calls[0][1], "map2d")
        self.assertEqual(session.submit_calls[0]["request_id"], "pa-1")
        self.assertEqual(session.submit_calls[0]["timeout"], 180.0)
        handle = session.handle
        receipt_payload = {
            "ok": True, "status": "succeeded", "code": "", "message": "",
            "request_id": "pa-1", "action_id": "plugin:demo:work", "plugin_id": "demo",
            "plugin_action_id": "work", "plugin_version": "1.0", "task_id": handle.task_id,
            "trial": False, "binding": {"source_id": self.source_id, "page_id": self.home_id},
            "validation": None, "provenance": None,
            "result": {"kind": "map2d", "trial": False, "registered": False,
                       "page_id": "", "source_id": "", "path": "", "reopened": None,
                       "title": "演示", "label": "", "unit": "", "shape": [3, 4],
                       "side_effect": "read_only"},
            "details": {},
        }
        handle.finish(receipt_payload)
        self.assertTrue(self.tick_until(lambda: controller.snapshot()["state"] == "done"))
        receipt = self.tool_entries(controller, "run_plugin_action")[-1]["result"]
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["request_id"], "pa-1")
        self.assertEqual(receipt["binding"]["source_id"], self.source_id)
        self.assertEqual(receipt["result"]["shape"], [3, 4])
        self.assertGreaterEqual(session.status_calls, 1)

        # cancel via stop cancels the numeric handle and settles cancelled
        session2 = FakeNumericSession(handle=FakeNumericHandle("num-task-2"))
        controller.project_host = FakePluginHost(session2)
        transport.push(tool_reply("run_plugin_action", dict(args, request_id="pa-2")),
                       answer("不该到达"))
        self.assertTrue(controller.send("运行插件动作后停止"))
        self.assertTrue(self.tick_until(lambda: bool(session2.submit_calls)
                                        and controller._deferred is not None))
        self.assertTrue(controller.stop())
        self.assertTrue(session2.cancel_calls)
        cancelled = self.tool_entries(controller, "run_plugin_action")[-1]["result"]
        self.assertEqual(cancelled["error_code"], "cancelled")

        # timeout cancels the numeric handle and returns error_code timeout
        session3 = FakeNumericSession(handle=FakeNumericHandle("num-task-3"))
        transport_c = ScriptedTransport()
        controller_c, sid_c = self.new_session(transport_c, bind=True)
        controller_c.project_host = FakePluginHost(session3)
        controller_c.deferred_timeouts["run_plugin_action"] = 0.05
        transport_c.push(tool_reply("run_plugin_action", dict(args, request_id="pa-3")),
                         answer("超时后继续"))
        self.assertTrue(controller_c.send("运行插件动作超时"))
        self.assertTrue(self.tick_until(lambda: controller_c.snapshot()["state"] == "done"))
        timeout = self.tool_entries(controller_c, "run_plugin_action")[-1]["result"]
        self.assertFalse(timeout["ok"])
        self.assertEqual(timeout["error_code"], "timeout")
        self.assertTrue(session3.cancel_calls)

    def test_08_real_plugin_action_uses_async_numeric_path(self):
        from bandscope.extensions.plugin_host import PluginSession
        from bandscope.extensions.plugin_manager import PluginManager
        from tests.support.plugin_v6 import V6_PLUGIN_ID, api_v6_accepted, install_v6
        ext_root = self.root / "extensions"
        install_v6(ext_root)
        manager = PluginManager(root=ext_root)
        self.addCleanup(manager.shutdown)
        with api_v6_accepted():
            manager.startup()
        self.assertTrue(manager.record(V6_PLUGIN_ID).ready,
                        manager.record(V6_PLUGIN_ID).load_error)
        self.window.plugin_results_dir = self.root / "plugin_results"
        plugin_session = PluginSession(self.window, manager=manager)
        self.addCleanup(plugin_session.shutdown)
        action_id = "plugin:%s:map_gain" % V6_PLUGIN_ID
        sync_calls = []

        class RealHost:
            def __init__(self, session):
                self.session = session

            def handlers(self):
                return {}

            def plugin_handlers(self):
                return {"run_plugin_action": self._sync}

            def _sync(self, args):
                sync_calls.append(dict(args))
                return {"ok": False, "error_code": "sync_path_used"}

            def plugin_actions(self):
                return [action_id]

        map_page = self.make_map_result_page()
        revision, _info = self.revision_for(map_page)
        transport = ScriptedTransport()
        controller, sid = self.new_session(transport)
        self.assertTrue(controller.set_target(self.source_id, map_page))
        controller.set_directory(str(self.out))
        controller.project_host = RealHost(plugin_session)
        transport.push(
            tool_reply("run_plugin_action", {
                "action_id": action_id, "request_id": "real-pa-1",
                "params": {"gain": 2.5, "tag": "real"},
            }),
            answer("完成"))
        self.assertTrue(controller.send("运行插件动作"))
        self.assertTrue(self.tick_until(lambda: controller.snapshot()["state"] == "done",
                                        timeout=20.0))
        self.assertEqual(sync_calls, [])
        receipt = self.tool_entries(controller, "run_plugin_action")[-1]["result"]
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["request_id"], "real-pa-1")
        self.assertEqual(receipt["binding"]["source_id"], self.source_id)
        self.assertEqual(receipt["binding"]["page_id"], map_page)
        result = receipt["result"]
        self.assertTrue(result["registered"], receipt)
        self.assertTrue(result["page_id"])
        self.assertIn(result["page_id"], self.window.left_workspace.page_specs)
        tracked = [(s, p) for s, p, _title in controller._result_pages]
        self.assertIn((self.source_id, result["page_id"]), tracked)


if __name__ == "__main__":
    unittest.main()
