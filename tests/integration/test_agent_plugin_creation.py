"""The whole making path on synthetic data: two versions, two flows, a restart, both ends.

A background-subtraction algorithm is made, tested and published as v1, flow A binds it,
a changed source becomes v2 and flow B binds that. After a restart the manifest alone
decides, another dataset is loaded, and both flows run from the built-in assistant and
from an MCP client. Every run goes through the real restricted process.
"""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.agent import mcp, sandbox
from bandscope.agent.personal import PersonalLibrary
from bandscope.app import agent_flows
from bandscope.app.agent_memory import TaskMemory
from bandscope.app.agent_operations import AgentSession
from bandscope.app.agent_worker import IsolatedRunner, page_inputs
from bandscope.app.analysis_operations import EdcAnalysisRequest, resolve_target
from tests.support.agent_reference import read_csv, write_source
from tests.support.view_recipe import control_window

SOURCE = (
    "import numpy as np\n\n\ndef run(inputs, params):\n"
    "    data, x, y = inputs[\"data\"], inputs[\"x\"], inputs[\"y\"]\n"
    "    window = (y >= params[\"low\"]) & (y <= params[\"high\"])\n"
    "    background = (y >= params[\"bg_low\"]) & (y <= params[\"bg_high\"])\n"
    "    clean = data - np.nanmean(data[:, background], axis=1, keepdims=True)\n"
    "    return {\"x\": x, \"y\": params[\"scale\"] * np.nansum(clean[:, window], axis=1)}\n")
PARAMETERS = [
    {"name": "low", "type": "number", "unit": "", "default": -0.2},
    {"name": "high", "type": "number", "unit": "", "default": 0.4},
    {"name": "bg_low", "type": "number", "unit": "", "default": -1.6},
    {"name": "bg_high", "type": "number", "unit": "", "default": -1.0},
    {"name": "scale", "type": "number", "unit": "", "default": 1.0},
]
PARAMS = {"low": -0.4, "high": 0.6, "bg_low": -1.8, "bg_high": -1.2, "scale": 1.0}
SAMPLE = {"data": [[1.0, 2.0, 3.0, 4.0], [5.0, 6.0, 7.0, 8.0]],
          "x": [-1.0, 1.0], "y": [-1.5, -0.5, 0.5, 1.5]}


def reference(data, x, y, params):
    """The same calculation without BandScope: background window, subtract, integrate."""
    data, y = np.asarray(data, dtype=np.float64), np.asarray(y, dtype=np.float64)
    window = (y >= params["low"]) & (y <= params["high"])
    background = (y >= params["bg_low"]) & (y <= params["bg_high"])
    clean = data - np.nanmean(data[:, background], axis=1, keepdims=True)
    return np.asarray(x, dtype=np.float64), params["scale"] * np.nansum(clean[:, window], axis=1)


def algorithm(source, factor=1.0):
    """One algorithm revision with a synthetic sample whose answer is computed here."""
    x, y = reference(SAMPLE["data"], SAMPLE["x"], SAMPLE["y"], PARAMS)
    return {"schema": 1, "kind": "algorithm", "name": "背景扣除", "description": "",
            "parameters": PARAMETERS, "inputs": ["source", "page"],
            "outputs": [{"name": "curve", "kind": "curve_1d", "unit": "a.u.", "label": "强度"}],
            "samples": [{"name": "2x4", "params": PARAMS, "inputs": SAMPLE,
                         "expected": {"x": x.tolist(), "y": (factor * y).tolist()}}],
            "source": source}


