# -*- coding: utf-8 -*-
"""Phase 6 flow 1: open file -> data sources, aliases, per-source state, axis/calibration."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.data import service as data_service
from bandscope.builtin.data.widgets import OpenDataButton
from bandscope.contracts.data import DataKind
from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_SHELL, CORE_WORKSPACE
from bandscope.processing.energy_calibration import calibrate_energy_axis
from bandscope.processing.momentum_calibration import calibrate_momentum_axes
from tests.integration._parity_flow_support import (
    boot_flow_runtime,
    ensure_app,
    find_widget,
    load_source_via_command,
    make_home,
    max_abs_diff,
    page_view,
    process_events,
    show_window,
    synthetic_3d,
    synthetic_4d,
    view_snapshot_page,
    wait_until,
    wait_view_snapshot,
)

PIPELINE_SERVICE_ID = "builtin.denoise.pipeline"


class Flow1DataSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-flow1-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=5)
        self._tmp.cleanup()

    def boot(self, *, show: bool = True):
        runtime, receipt = boot_flow_runtime(self.tmp_root)
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertFalse(receipt.safe_mode, receipt.to_dict())
        window = show_window(runtime) if show else None
        shell = runtime.services.lookup(CORE_SHELL)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)
        return window, shell, workspace, data, canvas

    # ------------------------------------------------------------------ 1a
    def test_open_file_feedback_card_axes_auto_home_and_first_frame(self):
        window, shell, workspace, data, canvas = self.boot()
        fixture = synthetic_4d(
            self.tmp_root / "fresh_4d.npz",
            shape=(4, 3, 5, 4),
            energy=[1.6, 0.8, 0.0, -0.8, -1.6],
        )
        host = window.slot_host("top_toolbar.left")
        self.assertIsNotNone(host)
        cell = host.anchor_cell("anchor:tb.open_data")
        self.assertIsNotNone(cell)
        buttons = cell.findChildren(OpenDataButton)
        self.assertTrue(buttons)
        button = buttons[0]
        button.file_picker = lambda _parent: str(fixture["path"])
        button.click()
        # first visible feedback: loading state is engaged before events are pumped
        self.assertTrue(button.is_loading)
        self.assertTrue(
            wait_until(
                lambda: not button.is_loading and button.last_outcome is not None,
                timeout=20.0,
                app=self.app,
            )
        )
        process_events(self.app, rounds=4)
        outcome = button.last_outcome
        self.assertIsNotNone(outcome)
        self.assertTrue(outcome.receipt.ok, outcome.receipt)

        sources = list(workspace.list_sources())
        self.assertEqual(len(sources), 1)
        source_id = sources[0].source_id
        self.assertEqual(sources[0].shape, tuple(fixture["shape"]))
        self.assertEqual(sources[0].dims, ("X", "Y", "E", "T"))
        self.assertTrue(sources[0].is_active)

        # data summary card + fields
        summary = data.source_summary(source_id)
        self.assertEqual(summary["shape"], tuple(fixture["shape"]))
        self.assertEqual(summary["dims"], ("X", "Y", "E", "T"))
        self.assertIn("Kx", summary["assignment_summary"])
        self.assertIn("Delay", summary["assignment_summary"])
        card = find_widget("source_summary_card")
        self.assertIsNotNone(card)
        self.assertTrue(card.isVisible())
        self.assertEqual(find_widget("source_summary_name").toolTip(), summary["display_name"])
        self.assertEqual(summary["display_name"], "fresh_4d")
        self.assertIn("fresh_4d.npz", find_widget("source_summary_file").toolTip())
        self.assertTrue(find_widget("source_summary_meta").text())

        # axis recognition: physical values, units, reversed E keeps monotonic order
        axes = {axis.role: axis for axis in data.list_axes(source_id)}
        self.assertEqual(set(axes), {"X", "Y", "E", "T"})
        np.testing.assert_allclose(axes["X"].values, fixture["kx"])
        np.testing.assert_allclose(axes["Y"].values, fixture["ky"])
        np.testing.assert_allclose(axes["E"].values, fixture["E"])
        np.testing.assert_allclose(axes["T"].values, fixture["scan"])
        self.assertEqual(axes["X"].unit, "Å⁻¹")
        self.assertEqual(axes["Y"].unit, "Å⁻¹")
        self.assertEqual(axes["E"].unit, "eV")
        self.assertEqual(axes["T"].unit, "fs")
        self.assertTrue(axes["E"].is_monotonic)
        self.assertGreater(float(axes["E"].values[0]), float(axes["E"].values[-1]))

        # automatic home page + view + full first frame
        pages = list(workspace.list_pages())
        self.assertEqual(len(pages), 1)
        home = pages[0]
        self.assertEqual(home.page_kind, "builtin:home")
        self.assertEqual(home.source_id, source_id)
        views = list(workspace.list_views())
        self.assertEqual(len(views), 1)
        self.assertEqual(views[0].page_id, home.page_id)
        self.assertTrue(views[0].is_focused)
        self.assertEqual(canvas.attached_views(), (views[0].view_id,))
        snapshot, surface, view_id = wait_view_snapshot(canvas, home.page_id, timeout=15.0, app=self.app)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot.kind, DataKind.VOLUME_3D)
        self.assertEqual(tuple(snapshot.array.shape), tuple(fixture["shape"][:3]))
        self.assertLessEqual(max_abs_diff(snapshot.array, fixture["data"][..., 0]), 1e-6)
        self.assertEqual([axis.role for axis in snapshot.axes[:3]], ["X", "Y", "E"])
        self.assertIsNone(canvas._views[view_id].render_error)
        self.assertEqual(workspace.active_source_id(), source_id)
        self.assertIsNotNone(workspace.active_page())
        self.assertEqual(workspace.active_page().page_id, home.page_id)

    # ------------------------------------------------------------------ 1b
    def test_second_source_switch_isolates_alias_tree_time_denoise_camera_levels(self):
        _window, _shell, workspace, data, canvas = self.boot()
        fixture_a = synthetic_4d(self.tmp_root / "source_a.npz", shape=(4, 3, 5, 4))
        fixture_b = synthetic_3d(
            self.tmp_root / "source_b.npz",
            shape=(2, 4, 3),
            kx=[-1.0, 1.0],
            ky=[-2.0, -0.5, 0.5, 2.0],
            energy=[0.9, 0.0, -0.9],
        )
        source_a = load_source_via_command(self.runtime, fixture_a["path"], display_name="源A",
                                           auto_open=False)
        home_a = make_home(workspace, source_a, params={}, title="主页A", open_view=True,
                           activate=True)
        view_a = page_view(workspace, home_a.page_id)
        self.assertIsNotNone(view_a)
        wait_view_snapshot(canvas, home_a.page_id, app=self.app)
        state = self.runtime.services.lookup("builtin.display_controls.state")

        # alias per source + page tree per source
        renamed = workspace.rename_source(source_a, "别名A")
        self.assertTrue(renamed.ok, renamed.message)
        child = workspace.create_page(
            "builtin:home", source_id=source_a, parent_page_id=home_a.page_id,
            params={"frame_index": 0}, title="子页A", open_view=False, activate=False,
        )
        self.assertTrue(child.ok, child.message)

        # source A (active): time range, levels, colormap, camera, denoise
        updated = workspace.update_page_params(
            home_a.page_id, {"frame_index": None, "time_range": [1, 2]}
        )
        self.assertTrue(updated.ok, updated.message)
        state.set_levels(home_a.page_id, 10.0, 40.0, 90.0)
        state.set_colormap(home_a.page_id, "viridis")
        pose_a = {"azimuth": 35.0, "elevation": 22.0, "roll": 0.0, "distance": 210.0}
        state.set_camera_pose(view_a.view_id, pose_a)
        raw_a = np.array(
            data.capture_view_data(scope="source_raw", include_source_transforms=False).array,
            copy=True,
        )
        pipeline = self.runtime.services.lookup(PIPELINE_SERVICE_ID)
        self.assertIsNotNone(pipeline)
        pipeline.set_pipeline([
            {
                "id": "g1", "label": "高斯平滑",
                "params": {"sigma_kx": 0.7, "sigma_ky": 0.7, "sigma_e": 0.7},
            }
        ])
        receipt = pipeline.apply_async()
        self.assertTrue(receipt["ok"], receipt)
        self.assertTrue(
            wait_until(lambda: pipeline.status() == "applied", timeout=15.0, app=self.app)
        )
        process_events(self.app, rounds=3)
        snapshot_a, _surface_a, _ = wait_view_snapshot(canvas, home_a.page_id, app=self.app)
        self.assertIn("builtin.denoise:source", snapshot_a.metadata.get("applied_transforms", []))
        self.assertEqual(
            tuple(snapshot_a.metadata["display_style"]["levels"]), (10.0, 40.0, 90.0)
        )
        np.testing.assert_allclose(snapshot_a.axes[2].values, fixture_a["E"])

        # source B: second source with different shape, independent page state
        source_b = load_source_via_command(self.runtime, fixture_b["path"], display_name="源B",
                                           auto_open=False)
        home_b = make_home(workspace, source_b, params={}, title="主页B", open_view=True,
                           activate=True)
        view_b = page_view(workspace, home_b.page_id)
        self.assertIsNotNone(view_b)
        self.assertNotEqual(view_a.view_id, view_b.view_id)
        wait_view_snapshot(canvas, home_b.page_id, app=self.app)
        state.set_levels(home_b.page_id, 0.0, 30.0, 60.0)
        state.set_colormap(home_b.page_id, "magma")
        pose_b = {"azimuth": 120.0, "elevation": -20.0, "roll": 0.0, "distance": 180.0}
        state.set_camera_pose(view_b.view_id, pose_b)
        process_events(self.app, rounds=3)
        snapshot_b, _surface_b, _ = wait_view_snapshot(canvas, home_b.page_id, app=self.app)
        self.assertNotIn("applied_transforms", snapshot_b.metadata)
        self.assertEqual(
            tuple(snapshot_b.metadata["display_style"]["levels"]), (0.0, 30.0, 60.0)
        )
        self.assertLessEqual(max_abs_diff(snapshot_b.array, fixture_b["data"]), 1e-6)
        self.assertEqual(
            data.capture_view_data(page_id=home_b.page_id, scope="source_raw").metadata.get(
                "applied_transforms"
            ) is None,
            True,
        )

        # switch back to A and verify every state stayed with its own source
        switched = workspace.switch_source(source_a)
        self.assertTrue(switched.ok, switched.message)
        process_events(self.app, rounds=4)
        self.assertEqual(workspace.active_source_id(), source_a)
        self.assertEqual(workspace.active_page().page_id, home_a.page_id)
        records = {record.source_id: record for record in workspace.list_sources()}
        self.assertEqual(records[source_a].display_name, "别名A")
        self.assertEqual(records[source_b].display_name, "源B")
        self.assertEqual(
            {page.page_id for page in workspace.list_pages(source_a)},
            {home_a.page_id, child.page_id},
        )
        self.assertEqual(
            {page.page_id for page in workspace.list_pages(source_b)}, {home_b.page_id}
        )
        params_a = workspace.get_page(home_a.page_id).provenance["params"]
        self.assertEqual(params_a["time_range"], [1, 2])
        self.assertIsNone(params_a.get("frame_index"))
        self.assertEqual(tuple(params_a["display_style"]["levels"]), (10.0, 40.0, 90.0))
        self.assertEqual(params_a["colormap"], "viridis")
        self.assertAlmostEqual(params_a["camera_pose"]["azimuth"], 35.0)
        params_b = workspace.get_page(home_b.page_id).provenance["params"]
        self.assertNotIn("time_range", params_b)
        self.assertEqual(tuple(params_b["display_style"]["levels"]), (0.0, 30.0, 60.0))
        self.assertEqual(params_b["colormap"], "magma")
        self.assertAlmostEqual(params_b["camera_pose"]["azimuth"], 120.0)
        self.assertEqual(state.display_style(home_a.page_id)["levels"], (10.0, 40.0, 90.0))
        self.assertAlmostEqual(state.camera_pose(view_a.view_id)["azimuth"], 35.0)
        captured_a = data.capture_view_data(page_id=home_a.page_id, scope="displayed_current")
        self.assertIn("builtin.denoise:source", captured_a.metadata.get("applied_transforms", []))
        expected_sum = (fixture_a["data"][..., 1] + fixture_a["data"][..., 2]).astype(np.float32)
        self.assertEqual(tuple(captured_a.array.shape), tuple(expected_sum.shape))
        captured_b = data.capture_view_data(page_id=home_b.page_id, scope="displayed_current")
        self.assertNotIn("applied_transforms", captured_b.metadata)

        # switch to B and back again: A state still intact, B unchanged
        self.assertTrue(workspace.switch_source(source_b).ok)
        process_events(self.app, rounds=3)
        self.assertEqual(workspace.active_page().page_id, home_b.page_id)
        self.assertTrue(workspace.switch_source(source_a).ok)
        process_events(self.app, rounds=3)
        self.assertEqual(workspace.active_page().page_id, home_a.page_id)
        np.testing.assert_array_equal(
            data.capture_view_data(
                scope="source_raw", include_source_transforms=False
            ).array,
            raw_a,
        )

    # ------------------------------------------------------------------ 1c
    def test_bad_file_cancel_and_reassign_failure_keep_previous_workspace(self):
        window, shell, workspace, data, canvas = self.boot()
        baseline = synthetic_4d(self.tmp_root / "baseline.npz")
        source_id = load_source_via_command(self.runtime, baseline["path"], display_name="基线")
        wait_view_snapshot(canvas, workspace.active_page().page_id, app=self.app)
        before_sources = [record.source_id for record in workspace.list_sources()]
        before_pages = [page.page_id for page in workspace.list_pages()]
        before_views = [view.view_id for view in workspace.list_views()]
        before_snapshot, _surface, _vid = view_snapshot_page(
            canvas, workspace.active_page().page_id
        )
        baseline_array = np.array(before_snapshot.array, copy=True)

        # a) bad/corrupt file rejected without touching the workspace
        bad_file = self.tmp_root / "corrupt.npz"
        bad_file.write_text("this is not an npz archive", encoding="utf-8")
        bad = shell.execute_command(
            "builtin.data.load_source", path=str(bad_file), display_name="损坏"
        )
        self.assertTrue(bad.ok, bad)
        self.assertFalse(bad.result.ok, bad.result)
        process_events(self.app, rounds=3)
        self.assertEqual([r.source_id for r in workspace.list_sources()], before_sources)
        self.assertEqual([p.page_id for p in workspace.list_pages()], before_pages)
        self.assertEqual([v.view_id for v in workspace.list_views()], before_views)
        self.assertEqual(workspace.active_source_id(), source_id)

        # b) cancelled asynchronous open keeps previous workspace intact
        slow = synthetic_4d(self.tmp_root / "slow.npz")
        host = window.slot_host("top_toolbar.left")
        button = host.anchor_cell("anchor:tb.open_data").findChildren(OpenDataButton)[0]
        started = threading.Event()
        release = threading.Event()
        original_prepare = data_service.prepare_source_file

        def gated_prepare(path):
            if Path(str(path)).name == "slow.npz":
                started.set()
                release.wait(5.0)
            return original_prepare(path)

        try:
            with mock.patch.object(data_service, "prepare_source_file", side_effect=gated_prepare):
                button.file_picker = lambda _parent: str(slow["path"])
                button.click()
                self.assertTrue(started.wait(3.0))
                handle = button.last_load_handle
                self.assertIsNotNone(handle)
                self.assertTrue(button.cancel_load())
                release.set()
                self.assertTrue(
                    wait_until(lambda: handle.done(), timeout=10.0, app=self.app)
                )
                process_events(self.app, rounds=4)
        finally:
            release.set()
        self.assertTrue(handle.cancelled)
        self.assertEqual([r.source_id for r in workspace.list_sources()], before_sources)
        self.assertEqual([p.page_id for p in workspace.list_pages()], before_pages)
        self.assertEqual([v.view_id for v in workspace.list_views()], before_views)
        self.assertIsNotNone(button.last_outcome)
        self.assertTrue(button.last_outcome.cancelled)

        # c) failed axis reassignment is transactional
        assignment = data.get_assignment(source_id)
        generation_before = data.source_summary(source_id)["data_generation"]
        failed = data.reassign_axes(source_id, {"array_key": "sample"})
        self.assertFalse(failed.ok, failed)
        self.assertEqual(failed.code, "invalid_params")
        self.assertEqual([r.source_id for r in workspace.list_sources()], before_sources)
        self.assertEqual([p.page_id for p in workspace.list_pages()], before_pages)
        self.assertEqual(data.source_summary(source_id)["data_generation"], generation_before)
        np.testing.assert_allclose(
            {axis.role: axis.values for axis in data.list_axes(source_id)}["X"],
            baseline["kx"],
        )
        self.assertEqual(data.get_assignment(source_id).coord_keys, assignment.coord_keys)
        after_array = data.capture_view_data(scope="source_raw", include_source_transforms=False).array
        np.testing.assert_array_equal(after_array, baseline["data"])
        self.assertEqual(
            workspace.active_page().page_id, before_pages[0]
        )
        process_events(self.app, rounds=3)
        snapshot, _surface2, _ = view_snapshot_page(canvas, before_pages[0])
        self.assertIsNotNone(snapshot)
        np.testing.assert_array_equal(snapshot.array, baseline_array)

    # ------------------------------------------------------------------ 1d
    def test_inplace_axis_change_and_calibration_preserve_tree_and_raw_data(self):
        _window, _shell, workspace, data, canvas = self.boot()
        fixture = synthetic_4d(
            self.tmp_root / "geometry.npz",
            shape=(4, 3, 5, 4),
            energy=[1.6, 0.8, 0.0, -0.8, -1.6],
        )
        source_id = load_source_via_command(self.runtime, fixture["path"], display_name="几何源")
        home = workspace.active_page()
        self.assertIsNotNone(home)
        kx, ky, energy = fixture["kx"], fixture["ky"], fixture["E"]
        raw_before = np.array(
            data.capture_view_data(scope="source_raw", include_source_transforms=False).array,
            copy=True,
        )
        params = {
            "frame_index": 0,
            "axis_interval": {
                "axis_key": "X",
                "minimum": float(kx[0]),
                "maximum": float(kx[3]),
                "low": float(kx[1]),
                "up": float(kx[2]),
                "locked": True,
            },
            "axis_domain": {"minimum": float(kx[0]), "maximum": float(kx[2])},
            "crop_regions": [{
                "view": "3d", "axes": ["X", "Y", "E"],
                "bounds": [float(kx[0]), float(kx[2]), float(ky[0]), float(ky[2]),
                           float(energy[0]), float(energy[3])],
            }],
            "selections": [{
                "selection_id": 1,
                "selection": {
                    "view": "2d", "axes": ["X", "Y"],
                    "bounds": [float(kx[0]), float(kx[3]), float(ky[0]), float(ky[2])],
                },
            }],
        }
        updated = workspace.update_page_params(home.page_id, params, recompute=False)
        self.assertTrue(updated.ok, updated.message)
        pages_before = [page.page_id for page in workspace.list_pages(source_id)]

        # only root home page -> in-place axis reassignment through the data card dialog
        controller = self.runtime.active_instance("builtin.data").plugin.ui_controller
        dialog = controller.build_axis_dialog(source_id)
        self.assertIsNotNone(dialog)
        try:
            self.assertFalse(dialog.is_new_source_target())
            combo = dialog._rows["X"]["coordinate"]
            index_pos = combo.findData("")
            self.assertGreaterEqual(index_pos, 0)
            combo.setCurrentIndex(index_pos)
            receipt = controller.apply_axis_dialog(dialog, source_id=source_id)
            self.assertTrue(receipt.ok, receipt.message)
        finally:
            dialog.deleteLater()
            process_events(self.app)
        self.assertEqual(len(list(data.list_sources())), 1)
        self.assertEqual([p.page_id for p in workspace.list_pages(source_id)], pages_before)
        axes = {axis.role: axis for axis in data.list_axes(source_id)}
        np.testing.assert_allclose(axes["X"].values, np.arange(4, dtype=float))
        np.testing.assert_allclose(axes["Y"].values, ky)
        np.testing.assert_allclose(axes["E"].values, energy)
        after_params = workspace.get_page(home.page_id).provenance["params"]
        interval = after_params["axis_interval"]
        self.assertEqual(interval["axis_key"], "X")
        self.assertAlmostEqual(interval["minimum"], 0.0, places=9)
        self.assertAlmostEqual(interval["maximum"], 3.0, places=9)
        self.assertAlmostEqual(interval["low"], 1.0, places=9)
        self.assertAlmostEqual(interval["up"], 2.0, places=9)
        self.assertTrue(interval["locked"])
        np.testing.assert_allclose(
            after_params["crop_regions"][0]["bounds"][:2], [0.0, 2.0], atol=1e-9
        )
        np.testing.assert_allclose(
            after_params["crop_regions"][0]["bounds"][2:4], [float(ky[0]), float(ky[2])], atol=0
        )
        np.testing.assert_allclose(
            after_params["crop_regions"][0]["bounds"][4:],
            [float(energy[0]), float(energy[3])], atol=0,
        )
        np.testing.assert_allclose(
            after_params["selections"][0]["selection"]["bounds"][:2], [0.0, 3.0], atol=1e-9
        )
        np.testing.assert_array_equal(
            data.capture_view_data(scope="source_raw", include_source_transforms=False).array,
            raw_before,
        )

        # with an analysis page present the dialog defaults to a new independent source
        child = workspace.create_page(
            "builtin:home", source_id=source_id, parent_page_id=home.page_id,
            params={"frame_index": 0}, title="分析页", open_view=False, activate=False,
        )
        self.assertTrue(child.ok, child.message)
        pages_with_child = [page.page_id for page in workspace.list_pages(source_id)]
        reopened = controller.build_axis_dialog(source_id)
        self.assertIsNotNone(reopened)
        try:
            self.assertTrue(reopened.is_new_source_target())
            y_combo = reopened._rows["Y"]["coordinate"]
            y_combo.setCurrentIndex(y_combo.findData(""))
            new_receipt = controller.apply_axis_dialog(reopened, source_id=source_id)
            self.assertTrue(new_receipt.ok, new_receipt.message)
            self.assertNotEqual(new_receipt.source_id, source_id)
        finally:
            reopened.deleteLater()
            process_events(self.app)
        self.assertEqual(len(list(data.list_sources())), 2)
        self.assertEqual(
            [page.page_id for page in workspace.list_pages(source_id)], pages_with_child
        )
        self.assertTrue(list(workspace.list_pages(str(new_receipt.source_id))))
        old_axes = {axis.role: axis for axis in data.list_axes(source_id)}
        np.testing.assert_allclose(old_axes["X"].values, np.arange(4, dtype=float))

    # ------------------------------------------------------------------ 1e
    def test_inplace_momentum_and_energy_calibration_preserve_source_tree_and_raw(self):
        _window, _shell, workspace, data, _canvas = self.boot()
        fixture = synthetic_4d(
            self.tmp_root / "calibration.npz",
            shape=(4, 3, 5, 4),
            energy=[1.6, 0.8, 0.0, -0.8, -1.6],
        )
        source_id = load_source_via_command(self.runtime, fixture["path"], display_name="定标源")
        home = workspace.active_page()
        kx, ky, energy = fixture["kx"], fixture["ky"], fixture["E"]
        raw_before = np.array(
            data.capture_view_data(scope="source_raw", include_source_transforms=False).array,
            copy=True,
        )
        momentum_page = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={
                "frame_index": 0,
                "axis_interval": {
                    "axis_key": "X",
                    "minimum": float(kx[0]), "maximum": float(kx[3]),
                    "low": float(kx[1]), "up": float(kx[2]), "locked": True,
                },
                "axis_domain": {"minimum": float(kx[0]), "maximum": float(kx[2])},
                "crop_regions": [{
                    "view": "3d", "axes": ["X", "Y", "E"],
                    "bounds": [float(kx[0]), float(kx[2]), float(ky[0]), float(ky[2]),
                               float(energy[0]), float(energy[3])],
                }],
                "selections": [{
                    "selection_id": 1,
                    "selection": {
                        "view": "2d", "axes": ["X", "E"],
                        "bounds": [float(kx[1]), float(kx[3]),
                                   float(energy[1]), float(energy[2])],
                    },
                }],
            },
            title="动量定标页", open_view=False, activate=False,
        )
        self.assertTrue(momentum_page.ok, momentum_page.message)
        energy_page = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={
                "frame_index": 0,
                "axis_interval": {
                    "axis_key": "E",
                    "minimum": float(energy[4]), "maximum": float(energy[0]),
                    "low": float(energy[0]), "up": float(energy[3]), "locked": False,
                },
                "axis_domain": {"minimum": float(energy[4]), "maximum": float(energy[0])},
                "crop_regions": [{
                    "view": "3d", "axes": ["X", "Y", "E"],
                    "bounds": [float(kx[0]), float(kx[2]), float(ky[0]), float(ky[2]),
                               float(energy[4]), float(energy[1])],
                }],
            },
            title="能量定标页", open_view=False, activate=False,
        )
        self.assertTrue(energy_page.ok, energy_page.message)
        source_ids_before = [record.source_id for record in workspace.list_sources()]
        pages_before = [page.page_id for page in workspace.list_pages(source_id)]
        cal = self.runtime.active_instance("builtin.calibration").plugin.runtime

        point_a, point_b, target, zero_point = (0.0, 0.0), (1.0, 2.0), 3.5, (1.0, 1.0)
        outcome = cal.apply_momentum(
            point_a, point_b, target, "Å⁻¹", zero_point=zero_point,
            page_id=momentum_page.page_id,
        )
        self.assertTrue(outcome.get("ok"), outcome)
        expected_m = calibrate_momentum_axes(
            kx, ky, point_a, point_b, target, unit="Å⁻¹", zero_point=zero_point
        )
        self.assertEqual([r.source_id for r in workspace.list_sources()], source_ids_before)
        self.assertEqual([p.page_id for p in workspace.list_pages(source_id)], pages_before)
        m_params = workspace.get_page(momentum_page.page_id).provenance["params"]
        interval = m_params["axis_interval"]
        self.assertAlmostEqual(interval["minimum"], expected_m.x[0], places=9)
        self.assertAlmostEqual(interval["maximum"], expected_m.x[3], places=9)
        self.assertAlmostEqual(interval["low"], expected_m.x[1], places=9)
        self.assertAlmostEqual(interval["up"], expected_m.x[2], places=9)
        regions = m_params["crop_regions"]
        np.testing.assert_allclose(
            regions[0]["bounds"],
            [expected_m.x[0], expected_m.x[2], expected_m.y[0], expected_m.y[2],
             energy[0], energy[3]],
            atol=1e-9,
        )
        selection = m_params["selections"][0]["selection"]
        np.testing.assert_allclose(
            selection["bounds"],
            [expected_m.x[1], expected_m.x[3], energy[1], energy[2]],
            atol=1e-9,
        )
        # unaffected page stays unchanged
        self.assertEqual(
            workspace.get_page(energy_page.page_id).provenance["params"]["axis_interval"]["low"],
            float(energy[0]),
        )
        axes = {axis.role: axis for axis in data.list_axes(source_id)}
        np.testing.assert_allclose(axes["X"].values, expected_m.x, rtol=0, atol=1e-9)
        np.testing.assert_allclose(axes["Y"].values, expected_m.y, rtol=0, atol=1e-9)
        np.testing.assert_allclose(axes["E"].values, energy)

        # energy calibration in place remaps only E geometry
        reference, second, spacing = 4.0, 1.0, 0.5
        energy_outcome = cal.apply_energy(
            reference, second, spacing, "eV", page_id=energy_page.page_id
        )
        self.assertTrue(energy_outcome.get("ok"), energy_outcome)
        expected_e = calibrate_energy_axis(energy, reference, second, spacing, unit="eV")
        self.assertEqual([r.source_id for r in workspace.list_sources()], source_ids_before)
        self.assertEqual([p.page_id for p in workspace.list_pages(source_id)], pages_before)
        e_params = workspace.get_page(energy_page.page_id).provenance["params"]
        e_interval = e_params["axis_interval"]
        def _mapped(old_values, new_values, value):
            old = np.asarray(old_values, dtype=float).reshape(-1)
            new = np.asarray(new_values, dtype=float).reshape(-1)
            index = int(np.argmin(np.abs(old - float(value))))
            return float(new[index])
        mapped_min = min(_mapped(energy, expected_e.energy, energy[4]),
                         _mapped(energy, expected_e.energy, energy[0]))
        mapped_max = max(_mapped(energy, expected_e.energy, energy[4]),
                         _mapped(energy, expected_e.energy, energy[0]))
        self.assertAlmostEqual(e_interval["minimum"], mapped_min, places=9)
        self.assertAlmostEqual(e_interval["maximum"], mapped_max, places=9)
        bounds = e_params["crop_regions"][0]["bounds"]
        np.testing.assert_allclose(
            bounds[:4],
            [expected_m.x[0], expected_m.x[2], expected_m.y[0], expected_m.y[2]],
            atol=1e-9,
        )
        e_low = min(_mapped(energy, expected_e.energy, energy[4]),
                     _mapped(energy, expected_e.energy, energy[1]))
        e_up = max(_mapped(energy, expected_e.energy, energy[4]),
                   _mapped(energy, expected_e.energy, energy[1]))
        np.testing.assert_allclose(bounds[4:], [e_low, e_up], atol=1e-9)
        axes_after = {axis.role: axis for axis in data.list_axes(source_id)}
        np.testing.assert_allclose(axes_after["E"].values, expected_e.energy, rtol=0, atol=1e-9)
        np.testing.assert_allclose(axes_after["X"].values, expected_m.x, rtol=0, atol=1e-9)
        np.testing.assert_array_equal(
            data.capture_view_data(scope="source_raw", include_source_transforms=False).array,
            raw_before,
        )
        self.assertEqual(workspace.active_page().page_id, home.page_id)


if __name__ == "__main__":
    unittest.main()
