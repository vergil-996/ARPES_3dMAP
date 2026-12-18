# -*- coding: utf-8 -*-
"""Phase 6 flow 3: selection -> scientific analysis and downstream result data."""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from scipy.ndimage import rotate as ndimage_rotate

from bandscope.contracts.data import DataKind
from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_EXPORT, CORE_SHELL, CORE_WORKSPACE
from bandscope.core.crop_model import CropSelection
from tests.integration._parity_flow_support import (
    boot_flow_runtime,
    ensure_app,
    load_source_via_command,
    max_abs_diff,
    page_view,
    process_events,
    show_window,
    synthetic_3d,
    synthetic_4d,
    wait_until,
    wait_view_snapshot,
)


class _Cancel:
    cancelled = False

    def cancel(self):
        return None

    def raise_if_cancelled(self):
        return None


def _box3d_from_indices(coords, ranges):
    bounds = []
    for key, indices in zip(("X", "Y", "E"), ranges):
        values = np.asarray(coords[key], dtype=float)
        bounds.extend(sorted((float(values[int(indices[0])]), float(values[int(indices[1])]))))
    return CropSelection("3d", ("X", "Y", "E"), tuple(bounds))


def _box2d_from_indices(coords, axes, ranges):
    bounds = []
    for key, indices in zip(axes, ranges):
        values = np.asarray(coords[key], dtype=float)
        bounds.extend(sorted((float(values[int(indices[0])]), float(values[int(indices[1])]))))
    return CropSelection("2d", tuple(axes), tuple(bounds))


