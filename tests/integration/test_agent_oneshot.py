"""One-off numeric computation: restricted process, synthetic check, outputs, cleanup.

Host-side cases use the real window and a fake restricted runner with crafted child files,
so they need no AppContainer. Restricted cases start the real launcher with a temporary
verdict for this exact environment and skip when the launcher is unavailable. No case
reads experimental data, user settings, installed plugins or the user's verdict file.
"""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.agent import sandbox
from bandscope.app import agent_oneshot
from bandscope.app.agent_jobs import CancelToken, JobRunner
from tests.support import agent_oneshot as support
from tests.support.view_recipe import control_window

CODE_STUB = "import numpy as np\n\n\ndef compute(inputs, params):\n    return {}\n"


def json_safe(testcase, value, path="receipt"):
    testcase.assertNotIsInstance(value, np.ndarray, path)
    testcase.assertNotIsInstance(value, (np.generic, bytes, bytearray), path)
    if isinstance(value, dict):
        for key, item in value.items():
            testcase.assertIsInstance(key, str, path + " key")
            json_safe(testcase, item, path + "." + key)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            json_safe(testcase, item, path + f"[{index}]")
    else:
        testcase.assertIn(type(value), (str, int, float, bool, type(None)), path)


def wait_until(predicate, timeout=5.0, interval=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class OneshotCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bandscope-oneshot-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.window = w = control_window()
        self.addCleanup(w.close)
        self.out = self.root / "out"
        self.out.mkdir()
        self.source_path = self.root / "source4.npz"
        self.data4 = support.write_source(self.source_path, shape=(4, 5, 6, 3), seed=11)
        self.assertTrue(w.load_data(str(self.source_path)))
        w.core.source_identity.future.result(timeout=30)
        self.source_id = w.source_manager.active_id
        self.authorized = {self.source_id}
        self.home = w.left_workspace.current_spec().page_id

    # ------------------------------------------------------------- fixtures
    def load_source(self, path):
        self.assertTrue(self.window.load_data(str(path)))
        core = self.window.core
        if getattr(core, "source_identity", None) is not None:
            core.source_identity.future.result(timeout=30)
        return self.window.source_manager.active_id

    def make_curve_page(self, x, y, *, xlabel="Energy (eV)", x_axis_key="E",
                        source_coord_units=None):
        params = {
            "curve_kind": "plugin_curve",
            "plugin_analysis": {"plugin_id": "test", "plugin_version": 1, "title": "test"},
            "base_curve": {
                "curve_kind": "plugin_curve", "title": "曲线", "source_title": "来源",
                "label": "强度", "xlabel": xlabel, "x_axis_key": x_axis_key,
                "x_data": [float(value) for value in x],
                "y_data": [float(value) for value in y],
            },
        }
        if source_coord_units:
            params["source_coord_units"] = dict(source_coord_units)
        spec = self.window.add_plugin_result_page(
            title="曲线", source_page_id=self.home, source_title="来源",
            data_scope_id=self.window.FULL_SCOPE_ID, params=params)
        self.assertIsNotNone(spec)
        return spec

    def make_curves_page(self, x, rows, labels, *, xlabel="Energy (eV)"):
        params = {
            "plugin_analysis": {"plugin_id": "test", "plugin_version": 1, "title": "test"},
            "curves": {
                "xlabel": xlabel, "ylabel": "强度（counts）",
                "series": [{"label": label, "x_data": [float(value) for value in x],
                            "y_data": [float(value) for value in row]}
                           for label, row in zip(labels, rows)],
            },
        }
        spec = self.window.add_plugin_curves_page(
            title="曲线组", source_page_id=self.home, source_title="来源",
            data_scope_id=self.window.FULL_SCOPE_ID, params=params)
        self.assertIsNotNone(spec)
        return spec

    def make_map_page(self, x, y, data, *, x_unit="1/Å", y_unit="eV"):
        params = {
            "plugin_analysis": {"plugin_id": "test", "plugin_version": 1, "title": "test"},
            "map": {
                "x": [float(value) for value in x], "y": [float(value) for value in y],
                "data": [[float(cell) for cell in row] for row in data],
                "xlabel": "动量 k", "ylabel": "能量 E", "value_label": "强度",
                "value_unit": "counts", "x_unit": x_unit, "y_unit": y_unit,
            },
        }
        spec = self.window.add_plugin_map_page(
            title="二维图", source_page_id=self.home, source_title="来源",
            data_scope_id=self.window.FULL_SCOPE_ID, params=params)
        self.assertIsNotNone(spec)
        return spec

    def args_curve(self, page_id, *, unit="a.u.", name="scaled", **input_extra):
        item = {"name": "c", "kind": "curve", "page_id": page_id, **input_extra}
        return {
            "request_id": "req-curve", "code": CODE_STUB, "params": {},
            "inputs": [item],
            "outputs": [{"name": name, "kind": "curve", "unit": unit, "axes": ["E"]}],
        }

    def run_case(self, args, *, runner=None, sources=None, directory=None, cancelled=None):
        patchers = []
        if runner is not None:
            patcher = patch.object(agent_oneshot, "_make_runner", return_value=runner)
            patcher.start()
            patchers.append(patcher)
        try:
            return agent_oneshot.run(
                self.window, args,
                sources=self.authorized if sources is None else sources,
                directory=self.out if directory is None else directory,
                cancelled=cancelled)
        finally:
            for patcher in patchers:
                patcher.stop()

    def handler(self, compute):
        def handle(work, request, index):
            _, _, inputs = support.read_fake_inputs(work)
            result = compute(inputs, request, index)
            if isinstance(result, dict) and "__outcome__" in result:
                return result["__outcome__"]
            support.write_result_file(work, request, result)
            return None
        return handle

    def temp_leftovers(self):
        return set(Path(tempfile.gettempdir()).glob(agent_oneshot.WORK_PREFIX + "*"))


class HostSideTests(OneshotCase):
    """Host logic with a fake restricted runner; no AppContainer needed."""

    def setUp(self):
        super().setUp()
        patcher = patch.object(agent_oneshot, "isolation_status",
                               return_value={"ok": True, "reason": "verified"})
        patcher.start()
        self.addCleanup(patcher.stop)

    # ------------------------------------------------------------ input kinds
    def test_curve_curves_and_map_inputs_match_independent_computations(self):
        x = np.array([-0.8, -0.3, 0.1, 0.5, 0.9])
        y = np.array([1.0, 2.0, 4.0, 3.0, 2.5])
        curve_page = self.make_curve_page(x, y)
        expected = 2.0 * y + 1.0
        calls = []
        runner = support.FakeRunner(self.handler(
            lambda inputs, request, index: (calls.append(index),
                                            {"scaled": 2.0 * inputs["c"]["data"] + 1.0})[1]))
        receipt = self.run_case(self.args_curve(curve_page.page_id), runner=runner)
        self.assertTrue(receipt["ok"], receipt)
        self.assertTrue(receipt["executed"])
        self.assertEqual(calls, [0, 1])
        self.assertEqual(list(self.out.iterdir()), [])
        output = receipt["outputs"][0]
        self.assertEqual((output["name"], output["kind"], output["shape"]), ("scaled", "curve", [5]))
        self.assertAlmostEqual(output["summary"]["min"], float(expected.min()), places=12)
        self.assertAlmostEqual(output["summary"]["max"], float(expected.max()), places=12)
        self.assertAlmostEqual(output["summary"]["mean"], float(expected.mean()), places=12)
        self.assertEqual([entry["index"] for entry in output["summary"]["samples"]],
                         [[0], [2], [4]])
        self.assertEqual([entry["value"] for entry in output["summary"]["samples"]],
                         [float(expected[0]), float(expected[2]), float(expected[4])])
        self.assertEqual(receipt["inputs"]["c"]["shape"], [5])
        self.assertEqual(receipt["inputs"]["c"]["axes"][0]["role"], "E")
        self.assertEqual(receipt["inputs"]["c"]["axes"][0]["size"], 5)
        self.assertNotIn("data", output)
        json_safe(self, receipt)
        json.dumps(receipt, ensure_ascii=False)

        rows = np.vstack([y, 2.0 * y, -0.5 * y])
        curves_page = self.make_curves_page(x, rows, ["原曲线", "二倍", "负半"])
        expected_rows = rows * 0.5 + 1.0
        runner = support.FakeRunner(self.handler(
            lambda inputs, request, index: {"norm": inputs["cs"]["data"] * 0.5 + 1.0}))
        args = {
            "request_id": "req-curves", "code": CODE_STUB, "params": {},
            "inputs": [{"name": "cs", "kind": "curves", "page_id": curves_page.page_id}],
            "outputs": [{"name": "norm", "kind": "curves", "unit": "", "axes": ["E"]}],
        }
        receipt = self.run_case(args, runner=runner)
        self.assertTrue(receipt["ok"], receipt)
        output = receipt["outputs"][0]
        self.assertEqual(output["shape"], [3, 5])
        self.assertAlmostEqual(output["summary"]["min"], float(expected_rows.min()), places=12)
        self.assertAlmostEqual(output["summary"]["max"], float(expected_rows.max()), places=12)
        self.assertAlmostEqual(output["summary"]["mean"], float(expected_rows.mean()), places=12)
        self.assertEqual(receipt["inputs"]["cs"]["labels"], ["原曲线", "二倍", "负半"])
        json_safe(self, receipt)

        map_x = np.array([-0.6, -0.1, 0.4, 0.9])
        map_y = np.array([2.0, 1.0, 0.0])
        grid = np.arange(12, dtype=np.float64).reshape(4, 3) + 1.0
        map_page = self.make_map_page(map_x, map_y, grid)
        expected_grid = grid[1:3, :] - 0.25
        runner = support.FakeRunner(self.handler(
            lambda inputs, request, index: {"smooth": inputs["m"]["data"] - 0.25}))
        args = {
            "request_id": "req-map", "code": CODE_STUB, "params": {},
            "inputs": [{"name": "m", "kind": "map2d", "page_id": map_page.page_id,
                        "ranges": {"X": [1, 2]}}],
            "outputs": [{"name": "smooth", "kind": "map2d", "unit": "a.u.", "axes": ["X", "Y"]}],
        }
        receipt = self.run_case(args, runner=runner)
        self.assertTrue(receipt["ok"], receipt)
        output = receipt["outputs"][0]
        self.assertEqual(output["shape"], [2, 3])
        self.assertAlmostEqual(output["summary"]["min"], float(expected_grid.min()), places=12)
        self.assertAlmostEqual(output["summary"]["max"], float(expected_grid.max()), places=12)
        self.assertAlmostEqual(output["summary"]["mean"], float(expected_grid.mean()), places=12)
        self.assertEqual(receipt["inputs"]["m"]["shape"], [2, 3])
        self.assertEqual(receipt["inputs"]["m"]["axes"][0]["index_range"], [1, 2])
        self.assertEqual(receipt["inputs"]["m"]["ranges"], {"X": [1, 2]})
        json_safe(self, receipt)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_volume3d_output_is_saved_reopened_and_compared_pointwise(self):
        path = self.root / "source3.npz"
        data3 = support.write_source(path, shape=(3, 4, 5), seed=23)
        source3 = self.load_source(path)
        origin = self.window.source_manager.get(source3)
        origin_pages = tuple(origin.page_ids)
        origin_core = (origin.state or {}).get("core")
        origin_raw = np.array(origin_core.raw_data)
        expected = data3.astype(np.float64) * 2.0 - 1.0
        seen = {}
        runner = support.FakeRunner(self.handler(
            lambda inputs, request, index: (seen.setdefault("reference", inputs["v"].get("reference")),
                                            {"cube": inputs["v"]["data"] * 2.0 - 1.0})[1]))
        args = {
            "request_id": "req-vol3", "code": CODE_STUB, "params": {"gain": 2},
            "inputs": [{"name": "v", "kind": "volume3d", "source_id": source3}],
            "outputs": [{"name": "cube", "kind": "volume3d", "unit": "a.u.",
                         "axes": ["X", "Y", "E"], "filename": "cube3d.npz"}],
        }
        receipt = self.run_case(args, runner=runner, sources={source3})
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["inputs"]["v"]["shape"], [3, 4, 5])
        self.assertIsNone(seen["reference"])
        self.assertIsNone(receipt["inputs"]["v"]["frames"])
        saved = receipt["saved"]
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["filename"], "cube3d.npz")
        self.assertTrue(saved[0]["reopened"]["values_equal"])
        self.assertTrue(saved[0]["reopened"]["slice_equal"])
        file_path = self.out / "cube3d.npz"
        self.assertTrue(file_path.is_file())
        self.assertNotEqual(saved[0]["source_id"], source3)
        self.assertIn(saved[0]["source_id"], self.window.source_manager.session_ids())
        # The new source is the active one and carries the independent result.
        reopened = np.asarray(self.window.core.raw_data)[..., 0]
        np.testing.assert_allclose(reopened, expected.astype(np.float32), rtol=1e-5, atol=1e-5)
        np.testing.assert_array_equal(self.window.core.coords["X"], np.linspace(-1.0, 1.0, 3))
        np.testing.assert_array_equal(self.window.core.coords["Y"], np.linspace(-2.0, 2.0, 4))
        np.testing.assert_array_equal(self.window.core.coords["E"], np.linspace(1.0, -1.0, 5))
        # The origin source is untouched.
        self.assertEqual(tuple(origin.page_ids), origin_pages)
        self.assertIs((origin.state or {}).get("core"), origin_core)
        np.testing.assert_array_equal(origin_core.raw_data, origin_raw)
        self.assertNotIn(str(self.out), json.dumps(receipt, ensure_ascii=False))
        json_safe(self, receipt)

    def test_volume4d_frames_reference_and_saved_frames_are_preserved(self):
        time_values = np.linspace(-5.0, 3.0, 3)
        expected_selected = self.data4[1:3, :, :, :][..., [0, 2]].astype(np.float64)
        expected_reference = self.data4[1:3, :, :, :][..., [1, 2]].astype(np.float64)
        expected = expected_selected - expected_reference.mean(axis=-1, keepdims=True)
        seen = {}

        def compute(inputs, request, index):
            item = inputs["v"]
            seen["shape"] = list(item["data"].shape)
            seen["reference_shape"] = list(item["reference"]["data"].shape)
            seen["t_values"] = np.array(item["axes"][3]["values"])
            seen["ref_t_values"] = np.array(item["reference"]["axes"][-1]["values"])
            return {"fit": item["data"] - item["reference"]["data"].mean(axis=-1, keepdims=True)}

        runner = support.FakeRunner(self.handler(compute))
        args = {
            "request_id": "req-vol4", "code": CODE_STUB, "params": {},
            "inputs": [{"name": "v", "kind": "volume4d", "source_id": self.source_id,
                        "ranges": {"X": [1, 2]}, "frames": [0, 2], "reference": [1, 2]}],
            "outputs": [{"name": "fit", "kind": "volume4d", "unit": "a.u.",
                         "axes": ["X", "Y", "E", "T"], "filename": "frames4d.npz"}],
        }
        receipt = self.run_case(args, runner=runner)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(seen["shape"], [2, 5, 6, 2])
        self.assertEqual(seen["reference_shape"], [2, 5, 6, 2])
        np.testing.assert_array_equal(seen["t_values"], time_values[[0, 2]])
        np.testing.assert_array_equal(seen["ref_t_values"], time_values[[1, 2]])
        summary = receipt["inputs"]["v"]
        self.assertEqual(summary["shape"], [2, 5, 6, 2])
        self.assertEqual(summary["frames"], [0, 2])
        self.assertEqual(summary["reference"], [1, 2])
        self.assertEqual(summary["ranges"]["X"], [1, 2])
        saved = receipt["saved"][0]
        self.assertTrue(saved["reopened"]["scan_equal"])
        self.assertEqual(saved["reopened"]["roles"], ["X", "Y", "E", "T"])
        source = self.window.source_manager.get(saved["source_id"])
        core = self.window.core if self.window.source_manager.is_active(saved["source_id"]) \
            else (source.state or {}).get("core")
        actual = np.asarray(core.raw_data)
        np.testing.assert_allclose(actual, expected.astype(np.float32), rtol=1e-5, atol=1e-5)
        np.testing.assert_array_equal(core.coords["delay"], time_values[[0, 2]])
        json_safe(self, receipt)

    def test_result_id_page_alias_and_describe_page_revision_are_accepted(self):
        x = np.array([0.0, 1.0, 2.0, 3.0])
        y = np.array([1.0, 2.0, 3.0, 4.0])
        page = self.make_curve_page(x, y)
        from bandscope.app.agent_memory import TaskMemory
        from bandscope.app.agent_operations import AgentSession
        session = AgentSession(self.window, [self.source_id], self.out, mode="always",
                               memory=TaskMemory())
        described = session.call("describe_page", {"source_id": self.source_id,
                                                   "page_id": page.page_id})
        self.assertTrue(described["ok"], described)
        args = {
            "request_id": "req-alias", "code": CODE_STUB, "params": {},
            "inputs": [{"name": "c", "kind": "curve", "result_id": page.page_id,
                        "revision": described["revision"]}],
            "outputs": [{"name": "scaled", "kind": "curve", "unit": "a.u.", "axes": ["E"]}],
        }
        receipt = self.run_case(args, runner=support.FakeRunner(self.handler(
            lambda inputs, request, index: {"scaled": inputs["c"]["data"]})))
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["inputs"]["c"]["page_id"], page.page_id)
        self.assertEqual(receipt["inputs"]["c"]["result_id"], page.page_id)
        self.assertRegex(receipt["inputs"]["c"]["revision"], r"^[0-9a-f]{24}$")
        again = dict(args, inputs=[{"name": "c", "kind": "curve", "result_id": page.page_id,
                                    "revision": receipt["inputs"]["c"]["revision"]}])
        second = self.run_case(again, runner=support.FakeRunner(self.handler(
            lambda inputs, request, index: {"scaled": inputs["c"]["data"]})))
        self.assertTrue(second["ok"], second)

    # --------------------------------------------------- failure classification
    def test_unauthorized_stale_missing_and_unit_unknown_inputs(self):
        x = np.array([0.0, 1.0, 2.0, 3.0])
        y = np.array([1.0, 2.0, 3.0, 4.0])
        page = self.make_curve_page(x, y)

        # Unauthorized source, page of another source, missing page and result.
        runner = support.FakeRunner(self.handler(
            lambda inputs, request, index: {"scaled": inputs["c"]["data"]}))
        receipt = self.run_case(self.args_curve(page.page_id), runner=runner, sources=set())
        self.assertEqual((receipt["error_code"], receipt["executed"]), ("not_authorized", False))
        self.assertEqual(runner.calls, [])
        receipt = self.run_case({"request_id": "r", "code": CODE_STUB, "params": {},
                                 "inputs": [{"name": "v", "kind": "volume4d",
                                             "source_id": self.source_id}],
                                 "outputs": [{"name": "o", "kind": "curve", "unit": "",
                                              "axes": ["E"]}]}, runner=runner, sources=set())
        self.assertEqual((receipt["error_code"], receipt["executed"]), ("not_authorized", False))
        self.assertEqual(runner.calls, [])
        missing = self.args_curve("no-such-page")
        receipt = self.run_case(missing, runner=runner)
        self.assertEqual(receipt["error_code"], "input_unavailable")
        self.assertEqual(receipt["reason"], "page_not_found")
        receipt = self.run_case({
            "request_id": "r", "code": CODE_STUB, "params": {},
            "inputs": [{"name": "c", "kind": "curve", "result_id": "no-such-result"}],
            "outputs": [{"name": "o", "kind": "curve", "unit": "", "axes": ["E"]}]},
            runner=runner)
        self.assertEqual((receipt["error_code"], receipt["reason"]),
                         ("input_unavailable", "result_not_found"))
        receipt = self.run_case({
            "request_id": "r", "code": CODE_STUB, "params": {},
            "inputs": [{"name": "v", "kind": "volume4d", "source_id": "no-such-source"}],
            "outputs": [{"name": "o", "kind": "curve", "unit": "", "axes": ["E"]}]},
            runner=runner, sources={"no-such-source"})
        self.assertEqual((receipt["error_code"], receipt["reason"]),
                         ("input_unavailable", "source_not_found"))
        self.assertEqual(runner.calls, [])

        # Stale revision: first run obtains the current revision; changing the page stales it.
        runner = support.FakeRunner(self.handler(
            lambda inputs, request, index: {"scaled": inputs["c"]["data"]}))
        first = self.run_case(self.args_curve(page.page_id), runner=runner)
        self.assertTrue(first["ok"], first)
        revision = first["inputs"]["c"]["revision"]
        self.assertRegex(revision, r"^[0-9a-f]{24}$")
        page.params["base_curve"]["label"] = "changed label"
        stale = self.run_case(self.args_curve(page.page_id, revision=revision),
                              runner=support.FakeRunner(self.handler(
                                  lambda inputs, request, index: {"scaled": inputs["c"]["data"]})))
        self.assertEqual((stale["error_code"], stale["executed"]), ("stale_revision", False))
        self.assertEqual(stale["input"], "c")
        self.assertNotEqual(stale["current_revision"], revision)
        stale = self.run_case(self.args_curve(page.page_id, revision="0" * 24),
                              runner=support.FakeRunner(self.handler(
                                  lambda inputs, request, index: {"scaled": inputs["c"]["data"]})))
        self.assertEqual(stale["error_code"], "stale_revision")

        # Volume revision mismatch.
        runner = support.FakeRunner(self.handler(
            lambda inputs, request, index: {"o": inputs["v"]["data"][..., 0].mean(axis=(0, 1))}))
        volume_args = {
            "request_id": "r-vol", "code": CODE_STUB, "params": {},
            "inputs": [{"name": "v", "kind": "volume4d", "source_id": self.source_id,
                        "revision": "f" * 24}],
            "outputs": [{"name": "o", "kind": "curve", "unit": "", "axes": ["E"]}],
        }
        receipt = self.run_case(volume_args, runner=runner)
        self.assertEqual(receipt["error_code"], "stale_revision")
        self.assertEqual(runner.calls, [])

        # Unit unknown when a physical output unit is declared over a unit-less axis.
        map_x = np.array([-0.5, 0.5])
        map_y = np.array([1.0, 0.5, 0.0])
        grid = np.array([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]])
        unitless = self.make_map_page(map_x, map_y, grid, x_unit="", y_unit="eV")
        physical_args = {
            "request_id": "r-unit", "code": CODE_STUB, "params": {},
            "inputs": [{"name": "m", "kind": "map2d", "page_id": unitless.page_id}],
            "outputs": [{"name": "o", "kind": "curve", "unit": "eV", "axes": ["X"]}],
        }
        runner = support.FakeRunner(self.handler(
            lambda inputs, request, index: {"o": inputs["m"]["data"][:, 0]}))
        receipt = self.run_case(physical_args, runner=runner)
        self.assertEqual(receipt["error_code"], "unit_unknown")
        self.assertEqual(receipt["reason"], "axis_unit_missing")
        self.assertEqual(receipt["output"], "o")
        self.assertEqual(receipt["axis"], "X")
        self.assertEqual(receipt["input"], "m")
        self.assertFalse(receipt["executed"])
        self.assertEqual(runner.calls, [])
        allowed_args = dict(physical_args, outputs=[{"name": "o", "kind": "curve", "unit": "",
                                                     "axes": ["X"]}])
        receipt = self.run_case(allowed_args, runner=support.FakeRunner(self.handler(
            lambda inputs, request, index: {"o": inputs["m"]["data"][:, 0]})))
        self.assertTrue(receipt["ok"], receipt)
        volume_physical = {
            "request_id": "r-unit-vol", "code": CODE_STUB, "params": {},
            "inputs": [{"name": "v", "kind": "volume4d", "source_id": self.source_id}],
            "outputs": [{"name": "o", "kind": "curve", "unit": "eV", "axes": ["X"]}],
        }
        runner = support.FakeRunner(self.handler(
            lambda inputs, request, index: {"o": inputs["v"]["data"][..., 0].mean(axis=(1, 2))}))
        receipt = self.run_case(volume_physical, runner=runner)
        self.assertEqual((receipt["error_code"], receipt["axis"], receipt["input"]),
                         ("unit_unknown", "X", "v"))
        self.assertEqual(runner.calls, [])

        # Declaration gaps and invalid arguments.
        cases = [
            ({"outputs": [{"name": "o", "kind": "curve", "unit": ""}]},
             "contract_violation", "axes"),
            ({"outputs": [{"name": "o", "kind": "volume3d", "unit": "", "axes": ["X", "Y", "E"]}]},
             "contract_violation", "missing_filename"),
            ({"outputs": [{"name": "o", "kind": "map2d", "unit": "", "axes": ["X", "X"]}]},
             "contract_violation", "duplicate_axis"),
            ({"outputs": [{"name": "o", "kind": "volume3d", "unit": "", "axes": ["X", "Y", "T"],
                           "filename": "a.npz"}]},
             "contract_violation", "invalid_axes"),
        ]
        for override, code, reason in cases:
            with self.subTest(code=code, reason=reason):
                args = dict(self.args_curve(page.page_id), **override)
                receipt = self.run_case(args, runner=support.FakeRunner(self.handler(
                    lambda inputs, request, index: {})))
                self.assertEqual(receipt["error_code"], code)
                self.assertEqual(receipt.get("reason"), reason)
                self.assertFalse(receipt["executed"])

    def test_invalid_code_is_rejected_before_any_read_or_process(self):
        x = np.array([0.0, 1.0, 2.0])
        y = np.array([1.0, 2.0, 3.0])
        page = self.make_curve_page(x, y)
        invalid = {
            "syntax_error": "def compute(inputs, params):\n    return {\n",
            "missing_entry": "def other(inputs, params):\n    return {}\n",
            "bad_signature": "def compute(inputs):\n    return {}\n",
            "disallowed_import": "import os\n\ndef compute(inputs, params):\n    return {}\n",
            "forbidden_call": "def compute(inputs, params):\n    open('x', 'w')\n    return {}\n",
            "forbidden_attribute": (
                "def compute(inputs, params):\n"
                "    return {'scaled': [].__class__.__subclasses__()}\n"),
        }
        for reason, code in invalid.items():
            with self.subTest(reason=reason):
                runner = support.FakeRunner(self.handler(
                    lambda inputs, request, index: {"scaled": inputs["c"]["data"]}))
                with patch.object(agent_oneshot, "_load_inputs",
                                  side_effect=AssertionError("authorised read")):
                    receipt = self.run_case(dict(self.args_curve(page.page_id), code=code),
                                            runner=runner)
                self.assertEqual((receipt["error_code"], receipt["reason"]), ("invalid_code", reason))
                self.assertFalse(receipt["executed"])
                self.assertEqual(runner.calls, [])
        receipt = self.run_case(dict(self.args_curve(page.page_id), code=""), runner=None)
        self.assertEqual(receipt["error_code"], "invalid_code")
        self.assertFalse(receipt["executed"])

    def test_synthetic_contract_violation_blocks_authorized_read_every_time(self):
        path = self.root / "source3.npz"
        support.write_source(path, shape=(3, 4, 5), seed=31)
        source3 = self.load_source(path)
        args = {
            "request_id": "req-synth", "code": CODE_STUB, "params": {},
            "inputs": [{"name": "v", "kind": "volume3d", "source_id": source3}],
            "outputs": [{"name": "out", "kind": "volume3d", "unit": "a.u.",
                         "axes": ["X", "Y", "E"], "filename": "never.npz"}],
        }

        def wrong_shape(work, request, index):
            if index == 0:
                support.write_result_file(work, request, {"out": np.zeros((1, 1, 1))})
            return None

        runner = support.FakeRunner(wrong_shape)
        with patch.object(agent_oneshot, "_load_inputs",
                          side_effect=AssertionError("authorised read")):
            receipt = self.run_case(args, runner=runner, sources={source3})
        self.assertEqual((receipt["error_code"], receipt["reason"], receipt["phase"]),
                         ("contract_violation", "shape_mismatch", "synthetic"))
        self.assertEqual(receipt["output"], "out")
        self.assertFalse(receipt["executed"])
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertTrue(all(not path.exists() for path in runner.work_paths))

        def missing_output(work, request, index):
            if index == 0:
                support.write_child_json(work, "contract.json",
                                         {"reason": "missing_output", "output": "out"})
                return {"exit_code": 32}
            return None

        runner = support.FakeRunner(missing_output)
        with patch.object(agent_oneshot, "_load_inputs",
                          side_effect=AssertionError("authorised read")):
            receipt = self.run_case(args, runner=runner, sources={source3})
        self.assertEqual((receipt["error_code"], receipt["reason"], receipt["phase"]),
                         ("contract_violation", "missing_output", "synthetic"))
        self.assertEqual(len(runner.calls), 1)

        def nonfinite(work, request, index):
            if index == 0:
                support.write_result_file(work, request,
                                          {"out": np.full((3, 4, 5), np.nan)})
            return None

        runner = support.FakeRunner(nonfinite)
        with patch.object(agent_oneshot, "_load_inputs",
                          side_effect=AssertionError("authorised read")):
            receipt = self.run_case(args, runner=runner, sources={source3})
        self.assertEqual((receipt["error_code"], receipt["reason"], receipt["phase"]),
                         ("contract_violation", "nonfinite", "synthetic"))
        self.assertEqual(len(runner.calls), 1)

    def test_timeout_memory_exception_cancellation_and_no_leftovers(self):
        x = np.array([0.0, 1.0, 2.0])
        y = np.array([1.0, 2.0, 3.0])
        page = self.make_curve_page(x, y)
        args = self.args_curve(page.page_id)

        def valid(work, request, index):
            _, _, inputs = support.read_fake_inputs(work)
            support.write_result_file(work, request, {"scaled": inputs["c"]["data"]})
            return None

        # Timeout in synthetic and real phases.
        runner = support.FakeRunner(lambda work, request, index: {"timeout": True})
        receipt = self.run_case(args, runner=runner)
        self.assertEqual((receipt["error_code"], receipt["phase"], receipt["executed"]),
                         ("timeout", "synthetic", False))
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertTrue(all(not path.exists() for path in runner.work_paths))

        runner = support.FakeRunner(lambda work, request, index: (
            valid(work, request, index) if index == 0 else {"timeout": True}))
        receipt = self.run_case(args, runner=runner)
        self.assertEqual((receipt["error_code"], receipt["phase"], receipt["executed"]),
                         ("timeout", "real", True))

        # Memory errors in synthetic and real phases.
        def memory(work, request, index):
            support.write_child_json(work, "error.json",
                                     {"type": "MemoryError", "message": "Unable to allocate",
                                      "memory": True})
            return {"exit_code": 1}

        runner = support.FakeRunner(memory)
        receipt = self.run_case(args, runner=runner)
        self.assertEqual((receipt["error_code"], receipt["phase"], receipt["executed"]),
                         ("memory_exceeded", "synthetic", False))
        self.assertEqual(receipt["limit_bytes"], sandbox.PROCESS_MEMORY)

        runner = support.FakeRunner(lambda work, request, index: (
            valid(work, request, index) if index == 0 else memory(work, request, index)))
        receipt = self.run_case(args, runner=runner)
        self.assertEqual((receipt["error_code"], receipt["phase"], receipt["executed"]),
                         ("memory_exceeded", "real", True))

        # Runtime exception becomes invalid_code.
        def boom(work, request, index):
            support.write_child_json(work, "error.json",
                                     {"type": "ValueError", "message": "bad value",
                                      "memory": False})
            return {"exit_code": 1}

        runner = support.FakeRunner(boom)
        receipt = self.run_case(args, runner=runner)
        self.assertEqual((receipt["error_code"], receipt["reason"], receipt["exception"]),
                         ("invalid_code", "exception", "ValueError"))
        self.assertFalse(receipt["executed"])

        # Cancellation during synthetic, during real, and before start.
        for phase in ("synthetic", "real"):
            with self.subTest(phase=phase):
                event = threading.Event()
                holding = []

                def arm():
                    timer = threading.Timer(0.02, event.set)
                    timer.daemon = True
                    timer.start()
                    holding.append(timer)

                def handler(work, request, index, phase=phase):
                    if phase == "real" and index == 0:
                        return valid(work, request, index)
                    arm()
                    return {"cancel_wait": True}

                before = self.temp_leftovers()
                runner = support.FakeRunner(handler)
                receipt = self.run_case(args, runner=runner, cancelled=event.is_set)
                for timer in holding:
                    timer.cancel()
                self.assertEqual(receipt["error_code"], "cancelled")
                self.assertEqual(receipt["phase"], phase)
                self.assertEqual(receipt["executed"], phase == "real")
                self.assertEqual(receipt["saved"], [])
                self.assertEqual(self.temp_leftovers() - before, set())
                self.assertTrue(all(not path.exists() for path in runner.work_paths))
                self.assertEqual(list(self.out.iterdir()), [])

        runner = support.FakeRunner(lambda work, request, index: self.fail("must not run"))
        receipt = self.run_case(args, runner=runner, cancelled=lambda: True)
        self.assertEqual((receipt["error_code"], receipt["phase"]), ("cancelled", "planning"))
        self.assertEqual(runner.calls, [])

    def test_background_staged_run_matches_sync_and_reports_progress(self):
        x = np.array([0.0, 1.0, 2.0])
        y = np.array([1.0, 2.0, 3.0])
        page = self.make_curve_page(x, y)
        args = self.args_curve(page.page_id)

        def compute(inputs, request, index):
            return {"scaled": inputs["c"]["data"] * 2.0 + 1.0}

        sync_runner = support.FakeRunner(self.handler(compute))
        sync = self.run_case(args, runner=sync_runner)
        self.assertTrue(sync["ok"], sync)

        background_runner = support.FakeRunner(self.handler(compute))
        progress_events = []
        jobs = JobRunner()
        with patch.object(agent_oneshot, "_make_runner", return_value=background_runner):
            receipt, stage = agent_oneshot.prepare_run(
                self.window, args, sources=self.authorized, directory=self.out,
                progress=lambda fraction, message: progress_events.append((fraction, message)))
            self.assertIsNone(receipt)
            synthetic = jobs.submit(
                lambda token, progress: agent_oneshot.run_synthetic(
                    stage, cancel_token=token, progress=progress),
                kind="oneshot", session_id="s1", task_id="t1", batch_id="b1")
            delivered = []
            self.assertTrue(wait_until(lambda: delivered.extend(jobs.drain()) or bool(delivered)))
            self.assertEqual(delivered, [synthetic])
            self.assertIsNone(synthetic.result)
            self.assertIsNone(agent_oneshot.load_real_inputs(stage, self.window))
            real = jobs.submit(
                lambda token, progress: agent_oneshot.run_real(
                    stage, cancel_token=token, progress=progress),
                kind="oneshot", session_id="s1", task_id="t1", batch_id="b1")
            delivered_real = []
            self.assertTrue(wait_until(
                lambda: delivered_real.extend(jobs.drain()) or bool(delivered_real)))
            self.assertEqual(delivered_real, [real])
            self.assertIsNone(real.result)
            background = agent_oneshot.finish_run(
                stage, self.window,
                progress=lambda fraction, message: progress_events.append((fraction, message)))
        self.assertTrue(background["ok"], background)
        background.pop("elapsed_seconds")
        sync_copy = dict(sync)
        sync_copy.pop("elapsed_seconds")
        self.assertEqual(background, sync_copy)
        fractions = [item[0] for item in progress_events]
        self.assertEqual(fractions[0], 0.05)
        self.assertEqual(fractions[-1], 1.0)
        self.assertEqual(synthetic.progress, 0.4)
        self.assertEqual(real.progress, 0.9)
        self.assertEqual(len(background_runner.calls), 2)
        self.assertTrue(background_runner.closed)
        self.assertTrue(stage.closed)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_background_entry_cancel_stops_wait_promptly_in_both_phases(self):
        x = np.array([0.0, 1.0, 2.0])
        y = np.array([1.0, 2.0, 3.0])
        page = self.make_curve_page(x, y)
        args = self.args_curve(page.page_id)

        def valid(work, request, index):
            _, _, inputs = support.read_fake_inputs(work)
            support.write_result_file(work, request, {"scaled": inputs["c"]["data"]})
            return None

        for phase in ("synthetic", "real"):
            with self.subTest(phase=phase):
                started = threading.Event()
                token = CancelToken()

                def handler(work, request, index, phase=phase):
                    if phase == "real" and index == 0:
                        return valid(work, request, index)
                    started.set()
                    return {"cancel_wait": True}

                runner = support.FakeRunner(handler)
                result = {}
                with patch.object(agent_oneshot, "_make_runner", return_value=runner):
                    receipt, stage = agent_oneshot.prepare_run(
                        self.window, args, sources=self.authorized, directory=self.out)
                    self.assertIsNone(receipt)
                    if phase == "synthetic":
                        def work():
                            result["receipt"] = agent_oneshot.run_synthetic(
                                stage, cancel_token=token)
                    else:
                        self.assertIsNone(agent_oneshot.run_synthetic(
                            stage, cancel_token=token))
                        self.assertIsNone(agent_oneshot.load_real_inputs(
                            stage, self.window, cancel_token=token))

                        def work():
                            result["receipt"] = agent_oneshot.run_real(stage, cancel_token=token)
                    thread = threading.Thread(target=work, daemon=True)
                    begin = time.monotonic()
                    thread.start()
                    self.assertTrue(started.wait(3.0))
                    token.cancel()
                    thread.join(2.0)
                    elapsed = time.monotonic() - begin
                self.assertFalse(thread.is_alive())
                self.assertLess(elapsed, 2.0)
                outcome = result["receipt"]
                self.assertEqual((outcome["error_code"], outcome["phase"]),
                                 ("cancelled", phase))
                self.assertEqual(outcome["executed"], phase == "real")
                self.assertTrue(runner.stopped())
                self.assertTrue(runner.closed)
                self.assertTrue(stage.closed)
                self.assertEqual(list(self.out.iterdir()), [])

    def test_volume_output_guards_and_open_failure_keep_file(self):
        path = self.root / "source3.npz"
        support.write_source(path, shape=(2, 3, 4), seed=41)
        source3 = self.load_source(path)
        args = {
            "request_id": "req-guard", "code": CODE_STUB, "params": {},
            "inputs": [{"name": "v", "kind": "volume3d", "source_id": source3}],
            "outputs": [{"name": "out", "kind": "volume3d", "unit": "a.u.",
                         "axes": ["X", "Y", "E"], "filename": "taken.npz"}],
        }
        target = self.out / "taken.npz"
        target.write_bytes(b"keep me")
        runner = support.FakeRunner(self.handler(
            lambda inputs, request, index: {"out": inputs["v"]["data"]}))
        receipt = self.run_case(args, runner=runner, sources={source3})
        self.assertEqual((receipt["error_code"], receipt["output"], receipt["filename"]),
                         ("exists", "out", "taken.npz"))
        self.assertFalse(receipt["executed"])
        self.assertEqual(runner.calls, [])
        self.assertEqual(target.read_bytes(), b"keep me")

        missing_dir = self.root / "missing-dir"
        runner = support.FakeRunner(self.handler(
            lambda inputs, request, index: {"out": inputs["v"]["data"]}))
        receipt = self.run_case(args, runner=runner, sources={source3}, directory=missing_dir)
        self.assertEqual(receipt["error_code"], "invalid_directory")
        self.assertEqual(runner.calls, [])

        # Duplicate filenames across two volume outputs are refused before any run.
        args_dup = dict(args, outputs=[
            {"name": "out", "kind": "volume3d", "unit": "a.u.", "axes": ["X", "Y", "E"],
             "filename": "fresh.npz"},
            {"name": "second", "kind": "volume3d", "unit": "a.u.", "axes": ["X", "Y", "E"],
             "filename": "fresh.npz"},
        ])
        runner = support.FakeRunner(self.handler(
            lambda inputs, request, index: {"out": inputs["v"]["data"],
                                            "second": inputs["v"]["data"]}))
        receipt = self.run_case(args_dup, runner=runner, sources={source3})
        self.assertEqual((receipt["error_code"], receipt["reason"]),
                         ("contract_violation", "duplicate_filename"))
        self.assertEqual(runner.calls, [])

        # Open failure keeps the committed file and reports it; no source was opened.
        args_open = dict(args, outputs=[{"name": "out", "kind": "volume3d", "unit": "a.u.",
                                         "axes": ["X", "Y", "E"], "filename": "open.npz"}])
        before_sources = set(self.window.source_manager.session_ids())
        runner = support.FakeRunner(self.handler(
            lambda inputs, request, index: {"out": inputs["v"]["data"]}))
        with patch.object(self.window, "load_data", return_value=False):
            receipt = self.run_case(args_open, runner=runner, sources={source3})
        self.assertEqual((receipt["error_code"], receipt["executed"]), ("open_failed", True))
        self.assertEqual(receipt["saved"], [])
        self.assertEqual(receipt["filename"], "open.npz")
        self.assertTrue((self.out / "open.npz").is_file())
        self.assertEqual(set(self.window.source_manager.session_ids()), before_sources)
        self.assertNotIn(str(self.out), json.dumps(receipt, ensure_ascii=False))

    def test_isolation_unavailable_returns_gap_and_runs_nothing(self):
        x = np.array([0.0, 1.0, 2.0])
        y = np.array([1.0, 2.0, 3.0])
        page = self.make_curve_page(x, y)
        args = self.args_curve(page.page_id)
        before = self.temp_leftovers()
        with patch.object(agent_oneshot, "isolation_status",
                          return_value={"ok": False, "reason": "verification_missing",
                                        "detail": "no verdict"}), \
                patch.object(agent_oneshot, "_make_runner",
                             side_effect=AssertionError("runner created")), \
                patch.object(agent_oneshot, "_load_inputs",
                             side_effect=AssertionError("authorised read")):
            receipt = agent_oneshot.run(self.window, args, sources=self.authorized,
                                        directory=self.out)
        self.assertEqual((receipt["error_code"], receipt["executed"]),
                         ("isolation_unavailable", False))
        self.assertEqual(receipt["reason"], "verification_missing")
        self.assertTrue(receipt["alternatives"])
        self.assertIn("next_action", receipt)
        self.assertEqual(self.temp_leftovers() - before, set())
        self.assertEqual(list(self.out.iterdir()), [])