def flow(version, digest, filename):
    """A flow that runs the bound revision on the page and exports its curve."""
    return {"schema": 1, "kind": "flow", "name": "流程 " + filename[0].upper(), "description": "",
            "parameters": [], "inputs": ["source", "page", "directory"],
            "writes": ["page", "directory"], "outputs": [],
            "steps": [
                {"id": "sub", "action": f"library:bgsub@{version}", "digest": digest,
                 "args": {"source_id": "$source", "page_id": "$page", **PARAMS}},
                {"id": "result", "action": "describe_page",
                 "args": {"source_id": "$source", "page_id": "$sub.result_page_id"}},
                {"id": "csv", "action": "export_1d",
                 "args": {"source_id": "$source", "page_id": "$sub.result_page_id",
                          "revision": "$result.revision", "kind": "data", "fmt": "csv",
                          "filename": filename, "request_id": "$run.csv"}},
            ]}


@unittest.skipUnless(sandbox.available(), "the restricted process launcher needs Windows")
class MakingPath(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls._tmp = tempfile.TemporaryDirectory(prefix="bandscope-making-path-")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.root = Path(cls._tmp.name)
        cls.runner = IsolatedRunner(root=cls.root / "worker", timeout=20.0)
        cls.addClassCleanup(cls.runner.close)
        try:
            cls.runner.run({"entry": "run",
                           "source": "def run(inputs, params):\n    return {\"x\": [0.0], \"y\": [0.0]}\n",
                           "outputs": [{"name": "curve", "kind": "curve_1d", "unit": "a.u."}]}, {}, {})
        except Exception as error:  # no AppContainer on this machine: say so, do not fail
            if type(error).__name__ not in {"OSError", "Rejected"}:
                raise
            raise unittest.SkipTest(f"restricted process unavailable: {error}") from error

    def setUp(self):
        # A short directory per case: the library adds digest names below it.
        self.case = self.root / hashlib.sha1(self.id().encode("utf-8")).hexdigest()[:12]
        self.case.mkdir(parents=True)
        self.library_root = self.case / "personal"
        self.addCleanup(agent_flows.close_isolated_runner)
        patcher = patch.object(agent_flows, "isolated_runner", return_value=self.runner)
        patcher.start()
        self.addCleanup(patcher.stop)

    def open(self, kind, library):
        """A fresh window with one synthetic source and the given library."""
        window = control_window()
        self.addCleanup(window.close)
        self.assertTrue(window.load_data(str(write_source(self.case / f"source_{kind}.npz", kind))))
        window.core.source_identity.future.result(timeout=15)
        window._personal_library = library
        return window, window.source_manager.active_id

    def session(self, window, source_id, directory, confirm=None):
        return AgentSession(window, [source_id], directory, mode="always", memory=TaskMemory(),
                            extra_scopes=("draft", "synthetic"), confirm=confirm)

    def slice_page(self, session, source_id):
        home = session.window.left_workspace.current_spec().page_id
        made = session.call("create_result", {"source_id": source_id, "page_id": home,
                                              "action": "slice_xy", "request_id": "slice"})
        self.assertTrue(made["ok"], made)
        return made["page_id"]

    def test_two_versions_two_flows_a_restart_and_both_entry_points(self):
        # Make v1 and v2, bind each to its own flow, on dataset A.
        library = PersonalLibrary(self.library_root)
        window, source_id = self.open("A", library)
        (self.case / "make").mkdir()
        session = self.session(window, source_id, self.case / "make")
        versions = {}
        for version, source, factor in ((1, SOURCE, 1.0),
                                       (2, SOURCE.replace("params[\"scale\"] * ", "2.0 * "), 2.0)):
            saved = session.call("save_draft", {"plugin_id": "bgsub", "kind": "algorithm",
                                                "name": "背景扣除", "declaration": algorithm(source, factor),
                                                "request_id": f"alg-{version}"})
            self.assertEqual(saved["problems"], [])
            checked = session.call("validate_draft", {"plugin_id": "bgsub", "version": saved["version"],
                                                        "request_id": f"alg-{version}-check"})
            # A static check publishes nothing: the default stays what the last passed test made it.
            self.assertEqual((checked["state"], checked["default_version"]),
                             ("usable", None if version == 1 else 1))
            tested = session.call("test_algorithm", {"action_id": f"library:bgsub@{saved['version']}",
                                                    "request_id": f"alg-{version}-test"})
            self.assertTrue(tested["ok"], tested)
            versions[version] = saved
        self.assertEqual(library.default("bgsub").version, 2)
        for name, version in (("flow-a", 1), ("flow-b", 2)):
            saved = session.call("save_draft", {"plugin_id": name, "kind": "flow", "name": name,
                                                "declaration": flow(version, versions[version]["digest"],
                                                                     f"{name}.csv"),
                                                "request_id": f"{name}-save"})
            self.assertEqual(saved["problems"], [])
            published = session.call("validate_draft", {"plugin_id": name, "version": saved["version"],
                                                      "request_id": f"{name}-check"})
            self.assertEqual(published["default_version"], saved["version"])

        # Restart: a new window and a new library object on the same files, dataset B.
        library = PersonalLibrary(self.library_root)
        window, source_id = self.open("B", library)
        self.assertEqual([item["action_id"] for item in library.actions()],
                         ["library:bgsub", "library:flow-a", "library:flow-b"])
        asked = []

        def confirm(name, detail):
            asked.append((name, detail))
            return True

        (self.case / "run-local").mkdir()
        local = self.session(window, source_id, self.case / "run-local", confirm=confirm)
        page_id = self.slice_page(local, source_id)
        target = resolve_target(window, EdcAnalysisRequest(source_id, page_id))
        inputs, _ = page_inputs(window, target)
        x, y = reference(inputs["data"], inputs["x"], inputs["y"], PARAMS)
        (self.case / "run-mcp").mkdir()
        protocol = mcp.Protocol(lambda client: self.session(window, source_id, self.case / "run-mcp",
                                                            confirm=confirm), lambda *args: None)
        protocol.receive({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"clientInfo": {"name": "fixture"}}})
        protocol.receive({"jsonrpc": "2.0", "method": "notifications/initialized"})

        def remote(name, args):
            reply = protocol.receive({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                      "params": {"name": name, "arguments": args}})
            return json.loads(reply["result"]["content"][0]["text"])

        first = {}
        for origin, call, directory, tag in (("local", local.call, self.case / "run-local", "l"),
                                           ("mcp", remote, self.case / "run-mcp", "m")):
            for name, version, scale in (("flow-a", 1, 1.0), ("flow-b", 2, 2.0)):
                result = call("run_plugin_action", {"action_id": f"library:{name}",
                                               "source_id": source_id, "page_id": page_id,
                                               "request_id": f"{tag}-{name}"})
                self.assertTrue(result["ok"], result)
                first[(tag, name)] = result
                # The version the flow was bound to ran, whatever the library's default is now.
                self.assertEqual(asked[-1][0], "run_algorithm")
                self.assertEqual(asked[-1][1]["action"], f"library:bgsub@{version}")
                self.assertEqual(asked[-1][1]["digest"], versions[version]["digest"])
                self.assertTrue(asked[-1][1]["test"]["passed"])
                self.assertEqual(asked[-1][1]["params"], PARAMS)
                self.assertEqual(window.source_manager.owner_of(result["result_page_ids"][0]), source_id)
                energy, columns = read_csv(directory / f"{name}.csv")
                np.testing.assert_allclose(energy, x)
                np.testing.assert_allclose(columns[:, 0], scale * y, rtol=1e-5, atol=1e-4)
        self.assertEqual(sorted(item.name for item in (self.case / "run-local").iterdir()),
                         ["flow-a.csv", "flow-b.csv"])
        self.assertEqual(sorted(item.name for item in (self.case / "run-mcp").iterdir()),
                         ["flow-a.csv", "flow-b.csv"])
        # A repeated request produces nothing new; the same id with other arguments is refused.
        pages = len(window.source_manager.get(source_id).page_ids)
        again = local.call("run_plugin_action", {"action_id": "library:flow-a", "source_id": source_id,
                                                "page_id": page_id, "request_id": "l-flow-a"})
        self.assertTrue(again["ok"])
        self.assertEqual(again["result_page_ids"], first[("l", "flow-a")]["result_page_ids"])
        self.assertEqual(len(window.source_manager.get(source_id).page_ids), pages)
        conflict = local.call("run_plugin_action", {"action_id": "library:flow-b", "source_id": source_id,
                                                   "page_id": page_id, "request_id": "l-flow-a"})
        self.assertEqual(conflict["error_code"], "request_conflict")

    def test_a_revoked_grant_or_a_disabled_version_stops_before_anything_is_written(self):
        library = PersonalLibrary(self.library_root)
        window, source_id = self.open("A", library)
        (self.case / "out").mkdir()
        session = self.session(window, source_id, self.case / "out")
        saved = session.call("save_draft", {"plugin_id": "bgsub", "kind": "algorithm", "name": "背景扣除",
                                            "declaration": algorithm(SOURCE), "request_id": "alg-1"})
        session.call("validate_draft", {"plugin_id": "bgsub", "version": saved["version"],
                                       "request_id": "alg-1-check"})
        session.call("test_algorithm", {"action_id": f"library:bgsub@{saved['version']}",
                                        "request_id": "alg-1-test"})
        flow_saved = session.call("save_draft", {"plugin_id": "flow-a", "kind": "flow", "name": "flow-a",
                                                 "declaration": flow(saved["version"], saved["digest"],
                                                                      "flow-a.csv"),
                                                 "request_id": "flow-save"})
        session.call("validate_draft", {"plugin_id": "flow-a", "version": flow_saved["version"],
                                       "request_id": "flow-check"})
        home = window.left_workspace.current_spec().page_id
        page_id = self.slice_page(session, source_id)
        target = {"source_id": source_id, "page_id": page_id}
        before = len(window.source_manager.get(source_id).page_ids)

        # The grant is revoked while the confirmation is on screen: nothing runs.
        revoked = self.session(window, source_id, self.case / "out",
                               confirm=lambda name, detail: (revoked.revoke(), True)[1])
        refused = revoked.call("run_plugin_action", dict(target, action_id="library:flow-a",
                                                         request_id="run-revoked"))
        # The grant ended during the call: its result is refused as a whole, not reported step by step.
        self.assertEqual((refused["ok"], refused["error_code"]), (False, "revoked"))
        self.assertEqual(len(window.source_manager.get(source_id).page_ids), before)
        self.assertEqual(list((self.case / "out").iterdir()), [])

        # The bound version is disabled: the flow is refused before its first step.
        library.set_revision_enabled("bgsub", saved["version"], False)
        blocked = session.call("run_plugin_action", dict(target, action_id="library:flow-a",
                                                         request_id="run-disabled"))
        self.assertEqual(blocked["error_code"], "dependency_unavailable")
        self.assertEqual(blocked["problems"][0]["reason"], "disabled")
        self.assertEqual(len(window.source_manager.get(source_id).page_ids), before)
        self.assertEqual(list((self.case / "out").iterdir()), [])

        # The user looks at another page while the confirmation is on screen: the result
        # still belongs to the page that was confirmed.
        library.set_revision_enabled("bgsub", saved["version"], True)

        def look_away(name, detail):
            session.call("manage_view", {"source_id": source_id, "page_id": home, "action": "activate",
                                        "request_id": "away"})
            return True

        kept = self.session(window, source_id, self.case / "out", confirm=look_away).call(
            "run_plugin_action", dict(target, action_id="library:flow-a", request_id="run-away"))
        self.assertTrue(kept["ok"], kept)
        self.assertEqual(window.source_manager.owner_of(kept["result_page_ids"][0]), source_id)
        self.assertEqual(sorted(item.name for item in (self.case / "out").iterdir()), ["flow-a.csv"])


if __name__ == "__main__":
    unittest.main()
