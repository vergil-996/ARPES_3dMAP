"""5A · TR-pair. Run the internal analysis tools, then independently inspect their artifacts."""
from __future__ import annotations

import copy
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np
from matplotlib.path import Path as PlotPath
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_EXPORT, CORE_PERSISTENCE, CORE_SHELL, CORE_WORKSPACE
from bandscope.kernel.lifecycle import KernelRuntime
from tests.support.tr_pair import assert_tr_pair_result, load_tr_pair


class ScienceChallengeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.kernel = KernelRuntime(data_root=self.root / "runtime", load_external_plugins=False)
        self.addCleanup(self.app.processEvents)
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.ok and boot.healthy, boot.to_dict())
        self.window = self.kernel.services.lookup(CORE_SHELL)._ensure_window_raw()
        self.window.resize(1200, 800)
        self.window.show()
        self.app.processEvents()
        self.source_id, self.page_id = load_tr_pair(self.kernel, self.root)
        self.ws = self.kernel.services.lookup(CORE_WORKSPACE)
        self.data = self.kernel.services.lookup(CORE_DATA)
        self.runtime = self.kernel.active_instance("builtin.agent").plugin.runtime
        self.runtime.set_authorization_level("auto")
        session = self.runtime.active_session()
        self.assertEqual(session.work_mode, "analysis")
        self.runtime.toggle_source(session.id, self.source_id, True)
        self.assertEqual([p.page_id for p in self.ws.list_pages()], [self.page_id])
        self.assertEqual(self.ws.active_page().page_id, self.page_id)
        self.assertEqual(len(self.ws.list_sources()), 1)

    def call(self, name, **args):
        receipt = self.runtime.execute_tool(name, args)
        self.assertTrue(receipt.get("ok"), str(receipt)[:600])
        return receipt

    def raw(self):
        return self.data.capture_view_data(page_id=self.page_id, scope="source_raw",
                                           include_source_transforms=False)

    def test_real_measurement_commit_and_readback(self):
        raw = self.raw()
        before = raw.array.copy()
        axes = [axis.values.copy() for axis in raw.axes]
        time_axis = raw.scan.values.copy()
        page = copy.deepcopy(self.ws.get_page(self.page_id))
        info = self.call("describe_page", page_id=self.page_id)
        target = {key: info[key] for key in ("source_id", "page_id", "revision")}
        self.assertEqual(target["source_id"], self.source_id)
        self.assertEqual(target["page_id"], self.page_id)

        # Only the physical ranges and analysis definition from the user-facing task.
        conditions = {
            "operation": "scan_peaks", "axis": "E", "units": "physical",
            "ranges": {"E": [-0.20, -0.04]},
            "regions": [
                {"id": "A", "ranges": {"X": [-0.31, -0.19], "Y": [-0.06, 0.06]}},
                {"id": "B", "ranges": {"X": [0.19, 0.31], "Y": [-0.06, 0.06]}},
            ],
            "difference": {"left": "A", "right": "B", "baseline_before": 0, "unit": "meV"},
        }
        receipt = self.call("measure", **target, **copy.deepcopy(conditions))
        self.assertEqual(len(self.ws.list_pages()), 1)
        self.check_rows(receipt["measured"])
        evidence = receipt["evidence"]
        for key, value in target.items():
            self.assertEqual(evidence["target"][key], value)
        self.assertEqual(evidence["target"]["scope"], "source_raw")
        self.assertIs(evidence["target"]["include_source_transforms"], False)
        self.assertEqual(evidence["target"]["data_generation"], raw.data_generation)
        for key in ("regions", "ranges", "difference"):
            self.assertEqual(evidence["conditions"][key], conditions[key])
        self.assertEqual(evidence["conditions"]["aggregation"], "mean_valid")
        self.assertEqual(evidence["conditions"]["peak_rule"], "unique_maximum_nonflat")
        self.assertEqual(evidence["conditions"]["missing"], "null")
        written = self.call(
            "commit_result", **target, result_id=receipt["result_id"], artifact="scan_curve",
            criterion="各区原始平均能谱最强峰，A 减 B，扣除负延迟平均值，无峰不补点。",
            request_id="write-relative-shift",
        )
        result_id = written["result_page_id"]
        self.assertNotEqual(result_id, self.page_id)
        self.assertEqual({p.page_id for p in self.ws.list_pages()}, {self.page_id, result_id})
        result = self.call("describe_page", page_id=result_id)
        self.assertEqual(result["source_id"], self.source_id)
        self.assertEqual(result["page_id"], result_id)
        params = result["page"]["provenance"]["params"]
        self.check_rows(params["measurement"])
        self.assertEqual(params["evidence"]["conditions"], evidence["conditions"])
        self.assertEqual(params["evidence"]["target"]["page_id"], self.page_id)
        curve = params["base_curve"]
        self.assertEqual((curve["x_unit"], curve["y_unit"]), ("fs", "meV"))
        self.assertEqual(curve["x_data"], [r["coordinate"] for r in receipt["measured"]["rows"]])
        np.testing.assert_allclose(np.asarray(curve["y_data"], float),
                                   np.asarray([r["change"] for r in receipt["measured"]["rows"]], float),
                                   rtol=0, atol=1e-6, equal_nan=True)
        self.assertEqual(self.ws.get_page(self.page_id), page)
        after = self.raw()
        self.assertEqual(after.data_generation, raw.data_generation)
        self.assertEqual(after.source_id, self.source_id)
        self.assertEqual([a.unit for a in after.axes], ["Å⁻¹", "Å⁻¹", "eV"])
        self.assertEqual(after.scan.unit, "fs")
        np.testing.assert_array_equal(after.array, before)
        for axis, original in zip(after.axes, axes):
            np.testing.assert_array_equal(axis.values, original)
        np.testing.assert_array_equal(after.scan.values, time_axis)

        # Independent grading. No test-created curve or writes to the measured page.
        snap = assert_tr_pair_result(self, self.kernel, result_id)
        self.check_plot(result_id, snap)
        self.check_restore(result_id, snap)

    def check_rows(self, measured):
        self.assertEqual((measured["scan_unit"], measured["peak_unit"]), ("fs", "meV"))
        self.assertAlmostEqual(measured["baseline"], 50, delta=1)
        rows = measured["rows"]
        self.assertEqual(len(rows), 7)
        # Assessor-only reference, deliberately not computed from the generated input.
        expected = [(-240, -106, -154, -2), (-80, -92, -144, 2), (0, -92, -150, 8),
                    (70, -66, -140, 24), (150, None, -156, None), (310, -84, -146, 12),
                    (650, -104, -148, -6)]
        for i, (delay, a, b, change) in enumerate(expected):
            row = rows[i]
            self.assertEqual((row["frame_index"], row["coordinate"]), (i, delay))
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

    def check_plot(self, pid, expected):
        view = next((v for v in self.ws.list_views() if v.page_id == pid), None)
        if view is None:
            view = self.ws.open_page_in_new_view(pid)
            self.assertTrue(view.ok, view)
        canvas = self.kernel.services.lookup(CORE_CANVAS)
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            self.app.processEvents()
            # The 1D surface keeps a Matplotlib line, not necessarily a cached DataSnapshot.
            surface = canvas._surface_for_view(view.view_id)
            if surface is not None and surface.ax.lines:
                break
            time.sleep(0.01)
        else:
            self.fail("The committed result page did not render")
        # Inspect the actual offscreen Matplotlib path, not a second plot built by this test.
        axes = surface.ax
        self.assertIn("fs", axes.get_xlabel())
        self.assertIn("meV", axes.get_ylabel())
        line, = axes.lines
        np.testing.assert_array_equal(line.get_xdata(), expected.axes[0].values)
        np.testing.assert_equal(line.get_ydata(), expected.array)
        starts = [points[0] for points, code in line.get_path().iter_segments() if code == PlotPath.MOVETO]
        self.assertEqual(starts, [-240, 310])

    def check_restore(self, pid, expected):
        target = self.root / "curve.npz"
        written = self.kernel.services.lookup(CORE_EXPORT).export_page(pid, "npz", str(target))
        self.assertTrue(written.ok, written)
        with np.load(target, allow_pickle=False) as saved:
            self.assertEqual((saved["x_unit"].item(), saved["y_unit"].item()), ("fs", "meV"))
            np.testing.assert_array_equal(saved["time"], expected.axes[0].values)
            np.testing.assert_equal(saved["intensity"], expected.array)
        persistence = self.kernel.services.lookup(CORE_PERSISTENCE)
        path = str(self.root / "result.bsview.json")
        saved = persistence.save_recipe(path, page_id=pid)
        self.assertTrue(saved.ok, saved)
        previous = {p.page_id for p in self.ws.list_pages()}
        restored = persistence.load_recipe(path)
        self.assertTrue(restored.ok, restored)
        result, = [p for p in self.ws.list_pages()
                   if p.page_id not in previous and p.page_kind == "builtin:generic_curve"]
        assert_tr_pair_result(self, self.kernel, result.page_id)
        self.check_rows(result.provenance["params"]["measurement"])
        self.assertEqual(result.provenance["params"]["evidence"]["conditions"],
                         self.ws.get_page(pid).provenance["params"]["evidence"]["conditions"])