class Flow3AnalysisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-flow3-")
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

    def boot(self, *, show: bool = False):
        runtime, receipt = boot_flow_runtime(self.tmp_root)
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        window = show_window(runtime) if show else None
        shell = runtime.services.lookup(CORE_SHELL)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)
        export = runtime.services.lookup(CORE_EXPORT)
        return window, shell, workspace, data, canvas, export

    def set_selections(self, shell, view_id, selections):
        entries = []
        for selection in selections:
            added = shell.execute_command(
                "builtin.crop_selection:add_selection", view_id=view_id
            )
            self.assertTrue(added.ok, added.message)
            selection_id = int(added.result["selection_id"])
            controller = self.runtime.active_instance(
                "builtin.crop_selection"
            ).plugin._manager.selection_controller
            self.assertTrue(controller.update_selection(selection_id, selection))
            entries.append(selection_id)
        listed = shell.execute_command(
            "builtin.crop_selection:list_selections", view_id=view_id
        )
        self.assertTrue(listed.ok, listed.message)
        return list(listed.result.get("entries") or ())

    def clear_selections(self, shell, view_id):
        listed = shell.execute_command(
            "builtin.crop_selection:list_selections", view_id=view_id
        )
        self.assertTrue(listed.ok, listed.message)
        entries = list(listed.result.get("entries") or ())
        if not entries:
            return
        controller = self.runtime.active_instance(
            "builtin.crop_selection"
        ).plugin._manager.selection_controller
        for entry in entries:
            try:
                controller.remove_selection(int(entry["selection_id"]))
            except Exception:
                pass

    # ------------------------------------------------------------------ 3a
    def test_hand_checkable_selection_edc_slice_dos_energy_dos_and_derivative(self):
        _window, shell, workspace, data, canvas, _export = self.boot()
        # static 3D, non-uniform kx/ky, reversed E, explicit invalid (NaN) cell
        kx = np.array([-1.0, 0.0, 2.0])
        ky = np.array([-2.0, 1.0])
        energy = np.array([1.5, 0.5, -0.5, -1.5])
        dense = np.empty((3, 2, 4), dtype=np.float64)
        for x in range(3):
            for y in range(2):
                for e in range(4):
                    dense[x, y, e] = float((x + 1) + 10 * (y + 1) + 100 * (e + 1))
        dense[1, 0, 1] = np.nan
        dense[0, 1, 2] = np.nan
        fixture = synthetic_3d(
            self.tmp_root / "hand_3d.npz", kx=kx, ky=ky, energy=energy, data=dense
        )
        source_id = load_source_via_command(self.runtime, fixture["path"], display_name="手算三维")
        home = workspace.active_page()
        home_view = page_view(workspace, home.page_id).view_id
        spectral = self.runtime.active_instance("builtin.spectral_analysis").plugin.runtime
        coords = {"X": kx, "Y": ky, "E": energy}

        # EDC with a hand-checkable 3D selection, NaN ignored
        box = _box3d_from_indices(coords, ((0, 1), (0, 1), (0, 3)))
        self.set_selections(shell, home_view, [box])
        edc_receipt = spectral.create_edc(home.page_id, open_view=False, activate=False)
        self.assertTrue(edc_receipt.ok, edc_receipt.message)
        edc_page = workspace.get_page(edc_receipt.page_id)
        self.assertEqual(edc_page.page_kind, "builtin:edc_curve")
        curve = edc_page.provenance["params"]["base_curve"]
        expected_edc = np.nansum(dense[0:2, 0:2, 0:4], axis=(0, 1), dtype=np.float64)
        self.assertLessEqual(max_abs_diff(curve["y_data"], expected_edc), 1e-9)
        np.testing.assert_allclose(curve["x_data"], energy, atol=1e-9)
        self.assertIn("eV", curve["xlabel"])

        # empty / disjoint selection rejected without creating pages
        pages_before = len(list(workspace.list_pages()))
        self.clear_selections(shell, home_view)
        self.set_selections(
            shell, home_view,
            [_box3d_from_indices({"X": np.array([100.0, 200.0]), "Y": ky, "E": energy},
                                 ((0, 1), (0, 1), (0, 3)))],
        )
        empty = spectral.create_edc(home.page_id, open_view=False, activate=False)
        self.assertFalse(empty.ok)
        self.assertEqual(len(list(workspace.list_pages())), pages_before)

        # overlapping boxes on EDC: per-curve independent sums (overlap counted in each curve)
        self.clear_selections(shell, home_view)
        box_a = _box3d_from_indices(coords, ((0, 1), (0, 1), (0, 3)))
        box_b = _box3d_from_indices(coords, ((1, 2), (0, 1), (0, 3)))
        self.set_selections(shell, home_view, [box_a, box_b])
        multi = spectral.create_edc(home.page_id, open_view=False, activate=False)
        self.assertTrue(multi.ok, multi.message)
        multi_page = workspace.get_page(multi.page_id)
        self.assertEqual(multi_page.page_kind, "builtin:curve_comparison_1d")
        params = multi_page.provenance["params"]
        curves = [params["base_curve"], *list(params.get("overlay_curves") or ())]
        self.assertEqual(len(curves), 2)
        expected_a = np.nansum(dense[0:2, 0:2, :], axis=(0, 1), dtype=np.float64)
        expected_b = np.nansum(dense[1:3, 0:2, :], axis=(0, 1), dtype=np.float64)
        self.assertLessEqual(max_abs_diff(curves[0]["y_data"], expected_a), 1e-9)
        self.assertLessEqual(max_abs_diff(curves[1]["y_data"], expected_b), 1e-9)
        y0 = np.asarray(curves[0]["y_data"], dtype=float)
        y1 = np.asarray(curves[1]["y_data"], dtype=float)
        self.assertGreater(float(np.max(np.abs(y0 - y1))), 0.0)
        self.assertLessEqual(max_abs_diff(y0, expected_a), 1e-9)

        # Energy DOS: finite sum over X/Y for each E, preserving reversed energy order
        dos = spectral.create_energy_dos(home.page_id, open_view=False, activate=False)
        self.assertTrue(dos.ok, dos.message)
        dos_page = workspace.get_page(dos.page_id)
        self.assertEqual(dos_page.page_kind, "builtin:energy_dos")
        dos_curve = dos_page.provenance["params"]["base_curve"]
        expected_dos = np.sum(np.where(np.isfinite(dense), dense, 0.0), axis=(0, 1))
        self.assertLessEqual(max_abs_diff(dos_curve["y_data"], expected_dos), 1e-9)
        np.testing.assert_allclose(dos_curve["x_data"], energy, atol=1e-9)
        self.assertGreater(float(dos_curve["x_data"][0]), float(dos_curve["x_data"][-1]))

        # 4D multi-frame / time_range / non-uniform scan EDC + slice intensity integral
        shape = (3, 2, 4, 3)
        data4 = np.empty(shape, dtype=np.float64)
        for x in range(3):
            for y in range(2):
                for e in range(4):
                    for t in range(3):
                        data4[x, y, e, t] = float((x + 1) + 2 * (y + 1) + 5 * (e + 1) + 10 * t)
        scan = np.array([0.0, 10.0, 25.0])
        fixture4 = synthetic_4d(
            self.tmp_root / "hand_4d.npz", shape=shape, kx=kx, ky=ky,
            energy=energy, time_values=scan,
        )
        # replace sample with our hand-checkable float32 array
        np.savez(
            str(fixture4["path"]), sample=data4.astype(np.float32), kx=kx, ky=ky, E=energy,
            time=scan, axis_order=np.asarray(["X", "Y", "E", "T"]),
            scan_type=np.asarray(["time"]), scan_name=np.asarray(["Delay"]),
            kx_unit=np.asarray(["Å⁻¹"]), ky_unit=np.asarray(["Å⁻¹"]),
            E_unit=np.asarray(["eV"]), time_unit=np.asarray(["fs"]),
        )
        source4 = load_source_via_command(self.runtime, fixture4["path"], display_name="手算四维")
        home4 = workspace.active_page()
        view4 = page_view(workspace, home4.page_id).view_id
        coords4 = {"X": kx, "Y": ky, "E": energy}
        self.set_selections(shell, view4, [_box3d_from_indices(coords4, ((0, 1), (0, 1), (0, 3)))])
        frame_update = workspace.update_page_params(home4.page_id, {"frame_index": 1})
        self.assertTrue(frame_update.ok, frame_update.message)
        edc_frame = spectral.create_edc(home4.page_id, open_view=False, activate=False)
        self.assertTrue(edc_frame.ok, edc_frame.message)
        frame_page = workspace.get_page(edc_frame.page_id)
        expected_frame = np.sum(data4[0:2, 0:2, :, 1], axis=(0, 1))
        self.assertLessEqual(
            max_abs_diff(frame_page.provenance["params"]["base_curve"]["y_data"], expected_frame),
            1e-4,
        )
        self.assertGreater(
            max_abs_diff(np.sum(data4[0:2, 0:2, :, 0], axis=(0, 1)), expected_frame), 0.0
        )
        meta = frame_page.provenance["params"]["curve_metadata"][0]
        self.assertEqual(int(meta["index_bounds"][0]), 0)
        self.assertEqual(int(meta["index_bounds"][2]), 0)
        # 4D 主页 EDC 曲线元数据必须携带帧 / 时间区间
        self.assertEqual(int(meta["source_t_index"]), 1)
        self.assertEqual(tuple(int(v) for v in meta["source_t_indices"]), (1, 1))
        np.testing.assert_allclose(meta["source_t_range"], (10.0, 10.0), atol=1e-9)
        self.assertAlmostEqual(float(meta["source_t_value"]), 10.0, places=9)
        updated = workspace.update_page_params(
            home4.page_id, {"frame_index": None, "time_range": [0, 2]}
        )
        self.assertTrue(updated.ok, updated.message)
        edc_range = spectral.create_edc(home4.page_id, open_view=False, activate=False)
        self.assertTrue(edc_range.ok, edc_range.message)
        range_page = workspace.get_page(edc_range.page_id)
        expected_range = np.sum(data4[0:2, 0:2, :, 0:3], axis=(0, 1, 3))
        self.assertLessEqual(
            max_abs_diff(range_page.provenance["params"]["base_curve"]["y_data"], expected_range),
            1e-4,
        )
        self.assertGreater(
            max_abs_diff(expected_range, expected_frame), 0.0
        )
        range_meta = range_page.provenance["params"]["curve_metadata"][0]
        self.assertEqual(int(range_meta["source_t_index"]), 0)
        self.assertEqual(tuple(int(v) for v in range_meta["source_t_indices"]), (0, 2))
        np.testing.assert_allclose(range_meta["source_t_range"], (0.0, 25.0), atol=1e-9)

        # axis slice XY (axis_index=2): downstream slice uses the chosen time_range [0, 2]
        slicing = self.runtime.active_instance("builtin.slicing").plugin.runtime
        receipts = slicing.create_axis_slice((2,), source_page=workspace.get_page(home4.page_id))
        self.assertEqual(len(receipts), 1)
        slice_receipt = receipts[0]
        self.assertTrue(slice_receipt.ok, slice_receipt.message)
        slice_page = workspace.get_page(slice_receipt.page_id)
        low = int(slice_page.provenance["params"]["low"])
        up = int(slice_page.provenance["params"]["up"])
        slice_snapshot = wait_view_snapshot(
            canvas, slice_page.page_id, timeout=10.0, app=self.app
        )[0]
        self.assertIsNotNone(slice_snapshot)
        expected_slice_2d = np.sum(data4[:, :, low : up + 1, 0:3], axis=(2, 3)).T
        self.assertLessEqual(max_abs_diff(slice_snapshot.array, expected_slice_2d), 1e-3)
        frame0_slice = np.sum(data4[:, :, low : up + 1, 0], axis=2).T
        self.assertGreater(float(np.max(np.abs(expected_slice_2d - frame0_slice))), 0.0)

        # 2D slice intensity integral uses the active selection box (hand-checkable frames)
        slice_view = page_view(workspace, slice_page.page_id).view_id
        self.set_selections(shell, slice_view, [
            _box2d_from_indices(coords4, ("X", "Y"), ((0, 1), (0, 1))),
            _box2d_from_indices(coords4, ("X", "Y"), ((1, 2), (0, 1))),
        ])
        listed = shell.execute_command("builtin.crop_selection:list_selections", view_id=slice_view)
        self.assertEqual(int(listed.result["active_id"]), 2)
        dos_slice = spectral.create_slice_dos(slice_page.page_id, open_view=False, activate=False)
        self.assertTrue(dos_slice.ok, dos_slice.message)
        slice_dos_page = workspace.get_page(dos_slice.page_id)
        provider = self.runtime.active_instance("builtin.spectral_analysis").plugin.provider(
            "builtin:slice_dos"
        )
        snapshot = provider.compute_render_model(slice_dos_page, data, _Cancel())
        expected_slice_dos = np.array([
            data4[1:3, 0:2, low : up + 1, t].sum(dtype=np.float64) for t in range(3)
        ])
        self.assertLessEqual(max_abs_diff(snapshot.array, expected_slice_dos), 1e-4)
        np.testing.assert_allclose(snapshot.axes[0].values, scan)

        # 3D slice intensity integral with overlapping boxes counts the overlap once (union mask)
        self.assertTrue(workspace.activate_page(home4.page_id).ok)
        process_events(self.app, rounds=3)
        self.clear_selections(shell, view4)
        self.set_selections(shell, view4, [
            _box3d_from_indices(coords4, ((0, 1), (0, 1), (0, 3))),
            _box3d_from_indices(coords4, ((1, 2), (0, 1), (0, 3))),
        ])
        dos_3d = spectral.create_slice_dos(home4.page_id, open_view=False, activate=False)
        self.assertTrue(dos_3d.ok, dos_3d.message)
        provider3d = self.runtime.active_instance("builtin.spectral_analysis").plugin.provider(
            "builtin:slice_dos"
        )
        snapshot3d = provider3d.compute_render_model(
            workspace.get_page(dos_3d.page_id), data, _Cancel()
        )
        union_mask = np.zeros((3, 2, 4), dtype=bool)
        union_mask[0:3, 0:2, 0:4] = True
        expected_3d = np.array([
            data4[union_mask].reshape(-1, 3)[:, t].sum(dtype=np.float64) for t in range(3)
        ])
        self.assertLessEqual(max_abs_diff(snapshot3d.array, expected_3d), 1e-4)
        naive_double = np.array([
            data4[0:2, 0:2, 0:4, t].sum() + data4[1:3, 0:2, 0:4, t].sum()
            for t in range(3)
        ])
        self.assertGreater(float(np.max(np.abs(naive_double - expected_3d))), 0.0)

        # known quadratic second derivative (all three directions -> 2.0)
        quad_kx = np.linspace(-1.0, 1.0, 5)
        quad_ky = np.linspace(-2.0, 2.0, 4)
        quad_e = np.linspace(-1.5, 1.5, 6)
        quad = -(
            quad_kx[:, None, None] ** 2
            + quad_ky[None, :, None] ** 2
            + quad_e[None, None, :] ** 2
        ).astype(np.float32)
        quad_fixture = synthetic_3d(
            self.tmp_root / "quadratic.npz", kx=quad_kx, ky=quad_ky,
            energy=quad_e, data=quad,
        )
        _quad_source = load_source_via_command(
            self.runtime, quad_fixture["path"], display_name="二次曲面"
        )
        quad_home = workspace.active_page()
        quad_provider = self.runtime.active_instance("builtin.spectral_analysis").plugin.provider(
            "builtin:second_derivative"
        )
        for direction in ("X", "Y", "E"):
            with mock.patch.object(
                spectral, "_ask_derivative_axis", return_value=direction
            ):
                receipt = spectral.create_second_derivative(
                    quad_home.page_id, open_view=False, activate=False
                )
            self.assertTrue(receipt.ok, receipt.message)
            page = workspace.get_page(receipt.page_id)
            self.assertEqual(page.page_kind, "builtin:second_derivative")
            snap = quad_provider.compute_render_model(page, data, _Cancel())
            self.assertEqual(snap.kind, DataKind.VOLUME_3D)
            self.assertEqual(tuple(snap.array.shape), tuple(quad.shape))
            self.assertLess(float(np.max(np.abs(snap.array - 2.0))), 1e-4)
            self.assertEqual([axis.role for axis in snap.axes[:3]], ["X", "Y", "E"])
            np.testing.assert_allclose(snap.axes[0].values, quad_kx)
            np.testing.assert_allclose(snap.axes[1].values, quad_ky)
            np.testing.assert_allclose(snap.axes[2].values, quad_e)

    # ------------------------------------------------------------------ 3b
    def test_curve_copy_compare_log_and_downstream_result_operations(self):
        window, shell, workspace, data, canvas, export = self.boot(show=True)
        spectral = self.runtime.active_instance("builtin.spectral_analysis").plugin.runtime
        # curve copy / compare / log on a hand-checkable positive EDC
        pkx = np.array([-1.0, 1.0])
        pky = np.array([-2.0, 2.0])
        pe = np.array([1.5, 0.5, -0.5, -1.5])
        positive = np.empty((2, 2, 4), dtype=np.float32)
        for x in range(2):
            for y in range(2):
                for e in range(4):
                    positive[x, y, e] = float(8 * (e + 1))
        pfixture = synthetic_3d(
            self.tmp_root / "positive_edc.npz", kx=pkx, ky=pky, energy=pe, data=positive
        )
        _psource = load_source_via_command(
            self.runtime, pfixture["path"], display_name="正曲线源"
        )
        phome = workspace.active_page()
        pview = page_view(workspace, phome.page_id).view_id
        self.set_selections(shell, pview, [
            _box3d_from_indices({"X": pkx, "Y": pky, "E": pe}, ((0, 1), (0, 1), (0, 3)))
        ])
        edc = spectral.create_edc(phome.page_id, open_view=False, activate=False)
        self.assertTrue(edc.ok, edc.message)
        edc_page = workspace.get_page(edc.page_id)
        expected_y = np.array([32.0 * (e + 1) for e in range(4)])
        copied = spectral.copy_curve(edc_page.page_id)
        self.assertTrue(copied["ok"], copied)
        pasted = spectral.paste_curve(edc_page.page_id, open_view=False, activate=False)
        self.assertTrue(pasted.ok, pasted.message)
        comp_page = workspace.get_page(pasted.page_id)
        self.assertEqual(comp_page.page_kind, "builtin:curve_comparison_1d")
        comp_provider = self.runtime.active_instance("builtin.spectral_analysis").plugin.provider(
            "builtin:curve_comparison_1d"
        )
        comp_context = comp_provider.compute_context(comp_page, data, _Cancel())
        self.assertEqual(len(comp_context["curves"]), 2)
        for item in comp_context["curves"]:
            np.testing.assert_allclose(item["x_data"], pe, atol=1e-12)
            np.testing.assert_allclose(item["y_data"], expected_y, atol=1e-6)
        log_receipt = spectral.apply_log_curve(edc_page.page_id, open_view=False, activate=False)
        self.assertTrue(log_receipt.ok, log_receipt.message)
        log_page = workspace.get_page(log_receipt.page_id)
        self.assertEqual(log_page.page_kind, "builtin:log_curve")
        log_provider = self.runtime.active_instance("builtin.spectral_analysis").plugin.provider(
            "builtin:log_curve"
        )
        log_context = log_provider.compute_context(log_page, data, _Cancel())
        np.testing.assert_allclose(
            log_context["y_data"], np.log10(expected_y), atol=1e-9
        )
        self.assertEqual(log_context["ylabel"], "log10(Intensity) (a.u.)")

        # curvature fixture -> 3D second derivative result -> downstream slice / levels / rotation / flip / export
        kx = np.linspace(-1.0, 1.0, 5)
        ky = np.linspace(-2.0, 2.0, 4)
        energy = np.linspace(-1.5, 1.5, 6)
        quad = -(
            kx[:, None, None] ** 2 + ky[None, :, None] ** 2 + energy[None, None, :] ** 2
        ).astype(np.float32)
        fixture = synthetic_3d(
            self.tmp_root / "curvature_result.npz", kx=kx, ky=ky, energy=energy, data=quad
        )
        source_id = load_source_via_command(self.runtime, fixture["path"], display_name="结果数据")
        home = workspace.active_page()
        wait_view_snapshot(canvas, home.page_id, app=self.app)
        with mock.patch.object(spectral, "_ask_derivative_axis", return_value="E"):
            result_receipt = spectral.create_second_derivative(
                home.page_id, open_view=False, activate=False
            )
        self.assertTrue(result_receipt.ok, result_receipt.message)
        result_page = workspace.get_page(result_receipt.page_id)
        opened = workspace.open_page_in_new_view(result_page.page_id, activate=True)
        self.assertTrue(opened.ok, opened.message)
        result_snapshot, _surface, result_view = wait_view_snapshot(
            canvas, result_page.page_id, timeout=10.0, app=self.app
        )
        self.assertIsNotNone(result_snapshot)
        np.testing.assert_allclose(result_snapshot.array, 2.0, atol=1e-4)

        # downstream slicing of a result page consumes the shown result data, not the raw source
        slicing_runtime = self.runtime.active_instance("builtin.slicing").plugin.runtime
        result_slices = slicing_runtime.create_axis_slice((0,), source_page=result_page)
        self.assertEqual(len(result_slices), 1)
        self.assertTrue(result_slices[0].ok, result_slices[0].message)
        result_slice_page = workspace.get_page(result_slices[0].page_id)
        result_slice_snapshot = wait_view_snapshot(
            canvas, result_slice_page.page_id, timeout=10.0, app=self.app
        )[0]
        self.assertIsNotNone(result_slice_snapshot)
        slice_params = workspace.get_page(result_slice_page.page_id).provenance["params"]
        slice_low = int(slice_params["low"])
        slice_up = int(slice_params["up"])
        derivative_volume = np.asarray(result_snapshot.array, dtype=np.float64)
        expected_result_slice = np.sum(
            derivative_volume[slice_low : slice_up + 1, :, :], axis=0, dtype=np.float32
        ).T
        expected_raw_slice = np.sum(
            np.asarray(quad, dtype=np.float64)[slice_low : slice_up + 1, :, :],
            axis=0,
            dtype=np.float32,
        ).T
        self.assertLessEqual(
            max_abs_diff(result_slice_snapshot.array, expected_result_slice), 1e-4
        )
        self.assertGreater(
            max_abs_diff(result_slice_snapshot.array, expected_raw_slice), 1.0
        )
        self.assertTrue(workspace.activate_page(result_page.page_id).ok)
        process_events(self.app, rounds=2)

        # recolour / rotate / flip the derivative result page itself
        state = self.runtime.services.lookup("builtin.display_controls.state")
        state.set_levels(result_page.page_id, 0.5, 2.5, 4.5)
        state.set_colormap(result_page.page_id, "viridis")
        self.assertTrue(
            wait_until(
                lambda: (
                    wait_view_snapshot(canvas, result_page.page_id, timeout=0.1, app=self.app)[0]
                    is not None
                    and tuple(
                        wait_view_snapshot(canvas, result_page.page_id, timeout=0.1, app=self.app)[0]
                        .metadata.get("display_style", {})
                        .get("levels", ())
                    )
                    == (0.5, 2.5, 4.5)
                ),
                timeout=8.0,
                app=self.app,
            )
        )
        self.assertEqual(
            tuple(workspace.get_page(result_page.page_id).provenance["params"]["display_style"]["levels"]),
            (0.5, 2.5, 4.5),
        )
        request = state.commit_rotation(result_view, 15.0)
        self.assertIsNotNone(request)
        self.assertTrue(state.accept_rotation_result(result_view, request, 15.0))
        self.assertTrue(
            wait_until(
                lambda: abs(
                    float(
                        workspace.get_page(result_page.page_id).provenance["params"].get(
                            "rotation_deg", 0.0
                        )
                    )
                    - 15.0
                )
                < 1e-9
                and float(
                    (
                        wait_view_snapshot(canvas, result_page.page_id, timeout=0.1, app=self.app)[0]
                        .metadata.get("rotation_deg", 0.0)
                    )
                )
                == 15.0,
                timeout=8.0,
                app=self.app,
            )
        )
        rotated_result = wait_view_snapshot(canvas, result_page.page_id, app=self.app)[0]
        self.assertAlmostEqual(float(rotated_result.metadata.get("rotation_deg", 0.0)), 15.0, places=6)
        np.testing.assert_allclose(rotated_result.array, 2.0, atol=1e-4)

        state.set_e_flipped(True, result_page.page_id, view_id=result_view)
        self.assertTrue(
            wait_until(
                lambda: bool(
                    getattr(
                        wait_view_snapshot(canvas, result_page.page_id, timeout=0.1, app=self.app)[0],
                        "e_flipped",
                        False,
                    )
                ),
                timeout=8.0,
                app=self.app,
            )
        )
        flipped_snapshot, flipped_surface, _ = wait_view_snapshot(
            canvas, result_page.page_id, timeout=5.0, app=self.app
        )
        self.assertTrue(flipped_snapshot.e_flipped)
        self.assertTrue(
            bool(workspace.get_page(result_page.page_id).provenance["params"].get("e_flipped"))
        )
        # native camera flip itself needs a real OpenGL surface; offscreen only verifies the
        # page/display flag propagation and unchanged result data.
        self.assertTrue(bool(getattr(flipped_surface, "_e_flip_desired", False)))
        np.testing.assert_allclose(flipped_snapshot.array, 2.0, atol=1e-4)

        # export the chosen result: file carries derivative data (2.0), not the raw quadratic source
        target = self.tmp_root / "result_export.npz"
        receipt = export.export_page(result_page.page_id, "npz", str(target))
        self.assertTrue(receipt.ok, receipt.message)
        with np.load(str(target), allow_pickle=False) as archive:
            array_key = next(
                key for key in ("sample", "data", "intensity") if key in archive.files
            )
            exported = np.asarray(archive[array_key])
            self.assertEqual(tuple(exported.shape), tuple(quad.shape))
            np.testing.assert_allclose(exported, 2.0, atol=1e-4)
            self.assertGreater(float(np.max(np.abs(exported - quad))), 1.0)
            for key in ("xlabel", "ylabel", "zlabel", "x_unit", "y_unit", "e_unit"):
                if key in archive.files:
                    self.assertTrue(str(archive[key]))
