"""Generated algorithm code in the restricted process: synthetic input, validated results.

Every case starts a real AppContainer child through the production launcher, on a private
copy of this interpreter, with synthetic data only. No case reads an experimental file,
needs the user's isolation verdict or trusts a saved plugin.
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.agent import sandbox
from bandscope.agent.personal import PersonalLibrary
from bandscope.agent.tools import Rejected
from bandscope.app import agent_flows
from bandscope.app.agent_memory import TaskMemory
from bandscope.app.agent_operations import AgentSession
from bandscope.app.agent_worker import IsolatedRunner, page_inputs
from bandscope.app.analysis_operations import EdcAnalysisRequest, resolve_target
from tests.support.agent_reference import read_csv, write_source
from tests.support.view_recipe import control_window

INTEGRATE = (
    "import numpy as np\n"
    "\n"
    "\n"
    "\ndef run(inputs, params):\n"
    "    data, x, y = inputs[\"data\"], inputs[\"x\"], inputs[\"y\"]\n"
    "    window = (y >= params[\"low\"]) & (y <= params[\"high\"])\n"
    "    return {\"x\": x, \"y\": np.nansum(data[:, window], axis=1)}\n"
)
#: The same algorithm with the wrong axis, and with the axis named explicitly.
WRONG = INTEGRATE.replace("axis=1", "axis=0")
FIXED = INTEGRATE.replace("axis=1", "axis=1, dtype=np.float64")
SAMPLE = {"name": "2x3", "params": {"low": 10, "high": 20},
          "inputs": {"data": [[1, 2, 3], [4, 5, 6]], "x": [0, 1], "y": [10, 20, 30]},
          "expected": {"x": [0, 1], "y": [3, 9]}}
WINDOW = {"low": -1.0, "high": 1.0}


def algorithm(source):
    return {"schema": 1, "kind": "algorithm", "name": "窗口积分", "description": "",
            "parameters": [{"name": "low", "type": "number", "unit": "", "default": 10},
                           {"name": "high", "type": "number", "unit": "", "default": 20}],
            "inputs": ["source", "page"],
            "outputs": [{"name": "curve", "kind": "curve_1d", "unit": "a.u.", "label": "窗口积分"}],
            "samples": [dict(SAMPLE)], "source": source}


def bound_flow(version, digest, filename, **extra):
    return {"schema": 1, "kind": "flow", "name": "积分并导出", "description": "", "parameters": [],
            "inputs": ["source", "page", "directory"], "writes": ["page", "directory"], "outputs": [],
            "steps": [
                {"id": "sub", "action": f"library:bgsub@{version}", "digest": digest,
                 "args": {"source_id": "$source", "page_id": "$page", **WINDOW, **extra}},
                {"id": "result", "action": "describe_page",
                 "args": {"source_id": "$source", "page_id": "$sub.result_page_id"}},
                {"id": "csv", "action": "export_1d",
                 "args": {"source_id": "$source", "page_id": "$sub.result_page_id",
                          "revision": "$result.revision", "kind": "data", "fmt": "csv",
                          "filename": filename, "request_id": "$run.csv"}},
            ]}


@unittest.skipUnless(sandbox.available(), "the restricted process launcher needs Windows")
class RestrictedAlgorithm(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls._tmp = tempfile.TemporaryDirectory(prefix="bandscope-worker-test-")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.root = Path(cls._tmp.name)
        cls.runner = IsolatedRunner(root=cls.root / "worker", timeout=20.0)
        cls.addClassCleanup(cls.runner.close)
        try:
            cls.runner.run({"entry": "run", "source": "def run(inputs, params):\n    return {\"x\": [0.0], \"y\": [0.0]}\n",
                           "outputs": [{"name": "curve", "kind": "curve_1d", "unit": "a.u."}]}, {}, {})
        except (OSError, Rejected) as error:  # no AppContainer on this machine: say so, do not fail
            raise unittest.SkipTest(f"restricted process unavailable: {error}") from error

    def setUp(self):
        self.window = w = control_window()
        self.addCleanup(w.close)
        self.assertTrue(w.load_data(str(write_source(self.root / "source_A.npz", "A"))))
        w.core.source_identity.future.result(timeout=15)
        self.source_id = w.source_manager.active_id
        self.home = w.left_workspace.current_spec().page_id
        # One library and one output directory per case: no case sees another's revisions.
        self.case = self.root / self.id()
        w._personal_library = self.library = PersonalLibrary(self.case / "personal")
        self.out = self.case / "out"
        self.out.mkdir(parents=True)
        self.addCleanup(agent_flows.close_isolated_runner)
        patcher = patch.object(agent_flows, "isolated_runner", return_value=self.runner)
        patcher.start()
        self.addCleanup(patcher.stop)

    def session(self, directory=None, *, confirm=None):
        return AgentSession(self.window, [self.source_id], directory or self.out, mode="always",
                            memory=TaskMemory(), extra_scopes=("draft", "synthetic"), confirm=confirm)

    def slice_page(self):
        made = self.session().call("create_result", {"source_id": self.source_id, "page_id": self.home,
                                                  "action": "slice_xy", "request_id": "slice"})
        self.assertTrue(made["ok"], made)
        return made["page_id"]

    def inputs(self, page_id):
        target = resolve_target(self.window, EdcAnalysisRequest(self.source_id, page_id))
        return page_inputs(self.window, target)

    def pages(self):
        return len(self.window.source_manager.get(self.source_id).page_ids)

    def save(self, session, source, request_id):
        saved = session.call("save_draft", {"plugin_id": "bgsub", "kind": "algorithm",
                                            "name": "窗口积分", "declaration": algorithm(source),
                                            "request_id": request_id})
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(saved["problems"], [])
        checked = session.call("validate_draft", {"plugin_id": "bgsub", "version": saved["version"],
                                                    "request_id": request_id + "-check"})
        self.assertTrue(checked["ok"], checked)
        return saved

    def test_a_two_dimensional_page_becomes_declared_inputs(self):
        page_id = self.slice_page()
        inputs, meta = self.inputs(page_id)
        self.assertEqual(inputs["data"].shape, (inputs["x"].size, inputs["y"].size))
        self.assertEqual((meta["x_key"], meta["y_key"], meta["x_label"]), ("X", "Y", "kx"))
        np.testing.assert_allclose(inputs["x"], np.linspace(-1.0, 1.0, 6))
        np.testing.assert_allclose(inputs["y"], np.linspace(-2.0, 2.0, 7))
        # The same page read while another page has the focus gives the same numbers.
        switched = self.session().call("manage_view", {"source_id": self.source_id, "page_id": self.home,
                                                   "action": "activate", "request_id": "home"})
        self.assertTrue(switched["ok"], switched)
        again, _ = self.inputs(page_id)
        np.testing.assert_allclose(again["data"], inputs["data"])
        # A three-dimensional page is not a declared input.
        with self.assertRaises(Rejected) as caught:
            self.inputs(self.home)
        self.assertEqual(caught.exception.code, "unsupported_page_kind")

    def test_the_restricted_process_reproduces_the_host_computation(self):
        inputs, meta = self.inputs(self.slice_page())
        (result,) = self.runner.run(algorithm(INTEGRATE), WINDOW, inputs, axes=meta)
        window = (inputs["y"] >= WINDOW["low"]) & (inputs["y"] <= WINDOW["high"])
        np.testing.assert_allclose(result["arrays"]["x"], inputs["x"])
        np.testing.assert_allclose(result["arrays"]["y"], np.nansum(inputs["data"][:, window], axis=1))
        self.assertEqual((result["kind"], result["name"], result["label"]), ("curve_1d", "curve", "窗口积分"))
        self.assertEqual(result["x_label"], "kx")
        self.assertEqual((result["summary"]["y"]["unit"], result["summary"]["x"]["unit"]), ("a.u.", None))
        self.assertEqual(result["summary"]["x"]["coordinate"]["order"], "increasing")
        self.assertEqual(list(self.root.glob("worker/session-*/work-*")), [])

    def test_every_failure_is_reported_and_nothing_reaches_the_host(self):
        inputs, meta = self.inputs(self.slice_page())
        declaration = algorithm(INTEGRATE)
        cases = {
            "def run(inputs, params):\n    raise ValueError('boom')\n":
                ("algorithm_failed", {"exception": "ValueError"}),
            "def other(inputs, params):\n    return {}\n":
                ("algorithm_contract", {"reason": "missing_entry"}),
            "import numpy as np\n\n\ndef run(inputs, params):\n    return {'x': np.array([0.0, 1.0])}\n":
                ("algorithm_contract", {"reason": "missing_field"}),
            "import numpy as np\n\n\ndef run(inputs, params):\n    return {'x': np.array([0.0, 2.0, 1.0]), 'y': np.array([1.0, 2.0, 3.0])}\n":
                ("worker_output_nonmonotonic", {"field": "x"}),
            "import numpy as np\n\n\ndef run(inputs, params):\n    return {'x': np.array([0.0, 1.0]), 'y': np.array([1.0, np.inf])}\n":
                ("worker_output_nonfinite", {"field": "y"}),
            "import numpy as np\n\n\ndef run(inputs, params):\n    return {'x': np.array([0.0, 1.0]), 'y': np.zeros((2, 2))}\n":
                ("worker_output_bad_shape", {"field": "y"}),
        }
        for source, (code, details) in cases.items():
            with self.subTest(code=code, source=source[:40]):
                with self.assertRaises(Rejected) as caught:
                    self.runner.run({**declaration, "source": source}, WINDOW, inputs, axes=meta)
                self.assertEqual(caught.exception.code, code)
                for key, value in details.items():
                    self.assertEqual(caught.exception.details[key], value)
        with self.assertRaises(Rejected) as caught:
            self.runner.run({**declaration, "source": "import time\n\n\ndef run(inputs, params):\n    time.sleep(30)\n"},
                             WINDOW, inputs, timeout=2.0)
        self.assertEqual(caught.exception.code, "algorithm_timeout")
        with self.assertRaises(Rejected) as caught:
            self.runner.run(declaration, WINDOW, {"data": np.zeros((4097, 1024))})
        self.assertEqual(caught.exception.code, "input_too_large")
        self.assertEqual(list(self.root.glob("worker/session-*/work-*")), [])

    def test_missing_values_survive_and_closing_releases_the_staged_runtime(self):
        source = ("import numpy as np\n\n\ndef run(inputs, params):\n"
                  "    return {'x': np.array([0.0, 1.0]), 'y': np.array([1.0, np.nan])}\n")
        (result,) = self.runner.run(algorithm(source), WINDOW, {})
        self.assertTrue(np.isnan(result["arrays"]["y"][1]))
        self.assertEqual(result["summary"]["y"]["finite"], 1)
        runner = IsolatedRunner(root=self.case / "worker-2", timeout=20.0)
        runner.run(algorithm(INTEGRATE), WINDOW, {"data": np.ones((2, 3)), "x": np.array([0.0, 1.0]),
                                                   "y": np.array([10.0, 20.0, 30.0])})
        self.assertTrue(any((self.case / "worker-2").iterdir()))
        runner.close()
        runner.close()  # a second close is a no-op
        self.assertEqual(list((self.case / "worker-2").iterdir()), [])

    def test_only_a_passed_test_publishes_an_algorithm_revision(self):
        session = self.session()
        first = self.save(session, INTEGRATE, "a1")
        # A static check alone publishes nothing: there is no default version yet.
        self.assertIsNone(self.library.default("bgsub"))
        self.assertEqual(self.library.revision("bgsub", first["version"]).state, "usable")
        passed = session.call("test_algorithm", {"action_id": f"library:bgsub@{first['version']}",
                                              "request_id": "a1-test"})
        self.assertTrue(passed["ok"], passed)
        self.assertEqual(passed["default_version"], first["version"])
        self.assertTrue(passed["samples"][0]["differences"]["y"]["matches"])
        # A revision that computes the wrong thing fails, and the last usable one stays default.
        wrong = self.save(session, WRONG, "a2")
        failed = session.call("test_algorithm", {"action_id": f"library:bgsub@{wrong['version']}",
                                              "request_id": "a2-test"})
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["error_code"], "test_failed")
        # The wrong axis sums the two rows instead of the two columns: [5, 7] against [3, 9].
        self.assertEqual(failed["samples"][0]["differences"]["y"],
                         {"matches": False, "max_abs_difference": 2.0})
        self.assertEqual(self.library.default("bgsub").version, first["version"])
        self.assertFalse(self.library.revision("bgsub", wrong["version"]).record["test"]["passed"])
        # The fix is a new revision; it passes and becomes the default without erasing the others.
        fixed = self.save(session, FIXED, "a3")
        again = session.call("test_algorithm", {"action_id": f"library:bgsub@{fixed['version']}",
                                             "request_id": "a3-test"})
        self.assertTrue(again["ok"], again)
        self.assertEqual(self.library.default("bgsub").version, fixed["version"])
        self.assertEqual([item.version for item in self.library.entry("bgsub").revisions],
                         [first["version"], wrong["version"], fixed["version"]])
        # Without the synthetic authorization the test does not run at all.
        plain = AgentSession(self.window, [self.source_id], self.out, mode="always", memory=TaskMemory())
        refused = plain.call("test_algorithm", {"action_id": f"library:bgsub@{fixed['version']}",
                                              "request_id": "a4-test"})
        self.assertEqual(refused["error_code"], "not_authorized")

    def test_samples_cover_descending_axes_and_empty_windows(self):
        session = self.session()
        declaration = algorithm(INTEGRATE)
        declaration["samples"] = [
            dict(SAMPLE),
            {"name": "降序非均匀", "params": {"low": 5, "high": 20},
             "inputs": {"data": [[1, 2, 3], [4, 5, 6]], "x": [1.0, 0.5], "y": [30, 20, 5]},
             "expected": {"x": [1.0, 0.5], "y": [5, 11]}},
            {"name": "空窗口", "params": {"low": 40, "high": 50},
             "inputs": {"data": [[1, 2, 3], [4, 5, 6]], "x": [0, 1], "y": [10, 20, 30]},
             "expected": {"x": [0, 1], "y": [0, 0]}},
        ]
        saved = session.call("save_draft", {"plugin_id": "bgsub", "kind": "algorithm", "name": "窗口积分",
                                           "declaration": declaration, "request_id": "s1"})
        self.assertEqual(saved["problems"], [])
        session.call("validate_draft", {"plugin_id": "bgsub", "version": saved["version"],
                                       "request_id": "s1-check"})
        tested = session.call("test_algorithm", {"action_id": f"library:bgsub@{saved['version']}",
                                                "request_id": "s1-test"})
        self.assertTrue(tested["ok"], tested)
        self.assertEqual([item["sample"] for item in tested["samples"]], ["2x3", "降序非均匀", "空窗口"])
        self.assertTrue(all(item["ok"] for item in tested["samples"]))
        self.assertEqual(self.library.default("bgsub").version, saved["version"])

    def test_missing_values_in_the_input_reach_the_algorithm_unchanged(self):
        # A declared sample is JSON and cannot hold a missing value; a page can. The runner
        # passes what it was given, and accepts NaN back where the declaration allows it.
        inputs = {"data": np.array([[1.0, np.nan, 3.0], [4.0, np.nan, np.nan]]),
                  "x": np.array([0.0, 1.0]), "y": np.array([10.0, 20.0, 30.0])}
        (ignored,) = self.runner.run(algorithm(INTEGRATE), SAMPLE["params"], inputs)
        np.testing.assert_allclose(ignored["arrays"]["y"], [1.0, 4.0])
        self.assertEqual(ignored["summary"]["y"]["finite"], 2)
        (kept,) = self.runner.run(algorithm(INTEGRATE.replace("np.nansum", "np.sum")),
                                  SAMPLE["params"], inputs)
        np.testing.assert_allclose(kept["arrays"]["y"], [np.nan, np.nan])
        self.assertEqual((kept["summary"]["y"]["finite"], kept["summary"]["y"]["total"]), (0, 2))

    def test_a_parameter_bound_to_an_axis_must_carry_that_axis_unit(self):
        session = self.session()
        declaration = algorithm(INTEGRATE)
        declaration["parameters"] = [
            {"name": "low", "type": "quantity", "unit": "eV", "axis": "y", "default": 10},
            {"name": "high", "type": "quantity", "unit": "eV", "axis": "y", "default": 20}]
        saved = session.call("save_draft", {"plugin_id": "bgsub", "kind": "algorithm", "name": "窗口积分",
                                           "declaration": declaration, "request_id": "u1"})
        self.assertEqual(saved["problems"], [])
        session.call("validate_draft", {"plugin_id": "bgsub", "version": saved["version"],
                                       "request_id": "u1-check"})
        # The synthetic sample has no page, so the unit is only checked against a real one.
        tested = session.call("test_algorithm", {"action_id": f"library:bgsub@{saved['version']}",
                                                "request_id": "u1-test"})
        self.assertTrue(tested["ok"], tested)
        revision = self.library.default("bgsub")
        self.library.mark_usable("flow-u", self.library.save_draft(
            "flow-u", "flow", bound_flow(revision.version, revision.digest, "u.csv")).version, {})
        target = {"source_id": self.source_id, "page_id": self.slice_page()}
        asked = []
        with patch("bandscope.app.agent_worker.page_inputs", side_effect=AssertionError("page read")) as guard:
            result = self.session(confirm=lambda name, detail: asked.append(name) or True).call(
                "run_plugin_action", dict(target, action_id="library:flow-u", request_id="run-u"))
        guard.assert_not_called()
        self.assertEqual(asked, [])
        self.assertEqual((result["failed_step"], result["steps"][0]["error_code"]), ("sub", "unit_mismatch"))
        self.assertEqual(list(self.out.iterdir()), [])

    def test_the_synthetic_test_budget_ends_retries_until_a_new_grant(self):
        session = self.session()
        saved = self.save(session, INTEGRATE, "a1")
        session.synthetic_tests = agent_flows.TEST_BUDGET
        exhausted = session.call("test_algorithm", {"action_id": f"library:bgsub@{saved['version']}",
                                                   "request_id": "b1"})
        self.assertEqual((exhausted["error_code"], exhausted["limit"]),
                         ("budget_exhausted", agent_flows.TEST_BUDGET))
        self.assertIsNone(self.library.default("bgsub"))
        # Granting the task again starts a new budget; the revision is still the same one.
        session.update([self.source_id], self.out, "always")
        again = session.call("test_algorithm", {"action_id": f"library:bgsub@{saved['version']}",
                                               "request_id": "b2"})
        self.assertTrue(again["ok"], again)
        self.assertEqual(session.synthetic_tests, 1)

    def test_one_run_can_answer_with_a_curve_group_and_a_map(self):
        source = (
            "import numpy as np\n\n\ndef run(inputs, params):\n"
            "    data, x, y = inputs[\"data\"], inputs[\"x\"], inputs[\"y\"]\n"
            "    total = np.nansum(data, axis=1)\n"
            "    fit = 0.5 * total\n"
            "    return {\"curves\": {\"x\": x, \"y\": np.vstack([total, fit, total - fit])},\n"
            "            \"map\": {\"x\": x, \"y\": y, \"z\": data}}\n")
        declaration = {"schema": 1, "kind": "algorithm", "name": "分解", "description": "",
                       "parameters": [], "inputs": ["source", "page"],
                       "outputs": [{"name": "curves", "kind": "curves_1d", "unit": "a.u.",
                                    "label": "强度", "labels": ["原曲线", "拟合", "残差"]},
                                   {"name": "map", "kind": "map_2d", "unit": "a.u.", "label": "扣背景"}],
                       "samples": [{"name": "2x3", "params": {},
                                    "inputs": {"data": [[1, 2, 3], [4, 5, 6]], "x": [0, 1], "y": [10, 20, 30]},
                                    "expected": {"curves": {"x": [0, 1], "y": [[6, 15], [3, 7.5], [3, 7.5]]},
                                                 "map": {"x": [0, 1], "y": [10, 20, 30],
                                                         "z": [[1, 2, 3], [4, 5, 6]]}}}],
                       "source": source}
        session = self.session()
        saved = session.call("save_draft", {"plugin_id": "split", "kind": "algorithm", "name": "分解",
                                           "declaration": declaration, "request_id": "m1"})
        self.assertEqual(saved["problems"], [])
        session.call("validate_draft", {"plugin_id": "split", "version": saved["version"],
                                       "request_id": "m1-check"})
        tested = session.call("test_algorithm", {"action_id": f"library:split@{saved['version']}",
                                                "request_id": "m1-test"})
        self.assertTrue(tested["ok"], tested)
        self.assertEqual(sorted(tested["samples"][0]["differences"]),
                         ["curves.x", "curves.y", "map.x", "map.y", "map.z"])
        inputs, meta = self.inputs(self.slice_page())
        curves, mapping = self.runner.run(declaration, {}, inputs, axes=meta)
        self.assertEqual(curves["labels"], ["原曲线", "拟合", "残差"])
        total = np.nansum(inputs["data"], axis=1)
        np.testing.assert_allclose(curves["arrays"]["y"], np.vstack([total, 0.5 * total, 0.5 * total]))
        np.testing.assert_allclose(curves["arrays"]["x"], inputs["x"])
        np.testing.assert_allclose(mapping["arrays"]["z"], inputs["data"])
        np.testing.assert_allclose(mapping["arrays"]["y"], inputs["y"])
        self.assertEqual((mapping["x_label"], mapping["y_label"]), ("kx", "ky"))
        self.assertEqual(mapping["summary"]["z"]["shape"], [inputs["x"].size, inputs["y"].size])

    def test_a_group_or_a_map_whose_lengths_disagree_is_refused(self):
        declaration = {"schema": 1, "kind": "algorithm", "name": "分解", "description": "",
                       "parameters": [], "inputs": ["source", "page"],
                       "outputs": [{"name": "curves", "kind": "curves_1d", "unit": "a.u.",
                                    "labels": ["a", "b"]},
                                   {"name": "map", "kind": "map_2d", "unit": "a.u."}],
                       "source": "x = 1"}
        inputs = {"data": np.ones((2, 3)), "x": np.array([0.0, 1.0]), "y": np.array([10.0, 20.0, 30.0])}
        good_map = "[[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]]"

        def source(curves, mapping):
            return ("import numpy as np\n\n\ndef run(inputs, params):\n"
                    "    x, y = inputs[\"x\"], inputs[\"y\"]\n"
                    f"    return {{\"curves\": {{\"x\": x, \"y\": np.array({curves})}},\n"
                    f"            \"map\": {{\"x\": x, \"y\": y, \"z\": np.array({mapping})}}}}\n")

        cases = (
            (source("[[1.0, 2.0]] * 3", good_map), {"output": "curves", "curves": 3, "labels": 2}),
            (source(good_map, good_map), {"output": "curves", "expected": [2]}),
            (source("[[1.0, 2.0], [3.0, 4.0]]", "[[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]]"),
             {"output": "map", "expected": [2, 3]}),
        )
        for text, details in cases:
            with self.subTest(output=details["output"]):
                with self.assertRaises(Rejected) as caught:
                    self.runner.run({**declaration, "source": text}, {}, inputs)
                self.assertEqual(caught.exception.code, "invalid_shape")
                for key, value in details.items():
                    self.assertEqual(caught.exception.details[key], value)

    def test_an_output_bound_to_an_axis_must_carry_that_axis_unit(self):
        target = resolve_target(self.window, EdcAnalysisRequest(self.source_id, self.slice_page()))
        declaration = algorithm(INTEGRATE)
        declaration["outputs"][0]["axis_unit"] = "eV"  # the page's x axis has no unit
        with self.assertRaises(Rejected) as caught:
            self.runner(declaration, {"version": 1}, WINDOW, target, self.window)
        self.assertEqual(caught.exception.code, "unit_mismatch")
        self.assertEqual((caught.exception.details["output"], caught.exception.details["axis"]), ("curve", "x"))

    def test_a_flow_runs_the_tested_algorithm_only_after_confirmation(self):
        session = self.session()
        saved = self.save(session, INTEGRATE, "a1")
        session.call("test_algorithm", {"action_id": f"library:bgsub@{saved['version']}",
                                        "request_id": "a1-test"})
        revision = self.library.default("bgsub")
        self.library.mark_usable("flow-a", self.library.save_draft(
            "flow-a", "flow", bound_flow(revision.version, revision.digest, "curve.csv")).version, {})
        page_id = self.slice_page()
        inputs, _ = self.inputs(page_id)
        window = (inputs["y"] >= WINDOW["low"]) & (inputs["y"] <= WINDOW["high"])
        expected = np.nansum(inputs["data"][:, window], axis=1)
        target = {"source_id": self.source_id, "page_id": page_id}
        confirmed = []

        def confirm(name, detail):
            confirmed.append((name, detail))
            return True

        result = self.session(confirm=confirm).call(
            "run_plugin_action", dict(target, action_id="library:flow-a", request_id="run-1"))
        self.assertTrue(result["ok"], result)
        self.assertEqual([name for name, _ in confirmed], ["run_algorithm"])
        detail = confirmed[0][1]
        self.assertEqual((detail["digest"], detail["page_id"], detail["params"]),
                         (revision.digest, page_id, WINDOW))
        self.assertTrue(detail["test"]["passed"])
        self.assertEqual(detail["page_kind"], "axis_integral")
        self.assertEqual(detail["axes"], {"x": "kx（无单位）", "y": "ky（无单位）"})
        self.assertEqual(detail["source"], INTEGRATE)
        self.assertEqual(self.window.source_manager.owner_of(result["result_page_ids"][0]), self.source_id)
        np.testing.assert_allclose(read_csv(self.out / "curve.csv")[1][:, 0], expected)

        # Declined: nothing is read, no page is created and no file is written.
        before = self.pages()
        declined_dir = self.case / "declined"
        declined_dir.mkdir()
        with patch("bandscope.app.agent_worker.page_inputs", side_effect=AssertionError("page read")) as guard:
            refused = self.session(directory=declined_dir, confirm=lambda name, detail: False).call(
                "run_plugin_action", dict(target, action_id="library:flow-a", request_id="run-2"))
        guard.assert_not_called()
        self.assertFalse(refused["ok"])
        self.assertEqual((refused["failed_step"], refused["steps"][0]["error_code"]), ("sub", "declined"))
        self.assertEqual(self.pages(), before)
        self.assertEqual(list(declined_dir.iterdir()), [])

    def test_a_flow_exports_a_curve_group_and_a_map_from_one_run(self):
        source = (
            "import numpy as np\n\n\ndef run(inputs, params):\n"
            "    data, x, y = inputs[\"data\"], inputs[\"x\"], inputs[\"y\"]\n"
            "    total = np.nansum(data, axis=1)\n"
            "    fit = 0.5 * total\n"
            "    return {\"curves\": {\"x\": x, \"y\": np.vstack([total, fit, total - fit])},\n"
            "            \"map\": {\"x\": x, \"y\": y, \"z\": data}}\n")
        declaration = {"schema": 1, "kind": "algorithm", "name": "分解", "description": "",
                       "parameters": [], "inputs": ["source", "page"],
                       "outputs": [{"name": "curves", "kind": "curves_1d", "unit": "a.u.",
                                    "label": "强度", "labels": ["原曲线", "拟合", "残差"]},
                                   {"name": "map", "kind": "map_2d", "unit": "a.u.", "label": "扣背景"}],
                       "samples": [{"name": "2x3", "params": {},
                                    "inputs": {"data": [[1, 2, 3], [4, 5, 6]], "x": [0, 1], "y": [10, 20, 30]},
                                    "expected": {"curves": {"x": [0, 1], "y": [[6, 15], [3, 7.5], [3, 7.5]]},
                                                 "map": {"x": [0, 1], "y": [10, 20, 30],
                                                         "z": [[1, 2, 3], [4, 5, 6]]}}}],
                       "source": source}
        session = self.session()
        saved = session.call("save_draft", {"plugin_id": "split", "kind": "algorithm", "name": "分解",
                                           "declaration": declaration, "request_id": "e1"})
        self.assertEqual(saved["problems"], [])
        session.call("validate_draft", {"plugin_id": "split", "version": saved["version"],
                                       "request_id": "e1-check"})
        tested = session.call("test_algorithm", {"action_id": f"library:split@{saved['version']}",
                                                "request_id": "e1-test"})
        self.assertTrue(tested["ok"], tested)
        revision = self.library.default("split")
        flow = {"schema": 1, "kind": "flow", "name": "分解并导出", "description": "", "parameters": [],
                "inputs": ["source", "page", "directory"], "writes": ["page", "directory"], "outputs": [],
                "steps": [
                    {"id": "sub", "action": f"library:split@{revision.version}", "digest": revision.digest,
                     "args": {"source_id": "$source", "page_id": "$page"}},
                    {"id": "curves", "action": "describe_page",
                     "args": {"source_id": "$source", "page_id": "$sub.pages.curves"}},
                    {"id": "grid", "action": "describe_page",
                     "args": {"source_id": "$source", "page_id": "$sub.pages.map"}},
                    {"id": "csv", "action": "export_1d",
                     "args": {"source_id": "$source", "page_id": "$sub.pages.curves",
                              "revision": "$curves.revision", "kind": "data", "fmt": "csv",
                              "filename": "curves.csv", "request_id": "$run.csv"}},
                    {"id": "map", "action": "export_map",
                     "args": {"source_id": "$source", "page_id": "$sub.pages.map",
                              "revision": "$grid.revision", "kind": "data", "fmt": "csv",
                              "filename": "map.csv", "request_id": "$run.map"}},
                ]}
        self.library.mark_usable("flow-split", self.library.save_draft("flow-split", "flow", flow).version, {})
        page_id = self.slice_page()
        inputs, _ = self.inputs(page_id)
        total = np.nansum(inputs["data"], axis=1)
        result = self.session(confirm=lambda name, detail: True).call(
            "run_plugin_action", {"source_id": self.source_id, "page_id": page_id,
                                  "action_id": "library:flow-split", "request_id": "run-split"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["result_page_ids"]), 2)
        for page in result["result_page_ids"]:
            self.assertEqual(self.window.source_manager.owner_of(page), self.source_id)
        # The curve group's file has the shared axis and one column per curve.
        # The header carries the curve labels as UTF-8 text.
        table = np.loadtxt(self.out / "curves.csv", delimiter=",", skiprows=1, encoding="utf-8")
        energy, columns = table[:, 0], table[:, 1:]
        np.testing.assert_allclose(energy, inputs["x"])
        np.testing.assert_allclose(columns, np.column_stack([total, 0.5 * total, 0.5 * total]), rtol=1e-6)
        # The map's file is a grid: y along the first row, x down the first column.
        rows = [line.split(",") for line in (self.out / "map.csv").read_text(encoding="utf-8").splitlines()]
        np.testing.assert_allclose([float(cell) for cell in rows[0][1:]], inputs["y"])
        np.testing.assert_allclose([float(row[0]) for row in rows[1:]], inputs["x"])
        np.testing.assert_allclose([[float(cell) for cell in row[1:]] for row in rows[1:]],
                                   inputs["data"], rtol=1e-6)

    def test_untested_revisions_and_invalid_parameters_are_blocked_before_any_read(self):
        session = self.session()
        first = self.save(session, INTEGRATE, "a1")
        session.call("test_algorithm", {"action_id": f"library:bgsub@{first['version']}",
                                        "request_id": "a1-test"})
        untested = self.save(session, FIXED, "a2")
        current = self.library.default("bgsub")
        for plugin_id, version, digest, filename, extra in (
                ("flow-b", untested["version"], untested["digest"], "b.csv", {}),
                ("flow-c", current.version, current.digest, "c.csv", {"low": "wide"})):
            self.library.mark_usable(plugin_id, self.library.save_draft(
                plugin_id, "flow", bound_flow(version, digest, filename, **extra)).version, {})
        target = {"source_id": self.source_id, "page_id": self.slice_page()}
        before = self.pages()
        with patch("bandscope.app.agent_worker.page_inputs", side_effect=AssertionError("page read")) as guard:
            blocked = session.call("run_plugin_action", dict(target, action_id="library:flow-b",
                                                             request_id="run-b"))
            invalid = session.call("run_plugin_action", dict(target, action_id="library:flow-c",
                                                             request_id="run-c"))
        guard.assert_not_called()
        self.assertEqual(blocked["error_code"], "dependency_unavailable")
        self.assertEqual(blocked["problems"], [{"step": "sub", "action": f"library:bgsub@{untested['version']}",
                                                "reason": "untested"}])
        self.assertEqual((invalid["failed_step"], invalid["steps"][0]["error_code"]),
                         ("sub", "invalid_parameters"))
        self.assertEqual(self.pages(), before)
        self.assertEqual(list(self.out.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
