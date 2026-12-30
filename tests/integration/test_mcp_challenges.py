"""5A / 5B scripted local client. Only fixtures and independent checks use host APIs."""
from __future__ import annotations

import copy
import itertools
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import numpy as np
from PyQt5.QtCore import QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.agent.mcp import Protocol, wire_name
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.projects import compute_tree_digest
from tests.support.tr_pair import assert_tr_pair_result, load_tr_pair
from tests.support.weak_signal import ACTION_ID, PROJECT_ID, project_files
from tests.support.weak_signal_views import activate_a, activate_b, make_views, verify_views


class McpChallenges(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        settings = self.root / "kernel" / "settings"
        settings.mkdir(parents=True)
        (settings / "builtin.data.json").write_text(json.dumps({"derived_root": str(self.root / "derived")}))
        self.kernel = KernelRuntime(data_root=settings.parent, load_external_plugins=False)
        self.addCleanup(self.app.sendPostedEvents, None, QEvent.DeferredDelete)
        self.addCleanup(self.app.processEvents)
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.ok and boot.healthy, boot.to_dict())
        agent = self.kernel.active_instance("builtin.agent")
        self.rt = agent.plugin.runtime
        self.access = agent.context.get_service("kernel.action_access")
        self.rt.set_authorization_level("auto")
        self.rt.confirm_mcp_pair = Mock(return_value=True)
        self.rt.confirm_mcp_image = Mock(return_value=False)
        self.session = self.rt.active_session()
        self.seq = itertools.count(1)
        self.protocol = None

    def _rpc(self, method, params=None):
        request = {"jsonrpc": "2.0", "id": next(self.seq), "method": method, "params": params or {}}
        # Exercise the JSON boundary, including missing values. Don't pass Python
        # snapshots, direct references to a page, or NaNs to the client.
        reply = self.protocol.receive(json.loads(json.dumps(request, allow_nan=False)))
        self.assertEqual(reply["id"], request["id"])
        return json.loads(json.dumps(reply, allow_nan=False))

    def _pair(self):
        if self.protocol:
            self.protocol.session.revoke()
        self.protocol = Protocol(self.rt._approve_mcp_client, self.rt._report_mcp_tool)
        handshake = self._rpc("initialize", {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "local-challenge", "version": "1"},
        })
        self.assertIn("result", handshake, handshake)
        self.protocol.receive({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(self.protocol.session.session_id, self.session.id)

    def _tools(self):
        return {item["name"]: item["inputSchema"] for item in self._rpc("tools/list")["result"]["tools"]}

    def _call(self, tool, *, allowed=True, **args):
        reply = self._rpc("tools/call", {"name": tool, "arguments": args})
        self.assertIn("result", reply, reply)
        result = reply["result"]
        self.assertEqual(len(result["content"]), 1)
        self.assertEqual(result["content"][0]["type"], "text")
        data = json.loads(result["content"][0]["text"])
        self.assertEqual(result["isError"], not allowed, data)
        self.assertIs(data["ok"], allowed, data)
        return data

    def test_5a_raw_two_region_spectra_authorization_and_curve(self):
        source_id, page_id = load_tr_pair(self.kernel, self.root)
        data = self.kernel.services.lookup("core.data")
        workspace = self.kernel.services.lookup("core.workspace")

        def source():
            return data.capture_view_data(page_id=page_id, scope="source_raw", include_source_transforms=False)

        before = source()
        raw = before.array.copy()
        coordinates = [axis.values.copy() for axis in (*before.axes, before.scan)]
        original = copy.deepcopy(workspace.get_page(page_id))
        self.rt.toggle_source(self.session.id, source_id, False)
        self._pair()
        self.assertFalse(self._call("get_workspace")["sources"])
        denied = self._call("describe_page", allowed=False, page_id=page_id)
        self.assertEqual(denied["error_code"], "not_authorized")
        self.rt.toggle_source(self.session.id, source_id, True)
        self._pair()
        self.assertEqual(self.protocol.session.sources, {source_id})
        tools = self._tools()
        self.assertIn("scan_peaks", tools["measure"]["properties"]["operation"]["enum"])
        self.assertIn("scan_curve", tools["commit_result"]["properties"]["artifact"]["enum"])
        available = self._call("get_workspace")
        only_source, = available["sources"]
        self.assertEqual(only_source["display_name"], "TR-pair")
        desc = self._call("describe_page", page_id=available["active_page"]["page_id"])
        target = {key: desc[key] for key in ("source_id", "page_id", "revision")}
        self.assertEqual((target["source_id"], target["page_id"]), (source_id, page_id))
        inputs = {
            "operation": "scan_peaks", "axis": "E", "units": "physical", "ranges": {"E": [-0.20, -0.04]},
            "regions": [
                {"id": "A", "ranges": {"X": [-0.31, -0.19], "Y": [-0.06, 0.06]}},
                {"id": "B", "ranges": {"X": [0.19, 0.31], "Y": [-0.06, 0.06]}},
            ],
            "difference": {"left": "A", "right": "B", "baseline_before": 0, "unit": "meV"},
        }
        measured = self._call("measure", **target, **inputs)
        evidence = measured["evidence"]
        for field, value in target.items():
            self.assertEqual(evidence["target"][field], value)
        self.assertEqual(evidence["target"]["data_generation"], before.data_generation)
        self.assertEqual(evidence["target"]["scope"], "source_raw")
        self.assertIs(evidence["target"]["include_source_transforms"], False)
        conditions = evidence["conditions"]
        for key in ("regions", "ranges", "axis", "units", "difference"):
            self.assertEqual(conditions[key], inputs[key])
        self.assertEqual(conditions["peak_rule"], "unique_maximum_nonflat")
        self.assertEqual(conditions["aggregation"], "mean_valid")
        self._check_peak_rows(measured["measured"])
        submit = dict(**target, result_id=measured["result_id"], artifact="scan_curve",
                      criterion="A minus B, strongest unique peak of the mean spectrum, relative to negative delays",
                      request_id="leave-curve")
        result = self._call("commit_result", **submit)
        rid = result["result_page_id"]
        self.assertNotEqual(rid, page_id)
        saved = self._call("describe_page", page_id=rid)
        self.assertEqual((saved["source_id"], saved["page_id"]), (source_id, rid))
        params = saved["page"]["provenance"]["params"]
        self.assertEqual(params["evidence"]["conditions"], evidence["conditions"])
        self.assertEqual(params["evidence"]["target"], evidence["target"])
        curve = params["base_curve"]
        self.assertEqual((curve["x_unit"], curve["y_unit"]), ("fs", "meV"))
        rows = measured["measured"]["rows"]
        self.assertEqual(curve["x_data"], [r["coordinate"] for r in rows])
        self.assertEqual(curve["y_data"], [r["change"] for r in rows])
        self.assertIsNone(curve["y_data"][4])
        assert_tr_pair_result(self, self.kernel, rid)
        self.assertEqual({p.page_id for p in workspace.list_pages()}, {page_id, rid})
        self.assertEqual(workspace.active_page().page_id, page_id)
        self.assertEqual(self._call("describe_page", page_id=page_id)["revision"], desc["revision"])
        self.assertEqual(workspace.get_page(page_id), original)
        after = source()
        self.assertEqual(before.data_generation, after.data_generation)
        np.testing.assert_array_equal(after.array, raw)
        for axis, expected in zip((*after.axes, after.scan), coordinates, strict=True):
            np.testing.assert_array_equal(axis.values, expected)
        self.rt.toggle_source(self.session.id, source_id, False)
        denied = self._rpc("tools/call", {"name": "commit_result", "arguments": submit})
        self.assertEqual(denied["error"]["code"], -32002)
        self.assertEqual({p.page_id for p in workspace.list_pages()}, {page_id, rid})
        self.rt.confirm_mcp_image.assert_not_called()

    def _check_peak_rows(self, measured):
        # Reference values only enter the assertions. The caller receives no
        # generation parameters, selected indices or precomputed answers.
        self.assertEqual((measured["scan_unit"], measured["peak_unit"]), ("fs", "meV"))
        self.assertAlmostEqual(measured["baseline"], 50, delta=1)
        rows = measured["rows"]
        self.assertEqual([r["frame_index"] for r in rows], list(range(7)))
        self.assertEqual([r["coordinate"] for r in rows], [-240, -80, 0, 70, 150, 310, 650])
        for i, (a, b, change) in enumerate((
            (-106, -154, -2), (-92, -144, 2), (-92, -150, 8), (-66, -140, 24),
            (None, -156, None), (-84, -146, 12), (-104, -148, -6),
        )):
            row = rows[i]
            self.assertEqual(row["status"]["B"], "ok")
            self.assertAlmostEqual(row["peaks"]["B"], b, delta=1)
            if a is None:
                self.assertEqual(row["status"]["A"], "flat")
                self.assertIsNone(row["peaks"]["A"])
                self.assertIsNone(row["difference"])
                self.assertIsNone(row["change"])
            else:
                self.assertEqual(row["status"]["A"], "ok")
                self.assertAlmostEqual(row["peaks"]["A"], a, delta=1)
                self.assertAlmostEqual(row["difference"], a - b, delta=1)
                self.assertAlmostEqual(row["change"], change, delta=1)
        largest = max((r for r in rows if r["coordinate"] >= 0 and r["change"] is not None),
                      key=lambda r: r["change"])
        self.assertEqual(largest["coordinate"], 70)
        self.assertAlmostEqual(largest["change"], 24, delta=1)

    def _project_call(self, tool, **kwargs):
        return self._call(tool, project_id=PROJECT_ID, **kwargs)

    def _card(self):
        return self.rt.projects.card_summary(PROJECT_ID, access=self.access)

    def _write_revision(self, revision):
        # The client has a file list from the authoring script. Read existing
        # files through the paired tool, never via the test process's filesystem.
        for path, content in project_files(revision).items():
            is_new = revision == 1 and path not in ("plugin.json", "entry.py", "README.md")
            baseline = ""
            if not is_new:
                read = self._project_call("read_project_file", path=path)
                self.assertTrue(read["complete"])
                baseline = read["file_digest"]
                if read["content"] == content:
                    continue
            written = self._project_call("write_project_file", path=path, content=content, baseline=baseline,
                                         request_id=f"v{revision}-{next(self.seq)}")
            checked = self._project_call("read_project_file", path=path)
            self.assertTrue(checked["complete"])
            self.assertEqual(checked["file_digest"], written["file_digest"])
            if path == "plugin.json":
                self.assertEqual(json.loads(checked["content"]), json.loads(content))
            else:
                self.assertEqual(checked["content"], content)
        docs = self._project_call("read_project_file", path="README.md")
        self.assertIn("弱信号", docs["content"])
        if revision == 2:
            self.assertIn("最短段长", docs["content"])
        return docs["project_digest"]

    def _verify_and_try(self, digest, *, reload=False):
        folder = self.rt.projects.project_dir(PROJECT_ID)
        self.assertEqual(compute_tree_digest(folder), digest)
        self.assertEqual(self._project_call("check_project")["digest"], digest)
        report = self._project_call("test_project")
        self.assertEqual(report["content_sha256"], digest)
        self.assertTrue(report["numeric_passed"] and report["interaction_passed"], report)
        verb = "reload_project" if reload else "load_project"
        trial = self._project_call(verb, confirmed_content_sha256=digest)
        self.assertEqual(trial["content_sha256"], digest)
        card = self._card()
        self.assertEqual(card["test"], {"state": "passed", "content_sha256": digest})
        self.assertEqual(card["trial_digest"], digest)
        self.assertEqual(card["digest"], digest)
        return card

    def _deny_finished_action(self):
        self.assertNotIn(wire_name(ACTION_ID), self._tools())
        self.assertNotIn(ACTION_ID, {t["tool_id"] for t in self._call("list_plugin_actions")["tools"]})
        for name in (ACTION_ID, wire_name(ACTION_ID)):
            rejected = self._rpc("tools/call", {"name": name, "arguments": {}})
            self.assertEqual(rejected["error"]["code"], -32602)
        self._call("describe_plugin_action", tool_id=ACTION_ID, allowed=False)
        self._call("run_plugin_action", tool_id=ACTION_ID, request_id="not-granted", allowed=False)

    def test_5b_authoring_does_not_grant_the_finished_action(self):
        self._pair()
        self.assertFalse(self.protocol.session.project_id)
        self.assertEqual(self._call("list_projects")["projects"], [])
        denied = self._project_call("write_project_file", path="plugin.json", baseline="",
                                    content=project_files(1)["plugin.json"], request_id="no-project", allowed=False)
        self.assertEqual(denied["error_code"], "not_authorized")
        self.assertFalse(self.rt.projects.exists(PROJECT_ID))

        # The local user chooses a blank editable project and approves a new
        # connection. No installation or model call takes place.
        self.rt.projects.store.create(PROJECT_ID, name="弱信号断段")
        self.session.project_id = PROJECT_ID
        self._pair()
        self.assertEqual(self.protocol.session.project_id, PROJECT_ID)
        first = self._write_revision(1)
        first_card = self._verify_and_try(first)
        self.assertEqual(first_card["trial_version"], "0.1.0")
        self.assertEqual(first_card["action_scopes"][ACTION_ID]["scope"], "manual")
        self._deny_finished_action()
        views = make_views(self.kernel)
        verify_views(self, self.kernel, views, 1)

        # A different connection edits the same project, with fresh full reads.
        self._pair()
        second = self._write_revision(2)
        self.assertNotEqual(second, first)
        self.assertEqual(self._card()["test"], {"state": "stale", "content_sha256": first})
        self.assertEqual(self._card()["trial_digest"], first)
        second_card = self._verify_and_try(second, reload=True)
        self.assertEqual(second_card["trial_version"], "0.2.0")
        self.assertEqual(second_card["action_scopes"][ACTION_ID]["scope"], "manual")
        self._deny_finished_action()
        verify_views(self, self.kernel, views, 2)

        # Only a separate local author decision can open the finished tool.
        choice = self.rt.projects.set_action_scope(
            PROJECT_ID, ACTION_ID, "external", baseline=second, access=self.access)
        self.assertTrue(choice["ok"], choice)
        self._deny_finished_action()
        opened = self._verify_and_try(choice["project"]["digest"], reload=True)
        self.assertEqual(opened["action_scopes"][ACTION_ID]["scope"], "external")
        self.assertTrue(self.rt.set_session_target(self.session.id, "", views.a.page_id)["ok"])
        self._pair()
        self.assertEqual(self.protocol.session.pages, {views.a.page_id})
        self.assertIn(wire_name(ACTION_ID), self._tools())
        for args, expected in (
            ({}, [[-2, -1, 2]]),
            ({"threshold": 6}, [[-4, -1, 4], [1, 3, 3]]),
            ({"threshold": 5, "min_length": 1}, [[-4, -4, 1], [-2, -1, 2], [1, 1, 1], [3, 3, 1]]),
            ({"threshold": 5, "min_length": 2}, [[-2, -1, 2]]),
        ):
            actual = self._call(wire_name(ACTION_ID), **args)
            self.assertEqual(actual["unit"], "Å⁻¹")
            self.assertEqual(actual["segments"], expected)
            self.assertEqual(actual["count"], len(expected))
        activate_b(self.kernel, views)
        for name, args in (
            (ACTION_ID, {"threshold": 6}),
            (wire_name(ACTION_ID), {"threshold": 6}),
            ("run_plugin_action", {"tool_id": ACTION_ID, "params": {"threshold": 6}, "request_id": "unbound-b"}),
            ("operate_control", {"control_id": "tool:" + ACTION_ID, "page_id": views.a.page_id,
                                 "value": '{"threshold": 6}', "request_id": "unbound-b-control"}),
        ):
            with self.subTest(unapproved_focus=name):
                blocked = self._call(name, **args, allowed=False)
                self.assertEqual(blocked["error_code"], "not_authorized")
                self.assertNotIn("segments", blocked)
        self.assertTrue(self.rt.set_session_target(self.session.id, "", views.b.page_id)["ok"])
        self._pair()
        self.assertEqual(self._call(ACTION_ID, threshold=6)["count"], 0)
        closed = self.rt.projects.set_action_scope(
            PROJECT_ID, ACTION_ID, "manual", baseline=opened["digest"], access=self.access)
        self.assertTrue(closed["ok"], closed)
        self._deny_finished_action()
        self.assertEqual(self._card()["action_scopes"][ACTION_ID]["scope"], "manual")
        activate_a(self.kernel, views)
        self.rt.confirm_mcp_image.assert_not_called()
