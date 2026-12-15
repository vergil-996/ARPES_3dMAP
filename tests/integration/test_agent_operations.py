import json
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.app.agent_operations import AgentSession
from bandscope.core.crop_model import CropSelection
from tests.support.view_recipe import control_window, synthetic_npz


class AgentOperations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.window = w = control_window()
        self.addCleanup(w.close)
        for i in range(2):
            filename = self.root / f"secret_{i}.npz"
            synthetic_npz(filename, seed=i)
            self.assertTrue(w.load_data(str(filename)))
            w.core.source_identity.future.result(timeout=15)
            if not i:
                self.sid = w.source_manager.active_id
                self.pid = w.left_workspace.current_spec().page_id
                self.selectors = w.selection_controller.page_selections
                self.boxes = [
                    CropSelection("3d", ("X", "Y", "E"), (x, x+.5, -2., 2., -1., 1.))
                    for x in (-1., .5)]
                for box in self.boxes:
                    self.selectors.add(self.pid, box, name="secret_label")
                reference = w._create_edc_result_from_selections()
                params = w.left_workspace.page_by_id(reference).params
                self.expected = [params["base_curve"], *params["overlay_curves"]]
                w.left_workspace.activate_page(self.pid)
        self.focus = w.left_workspace.current_spec().page_id
        self.session = AgentSession(w, [self.sid], self.root, mode="always")
        self.target = dict(source_id=self.sid, page_id=self.pid)
        self.page = self.call("describe_page", self.target)
        self.args = dict(**self.target, revision=self.page["revision"], request_id="preview")

    def call(self, action, args):
        data = self.session.call(action, args)
        self.assertTrue(data["ok"], data)
        self.assertNotIn("secret", json.dumps(data, allow_nan=False))
        return data

    def test_analysis(self):
        w = self.window
        before = self.call("get_workspace", {})
        self.assertEqual(len(before["sources"]), 1)
        self.assertEqual(self.page["selection_ids"], ["1", "2"])
        self.assertFalse(self.call("run_selection_edc", self.args)["result_page_id"])
        self.assertEqual(self.call("get_workspace", {}), before)
        args = dict(self.args, register=True, request_id="create")
        result = self.call("run_selection_edc", args)
        self.assertEqual(self.call("run_selection_edc", args), result)
        self.assertEqual(len(self.call("get_workspace", {})["sources"][0]["pages"]),
                         len(before["sources"][0]["pages"])+1)
        self.assertEqual(self.session.call("run_selection_edc", self.args | {"register": True})
                         ["error_code"], "request_conflict")
        target = dict(source_id=self.sid, page_id=result["result_page_id"])
        page = self.call("describe_page", target)
        for fmt, kind in (("csv", "data"), ("pdf", "figure")):
            filename = "sample."+fmt
            params = dict(**target, request_id=fmt, revision=page["revision"],
                          fmt=fmt, kind=kind, filename=filename)
            self.call("export_1d", params)
            self.call("export_1d", params)
            for name, error in [(filename, "file_exists"), ("../"+filename, "invalid_destination")]:
                self.assertEqual(self.session.call("export_1d", dict(params, request_id="new",
                                                                      filename=name))["error_code"], error)
        actual = np.loadtxt(self.root/"sample.csv", delimiter=",", skiprows=1)
        self.assertTrue((self.root/"sample.pdf").read_bytes().startswith(b"%PDF"))
        for i, curve in enumerate(self.expected):
            np.testing.assert_allclose(actual[:, 0], curve["x_data"])
            np.testing.assert_allclose(actual[:, i+1], curve["y_data"])
        self.assertEqual(w.left_workspace.current_spec().page_id, self.focus)

    def test_reject(self):
        self.assertFalse(self.session.call("describe_page", dict(self.target, page_id=self.focus))["ok"])
        self.assertFalse(self.session.call("run_selection_edc", dict(self.args, register="false"))["ok"])
        self.selectors.remove(self.pid, 2)
        self.selectors.add(self.pid, self.boxes[1], name="secret_label")
        self.assertTrue(self.session.call("run_selection_edc", self.args)["ok"])
        self.session.revoke()
        self.assertFalse(self.session.call("get_workspace", {})["ok"])

    def test_switching_focus_does_not_change_source(self):
        self.assertTrue(self.window.activate_source(self.sid))
        active = self.call("describe_page", self.target)
        self.assertEqual(self.page["revision"], active["revision"])
        self.call("run_selection_edc", self.args)
        self.window.core.coords["E"][0] += .01
        self.assertTrue(self.session.call("run_selection_edc", dict(self.args, request_id="late"))["ok"])

    def test_stale_revision_is_recoverable_with_describe_page_guidance(self):
        created = self.call("run_selection_edc", dict(self.args, register=True, request_id="exp-src"))
        target = dict(source_id=self.sid, page_id=created["result_page_id"])
        old_page = self.call("describe_page", target)
        old_revision = old_page["revision"]
        self.assertTrue(self.window.activate_source(self.sid))
        self.window.core.coords["E"][0] += .01
        stale = self.session.call("export_1d", dict(target, revision=old_revision, request_id="stale-old",
                                                    kind="data", fmt="csv", filename="stale.csv"))
        self.assertEqual(stale["error_code"], "stale_target")
        self.assertIs(stale["requires_user"], False)
        self.assertEqual(stale["executed"], False)
        self.assertIn("describe_page", stale["next_action"])
        fresh = self.call("describe_page", target)
        self.assertNotEqual(fresh["revision"], old_revision)
        retried = self.call("export_1d", dict(target, revision=fresh["revision"], request_id="stale-new",
                                              kind="data", fmt="csv", filename="stale.csv"))
        self.assertEqual(retried["filename"], "stale.csv")

    def test_focus_changed_is_recoverable_after_reactivating_original_page(self):
        self.assertTrue(self.window.activate_source(self.sid))
        created = self.call("run_selection_edc", dict(self.args, register=True, request_id="focus-1"))
        self.call("manage_view", {"source_id": self.sid, "page_id": created["result_page_id"],
                                  "action": "open", "request_id": "focus-open"})
        self.assertEqual(self.window.left_workspace.current_spec().page_id, created["result_page_id"])
        stale = self.session.call("inspect_controls", self.target)
        self.assertEqual(stale["error_code"], "stale_target")
        self.assertEqual(stale["reason"], "focus_changed")
        self.assertIs(stale["requires_user"], False)
        self.assertIn("manage_view", stale["next_action"])
        self.assertIn("activate", stale["next_action"])
        self.call("manage_view", dict(self.target, action="activate", request_id="focus-activate"))
        inspected = self.call("inspect_controls", self.target)
        self.assertTrue(inspected["ok"])

    def test_set_policy_and_handlers_preserve_grant(self):
        session = self.session
        before_history = dict(session.history)
        record = session.set_policy("ask")
        self.assertEqual(record["before"], "always")
        self.assertEqual(record["after"], "ask")
        self.assertEqual(session.mode, "ask")
        self.assertEqual(session.history, before_history)
        self.assertTrue(session.active)
        session.confirm = lambda name, args: True
        self.assertEqual(self.call("describe_page", self.target)["page_id"], self.pid)
        calls = []
        session.set_handlers({"query_plugin_api": lambda args: (calls.append(dict(args)) or
                                                               {"ok": True, "summary": "api"})})
        session.set_context("authoring", None, oneshot=False, plugin_actions=())
        self.assertEqual(set(session.available()), {
            "query_plugin_api", "list_projects", "find_project", "read_project_file",
            "write_project_file", "delete_project_file", "diff_project", "check_project",
            "test_project", "load_project", "reload_project", "ask_user", "present_plan",
            "update_goal", "propose_skill", "task_status", "task_stop"})
        session.confirm = lambda name, args: True
        result = session.call("query_plugin_api", {"query": "PluginHost"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(calls, [{"query": "PluginHost"}])
        self.assertTrue(any(entry.get("kind") == "decision" and entry.get("tool") == "query_plugin_api"
                            and entry.get("level") == "ask"
                            for entry in session.policy_log))
        # A handler requiring confirmation is declined when confirm refuses.
        session.confirm = lambda name, args: False
        self.assertEqual(session.call("query_plugin_api", {"query": "again"})["error_code"],
                         "declined")
        self.assertEqual(len(calls), 1)
        session.revoke()

    def test_grants_and_declines(self):
        ask = AgentSession(self.window, [self.sid], mode="ask", confirm=lambda *args: False)
        self.assertEqual(ask.call("get_workspace", {})["error_code"], "declined")
        self.assertNotIn("export_1d", ask.available())
        result = self.call("run_selection_edc", dict(self.args, register=True, request_id="page"))
        target = dict(source_id=self.sid, page_id=result["result_page_id"])
        page = self.call("describe_page", target)
        params = dict(**target, revision=page["revision"], request_id="pdf",
                      fmt="pdf", kind="figure", filename="test.pdf")
        semi = AgentSession(self.window, [self.sid], self.root)
        self.assertTrue(semi.call("describe_page", self.target)["ok"])
        self.assertEqual(semi.call("export_1d", params)["error_code"], "declined")
        self.assertFalse((self.root/"test.pdf").exists())
        always = AgentSession(self.window, [self.sid], self.root, mode="always")
        self.assertTrue(always.call("export_1d", params)["ok"])
        self.assertTrue((self.root/"test.pdf").exists())
        always.update([self.sid], self.root, "auto")
        self.assertEqual(always.call("export_1d", dict(params, request_id="again", filename="more.pdf"))
                         ["error_code"], "declined")
        self.assertEqual(self.session.call("describe_page", dict(self.target, source_id="untrusted"))
                         ["error_code"], "not_authorized")
