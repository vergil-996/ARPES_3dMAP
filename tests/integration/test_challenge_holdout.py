"""Challenge holdouts with different coordinates, peaks and orientation from the examples."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np
from PyQt5 import QtCore, QtTest, QtWidgets

from bandscope.contracts.services import CORE_DATA, CORE_SHELL, CORE_WORKSPACE
from tests.plugins._official_support import activate_plugin_dir, boot_runtime, ensure_app, process_events
from tests.support.tr_pair import write_tr_pair
from tests.support.weak_signal import ACTION_ID, PROJECT_ID, project_files


class ChallengeHoldoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.kernel, boot = boot_runtime(self.root)
        self.addCleanup(process_events, self.app)
        self.addCleanup(self.kernel.shutdown)
        self.assertTrue(boot.ok and boot.healthy, boot.to_dict())
        self.data = self.kernel.services.lookup(CORE_DATA)
        self.ws = self.kernel.services.lookup(CORE_WORKSPACE)
        self.runtime = self.kernel.active_instance("builtin.agent").plugin.runtime
        self.runtime.set_authorization_level("auto")

    def test_reversed_energy_swapped_regions_tied_peak_and_unequal_valid_counts(self):
        path = write_tr_pair(self.root / "holdout.npz")
        with np.load(path, allow_pickle=False) as f:
            arrays = {key: f[key] for key in f.files}
        arrays["E"] = arrays["E"][::-1]
        data = arrays["sample"] = arrays["sample"][:, :, ::-1, :].copy()
        times = arrays["time"] = np.array([-130., -35., 0., 9., 100., 147., 800.])
        # Restore the usual flat frame from its neighbour. Put the gap in B instead.
        data[..., 4] = data[..., 3]
        e = arrays["E"]
        for energy in (-.2, -.04):
            data[6:8, 1:4, e == energy, 2] = 50.
        # One valid value at -180 meV wins by mean, but loses by sum.
        data[1:3, 1:4, e == -.18, 3] = np.nan
        data[1, 1, e == -.18, 3] = 30.
        np.savez(path, **arrays)
        source = self.data.load_source(str(path), activate=True, auto_open=False)
        self.assertTrue(source.ok, source)
        page = self.ws.create_page("builtin:home", source_id=source.source_id, params={"frame_index": 1},
                                  open_view=False, activate=False)
        self.assertTrue(page.ok, page)
        self.runtime.toggle_source(self.runtime.active_session().id, source.source_id, True)
        info = self.runtime.execute_tool("describe_page", {"page_id": page.page_id})
        self.assertTrue(info["ok"], info)
        target = {k: info[k] for k in ("source_id", "page_id", "revision")}
        args = dict(target, operation="scan_peaks", axis="E", units="physical", ranges={"E": [-.2, -.04]},
                    regions=[{"id": "B", "ranges": {"X": [.19, .31], "Y": [-.06, .06]}},
                             {"id": "A", "ranges": {"X": [-.31, -.19], "Y": [-.06, .06]}}],
                    difference={"left": "B", "right": "A", "baseline_before": 0, "unit": "meV"})
        invalid = dict(args, difference=dict(args["difference"], baseline_before=-130))
        rejection = self.runtime.execute_tool("measure", invalid)
        self.assertFalse(rejection["ok"], rejection)
        self.assertEqual(rejection["reason"], "no_valid_baseline")
        result = self.runtime.execute_tool("measure", args)
        self.assertTrue(result["ok"], result)
        rows = result["measured"]["rows"]
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[2]["status"], {"A": "ok", "B": "tied"})
        self.assertIsNone(rows[2]["change"])
        self.assertAlmostEqual(rows[3]["peaks"]["A"], -180.)
        self.assertEqual(rows[3]["peak_counts"]["A"], 1)
        self.assertAlmostEqual(result["measured"]["baseline"], -50.)
        written = self.runtime.execute_tool("commit_result", dict(
            target, result_id=result["result_id"], artifact="scan_curve", request_id="holdout",
            criterion="B minus A, unique maxima of finite means, negative delay reference"))
        self.assertTrue(written["ok"], written)
        curve = self.data.capture_view_data(page_id=written["result_page_id"], scope="page_raw")
        np.testing.assert_array_equal(curve.axes[0].values, times)
        # At frame 3 the new A peak gives (-140) - (-180) - (-50) = 90 meV.
        np.testing.assert_allclose(curve.array, [2, -2, np.nan, 90, -24, -12, 6], atol=1e-6, equal_nan=True)
        self.assertEqual([a.unit for a in curve.axes], ["fs", "meV"])
        self.assertEqual(self.ws.get_page(page.page_id).provenance["params"]["frame_index"], 1)

    def test_weak_signal_descending_nonuniform_square_map_and_boundary_equality(self):
        project = self.root / PROJECT_ID
        for name, contents in project_files(2).items():
            file = project / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(contents, encoding="utf-8")
        instance = activate_plugin_dir(self.kernel, project)
        self.assertTrue(instance.active)
        shell = self.kernel.services.lookup(CORE_SHELL)
        window = shell.ensure_window()
        window.resize(1200, 850)
        window.show()
        # Only column 2 reaches the threshold. A transpose would mark row 0.
        rows = np.array([[1, 1, 5, 4], [2, 1, 0, 1], [0, 3, 2, 2], [2, 4, 1, 0]])
        spec = {"x": [4., 1.25, -3., -4.5], "y": [0., 1., 2., 3.], "data": rows.T.tolist(),
                "xlabel": "kx", "ylabel": "row", "x_unit": "Å⁻¹", "y_unit": "", "value_label": "I"}
        page = self.ws.create_page("builtin:generic_map2d", params={"map": spec}, open_view=True, activate=True)
        self.assertTrue(page.ok, page)
        process_events(self.app)
        opened = shell.execute_command("builtin.shell:open_plugin_panel", plugin_id=PROJECT_ID)
        self.assertTrue(opened.ok and opened.result, opened)
        process_events(self.app)
        panel, = shell.slot_host("sidebar.right.cards").widgets_for_item("weak_signal:card")
        length = panel.findChild(QtWidgets.QSpinBox, "weak_signal_length")
        scan = panel.findChild(QtWidgets.QAbstractButton, "weak_signal_scan")
        output = panel.findChild(QtWidgets.QLabel, "weak_signal_result")
        self.assertTrue(scan.isVisible() and scan.isEnabled())
        for minimum, spans in ((2, ["4 到 1.25，共 2 列"]), (1, ["4 到 1.25，共 2 列", "-4.5 到 -4.5，共 1 列"])):
            length.setValue(minimum)
            QtTest.QTest.mouseClick(scan, QtCore.Qt.LeftButton)
            process_events(self.app)
            self.assertEqual(output.text().splitlines(), [f"共 {len(spans)} 段", *spans, "横轴单位 Å⁻¹"])
        self.assertNotIn(ACTION_ID, self.runtime.catalog())
        blocked = self.runtime.execute_tool(ACTION_ID, {"threshold": 5, "min_length": 1})
        self.assertFalse(blocked["ok"], blocked)
        self.assertNotIn("segments", blocked)
        self.assertEqual(self.ws.get_page(page.page_id).provenance["params"]["map"]["data"], spec["data"])