@unittest.skipUnless(sandbox.available(), "the restricted process launcher needs Windows")
class IsolationVerdictTests(unittest.TestCase):
    def test_temporary_verdict_gate(self):
        tmp = tempfile.TemporaryDirectory(prefix="bandscope-oneshot-verdict-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        missing = root / "missing.json"
        restore = support.install_verdict_environment(missing)
        self.addCleanup(restore)
        self.assertEqual(agent_oneshot.isolation_status()["reason"], "verification_missing")
        mismatched = support.valid_verdict(root / "mismatch.json", app_version="0.0.0")
        restore_mismatch = support.install_verdict_environment(mismatched)
        self.addCleanup(restore_mismatch)
        self.assertEqual(agent_oneshot.isolation_status()["reason"], "verification_mismatch")
        valid = support.valid_verdict(root / "valid.json")
        restore_valid = support.install_verdict_environment(valid)
        self.addCleanup(restore_valid)
        self.assertTrue(agent_oneshot.isolation_status()["ok"])


@unittest.skipUnless(sandbox.available(), "the restricted process launcher needs Windows")
class RestrictedOneshotTests(OneshotCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmp = tempfile.TemporaryDirectory(prefix="bandscope-oneshot-restricted-")
        cls.addClassCleanup(cls._tmp.cleanup)
        root = Path(cls._tmp.name)
        verdict = support.valid_verdict(root / "verdict.json")
        restore = support.install_verdict_environment(verdict)
        cls.addClassCleanup(restore)
        try:
            from bandscope.app.agent_worker import IsolatedRunner
            probe = IsolatedRunner(root=root / "probe", timeout=20.0)
            try:
                probe.run({"entry": "run",
                           "source": "def run(inputs, params):\n    return {\"x\": [0.0], \"y\": [0.0]}\n",
                           "outputs": [{"name": "curve", "kind": "curve_1d", "unit": "a.u."}]},
                          {}, {})
            finally:
                probe.close()
        except (OSError, Exception) as error:
            raise unittest.SkipTest(f"restricted process unavailable: {error}") from error

    def test_curve_and_curves_map_compute_matches_independent_reference(self):
        x = np.array([-0.8, -0.3, 0.1, 0.5, 0.9])
        y = 2.0 + np.sin(2.0 * x)
        curve_page = self.make_curve_page(x, y)
        code = (
            "import numpy as np\n\n\n"
            "def compute(inputs, params):\n"
            "    x = inputs[\"c\"][\"axes\"][0][\"values\"]\n"
            "    y = inputs[\"c\"][\"data\"]\n"
            "    return {\"scaled\": y * params[\"gain\"] + np.sin(x)}\n"
        )
        args = {
            "request_id": "real-curve", "code": code, "params": {"gain": 2.5},
            "inputs": [{"name": "c", "kind": "curve", "page_id": curve_page.page_id}],
            "outputs": [{"name": "scaled", "kind": "curve", "unit": "a.u.", "axes": ["E"]}],
        }
        expected = y * 2.5 + np.sin(x)
        before = self.temp_leftovers()
        receipt = agent_oneshot.run(self.window, args, sources=self.authorized,
                                    directory=self.out)
        self.assertEqual(self.temp_leftovers() - before, set())
        self.assertTrue(receipt["ok"], receipt)
        summary = receipt["outputs"][0]["summary"]
        self.assertAlmostEqual(summary["min"], float(expected.min()), places=12)
        self.assertAlmostEqual(summary["max"], float(expected.max()), places=12)
        self.assertAlmostEqual(summary["mean"], float(expected.mean()), places=12)
        self.assertEqual([entry["value"] for entry in summary["samples"]],
                         [float(expected[0]), float(expected[2]), float(expected[-1])])
        self.assertEqual(list(self.out.iterdir()), [])
        json_safe(self, receipt)

        rows = np.vstack([y, 2.0 * y - 1.0])
        curves_page = self.make_curves_page(x, rows, ["A", "B"])
        map_x = np.array([-0.5, 0.0, 0.5])
        map_y = np.array([1.0, 0.0])
        grid = np.array([[1.0, 4.0], [2.0, 5.0], [3.0, 6.0]])
        map_page = self.make_map_page(map_x, map_y, grid)
        code = (
            "import numpy as np\n\n\n"
            "def compute(inputs, params):\n"
            "    rows = inputs[\"cs\"][\"data\"]\n"
            "    grid = inputs[\"m\"][\"data\"]\n"
            "    return {\"norm\": rows / np.max(np.abs(rows), axis=1, keepdims=True),\n"
            "            \"centered\": grid - np.mean(grid, axis=0, keepdims=True)}\n"
        )
        args = {
            "request_id": "real-curves-map", "code": code, "params": {},
            "inputs": [{"name": "cs", "kind": "curves", "page_id": curves_page.page_id},
                       {"name": "m", "kind": "map2d", "page_id": map_page.page_id}],
            "outputs": [{"name": "norm", "kind": "curves", "unit": "", "axes": ["E"]},
                        {"name": "centered", "kind": "map2d", "unit": "a.u.",
                         "axes": ["X", "Y"]}],
        }
        receipt = agent_oneshot.run(self.window, args, sources=self.authorized,
                                    directory=self.out)
        self.assertTrue(receipt["ok"], receipt)
        expected_norm = rows / np.max(np.abs(rows), axis=1, keepdims=True)
        expected_center = grid - grid.mean(axis=0, keepdims=True)
        self.assertAlmostEqual(receipt["outputs"][0]["summary"]["mean"],
                               float(expected_norm.mean()), places=12)
        self.assertAlmostEqual(receipt["outputs"][1]["summary"]["min"],
                               float(expected_center.min()), places=12)
        self.assertAlmostEqual(receipt["outputs"][1]["summary"]["max"],
                               float(expected_center.max()), places=12)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_real_volume4d_reference_joint_fit_saved_and_reopened_pointwise(self):
        time_values = np.linspace(-5.0, 3.0, 3)
        code = (
            "import numpy as np\n\n\n"
            "def compute(inputs, params):\n"
            "    item = inputs[\"v\"]\n"
            "    data = item[\"data\"]\n"
            "    reference = item[\"reference\"][\"data\"]\n"
            "    t = item[\"axes\"][3][\"values\"]\n"
            "    baseline = np.mean(reference, axis=-1, keepdims=True)\n"
            "    corrected = data - baseline\n"
            "    tm = np.mean(t)\n"
            "    centered = corrected - np.mean(corrected, axis=-1, keepdims=True)\n"
            "    slope = np.sum((t - tm) * centered, axis=-1) / np.sum((t - tm) ** 2)\n"
            "    return {\"slope\": slope}\n"
        )
        args = {
            "request_id": "real-vol4", "code": code, "params": {},
            "inputs": [{"name": "v", "kind": "volume4d", "source_id": self.source_id,
                        "ranges": {"X": [1, 2]}, "frames": [0, 2], "reference": [1]}],
            "outputs": [{"name": "slope", "kind": "volume3d", "unit": "a.u.",
                         "axes": ["X", "Y", "E"], "filename": "slope.npz"}],
        }
        selected = self.data4[1:3, :, :, :][..., [0, 2]].astype(np.float64)
        reference = self.data4[1:3, :, :, 1:2].astype(np.float64)
        corrected = selected - reference.mean(axis=-1, keepdims=True)
        t = time_values[[0, 2]]
        tm = float(np.mean(t))
        expected = np.sum((t - tm) * (corrected - corrected.mean(axis=-1, keepdims=True)),
                          axis=-1) / np.sum((t - tm) ** 2)
        origin = self.window.source_manager.get(self.source_id)
        origin_pages = tuple(origin.page_ids)
        origin_data = np.array((origin.state or {}).get("core").raw_data)
        receipt = agent_oneshot.run(self.window, args, sources=self.authorized,
                                    directory=self.out)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["inputs"]["v"]["frames"], [0, 2])
        self.assertEqual(receipt["inputs"]["v"]["reference"], [1])
        self.assertEqual(receipt["inputs"]["v"]["shape"], [2, 5, 6, 2])
        saved = receipt["saved"][0]
        self.assertEqual(saved["filename"], "slope.npz")
        self.assertTrue((self.out / "slope.npz").is_file())
        self.assertTrue(saved["reopened"]["values_equal"])
        self.assertTrue(saved["reopened"]["slice_equal"])
        self.assertTrue(saved["reopened"]["coordinates_equal"])
        self.assertNotEqual(saved["source_id"], self.source_id)
        core = self.window.core if self.window.source_manager.is_active(saved["source_id"]) \
            else (self.window.source_manager.get(saved["source_id"]).state or {}).get("core")
        reopened = np.asarray(core.raw_data)[..., 0]
        np.testing.assert_allclose(reopened, expected.astype(np.float32), rtol=1e-5, atol=1e-5)
        np.testing.assert_array_equal(core.coords["E"], np.linspace(1.0, -1.0, 6))
        self.assertEqual(tuple(origin.page_ids), origin_pages)
        np.testing.assert_array_equal((origin.state or {}).get("core").raw_data, origin_data)
        self.assertNotIn(str(self.out), json.dumps(receipt, ensure_ascii=False))
        json_safe(self, receipt)

    def test_real_contract_failures_happen_on_synthetic_before_authorised_read(self):
        x = np.array([0.0, 1.0, 2.0, 3.0])
        y = np.array([2.0, 2.5, 3.0, 3.5])
        page = self.make_curve_page(x, y)
        cases = [
            ("import numpy as np\n\n\ndef compute(inputs, params):\n"
             "    return {\"scaled\": np.zeros(2)}\n", "shape_mismatch"),
            ("import numpy as np\n\n\ndef compute(inputs, params):\n"
             "    return {\"scaled\": np.full(inputs[\"c\"][\"data\"].size, np.nan)}\n",
             "nonfinite"),
            ("def compute(inputs, params):\n"
             "    alias = open\n"
             "    alias('x.txt', 'w')\n"
             "    return {\"scaled\": [2.0, 2.5, 3.0, 3.5]}\n", "io_attempt"),
            ("def compute(inputs, params):\n    raise ValueError('boom')\n", None),
        ]
        for code, reason in cases:
            with self.subTest(reason=reason):
                before = self.temp_leftovers()
                args = self.args_curve(page.page_id)
                args["code"] = code
                with patch.object(agent_oneshot, "_load_inputs",
                                  side_effect=AssertionError("authorised read")):
                    receipt = agent_oneshot.run(self.window, args, sources=self.authorized,
                                                directory=self.out)
                self.assertEqual(self.temp_leftovers() - before, set())
                self.assertEqual(receipt["phase"], "synthetic")
                self.assertFalse(receipt["executed"])
                if reason is None:
                    self.assertEqual((receipt["error_code"], receipt["reason"],
                                      receipt["exception"]),
                                     ("invalid_code", "exception", "ValueError"))
                else:
                    self.assertEqual((receipt["error_code"], receipt["reason"]),
                                     ("contract_violation", reason))
                    if reason == "io_attempt":
                        self.assertEqual(receipt.get("operation"), "open")
                    else:
                        self.assertEqual(receipt["output"], "scaled")
                self.assertEqual(list(self.out.iterdir()), [])

    def test_real_timeout_memory_cancellation_leave_no_files(self):
        x = np.array([0.0, 1.0, 2.0, 3.0])
        y = 2.0 + 0.5 * np.cos(x)
        page = self.make_curve_page(x, y)
        args = self.args_curve(page.page_id)
        loop_code = (
            "import numpy as np\n\n\n"
            "def compute(inputs, params):\n"
            "    y = inputs[\"c\"][\"data\"]\n"
            "    if float(y[0]) > 1.5:\n"
            "        while True:\n"
            "            pass\n"
            "    return {\"scaled\": y}\n"
        )
        with patch.object(agent_oneshot, "DEFAULT_TIMEOUT", 2.0):
            before = self.temp_leftovers()
            receipt = agent_oneshot.run(self.window, dict(args, code=loop_code),
                                        sources=self.authorized, directory=self.out)
            self.assertEqual(self.temp_leftovers() - before, set())
        self.assertEqual((receipt["error_code"], receipt["phase"], receipt["executed"]),
                         ("timeout", "real", True))
        self.assertEqual(list(self.out.iterdir()), [])

        memory_code = (
            "import numpy as np\n\n\n"
            "def compute(inputs, params):\n"
            "    y = inputs[\"c\"][\"data\"]\n"
            "    if float(y[0]) > 1.5:\n"
            "        big = np.ones((100_000_000,), dtype=np.float64)\n"
            "        return {\"scaled\": big[:y.size]}\n"
            "    return {\"scaled\": y}\n"
        )
        before = self.temp_leftovers()
        receipt = agent_oneshot.run(self.window, dict(args, code=memory_code),
                                    sources=self.authorized, directory=self.out)
        self.assertEqual(self.temp_leftovers() - before, set())
        self.assertEqual((receipt["error_code"], receipt["phase"], receipt["executed"]),
                         ("memory_exceeded", "real", True))
        self.assertEqual(receipt["limit_bytes"], sandbox.PROCESS_MEMORY)
        self.assertEqual(list(self.out.iterdir()), [])

        event = threading.Event()
        original_load = agent_oneshot._load_inputs

        def armed_load(window, plans):
            loaded = original_load(window, plans)
            timer = threading.Timer(0.2, event.set)
            timer.daemon = True
            timer.start()
            return loaded

        before = self.temp_leftovers()
        with patch.object(agent_oneshot, "_load_inputs", side_effect=armed_load):
            receipt = agent_oneshot.run(self.window, dict(args, code=loop_code),
                                        sources=self.authorized, directory=self.out,
                                        cancelled=event.is_set)
        self.assertEqual(self.temp_leftovers() - before, set())
        self.assertEqual((receipt["error_code"], receipt["phase"], receipt["executed"]),
                         ("cancelled", "real", True))
        self.assertEqual(receipt["saved"], [])
        self.assertEqual(list(self.out.iterdir()), [])

    def test_background_staged_cancel_terminates_restricted_process(self):
        x = np.array([0.0, 1.0, 2.0, 3.0])
        y = 2.0 + 0.5 * np.cos(x)
        page = self.make_curve_page(x, y)
        args = self.args_curve(page.page_id)
        loop_code = (
            "import numpy as np\n\n\n"
            "def compute(inputs, params):\n"
            "    y = inputs[\"c\"][\"data\"]\n"
            "    if float(y[0]) > 1.5:\n"
            "        while True:\n"
            "            pass\n"
            "    return {\"scaled\": y}\n"
        )
        args = dict(args, code=loop_code)
        token = CancelToken()
        before = self.temp_leftovers()
        with patch.object(agent_oneshot, "DEFAULT_TIMEOUT", 15.0):
            receipt, stage = agent_oneshot.prepare_run(
                self.window, args, sources=self.authorized, directory=self.out)
            self.assertIsNone(receipt)
            result = {}

            def work():
                result["synthetic"] = agent_oneshot.run_synthetic(stage, cancel_token=token)
                if result["synthetic"] is None:
                    result["load"] = agent_oneshot.load_real_inputs(
                        stage, self.window, cancel_token=token)
                if result["synthetic"] is None and result.get("load") is None:
                    result["real"] = agent_oneshot.run_real(stage, cancel_token=token)

            thread = threading.Thread(target=work, daemon=True)
            started = time.monotonic()
            thread.start()
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not stage.executed:
                time.sleep(0.01)
            self.assertTrue(stage.executed)
            time.sleep(0.2)
            token.cancel()
            thread.join(5.0)
            elapsed = time.monotonic() - started
        self.assertFalse(thread.is_alive())
        self.assertIsNone(result["synthetic"])
        self.assertIsNone(result.get("load"))
        cancelled = result["real"]
        self.assertEqual((cancelled["error_code"], cancelled["phase"], cancelled["executed"]),
                         ("cancelled", "real", True))
        self.assertLess(elapsed, 12.0)
        self.assertTrue(stage.closed)
        self.assertEqual(self.temp_leftovers() - before, set())
        self.assertEqual(list(self.out.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
