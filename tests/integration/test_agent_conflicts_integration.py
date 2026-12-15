# -*- coding: utf-8 -*-
"""Stage 4A: conflict coordination across two real-window sessions (group D style).

Real Qt window with synthetic data, one shared ConflictCoordinator owned by
AgentSessionHost, scripted transports per session.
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
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication

from bandscope.app.agent_conflicts import (
    ACTION_ASK, EFFECT_DISPLAY, Operation, REASON_SESSION_CLOSED,
)
from bandscope.app.agent_operations import AgentSession
from bandscope.app.agent_projects import ProjectHost
from bandscope.app.agent_session_host import AgentSessionHost
from bandscope.core.crop_model import CropSelection
from tests.integration.test_agent_task_controller import (
    FakeClock, FakeConfig, ScriptedTransport, answer, batch_reply, tool_reply,
)
from tests.support.agent_projects import (
    FakeManager, FakeSession, project_root_env, simple_entry,
)
from tests.support.view_recipe import control_window, synthetic_npz


class ConflictHarness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "out"
        self.out.mkdir()
        self.window = w = control_window()
        self.addCleanup(w.close)
        path = self.root / "conflict.npz"
        synthetic_npz(path, seed=2)
        self.assertTrue(w.load_data(str(path)))
        w.core.source_identity.future.result(timeout=20)
        w.setAttribute(Qt.WA_DontShowOnScreen)
        w.show()
        self.app.processEvents()
        w._rebuild_interactive_box = Mock()
        self.ws = w.left_workspace
        self.home = self.ws.current_page_id
        self.sid = w.source_manager.active_id
        self.selectors = w.selection_controller.page_selections
        self.config = FakeConfig(self.root / "config")
        self.config.directory = str(self.out)
        self.config.policy = "always"
        self.env = project_root_env(self.root / "plugin-projects")
        self.env.__enter__()
        self.addCleanup(self.env.__exit__, None, None, None)
        self.ext_root = self.root / "extensions"
        self.manager = FakeManager(self.ext_root)
        self.plugin_session = FakeSession(self.manager)
        self.project_window = SimpleNamespace(plugin_session=self.plugin_session)
        self.project_host = ProjectHost(self.project_window)
        self.addCleanup(self.project_host.shutdown)
        self.events = []
        self.transports = {}
        self.releases = []
        self.host = AgentSessionHost(
            w, self.config, listener=self.events.append,
            transport_factory=self._transport, clock_factory=lambda sid: FakeClock(),
            project_host=self.project_host)
        self.addCleanup(self._close_host)

    def _close_host(self):
        for release in self.releases:
            release.set()
        try:
            self.host.close()
        except Exception:
            pass
        for release in self.releases:
            release.set()

    def _transport(self, session_id):
        key = str(session_id or "")
        transport = self.transports.get(key)
        if transport is None:
            transport = ScriptedTransport()
            self.transports[key] = transport
        return transport

    def new_session(self, page_id=None, bind=True):
        session_id = uuid.uuid4().hex
        controller = self.host.controller_for(session_id)
        controller.confirm = lambda name, args: True
        controller.approve_image = lambda png, page: True
        controller.set_policy("always")
        self.assertTrue(controller.toggle_source(self.sid, True))
        if bind:
            self.assertTrue(controller.set_target(self.sid, page_id or self.home))
        transport = self.transports.setdefault(session_id, ScriptedTransport())
        return controller, session_id, transport

    def spin(self, cond, timeout=20.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.host.tick()
            self.app.processEvents()
            if cond():
                return True
            time.sleep(0.005)
        return cond()

    def send(self, controller, text):
        self.assertTrue(controller.send(text))

    def park_tool(self, controller, transport, name, args_fn, cid="c1"):
        release = threading.Event()
        self.releases.append(release)

        def first(body):
            args = args_fn() if callable(args_fn) else dict(args_fn)
            return tool_reply(name, args, cid=cid)

        def slow(body):
            release.wait(20)
            return answer("完成")

        transport.push(first, slow)
        return release

    def entries(self, controller, kind=None, name=None):
        session = getattr(controller, "session", None)
        result = []
        for entry in list(getattr(session, "entries", []) or []):
            if not isinstance(entry, dict):
                continue
            if kind is not None and entry.get("kind") != kind:
                continue
            if name is not None and entry.get("name") != name:
                continue
            result.append(entry)
        return result

    def tool_entries(self, controller, name):
        return self.entries(controller, kind="tool", name=name)

    def notices(self, controller, code=None):
        result = []
        for entry in self.entries(controller, kind="notice"):
            if code is None or entry.get("code") == code:
                result.append(entry)
        return result

    def choice_cards(self, controller, status="open"):
        cards = []
        for entry in self.entries(controller, kind="choice"):
            card = entry.get("card")
            if isinstance(card, dict) and (status is None or card.get("status") == status):
                cards.append(card)
        return cards

    def wait_card(self, controller, timeout=20.0):
        return self.spin(lambda: bool(self.choice_cards(controller, "open")), timeout)

    def wait_tool(self, controller, name, count=1, timeout=20.0):
        return self.spin(lambda: len(self.tool_entries(controller, name)) >= count, timeout)

    def layout_state(self):
        w = self.window
        return (list(self.ws.view_order), self.ws.current_page_id,
                w.page_render.colormap_selector.current_colormap(),
                int(w.page_render.s_gamma.value()))

    def make_result_page(self):
        self.selectors.add(self.home, CropSelection("3d", ("X", "Y", "E"),
                                                    (-1., 0., -2., 2., -1., 1.)))
        self.selectors.add(self.home, CropSelection("3d", ("X", "Y", "E"),
                                                    (0., 1., -2., 2., -1., 1.)))
        setup = AgentSession(self.window, [self.sid], self.out, mode="always")
        page = setup.call("describe_page", {"source_id": self.sid, "page_id": self.home})
        result = setup.call("run_selection_edc", {
            "source_id": self.sid, "page_id": self.home,
            "revision": page["revision"], "register": True, "request_id": "setup"})
        self.assertTrue(result.get("ok"), result)
        self.assertTrue(result.get("result_page_id"))
        return result["result_page_id"]

    # ------------------------------------------------------------ 1 read/independent

    def test_01_parallel_reads_and_background_results_keep_manual_view(self):
        w = self.window
        self.selectors.add(self.home, CropSelection("3d", ("X", "Y", "E"),
                                                    (-1., 0., -2., 2., -1., 1.)))
        self.selectors.add(self.home, CropSelection("3d", ("X", "Y", "E"),
                                                    (0., 1., -2., 2., -1., 1.)))
        options = list(w.page_render.colormap_selector.options())
        manual_cmap = next((item for item in options
                            if item != w.page_render.colormap_selector.current_colormap()), options[0])
        w.page_render.colormap_selector.set_colormap(manual_cmap, notify=True)
        w.page_render.s_gamma.setValue(37)
        self.app.processEvents()
        before = self.layout_state()
        before_pages = list(w.source_manager.get(self.sid).page_ids)
        a, sid_a, ta = self.new_session()
        b, sid_b, tb = self.new_session()
        # Both sessions work in the background while the user keeps the main view.
        self.host.set_viewed_session("viewer-session")

        def edc_args(controller, request_id):
            return lambda: {"revision": controller._binding.revision,
                            "request_id": request_id, "register": True}

        self.park_tool(a, ta, "run_selection_edc", edc_args(a, "edc-a"))
        self.park_tool(b, tb, "run_selection_edc", edc_args(b, "edc-b"))
        self.send(a, "读取当前数据并生成一条曲线结果")
        self.send(b, "也读取当前数据并生成一条曲线结果")
        self.assertTrue(self.wait_tool(a, "run_selection_edc", 1), self.entries(a))
        self.assertTrue(self.wait_tool(b, "run_selection_edc", 1), self.entries(b))
        result_a = self.tool_entries(a, "run_selection_edc")[0]["result"]
        result_b = self.tool_entries(b, "run_selection_edc")[0]["result"]
        self.assertTrue(result_a.get("ok"), result_a)
        self.assertTrue(result_b.get("ok"), result_b)
        manager = w.source_manager
        for result in (result_a, result_b):
            page_id = result["result_page_id"]
            self.assertTrue(page_id)
            self.assertEqual(manager.owner_of(page_id), self.sid)
            self.assertIn(page_id, manager.get(self.sid).page_ids)
        pages_now = list(manager.get(self.sid).page_ids)
        self.assertEqual(len(pages_now), len(before_pages) + 2)
        self.assertEqual(self.layout_state(), before)
        self.assertEqual(self.ws.current_page_id, self.home)

    # ------------------------------------------------------------ 2 display conflicts

    def test_02_different_colors_fork_and_both_pages_open(self):
        w = self.window
        self.selectors.add(self.home, CropSelection("3d", ("X", "Y", "E"),
                                                    (-1., 0., -2., 2., -1., 1.)))
        options = list(w.page_render.colormap_selector.options())
        color1 = options[0]
        color2 = next(item for item in options if item != color1)
        a, sid_a, ta = self.new_session()
        b, sid_b, tb = self.new_session()
        self.park_tool(a, ta, "operate_control", {
            "control_id": "colormap", "value": color1, "request_id": "col-a"})
        self.send(a, "把当前图的配色改成第一种")
        self.assertTrue(self.wait_tool(a, "operate_control", 1), self.entries(a))
        first = self.tool_entries(a, "operate_control")[0]["result"]
        self.assertTrue(first.get("ok"), first)
        views_before = list(self.ws.view_order)
        self.park_tool(b, tb, "operate_control", {
            "control_id": "colormap", "value": color2, "request_id": "col-b"})
        self.send(b, "把当前图的配色改成第二种")
        self.assertTrue(self.wait_tool(b, "operate_control", 1), self.entries(b))
        second = self.tool_entries(b, "operate_control")[0]["result"]
        self.assertTrue(second.get("ok"), second)
        self.assertTrue(second.get("forked"), second)
        fork_pid = second.get("fork_page_id")
        self.assertTrue(fork_pid)
        self.assertNotEqual(fork_pid, self.home)
        self.assertTrue(self.notices(b, "conflict_forked"))
        self.assertIn("独立页面", self.notices(b, "conflict_forked")[0]["text"])
        # Original page, view layout and live display are untouched.
        self.assertEqual(list(self.ws.view_order), views_before)
        self.assertEqual(self.ws.current_page_id, self.home)
        self.assertEqual(w.page_render.colormap_selector.current_colormap(), color1)
        self.assertIn(fork_pid, w.source_manager.get(self.sid).page_ids)
        # Fork page copied the pre-write state and then applied the new color.
        home_spec = self.ws.page_by_id(self.home)
        fork_spec = self.ws.page_by_id(fork_pid)
        home_render = home_spec.params["control_state"]["render"]
        fork_render = fork_spec.params["control_state"]["render"]
        self.assertEqual(home_render.get("combo_cmap"), color1)
        self.assertEqual(fork_render.get("combo_cmap"), color2)
        self.assertIsNot(home_spec.params, fork_spec.params)
        # Selections are independent copies, not shared.
        home_entries = list(self.selectors.entries_for_page(self.home))
        fork_entries = list(self.selectors.entries_for_page(fork_pid))
        self.assertEqual(len(home_entries), 1)
        self.assertEqual(len(fork_entries), 1)
        self.assertEqual(home_entries[0].selection.bounds, fork_entries[0].selection.bounds)
        self.selectors.replace_selection(fork_pid, fork_entries[0].selection_id,
                                         CropSelection("3d", ("X", "Y", "E"),
                                                       (-.5, .5, -1., 1., -1., 1.)))
        self.assertEqual(list(self.selectors.entries_for_page(self.home))[0].selection.bounds,
                         home_entries[0].selection.bounds)
        # Task binding now points at the independent fork page.
        self.assertEqual(b._binding.page_id, fork_pid)
        self.assertEqual(b._binding.source_id, self.sid)
        # Both pages can be opened with their own color scheme.
        view_id = self.ws.open_view_for_page(fork_pid)
        self.assertIsNotNone(view_id)
        self.ws.activate_page(fork_pid)
        self.app.processEvents()
        self.assertEqual(w.page_render.colormap_selector.current_colormap(), color2)
        self.ws.activate_page(self.home)
        self.app.processEvents()
        self.assertEqual(w.page_render.colormap_selector.current_colormap(), color1)

    def test_02b_same_color_does_not_fork(self):
        w = self.window
        options = list(w.page_render.colormap_selector.options())
        color1 = options[0]
        a, _, ta = self.new_session()
        b, _, tb = self.new_session()
        self.park_tool(a, ta, "operate_control", {
            "control_id": "colormap", "value": color1, "request_id": "same-a"})
        self.send(a, "改成这个配色")
        self.assertTrue(self.wait_tool(a, "operate_control", 1), self.entries(a))
        pages_before = list(w.source_manager.get(self.sid).page_ids)
        self.park_tool(b, tb, "operate_control", {
            "control_id": "colormap", "value": color1, "request_id": "same-b"})
        self.send(b, "也改成同一套配色")
        self.assertTrue(self.wait_tool(b, "operate_control", 1), self.entries(b))
        result = self.tool_entries(b, "operate_control")[0]["result"]
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(result.get("forked"), result)
        self.assertEqual(result.get("page_id"), self.home)
        self.assertEqual(list(w.source_manager.get(self.sid).page_ids), pages_before)
        self.assertFalse(self.notices(b, "conflict_forked"))

    def test_02c_manual_display_change_then_write_forks(self):
        w = self.window
        options = list(w.page_render.colormap_selector.options())
        color1 = options[0]
        color2 = next(item for item in options if item != color1)
        color3 = next((item for item in options if item not in (color1, color2)), color2)
        a, _, ta = self.new_session()
        release = threading.Event()
        self.releases.append(release)
        def finish_after_release(body):
            release.wait(20)
            return answer("完成")

        ta.push(batch_reply(
            ("operate_control", {"control_id": "colormap", "value": color1, "request_id": "m1"}),
            ("operate_control", {"control_id": "colormap", "value": color2, "request_id": "m2"}),
        ), finish_after_release)
        self.send(a, "连续调整两次配色")
        self.assertTrue(self.wait_tool(a, "operate_control", 1), self.entries(a))
        # The user manually changes the display between the two held calls.
        w.page_render.colormap_selector.set_colormap(color3, notify=True)
        self.app.processEvents()
        self.assertTrue(self.wait_tool(a, "operate_control", 2), self.entries(a))
        first = self.tool_entries(a, "operate_control")[0]["result"]
        second = self.tool_entries(a, "operate_control")[1]["result"]
        self.assertTrue(first.get("ok"), first)
        self.assertFalse(first.get("forked"), first)
        self.assertTrue(second.get("ok"), second)
        self.assertTrue(second.get("forked"), second)
        fork_pid = second.get("fork_page_id")
        self.assertTrue(fork_pid)
        # The user's manual color stays on the original page; the fork carries the write.
        self.assertEqual(self.ws.current_page_id, self.home)
        self.assertEqual(w.page_render.colormap_selector.current_colormap(), color3)
        home_spec = self.ws.page_by_id(self.home)
        fork_spec = self.ws.page_by_id(fork_pid)
        self.assertEqual(home_spec.params["control_state"]["render"].get("combo_cmap"), color3)
        self.assertEqual(fork_spec.params["control_state"]["render"].get("combo_cmap"), color2)

    # ------------------------------------------------------------ 3 shared denoise

    def denoise_value(self, label):
        return json.dumps([{"label": label}], ensure_ascii=False)

    def test_03_different_denoise_pauses_and_asks_without_silent_change(self):
        w = self.window
        value1 = self.denoise_value("高斯平滑")
        value2 = self.denoise_value("中值滤波")
        a, _, ta = self.new_session()
        b, _, tb = self.new_session()
        self.park_tool(a, ta, "operate_control", {
            "control_id": "denoise", "value": value1, "request_id": "data-a"})
        self.park_tool(b, tb, "operate_control", {
            "control_id": "denoise", "value": value2, "request_id": "data-b"})
        self.send(a, "应用高斯去噪")
        self.assertTrue(self.wait_tool(a, "operate_control", 1), self.entries(a))
        first = self.tool_entries(a, "operate_control")[0]["result"]
        self.assertTrue(first.get("ok"), first)
        pipeline_before = w.page_render.denoise_pipeline.export_state()["nodes"]
        self.assertEqual(pipeline_before[0]["label"], "高斯平滑")
        self.send(b, "应用另一套去噪")
        self.assertTrue(self.wait_card(b), self.entries(b))
        self.assertEqual(b.snapshot()["state"], "waiting_answer")
        self.assertEqual(len(self.tool_entries(b, "operate_control")), 0)
        self.assertEqual(w.page_render.denoise_pipeline.export_state()["nodes"], pipeline_before)
        card = self.choice_cards(b)[0]
        self.assertIn("数据", card["prompt"])
        self.assertIn("暂停", card["prompt"])
        self.assertEqual({opt["id"] for opt in card["options"]}, {"wait", "apply", "skip"})
        self.assertTrue(b.choice_action(card["id"], {"option": "skip"}))
        self.assertTrue(self.wait_tool(b, "operate_control", 1), self.entries(b))
        skipped = self.tool_entries(b, "operate_control")[0]["result"]
        self.assertFalse(skipped.get("ok"), skipped)
        self.assertEqual(skipped.get("error_code"), "skipped")
        self.assertIs(skipped.get("executed"), False)
        self.assertEqual(w.page_render.denoise_pipeline.export_state()["nodes"], pipeline_before)

    def test_03b_wait_rechecks_after_other_session_ends(self):
        w = self.window
        value1 = self.denoise_value("高斯平滑")
        value2 = self.denoise_value("中值滤波")
        a, _, ta = self.new_session()
        b, _, tb = self.new_session()
        release_a = self.park_tool(a, ta, "operate_control", {
            "control_id": "denoise", "value": value1, "request_id": "wait-a"})
        self.park_tool(b, tb, "operate_control", {
            "control_id": "denoise", "value": value2, "request_id": "wait-b"})
        self.send(a, "应用高斯去噪")
        self.assertTrue(self.wait_tool(a, "operate_control", 1), self.entries(a))
        self.send(b, "应用另一套去噪")
        self.assertTrue(self.wait_card(b), self.entries(b))
        card = self.choice_cards(b)[0]
        self.assertTrue(b.choice_action(card["id"], {"option": "wait"}))
        self.assertTrue(self.spin(lambda: b.snapshot()["state"] == "waiting_background"))
        # Still waiting: nothing changed yet.
        self.assertEqual(len(self.tool_entries(b, "operate_control")), 0)
        self.assertEqual(w.page_render.denoise_pipeline.export_state()["nodes"][0]["label"],
                         "高斯平滑")
        # Let A finish; its task claim is released and B's held step re-runs.
        release_a.set()
        self.assertTrue(self.spin(lambda: len(self.tool_entries(b, "operate_control")) >= 1),
                        self.entries(b))
        result = self.tool_entries(b, "operate_control")[0]["result"]
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(w.page_render.denoise_pipeline.export_state()["nodes"][0]["label"],
                         "中值滤波")

    def test_03c_apply_records_occupancy(self):
        w = self.window
        value1 = self.denoise_value("高斯平滑")
        value2 = self.denoise_value("中值滤波")
        a, sid_a, ta = self.new_session()
        b, sid_b, tb = self.new_session()
        self.park_tool(a, ta, "operate_control", {
            "control_id": "denoise", "value": value1, "request_id": "apply-a"})
        self.park_tool(b, tb, "operate_control", {
            "control_id": "denoise", "value": value2, "request_id": "apply-b"})
        self.send(a, "应用高斯去噪")
        self.assertTrue(self.wait_tool(a, "operate_control", 1), self.entries(a))
        self.send(b, "应用另一套去噪")
        self.assertTrue(self.wait_card(b), self.entries(b))
        card = self.choice_cards(b)[0]
        self.assertTrue(b.choice_action(card["id"], {"option": "apply"}))
        self.assertTrue(self.wait_tool(b, "operate_control", 1), self.entries(b))
        result = self.tool_entries(b, "operate_control")[0]["result"]
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(w.page_render.denoise_pipeline.export_state()["nodes"][0]["label"],
                         "中值滤波")
        claims = getattr(self.host.conflicts, "_bandscope_forced_data_claims", {})
        self.assertTrue(any(key[0] == sid_b for key in claims if isinstance(key, tuple)),
                        claims)

    # ------------------------------------------------------------ 4 plugin project/trial

    def authoring_session(self, project_id):
        controller, session_id, transport = self.new_session(bind=False)
        self.assertEqual(controller.set_work_mode("authoring"), True)
        self.assertTrue(controller.set_project(project_id, validate=False))
        return controller, session_id, transport

    def test_04_plugin_edit_keeps_independent_draft(self):
        store = self.project_host.store
        store.create("conflict_demo", name="Conflict Demo", description="draft",
                     files={"entry.py": simple_entry(marker="one")})
        baseline = store.digest("conflict_demo", "README.md")
        original_readme = store.read("conflict_demo", "README.md")
        a, _, ta = self.authoring_session("conflict_demo")
        b, _, tb = self.authoring_session("conflict_demo")
        self.park_tool(a, ta, "write_project_file", {
            "project_id": "conflict_demo", "path": "README.md", "content": "A edit",
            "baseline": baseline, "request_id": "write-a"})
        self.send(a, "更新插件说明为 A")
        self.assertTrue(self.wait_tool(a, "write_project_file", 1), self.entries(a))
        first = self.tool_entries(a, "write_project_file")[0]["result"]
        self.assertTrue(first.get("ok"), first)
        self.assertEqual(store.read("conflict_demo", "README.md"), "A edit")
        self.park_tool(b, tb, "write_project_file", {
            "project_id": "conflict_demo", "path": "README.md", "content": "B edit",
            "baseline": baseline, "request_id": "write-b"})
        self.send(b, "把插件说明改为 B")
        self.assertTrue(self.wait_tool(b, "write_project_file", 1), self.entries(b))
        second = self.tool_entries(b, "write_project_file")[0]["result"]
        self.assertTrue(second.get("ok"), second)
        draft_id = second.get("project_id")
        self.assertTrue(second.get("draft"), second)
        self.assertNotEqual(draft_id, "conflict_demo")
        self.assertEqual(store.read("conflict_demo", "README.md"), "A edit")
        self.assertEqual(store.read(draft_id, "README.md"), "B edit")
        self.assertTrue(self.notices(b, "conflict_draft"))
        self.assertIn("独立草稿", self.notices(b, "conflict_draft")[0]["text"])
        self.assertEqual(b.project_id, draft_id)
        self.assertEqual(b.session.project_id, draft_id)
        self.assertEqual(a.project_id, "conflict_demo")
        self.assertNotEqual(original_readme, "A edit")

    def test_04b_plugin_trial_conflict_asks_before_replacing_version(self):
        store = self.project_host.store
        store.create("trial_demo", name="Trial Demo", description="trial",
                     files={"entry.py": simple_entry(marker="one")})
        a, _, ta = self.authoring_session("trial_demo")
        self.park_tool(a, ta, "load_project", {
            "project_id": "trial_demo", "request_id": "trial-a"})
        self.send(a, "试用这个插件")
        self.assertTrue(self.wait_tool(a, "load_project", 1), self.entries(a))
        loaded = self.tool_entries(a, "load_project")[0]["result"]
        self.assertTrue(loaded.get("ok"), loaded)
        record = self.manager.record("trial_demo")
        self.assertTrue(record is not None and record.ready)
        old_instance = record.instance
        self.assertEqual(len(self.plugin_session.replacements), 1)
        b, _, tb = self.authoring_session("trial_demo")
        self.park_tool(b, tb, "load_project", {
            "project_id": "trial_demo", "request_id": "trial-b"})
        self.send(b, "我也试用这个插件")
        self.assertTrue(self.wait_card(b), self.entries(b))
        card = self.choice_cards(b)[0]
        self.assertIn("试用", card["prompt"])
        self.assertIn("版本", card["prompt"])
        self.assertEqual(b.snapshot()["state"], "waiting_answer")
        self.assertEqual(len(self.tool_entries(b, "load_project")), 0)
        self.assertEqual(len(self.plugin_session.replacements), 1)
        self.assertIs(self.manager.record("trial_demo").instance, old_instance)
        self.assertTrue(b.choice_action(card["id"], {"option": "decline"}))
        self.assertTrue(self.wait_tool(b, "load_project", 1), self.entries(b))
        declined = self.tool_entries(b, "load_project")[0]["result"]
        self.assertFalse(declined.get("ok"), declined)
        self.assertEqual(declined.get("error_code"), "declined")
        self.assertIs(declined.get("executed"), False)
        self.assertEqual(len(self.plugin_session.replacements), 1)
        self.assertIs(self.manager.record("trial_demo").instance, old_instance)
        self.assertEqual(self.project_host._trial_status("trial_demo").state, "running")

    # ------------------------------------------------------------ 5 exports

    def export_args(self, controller, filename, request_id):
        return {"revision": controller._binding.revision, "request_id": request_id,
                "kind": "data", "fmt": "csv", "filename": filename}

    def test_05_export_auto_rename_shows_path_and_retry_has_no_duplicates(self):
        result_pid = self.make_result_page()
        a, _, ta = self.new_session(page_id=result_pid)
        b, _, tb = self.new_session(page_id=result_pid)
        release_a = self.park_tool(a, ta, "export_1d", lambda: self.export_args(
            a, "result.csv", "export-a"))
        self.send(a, "把曲线自动起名导出成数据文件")
        self.assertTrue(self.wait_tool(a, "export_1d", 1), self.entries(a))
        first = self.tool_entries(a, "export_1d")[0]["result"]
        self.assertTrue(first.get("ok"), first)
        first_file = self.out / "result.csv"
        self.assertTrue(first_file.exists())
        first_bytes = first_file.read_bytes()
        release = threading.Event()
        self.releases.append(release)

        def two_exports(body):
            return batch_reply(
                ("export_1d", self.export_args(b, "result.csv", "export-b1")),
                ("export_1d", self.export_args(b, "result.csv", "export-b2")))

        def finish_after_release(body):
            release.wait(20)
            return answer("完成")

        tb.push(two_exports, finish_after_release)
        self.send(b, "也把曲线自动起名导出成数据文件")
        self.assertTrue(self.wait_tool(b, "export_1d", 2), self.entries(b))
        second_entries = self.tool_entries(b, "export_1d")
        second = second_entries[0]["result"]
        self.assertTrue(second.get("ok"), second)
        self.assertTrue(second.get("renamed_from") == "result.csv", second)
        self.assertEqual(second.get("filename"), "result (2).csv")
        saved_path = Path(second.get("path"))
        self.assertEqual(saved_path.name, "result (2).csv")
        self.assertEqual(saved_path.parent.resolve(), self.out.resolve())
        self.assertTrue(saved_path.exists())
        self.assertTrue(self.notices(b, "conflict_renamed"))
        self.assertTrue((self.out / "result (2).csv").exists())
        self.assertEqual(first_file.read_bytes(), first_bytes)
        retry = second_entries[1]["result"]
        self.assertFalse(retry.get("ok"), retry)
        self.assertIn(retry.get("error_code"), ("repeated_operation", "file_exists"))
        names = sorted(path.name for path in self.out.iterdir())
        self.assertEqual(names, ["result (2).csv", "result.csv"])
        release_a.set()

    def test_05b_export_specified_name_asks_without_overwriting(self):
        result_pid = self.make_result_page()
        a, _, ta = self.new_session(page_id=result_pid)
        b, _, tb = self.new_session(page_id=result_pid)
        self.park_tool(a, ta, "export_1d", lambda: self.export_args(
            a, "specified.csv", "spec-a"))
        self.send(a, "把曲线导出为 specified.csv")
        self.assertTrue(self.wait_tool(a, "export_1d", 1), self.entries(a))
        first = self.tool_entries(a, "export_1d")[0]["result"]
        self.assertTrue(first.get("ok"), first)
        target = self.out / "specified.csv"
        self.assertTrue(target.exists())
        original_bytes = target.read_bytes()
        self.park_tool(b, tb, "export_1d", lambda: self.export_args(
            b, "specified.csv", "spec-b"))
        self.send(b, "把曲线导出为 specified.csv")
        self.assertTrue(self.wait_card(b), self.entries(b))
        card = self.choice_cards(b)[0]
        self.assertIn("specified.csv", card["prompt"])
        self.assertIn("不能覆盖", card["prompt"])
        self.assertEqual(len(self.tool_entries(b, "export_1d")), 0)
        self.assertEqual(target.read_bytes(), original_bytes)
        self.assertTrue(b.choice_action(card["id"], {"option": "decline"}))
        self.assertTrue(self.wait_tool(b, "export_1d", 1), self.entries(b))
        declined = self.tool_entries(b, "export_1d")[0]["result"]
        self.assertFalse(declined.get("ok"), declined)
        self.assertEqual(declined.get("error_code"), "declined")
        self.assertIs(declined.get("executed"), False)
        self.assertEqual(target.read_bytes(), original_bytes)
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["specified.csv"])

    # ------------------------------------------------------------ 6 release/late

    def test_06_session_close_releases_claims_and_late_request_never_writes(self):
        w = self.window
        value1 = self.denoise_value("高斯平滑")
        value2 = self.denoise_value("中值滤波")
        a, sid_a, ta = self.new_session()
        self.park_tool(a, ta, "operate_control", {
            "control_id": "denoise", "value": value1, "request_id": "close-a"})
        self.send(a, "应用高斯去噪")
        self.assertTrue(self.wait_tool(a, "operate_control", 1), self.entries(a))
        old_task_id = a._task_identifier()
        old_grant = a._grant
        cmap_before = w.page_render.colormap_selector.current_colormap()
        self.assertTrue(self.host.close_session(sid_a))
        options = list(w.page_render.colormap_selector.options())
        color = next((item for item in options if item != cmap_before), cmap_before)
        late = old_grant.call("operate_control", {
            "source_id": self.sid, "page_id": self.home,
            "control_id": "colormap", "value": color, "request_id": "late-1"})
        self.assertFalse(late.get("ok"), late)
        self.assertEqual(late.get("error_code"), "revoked")
        self.assertEqual(w.page_render.colormap_selector.current_colormap(), cmap_before)
        late_decision = self.host.conflicts.decide(Operation(
            session_id=sid_a, task_id=old_task_id, effect=EFFECT_DISPLAY,
            source_id=self.sid, page_id=self.home, payload={"control_id": "colormap", "value": color},
            display_digest="late"))
        self.assertEqual(late_decision.action, ACTION_ASK)
        self.assertEqual(late_decision.reason, REASON_SESSION_CLOSED)
        # With A closed its denoise claim is gone: B can apply different settings directly.
        b, _, tb = self.new_session()
        self.park_tool(b, tb, "operate_control", {
            "control_id": "denoise", "value": value2, "request_id": "after-close"})
        self.send(b, "应用另一套去噪")
        self.assertTrue(self.wait_tool(b, "operate_control", 1), self.entries(b))
        result = self.tool_entries(b, "operate_control")[0]["result"]
        self.assertTrue(result.get("ok"), result)
        self.assertFalse(self.choice_cards(b))
        self.assertEqual(w.page_render.denoise_pipeline.export_state()["nodes"][0]["label"],
                         "中值滤波")

    # ------------------------------------------------------------ 7 view confirm

    def test_07_operating_nonfocused_widget_guides_activate_then_succeeds(self):
        w = self.window
        setup = AgentSession(w, [self.sid], None, mode="always")
        copied = setup.call("manage_view", {
            "source_id": self.sid, "page_id": self.home, "action": "new",
            "confirm": True, "request_id": "copy-1"})
        self.assertTrue(copied.get("ok"), copied)
        copy_pid = copied.get("page_id")
        self.assertNotEqual(copy_pid, self.home)
        self.assertEqual(self.ws.current_page_id, copy_pid)
        controller, _, transport = self.new_session()
        transport.push(
            tool_reply("operate_control", {"control_id": "gamma", "value": "42",
                                           "request_id": "focus-1"}, cid="c1"),
            tool_reply("manage_view", {"action": "activate", "source_id": self.sid,
                                       "page_id": self.home, "request_id": "act-1"}, cid="c2"),
            tool_reply("operate_control", {"control_id": "gamma", "value": "42",
                                           "request_id": "focus-2"}, cid="c3"),
            answer("完成"))
        self.send(controller, "把画面的色阶调亮一些")
        self.assertTrue(self.spin(lambda: controller.snapshot()["state"] == "done"),
                        self.entries(controller))
        first = self.tool_entries(controller, "operate_control")[0]["result"]
        self.assertEqual(first.get("error_code"), "stale_target")
        self.assertEqual(first.get("reason"), "focus_changed")
        applied = self.tool_entries(controller, "operate_control")[1]["result"]
        self.assertTrue(applied.get("ok"), applied)
        self.assertEqual(self.ws.current_page_id, self.home)
        self.assertEqual(int(w.page_render.s_gamma.value()), 42)


if __name__ == "__main__":
    unittest.main()
