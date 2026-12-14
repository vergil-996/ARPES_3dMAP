"""Personal library on the host: saved flows, version bindings and refusals.

The flows here are built from a finished task or from declarations, run on another
dataset with other selections and another directory, and never through a model.
Algorithm versions use a fixed stand-in that executes no Python.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.agent import mcp
from bandscope.agent.flows import check_flow, draft_from_calls, upgrade_binding
from bandscope.agent.personal import LibraryError, PersonalLibrary
from bandscope.agent.tools import TOOLS
from bandscope.app import agent_flows
from bandscope.app.agent_memory import TaskMemory
from bandscope.app.agent_operations import AgentSession
from bandscope.core.crop_model import CropSelection
from tests.support.agent_reference import (
    SELECTIONS, expected_edc, matches_expected, read_csv, write_source,
)
from tests.support.view_recipe import control_window

OTHER_BOXES = ((-0.8, 0.0, -1.8, -0.2, -0.6, 0.8), (0.4, 1.0, 0.2, 1.6, -0.6, 0.8))
STAND_IN_X = np.linspace(-1.0, 1.0, 5)


def stand_in(declaration, revision, params, target, window=None):
    """Fixed action for one algorithm version; no Python from the library is executed."""
    scale = {1: 1.0, 2: 2.0}[revision["version"]]
    label = f"背景扣除 v{revision['version']}"
    return [{"name": "curve", "kind": "curve_1d", "label": label, "unit": "a.u.",
             "axis_unit": "", "axis2_unit": "", "labels": [label], "x_label": "kx", "y_label": "",
             "arrays": {"x": STAND_IN_X, "y": scale * STAND_IN_X + 1.0},
             "summary": {"x": {"shape": [5]}, "y": {"shape": [5]}}}]


def algorithm(source):
    return {"schema": 1, "kind": "algorithm", "name": "背景扣除", "description": "", "parameters": [],
            "inputs": ["source", "page"], "outputs": [{"name": "curve", "kind": "curve_1d", "unit": "a.u."}],
            "source": source}


def bound_flow(name, version, digest, filename):
    return {"schema": 1, "kind": "flow", "name": name, "description": "", "parameters": [],
            "inputs": ["source", "page", "directory"], "writes": ["page", "directory"], "outputs": [],
            "steps": [
                {"id": "sub", "action": f"library:bgsub@{version}", "digest": digest,
                 "args": {"source_id": "$source", "page_id": "$page"}},
                {"id": "result", "action": "describe_page",
                 "args": {"source_id": "$source", "page_id": "$sub.result_page_id"}},
                {"id": "csv", "action": "export_1d",
                 "args": {"source_id": "$source", "page_id": "$sub.result_page_id",
                          "revision": "$result.revision", "kind": "data", "fmt": "csv",
                          "filename": filename, "request_id": "$run.csv"}},
            ]}


class FlowHost(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "out"
        self.out.mkdir()
        self.sources = {kind: write_source(self.root / f"source_{kind}.npz", kind) for kind in "AB"}
        self.window = w = control_window()
        self.addCleanup(w.close)
        self.ids, self.homes = {}, {}
        for kind in "AB":
            self.assertTrue(w.load_data(str(self.sources[kind])))
            w.core.source_identity.future.result(timeout=15)
            self.ids[kind] = w.source_manager.active_id
            self.homes[kind] = w.left_workspace.current_spec().page_id
        w._personal_library = self.library = PersonalLibrary(self.root / "personal")
        self.addCleanup(agent_flows.unregister_runner, "bgsub")

    def test_the_window_owns_an_isolated_personal_library(self):
        fresh = control_window()
        self.addCleanup(fresh.close)
        library = fresh.__dict__.get("_personal_library")
        self.assertIsInstance(library, PersonalLibrary)
        self.assertEqual(library.root, Path(os.environ["BANDSCOPE_PERSONAL_ROOT"]))
        self.assertFalse(library.manifest_path.exists())

    def session(self, *kinds, directory=None, draft=False, **kwargs):
        return AgentSession(self.window, [self.ids[kind] for kind in kinds], directory or self.out,
                            mode="always", memory=TaskMemory(),
                            extra_scopes={"draft"} if draft else (), **kwargs)

    def select(self, kind, boxes):
        for bounds in boxes:
            self.window.selection_controller.page_selections.add(
                self.homes[kind], CropSelection("3d", ("X", "Y", "E"), bounds))

    def pages(self, kind):
        return len(self.window.source_manager.get(self.ids[kind]).page_ids)

    def reference_calls(self, session, kind):
        """Run the reference task through the session and keep its calls."""
        target = {"source_id": self.ids[kind], "page_id": self.homes[kind]}
        calls = []
        page = session.call("describe_page", target)
        calls.append({"name": "describe_page", "args": dict(target), "result": page})
        edc_args = dict(target, revision=page["revision"], register=True, request_id="edc",
                        selection_ids=["1", "2"])
        edc = session.call("run_selection_edc", edc_args)
        calls.append({"name": "run_selection_edc", "args": edc_args, "result": edc})
        result_target = {"source_id": self.ids[kind], "page_id": edc["result_page_id"]}
        described = session.call("describe_page", result_target)
        calls.append({"name": "describe_page", "args": result_target, "result": described})
        for fmt, kind_of in (("csv", "data"), ("pdf", "figure")):
            args = dict(result_target, revision=described["revision"], request_id=fmt, kind=kind_of,
                        fmt=fmt, filename=f"reference.{fmt}")
            calls.append({"name": "export_1d", "args": args, "result": session.call("export_1d", args)})
        self.assertTrue(all(call["result"]["ok"] for call in calls))
        return calls

    def save_flow(self, session, plugin_id, draft, request_id):
        saved = session.call("save_draft", {"plugin_id": plugin_id, "kind": "flow", "name": draft["name"],
                                            "declaration": draft, "request_id": request_id})
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(saved["problems"], [])
        validated = session.call("validate_draft", {"plugin_id": plugin_id, "version": saved["version"],
                                                    "request_id": request_id + "-check"})
        self.assertTrue(validated["ok"], validated)
        self.assertEqual(validated["state"], "usable")
        return saved

    def saved_dual_edc(self):
        self.select("A", SELECTIONS)
        session = self.session("A", draft=True)
        return self.save_flow(session, "dual-edc",
                              draft_from_calls(self.reference_calls(session, "A"), name="双选区 EDC"), "save-1")

    def other_run_args(self, **changes):
        return {"action_id": "library:dual-edc", "source_id": self.ids["B"], "page_id": self.homes["B"],
                "params": {"selection_ids": ["1", "2"], "csv_name": "b.csv", "pdf_name": "b.pdf"},
                "request_id": "run-1", **changes}

    # ------------------------------------------------------------------- 2A

    def test_a_saved_flow_reruns_on_another_dataset_without_the_model(self):
        saved = self.saved_dual_edc()
        session = self.session("A", draft=True)
        again = session.call("save_draft", {"plugin_id": "dual-edc", "kind": "flow", "name": "双选区 EDC",
                                            "declaration": self.library.payload("dual-edc", saved["version"]),
                                            "request_id": "save-2"})
        self.assertEqual((again["version"], again["digest"]), (saved["version"], saved["digest"]))
        self.select("B", OTHER_BOXES)
        other = self.root / "out2"
        other.mkdir()
        runner = self.session("A", "B", directory=other)
        before = self.pages("B")
        trial = runner.call("run_plugin_action", self.other_run_args(trial=True, request_id="trial-1"))
        self.assertTrue(trial["ok"], trial)
        self.assertEqual([step["status"] for step in trial["steps"]],
                         ["succeeded", "succeeded", "skipped", "skipped", "skipped"])
        self.assertEqual(self.pages("B"), before)
        self.assertEqual(list(other.iterdir()), [])
        done = runner.call("run_plugin_action", self.other_run_args())
        self.assertTrue(done["ok"], done)
        self.assertEqual([step["status"] for step in done["steps"]], ["succeeded"] * 5)
        self.assertEqual(self.pages("B"), before + 1)
        self.assertEqual(self.window.source_manager.owner_of(done["result_page_ids"][0]), self.ids["B"])
        energy, curves = read_csv(other / "b.csv")
        for index, bounds in enumerate(OTHER_BOXES):
            want_energy, want = expected_edc(self.sources["B"], bounds)
            self.assertTrue(matches_expected(energy, curves[:, index], want_energy, want), f"curve {index + 1}")
        self.assertTrue((other / "b.pdf").read_bytes().startswith(b"%PDF"))
        self.assertEqual(sorted(item.name for item in other.iterdir()), ["b.csv", "b.pdf"])

    def test_only_the_failed_step_is_redone(self):
        self.saved_dual_edc()
        self.select("B", OTHER_BOXES)
        other = self.root / "out2"
        other.mkdir()
        runner = self.session("A", "B", directory=other)
        before = self.pages("B")
        (other / "b.pdf").write_bytes(b"occupied")
        first = runner.call("run_plugin_action", self.other_run_args())
        self.assertFalse(first["ok"])
        self.assertEqual(first["failed_step"], "pdf")
        self.assertEqual([step["status"] for step in first["steps"]], ["succeeded"] * 4 + ["failed"])
        self.assertEqual(first["steps"][-1]["error_code"], "file_exists")
        self.assertEqual((other / "b.pdf").read_bytes(), b"occupied")
        (other / "b.pdf").unlink()
        redone = runner.call("run_plugin_action", self.other_run_args(
            run_id=first["run_id"], only=["pdf"], request_id="run-2"))
        self.assertTrue(redone["ok"], redone)
        self.assertEqual([step["id"] for step in redone["steps"]], ["pdf"])
        self.assertEqual(self.pages("B"), before + 1)
        self.assertTrue((other / "b.pdf").read_bytes().startswith(b"%PDF"))
        self.assertEqual(runner.call("run_plugin_action", self.other_run_args(
            run_id="nope", only=["pdf"], request_id="run-3"))["error_code"], "unknown_run")
        self.assertEqual(runner.call("run_plugin_action", self.other_run_args(
            run_id=first["run_id"], only=["missing"], request_id="run-4"))["error_code"], "unknown_step")
        # Redoing an early step does not complete a flow whose later step never ran.
        third = self.root / "out3"
        third.mkdir()
        (third / "b.csv").write_bytes(b"occupied")
        again = self.session("A", "B", directory=third)
        stopped = again.call("run_plugin_action", self.other_run_args(request_id="run-5"))
        self.assertEqual(stopped["failed_step"], "csv")
        (third / "b.csv").unlink()
        partial = again.call("run_plugin_action", self.other_run_args(
            run_id=stopped["run_id"], only=["csv"], request_id="run-6"))
        self.assertFalse(partial["ok"])
        self.assertEqual(partial["failed_step"], "pdf")
        self.assertEqual(partial["steps"][-1], {"id": "pdf", "action": "export_1d", "ok": False,
                                               "status": "not_run"})
        self.assertFalse((third / "b.pdf").exists())

    def test_an_unconfirmed_write_is_checked_before_anything_else(self):
        self.saved_dual_edc()
        self.select("B", OTHER_BOXES)
        other = self.root / "out2"
        other.mkdir()
        runner = self.session("A", "B", directory=other)
        real = os.rename

        def lost(source, destination):
            real(source, destination)
            raise RuntimeError("receipt lost")

        with patch("bandscope.app.agent_operations.os.rename", lost):
            done = runner.call("run_plugin_action", self.other_run_args())
        self.assertTrue(done["ok"], done)
        self.assertEqual([step["status"] for step in done["steps"]], ["succeeded"] * 3 + ["verified", "verified"])
        self.assertTrue((other / "b.csv").is_file() and (other / "b.pdf").is_file())

        def refused(source, destination):
            raise RuntimeError("receipt lost")

        with patch("bandscope.app.agent_operations.os.rename", refused):
            stopped = runner.call("run_plugin_action", self.other_run_args(
                request_id="run-2", params={"selection_ids": ["1"], "csv_name": "c.csv", "pdf_name": "c.pdf"}))
        self.assertFalse(stopped["ok"])
        self.assertEqual(stopped["failed_step"], "csv")
        self.assertTrue(stopped["steps"][-1]["requires_user"])
        self.assertEqual(sorted(item.name for item in other.iterdir()), ["b.csv", "b.pdf"])

    def test_the_host_refuses_what_the_declaration_or_the_grant_does_not_allow(self):
        self.saved_dual_edc()
        library = self.library
        broken = library.payload("dual-edc", 1)
        broken["steps"][1]["action"] = "operate_control"
        library.save_draft("broken", "flow", broken)
        library.mark_usable("broken", 1, {})
        library.save_draft("draft-only", "flow", library.payload("dual-edc", 1))
        session = self.session("A", "B")
        target = {"source_id": self.ids["A"], "page_id": self.homes["A"], "request_id": "r"}
        self.assertEqual(session.call("run_plugin_action", dict(target, action_id="library:broken"))["error_code"],
                         "invalid_flow")
        for action_id, reason in (("library:missing", "missing"), ("library:draft-only", "not_usable")):
            refused = session.call("run_plugin_action", dict(target, action_id=action_id))
            self.assertEqual((refused["error_code"], refused["reason"]), ("action_unavailable", reason))
        library.set_enabled("dual-edc", False)
        self.assertEqual(session.call("run_plugin_action", dict(target, action_id="library:dual-edc"))["reason"],
                         "disabled")
        library.set_enabled("dual-edc", True)
        self.assertEqual(session.call("run_plugin_action", dict(target, action_id="library:dual-edc",
                                                                source_id="elsewhere"))["error_code"],
                         "not_authorized")
        self.assertEqual(session.call("run_plugin_action", dict(target, action_id="library:dual-edc",
                                                                page_id=self.homes["B"]))["error_code"],
                         "source_page_mismatch")
        self.assertEqual(session.call("run_plugin_action", dict(target, action_id="library:dual-edc",
                                                                page_id="nowhere"))["error_code"],
                         "page_not_found")
        narrow = AgentSession(self.window, [self.ids["A"]], self.out, mode="always", scopes={"real"})
        self.assertEqual(narrow.call("run_plugin_action", dict(target, action_id="library:dual-edc"))["missing_scopes"],
                         ["write"])
        no_directory = AgentSession(self.window, [self.ids["A"]], None, mode="always")
        self.assertEqual(no_directory.call("run_plugin_action", dict(target, action_id="library:dual-edc"))["error_code"],
                         "directory_required")
        plain = self.session("A")
        self.assertNotIn("save_draft", plain.available())
        self.assertEqual(plain.call("save_draft", {"plugin_id": "x", "kind": "flow", "declaration": {},
                                                   "request_id": "s"})["error_code"], "not_authorized")
        del self.window._personal_library
        self.assertEqual(session.call("list_plugin_actions", {})["actions"], [])
        self.assertEqual(self.session("A", draft=True).call(
            "save_draft", {"plugin_id": "no-library", "kind": "flow", "declaration": {},
                           "request_id": "s2"})["error_code"], "library_unavailable")

    # ------------------------------------------------------------------- 2B

    def test_two_flows_keep_their_bound_versions(self):
        library = self.library
        agent_flows.register_runner("bgsub", stand_in)
        first = library.save_draft("bgsub", "algorithm", algorithm("x = 1"))
        second = library.save_draft("bgsub", "algorithm", algorithm("x = 2"))
        library.mark_usable("bgsub", first.version, {})
        library.mark_usable("bgsub", second.version, {})
        for plugin_id, revision, filename in (("flow-a", first, "a.csv"), ("flow-b", second, "b.csv")):
            library.mark_usable(plugin_id, library.save_draft(
                plugin_id, "flow", bound_flow(plugin_id, revision.version, revision.digest, filename)).version, {})

        def run(plugin_id, tag):
            directory = self.root / f"out-{tag}"
            directory.mkdir()
            runner = self.session("A", directory=directory)
            return runner, runner.call("run_plugin_action", {
                "action_id": f"library:{plugin_id}", "source_id": self.ids["A"],
                "page_id": self.homes["A"], "request_id": f"run-{tag}"}), directory

        def values(directory, filename):
            return read_csv(directory / filename)[1][:, 0]

        runner, result_a, directory = run("flow-a", "a1")
        self.assertTrue(result_a["ok"], result_a)
        np.testing.assert_allclose(values(directory, "a.csv"), STAND_IN_X + 1.0)
        _, result_b, directory = run("flow-b", "b1")
        self.assertTrue(result_b["ok"], result_b)
        np.testing.assert_allclose(values(directory, "b.csv"), 2.0 * STAND_IN_X + 1.0)
        self.assertEqual(self.window.source_manager.owner_of(result_b["result_page_ids"][0]), self.ids["A"])

        # After a restart the manifest alone decides; changing the default moves neither flow.
        self.window._personal_library = library = PersonalLibrary(self.root / "personal")
        self.assertEqual([item["action_id"] for item in library.actions()],
                         ["library:bgsub", "library:flow-a", "library:flow-b"])
        library.set_default("bgsub", first.version)
        library.set_default("bgsub", second.version)
        _, result_a, directory = run("flow-a", "a2")
        self.assertTrue(result_a["ok"], result_a)
        np.testing.assert_allclose(values(directory, "a.csv"), STAND_IN_X + 1.0)
        _, result_b, directory = run("flow-b", "b2")
        self.assertTrue(result_b["ok"], result_b)
        np.testing.assert_allclose(values(directory, "b.csv"), 2.0 * STAND_IN_X + 1.0)

        # A disabled version stops its flow and only its flow.
        library.set_revision_enabled("bgsub", first.version, False)
        _, blocked, _ = run("flow-a", "a3")
        self.assertEqual(blocked["error_code"], "dependency_unavailable")
        self.assertEqual(blocked["problems"], [{"step": "sub", "action": "library:bgsub@1", "reason": "disabled"}])
        _, result_b, directory = run("flow-b", "b3")
        self.assertTrue(result_b["ok"], result_b)
        np.testing.assert_allclose(values(directory, "b.csv"), 2.0 * STAND_IN_X + 1.0)

        # Without an executor neither runs; generated code is not a fallback.
        library.set_revision_enabled("bgsub", first.version, True)
        agent_flows.unregister_runner("bgsub")
        for plugin_id, tag in (("flow-a", "a4"), ("flow-b", "b4")):
            _, refused, _ = run(plugin_id, tag)
            self.assertEqual(refused["problems"][0]["reason"], "execution_unavailable")

        # Same id and version with other content cannot replace the stored revision.
        with self.assertRaises(LibraryError) as conflict:
            library.save_draft("bgsub", "algorithm", algorithm("x = 3"), version=1)
        self.assertEqual(conflict.exception.code, "version_conflict")
        self.assertEqual(library.payload("bgsub", 1)["source"], "x = 1")
        self.assertEqual([item.version for item in library.entry("bgsub").revisions], [1, 2])

    def test_a_flow_can_be_upgraded_on_its_own_and_rolled_back(self):
        library = self.library
        agent_flows.register_runner("bgsub", stand_in)
        first = library.save_draft("bgsub", "algorithm", algorithm("x = 1"))
        second = library.save_draft("bgsub", "algorithm", algorithm("x = 2"))
        library.mark_usable("bgsub", first.version, {})
        library.mark_usable("bgsub", second.version, {})
        library.mark_usable("flow-a", library.save_draft(
            "flow-a", "flow", bound_flow("flow-a", first.version, first.digest, "a.csv")).version, {})

        def run(tag):
            directory = self.root / f"out-{tag}"
            directory.mkdir()
            result = self.session("A", directory=directory).call("run_plugin_action", {
                "action_id": "library:flow-a", "source_id": self.ids["A"],
                "page_id": self.homes["A"], "request_id": f"run-{tag}"})
            self.assertTrue(result["ok"], result)
            return read_csv(directory / "a.csv")[1][:, 0]

        np.testing.assert_allclose(run("before"), STAND_IN_X + 1.0)
        upgraded = upgrade_binding(library.payload("flow-a", 1), "bgsub", library)
        self.assertEqual(check_flow(upgraded, resolve=lambda reference: {
            "digest": library.revision("bgsub", int(reference.rsplit("@", 1)[1])).digest}), [])
        revision = library.save_draft("flow-a", "flow", upgraded)
        changes = library.diff("flow-a", 1, revision.version)["changes"]
        self.assertEqual(changes[0]["detail"], [{
            "step": "sub", "change": "modified", "from": "library:bgsub@1", "to": "library:bgsub@2",
            "args_changed": False}])
        library.mark_usable("flow-a", revision.version, {})
        self.assertEqual(library.dependencies("flow-a", 1), (("bgsub", 1, first.digest),))
        self.assertEqual(library.dependencies("flow-a", 2), (("bgsub", 2, second.digest),))
        np.testing.assert_allclose(run("after"), 2.0 * STAND_IN_X + 1.0)
        library.set_default("flow-a", 1)
        np.testing.assert_allclose(run("rolled-back"), STAND_IN_X + 1.0)
        with self.assertRaises(LibraryError) as bound:
            library.remove_revision("bgsub", 1)
        self.assertEqual(bound.exception.code, "revision_referenced")

    def test_an_algorithm_draft_is_checked_statically_and_stays_closed(self):
        library = self.library
        session = self.session("A", draft=True)
        good = algorithm("def run(data, params):\n    return data")
        saved = session.call("save_draft", {"plugin_id": "bgsub", "kind": "algorithm", "name": "背景扣除",
                                            "declaration": good, "request_id": "alg-1"})
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(saved["problems"], [])
        validated = session.call("validate_draft", {"plugin_id": "bgsub", "version": saved["version"],
                                                    "request_id": "alg-1-check"})
        self.assertTrue(validated["ok"], validated)
        # A static check never publishes an algorithm: only a passed synthetic test does.
        self.assertEqual((validated["state"], validated["default_version"]), ("usable", None))
        described = session.call("describe_plugin_action", {"action_id": f"library:bgsub@{saved['version']}"})
        self.assertEqual((described["ok"], described["kind"]), (True, "algorithm"))
        self.assertEqual(described["declaration"]["source"], good["source"])
        target = {"source_id": self.ids["A"], "page_id": self.homes["A"]}
        before = self.pages("A")
        refused = session.call("run_plugin_action", dict(target, action_id=f"library:bgsub@{saved['version']}",
                                                        request_id="alg-run"))
        self.assertEqual((refused["error_code"], refused["reason"]), ("execution_unavailable", "execution_closed"))
        self.assertEqual(self.pages("A"), before)
        # A flow bound to it lists the missing executor before anything runs.
        library.mark_usable("flow-a", library.save_draft(
            "flow-a", "flow", bound_flow("flow-a", saved["version"], saved["digest"], "a.csv")).version, {})
        blocked = session.call("run_plugin_action", dict(target, action_id="library:flow-a", request_id="alg-flow"))
        self.assertEqual(blocked["error_code"], "dependency_unavailable")
        self.assertEqual(blocked["problems"][0]["reason"], "execution_unavailable")
        # A revision with a forbidden construct stays a draft, and the source diff can be reviewed.
        bad = algorithm("import os\ndef run(data, params):\n    return os.getcwd()")
        second = session.call("save_draft", {"plugin_id": "bgsub", "kind": "algorithm", "name": "背景扣除",
                                             "declaration": bad, "request_id": "alg-2"})
        self.assertTrue(second["ok"], second)
        self.assertEqual({item["code"] for item in second["problems"]}, {"forbidden_import"})
        unpublished = session.call("validate_draft", {"plugin_id": "bgsub", "version": second["version"],
                                                      "request_id": "alg-2-check"})
        self.assertEqual(unpublished["error_code"], "invalid_declaration")
        self.assertIsNone(library.default("bgsub"))
        changes = library.diff("bgsub", saved["version"], second["version"])["changes"]
        self.assertEqual([item["field"] for item in changes], ["source"])
        self.assertTrue(any(line.startswith("+import os") for line in changes[0]["detail"]))
        self.assertEqual(self.pages("A"), before)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_both_entry_points_see_the_same_library(self):
        self.saved_dual_edc()
        local = self.session("A", draft=True)
        protocol = mcp.Protocol(lambda client: self.session("A", draft=True), lambda *args: None)
        protocol.receive({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"clientInfo": {"name": "fixture"}}})
        protocol.receive({"jsonrpc": "2.0", "method": "notifications/initialized"})
        listed = protocol.receive({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        self.assertEqual({item["name"] for item in listed}, set(local.available()))
        self.assertIn("save_draft", {item["name"] for item in listed})

        def remote(name, args):
            reply = protocol.receive({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                      "params": {"name": name, "arguments": args}})
            return json.loads(reply["result"]["content"][0]["text"])

        self.assertEqual(local.call("list_plugin_actions", {})["actions"],
                         remote("list_plugin_actions", {})["actions"])
        self.assertEqual([item["action_id"] for item in local.call("list_plugin_actions", {})["actions"]],
                         ["library:dual-edc"])
        described = remote("describe_plugin_action", {"action_id": "library:dual-edc@1"})
        self.assertEqual((described["ok"], described["kind"], described["default_version"]), (True, "flow", 1))
        self.assertEqual(len(described["declaration"]["steps"]), 5)
        self.library.set_enabled("dual-edc", False)
        self.assertEqual(local.call("list_plugin_actions", {})["actions"], [])
        self.assertEqual(remote("list_plugin_actions", {})["actions"], [])


if __name__ == "__main__":
    unittest.main()
