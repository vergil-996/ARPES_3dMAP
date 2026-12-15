"""Regression tests for de-harnessed BandScope Agent behavior.

Covers the four real analysis blockers observed in user sessions:
1. Unlimited cumulative observe_plot calls (LRU cache, no 16-image / 12 MB wall)
   and plot references surviving selection-box edits.
2. Consecutive operate_control calls (box_mode + 5 selection boxes) without
   self-inflicted target_changed / stale_target pauses.
3. No 5-minute segment wall-clock timeout, and pause -> resume cleanly continuing.
4. AUTO confirmation policy: only file exports and plugin installation prompt;
   observe_plot, operate_control, manage_view, commit_result and in-memory
   oneshot run automatically.
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication

from bandscope.agent import policy
from bandscope.agent.credentials import Provider, ProviderStore
from bandscope.agent.deepseek import ENDPOINT, MODEL
from bandscope.app.agent_operations import AgentSession
from bandscope.app.agent_task_controller import TaskController
from bandscope.core.crop_model import CropSelection
from tests.support.agent import isolated_agent
from tests.support.agent_vision import write_pocket_source
from tests.support.view_recipe import control_window


def _answer(text="完成"):
    return {"choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10}}


def _tool_reply(name, args, cid="c1"):
    return {"choices": [{"message": {"role": "assistant", "content": "",
                                     "tool_calls": [{"id": cid, "type": "function",
                                                     "function": {"name": name,
                                                                  "arguments": json.dumps(args)}}]}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10}}


class _Clock:
    def __init__(self, start=1000.0):
        self.t = float(start)

    def __call__(self):
        return self.t


class _ScriptedTransport:
    def __init__(self):
        self.queue = []
        self.calls = 0

    def push(self, *items):
        self.queue.extend(items)

    def __call__(self, settings, body, timeout, on_delta=None):
        self.calls += 1
        item = self.queue.pop(0) if self.queue else _answer("完成")
        return item(body) if callable(item) else item


class AgentDeharnessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.window = control_window()
        self.addCleanup(self.window.close)
        path = self.root / "sample.npz"
        write_pocket_source(path)
        self.assertTrue(self.window.load_data(str(path)))
        self.window.core.source_identity.future.result(timeout=20)
        self.window.setAttribute(Qt.WA_DontShowOnScreen)
        self.window.show()
        self.app.processEvents()
        self.window._rebuild_interactive_box = Mock()
        self.sid = self.window.source_manager.active_id
        self.pid = self.window.left_workspace.current_page_id
        self.out = self.root / "out"
        self.out.mkdir()

    def test_twenty_plus_plots_never_hit_plot_limit_and_survive_selection_edits(self):
        approve = Mock(return_value=True)
        session = AgentSession(self.window, [self.sid], self.out, mode="auto", approve_image=approve)
        self.addCleanup(session.revoke)
        target = {"source_id": self.sid, "page_id": self.pid}
        first_id = None
        for idx in range(22):
            receipt = session.call("observe_plot", dict(target, indices=[idx % 8]))
            self.assertTrue(receipt["ok"], receipt)
            png = session.take_image(receipt["image_id"])
            self.assertTrue(png.startswith(b"\x89PNG"))
            if first_id is None:
                first_id = receipt["image_id"]
        approve.assert_not_called()
        # Drawing selection boxes must not expire existing plot image_ids.
        boxes = self.window.selection_controller.page_selections
        boxes.add(self.pid, CropSelection("3d", ("X", "Y", "E"), (-0.2, 0.2, -0.2, 0.2, -0.5, 0.5)))
        followup = session.call("observe_plot", dict(target, image_id=first_id, region=[0.3, 0.3, 0.7, 0.7]))
        self.assertTrue(followup["ok"], followup)

    def test_consecutive_five_selection_boxes_never_self_lock_target_changed(self):
        config = isolated_agent(self.window, self.root)
        config.store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "test-only"))
        config.reload()
        transport = _ScriptedTransport()
        clock = _Clock()
        controller = TaskController(self.window, config, clock=clock, transport=transport)
        self.addCleanup(controller.close)
        controller.set_policy("auto")
        controller.toggle_source(self.sid, True)
        controller.set_target(self.sid, self.pid)

        # Turn 1: switch to box_mode, then add 5 selection boxes via operate_control.
        transport.push(_tool_reply("operate_control", {
            "control_id": "box_mode", "value": "box_select", "request_id": "box-mode"}, cid="c0"))
        for i in range(5):
            lo = -0.6 + i * 0.2
            box = json.dumps({"bounds": [lo, lo + 0.15, -0.2, 0.2, -0.5, 0.5], "name": f"k{i+1}"})
            transport.push(_tool_reply("operate_control", {
                "control_id": "selection", "value": box, "request_id": f"sel-{i}"}, cid=f"c{i+1}"))
        transport.push(_answer("已框出 5 个 k 点"))

        self.assertTrue(controller.send("帮我用框选工具框出价带顶的5个k点"))
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            controller.tick()
            self.app.processEvents()
            if controller.snapshot()["state"] in ("done", "stopped", "paused") and controller._request is None:
                break
            time.sleep(0.01)

        self.assertEqual(controller.snapshot()["state"], "done")
        notices = [e.get("code") for e in controller._ensure_session().entries if e.get("kind") == "notice"]
        self.assertNotIn("target_changed", notices)
        sel_entries = self.window.selection_controller.page_selections.entries_for_page(self.pid)
        self.assertEqual(len(sel_entries), 5)

    def test_long_run_no_five_minute_timeout_and_pause_resume_works(self):
        config = isolated_agent(self.window, self.root)
        config.store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "test-only"))
        config.reload()
        transport = _ScriptedTransport()
        clock = _Clock()
        controller = TaskController(self.window, config, clock=clock, transport=transport)
        self.addCleanup(controller.close)
        controller.set_policy("auto")
        controller.toggle_source(self.sid, True)
        controller.set_target(self.sid, self.pid)

        gate = threading.Event()
        self.addCleanup(gate.set)

        def first_reply(body):
            clock.t += 900.0  # 15 minutes > old 5-minute segment limit
            return _tool_reply("describe_page", {}, cid="c1")

        def second_reply(body):
            gate.wait(5.0)
            return _answer("恢复后完成")

        transport.push(first_reply, second_reply)
        self.assertTrue(controller.send("长时间分析"))
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and transport.calls < 2:
            controller.tick()
            self.app.processEvents()
            time.sleep(0.01)
        self.assertEqual(transport.calls, 2)
        self.assertEqual(controller.snapshot()["state"], "running")

        # Pause and resume even after 15+ minutes elapsed on fake clock.
        self.assertTrue(controller.pause())
        gate.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            controller.tick()
            self.app.processEvents()
            if controller.snapshot()["state"] == "paused":
                break
            time.sleep(0.01)
        self.assertEqual(controller.snapshot()["state"], "paused")
        clock.t += 600.0
        self.assertTrue(controller.resume())
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            controller.tick()
            self.app.processEvents()
            if controller.snapshot()["state"] == "done":
                break
            time.sleep(0.01)
        self.assertEqual(controller.snapshot()["state"], "done")
        notices = [e.get("code") for e in controller._ensure_session().entries if e.get("kind") == "notice"]
        self.assertNotIn("budget_exceeded", notices)

    def test_auto_policy_prompts_only_for_export_and_install(self):
        confirm = Mock(return_value=False)
        approve = Mock(return_value=True)
        session = AgentSession(self.window, [self.sid], self.out, mode="auto",
                               confirm=confirm, approve_image=approve)
        self.addCleanup(session.revoke)
        target = {"source_id": self.sid, "page_id": self.pid}
        # observe_plot, operate_control, commit_result auto-approve without prompting.
        self.assertTrue(session.call("observe_plot", dict(target, indices=[0]))["ok"])
        self.assertTrue(session.call("operate_control", dict(
            target, control_id="box_mode", value="box_select", request_id="op1"))["ok"])
        measured = session.call("measure", dict(target, operation="map", ranges={"E": [2, 3]}))
        self.assertTrue(measured["ok"], measured)
        committed = session.call("commit_result", dict(
            target, result_id=measured["result_id"], request_id="cm1",
            artifact="slice_xy", criterion="test"))
        self.assertTrue(committed["ok"], committed)
        confirm.assert_not_called()
        approve.assert_not_called()

        # export_1d MUST still ask for confirmation in AUTO mode.
        created = session.call("create_result", dict(target, action="energy_dos", request_id="dos1"))
        self.assertTrue(created["ok"], created)
        dos_page = session.call("describe_page", {"source_id": self.sid, "page_id": created["page_id"]})
        declined = session.call("export_1d", {
            "source_id": self.sid, "page_id": created["page_id"],
            "revision": dos_page["revision"], "request_id": "ex1",
            "kind": "data", "fmt": "csv", "filename": "dos.csv"})
        self.assertFalse(declined["ok"])
        self.assertEqual(declined["error_code"], "declined")
        confirm.assert_called_once()
        # Plugin installation remains click-only in all modes.
        self.assertEqual(policy.decide(policy.AUTO, policy.INSTALL), "click")


if __name__ == "__main__":
    unittest.main()
