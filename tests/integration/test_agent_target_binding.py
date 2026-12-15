# -*- coding: utf-8 -*-
"""Stage 2: processing target binding across two synthetic sources.

Session target is sample A while the main window shows sample B. Results must stay on A,
B must stay untouched, and invalid targets must stop the task without switching to B.
"""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.agent.credentials import Provider, ProviderStore
from bandscope.agent.deepseek import ENDPOINT, MODEL
from bandscope.agent.sessions import Session, SessionStore
from bandscope.app.agent_task_controller import TaskController
from bandscope.app.agent_operations import AgentSession
from bandscope.app.agent_target import TaskBinding
from bandscope.core.axis_interval import AxisInterval
from bandscope.app.analysis_operations import EdcAnalysisRequest, resolve_target
from bandscope.core.crop_model import CropSelection
from tests.integration.test_agent_task_controller import ScriptedTransport, answer, tool_reply
from tests.support.agent import MemoryStore, isolated_agent
from tests.support.agent_reference import (
    FRAMES, SELECTIONS, expected_edc, matches_expected, write_source,
)
from tests.support.view_recipe import control_window


class FakePluginHost:
    def __init__(self, window):
        self.window = window
        self.calls = []
        self.pages = []

    def plugin_actions(self):
        return ["plugin:demo:curves"]

    def plugin_handlers(self):
        return {"run_plugin_action": self.run}

    def run(self, args):
        self.calls.append(dict(args))
        page = self.window.add_plugin_curves_page(
            title="插件曲线", source_page_id=str(args.get("page_id") or ""),
            source_title="A", data_scope_id="full",
            params={"plugin_analysis": {}, "curves": {
                "xlabel": "E", "ylabel": "I",
                "series": [{"label": "c", "x_data": [0.0, 1.0], "y_data": [1.0, 2.0]}]}})
        if page is None:
            return {"ok": False, "error_code": "result_register_failed"}
        self.pages.append(page.page_id)
        return {"ok": True, "result": {
            "kind": "curves", "registered": True, "page_id": page.page_id,
            "title": page.title, "source_id": str(args.get("source_id") or "")}}


