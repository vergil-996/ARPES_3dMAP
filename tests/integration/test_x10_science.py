"""Cross-entry checks for time-aligned peak positions and page-targeted calibration."""
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PyQt5.QtWidgets import QApplication, QPlainTextEdit, QTableWidget
from scipy.ndimage import gaussian_filter

from bandscope.builtin.agent import operations
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.dialog import AgentDialog
from bandscope.kernel.lifecycle import KernelRuntime
from scripts.validation.agent_stress.science_checks import reference_peaks
from scripts.validation.agent_stress.science_live import (
    HEXAGON_CENTERS, close_comparison, pending_scans, samples, setup,
)
from tests.integration._parity_flow_support import load_source_via_command, write_npz


class ScienceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = self.root / "runtime/settings"
        settings.mkdir(parents=True)
        (settings / "builtin.data.json").write_text(json.dumps({"derived_root": str(self.root / "derived")}))
        self.kernel = KernelRuntime(data_root=settings.parent, load_external_plugins=False)
        self.addCleanup(self.app.processEvents)
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.ok and boot.healthy)
        self.rt = self.kernel.active_instance("builtin.agent").plugin.runtime
        self.rt.set_authorization_level("auto")
        self.session = self.rt.active_session()
        self.ws = self.rt.workspace

    def load(self, case):
        rows = setup(self.app, self.kernel, self.root, case, False)
        for row in rows:
            self.rt.toggle_source(self.session.id, row["source"], True)
        return rows

    def tool(self, tool_id, params, request, *, success=True):
        result = self.rt.execute_tool("run_plugin_action", {
            "request_id": request, "params": params, "tool_id": tool_id}, session_id=self.session.id)
        self.assertEqual(bool(result["ok"]), success, result)
        return result

    def test_peak_drift_units_descending_order_duplicates_missing_and_uncalibrated(self):
        for i, (row, spec) in enumerate(zip(self.load("03"), samples("03"))):
            with self.subTest(i=i):
                drift = dict(statistic="median", baseline_before=0, time_unit="fs", unit="meV")
                args = dict(page_id=row["page"], operation="scan_peaks",
                            regions=[{"id": "r", "ranges": {}}], drift=drift)
                measure = lambda: self.rt.execute_tool("measure", args, session_id=self.session.id)
                if not spec["energy_unit"]:
                    self.assertEqual(measure()["error_code"], "invalid_arguments")
                    del drift["unit"]
                result = measure()
                if not spec["time_unit"]:
                    self.assertEqual(result["reason"], "unknown_time_axis")
                    args.pop("drift")
                    self.assertIn("不能纳入", measure()["comparison_hint"])
                    continue
                self.assertTrue(result["ok"], result)
                measured = result["measured"]
                self.assertEqual(measured["peak_unit"], "meV" if spec["energy_unit"] else "index")
                self.assertIn("相同时间点" if spec["energy_unit"] else "仅有峰位索引", result["comparison_hint"])
                self.assertEqual(result["drift_table"]["baseline_unique_times"], {"r": 2})
                summary = result["drift_table"]
                self.assertIn("独立重复实验", summary["reporting"])
                self.assertIn("逐点相同", summary["reporting"])
                self.assertEqual(summary["rows"], [
                    ["r", row["coordinate"], row["peaks"]["r"], row["changes"]["r"],
                     row["valid_frames"]["r"], len(row["frame_indices"])]
                    for row in measured["drift"]["rows"]])
                self.assertEqual(measured["scan_unit"], spec["time_unit"])
                for frame in measured["rows"]:
                    values = spec["data"][..., frame["frame_index"]]
                    expected_index = int(np.argmax(values.sum(axis=(0, 1)))) if np.isfinite(values).any() else None
                    self.assertEqual(frame["peak_indices"]["r"], expected_index)
                if i == 3:
                    # A dismissed calibration must not determine even the sign of index drift.
                    drift["unit"] = "index"
                    indexed = measure()["measured"]
                    self.assertEqual(indexed["peak_unit"], "index")
                    self.assertEqual(indexed["drift"]["rows"][4]["changes"]["r"], 4.)
                actual = measured["drift"]
                self.assertEqual(actual["time_unit"], "fs")
                expected = reference_peaks(spec)
                self.assertEqual(len(expected), len(actual["rows"]))
                for ref, item in zip(expected, actual["rows"]):
                    self.assertEqual(item["coordinate"], ref["time"])
                    self.assertEqual(item["valid_frames"]["r"], ref["count"])
                    self.assertEqual(item["changes"]["r"], ref["shift"])
                if i == 5:
                    table = result["drift_table"]
                    self.assertEqual(table["rows"][-2:], [["r", 30., -7., -7., 2, 2], ["r", 250., None, None, 0, 1]])
                    panel = AgentDialog._tool_details({"name": "measure", "result": result})
                    self.addCleanup(panel.deleteLater)
                    widget = panel.findChild(QTableWidget, "agent_drift_table")
                    self.assertEqual(widget.editTriggers(), QTableWidget.NoEditTriggers)
                    self.assertEqual(widget.rowCount(), 5)
                    self.assertEqual([widget.item(i, 4).text() for i in (3, 4)], ["2/2", "0/1"])
                    self.assertEqual([widget.item(i, 3).text() for i in (3, 4)], ["-7.0", "—"])
                    self.assertIn(result["result_id"], panel.findChild(QPlainTextEdit).toPlainText())
                    plain = AgentDialog._tool_details({"name": "other", "result": result})
                    self.addCleanup(plain.deleteLater)
                    self.assertIsInstance(plain, QPlainTextEdit)
                    commit = self.rt.execute_tool("commit_result", {
                        "artifact": "scan_curve", "result_id": result["result_id"],
                        "criterion": "valid scans", "request_id": "save-drift"})
                    self.assertTrue(commit["ok"], commit)
                    params = self.ws.get_page(commit["result_page_id"]).provenance["params"]
                    self.assertEqual(params["base_curve"]["x_data"], [r["time"] for r in expected])
                    self.assertEqual(params["base_curve"]["y_data"], [r["shift"] for r in expected])
                    self.assertEqual(params["base_curve"]["x_unit"], "fs")
                    self.assertEqual(params["base_curve"]["y_unit"], "meV")

    def test_profile_nonzero_samples_are_masked_and_in_original_axis_order(self):
        energy = [40., 19., 12., 3., 0., -7., -13., -21.]
        values = np.array([100., -2., 0., np.nan, 5., 5., -3., 200.], dtype=np.float32)
        path = write_npz(self.root / "profile.npz", data=np.broadcast_to(values, (3, 4, 8)).copy(),
                         energy=energy, energy_unit="meV", extra={"axis_mapping_version": 1})
        sid = load_source_via_command(self.kernel, path, auto_open=False)
        page = self.ws.create_page("builtin:home", source_id=sid, params={}, open_view=True, activate=True)
        self.rt.toggle_source(self.session.id, sid, True)

        def trace(low, high):
            result = self.rt.execute_tool("measure", dict(
                operation="profile", page_id=page.page_id, axis="E", units="index",
                ranges={"E": [low, high], "X": [0, 0], "Y": [0, 0]}), session_id=self.session.id)
            self.assertTrue(result["ok"], result)
            return result["measured"]["trace"]

        stats = trace(1, 6)
        self.assertEqual((stats["valid_points"], stats["maximum_points"], stats["nonzero_points"]), (5, 2, 4))
        self.assertEqual(stats["first_nonzero_coordinate"], 19.)
        self.assertEqual(stats["last_nonzero_coordinate"], -13.)
        self.assertEqual((stats["minimum"], stats["maximum"]), (-3., 5.))
        zeros = trace(2, 3)
        self.assertEqual((zeros["valid_points"], zeros["nonzero_points"]), (1, 0))
        self.assertIsNone(zeros["first_nonzero_coordinate"])
        self.assertIsNone(zeros["last_nonzero_coordinate"])

    def test_sorted_spectral_mass_quantile_has_real_coordinates_and_nulls(self):
        raw = np.empty((8, 2, 3, 5), dtype=np.float32)
        raw[:] = 2.
        raw[0:2, :, :, 0] = [8., 12., 12.]
        raw[0:2, :, :, 1] = [10., 0., 6.]
        raw[0:2, :, :, 2] = [1., 1., 1.]
        raw[0:2, :, :, 3] = [4., np.nan, 5.]
        raw[0:2, :, :, 4] = [6., 2., 6.]
        raw[4:6, :, 2, :] = 8.
        times = [-15, -1, 0, 30, 35]
        path = write_npz(self.root / "quantile.npz", data=raw, energy=[20., 0., -10.],
                         energy_unit="meV", time_values=times, kx=np.arange(8), ky=np.arange(2),
                         extra={"axis_mapping_version": 1})
        sid = load_source_via_command(self.kernel, path, auto_open=False)
        page = self.ws.create_page("builtin:home", source_id=sid, params={}, open_view=True, activate=True)
        self.rt.toggle_source(self.session.id, sid, True)
        regions = [dict(id=name, ranges=dict(X=[x, x+1], Y=[0, 1]),
                        background=dict(X=[x+2, x+3], Y=[0, 1])) for x, name in ((0, "A"), (4, "B"))]
        args = dict(operation="scan_quantile", page_id=page.page_id, quantile=.5, units="physical",
                    regions=regions)

        def measure(**overrides):
            return self.rt.execute_tool("measure", dict(args, **overrides), session_id=self.session.id)

        result = measure()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["committable_artifacts"], ["scan_curve"])
        self.assertEqual(result["measured"]["quantity_name"], "累计净强度的中位能量 E50")
        self.assertIn("累计净强度首次达到", result["measured"]["definition"])
        self.assertIn("2 条曲线", result["lineage_hint"])
        self.assertIn("一次 commit_result", result["lineage_hint"])
        page_ids = {item.page_id for item in self.ws.list_pages()}
        wrong = self.rt.execute_tool("create_result", {
            "page_kind": "builtin:generic_curves", "parent_page_id": page.page_id,
            "params": {"curves": {"series": [{"result_id": result["result_id"]}]}},
            "request_id": "miswrapped-quantiles",
        }, session_id=self.session.id)
        self.assertEqual(wrong["error_code"], "invalid_arguments")
        self.assertIn("scan_curve", wrong["next_action"])
        self.assertEqual({item.page_id for item in self.ws.list_pages()}, page_ids)
        rows = result["measured"]["rows"]
        self.assertEqual([r["coordinate"] for r in rows], times)
        self.assertEqual([r["quantiles"]["A"] for r in rows], [0., 20., None, None, -10.])
        self.assertEqual([r["quantiles"]["B"] for r in rows], [-10.]*5)
        self.assertEqual([r["status"]["A"] for r in rows], ["ok", "ok", "zero_total", "missing", "ok"])
        self.assertEqual([r["net_counts"]["A"] for r in rows], [104., 48., 0., None, 32.])
        preview = self.rt.execute_tool("preview", dict(result_id=result["result_id"], image=True))
        self.assertTrue(preview["ok"], preview)
        self.assertEqual((preview["curve_count"], preview["labels"]), (2, ["A", "B"]))
        self.assertTrue(self.rt._images[preview["image_id"]].startswith(b"\x89PNG\r\n\x1a\n"))
        for q, expected in ((.1, -10.), (.8, 20.), (1., 20.), (0., -10.)):
            measured = measure(quantile=q, frame_range=[0, 1], units="index")["measured"]
            self.assertEqual(measured["quantity_name"], f"累计净强度的分位能量 (q={q:g})")
            self.assertEqual("首个净强度为正" in measured["definition"], q == 0)
            subset = measured["rows"]
            self.assertEqual(len(subset), 2)
            self.assertEqual(subset[0]["quantiles"]["A"], expected)
        commit = self.rt.execute_tool("commit_result", dict(
            result_id=result["result_id"], criterion="background-subtracted energy quantile",
            artifact="scan_curve", request_id="paired-quantile"))
        self.assertTrue(commit["ok"], commit)
        saved = self.ws.get_page(commit["result_page_id"])
        self.assertEqual({item.page_id for item in self.ws.list_pages()} - page_ids, {saved.page_id})
        self.assertEqual((saved.source_id, saved.parent_page_id), (sid, page.page_id))
        curves = saved.provenance["params"]["curves"]
        self.assertEqual((curves["x_unit"], curves["y_unit"]), ("fs", "meV"))
        self.assertEqual(curves["series"][0]["y_data"], [0., 20., None, None, -10.])
        self.assertEqual(curves["series"][1]["x_data"], times)
        described = self.tool("builtin.spectral_analysis:describe_curves", {
            "page_id": saved.page_id}, "describe-quantiles")
        self.assertEqual(described["curve_count"], 2)
        self.assertEqual([c["label"] for c in described["curves"]], ["A", "B"])
        self.assertEqual(described["curves"][0]["missing_count"], 2)
        self.assertEqual(described["curves"][0]["peak"], dict(index=1, x=-1., y=20.))
        self.assertEqual(described["curves"][0]["y_unit"], "meV")
        shared = measure(regions=[dict(regions[0], background={"X": [1, 2], "Y": [0, 1]})])
        self.assertFalse(shared["executed"])
        self.assertEqual((shared["region_id"], shared["overlap_points"]), ("A", 2))
        self.assertEqual(shared["signal_indices"], {"X": [0, 1], "Y": [0, 1], "points": 4})
        self.assertEqual(shared["background_indices"], {"X": [1, 2], "Y": [0, 1], "points": 4})
        self.assertIn("含两端", shared["next_action"])
        narrow = measure(regions=[dict(regions[0], background={"X": [2, 2], "Y": [0, 1]})])
        self.assertEqual((narrow["overlap_points"], narrow["background_indices"]["points"]), (0, 2))
        for bad in (dict(quantile=1.1), dict(quantile=-1), dict(frame_range=[2, 7]),
                    dict(frame_range=[3, 2]), dict(regions=regions*2),
                    dict(regions=[dict(regions[0], background=regions[0]["ranges"])]),
                    dict(regions=[dict(regions[0], background={"X": [2, 2], "Y": [0, 1]})])):
            with self.subTest(bad=bad):
                self.assertFalse(measure(**bad)["ok"])
        self.rt.toggle_source(self.session.id, sid, False)
        self.assertEqual(measure()["error_code"], "not_authorized")

    def test_repeated_negative_delays_count_once_before_median_or_mean(self):
        times = [.03, -.02, -.01, 0., -.05, -.02, .03]
        values = [None, -4., 10., 8., 2., 4., None]
        rows = [dict(frame_index=i, coordinate=t, peaks={"A": value, "B": 3. if t == 0. else None})
                for i, (t, value) in enumerate(zip(times, values))]
        for statistic, expected in (("median", 2.), ("mean", 4.)):
            with self.subTest(statistic=statistic):
                drift = operations._peak_drift(rows, ["A", "B"], dict(
                    statistic=statistic, time_unit="fs", baseline_before=0), "time", "ps")
                self.assertEqual(drift["baseline"], {"A": expected, "B": None})
                self.assertEqual(drift["baseline_count"], {"A": 3, "B": 0})
                self.assertEqual(drift["missing_baseline"], ["B"])
                self.assertEqual([r["coordinate"] for r in drift["rows"]], [-50., -20., -10., 0., 30.])
                self.assertEqual(drift["rows"][1]["valid_frames"]["A"], 2)
                self.assertEqual(drift["rows"][1]["peaks"]["A"], 0.)
                self.assertEqual(drift["rows"][3]["changes"], {"A": 8.-expected, "B": None})
                self.assertEqual(drift["rows"][4]["valid_frames"]["A"], 0)
                self.assertIsNone(drift["rows"][4]["changes"]["A"])

    def test_derived_zero_retains_selected_transform_and_focus(self):
        sample, control = self.load("04")
        self.rt.toggle_source(self.session.id, control["source"], False)
        target = self.ws.duplicate_page(sample["page"], open_view=False, activate=False)
        self.assertTrue(target.ok)
        calibration = "builtin.calibration:energy_zero"
        options = dict(page_id=target.page_id, zero_index=6., as_new_source=True, activate=False,
                       include_source_transforms=True)
        self.tool(calibration, options, "unavailable", success=False)
        self.tool(calibration, dict(options, as_new_source=False), "in-place-transform", success=False)
        self.tool(calibration, dict(page_id=control["page"], zero_index=3.), "denied", success=False)
        node = {"method_id": "builtin.denoise:gaussian", "params": {"sigma_kx": 1., "sigma_ky": 1.,
                                                                   "sigma_e": 1.}, "enabled": True}
        self.tool("builtin.denoise.apply_pipeline", {
            "page_id": target.page_id, "nodes": [node], "apply": True}, "smooth")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.app.processEvents()
            current = self.rt.data.capture_view_data(page_id=target.page_id, scope="source_raw")
            if current.metadata.get("applied_source_transforms"):
                break
            time.sleep(.005)
        derived = self.tool(calibration, options, "calibrate")
        self.assertNotEqual(derived["source_id"], sample["source"])
        self.assertTrue(derived["page_registered"])
        self.assertEqual(self.ws.active_page().page_id, control["page"])
        snap = self.rt.data.capture_view_data(page_id=derived["page_id"], scope="source_raw")
        spec = next(samples("04"))
        np.testing.assert_allclose(snap.array, gaussian_filter(spec["data"], 1.), rtol=1e-6, atol=1e-6)
        np.testing.assert_allclose(snap.axes[2].values, spec["energy"]-.01, atol=1e-6)
        original = self.rt.data.capture_view_data(page_id=sample["page"], scope="source_raw")
        np.testing.assert_array_equal(original.array, spec["data"])
        np.testing.assert_allclose(original.axes[2].values, spec["energy"], atol=1e-6)
        self.assertNotIn(derived["source_id"], self.rt.selected_sources(self.session.id))

    def test_source_required_result_resolves_only_unambiguous_lineage(self):
        sample, control = self.load("02")
        args = dict(page_kind="builtin:axis_integral", params=dict(axis_index=2, low=10, up=12),
                    request_id="auto-parent", open_view=False, activate=False)
        blocked = self.rt.execute_tool("create_result", args, session_id=self.session.id)
        self.assertEqual(blocked["reason"], "ambiguous_source")
        self.rt.toggle_source(self.session.id, control["source"], False)
        created = self.rt.execute_tool("create_result", args, session_id=self.session.id)
        self.assertTrue(created["ok"], created)
        page = self.ws.get_page(created["page_id"])
        self.assertEqual((page.source_id, page.parent_page_id), (sample["source"], sample["page"]))
        self.assertEqual(self.ws.active_page().page_id, control["page"])
        missing = self.rt.execute_tool("create_result", dict(
            page_kind="builtin:generic_curve", params={}, request_id="unknown-source"), session_id=self.session.id)
        self.assertEqual(missing["reason"], "implicit_target_not_granted")
        self.assertEqual(missing["field"], "parent_page_id")
        self.assertIn("parent_page_id", missing["next_action"])
        self.rt.toggle_source(self.session.id, control["source"], True)
        self.rt.set_session_target(self.session.id, sample["source"], sample["page"])
        bound = self.rt.execute_tool("create_result", dict(args, request_id="bound"), session_id=self.session.id)
        self.assertEqual(bound["parent_page_id"], sample["page"])
        generic = dict(page_kind="builtin:generic_curve", params={"base_curve": {
            "x_data": [0, 1], "y_data": [4, 5], "xlabel": "Time", "ylabel": "Counts",
            "x_axis_key": "time", "label": "independent"}}, open_view=False, activate=False)
        independent = self.rt.execute_tool("create_result", dict(generic, request_id="alone"), session_id=self.session.id)
        self.assertTrue(independent["ok"], independent)
        record = self.ws.get_page(independent["page_id"])
        self.assertIsNone(record.source_id)
        self.assertIsNone(record.parent_page_id)
        explicit = self.rt.execute_tool("create_result", dict(
            generic, request_id="from-page", page_id=sample["page"]), session_id=self.session.id)
        self.assertTrue(explicit["ok"], explicit)
        self.assertEqual(explicit["parent_page_id"], sample["page"])
        conflict = self.rt.execute_tool("create_result", dict(
            generic, request_id="wrong", source_id=sample["source"], parent_page_id=control["page"]),
            session_id=self.session.id)
        self.assertEqual(conflict["reason"], "source_page_mismatch")

    def test_formats_come_only_from_authorized_live_page_when_known(self):
        sample, control = self.load("02")
        page = self.ws.create_page("builtin:axis_integral", source_id=sample["source"],
                                   parent_page_id=sample["page"], params=dict(axis_index=2, low=12, up=12),
                                   open_view=False, activate=False)
        self.assertTrue(page.ok)

        def describe(pid):
            return self.rt.execute_tool("describe_page", {"page_id": pid}, session_id=self.session.id)

        formats = describe(page.page_id)["supported_formats"]
        self.assertEqual(formats, list(self.rt.export.list_formats(page.page_id)))
        self.assertIn("csv", formats)
        self.assertIn("npz", formats)
        self.rt.toggle_source(self.session.id, control["source"], False)
        lookup = Mock(return_value=())
        with patch.object(self.rt, "export", SimpleNamespace(list_formats=lookup)):
            self.assertEqual(describe(control["page"])["error_code"], "not_authorized")
            lookup.assert_not_called()
            self.assertNotIn("supported_formats", describe(page.page_id))
            lookup.side_effect = RuntimeError("export service unavailable")
            reply = describe(page.page_id)
            self.assertTrue(reply["ok"])
            self.assertNotIn("supported_formats", reply)

    def test_explicit_copies_keep_independent_pipeline_but_not_calibration(self):
        sample, _ = self.load("04")
        other = self.rt.create_session("other", activate=False, persist=False)
        self.rt.toggle_source(other.id, sample["source"], True)

        def call(session, name, args):
            return self.rt.execute_tool(name, args, session_id=session.id, task_id="active", record_call=False)

        def duplicate(session):
            receipt = call(session, "manage_view", dict(action="duplicate", page_id=sample["page"],
                           open_view=False, activate=False, request_id="make-copy"))
            self.assertTrue(receipt["ok"], receipt)
            return receipt["page_id"]

        first, second = duplicate(self.session), duplicate(other)
        before = len(self.ws.list_pages())
        for session, pid, sigma in ((self.session, first, .5), (other, second, 1.)):
            self.assertEqual(call(session, "get_workspace", {})["task_copy_ids"], [pid])
            node = dict(id="gaussian", method_id="builtin.denoise:gaussian", enabled=True,
                        params={"sigma_kx": sigma, "sigma_ky": sigma, "sigma_e": sigma})
            result = call(session, "builtin.denoise.apply_pipeline", dict(page_id=pid, nodes=[node], apply=False))
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["page_id"], pid)
            self.assertFalse(result.get("forked_page"))
        self.assertEqual(len(self.ws.list_pages()), before)
        denied = call(other, "builtin.calibration:request_calibration_commit",
                      dict(page_id=second, candidate_id="unrelated"))
        self.assertEqual(denied["error_code"], "conflict_hold")
        self.rt.toggle_source(other.id, sample["source"], False)
        revoked = call(other, "describe_page", {"page_id": second})
        self.assertEqual(revoked["reason"], "source_revoked")
        self.assertFalse(revoked["retryable"])
        self.rt.toggle_source(other.id, sample["source"], True)
        self.assertTrue(call(other, "describe_page", {"page_id": second})["ok"])
        self.assertEqual(call(other, "get_workspace", {})["task_copy_ids"], [])
        self.rt.clear_task_artifacts(self.session.id, "active")
        self.assertTrue(self.rt.start_conflict_task(self.session.id, "fresh"))
        fresh = self.rt.execute_tool("get_workspace", {}, session_id=self.session.id, task_id="fresh")
        self.assertEqual(fresh["task_copy_ids"], [])

    def test_last_view_close_suspends_concurrent_reopen_without_forking_rename(self):
        sample, _ = self.load("04")
        old = next(p.page_id for p in self.ws.list_pages() if p.title == "派生页")
        view = next(v.view_id for v in self.ws.list_views() if v.page_id == old)
        other = self.rt.create_session("other", activate=False, persist=False)
        self.rt.toggle_source(other.id, sample["source"], True)
        self.assertTrue(self.rt.start_conflict_task(self.session.id, "rename"))
        self.assertTrue(self.rt.start_conflict_task(other.id, "close"))
        closed = self.rt.execute_tool("manage_view", dict(action="close", view_id=view, request_id="close-view"),
                                      session_id=other.id, task_id="close")
        self.assertTrue(closed["ok"], closed)
        context = dict(session_id=self.session.id, task_id="rename")
        self.assertIn(old, self.rt.execute_tool("get_workspace", {}, **context)["closed_during_task"])
        renamed = self.rt.execute_tool("manage_view", dict(action="rename", page_id=old,
                                       title="new-name", request_id="update-title"), **context)
        self.assertTrue(renamed["ok"], renamed)
        self.assertEqual(renamed["page_id"], old)
        self.assertEqual(self.ws.get_page(old).title, "new-name")
        self.rt.clear_task_artifacts(other.id, "close")
        request = dict(action="open", page_id=old, request_id="open-view")
        held = self.rt.execute_tool("manage_view", request, **context)
        self.assertEqual(held["reason"], "view_closed_during_task")
        self.assertFalse(any(v.page_id == old for v in self.ws.list_views()))
        self.assertTrue(self.rt.execute_tool("manage_view", request, conflict_override=True, **context)["ok"])
        self.assertTrue(any(v.page_id == old for v in self.ws.list_views()))

    def test_cross_task_copy_needs_confirmation_to_close_its_last_view(self):
        sample, _ = self.load("04")
        other = self.rt.create_session("other", activate=False, persist=False)
        self.rt.toggle_source(other.id, sample["source"], True)
        receipt = self.rt.execute_tool("manage_view", dict(
            action="duplicate", page_id=sample["page"], request_id="copy", activate=False, open_view=True),
            session_id=self.session.id, task_id="copy")
        pid = receipt["page_id"]
        first = next(v.view_id for v in self.ws.list_views() if v.page_id == pid)
        second = self.ws.open_page_in_new_view(pid, activate=False)
        self.assertTrue(second.ok)
        self.assertEqual(second.view_id, first)  # The workspace reuses an existing mount.

        def close(page, view, key):
            return self.rt.execute_tool("manage_view", dict(
                action="close", page_id=page, view_id=view, request_id=key),
                session_id=other.id, task_id="closer")

        self.assertEqual(close(sample["page"], second.view_id, "wrong")["error_code"], "stale_target")
        refused = close(pid, first, "first")
        self.assertEqual(refused["reason"], "view_in_use")
        self.assertFalse(refused["executed"])
        self.assertTrue(any(v.view_id == first for v in self.ws.list_views()))
        self.rt.clear_task_artifacts(self.session.id, "copy")
        self.assertTrue(close(pid, first, "first")["ok"])

    def test_missing_reference_requires_a_new_measurement_without_repeating_other_pages(self):
        sample, _ = self.load("02")
        scope = dict(page_id=sample["page"], source_id=sample["source"])

        def measure(x):
            return self.rt.execute_tool("measure", dict(
                scope, operation="scan", units="index", ranges={"X": [x-2, x+2], "Y": [15, 19], "E": [11, 13]}))

        def commit(ref, key):
            return self.rt.execute_tool("commit_result", dict(
                scope, result_id=ref, request_id=key, artifact="slice_dos", criterion="count over delay"))

        left, right = measure(7), measure(31)
        operations.unregister_measurement(self.rt, left["result_id"])
        for result in (self.rt.execute_tool("preview", dict(scope, result_id=left["result_id"])),
                       commit(left["result_id"], "stale-left")):
            self.assertEqual(result["reason"], "measurement_reference_missing")
            self.assertFalse(result["executed"])
            self.assertIn("measure", result["next_action"])
        self.assertEqual(len(self.ws.list_pages(sample["source"])), 1)
        good = commit(right["result_id"], "save-right")
        fresh = measure(7)
        self.assertNotEqual(fresh["result_id"], left["result_id"])
        saved = commit(fresh["result_id"], "save-left")
        self.assertTrue(good["ok"] and saved["ok"])
        self.assertEqual(good, commit(right["result_id"], "save-right"))
        self.assertEqual(len(self.ws.list_pages(sample["source"])), 3)
        self.assertNotEqual(good["page_id"], saved["page_id"])
        for receipt, source in ((saved, left), (good, right)):
            page = self.ws.get_page(receipt["page_id"])
            self.assertEqual(page.parent_page_id, sample["page"])
            self.assertEqual(page.provenance["params"]["measured_scan"]["y"],
                             [value["total"] for value in source["measured"]["checks"]])

    def test_review_distinguishes_missing_statistics_from_the_preview_target(self):
        sample, _ = self.load("02")
        scope = dict(page_id=sample["page"], source_id=sample["source"])
        target = self.rt.execute_tool("measure", dict(scope, operation="stats"))
        self.assertTrue(target["ok"], target)
        review = dict(control="region", signal_id="1", control_id="7", expected="higher")
        for key in ("signal_id", "control_id"):
            with self.subTest(key=key):
                receipt = self.rt.execute_tool("preview", dict(scope, result_id=target["result_id"], review=review))
                self.assertEqual(receipt["reason"], "measurement_reference_missing")
                self.assertEqual(receipt["field"], "review." + key)
                self.assertFalse(receipt["retryable"])
                self.assertIn("measure(operation='stats')", receipt["next_action"])
                review[key] = target["result_id"]
        self.assertTrue(self.rt.execute_tool("preview", dict(scope, result_id=target["result_id"]))["ok"])

    def test_scan_group_distinguishes_missing_and_live_references_including_equal_traces(self):
        sample, control = self.load("02")
        scope = dict(page_id=sample["page"], source_id=sample["source"])

        def scan(x, y, n=1):
            receipt = self.rt.execute_tool("measure", dict(
                scope, operation="scan", units="index",
                ranges={"X": [x-n, x+n], "Y": [y-n, y+n], "E": [11, 13]}))
            self.assertTrue(receipt["ok"], receipt)
            return receipt

        def submit(lines, key, *, row=sample, session=self.session):
            return self.rt.execute_tool("create_result", {
                "page_kind": "builtin:generic_curves", "parent_page_id": row["page"],
                "params": {"curves": {"series": lines}}, "request_id": key,
            }, session_id=session.id)

        survey, first = scan(19, 17, 13), scan(31, 17)
        scans = [scan(x, y) for x, y in HEXAGON_CENTERS]
        ids = [s["result_id"] for s in scans]
        self.assertEqual(pending_scans([survey, first, *scans], sample["source"], set()), ids)
        wider = scan(*HEXAGON_CENTERS[0], n=3)
        self.assertEqual(pending_scans([*scans, wider], sample["source"], set()), ids)
        self.assertEqual(pending_scans(scans, control["source"], set()), [])
        lines = [{"result_id": ref, "label": f"signal {i}"} for i, ref in enumerate(ids)]
        consumers = {p["page_kind"] for p in self.rt.execute_tool(
            "list_page_types", {}, session_id=self.session.id)["providers"] if p["accepts_measured_series"]}
        self.assertIn("builtin:generic_curves", consumers)
        self.assertNotIn("builtin:axis_integral", consumers)
        wrong = self.rt.execute_tool("create_result", dict(
            page_kind="builtin:axis_integral", parent_page_id=sample["page"], request_id="wrong-input",
            params={"axis_index": 2, "low": 12, "up": 12, "curves": {"series": lines}}),
            session_id=self.session.id)
        self.assertEqual(wrong["reason"], "measurement_input_not_supported")
        self.assertFalse(wrong["executed"])
        other = self.rt.create_session("other", activate=False)
        self.rt.toggle_source(other.id, sample["source"], True)
        foreign = submit(lines, "foreign", session=other)
        self.assertEqual(foreign["reason"], "reference_owner_mismatch")
        self.assertEqual(submit(lines, "other-source", row=control)["reason"], "target_changed")
        self.assertEqual(submit([*lines, lines[0]], "twice")["error_code"], "invalid_arguments")
        self.assertEqual(submit([dict(lines[0], y_data=[0, 0])], "spoof")["error_code"], "invalid_arguments")
        operations.unregister_measurement(self.rt, ids[0])
        self.rt._measure_results[ids[1]]["revision"] = "expired"
        self.rt._measure_results[ids[2]]["data_generation"] = -1
        failed = submit(lines, "stale")
        self.assertFalse(failed["executed"])
        self.assertEqual(failed["expired_result_ids"], ids[:3])
        self.assertEqual(failed["valid_result_ids"], ids[3:])
        self.assertEqual(len(self.ws.list_pages(sample["source"])), 1)
        # User-provided coordinates and equal data from a fresh measurement remain legal.
        independent = [{"label": "raw", "x_data": [v["coordinate"] for v in first["measured"]["checks"]],
                        "y_data": [v["total"] for v in first["measured"]["checks"]]}]
        self.assertTrue(submit(independent, "manual")["ok"])
        for i, (x, y) in enumerate(HEXAGON_CENTERS[:3]):
            lines[i]["result_id"] = scan(x, y)["result_id"]
        saved = submit(lines, "save")
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(saved, submit(lines, "save"))
        record = self.ws.get_page(saved["page_id"])
        self.assertEqual(record.parent_page_id, sample["page"])
        params = record.provenance["params"]
        self.assertEqual([m["result_id"] for m in params["measured_series"]], [r["result_id"] for r in lines])
        for i, line in enumerate(params["curves"]["series"]):
            self.assertEqual(line["label"], lines[i]["label"])
            self.assertEqual(line["y_data"], [v["total"] for v in scans[i]["measured"]["checks"]])
            self.assertEqual(line["x_data"], [v["coordinate"] for v in scans[i]["measured"]["checks"]])
        self.assertEqual(len(self.ws.list_pages(sample["source"])), 3)
        events = {}
        old_focus = self.ws.active_page().page_id
        close_comparison(self.ws, control["source"], events)
        self.assertFalse(events)
        close_comparison(self.ws, sample["source"], events)
        self.assertTrue(events["external_open"]["ok"])
        self.assertEqual(events["external_open"]["view"], events["close"]["view"])
        self.assertEqual(events["close"]["page"], saved["page_id"])
        self.assertTrue(events["close"]["ok"])
        self.assertEqual(self.ws.active_page().page_id, old_focus)
        self.assertIsNotNone(self.ws.get_page(saved["page_id"]))
        opened = self.ws.open_page_in_new_view(saved["page_id"], activate=False)
        self.assertTrue(opened.ok)
        close_comparison(self.ws, sample["source"], events)
        self.assertIn(opened.view_id, [v.view_id for v in self.ws.list_views()])
        natural = {}
        close_comparison(self.ws, sample["source"], natural)
        self.assertNotIn("external_open", natural)
        self.assertEqual(natural["close"]["view"], opened.view_id)
        self.assertTrue(natural["close"]["ok"])

    def test_rotation_changes_only_the_chosen_page_grid(self):
        sample, control = self.load("04")
        before = self.rt.data.capture_view_data(page_id=sample["page"], scope="source_raw")
        copied = self.ws.duplicate_page(sample["page"], open_view=True, activate=False)
        self.assertTrue(copied.ok)
        target = dict(page_id=copied.page_id)
        get_state = "builtin.display_controls:get_view_state"
        style = "builtin.display_controls:set_display_style"
        previous = self.tool(get_state, target, "read-before")
        self.tool(style, dict(target, rotation_deg=180., colormap="viridis"), "mixed", success=False)
        result = self.tool(style, dict(target, rotation_deg=180.), "turn")
        self.assertEqual(result["rotation_deg"], 180.)
        self.assertEqual(result["camera_pose"], previous["camera_pose"])
        view = operations.prepare_deferred_measurement(self.rt, self.session, dict(target, operation="stats")).view
        np.testing.assert_array_equal(view.data, before.array[::-1, ::-1, :])
        for (_role, coords), axis in zip(view.ordered, before.axes):
            np.testing.assert_array_equal(coords, axis.values)
        for pid, sign in ((sample["page"], 1), (copied.page_id, -1)):
            seen = self.rt.execute_tool("observe_plot", dict(page_id=pid, indices=[5], plane="xy"))
            self.assertTrue(seen["ok"], seen)
            steps = seen["panels"][0]["adjacent_steps"]
            for role, magnitude, count in (("X", 100., 204), ("Y", 1., 208)):
                self.assertEqual(steps[role]["min_step"], sign*magnitude)
                self.assertEqual(steps[role]["max_step"], sign*magnitude)
                self.assertEqual(steps[role]["max_abs_step"], magnitude)
                self.assertEqual(steps[role]["valid_pairs"], count)
        original = self.rt.data.capture_view_data(page_id=sample["page"], scope="source_raw")
        np.testing.assert_array_equal(original.array, before.array)
        self.assertEqual(self.ws.active_page().page_id, control["page"])
        self.assertTrue(self.ws.close_view(copied.view_id).ok)
        self.tool(style, dict(target, rotation_deg=90.), "closed", success=False)
        self.assertEqual(self.ws.get_page(copied.page_id).provenance["params"]["rotation_deg"], 180.)
        self.assertNotIn("rotation_deg", self.ws.get_page(control["page"]).provenance["params"])

    def test_export_must_follow_the_selected_calibration(self):
        sample, control = self.load("04")
        self.rt.toggle_source(self.session.id, control["source"], False)
        self.rt.set_authorization_level("always")
        self.rt.set_export_directory(self.root)
        tool = "builtin.calibration:export_calibrated"
        args = dict(page_id=sample["page"])
        before = self.tool(tool, dict(args, path="before.npz"), "before")
        moved = self.tool("builtin.calibration:energy_zero", dict(args, zero_index=6), "zero")
        self.assertEqual(moved["source_id"], sample["source"])
        self.assertEqual(self.ws.active_page().page_id, control["page"])
        after = self.tool(tool, dict(args, path="after.npz"), "after")
        spec = next(samples("04"))
        with np.load(before["path"]) as old, np.load(after["path"]) as new:
            np.testing.assert_array_equal(old["sample"], spec["data"])
            np.testing.assert_array_equal(new["sample"], spec["data"])
            np.testing.assert_allclose(old["E"], spec["energy"], rtol=1e-6, atol=1e-6)
            corrected = spec["energy"] - .01
            self.assertFalse(np.allclose(old["E"], corrected, rtol=1e-6, atol=1e-6))
            np.testing.assert_allclose(new["E"], corrected, rtol=1e-6, atol=1e-6)
        denied = self.tool(tool, dict(page_id=control["page"], path="wrong.npz"), "wrong", success=False)
        self.assertEqual(denied["error_code"], "not_authorized")
        self.assertFalse((self.root/"wrong.npz").exists())

    def test_old_calibration_cannot_overwrite_newer_revision(self):
        sample, control = self.load("04")
        rt = self.kernel.active_instance("builtin.calibration").plugin.runtime
        snapshot = self.rt.data.capture_view_data(page_id=sample["page"], scope="source_raw")
        first = rt.apply_energy_zero(6., page_id=sample["page"], snapshot=snapshot)
        stale = rt.apply_energy_zero(1., page_id=sample["page"], snapshot=snapshot)
        self.assertTrue(first["ok"], first)
        self.assertFalse(stale["ok"], stale)
        self.assertEqual(stale["code"], "revision_conflict")
        fresh = self.rt.data.capture_view_data(page_id=sample["page"], scope="source_raw")
        np.testing.assert_allclose(fresh.axes[2].values, next(samples("04"))["energy"]-.01, atol=1e-6)
        self.assertEqual(self.ws.active_page().page_id, control["page"])

    def test_measure_approval_survives_only_unrelated_source_changes(self):
        sample, control = self.load("02")
        self.rt.set_authorization_level("ask")
        self.rt.set_provider_store(SimpleNamespace(list=lambda: ([], None), get=lambda key: None))
        self.rt.config.set_unsaved(Provider("3"*16, "offline", "http://localhost", "offline", ""))
        for changed, explicit, accepted in (
            (control, True, True), (sample, True, False), (control, False, False),
        ):
            with self.subTest(changed=changed["source"], explicit=explicit):
                session = self.rt.create_session(activate=False)
                for row in (sample, control):
                    self.rt.toggle_source(session.id, row["source"], True)
                ctrl = self.rt.controller(session.id)
                args = dict(operation="stats")
                if explicit:
                    args["page_id"] = sample["page"]

                def transport(settings, body, timeout, on_delta=None):
                    msg = {"role": "assistant", "content": "读取完成"}
                    if body["messages"][-1]["role"] != "tool":
                        msg.update(content="", tool_calls=[{"id": "measure-1", "type": "function",
                                   "function": {"name": "measure", "arguments": json.dumps(args)}}])
                    return {"choices": [{"message": msg, "finish_reason": "tool_calls" if "tool_calls" in msg else "stop"}]}

                ctrl.transport = transport
                self.assertTrue(ctrl.send("请读取页面统计量。"))
                self.assertEqual(ctrl.wait_idle(), "waiting_permission")
                card = next(c for c in ctrl.cards.values() if c["kind"] == "permission")
                ctrl.toggle_source(changed["source"], False)
                ctrl.toggle_source(changed["source"], True)
                response = ctrl.approve_permission(card["card_id"])
                self.assertEqual(bool(response.get("ok")), accepted, response)
                ctrl.wait_idle()
                results = [e["result"] for e in session.entries if e.get("name") == "measure" and e["kind"] == "tool"]
                self.assertEqual(len(results), 1)
                self.assertEqual(bool(results[0].get("ok")), accepted, results[0])
                if accepted:
                    self.assertEqual(results[0]["source_id"], sample["source"])
                else:
                    self.assertNotIn("result_id", results[0])

    def test_pending_calibration_requires_unchanged_source_and_page(self):
        target, control = self.load("04")
        self.rt.set_authorization_level("ask")
        self.rt.set_provider_store(SimpleNamespace(list=lambda: ([], None), get=lambda key: None))
        self.rt.config.set_unsaved(Provider("4"*16, "offline", "http://localhost", "offline", ""))
        ctrl = self.rt.controller(self.session.id)
        args = dict(tool_id="builtin.calibration:energy_zero", request_id="old-zero",
                    params=dict(page_id=target["page"], zero_index=4.))

        def transport(settings, body, timeout, on_delta=None):
            message = {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call-old", "type": "function",
                 "function": {"name": "run_plugin_action", "arguments": json.dumps(args)}}]}
            if body["messages"][-1]["role"] == "tool":
                message = {"role": "assistant", "content": "已核对。"}
            return {"choices": [{"message": message, "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}]}

        ctrl.transport = transport
        self.assertTrue(ctrl.send("平移能量轴零点。"))
        self.assertEqual(ctrl.wait_idle(), "waiting_permission")
        card = next(c for c in ctrl.cards.values() if c["kind"] == "permission")
        other = self.kernel.active_instance("builtin.calibration").plugin.runtime
        newer = other.apply_energy_zero(6., page_id=target["page"])
        self.assertTrue(newer["ok"], newer)
        self.assertFalse(ctrl.approve_permission(card["card_id"])["ok"])
        ctrl.wait_idle()
        snap = self.rt.data.capture_view_data(page_id=target["page"], scope="source_raw")
        np.testing.assert_allclose(snap.axes[2].values, next(samples("04"))["energy"]-.01, atol=1e-6)
        self.assertEqual(self.ws.active_page().page_id, control["page"])

    def _control_calibration(self, target, retry=False):
        self.rt.set_authorization_level("ask")
        self.rt.set_provider_store(SimpleNamespace(list=lambda: ([], None), get=lambda key: None))
        self.rt.config.set_unsaved(Provider("4"*16, "offline", "http://localhost", "offline", ""))
        ctrl = self.rt.controller(self.session.id)
        action = "builtin.calibration:energy_zero"
        params = dict(page_id=target["page"], zero_index=4., as_new_source=False, activate=False)
        args = dict(control_id="tool:"+action, request_id="control-zero", value=json.dumps(params),
                    page_id=target["page"], source_id=target["source"])
        calls = [("operate_control", args)]
        if retry:
            calls.append(("run_plugin_action", dict(tool_id=action, params=params, request_id="renamed")))

        def transport(settings, body, timeout, on_delta=None):
            count = sum(m["role"] == "tool" for m in body["messages"])
            message = {"role": "assistant", "content": "已核对回执。"}
            if count < len(calls):
                name, request = calls[count]
                message.update(content="", tool_calls=[{"id": f"approval-{count}", "type": "function",
                               "function": {"name": name, "arguments": json.dumps(request)}}])
            return {"choices": [{"message": message, "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}]}

        ctrl.transport = transport
        self.assertTrue(ctrl.send("把原页能量零点调到 −0.01 eV。"))
        self.assertEqual(ctrl.wait_idle(), "waiting_permission")
        card = next(c for c in ctrl.cards.values() if c["kind"] == "permission")
        return ctrl, card

    def test_plugin_control_one_permission_runs_exact_action_once(self):
        target, _ = self.load("04")
        ctrl, card = self._control_calibration(target)
        self.assertEqual(card["status"], "open")
        with patch.object(self.rt, "_run_contribution", wraps=self.rt._run_contribution) as invoke:
            ctrl.approve_permission(card["card_id"])
            self.assertEqual(ctrl.wait_idle(), "idle")
            self.assertFalse(ctrl.approve_permission(card["card_id"])["ok"])
            self.assertEqual(invoke.call_count, 1)
        self.assertEqual(len([c for c in ctrl.cards.values() if c["kind"] == "permission"]), 1)
        entries = [e for e in self.session.entries if e["kind"] == "tool"]
        self.assertEqual([e["name"] for e in entries], ["operate_control"])
        self.assertTrue(entries[0]["result"]["ok"], entries)
        snap = self.rt.data.capture_view_data(page_id=target["page"], scope="source_raw")
        np.testing.assert_allclose(snap.axes[2].values, next(samples("04"))["energy"]+.01, atol=1e-6)

    def test_plugin_control_decline_is_not_reasked_through_a_second_alias(self):
        target, _ = self.load("04")
        ctrl, card = self._control_calibration(target, retry=True)
        ctrl.decline_permission(card["card_id"])
        self.assertEqual(ctrl.wait_idle(), "idle")
        self.assertEqual(len([c for c in ctrl.cards.values() if c["kind"] == "permission"]), 1)
        entries = [e for e in self.session.entries if e["kind"] == "tool"]
        self.assertEqual([e["result"].get("error_code") for e in entries], ["declined", "declined"])
        snap = self.rt.data.capture_view_data(page_id=target["page"], scope="source_raw")
        np.testing.assert_allclose(snap.axes[2].values, next(samples("04"))["energy"], atol=1e-6)

    def test_plugin_control_cannot_follow_a_changed_calibration(self):
        target, _ = self.load("04")
        ctrl, card = self._control_calibration(target)
        plugin = self.kernel.active_instance("builtin.calibration").plugin.runtime
        self.assertTrue(plugin.apply_energy_zero(6., page_id=target["page"])["ok"])
        self.assertFalse(ctrl.approve_permission(card["card_id"])["ok"])
        ctrl.wait_idle()
        self.assertFalse(any(c["status"] == "open" for c in ctrl.cards.values()))
        snap = self.rt.data.capture_view_data(page_id=target["page"], scope="source_raw")
        np.testing.assert_allclose(snap.axes[2].values, next(samples("04"))["energy"]-.01, atol=1e-6)

    def test_plugin_control_rejects_a_changed_value_after_the_card_is_shown(self):
        target, _ = self.load("04")
        ctrl, card = self._control_calibration(target)
        ctrl._held_call["args"]["value"] = json.dumps(dict(page_id=target["page"], zero_index=6.))
        with patch.object(self.rt, "_run_contribution", wraps=self.rt._run_contribution) as invoke:
            self.assertFalse(ctrl.approve_permission(card["card_id"])["ok"])
            ctrl.wait_idle()
            invoke.assert_not_called()
        self.assertFalse(any(c["status"] == "open" for c in ctrl.cards.values()))

    def test_plugin_control_preserves_a_denial_at_either_layer(self):
        target, _ = self.load("04")
        denied = self.rt.auth.decide("first_load", level="auto")
        allowed = self.rt.auth.decide("read", level="always")
        self.assertFalse(denied.allowed)
        self.assertTrue(allowed.allowed)
        args = dict(control_id="tool:builtin.calibration:energy_zero", request_id="never",
                    value=json.dumps({"zero_index": 4.}), page_id=target["page"])
        for refused in ("sensitive", "project_edit"):
            def decide(op):
                return denied if op.value == refused else allowed
            with self.subTest(layer=refused), patch.object(self.rt.auth, "decide", side_effect=decide):
                with patch.object(self.rt, "_run_contribution", wraps=self.rt._run_contribution) as invoke:
                    result = self.rt.execute_tool("operate_control", args, session_id=self.session.id,
                                                  task_id=refused, call_id="denied", record_call=False)
                    self.assertFalse(result["ok"], result)
                    invoke.assert_not_called()
