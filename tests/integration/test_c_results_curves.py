"""通过普通插件复用两个来源、非等距曲线和逐线独立的横轴。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np
from matplotlib.path import Path as PlotPath
from PyQt5.QtWidgets import QApplication
from scipy.io import loadmat

from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.data.entry import DataComputePlugin
from bandscope.builtin.display_controls.entry import DisplayControlsPlugin
from bandscope.builtin.export.entry import ExportPlugin
from bandscope.builtin.persistence.entry import PersistencePlugin
from bandscope.builtin.shell.entry import ShellPlugin
from bandscope.builtin.spectral_analysis.entry import SpectralAnalysisPlugin
from bandscope.builtin.workspace.entry import WorkspacePlugin
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.ui.mpl_canvas import BandScopeFigureCanvas


class _ResultsClient(BandScopePlugin):
    """示例调用方只做逐点差。网格不一致时由作者明示转换策略。"""

    def activate(self, ctx):
        self.ctx = ctx
        self.ws = ctx.get_service("core.workspace")
        self.data = ctx.get_service("core.data")
        self.shell = ctx.get_service("core.shell")
        self.axes = ctx.get_service("builtin.spectral_analysis.curve_pages")
        self.export = ctx.get_service("core.export")
        self.persist = ctx.get_service("core.persistence")

    def difference(self, left, right, *, convert_mev=False, before_commit=None):
        a, b = [self.data.capture_view_data(page_id=pid, scope="page_raw") for pid in (left, right)]
        x, y = a.axes[2], b.axes[2]
        bx, unit = y.values, y.unit
        if convert_mev and x.unit == "eV" and unit == "meV":
            bx, unit = bx / 1000, "eV"
        if x.role != y.role or x.unit != unit or not unit:
            raise ValueError("unit")
        if not np.array_equal(x.values, bx):
            raise ValueError("grid")
        delta = a.array.mean(axis=(0, 1)) - b.array.mean(axis=(0, 1))
        if before_commit:
            before_commit()
        live = {s.source_id: s.data_generation for s in self.ws.list_sources()}
        for source in (a, b):
            if live.get(source.source_id) != source.data_generation:
                raise ValueError("stale")
        return self.ws.create_page(
            "builtin:generic_curve", parent_page_id=left, source_id=a.source_id,
            params={"base_curve": {"x_axis_key": "E", "x_unit": x.unit, "xlabel": "Energy",
                                   "x_data": x.values.tolist(), "y_data": delta.tolist()},
                    "inputs": [(s.source_id, s.data_generation) for s in (a, b)]},
            open_view=False, activate=False,
        )


class ScientificResultsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        kernel = KernelRuntime(data_root=self.root / "data", load_external_plugins=False)
        self.addCleanup(kernel.shutdown)
        kernel._register_kernel_services()
        self.spectral = SpectralAnalysisPlugin()
        for name, plugin in (
            ("shell", ShellPlugin()), ("data", DataComputePlugin()), ("canvas", CanvasPlugin()),
            ("workspace", WorkspacePlugin()), ("display_controls", DisplayControlsPlugin()),
            ("spectral_analysis", self.spectral), ("export", ExportPlugin()), ("persistence", PersistencePlugin()),
        ):
            kernel.activate_plugin_object(plugin, plugin_id="builtin." + name, version="2.0.0")
        self.client = _ResultsClient()
        kernel.activate_plugin_object(self.client, plugin_id="lab_results", version="1.0.0")
        self.ws = self.client.ws

    def source(self, name, energy, unit, counts):
        path = self.root / (name + ".npz")
        np.savez(path, data=np.broadcast_to(counts, (2, 3, 4)), energy=energy, E_unit=[unit])
        rec = self.client.shell.execute_command("builtin.data.load_source", path=str(path),
                                                auto_open=False, activate=True).result
        self.assertTrue(rec.ok, rec)
        page = self.ws.create_page("builtin:home", source_id=rec.source_id, open_view=False)
        self.assertTrue(page.ok, page)
        return page.page_id

    def test_difference_checks_both_sources_and_requires_explicit_conversion(self):
        a = self.source("a", [0, -0.1, -0.5, -1], "eV", [4, 6, 8, 10])
        b = self.source("b", [0, -100, -500, -1000], "meV", [2, 7, 3, 1])
        c = self.source("c", [0, -0.1, -0.4, -1], "eV", [2, 7, 3, 1])
        before = {p.page_id for p in self.ws.list_pages()}
        with self.assertRaisesRegex(ValueError, "unit"):
            self.client.difference(a, b)
        with self.assertRaisesRegex(ValueError, "grid"):
            self.client.difference(a, c)
        self.assertEqual({p.page_id for p in self.ws.list_pages()}, before)
        result = self.client.difference(a, b, convert_mev=True)
        self.assertTrue(result.ok, result)
        snap = self.client.data.capture_view_data(page_id=result.page_id, scope="page_raw")
        np.testing.assert_array_equal(snap.array, [2, -1, 5, 9])
        np.testing.assert_array_equal(snap.axes[0].values, [0, -0.1, -0.5, -1])
        self.assertEqual(snap.axes[0].unit, "eV")
        with self.assertRaisesRegex(ValueError, "stale"):
            self.client.difference(a, b, convert_mev=True, before_commit=lambda: self.ws.delete_page(b))
        self.assertEqual([p.page_id for p in self.ws.list_pages() if p.parent_page_id == a], [result.page_id])

    def round_trip(self, pid):
        recipe = str(self.root / "result.bsview.json")
        saved = self.client.persist.save_recipe(recipe, page_id=pid)
        self.assertTrue(saved.ok, saved)
        before = {page.page_id for page in self.ws.list_pages()}
        restored = self.client.persist.load_recipe(recipe)
        self.assertTrue(restored.ok, restored)
        new, = [page for page in self.ws.list_pages() if page.page_id not in before]
        return new.page_id

    def test_delay_curve_keeps_time_grid_and_missing_sample(self):
        time = [-123, -40, 0, 22, 98, 211]
        shift = [-1, 1, 2, None, -4, 2]
        params = {"base_curve": {"xlabel": "Delay", "ylabel": "Shift", "x_axis_key": "delay",
                                 "x_unit": "fs", "y_unit": "meV", "x_data": time, "y_data": shift}}
        made = self.ws.create_page("builtin:generic_curve", params=params, open_view=False)
        self.assertTrue(made.ok, made)
        for pid in (made.page_id, self.round_trip(made.page_id)):
            snap = self.client.data.capture_view_data(page_id=pid, scope="page_raw")
            np.testing.assert_array_equal(snap.axes[0].values, time)
            np.testing.assert_equal(snap.array, np.asarray(shift, float))
            self.assertEqual([a.unit for a in snap.axes], ["fs", "meV"])
            read = self.client.axes.read_curve_axes(pid)
            self.assertEqual((read["x_unit"], read["y_unit"]), ("fs", "meV"))
            np.testing.assert_equal(read["curves"][0]["y_data"], np.asarray(shift, float))
            target = self.root / (pid + ".npz")
            self.assertTrue(self.client.export.export_page(pid, "npz", str(target)).ok)
            with np.load(target, allow_pickle=False) as data:
                np.testing.assert_array_equal(data["time"], time)
                np.testing.assert_equal(data["intensity"], np.asarray(shift, float))
                self.assertEqual((data["x_unit"].item(), data["y_unit"].item()), ("fs", "meV"))

    def test_per_curve_grids_gaps_and_atomic_axis_edits(self):
        x1, y1 = [-12, 0, 7, 40, 88], [2, 4, np.nan, 5, 8]
        x2, y2 = [90, 50, 25], [9, 1, 0]
        spec = {"xlabel": "Delay", "ylabel": "Shift", "x_unit": "fs", "y_unit": "meV",
                "x_axis_key": "delay", "series": [
                    {"label": "A", "x_data": x1, "y_data": y1},
                    {"label": "B", "x_data": x2, "y_data": y2},
                ]}

        def make(**kw):
            return self.ws.create_page("builtin:generic_curves", params={"curves": dict(spec, **kw)},
                                       open_view=False, activate=False)

        self.assertFalse(make().ok)
        self.assertFalse(make(x_match_policy="ignore").ok)
        self.assertFalse(make(x_match_policy="per_curve", series=[
            spec["series"][0], dict(spec["series"][1], y_unit="eV"),
        ]).ok)
        made = make(x_match_policy="per_curve")
        self.assertTrue(made.ok, made)
        pid = self.round_trip(made.page_id)
        read = self.client.axes.read_curve_axes(pid)
        self.assertEqual(read["x_match_policy"], "per_curve")
        self.assertEqual((read["x_unit"], read["y_unit"]), ("fs", "meV"))
        for curve, x, y in zip(read["curves"], (x1, x2), (y1, y2)):
            np.testing.assert_array_equal(curve["x_data"], x)
            np.testing.assert_equal(curve["y_data"], y)
        provider = self.spectral.provider("builtin:generic_curves")
        controller = provider.create_view_controller("test", self.ws.get_page(pid), None, self.client.ctx)
        self.addCleanup(controller.dispose)
        canvas = controller.widget().findChild(BandScopeFigureCanvas)
        axes = canvas.figure.axes[0]
        line, second = axes.lines
        moves = [code for _, code in line.get_path().iter_segments() if code == PlotPath.MOVETO]
        self.assertEqual(len(moves), 2)
        np.testing.assert_array_equal(second.get_xdata(), x2)
        self.assertIn("fs", axes.get_xlabel())
        self.assertIn("meV", axes.get_ylabel())
        target = self.root / "per_curve.npz"
        self.assertNotIn("csv", self.client.export.list_formats(pid))
        self.assertTrue(self.client.export.export_page(pid, "npz", str(target)).ok)
        with np.load(target, allow_pickle=False) as data:
            for i, (x, y) in enumerate(((x1, y1), (x2, y2)), 1):
                np.testing.assert_array_equal(data[f"time_{i}"], x)
                np.testing.assert_equal(data[f"intensity_{i}"], y)
            self.assertEqual(data["curve_labels"].tolist(), ["A", "B"])
        mat_file = self.root / "per_curve.mat"
        self.assertTrue(self.client.export.export_page(pid, "mat", str(mat_file)).ok)
        matlab = loadmat(mat_file, squeeze_me=True)
        np.testing.assert_array_equal(matlab["time_2"], x2)
        np.testing.assert_equal(matlab["intensity_1"], y1)
        self.assertEqual((matlab["x_unit"], matlab["y_unit"]), ("fs", "meV"))
        second_id = read["curves"][1]["curve_id"]
        edits = [{"curve_id": second_id, "x_data": [100, 50, 0]}]
        self.assertFalse(self.client.axes.write_curve_x(pid, edits, "ps")["ok"])
        self.assertTrue(self.client.axes.write_curve_x(pid, edits, "fs")["ok"])
        after = self.client.axes.read_curve_axes(pid)
        self.assertEqual([c["x_data"] for c in after["curves"]], [x1, [100, 50, 0]])