class TargetBindingScenario(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "out"
        self.out.mkdir()
        self.paths = {kind: write_source(self.root / ("source_%s.npz" % kind), kind) for kind in "AB"}
        self.window = w = control_window()
        self.addCleanup(w.close)
        self.ids, self.homes = {}, {}
        for kind in "AB":
            self.assertTrue(w.load_data(str(self.paths[kind])))
            w.core.source_identity.future.result(timeout=20)
            self.ids[kind] = w.source_manager.active_id
            self.homes[kind] = w.left_workspace.current_spec().page_id
            if kind == "A":
                for bounds in SELECTIONS:
                    w.selection_controller.page_selections.add(
                        self.homes["A"], CropSelection("3d", ("X", "Y", "E"), bounds))
                home = w.left_workspace.current_spec()
                slice_spec = w._build_canvas_axis_slice_spec(home, 2)
                self.slice_id = slice_spec.page_id
                w._add_page_inactive_to_active_session(slice_spec)
        # One selection on B's home page for the single-session flow.
        w.selection_controller.page_selections.add(
            self.homes["B"], CropSelection("3d", ("X", "Y", "E"), SELECTIONS[0]))
        self.assertEqual(w.source_manager.active_id, self.ids["B"])
        self.assertEqual(w.left_workspace.current_spec().page_id, self.homes["B"])
        store = MemoryStore()
        store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "test-only"))
        self.config = isolated_agent(w, self.root / "agent", store=store)
        self.config.reload()
        self.config.directory = str(self.out)
        self.events = []
        self.transport = ScriptedTransport()
        self.controller = TaskController(w, self.config, listener=self.events.append,
                                         transport=self.transport)
        self.controller.confirm = lambda name, args: True
        self.controller.approve_image = lambda png, page: True
        self.controller.set_policy("always")
        self.controller.select_session(None)
        for kind in "AB":
            self.controller.toggle_source(self.ids[kind], True)

    # ---------------------------------------------------------------- helpers

    def spin(self, cond, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.controller.tick()
            self.app.processEvents()
            if cond():
                return True
            time.sleep(.01)
        return cond()

    def wait_final(self, states=("done", "stopped", "paused")):
        ok = self.spin(lambda: self.controller.snapshot()["state"] in states
                       and self.controller._request is None)
        self.assertTrue(ok, "state=%s reason=%s snapshot=%s notices=%s entries=%s" % (
            self.controller.snapshot()["state"],
            getattr(self.controller.task, "reason", ""), self.controller.snapshot(),
            self.notices_text(), self.controller.session.entries[-6:]))
        return self.controller.snapshot()

    def send(self, text):
        self.assertTrue(self.controller.send(text))

    def bind(self, kind="A", page="home"):
        page_id = self.homes[kind] if page == "home" else self.slice_id
        self.assertTrue(self.controller.set_target(self.ids[kind], page_id))
        self.assertEqual(self.controller.snapshot()["target"]["status"], "ok")

    def card(self, card_id=None):
        for entry in reversed(self.controller.session.entries):
            if not isinstance(entry, dict) or entry.get("kind") != "choice":
                continue
            card = entry.get("card")
            if not isinstance(card, dict):
                continue
            if card_id is not None and str(card.get("id")) == str(card_id):
                return card
            if card_id is None and card.get("status") == "open":
                return card
        return None

    def wait_view_confirm(self):
        ok = self.spin(lambda: self.controller.snapshot()["state"] == "waiting_answer"
                       and isinstance(self.controller._view_confirm, dict))
        self.assertTrue(ok, "state=%s view_confirm=%s entries=%s" % (
            self.controller.snapshot()["state"], self.controller._view_confirm,
            self.controller.session.entries[-4:]))
        return self.controller._view_confirm

    def entries(self, kind=None, name=None, code=None):
        result = []
        for entry in self.controller.session.entries:
            if not isinstance(entry, dict):
                continue
            if kind is not None and entry.get("kind") != kind:
                continue
            if name is not None and entry.get("name") != name:
                continue
            if code is not None and entry.get("code") != code:
                continue
            result.append(entry)
        return result

    def notices_text(self):
        return [entry.get("text", "") for entry in self.entries("notice")]

    def state(self):
        manager = self.window.source_manager
        source_a = manager.get(self.ids["A"])
        source_b = manager.get(self.ids["B"])
        return dict(
            a_pages=tuple(getattr(source_a, "page_ids", ())),
            b_pages=tuple(getattr(source_b, "page_ids", ())),
            b_selections=len(self.window.selection_controller.page_selections.entries_for_page(
                self.homes["B"])),
            focus=self.window.left_workspace.current_spec().page_id,
            active=manager.active_id,
        )

    def show_page(self, kind, page_id):
        w = self.window
        if w.source_manager.active_id != self.ids[kind]:
            self.assertTrue(w.activate_source(self.ids[kind]))
        ws = w.left_workspace
        if ws.view_for_page(page_id) is None:
            self.assertIsNotNone(ws.open_view_for_page(page_id))
        ws.activate_page(page_id)
        self.assertEqual(ws.current_spec().page_id, page_id)
        self.assertIsNotNone(ws.view_for_page(page_id))
        self.assertEqual(ws.active_view_id, ws.view_for_page(page_id))

    def spec_of(self, source_id, page_id):
        manager = self.window.source_manager
        source = manager.get(source_id)
        if manager.active_id == source_id:
            spec = self.window.left_workspace.page_by_id(page_id)
            if spec is not None:
                return spec
        if source is not None:
            for spec in (((source.state or {}).get("workspace") or {}).get("pages") or ()):
                if str(spec.page_id) == page_id:
                    return spec
        return resolve_target(self.window, EdcAnalysisRequest(source_id, page_id)).spec

    def edc_script(self, *, request_id="edc-1", register=True, extra_describe=False):
        controller = self.controller

        def first(body):
            args = {"revision": controller._binding.revision, "request_id": request_id}
            if register:
                args["register"] = True
            return tool_reply("run_selection_edc", args)

        def describe_result(body):
            results = [json.loads(m["content"]) for m in body["messages"] if m.get("role") == "tool"]
            last = results[-1]
            return tool_reply("describe_page", {"page_id": last["result_page_id"]}, cid="c2")

        if extra_describe:
            return [first, describe_result, answer("完成")]
        return [first, answer("完成")]

    # ---------------------------------------------------------------- tests

    def test_01_session_target_a_result_stays_on_a_while_b_is_displayed(self):
        w, ids, homes = self.window, self.ids, self.homes
        self.bind("A", "home")
        before = self.state()
        b_spec = self.spec_of(ids["B"], homes["B"])
        b_params = repr(sorted((b_spec.params or {}).keys()))
        votes = []
        controller = self.controller

        def first(body):
            votes.append(controller._binding.selection_ids)
            return tool_reply("run_selection_edc", {
                "revision": controller._binding.revision, "request_id": "edc-1", "register": True})

        def describe_created(body):
            results = [json.loads(m["content"]) for m in body["messages"] if m.get("role") == "tool"]
            return tool_reply("describe_page", {"page_id": results[-1]["result_page_id"]}, cid="c2")

        self.transport.push(first, describe_created, answer("已完成"))
        self.send("提取一条能量曲线")
        self.wait_final(("done",))
        self.assertEqual(votes, [("1", "2")])
        steps = self.entries("tool", name="run_selection_edc")
        self.assertTrue(steps)
        receipt = steps[-1]["result"]
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["source_id"], ids["A"])
        result_id = receipt["result_page_id"]
        self.assertTrue(result_id)
        # The result belongs to A, under A's source page, and the independent EDC matches.
        self.assertEqual(w.source_manager.owner_of(result_id), ids["A"])
        spec = self.spec_of(ids["A"], result_id)
        self.assertEqual(str(spec.source_page_id), homes["A"])
        params = spec.params or {}
        curves = [params["base_curve"], *params["overlay_curves"]]
        self.assertEqual(len(curves), len(SELECTIONS))
        for index, bounds in enumerate(SELECTIONS):
            want_energy, want = expected_edc(self.paths["A"], bounds, FRAMES)
            self.assertTrue(matches_expected(np.asarray(curves[index]["x_data"], dtype=float),
                                             np.asarray(curves[index]["y_data"], dtype=float),
                                             want_energy, want), "curve %d" % index)
        other_energy, other = expected_edc(self.paths["B"], SELECTIONS[0], FRAMES)
        self.assertFalse(matches_expected(np.asarray(curves[0]["x_data"], dtype=float),
                                          np.asarray(curves[0]["y_data"], dtype=float),
                                          other_energy, other))
        # The task-created result page is addressable by page_id alone.
        described = self.entries("tool", name="describe_page")[-1]["result"]
        self.assertTrue(described["ok"], described)
        self.assertEqual(described["page_id"], result_id)
        # B and the displayed view are unchanged.
        after = self.state()
        self.assertEqual((after["focus"], after["active"]), (homes["B"], ids["B"]))
        self.assertEqual(after["b_pages"], before["b_pages"])
        self.assertEqual(after["b_selections"], 1)
        self.assertEqual(repr(sorted((self.spec_of(ids["B"], homes["B"]).params or {}).keys())),
                         b_params)
        self.assertEqual(len(after["a_pages"]), len(before["a_pages"]) + 1)
        self.assertEqual(self.controller.snapshot()["target"]["source_id"], ids["A"])

    def test_02_explicit_other_authorized_page_allowed_and_unauthorized_rejected(self):
        w, ids, homes = self.window, self.ids, self.homes
        self.bind("A", "home")
        self.transport.push(
            tool_reply("describe_page", {"source_id": ids["B"], "page_id": homes["B"]}),
            answer("已读取 B"))
        self.send("查看另一张已授权图")
        self.wait_final(("done",))
        ok = self.entries("tool", name="describe_page")[-1]["result"]
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(ok["source_id"], ids["B"])
        self.assertEqual(ok["page_id"], homes["B"])
        # Unauthorized source is still rejected.
        self.controller.toggle_source(ids["B"], False)
        self.transport.push(
            tool_reply("describe_page", {"source_id": ids["B"], "page_id": homes["B"]}),
            answer("无权限"))
        self.send("再查未授权图")
        self.wait_final(("done", "paused"))
        denied = self.entries("tool", name="describe_page")[-1]["result"]
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error_code"], "not_authorized")

    def test_02b_switching_view_executes_without_view_confirm_card(self):
        w, ids, homes = self.window, self.ids, self.homes
        self.bind("A", "home")
        self.transport.push(
            tool_reply("manage_view", {"action": "switch_source", "request_id": "mv-1"}),
            answer("已切换"))
        self.send("切换到这张图")
        self.wait_final(("done",))
        allowed = self.entries("tool", name="manage_view")[-1]["result"]
        self.assertTrue(allowed["ok"], allowed)
        self.assertEqual(w.source_manager.active_id, ids["A"])
        self.assertEqual(w.left_workspace.current_spec().page_id, homes["A"])
        self.assertIsNone(self.controller._view_confirm)

    def test_18_manage_view_actions_execute_without_consent_interrogation(self):
        w, ids, homes = self.window, self.ids, self.homes
        slice_id = self.slice_id
        if w.source_manager.active_id != ids["A"]:
            self.assertTrue(w.activate_source(ids["A"]))
        w.left_workspace.activate_page(slice_id)
        self.bind("A", "home")
        for action in ("activate", "zoom", "unzoom", "close"):
            self.transport.push(
                tool_reply("manage_view", {"action": action, "request_id": "mv-" + action}),
                answer("完成"))
            self.send("调整视图 " + action)
            self.wait_final(("done",))
            receipt = self.entries("tool", name="manage_view")[-1]["result"]
            self.assertTrue(receipt["ok"], receipt)
            self.assertIsNone(self.controller._view_confirm)

    def test_19_mcp_like_session_rejects_source_page_mismatch_and_allows_owned_page(self):
        w, ids, homes = self.window, self.ids, self.homes
        calls = []

        def handler(args):
            calls.append(dict(args))
            return {"ok": True, "summary": "已读取"}

        session = AgentSession(w, [ids["A"]], self.out, mode="always")
        self.addCleanup(session.revoke)
        session.lock_to_analysis()
        session.set_context("analysis", None, oneshot=False,
                            plugin_actions=["plugin:demo:curves"], chat_only=False)
        session.set_handlers({"run_plugin_action": handler})
        session.binding = None
        session.binding_required = False
        session.target_invalid = False
        action = {"action_id": "plugin:demo:curves", "request_id": "mcp-0",
                  "source_id": ids["B"], "page_id": homes["B"]}
        denied = session.call("run_plugin_action", action)
        self.assertEqual(denied["error_code"], "not_authorized")
        self.assertEqual(calls, [])
        denied_desc = session.call("describe_page", {
            "source_id": ids["B"], "page_id": homes["B"]})
        self.assertEqual(denied_desc["error_code"], "not_authorized")
        bad = session.call("run_plugin_action", {
            "action_id": "plugin:demo:curves", "request_id": "mcp-1",
            "source_id": ids["A"], "page_id": homes["B"]})
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error_code"], "source_page_mismatch")
        self.assertIn("不属于", bad.get("message", ""))
        self.assertIs(bad.get("executed"), False)
        self.assertEqual(calls, [])
        bad_desc = session.call("describe_page", {
            "source_id": ids["A"], "page_id": homes["B"]})
        self.assertEqual(bad_desc["error_code"], "source_page_mismatch")
        good_desc = session.call("describe_page", {
            "source_id": ids["A"], "page_id": homes["A"]})
        self.assertTrue(good_desc["ok"], good_desc)
        self.assertEqual(good_desc["page_id"], homes["A"])
        good_action = session.call("run_plugin_action", {
            "action_id": "plugin:demo:curves", "request_id": "mcp-2",
            "source_id": ids["A"], "page_id": homes["A"]})
        self.assertTrue(good_action["ok"], good_action)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["source_id"], ids["A"])
        self.assertEqual(calls[0]["page_id"], homes["A"])

    def test_20_authoring_page_tool_returns_plain_guidance(self):
        session = AgentSession(self.window, [self.ids["A"]], self.out, mode="always")
        self.addCleanup(session.revoke)
        session.set_context("authoring", None, oneshot=False, plugin_actions=(),
                            chat_only=False)
        receipt = session.call("describe_page", {})
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["error_code"], "not_authorized")
        self.assertIn("插件制作", receipt["message"])
        self.assertIn("选择处理对象", receipt["message"])
        self.assertIn("处理当前显示的图", receipt["message"])
        self.assertIn("处理当前显示的图", receipt["next_action"])

    def test_03_process_current_displayed_figure_respects_authorization(self):
        w, ids, homes = self.window, self.ids, self.homes
        self.bind("A", "home")
        self.transport.push(answer("好的"))
        self.send("处理当前显示的图")
        self.wait_final(("done",))
        self.assertEqual(self.controller._target["source_id"], ids["B"])
        self.assertEqual(self.controller._target["page_id"], homes["B"])
        self.assertEqual(self.controller._binding.source_id, ids["B"])
        stored = self.config.sessions.load(self.controller.session.id)
        self.assertEqual(stored.target["page_id"], homes["B"])
        # Unauthorized current page: notify and never switch the target to another figure.
        before = dict(self.controller._target)
        self.controller.toggle_source(ids["B"], False)
        self.transport.push(answer("知道了"))
        self.send("处理当前显示的图")
        self.wait_final(("done",))
        self.assertEqual(self.controller._target, before)
        self.assertIsNone(self.controller._binding)
        self.assertTrue(any("还没有允许助手使用" in text for text in self.notices_text()))
        self.assertEqual(self.controller.session.entries[-1].get("kind"), "assistant")

    def test_04_switching_view_right_after_send_keeps_the_original_binding(self):
        w, ids, homes = self.window, self.ids, self.homes
        self.bind("A", "home")
        self.transport.push(*self.edc_script(request_id="edc-4"))
        self.send("提取一条能量曲线")
        # Immediately browse to A's XY slice page while the task has just been sent.
        self.assertTrue(w.activate_source(ids["A"]))
        self.slice_id = self.spec_of(ids["A"], self.slice_id).page_id
        w.left_workspace.activate_page(self.slice_id)
        self.assertEqual(w.left_workspace.current_spec().page_id, self.slice_id)
        self.wait_final(("done",))
        receipt = self.entries("tool", name="run_selection_edc")[-1]["result"]
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["source_id"], ids["A"])
        spec = self.spec_of(ids["A"], receipt["result_page_id"])
        self.assertEqual(str(spec.source_page_id), homes["A"])
        # The user keeps looking at the newly chosen page; the result was not displayed over it.
        self.assertEqual(w.left_workspace.current_spec().page_id, self.slice_id)
        self.assertEqual(w.source_manager.owner_of(receipt["result_page_id"]), ids["A"])
        self.assertEqual(self.controller._binding.page_id, homes["A"])
        self.assertEqual(self.controller._binding.source_id, ids["A"])

    def test_05_closed_view_still_allows_background_result_without_stealing_screen(self):
        w, ids, homes = self.window, self.ids, self.homes
        self.bind("A", "home")
        # Close A's view while the page stays in A; then look at B again.
        self.assertTrue(w.activate_source(ids["A"]))
        view_id = w.left_workspace.view_for_page(homes["A"])
        self.assertTrue(w.left_workspace.close_view(view_id))
        self.assertIsNone(w.left_workspace.view_for_page(homes["A"]))
        self.assertTrue(w.activate_source(ids["B"]))
        before = self.state()
        self.transport.push(*self.edc_script(request_id="edc-5"))
        self.send("提取一条能量曲线")
        self.wait_final(("done",))
        receipt = self.entries("tool", name="run_selection_edc")[-1]["result"]
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(w.source_manager.owner_of(receipt["result_page_id"]), ids["A"])
        after = self.state()
        self.assertEqual((after["focus"], after["active"]), (homes["B"], ids["B"]))
        self.assertEqual(after["b_pages"], before["b_pages"])
        self.assertEqual(len(after["a_pages"]), len(before["a_pages"]) + 1)
        # The result was only registered; it has no view on A.
        self.assertIsNone(w.left_workspace.view_for_page(receipt["result_page_id"]))

    def test_06_deleted_page_closed_source_and_revoked_grant_stop_without_touching_b(self):
        w, ids, homes = self.window, self.ids, self.homes
        # (a) Page deleted after the binding was fixed.
        self.bind("A", "slice")
        slice_id = self.slice_id
        before = self.state()
        self.controller.send("提取一条能量曲线")
        self.assertTrue(w.activate_source(ids["A"]))
        self.assertTrue(w.left_workspace.delete_page(slice_id))
        self.assertTrue(w.activate_source(ids["B"]))
        after_delete = self.state()
        self.spin(lambda: self.controller.snapshot()["state"] == "stopped")
        self.assertEqual(self.controller.snapshot()["state"], "stopped")
        self.assertTrue(any("被删除" in text and "这次任务到此停下。已完成的结果保留。" in text
                            for text in self.notices_text()), self.notices_text())
        self.assertEqual(self.state()["a_pages"], after_delete["a_pages"])
        self.assertEqual(self.state()["b_pages"], after_delete["b_pages"])
        self.assertEqual((self.state()["focus"], self.state()["active"]),
                         (self.homes["B"], self.ids["B"]))
        self.assertFalse(self.entries("tool"))
        # (b) Closing A's source while a bound task is active.
        self.controller.select_session(None)
        for kind in "AB":
            self.controller.toggle_source(ids[kind], True)
        self.bind("A", "home")
        before = self.state()
        self.controller.send("提取一条能量曲线")
        self.assertTrue(w.close_source(ids["A"]))
        self.spin(lambda: self.controller.snapshot()["state"] == "stopped")
        texts = self.notices_text()
        self.assertTrue(any(("被关闭" in text or "不再允许使用" in text)
                            and "这次任务到此停下。已完成的结果保留。" in text for text in texts), texts)
        self.assertEqual(self.state()["b_pages"], before["b_pages"])
        self.assertEqual(self.controller._binding, None)
        # Restore A for the revocation case by reloading it.
        self.assertTrue(w.load_data(str(self.paths["A"])))
        w.core.source_identity.future.result(timeout=20)
        self.ids["A"] = w.source_manager.active_id
        self.homes["A"] = w.left_workspace.current_spec().page_id
        self.controller.select_session(None)
        for kind in "AB":
            self.controller.toggle_source(self.ids[kind], True)
        self.bind("A", "home")
        before = self.state()
        self.controller.send("提取一条能量曲线")
        self.assertTrue(self.controller.toggle_source(self.ids["A"], False))
        self.spin(lambda: self.controller.snapshot()["state"] == "stopped")
        self.assertTrue(any("不再允许使用" in text and "这次任务到此停下。已完成的结果保留。" in text
                            for text in self.notices_text()), self.notices_text())
        self.assertEqual(self.state()["b_pages"], before["b_pages"])
        self.assertFalse(self.entries("tool", name="run_selection_edc"))

    def test_07_selection_change_refreshes_binding_without_pausing(self):
        w, ids, homes = self.window, self.ids, self.homes
        self.bind("A", "home")
        old_revision = self.controller._binding.revision if self.controller._binding else ""
        selectors = w.selection_controller.page_selections
        self.transport.push(tool_reply("describe_page", {}), answer("已按最新状态继续"))
        self.send("提取一条能量曲线")
        selectors.remove(homes["A"], 2)
        selectors.add(homes["A"], CropSelection("3d", ("X", "Y", "E"), (0.0, 0.5, -1.0, 1.0, -0.5, 0.5)))
        self.wait_final(("done",))
        self.assertEqual(self.controller.snapshot()["state"], "done")
        self.assertFalse(any("按新的状态继续吗？" in text for text in self.notices_text()))
        self.assertNotEqual(self.controller._binding.revision, old_revision)
        current = tuple(str(item.selection_id) for item in selectors.entries_for_page(homes["A"]))
        self.assertEqual(self.controller._binding.selection_ids, current)

    def test_08_changing_target_while_running_only_affects_the_next_task(self):
        w, ids, homes = self.window, self.ids, self.homes
        self.bind("A", "home")
        gate = self.transport.gate = threading.Event()
        self.addCleanup(gate.set)
        self.transport.push(*self.edc_script(request_id="edc-8"))
        self.send("提取一条能量曲线")
        self.spin(lambda: self.controller._request is not None)
        self.assertEqual(self.controller._binding.source_id, ids["A"])
        # Saying "process the current figure" while running changes the next target, not this task.
        self.assertTrue(self.controller.send("处理当前显示的图"))
        self.assertIn("当前任务仍处理「", " ".join(self.notices_text()))
        self.assertEqual(self.controller._binding.page_id, homes["A"])
        self.assertEqual(self.controller._target["source_id"], ids["B"])
        self.assertEqual(self.controller._target["page_id"], homes["B"])
        # Manual target change while running behaves the same way.
        self.assertTrue(self.controller.set_target(ids["B"], homes["B"]))
        self.assertEqual(self.controller._binding.source_id, ids["A"])
        gate.set()
        self.wait_final(("done",))
        receipt = self.entries("tool", name="run_selection_edc")[-1]["result"]
        self.assertEqual(receipt["source_id"], ids["A"])
        self.assertEqual(w.source_manager.owner_of(receipt["result_page_id"]), ids["A"])
        # The next task uses the new target B.
        self.transport.gate = None
        self.transport.push(tool_reply("describe_page", {}), answer("完成"))
        self.send("提取一条能量曲线")
        self.wait_final(("done",))
        self.assertEqual(self.controller._binding.source_id, ids["B"])
        self.assertEqual(self.controller._binding.page_id, homes["B"])

    def test_09_completion_notice_offers_result_only_when_clicked(self):
        w, ids, homes = self.window, self.ids, self.homes
        self.bind("A", "home")
        self.transport.push(*self.edc_script(request_id="edc-9"))
        self.send("提取一条能量曲线")
        self.wait_final(("done",))
        receipt = self.entries("tool", name="run_selection_edc")[-1]["result"]
        pid = receipt["result_page_id"]
        notices = [entry for entry in self.entries("notice")
                   if entry.get("code") == "result_ready"]
        self.assertEqual(len(notices), 1, self.notices_text())
        notice = notices[0]
        target_spec = self.spec_of(ids["A"], pid)
        self.assertEqual(notice.get("result_page_id"), pid)
        self.assertEqual(notice.get("result_title"), target_spec.title)
        self.assertIn(target_spec.title, notice.get("text", ""))
        # Before clicking, the main view stays on B.
        self.assertEqual(self.controller.snapshot()["state"], "done")
        self.assertEqual(w.left_workspace.current_spec().page_id, homes["B"])
        self.assertEqual(w.source_manager.active_id, ids["B"])
        # Clicking "查看结果" switches to A and displays the result page.
        self.assertTrue(self.controller.open_result(pid))
        self.assertEqual(w.source_manager.active_id, ids["A"])
        self.assertEqual(w.left_workspace.current_spec().page_id, pid)
        self.assertIsNotNone(w.left_workspace.view_for_page(pid))

    def test_10_old_session_compatibility_and_invalid_restart_target_is_unconfirmed(self):
        store = self.config.sessions
        store.root.mkdir(parents=True, exist_ok=True)
        old = Session(title="旧会话", entries=[{"kind": "user", "text": "旧问题"}])
        data = old.to_dict()
        data.pop("target", None)
        path = store.root / (old.id + ".json")
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.assertTrue(self.controller.select_session(old.id))
        self.assertIsNone(self.controller._target)
        self.assertEqual(self.controller.snapshot()["target"]["status"], "none")
        self.transport.push(answer("你好"))
        self.send("你好")
        self.wait_final(("done",))
        # A saved target whose ids no longer exist is not guessed by matching titles.
        stale = Session(title="重启", target={
            "source_id": "f" * 32, "page_id": "e" * 32,
            "page_title": self.spec_of(self.ids["B"], self.homes["B"]).title,
            "sample_alias": "样品 A", "data_scope_id": "full", "pinned_at": time.time()})
        store.save(stale)
        self.assertTrue(self.controller.select_session(stale.id))
        self.assertEqual(self.controller.snapshot()["target"]["status"], "unconfirmed")
        self.assertEqual(self.controller._target["source_id"], "f" * 32)
        self.transport.push(answer("好的"))
        self.send("提取一条能量曲线")
        self.wait_final(("done",))
        self.assertIsNone(self.controller._binding)
        self.assertEqual(self.controller._target["source_id"], "f" * 32)
        self.assertEqual(self.controller.snapshot()["target"]["status"], "unconfirmed")

    def test_11_qna_and_authoring_need_no_target_and_missing_target_is_no_target(self):
        w, ids, homes = self.window, self.ids, self.homes
        # Q&A with no authorized sources and no target still works.
        self.controller.toggle_source(ids["A"], False)
        self.controller.toggle_source(ids["B"], False)
        self.transport.push(answer("你好，我可以回答。"))
        self.send("你好")
        self.wait_final(("done",))
        self.assertEqual(self.controller.snapshot()["state"], "done")
        self.assertIsNone(self.controller._binding)
        # Plugin authoring does not require a selected page either.
        self.controller.select_session(None)
        self.assertTrue(self.controller.set_work_mode("authoring"))
        self.transport.push(answer("好的，先了解需求。"))
        self.send("帮我做一个插件")
        self.wait_final(("done",))
        self.assertEqual(self.controller.snapshot()["state"], "done")
        self.assertIsNone(self.controller._binding)
        # Unauthorized source is rejected; authorized source works even without pre-pinned target.
        self.controller.select_session(None)
        self.assertTrue(self.controller.set_work_mode("analysis"))
        self.controller.toggle_source(ids["A"], True)
        self.controller.toggle_source(ids["B"], False)
        before = self.state()
        self.transport.push(tool_reply("describe_page", {
            "source_id": ids["B"], "page_id": homes["B"]}))
        self.send("提取一条能量曲线")
        self.wait_final(("done", "paused"))
        failed = self.entries("tool", name="describe_page")[-1]["result"]
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["error_code"], "not_authorized")
        self.assertEqual(self.state(), before)
        self.controller.stop()
        # Authorized explicit page succeeds even when saved target was stale.
        self.controller.toggle_source(ids["B"], True)
        stale = Session(title="未确认", target={
            "source_id": "9" * 32, "page_id": "8" * 32, "page_title": "旧页",
            "sample_alias": "旧样品", "data_scope_id": "full", "pinned_at": time.time()})
        store = self.config.sessions
        store.save(stale)
        self.assertTrue(self.controller.select_session(stale.id))
        self.transport.push(tool_reply("describe_page", {
            "source_id": ids["B"], "page_id": homes["B"]}), answer("已读取"))
        self.send("提取一条能量曲线")
        self.wait_final(("done",))
        ok = self.entries("tool", name="describe_page")[-1]["result"]
        self.assertTrue(ok["ok"], ok)

    def test_12_single_session_flow_with_current_page_opens_and_activates_result(self):
        w, ids, homes = self.window, self.ids, self.homes
        # New session without target: current displayed page B is authorized and becomes the target.
        self.assertIsNone(self.controller._target)
        self.transport.push(*self.edc_script(request_id="edc-12"))
        self.send("提取一条能量曲线")
        self.wait_final(("done",))
        self.assertEqual(self.controller._target["source_id"], ids["B"])
        self.assertEqual(self.controller._target["page_id"], homes["B"])
        self.assertEqual(self.controller._binding.source_id, ids["B"])
        receipt = self.entries("tool", name="run_selection_edc")[-1]["result"]
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["source_id"], ids["B"])
        pid = receipt["result_page_id"]
        spec = self.spec_of(ids["B"], pid)
        self.assertEqual(str(spec.source_page_id), homes["B"])
        curve = spec.params["base_curve"]
        want_energy, want = expected_edc(self.paths["B"], SELECTIONS[0], FRAMES)
        self.assertTrue(matches_expected(np.asarray(curve["x_data"], dtype=float),
                                         np.asarray(curve["y_data"], dtype=float),
                                         want_energy, want))
        # When the binding page is displayed, the result opens and activates as before.
        self.assertEqual(w.left_workspace.current_spec().page_id, pid)
        self.assertIsNotNone(w.left_workspace.view_for_page(pid))
        self.assertFalse(any(entry.get("code") == "result_ready"
                             for entry in self.entries("notice")))


    def test_13_slice_page_binding_matches_values_source_parent_selection_and_frames(self):
        w, ids, homes = self.window, self.ids, self.homes
        slice_id = self.slice_id
        selectors = w.selection_controller.page_selections
        slice_bounds = ((-0.9, -0.3, -1.5, 0.5), (0.2, 0.8, 0.0, 1.8))
        for bounds in slice_bounds:
            selectors.add(slice_id, CropSelection("2d", ("X", "Y"), bounds))
        slice_entries = selectors.entries_for_page(slice_id)
        self.assertTrue(slice_entries)
        self.bind("A", "slice")
        self.assertEqual(self.controller._target["page_id"], slice_id)
        self.assertEqual(self.controller._target["source_id"], ids["A"])
        before_b = self.state()["b_pages"]
        votes = []
        controller = self.controller

        def first(body):
            votes.append((controller._binding.page_id, controller._binding.selection_ids,
                          controller._binding.frame_indices))
            return tool_reply("run_selection_edc", {
                "revision": controller._binding.revision, "request_id": "edc-slice",
                "register": True})

        def describe_created(body):
            results = [json.loads(m["content"]) for m in body["messages"] if m.get("role") == "tool"]
            return tool_reply("describe_page", {"page_id": results[-1]["result_page_id"]}, cid="c2")

        self.transport.push(first, describe_created, answer("已完成"))
        self.send("提取一条能量曲线")
        self.wait_final(("done",))
        self.assertEqual(self.controller._binding.page_id, slice_id)
        self.assertEqual(self.controller._binding.source_id, ids["A"])
        self.assertEqual(votes[0][0], slice_id)
        self.assertEqual(votes[0][1], tuple(str(e.selection_id) for e in slice_entries))
        self.assertEqual(votes[0][2], FRAMES)
        receipt = self.entries("tool", name="run_selection_edc")[-1]["result"]
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["source_id"], ids["A"])
        result_id = receipt["result_page_id"]
        self.assertEqual(w.source_manager.owner_of(result_id), ids["A"])
        spec = self.spec_of(ids["A"], result_id)
        self.assertEqual(str(spec.source_page_id), slice_id)
        params = spec.params or {}
        curves = [params["base_curve"], *params["overlay_curves"]]
        self.assertEqual(len(curves), len(slice_bounds))
        for index, bounds in enumerate(slice_bounds):
            want_energy, want = expected_edc(self.paths["A"], (*bounds, -1.0, 1.0), FRAMES)
            self.assertTrue(matches_expected(np.asarray(curves[index]["x_data"], dtype=float),
                                             np.asarray(curves[index]["y_data"], dtype=float),
                                             want_energy, want), "curve %d" % index)
        other_energy, other = expected_edc(
            self.paths["B"], (*slice_bounds[0], -1.0, 1.0), FRAMES)
        self.assertFalse(matches_expected(np.asarray(curves[0]["x_data"], dtype=float),
                                          np.asarray(curves[0]["y_data"], dtype=float),
                                          other_energy, other))
        metadata = params.get("curve_metadata") or []
        self.assertEqual([str(item.get("selection_id")) for item in metadata],
                         [str(e.selection_id) for e in slice_entries])
        for item in metadata:
            self.assertEqual(tuple(item.get("source_t_indices") or ()), FRAMES)
        described = self.entries("tool", name="describe_page")[-1]["result"]
        self.assertTrue(described["ok"], described)
        self.assertEqual(described["page_id"], result_id)
        after = self.state()
        self.assertEqual((after["focus"], after["active"]), (homes["B"], ids["B"]))
        self.assertEqual(after["b_pages"], before_b)

    def test_14_plugin_action_uses_binding_and_registers_result_pages(self):
        w, ids, homes = self.window, self.ids, self.homes
        self.bind("A", "home")
        self.controller.toggle_source(ids["B"], False)
        before_b = self.state()["b_pages"]
        host = FakePluginHost(w)
        self.controller.project_host = host

        def first(body):
            return tool_reply("run_plugin_action", {
                "action_id": "plugin:demo:curves", "request_id": "pa-1"})

        def describe_result(body):
            results = [json.loads(m["content"]) for m in body["messages"] if m.get("role") == "tool"]
            pid = results[-1]["result"]["page_id"]
            return tool_reply("describe_page", {"page_id": pid}, cid="c2")

        self.transport.push(first, describe_result, answer("完成"))
        self.send("运行插件动作")
        self.wait_final(("done",))
        self.assertEqual(len(host.calls), 1)
        self.assertEqual(host.calls[0]["source_id"], ids["A"])
        self.assertEqual(host.calls[0]["page_id"], homes["A"])
        receipt = self.entries("tool", name="run_plugin_action")[-1]["result"]
        self.assertTrue(receipt["ok"], receipt)
        pid = receipt["result"]["page_id"]
        self.assertEqual(w.source_manager.owner_of(pid), ids["A"])
        self.assertIn((ids["A"], pid), self.controller._binding.created_pages)
        described = self.entries("tool", name="describe_page")[-1]["result"]
        self.assertTrue(described["ok"], described)
        self.assertEqual(described["page_id"], pid)
        notices = [entry for entry in self.entries("notice")
                   if entry.get("code") == "result_ready"]
        self.assertEqual(len(notices), 1, self.notices_text())
        self.assertEqual(notices[0].get("result_page_id"), pid)
        # An explicit page from unauthorized source B is rejected.
        self.transport.push(tool_reply("run_plugin_action", {
            "action_id": "plugin:demo:curves", "request_id": "pa-2",
            "source_id": ids["B"], "page_id": homes["B"]}), answer("没有改用 B"))
        self.send("运行插件动作")
        self.wait_final(("done", "paused"))
        refused = self.entries("tool", name="run_plugin_action")[-1]["result"]
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["error_code"], "not_authorized")
        self.assertEqual(len(host.calls), 1)
        after = self.state()
        self.assertEqual(after["b_pages"], before_b)
        self.assertEqual(after["b_selections"], 1)

    def test_15_oneshot_inputs_respect_source_authorization_and_default_to_binding(self):
        w, ids, homes = self.window, self.ids, self.homes
        self.bind("A", "home")
        self.controller.toggle_source(ids["B"], False)
        runner_calls = []

        def runner(window, args, *, sources, directory, cancelled=None):
            runner_calls.append((args, sorted(sources)))
            return {"ok": True, "summary": "oneshot ok", "outputs": [{"name": "out"}]}

        self.controller._oneshot_runner = runner
        base = {
            "request_id": "os-bad",
            "inputs": [{"name": "curve", "kind": "curve",
                        "source_id": ids["B"], "page_id": homes["B"]}],
            "code": "def compute(inputs, params):\n    return {'out': inputs['curve']['data']}",
            "params": {},
            "outputs": [{"name": "out", "kind": "curve"}],
        }
        self.transport.push(
            tool_reply("run_oneshot_code", {
                **base, "request_id": "os-fill",
                "inputs": [{"name": "curve", "kind": "curve"}]}),
            answer("完成"))
        self.send("请用一次性代码帮我拟合这条曲线")
        self.wait_final(("done",))
        receipts = [entry["result"] for entry in self.entries("tool", name="run_oneshot_code")]
        self.assertEqual(len(receipts), 1)
        self.assertTrue(receipts[0]["ok"], receipts[0])
        self.assertEqual(len(runner_calls), 1)
        sent = runner_calls[0][0]
        self.assertEqual(sent["inputs"][0]["source_id"], ids["A"])
        self.assertEqual(sent["inputs"][0]["page_id"], homes["A"])
        # Unauthorized source B is rejected.
        self.transport.push(tool_reply("run_oneshot_code", base))
        self.send("请用一次性代码拟合未授权源")
        self.wait_final(("done", "paused"))
        denied = self.entries("tool", name="run_oneshot_code")[-1]["result"]
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error_code"], "not_authorized")
        self.assertEqual(len(runner_calls), 1)

    def test_16_authoring_and_chat_only_tasks_do_not_bind_or_stop_on_source_close(self):
        w, ids, homes = self.window, self.ids, self.homes
        self.assertIsNone(self.controller._target)
        self.assertTrue(self.controller.set_work_mode("authoring"))
        gate = self.transport.gate = threading.Event()
        self.addCleanup(gate.set)
        self.transport.push(answer("开始制作"))
        self.send("帮我做一个插件")
        self.spin(lambda: self.controller._request is not None)
        self.assertIsNone(self.controller._binding)
        self.assertIsNone(self.controller._target)
        before = self.state()
        self.assertTrue(w.close_source(ids["A"]))
        self.controller.tick()
        self.assertEqual(self.controller.snapshot()["state"], "running")
        self.assertFalse(any(entry.get("code") == "target_invalid"
                             for entry in self.entries("notice")))
        gate.set()
        self.transport.gate = None
        self.wait_final(("done",))
        self.assertIsNone(self.controller._binding)
        self.assertEqual(self.state()["b_pages"], before["b_pages"])
        # Chat-only tasks do not bind either.
        self.controller.select_session(None)
        self.config.chat_only = True
        self.assertTrue(self.controller.set_work_mode("analysis"))
        self.transport.push(answer("只能问答"))
        self.send("你好")
        self.wait_final(("done",))
        self.assertIsNone(self.controller._binding)
        self.assertIsNone(self.controller._target)

    def test_17_frame_axis_and_data_changes_refresh_binding_without_pausing(self):
        w, ids, homes = self.window, self.ids, self.homes
        self.bind("A", "home")
        home_spec = self.spec_of(ids["A"], homes["A"])
        home_spec.params["time_interval"] = AxisInterval.from_indices(
            w.core.coords["delay"], 0, 1, locked=True, axis_key="delay").as_dict()
        source_a = w.source_manager.get(ids["A"])
        core_a = (source_a.state or {}).get("core")
        self.assertIsNotNone(core_a)
        core_a.coords["X"] = np.asarray(core_a.coords["X"], dtype=float) * 1.0001
        self.transport.push(tool_reply("describe_page", {}), answer("已完成"))
        self.send("提取一条能量曲线")
        self.wait_final(("done",))
        self.assertEqual(self.controller.snapshot()["state"], "done")
        self.assertFalse(any("按新的状态继续吗？" in text for text in self.notices_text()))

    def test_21_closing_active_and_inactive_views_succeeds_without_consent_card(self):
        w, ids, homes = self.window, self.ids, self.homes
        home = homes["A"]
        self.show_page("A", home)
        self.bind("A", "home")
        self.transport.push(
            tool_reply("manage_view", {"action": "close", "request_id": "close-active-1"}),
            answer("已关闭"))
        self.send("关闭当前视图")
        self.wait_final(("done",))
        closed = self.entries("tool", name="manage_view")[-1]["result"]
        self.assertTrue(closed["ok"], closed)
        self.assertIsNone(w.left_workspace.view_for_page(home))
        self.assertIn(home, w.source_manager.get(ids["A"]).page_ids)

    def test_22_view_actions_on_created_page_succeed_without_consent_card(self):
        w, ids, homes = self.window, self.ids, self.homes
        home = homes["A"]
        created = self.slice_id
        self.show_page("A", home)
        session = AgentSession(w, [ids["A"]], self.out, mode="auto")
        self.addCleanup(session.revoke)
        home_spec = self.spec_of(ids["A"], home)
        alias = str(w.source_manager.get(ids["A"]).alias or "")
        binding = TaskBinding(source_id=ids["A"], page_id=home,
                              page_title=home_spec.title, sample_alias=alias)
        binding.add_created_page(ids["A"], created)
        session.binding = binding
        switched = session.call("manage_view", {
            "action": "activate", "source_id": ids["A"], "page_id": created,
            "request_id": "guard-1"})
        self.assertTrue(switched["ok"], switched)
        self.assertEqual(w.left_workspace.current_spec().page_id, created)
        for index, action in enumerate(("activate", "zoom", "unzoom")):
            receipt = session.call("manage_view", {
                "action": action, "source_id": ids["A"], "page_id": created,
                "request_id": "guard-displayed-%d" % index})
            self.assertTrue(receipt["ok"], receipt)

    def test_23_bound_plugin_volume_result_keeps_screen_and_tracks_new_source(self):
        w = self.window
        from bandscope.extensions.plugin_host import PluginSession
        from bandscope.extensions.plugin_manager import PluginManager
        from tests.support.plugin_v6 import V6_PLUGIN_ID, api_v6_accepted, install_v6
        ext_root = self.root / "extensions"
        install_v6(ext_root)
        manager = PluginManager(root=ext_root)
        self.addCleanup(manager.shutdown)
        with api_v6_accepted():
            manager.startup()
        record = manager.record(V6_PLUGIN_ID)
        self.assertTrue(record.ready, record.load_error)
        w.plugin_results_dir = self.root / "plugin_results"
        plugin_session = PluginSession(w, manager=manager)
        self.addCleanup(plugin_session.shutdown)
        action_id = "plugin:%s:volume4d_reference" % V6_PLUGIN_ID

        class Host:
            def __init__(self, session):
                self.session = session

            def plugin_actions(self):
                return [action_id]

            def handlers(self):
                return {}

            def plugin_handlers(self):
                return {"run_plugin_action": self.run}

            def run(self, args):
                return self.session.run_action(
                    args["action_id"], str(args.get("source_id") or ""),
                    str(args.get("page_id") or ""), dict(args.get("params") or {}),
                    request_id=str(args.get("request_id") or ""))

        self.controller.project_host = Host(plugin_session)
        self.bind("A", "home")
        before = self.state()
        self.transport.push(tool_reply("run_plugin_action", {
            "action_id": action_id, "request_id": "vol-1",
            "params": {"factor": 1.5}}), answer("完成"))
        self.send("运行插件体数据动作")
        self.wait_final(("done",))
        receipt = self.entries("tool", name="run_plugin_action")[-1]["result"]
        self.assertTrue(receipt["ok"], receipt)
        result = receipt["result"]
        self.assertTrue(result["registered"], receipt)
        self.assertTrue(Path(result["path"]).is_file())
        new_source = result["source_id"]
        new_page = result["page_id"]
        self.assertTrue(new_source and new_page)
        self.assertNotIn(new_source, (self.ids["A"], self.ids["B"]))
        # The active source and displayed page stay exactly where the user was looking.
        after = self.state()
        self.assertEqual((after["active"], after["focus"]), (self.ids["B"], self.homes["B"]))
        self.assertEqual(after["b_pages"], before["b_pages"])
        self.assertEqual(len(after["a_pages"]), len(before["a_pages"]))
        # The new source is registered and tracked for the completion "view result" notice.
        self.assertIn(new_source, w.source_manager.session_ids())
        tracked = [(sid, pid) for sid, pid, _title in self.controller._result_pages]
        self.assertIn((new_source, new_page), tracked)
        notices = [entry for entry in self.entries("notice") if entry.get("code") == "result_ready"]
        self.assertTrue(any(entry.get("result_page_id") == new_page for entry in notices),
                        self.notices_text())
        # A direct plugin panel call (outside the bound assistant context) still activates.
        panel = plugin_session.run_action(
            action_id, self.ids["A"], "", {"factor": 2.0}, request_id="panel-1")
        self.assertTrue(panel["ok"], panel)
        panel_source = panel["result"]["source_id"]
        panel_page = panel["result"]["page_id"]
        self.assertNotEqual(panel_source, new_source)
        self.assertIn(panel_source, w.source_manager.session_ids())
        self.assertEqual(w.source_manager.active_id, panel_source)
        self.assertEqual(w.left_workspace.current_spec().page_id, panel_page)

if __name__ == "__main__":
    unittest.main()
