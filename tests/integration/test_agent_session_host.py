# -*- coding: utf-8 -*-
"""Session-parallel scheduling (stage 3A): one independent controller per session.

Two sessions share one window/config/store/ProjectHost, but own their transport,
clock, grant, cards, request threads and events.  Parallelism is shown by execution
ordering (A blocked in flight while B completes), never by progress icons alone.
"""
import importlib.util
import json
import os
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from bandscope.agent.sessions import SessionStore
from bandscope.app.agent_session_host import AgentSessionHost
from tests.integration.test_agent_task_controller import (
    FakeClock, FakeConfig, FakeProjectHost, FakeSource, FakeWindow, ScriptedTransport,
    answer, tool_reply,
)


class TimedTransport(ScriptedTransport):
    def __init__(self):
        super().__init__()
        self.started = []
        self.finished = []

    def __call__(self, settings, body, timeout, on_delta):
        self.started.append(time.perf_counter())
        try:
            return super().__call__(settings, body, timeout, on_delta)
        finally:
            self.finished.append(time.perf_counter())


class _FakeBridge:
    def __init__(self):
        self.pair = None
        self.report = None
        self.stops = 0

    def stop(self):
        self.stops += 1


class HostHarness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.window = FakeWindow(FakeSource("s1", "A", ["p1"]))
        self.config = FakeConfig(self.root)
        self.project_host = FakeProjectHost(self.root)
        self.window.project_host = self.project_host
        self.transports = {}
        self.clocks = {}
        self.events = []
        self.timestamps = []
        self.gates = []
        self.host = self._make_host()
        self.addCleanup(self._close_host)

    def _listen(self, event):
        self.events.append(event)
        self.timestamps.append((time.monotonic(), event))

    def _make_host(self, config=None, window=None, project_host=None, bridge=None):
        self.events = [] if not hasattr(self, "events") else self.events
        host = AgentSessionHost(
            window or self.window, config or self.config,
            listener=self._listen,
            transport_factory=lambda sid: self._transport(sid),
            clock_factory=lambda sid: self._clock(sid),
            project_host=project_host or self.window.project_host,
            bridge=bridge)
        return host

    def _close_host(self):
        for gate in self.gates:
            gate.set()
        try:
            self.host.close()
        except Exception:
            pass
        for gate in self.gates:
            gate.set()

    def _transport(self, session_id):
        key = str(session_id or "")
        transport = self.transports.get(key)
        if transport is None:
            transport = TimedTransport()
            self.transports[key] = transport
        return transport

    def _clock(self, session_id):
        key = str(session_id or "")
        clock = self.clocks.get(key)
        if clock is None:
            clock = FakeClock()
            self.clocks[key] = clock
        return clock

    def gate_for(self, session_id):
        transport = self._transport(session_id)
        if transport.gate is None:
            transport.gate = threading.Event()
            self.gates.append(transport.gate)
        return transport.gate

    def new_session(self, transport=None):
        session_id = uuid.uuid4().hex
        if transport is not None:
            self.transports[session_id] = transport
        controller = self.host.controller_for(session_id)
        controller.confirm = lambda name, args: True
        controller.approve_image = lambda png, page: True
        self.assertTrue(controller.toggle_source("s1", True))
        return controller, session_id

    def tick_until(self, cond, timeout=6.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.host.tick()
            if cond():
                return True
            time.sleep(0.002)
        return cond()

    def events_for(self, session_id, kind=None):
        out = []
        for event in self.events:
            if event.get("session_id") != session_id:
                continue
            if kind is not None and event.get("type") != kind:
                continue
            out.append(event)
        return out

    def cards_for(self, session_id, kind=None, status=None):
        cards = []
        for event in self.events_for(session_id, "card"):
            card = event.get("card") or {}
            if kind is not None and card.get("kind") != kind:
                continue
            if status is not None and card.get("status") != status:
                continue
            cards.append(card)
        return cards

    def notices_for(self, session_id, code=None):
        out = []
        for event in self.events_for(session_id, "notice"):
            if code is None or event.get("code") == code:
                out.append(event)
        return out

    def session_texts(self, session_id):
        controller = self.host.peek_controller(session_id)
        entries = list(getattr(getattr(controller, "session", None), "entries", []) or [])
        return [entry.get("text", "") for entry in entries if isinstance(entry, dict)]


class ParallelSessionTests(HostHarness):
    def test_01_blocked_request_in_a_does_not_block_b(self):
        gate_a = threading.Event()
        self.gates.append(gate_a)
        transport_a = self.transports.setdefault("a", TimedTransport())
        transport_a.gate = gate_a
        controller_a, sid_a = self.new_session(transport_a)
        transport_a.push(answer("A 完成"))
        self.assertTrue(controller_a.send("任务 A"))
        self.assertTrue(self.tick_until(lambda: bool(transport_a.started) and controller_a._request is not None))
        t_a_start = transport_a.started[0]
        self.assertEqual(controller_a.snapshot()["state"], "running")

        transport_b = TimedTransport()
        controller_b, sid_b = self.new_session(transport_b)
        transport_b.push(answer("B 完成"))
        self.assertTrue(controller_b.send("任务 B"))
        self.assertTrue(self.tick_until(lambda: controller_b.snapshot()["state"] == "done"))
        t_b_start = transport_b.started[0]
        t_b_done = time.perf_counter()
        # A is still blocked in its in-flight request while B has finished.
        self.assertEqual(controller_a.snapshot()["state"], "running")
        self.assertIsNotNone(controller_a._request)
        self.assertEqual(controller_b.snapshot()["state"], "done")
        self.assertEqual(sid_a, controller_a.snapshot()["session_id"])
        self.assertEqual(sid_b, controller_b.snapshot()["session_id"])

        gate_a.set()
        self.assertTrue(self.tick_until(lambda: controller_a.snapshot()["state"] == "done"))
        t_a_done = time.perf_counter()
        self.assertLess(t_a_start, t_b_start)
        self.assertLess(t_b_start, t_b_done)
        self.assertLess(t_b_done, t_a_done)
        self.assertIn("B 完成", self.session_texts(sid_b))
        self.assertNotIn("B 完成", self.session_texts(sid_a))
        self.assertIn("A 完成", self.session_texts(sid_a))
        self.assertNotIn("A 完成", self.session_texts(sid_b))
        for event in self.events:
            self.assertTrue(event.get("session_id"), event)
            self.assertTrue(event.get("task_id"), event)
            self.assertTrue(event.get("batch_id"), event)

    def test_02_stopping_a_does_not_stop_b_and_keeps_its_resources(self):
        gate_a = threading.Event()
        self.gates.append(gate_a)
        transport_a = TimedTransport()
        transport_a.gate = gate_a
        controller_a, sid_a = self.new_session(transport_a)
        transport_a.push(answer("A 迟到"))
        self.assertTrue(controller_a.send("任务 A"))
        self.assertTrue(self.tick_until(lambda: bool(transport_a.started) and controller_a._request is not None))

        gate_b = threading.Event()
        self.gates.append(gate_b)
        transport_b = TimedTransport()
        transport_b.gate = gate_b
        controller_b, sid_b = self.new_session(transport_b)
        transport_b.push(answer("B 完成"))
        self.assertTrue(controller_b.send("任务 B"))
        self.assertTrue(self.tick_until(lambda: bool(transport_b.started) and controller_b._request is not None))

        grant_a, grant_b = controller_a._grant, controller_b._grant
        mcp_a = self.host.pair_mcp(sid_a, "client-a")
        mcp_b = self.host.pair_mcp(sid_b, "client-b")
        self.assertIsNotNone(mcp_a)
        self.assertIsNotNone(mcp_b)
        self.assertTrue(mcp_a.active and mcp_b.active)
        before_calls = len(self.project_host.calls)

        self.assertTrue(controller_a.stop())
        self.assertEqual(controller_a.snapshot()["state"], "stopped")
        self.assertFalse(grant_a.active)
        self.assertTrue(grant_b.active)
        self.assertTrue(mcp_b.active)
        self.assertEqual(controller_b.snapshot()["state"], "running")
        self.assertNotIn(("shutdown",), self.project_host.calls[before_calls:])

        gate_a.set()
        gate_b.set()
        self.assertTrue(self.tick_until(lambda: controller_b.snapshot()["state"] == "done"))
        self.assertEqual(controller_a.snapshot()["state"], "stopped")
        texts_a = self.session_texts(sid_a)
        texts_b = self.session_texts(sid_b)
        self.assertIn("B 完成", texts_b)
        self.assertNotIn("B 完成", texts_a)
        self.assertNotIn("A 迟到", texts_a)
        self.assertNotIn("A 迟到", texts_b)
        self.assertTrue(any("已停止" in text for text in texts_a))
        # B's own task completion releases its task grant normally; no other resource is touched.
        self.assertTrue(mcp_b.active)
        self.assertNotIn(("shutdown",), self.project_host.calls[before_calls:])

    def test_03_interleaved_late_reply_and_card_stay_in_own_session(self):
        gate_a = threading.Event()
        self.gates.append(gate_a)
        transport_a = TimedTransport()
        transport_a.gate = gate_a
        controller_a, sid_a = self.new_session(transport_a)
        controller_a.set_policy("ask")
        transport_a.push(tool_reply("run_plugin_action",
                                    {"action_id": "plugin:demo:run", "request_id": "late-a"}))
        self.assertTrue(controller_a.send("任务 A"))
        self.assertTrue(self.tick_until(lambda: bool(transport_a.started) and controller_a._request is not None))

        transport_b = TimedTransport()
        controller_b, sid_b = self.new_session(transport_b)
        transport_b.push(answer("B 完成"))
        self.assertTrue(controller_b.send("任务 B"))
        self.assertTrue(self.tick_until(lambda: controller_b.snapshot()["state"] == "done"))
        self.assertEqual(self.cards_for(sid_b), [])
        self.assertEqual(controller_a.snapshot()["state"], "running")

        gate_a.set()
        self.assertTrue(self.tick_until(lambda: controller_a.snapshot()["state"] == "waiting_permission"))
        cards_a = self.cards_for(sid_a, "permission", "open")
        self.assertEqual(len(cards_a), 1)
        card = cards_a[0]
        self.assertEqual(card.get("session_id"), sid_a)
        self.assertEqual(card.get("task_id"), controller_a.task.id)
        self.assertTrue(card.get("batch_id"))
        self.assertEqual(self.cards_for(sid_b), [])
        self.assertTrue(any(event.get("card", {}).get("id") == card["id"]
                            for event in self.events_for(sid_a, "card")))
        self.assertFalse(any(event.get("type") == "card" for event in self.events_for(sid_b)))
        texts_b = self.session_texts(sid_b)
        self.assertNotIn("late-a", json.dumps(texts_b, ensure_ascii=False))
        self.assertIn("B 完成", texts_b)
        self.assertFalse(any(entry.get("kind") == "permission"
                             for entry in controller_b.session.entries))
        self.assertTrue(any(entry.get("kind") == "permission"
                            for entry in controller_a.session.entries))
        controller_a.stop()

    def test_04_duplicate_approval_and_stale_cards_are_ignored(self):
        transport_a = TimedTransport()
        controller_a, sid_a = self.new_session(transport_a)
        controller_a.set_policy("ask")
        transport_a.push(tool_reply("run_plugin_action",
                                    {"action_id": "plugin:demo:run", "request_id": "once"}))
        self.assertTrue(controller_a.send("任务一"))
        self.assertTrue(self.tick_until(lambda: controller_a.snapshot()["state"] == "waiting_permission"))
        card = self.cards_for(sid_a, "permission", "open")[-1]
        self.project_host.calls.clear()
        self.assertTrue(controller_a.approve(card["id"]))
        # A second click on the same card never submits again.
        self.assertFalse(controller_a.approve(card["id"]))
        self.assertFalse(controller_a.decline(card["id"]))
        self.assertFalse(controller_a.cancel_card(card["id"]))
        transport_a.push(answer("任务一完成"))
        self.assertTrue(self.tick_until(lambda: controller_a.snapshot()["state"] == "done"))
        runs = [call for call in self.project_host.calls if call[0] == "run_plugin_action"]
        self.assertEqual(len(runs), 1)
        approvals = [entry for entry in controller_a.session.entries
                     if isinstance(entry, dict) and entry.get("kind") == "approval"
                     and entry.get("name") == "run_plugin_action"]
        self.assertEqual(len([entry for entry in approvals if entry.get("approved")]), 1)
        # Old card from the finished task cannot be used again.
        self.assertFalse(controller_a.approve(card["id"]))
        self.assertFalse(controller_a.decline(card["id"]))
        self.assertFalse(controller_a.answer(card["id"], {}).get("ok"))
        self.assertFalse(controller_a.choice_action(card["id"], {"option": "switch"}))

        # A card from another session is not accepted by A either.
        transport_b = TimedTransport()
        controller_b, sid_b = self.new_session(transport_b)
        controller_b.set_policy("ask")
        transport_b.push(tool_reply("run_plugin_action",
                                    {"action_id": "plugin:demo:run", "request_id": "b-only"}))
        self.assertTrue(controller_b.send("任务 B"))
        self.assertTrue(self.tick_until(lambda: controller_b.snapshot()["state"] == "waiting_permission"))
        card_b = self.cards_for(sid_b, "permission", "open")[-1]
        self.assertFalse(controller_a.approve(card_b["id"]))
        self.assertFalse(controller_a.decline(card_b["id"]))
        self.assertTrue(controller_b.approve(card_b["id"]))
        transport_b.push(answer("任务 B 完成"))
        self.assertTrue(self.tick_until(lambda: controller_b.snapshot()["state"] == "done"))
        runs_b = [call for call in self.project_host.calls
                  if call[0] == "run_plugin_action" and call[1].get("request_id") == "b-only"]
        self.assertEqual(len(runs_b), 1)

        # A card from an earlier batch of a new task is stale after the next batch.
        transport_a.push(tool_reply("run_plugin_action",
                                    {"action_id": "plugin:demo:run", "request_id": "second-task"}))
        transport_a.push(answer("任务二完成"))
        self.assertTrue(controller_a.send("任务二"))
        self.assertTrue(self.tick_until(lambda: controller_a.snapshot()["state"] == "waiting_permission"))
        second_card = self.cards_for(sid_a, "permission", "open")[-1]
        self.assertNotEqual(second_card["id"], card["id"])
        self.assertFalse(controller_a.approve(card["id"]))
        self.assertTrue(controller_a.approve(second_card["id"]))
        self.assertFalse(controller_a.approve(second_card["id"]))
        self.assertTrue(self.tick_until(lambda: controller_a.snapshot()["state"] == "done"))
        runs_second = [call for call in self.project_host.calls
                       if call[0] == "run_plugin_action"
                       and call[1].get("request_id") == "second-task"]
        self.assertEqual(len(runs_second), 1)

    def test_05_timeout_pauses_a_without_affecting_b(self):
        gate_a = threading.Event()
        self.gates.append(gate_a)
        transport_a = TimedTransport()
        transport_a.gate = gate_a
        controller_a, sid_a = self.new_session(transport_a)
        transport_a.push(answer("A 迟到"))
        self.assertTrue(controller_a.send("任务 A"))
        self.assertTrue(self.tick_until(lambda: bool(transport_a.started) and controller_a._request is not None))

        transport_b = TimedTransport()
        controller_b, sid_b = self.new_session(transport_b)
        transport_b.push(answer("B 完成"))
        self.assertTrue(controller_b.send("任务 B"))

        controller_a._handle_segment_timeout()
        self.assertEqual(controller_a.snapshot()["state"], "paused")
        self.assertTrue(self.tick_until(lambda: controller_b.snapshot()["state"] == "done"))
        self.assertEqual(controller_b.snapshot()["state"], "done")
        self.assertEqual(controller_a.snapshot()["state"], "paused")
        gate_a.set()
        for _ in range(40):
            self.host.tick()
            time.sleep(0.002)
        self.assertEqual(controller_a.snapshot()["state"], "paused")
        self.assertEqual(controller_b.snapshot()["state"], "done")
        self.assertIn("B 完成", self.session_texts(sid_b))
        self.assertNotIn("A 迟到", self.session_texts(sid_b))
        self.assertNotIn("B 完成", self.session_texts(sid_a))


class RestartAndCloseTests(HostHarness):
    def test_06_restart_restores_both_sessions_waiting_for_user(self):
        gate_a = threading.Event()
        self.gates.append(gate_a)
        transport_a = TimedTransport()
        transport_a.gate = gate_a
        controller_a, sid_a = self.new_session(transport_a)
        controller_a.set_policy("ask")
        transport_a.push(tool_reply("run_plugin_action",
                                    {"action_id": "plugin:demo:run", "request_id": "old"}))
        self.assertTrue(controller_a.send("任务 A"))
        self.assertTrue(self.tick_until(lambda: bool(transport_a.started) and controller_a._request is not None))
        gate_a.set()
        self.assertTrue(self.tick_until(lambda: controller_a.snapshot()["state"] == "waiting_permission"))
        old_permission = self.cards_for(sid_a, "permission", "open")[-1]

        transport_b = TimedTransport()
        controller_b, sid_b = self.new_session(transport_b)
        transport_b.push(answer("B 未完成"))
        self.assertTrue(controller_b.send("任务 B"))
        self.assertTrue(self.tick_until(lambda: bool(transport_b.started)
                                        and controller_b._request is not None))

        old_calls = len(self.project_host.calls)
        self.assertTrue(self.host.close())
        self.assertGreaterEqual(len(self.project_host.calls), old_calls + 1)
        self.assertEqual(self.project_host.calls.count(("shutdown",)), 1)

        # A fresh window/host over the same session store and project host.
        new_window = FakeWindow(FakeSource("s1", "A", ["p1"]))
        new_config = FakeConfig(self.root)
        new_window.project_host = self.project_host
        new_events = []

        def new_listener(event):
            new_events.append(event)

        new_host = AgentSessionHost(
            new_window, new_config, listener=new_listener,
            transport_factory=lambda sid: TimedTransport(),
            clock_factory=lambda sid: FakeClock(),
            project_host=self.project_host)
        self.addCleanup(new_host.close)
        new_a = new_host.controller_for(sid_a)
        new_b = new_host.controller_for(sid_b)
        for controller, sid in ((new_a, sid_a), (new_b, sid_b)):
            snap = controller.snapshot()
            self.assertEqual(snap["session_id"], sid)
            self.assertTrue(snap["restorable"], snap)
            self.assertEqual(snap["state"], "paused")
            self.assertEqual(snap["running"], False)
            self.assertFalse(snap["can_send"])
        for _ in range(25):
            new_host.tick()
        for controller in (new_a, new_b):
            self.assertEqual(controller.snapshot()["state"], "paused")
            self.assertTrue(controller.snapshot()["restorable"])
            transport = getattr(controller, "transport", None)
            if transport is not None:
                self.assertEqual(transport.calls, 0)
        # Old approval and old card callbacks cannot execute after restart.
        self.assertFalse(new_a.approve(old_permission["id"]))
        self.assertFalse(new_a.decline(old_permission["id"]))
        self.assertFalse(new_a.cancel_card(old_permission["id"]))
        self.assertFalse(new_a.answer(old_permission["id"], {}).get("ok"))
        self.assertFalse(new_a.choice_action(old_permission["id"], {"option": "switch"}))
        self.assertFalse(new_b.approve(old_permission["id"]))
        self.assertFalse(any(event.get("session_id") not in (sid_a, sid_b) for event in new_events))
        self.assertTrue(any(event.get("session_id") == sid_a and event.get("type") == "state"
                            for event in new_events))
        self.assertTrue(any(event.get("session_id") == sid_b and event.get("type") == "state"
                            for event in new_events))

    def test_07_closing_one_session_keeps_the_other_session_and_shared_services(self):
        gate_a = threading.Event()
        self.gates.append(gate_a)
        transport_a = TimedTransport()
        transport_a.gate = gate_a
        controller_a, sid_a = self.new_session(transport_a)
        transport_a.push(answer("A 迟到"))
        self.assertTrue(controller_a.send("任务 A"))
        self.assertTrue(self.tick_until(lambda: bool(transport_a.started) and controller_a._request is not None))

        gate_b = threading.Event()
        self.gates.append(gate_b)
        transport_b = TimedTransport()
        transport_b.gate = gate_b
        controller_b, sid_b = self.new_session(transport_b)
        transport_b.push(answer("B 完成"))
        self.assertTrue(controller_b.send("任务 B"))
        self.assertTrue(self.tick_until(lambda: bool(transport_b.started) and controller_b._request is not None))

        grant_a, grant_b = controller_a._grant, controller_b._grant
        mcp_a = self.host.pair_mcp(sid_a, "client-a")
        mcp_b = self.host.pair_mcp(sid_b, "client-b")
        self.assertTrue(mcp_a.active and mcp_b.active)
        self.assertTrue(self.host.close_session(sid_a))
        self.assertTrue(controller_a.closed)
        self.assertFalse(grant_a.active)
        self.assertFalse(mcp_a.active)
        self.assertNotIn(("shutdown",), self.project_host.calls)
        self.assertEqual(self.host.mcp_pairs_for(sid_a), [])
        self.assertEqual(self.host.mcp_pairs_for(sid_b), [mcp_b])
        stored_a = self.config.sessions.load(sid_a)
        self.assertIsNotNone(stored_a)
        self.assertEqual(stored_a.task["state"], "paused")
        # B is untouched: its grant, MCP grant, task and project host keep working.
        self.assertFalse(controller_b.closed)
        self.assertTrue(grant_b.active)
        self.assertTrue(mcp_b.active)
        self.assertEqual(controller_b.snapshot()["state"], "running")
        self.assertNotIn(("shutdown",), self.project_host.calls)
        gate_b.set()
        gate_a.set()
        self.assertTrue(self.tick_until(lambda: controller_b.snapshot()["state"] == "done"))
        self.assertIn("B 完成", self.session_texts(sid_b))
        stored_texts = [entry.get("text", "") for entry in stored_a.entries
                        if isinstance(entry, dict)]
        self.assertNotIn("B 完成", stored_texts)
        self.assertNotIn("A 迟到", stored_texts)
        self.assertNotIn("A 迟到", self.session_texts(sid_b))
        self.assertNotIn(("shutdown",), self.project_host.calls)

    def test_08_window_close_saves_both_revokes_and_shuts_down_once(self):
        bridge = _FakeBridge()
        self.host.bridge = bridge
        gates = []
        controllers = []
        sids = []
        grants = []
        mcps = []
        for name in ("A", "B"):
            sid = uuid.uuid4().hex
            transport = TimedTransport()
            gate = threading.Event()
            gates.append(gate)
            self.gates.append(gate)
            transport.gate = gate
            self.transports[sid] = transport
            controller = self.host.controller_for(sid)
            controller.confirm = lambda name, args: True
            controller.approve_image = lambda png, page: True
            controller.toggle_source("s1", True)
            transport.push(answer(name + " 迟到"))
            self.assertTrue(controller.send("任务 " + name))
            self.assertTrue(self.tick_until(lambda: bool(transport.started)
                                            and controller._request is not None))
            controllers.append(controller)
            sids.append(sid)
            grants.append(controller._grant)
            mcps.append(self.host.pair_mcp(sid, "client-" + name))
        self.assertEqual(self.project_host.calls.count(("shutdown",)), 0)
        self.assertTrue(self.host.close())
        self.assertTrue(self.host.close())  # idempotent: shared services close once
        self.assertEqual(self.project_host.calls.count(("shutdown",)), 1)
        self.assertEqual(bridge.stops, 1)
        for sid, controller, grant, mcp in zip(sids, controllers, grants, mcps):
            self.assertTrue(controller.closed)
            self.assertFalse(grant.active)
            self.assertFalse(mcp.active)
            stored = self.config.sessions.load(sid)
            self.assertIsNotNone(stored)
            self.assertEqual(stored.task["state"], "paused")
        for gate in gates:
            gate.set()

    def test_09_window_settings_recheck_every_running_controller_and_drafts_isolated(self):
        gate_a = threading.Event()
        gate_b = threading.Event()
        self.gates.extend([gate_a, gate_b])
        transport_a = TimedTransport()
        transport_a.gate = gate_a
        controller_a, sid_a = self.new_session(transport_a)
        transport_a.push(answer("A"))
        self.assertTrue(controller_a.send("任务 A"))
        transport_b = TimedTransport()
        transport_b.gate = gate_b
        controller_b, sid_b = self.new_session(transport_b)
        transport_b.push(answer("B"))
        self.assertTrue(controller_b.send("任务 B"))
        self.assertTrue(self.tick_until(lambda: bool(transport_a.started)
                                        and bool(transport_b.started)
                                        and controller_a._request is not None
                                        and controller_b._request is not None))
        self.host.set_viewed_session(sid_a)
        self.host.set_draft(sid_a, "会话 A 的草稿")
        self.host.set_draft(sid_b, "会话 B 的草稿")
        self.assertEqual(self.host.draft_for(sid_a), "会话 A 的草稿")
        self.assertEqual(self.host.draft_for(sid_b), "会话 B 的草稿")

        folder = self.root / "exports"
        folder.mkdir()
        self.config.set_directory(str(folder))
        self.host.notify_config_changed()
        for controller, sid in ((controller_a, sid_a), (controller_b, sid_b)):
            self.assertEqual(controller._directory, folder.resolve())
            self.assertTrue(any(event.get("code") == "grant_changed"
                                for event in self.events_for(sid, "notice")))

        self.config.chat_only = True
        self.host.notify_config_changed()
        for controller, sid in ((controller_a, sid_a), (controller_b, sid_b)):
            self.assertTrue(controller._config_chat_only_seen)
            self.assertEqual(controller.snapshot()["state"], "paused")
            self.assertTrue(any(event.get("code") == "chat_only"
                                for event in self.events_for(sid, "notice")))

        self.host.set_policy("ask")
        self.assertEqual(controller_a.policy, "ask")
        self.assertEqual(controller_b.policy, "ask")
        self.config.policy = "always"
        self.host.notify_config_changed()
        self.assertEqual(controller_a.policy, "always")
        self.assertEqual(controller_b.policy, "always")
        self.assertEqual(self.host.policy, "always")
        gate_a.set()
        gate_b.set()

    def test_10_shared_job_runner_is_exposed_as_3b_hook(self):
        if importlib.util.find_spec("bandscope.app.agent_jobs") is None:
            self.skipTest("job runner not present in this checkout")
        try:
            from bandscope.app.agent_jobs import JobRunner
        except Exception:
            self.skipTest("job runner not importable in this checkout")
        self.assertIsInstance(self.host.jobs, JobRunner)
        controller, session_id = self.new_session()
        self.assertIs(controller.jobs, self.host.jobs)
        self.assertEqual(controller.scope_ids()["session_id"], session_id)


if __name__ == "__main__":
    unittest.main()
