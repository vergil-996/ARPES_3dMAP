"""Integration tests for crop chains, derived analyses and cropped exports.

These complement test_crop_model.py (pure numerics) by exercising the
interaction between crop_regions chains, analysis builders and exports on a
stubbed analyzer.  No real window is created.
"""
import copy
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.core.crop_model import (
    CropSelection,
    apply_crop_regions,
    apply_selection,
    export_cropped_context,
    selection_for_context,
    waterfall_offsets,
)
from bandscope.app.refactored_app import My3DAnalyzer
from bandscope.app.crop_integration import render_bounds_signature
from bandscope.core.analyzer_core import AnalyzerCore
from bandscope.core.axis_interval import AxisInterval
from bandscope.core.data_scope import DataScopeDescriptor, ScopedDataVolume
from bandscope.rendering.refresh_pipeline import RefreshCause
from bandscope.ui.result_workspace import AnalysisPageSpec


def _grid_context(shape=(6, 7, 8)):
    data = np.arange(np.prod(shape), dtype=np.float64).reshape(shape)
    coords = {
        "X": np.linspace(-1.0, 1.0, shape[0]),
        "Y": np.linspace(0.0, 3.0, shape[1]),
        "E": np.linspace(2.0, 9.0, shape[2]),
    }
    return {"view": "3d", "data": data, "coords": coords}


def _axis_integral_context():
    data = np.arange(6 * 8, dtype=np.float64).reshape(6, 8)
    return {
        "view": "2d",
        "data": data,
        "slice_info": {"axis": 0, "mode": "integral", "range": (1, 3)},
        "coords": {
            "X": np.linspace(-1, 1, 6),
            "Y": np.linspace(0, 3, 7),
            "E": np.linspace(2, 9, 8),
        },
        "plot_axes": {"x_key": "Y", "y_key": "E", "x_label": "ky", "y_label": "E"},
        "plot_logical_bounds": {"x_low": 0, "x_up": 5, "y_low": 0, "y_up": 7},
    }


def _stub_analyzer(spec):
    analyzer = My3DAnalyzer.__new__(My3DAnalyzer)
    analyzer.left_workspace = SimpleNamespace(current_spec=lambda: spec)
    analyzer.home_slice_info = None
    analyzer.clip_ranges = None
    analyzer.precise_logical_bounds = None
    analyzer.current_render_context = None
    analyzer.rotation_angle = 0.0
    analyzer._context_for_publication_capture = lambda _spec: analyzer.current_render_context
    analyzer.timeline_bar = SimpleNamespace(
        slider_time=SimpleNamespace(value=lambda: 0),
        switch_flip=SimpleNamespace(isChecked=lambda: False),
    )
    analyzer._persist_axis_integral_page_state = lambda *a, **k: None
    analyzer.page_control_blank = SimpleNamespace(get_second_derivative_params=lambda: {"sg_window": 5})
    analyzer._ask_second_derivative_axis = lambda: 2
    analyzer._make_page_id = Mock(side_effect=["p1", "p2", "p3", "p4"])
    analyzer._make_unique_page_title = lambda title, exclude_page_id=None: title
    analyzer._show_message = Mock()
    analyzer._seed_control_state_for_spec = lambda _spec: None
    analyzer._seed_second_derivative_axis_control_state = lambda _spec: None
    analyzer._persist_time_integral_page_state = lambda _spec: None
    analyzer._get_display_state_for_spec = lambda _spec: (None, None)
    analyzer._build_second_derivative_context_from_params = lambda *a: {"view": "2d"}
    analyzer.core = SimpleNamespace(
        raw_data=np.zeros((4, 5, 6, 3), dtype=np.float32),
        has_time_axis=True,
        logical_to_physical=lambda key, index: float(index),
        coords={"delay": np.arange(3.0)},
    )
    return analyzer


class CropChainTests(unittest.TestCase):
    def test_collapse_then_2d_crop_chain_matches_manual_slice(self):
        context = _grid_context()
        collapse = CropSelection("3d", ("X", "Y", "E"), (-1.0, 1.0, 0.0, 3.0, 4.0, 4.0))
        flat = apply_selection(context, collapse)
        self.assertEqual(flat["view"], "2d")
        e_index = int(np.argmin(np.abs(context["coords"]["E"] - 4.0)))
        self.assertEqual(flat["slice_info"]["axis"], 2)
        self.assertEqual(flat["slice_info"]["index"], e_index)
        np.testing.assert_array_equal(flat["data"], context["data"][:, :, e_index])

        region2 = CropSelection("2d", ("X", "Y"), (-0.5, 0.6, 1.0, 2.1))
        chained = apply_crop_regions(context, [collapse.to_dict(), region2.to_dict()])
        # Outward rounding widens to the nearest samples outside the bounds:
        # X -0.6..0.6 (indices 1..4), Y 1.0..2.5 (indices 2..5).
        np.testing.assert_array_equal(
            chained["data"], context["data"][1:5, 2:6, e_index]
        )
        xs = context["coords"]["X"]
        ys = context["coords"]["Y"]
        self.assertEqual(
            chained["slice_info"]["extent_override"],
            [float(xs[1]), float(xs[4]), float(ys[2]), float(ys[5])],
        )

    def test_region_serialization_roundtrip(self):
        region = CropSelection("3d", ("X", "Y", "E"), (-1.0, 1.0, 0.0, 3.0, 2.0, 9.0), True)
        restored = CropSelection.from_dict(jsonable := copy.deepcopy(region.to_dict()))
        self.assertEqual(region, restored)
        self.assertIsInstance(jsonable["bounds"], tuple)

    def test_view_mismatch_marks_empty_instead_of_raising(self):
        context = _axis_integral_context()
        region = CropSelection("3d", ("X", "Y", "E"), (-1, 1, 0, 3, 2, 9))
        result = apply_selection(context, region)
        self.assertTrue(result["crop_empty"])

    def test_nonuniform_coords_use_outward_rounding(self):
        context = _axis_integral_context()
        context["coords"]["E"] = np.asarray([0.0, 0.1, 0.4, 0.9, 1.6, 2.5, 3.6, 4.9])
        # Bounds fall strictly inside sample gaps on both ends.
        region = CropSelection("2d", ("Y", "E"), (0.0, 3.0, 0.45, 1.5))
        result = apply_selection(context, region)
        # Outward rounding includes samples at 0.4, 0.9 and 1.6.
        self.assertEqual(result["data"].shape[1], 3)
        extent = result["slice_info"]["extent_override"]
        self.assertAlmostEqual(extent[2], 0.4)
        self.assertAlmostEqual(extent[3], 1.6)

    def test_descending_axis_selects_same_physical_range(self):
        context = _axis_integral_context()
        ascending = apply_selection(context, CropSelection("2d", ("Y", "E"), (0.0, 3.0, 3.0, 6.0)))
        flipped_context = dict(context)
        flipped_context["coords"] = dict(context["coords"], E=context["coords"]["E"][::-1])
        flipped_context["data"] = context["data"][:, ::-1]
        descending = apply_selection(flipped_context, CropSelection("2d", ("Y", "E"), (0.0, 3.0, 3.0, 6.0)))
        # Same physical samples, kept in the page's own (descending) axis order.
        np.testing.assert_array_equal(descending["data"], ascending["data"][:, ::-1])
        extent = descending["slice_info"]["extent_override"]
        self.assertGreater(extent[3], 0)  # y extent records the page axis direction
        self.assertGreater(extent[2], extent[3])

    def test_all_nan_grid_marks_empty(self):
        context = _axis_integral_context()
        context["data"] = np.full_like(context["data"], np.nan)
        result = apply_selection(context, CropSelection("2d", ("Y", "E"), (0.0, 3.0, 2.0, 9.0)))
        self.assertTrue(result["crop_empty"])

    def test_single_pixel_2d_defaults_and_crop(self):
        context = _axis_integral_context()
        context["data"] = context["data"][:1, :1]
        context["plot_logical_bounds"] = {"x_low": 0, "x_up": 0, "y_low": 0, "y_up": 0}
        selection = selection_for_context(context)
        self.assertIsNotNone(selection)
        result = apply_selection(context, selection)
        self.assertFalse(result.get("crop_empty"))
        self.assertEqual(result["data"].shape, (1, 1))

    def test_curve_middle_removal_leaves_nan_gap_without_new_points(self):
        context = {
            "view": "1d",
            "x_data": np.arange(10.0),
            "y_data": np.arange(10.0) ** 2,
            "xlabel": "Energy (eV)",
        }
        # y range keeps only y in [4, 25] -> x 2..5 survive, gaps appear.
        selection = CropSelection("1d", ("Energy (eV)", "Intensity (a.u.)"), (1.0, 8.0, 4.0, 25.0))
        result = apply_selection(context, selection)
        self.assertEqual(len(result["x_data"]), 8)  # x 1..8 only, no interpolation
        np.testing.assert_array_equal(result["x_data"], np.arange(1.0, 9.0))
        self.assertTrue(np.isnan(result["y_data"][0]))      # y=1 < 4
        self.assertTrue(np.isnan(result["y_data"][5:]).all())  # y=36,49,64 > 25
        self.assertTrue(np.isfinite(result["y_data"][1:5]).all())  # y=4,9,16,25

    def test_waterfall_keeps_slots_offsets_and_masks_raw(self):
        curves = np.arange(20, dtype=np.float64).reshape(4, 5) + 1.0
        context = {
            "view": "waterfall",
            "curves": curves.copy(),
            "raw_curves": curves.copy() * 10,
            "energy_axis": np.arange(5.0),
            "k_values": np.arange(4.0),
            "offset_step": 2.0,
            "xlabel": "Intensity (normalized, arb. u.)",
            "ylabel": "Energy (eV)",
        }
        offsets = waterfall_offsets(context)
        np.testing.assert_allclose(offsets, [0.0, 2.0, 4.0, 6.0])
        # x window only covers the first two offset slots at low energy.
        selection = CropSelection("waterfall", ("Intensity (normalized, arb. u.)", "Energy (eV)"), (0.0, 3.5, 0.0, 2.0))
        result = apply_selection(context, selection)
        self.assertEqual(result["curves"].shape, (4, 3))  # energy 0..2 kept
        np.testing.assert_allclose(result["curve_offsets"], offsets)
        # Slots whose displayed x falls outside are fully masked but kept.
        self.assertFalse(np.any(np.isfinite(result["curves"][3])))
        mask_finite = np.isfinite(result["curves"])
        np.testing.assert_array_equal(np.isfinite(result["raw_curves"]), mask_finite)

    def test_waterfall_explicit_offsets_win_over_step(self):
        context = {
            "view": "waterfall",
            "curves": np.ones((3, 4)),
            "offset_step": 9.9,
            "curve_offsets": np.asarray([0.5, 1.5, 4.0]),
        }
        np.testing.assert_allclose(waterfall_offsets(context), [0.5, 1.5, 4.0])

    def test_e_flip_crop_matches_visible_rectangle(self):
        context = _axis_integral_context()
        e = context["coords"]["E"]
        yl, yh = 3.0, 6.0
        cropped = apply_selection(context, CropSelection("2d", ("Y", "E"), (0.0, 3.0, yl, yh), e_flip=True))
        # 翻转只镜像画面：选区里的 E 读数直接对应同一批采样，不改变映射。
        e_idx = np.where((e >= yl - 1e-9) & (e <= yh + 1e-9))[0]
        np.testing.assert_array_equal(cropped["data"], context["data"][:, e_idx])

    def test_export_axes_match_cropped_sample(self):
        context = _grid_context()
        region = CropSelection("3d", ("X", "Y", "E"), (-0.5, 0.5, 1.0, 2.0, 3.0, 7.0))
        cropped = apply_selection(context, region)
        payload = export_cropped_context(cropped)
        self.assertEqual(
            payload["sample"].shape,
            (len(payload["kx"]), len(payload["ky"]), len(payload["E"])),
        )
        np.testing.assert_allclose(payload["crop_range"], region.bounds)


class DerivativePropagationTests(unittest.TestCase):
    def test_collapsed_home_crop_recovers_slice_and_keeps_tail(self):
        regions = [
            CropSelection("3d", ("X", "Y", "E"), (-1.0, 1.0, 0.0, 3.0, 4.0, 4.0)).to_dict(),
            CropSelection("2d", ("X", "Y"), (-0.5, 0.5, 1.0, 2.0)).to_dict(),
        ]
        spec = AnalysisPageSpec("crop-page", "裁剪", "home", "system",
                                params={"crop_regions": regions, "home_slice_info": None})
        analyzer = _stub_analyzer(spec)
        analyzer.current_render_context = {
            "view": "2d",
            "slice_info": {"axis": 2, "index": 4},
        }
        # Collapsed axis 2 (E) contains no energy axis in the 2D view -> the
        # builder must refuse exactly like the legacy transient slice path.
        self.assertIsNone(analyzer._build_second_derivative_spec())
        analyzer._show_message.assert_called_once()

        analyzer.current_render_context = {
            "view": "2d",
            "slice_info": {"axis": 0, "index": 2},
        }
        result = analyzer._build_second_derivative_spec()
        self.assertIsNotNone(result)
        self.assertEqual(result.params["source_view"], "2d")
        self.assertEqual(result.params["slice_axis"], 0)
        self.assertEqual(result.params["slice_index"], 2)
        self.assertEqual(result.params["derivative_axis"], 2)
        frozen_regions = result.params["derivative_source"]["params"]["crop_regions"]
        self.assertEqual(len(frozen_regions), 2)
        self.assertEqual(frozen_regions[-1]["view"], "2d")

    def test_cropped_transient_slice_keeps_full_2d_chain(self):
        regions = [CropSelection("2d", ("Y", "E"), (0.0, 2.0, 3.0, 6.0)).to_dict()]
        spec = AnalysisPageSpec("crop-page", "裁剪", "home", "system",
                                params={"crop_regions": regions,
                                        "home_slice_info": {"axis": 0, "index": 1}})
        analyzer = _stub_analyzer(spec)
        analyzer.home_slice_info = {"axis": 0, "index": 1}
        analyzer.current_render_context = {
            "view": "2d",
            "slice_info": {"axis": 0, "index": 1},
        }
        result = analyzer._build_second_derivative_spec()
        self.assertIsNotNone(result)
        self.assertEqual(result.params["slice_axis"], 0)
        self.assertEqual(len(result.params["derivative_source"]["params"]["crop_regions"]), 1)

    def test_uncropped_home_keeps_legacy_3d_derivative(self):
        spec = AnalysisPageSpec("home", "原始视图", "home", "system", params={})
        analyzer = _stub_analyzer(spec)
        analyzer._get_display_state_for_spec = lambda _spec: (
            np.zeros((2, 2, 2, 1)),
            {"X": np.arange(2.0), "Y": np.arange(2.0), "E": np.arange(2.0)},
        )
        result = analyzer._build_second_derivative_spec()
        self.assertIsNotNone(result)
        self.assertEqual(result.params["source_view"], "3d")
        self.assertNotIn("crop_regions", result.params)

    def test_time_interval_home_derivative_propagates_regions(self):
        regions = [CropSelection("3d", ("X", "Y", "E"), (-1.0, 1.0, 0.0, 3.0, 2.0, 8.0)).to_dict()]
        spec = AnalysisPageSpec(
            "home", "原始视图", "home", "system",
            params={
                "time_interval": AxisInterval.from_indices(
                    np.arange(3.0), 0, 2, axis_key="delay"
                ).as_dict(),
                "crop_regions": regions,
            },
        )
        analyzer = _stub_analyzer(spec)
        analyzer._get_display_state_for_spec = lambda _spec: (
            np.zeros((2, 2, 2, 1)),
            {"X": np.arange(2.0), "Y": np.arange(2.0), "E": np.arange(2.0)},
        )
        result = analyzer._build_second_derivative_spec()
        self.assertIsNotNone(result)
        self.assertEqual(result.params["time_interval"]["low"], 0.0)
        self.assertEqual(result.params["time_interval"]["up"], 2.0)
        self.assertNotIn("source_mode", result.params)
        frozen_regions = result.params["derivative_source"]["params"]["crop_regions"]
        self.assertEqual(len(frozen_regions), 1)
        # Deep copy: mutating the source chain must not leak into the child.
        spec.params["crop_regions"][0]["bounds"] = (0, 0, 0, 0, 0, 0)
        self.assertNotEqual(frozen_regions[0]["bounds"], (0, 0, 0, 0, 0, 0))

    def test_axis_integral_derivative_uses_final_rect_without_regions(self):
        spec = AnalysisPageSpec(
            "aic", "裁剪", "axis_integral_crop", "data_process",
            params={
                "axis_index": 0, "low": 1, "up": 3, "mid": 2,
                "source_mode": "frame", "source_t_index": 0,
                "source_t_low": 0, "source_t_up": 2,
                "crop_k_low": 1, "crop_k_up": 4, "crop_e_low": 2, "crop_e_up": 6,
                "crop_regions": [CropSelection("2d", ("Y", "E"), (0.0, 2.0, 3.0, 6.0)).to_dict()],
                "crop_base_rect": None,
            },
        )
        analyzer = _stub_analyzer(spec)
        result = analyzer._build_second_derivative_spec()
        self.assertIsNotNone(result)
        # crop_k/e metadata carries the final rect; the complete display chain
        # lives in derivative_source instead of being duplicated at the top level.
        self.assertEqual(result.params["crop_k_low"], 1)
        self.assertEqual(result.params["crop_e_up"], 6)
        self.assertNotIn("crop_regions", result.params)


class CropTimeFrameTests(unittest.TestCase):
    def _analyzer(self, spec):
        analyzer = _stub_analyzer(spec)
        # Exercise the real state persistence and numerical rendering paths.
        del analyzer._persist_axis_integral_page_state
        analyzer._persist_axis_interval_state = lambda _spec: None
        analyzer._syncing_controls = False
        analyzer.rotation_angle = 0.0
        analyzer._axis_prefix_cache = None
        analyzer._rotation_cache = {}
        analyzer.shared_denoise_version = 0
        analyzer._get_spec_denoise_methods = lambda _spec: []
        analyzer.request_refresh = Mock()
        frame = np.arange(4 * 5 * 6, dtype=np.float32).reshape(4, 5, 6)
        raw_data = np.stack([frame, frame * 3, frame * 7], axis=-1)
        coords = {"X": np.arange(4.0), "Y": np.arange(5.0),
                  "E": np.arange(6.0), "delay": np.array([0.0, 0.4, 1.5])}
        analyzer.core.raw_data = raw_data
        analyzer.core.coords = coords
        analyzer._get_display_state_for_spec = lambda _spec: (raw_data, coords)
        return analyzer

    def _spec(self, *, time_range=(0, 0), regions=True):
        low, up = time_range
        params = {
            "axis_index": 0, "low": 1, "up": 2, "mid": 1,
            "time_interval": AxisInterval.from_indices(
                np.array([0.0, 0.4, 1.5]), low, up, locked=low == up, axis_key="delay"
            ).as_dict(),
            "crop_k_low": 2, "crop_k_up": 3, "crop_e_low": 2, "crop_e_up": 4,
        }
        if regions:
            params["crop_base_rect"] = None
            params["crop_regions"] = [
                CropSelection("2d", ("Y", "E"), (1, 4, 1, 5)).to_dict(),
                CropSelection("2d", ("Y", "E"), (2, 3, 2, 4)).to_dict(),
            ]
        return AnalysisPageSpec("crop", "二次裁剪", "axis_integral_crop",
                                "data_process", params=params)

    def test_slider_changes_repeated_crop_data_and_export(self):
        spec = self._spec()
        source_params = copy.deepcopy(spec.params)
        analyzer = self._analyzer(spec)
        before = analyzer._compute_render_context(spec)
        analyzer.time_interval = AxisInterval.from_indices(
            analyzer.core.coords["delay"], 2, 2, locked=True, axis_key="delay"
        )

        analyzer.on_time_slider_changed(2)

        self.assertEqual(spec.params["time_interval"]["low"], 1.5)
        self.assertEqual(spec.params["time_interval"]["up"], 1.5)
        analyzer.request_refresh.assert_called_once_with(RefreshCause.DATA_SOURCE, interactive=True)
        after = analyzer._compute_render_context(spec)
        expected = analyzer.core.raw_data[1:3, 2:4, 2:5, 2].sum(axis=0)
        np.testing.assert_array_equal(after["data"], expected)
        self.assertFalse(np.array_equal(before["data"], after["data"]))
        self.assertEqual(after["plot_logical_bounds"], before["plot_logical_bounds"])
        self.assertEqual(spec.params["crop_regions"], source_params["crop_regions"])
        _, _, payload = analyzer._build_export_payload(spec, analyzer.core.raw_data, analyzer.core.coords)
        np.testing.assert_array_equal(payload["sample"], expected)
        np.testing.assert_array_equal(payload["source_t_index"], [2])
        np.testing.assert_allclose(payload["time"], [1.5])

    def test_crop_render_reads_page_time_interval_without_slider_signal(self):
        for regions in (False, True):
            with self.subTest(regions=regions):
                spec = self._spec(time_range=(1, 1), regions=regions)
                analyzer = self._analyzer(spec)
                context = analyzer._compute_render_context(spec)
                np.testing.assert_array_equal(
                    context["data"], analyzer.core.raw_data[1:3, 2:4, 2:5, 1].sum(axis=0))
                self.assertEqual(spec.params["time_interval"]["low"], 0.4)

    def test_inactive_crop_keeps_its_saved_frame(self):
        spec = self._spec()
        analyzer = self._analyzer(spec)
        analyzer.left_workspace.current_spec = lambda: AnalysisPageSpec("other", "其他", "home", "system")
        analyzer.timeline_bar.slider_time.value = lambda: 2
        context = analyzer._compute_render_context(spec)
        np.testing.assert_array_equal(
            context["data"], analyzer.core.raw_data[1:3, 2:4, 2:5, 0].sum(axis=0))
        self.assertEqual(spec.params["time_interval"]["low"], 0.0)

    def test_expanded_time_interval_sums_all_frames_on_the_same_crop_page(self):
        spec = self._spec(time_range=(0, 2))
        analyzer = self._analyzer(spec)
        context = analyzer._compute_render_context(spec)
        np.testing.assert_array_equal(
            context["data"], analyzer.core.raw_data[1:3, 2:4, 2:5, :].sum(axis=(0, 3)))
        self.assertEqual(spec.params["time_interval"]["up"], 1.5)
        self.assertNotIn("source_mode", spec.params)


class CroppedSliceIntensityTests(unittest.TestCase):
    def _analyzer(self, spec, raw_data=None, coords=None):
        analyzer = _stub_analyzer(spec)
        frame = np.arange(4 * 5 * 6, dtype=np.float32).reshape(4, 5, 6) + 1
        raw_data = (np.stack([frame, frame * 3, frame * 7], axis=-1)
                    if raw_data is None else raw_data)
        coords = coords or {"X": np.arange(4.0), "Y": np.arange(5.0),
                            "E": np.arange(6.0), "delay": np.array([0.0, 0.4, 1.5])}
        analyzer.core.raw_data = raw_data
        analyzer.core.coords = coords
        analyzer._get_display_state_for_spec = lambda _spec: (raw_data, coords)
        analyzer.rotation_angle = 0.0
        analyzer._axis_prefix_cache = None
        analyzer._rotation_cache = {}
        analyzer.shared_denoise_version = 0
        analyzer._get_spec_denoise_methods = lambda _spec: []
        analyzer.left_workspace.home_spec = lambda: spec
        analyzer._seed_control_state_for_spec = lambda result: setattr(result, "data_scope_id", spec.data_scope_id)
        # A stale 3D range must never override the active 2D crop.
        analyzer.clip_ranges = [0, 3, 0, 4, 0, 5]
        return analyzer

    def _axis_spec(self, axis=0, regions=True):
        keys = [key for i, key in enumerate(("X", "Y", "E")) if i != axis]
        params = {"axis_index": axis, "low": 1, "up": 2, "mid": 1,
                  "source_mode": "frame", "source_t_index": 0,
                  "crop_k_low": 2, "crop_k_up": 3, "crop_e_low": 2, "crop_e_up": 4}
        if regions:
            params.update(crop_base_rect=None, crop_regions=[
                CropSelection("2d", tuple(keys), (0, 3, 0, 4)).to_dict(),
                CropSelection("2d", tuple(keys), (1, 2, 1, 3)).to_dict(),
            ])
        return AnalysisPageSpec("source", "裁剪页", "axis_integral_crop", "data_process", params=params)

    def _assert_curve_and_export(self, analyzer, result, expected):
        raw_data, coords = analyzer._get_display_state_for_spec(result)
        context = analyzer._get_slice_dos_context(result, raw_data, coords)
        np.testing.assert_array_equal(context["y_data"], expected)
        np.testing.assert_array_equal(context["x_data"], coords["delay"])
        _, _, payload = analyzer._build_slice_dos_export_payload(result, raw_data, coords)
        np.testing.assert_allclose(payload["intensity"], expected)
        np.testing.assert_allclose(payload["time"], coords["delay"])

    def test_repeated_axis_crops_use_only_retained_samples_for_all_axes(self):
        for axis in range(3):
            with self.subTest(axis=axis):
                source = self._axis_spec(axis)
                analyzer = self._analyzer(source)
                analyzer.clip_ranges = None
                result = analyzer._build_slice_dos_spec()
                self.assertEqual(result.source_page_id, source.page_id)
                slices = [slice(1, 3), slice(1, 4)]
                slices.insert(axis, slice(1, 3))
                expected = analyzer.core.raw_data[(*slices, slice(None))].sum(axis=(0, 1, 2))
                self._assert_curve_and_export(analyzer, result, expected)

    def test_legacy_rectangle_uses_its_own_range(self):
        analyzer = self._analyzer(self._axis_spec(regions=False))
        result = analyzer._build_slice_dos_spec()
        expected = analyzer.core.raw_data[1:3, 2:4, 2:5, :].sum(axis=(0, 1, 2))
        self._assert_curve_and_export(analyzer, result, expected)

    def test_create_action_accepts_2d_crop_without_old_3d_clip(self):
        source = self._axis_spec()
        analyzer = self._analyzer(source)
        analyzer.clip_ranges = None
        analyzer.left_workspace.page_by_id = lambda page_id: source if page_id == source.page_id else None
        analyzer.left_workspace.activate_page = lambda page_id: None
        analyzer.left_workspace.add_page = Mock()
        analyzer._on_page_create_requested(source.page_id, "builtin:slice_dos")
        result = analyzer.left_workspace.add_page.call_args.args[0]
        expected = analyzer.core.raw_data[1:3, 1:3, 1:4, :].sum(axis=(0, 1, 2))
        self._assert_curve_and_export(analyzer, result, expected)
        analyzer._show_message.assert_not_called()

    def test_empty_crop_cannot_fall_back_to_old_3d_range(self):
        source = self._axis_spec()
        source.params["crop_regions"] = [CropSelection(
            "2d", ("Y", "E"), (100, 200, 100, 200)).to_dict()]
        analyzer = self._analyzer(source)
        self.assertIsNone(analyzer._build_slice_dos_spec())
        analyzer._show_message.assert_called_once()

    def test_time_integrated_source_uses_frozen_spatial_region_per_delay(self):
        source = self._axis_spec()
        source.params.update(source_mode="time_integral", source_t_low=0, source_t_up=1)
        analyzer = self._analyzer(source)
        result = analyzer._build_slice_dos_spec()
        expected = analyzer.core.raw_data[1:3, 1:3, 1:4, :].sum(axis=(0, 1, 2))
        self._assert_curve_and_export(analyzer, result, expected)

    def test_rotated_source_matches_visible_crop_at_each_delay(self):
        source = self._axis_spec()
        analyzer = self._analyzer(source)
        analyzer.rotation_angle = 30.0
        analyzer.backend_manager = SimpleNamespace(cpu=SimpleNamespace(
            rotate_volume=lambda frame, _angle: np.roll(frame, 1, axis=0)))
        result = analyzer._build_slice_dos_spec()
        expected = []
        for t in range(3):
            source.params["source_t_index"] = t
            expected.append(analyzer._compute_render_context(source)["data"].sum())
        self._assert_curve_and_export(analyzer, result, expected)

    def test_home_collapse_then_repeated_crop(self):
        source = AnalysisPageSpec("source", "切片裁剪", "home", "system", params={"crop_regions": [
            CropSelection("3d", ("X", "Y", "E"), (0, 3, 0, 4, 2, 2)).to_dict(),
            CropSelection("2d", ("X", "Y"), (0, 3, 1, 4)).to_dict(),
            CropSelection("2d", ("X", "Y"), (1, 2, 2, 3)).to_dict(),
        ]})
        analyzer = self._analyzer(source)
        result = analyzer._build_slice_dos_spec()
        expected = analyzer.core.raw_data[1:3, 2:4, 2, :].sum(axis=(0, 1))
        self._assert_curve_and_export(analyzer, result, expected)

    def test_direct_home_slice_preserves_single_layer(self):
        source = AnalysisPageSpec("source", "切片", "home", "system", params={"crop_regions": [
            CropSelection("2d", ("Y", "E"), (1, 3, 2, 4)).to_dict(),
        ]})
        analyzer = self._analyzer(source)
        analyzer.home_slice_info = {"axis": 0, "index": 2}
        result = analyzer._build_slice_dos_spec()
        expected = analyzer.core.raw_data[2, 1:4, 2:5, :].sum(axis=(0, 1))
        self._assert_curve_and_export(analyzer, result, expected)

    def test_source_edits_and_frame_changes_do_not_change_saved_region(self):
        source = self._axis_spec()
        analyzer = self._analyzer(source)
        result = analyzer._build_slice_dos_spec()
        expected = analyzer.core.raw_data[1:3, 1:3, 1:4, :].sum(axis=(0, 1, 2))
        source.params["low"] = 0
        source.params["crop_regions"].clear()
        analyzer.timeline_bar.slider_time.value = lambda: 2
        analyzer.home_slice_info = {"axis": 2, "index": 5}
        analyzer.clip_ranges = [0, 0, 0, 0, 0, 0]
        self._assert_curve_and_export(analyzer, result, expected)

    def test_nonuniform_descending_axes_and_energy_flip_match_each_2d_frame(self):
        source = self._axis_spec()
        source.params["crop_regions"] = [CropSelection(
            "2d", ("Y", "E"), (0.4, 2.8, 0.3, 2.0), True).to_dict()]
        coords = {"X": np.arange(4.0), "Y": np.array([4, 3, 1, 0, -2]),
                  "E": np.array([0, 0.2, 0.6, 1.1, 2.2, 4]), "delay": np.arange(3.0)}
        analyzer = self._analyzer(source, coords=coords)
        result = analyzer._build_slice_dos_spec()
        expected = []
        for t in range(3):
            source.params["source_t_index"] = t
            expected.append(analyzer._compute_render_context(source)["data"].sum())
        self._assert_curve_and_export(analyzer, result, expected)

    def test_roi_scope_is_preserved_and_outside_values_never_contribute(self):
        source = self._axis_spec()
        source.data_scope_id = "roi-1"
        full = self._analyzer(source).core.raw_data
        descriptor = DataScopeDescriptor("roi-1", full.shape, (1, 2, 2, 4, 2, 5))
        raw_data = ScopedDataVolume(descriptor, descriptor.extract(full))
        analyzer = self._analyzer(source, raw_data=raw_data)
        result = analyzer._build_slice_dos_spec()
        self.assertEqual(result.data_scope_id, "roi-1")
        expected = full[1:3, 2:3, 2:4, :].sum(axis=(0, 1, 2))
        self._assert_curve_and_export(analyzer, result, expected)

    def test_erased_samples_do_not_contribute(self):
        source = self._axis_spec()
        source.params["crop_regions"].append(CropSelection(
            "2d", ("Y", "E"), (1, 2, 1, 2), operation="erase").to_dict())
        analyzer = self._analyzer(source)
        result = analyzer._build_slice_dos_spec()
        expected = analyzer.core.raw_data[1:3, 1:3, 3, :].sum(axis=(0, 1))
        self._assert_curve_and_export(analyzer, result, expected)

    def test_existing_3d_range_and_legacy_results_remain_supported(self):
        source = AnalysisPageSpec("home", "体数据", "home", "system")
        analyzer = self._analyzer(source)
        analyzer.clip_ranges = [1, 2, 2, 3, 2, 4]
        result = analyzer._build_slice_dos_spec()
        self.assertNotIn("slice_source", result.params)
        expected = analyzer.core.raw_data[1:3, 2:4, 2:5, :].sum(axis=(0, 1, 2))
        self._assert_curve_and_export(analyzer, result, expected)


class CropExportMetadataTests(unittest.TestCase):
    def _analyzer_for_export(self, spec):
        analyzer = _stub_analyzer(spec)
        analyzer._is_current_page = lambda _spec: True
        return analyzer

    def test_axis_integral_crop_metadata(self):
        spec = AnalysisPageSpec(
            "aic", "裁剪", "axis_integral_crop", "data_process",
            params={
                "axis_index": 0, "low": 1, "up": 3, "mid": 2,
                "time_interval": AxisInterval.from_indices(
                    np.asarray([0.5, 1.5, 2.5]), 0, 2, axis_key="delay"
                ).as_dict(),
                "crop_regions": [CropSelection("2d", ("Y", "E"), (0.0, 2.0, 3.0, 6.0)).to_dict()],
            },
        )
        analyzer = self._analyzer_for_export(spec)
        context = {"integral_params": {"axis_index": 0, "low": 1, "up": 3, "mid": 2}}
        coords = {"delay": np.asarray([0.5, 1.5, 2.5])}
        metadata = analyzer._crop_export_metadata(spec, context, coords)
        self.assertEqual(str(metadata["integrated_axis"][0]), "X")
        np.testing.assert_allclose(metadata["integrated_range"], [1.0, 3.0])
        np.testing.assert_allclose(metadata["integrated_center"], [2.0])
        np.testing.assert_allclose(metadata["source_t_range"], [0.5, 2.5])

    def test_derivative_metadata_keeps_axis_and_frame_time(self):
        spec = AnalysisPageSpec(
            "sd", "二阶导", "second_derivative", "data_process",
            params={"source_view": "3d", "derivative_axis": 2,
                    "time_interval": AxisInterval.from_indices(
                        np.asarray([0.5, 1.5, 2.5]), 1, 1, locked=True, axis_key="delay"
                    ).as_dict(),
                    "crop_regions": [CropSelection("3d", ("X", "Y", "E"), (0, 1, 0, 1, 0, 1)).to_dict()]},
        )
        analyzer = self._analyzer_for_export(spec)
        context = {"derivative_axis": 2}
        coords = {"delay": np.asarray([0.5, 1.5, 2.5])}
        metadata = analyzer._crop_export_metadata(spec, context, coords)
        self.assertEqual(str(metadata["derivative_axis"][0]), "E")
        np.testing.assert_allclose(metadata["time"], [1.5])

    def test_edc_metadata_keeps_spatial_ranges(self):
        spec = AnalysisPageSpec(
            "edc", "EDC", "edc_curve", "data_process",
            params={"source_mode": "frame", "source_t_index": 0,
                    "crop_regions": [CropSelection("1d", ("Energy (eV)", "I"), (0, 1, 0, 1)).to_dict()]},
        )
        analyzer = self._analyzer_for_export(spec)
        context = {"kx_range": (-0.5, 0.5), "ky_range": (1.0, 2.0), "source_mode": "frame"}
        metadata = analyzer._crop_export_metadata(spec, context, {"delay": np.arange(2.0)})
        np.testing.assert_allclose(metadata["kx_range"], [-0.5, 0.5])
        np.testing.assert_allclose(metadata["ky_range"], [1.0, 2.0])

    def test_slice_dos_time_axis_is_not_overwritten(self):
        spec = AnalysisPageSpec(
            "dos", "DOS", "slice_dos", "data_process",
            params={"clip_ranges": [0, 1, 0, 1, 0, 1],
                    "crop_regions": [CropSelection("1d", ("Delay (ps)", "I"), (0, 1, 0, 1)).to_dict()]},
        )
        analyzer = self._analyzer_for_export(spec)
        # The 1D context's x axis is the delay axis: no scalar frame time.
        context = {"view": "1d", "xlabel": "Delay (ps)"}
        metadata = analyzer._crop_export_metadata(spec, context, {"delay": np.arange(4.0)})
        self.assertNotIn("time", metadata)
        # An energy-axis 1D page (EDC/energy DOS) still gets the frame time.
        context_e = {"view": "1d", "xlabel": "Energy (eV)"}
        metadata_e = analyzer._crop_export_metadata(spec, context_e, {"delay": np.arange(4.0)})
        self.assertIn("time", metadata_e)

    def test_export_payload_merges_metadata_and_refuses_empty(self):
        region = CropSelection("2d", ("Y", "E"), (0.0, 2.0, 3.0, 6.0))
        spec = AnalysisPageSpec(
            "aic", "裁剪页", "axis_integral_crop", "data_process",
            params={
                "axis_index": 0, "low": 1, "up": 3, "mid": 2,
                "source_mode": "frame", "source_t_index": 1,
                "crop_regions": [region.to_dict()],
            },
        )
        analyzer = self._analyzer_for_export(spec)
        analyzer._compute_render_context = lambda _spec: apply_selection(_axis_integral_context(), region)
        payload = analyzer._build_export_payload(spec, None, {"delay": np.arange(3.0)})
        self.assertIsNotNone(payload)
        _, name, export_data = payload
        self.assertTrue(name.endswith(".mat"))
        self.assertIn("integrated_axis", export_data)
        self.assertIn("crop_range", export_data)
        self.assertEqual(
            export_data["sample"].shape,
            (len(export_data["ky"]), len(export_data["E"])),
        )

        analyzer._compute_render_context = lambda _spec: dict(
            apply_selection(_axis_integral_context(), region), crop_empty=True
        )
        self.assertIsNone(analyzer._build_export_payload(spec, None, {"delay": np.arange(3.0)}))


class _FakeCamera:
    """父视图相机的最小替身：只提供快照读取与平行投影字段。"""

    def __init__(self):
        self.position = (10.0, 20.0, 30.0)
        self.focal_point = (1.0, 2.0, 3.0)
        self.up = (0.0, 0.0, 1.0)
        self._parallel = True
        self._scale = 5.0

    def GetParallelProjection(self):
        return self._parallel

    def SetParallelProjection(self, value):
        self._parallel = bool(value)

    def GetParallelScale(self):
        return self._scale

    def SetParallelScale(self, value):
        self._scale = float(value)


class OnCutTests(unittest.TestCase):
    """CropInteractionMixin.on_cut with a stubbed analyzer surface."""

    def _make_analyzer(self, spec, context, selection):
        analyzer = My3DAnalyzer.__new__(My3DAnalyzer)
        analyzer.left_workspace = SimpleNamespace(
            current_spec=lambda: spec,
            add_page=Mock(side_effect=lambda new_spec: setattr(analyzer, "added", new_spec)),
        )
        analyzer.added = None
        analyzer.crop_controller = SimpleNamespace(
            enabled=True,
            selection=selection,
            popup=SimpleNamespace(hide=Mock(), set_error=Mock()),
        )
        analyzer._render_exact_ready = True
        analyzer._compute_render_context = lambda _spec: context
        analyzer._persist_active_page_state = lambda: None
        analyzer._make_unique_page_title = lambda title: title
        analyzer._make_page_id = Mock(side_effect=["child1", "child2", "child3"])
        analyzer.rotation_angle = 0.0
        analyzer.errors = []
        if context.get("view") == "3d":
            analyzer.core = AnalyzerCore()
            analyzer.core.coords = context["coords"]
            analyzer.core.raw_data = context["data"]
            analyzer.original_raw_data = np.asarray(context["data"])[..., None]
            analyzer.global_denoise_methods = {}
            analyzer._validate_denoise_for_descriptor = Mock()
            analyzer._register_roi_scope = Mock()
        return analyzer

    def test_child_params_are_independent_deepcopy(self):
        context = _axis_integral_context()
        selection = CropSelection("2d", ("Y", "E"), (0.0, 2.0, 3.0, 6.0))
        spec = AnalysisPageSpec(
            "axis", "X积分", "axis_integral", "data_process",
            params={"axis_index": 0, "low": 1, "up": 3, "mid": 2,
                    "source_mode": "frame", "source_t_index": 0,
                    "source_t_low": 0, "source_t_up": 2},
        )
        analyzer = self._make_analyzer(spec, context, selection)
        analyzer.on_cut()
        child = analyzer.added
        self.assertIsNotNone(child)
        self.assertEqual(child.page_kind, "axis_integral_crop")
        self.assertEqual(child.source_page_id, "axis")
        self.assertEqual(len(child.params["crop_regions"]), 1)
        self.assertIn("crop_base_rect", child.params)
        self.assertIsNone(child.params["crop_base_rect"])
        # Deep-copy independence in both directions.
        spec.params["low"] = 99
        self.assertEqual(child.params["low"], 1)
        child.params["mid"] = 42
        self.assertEqual(spec.params["mid"], 2)

    def test_repeated_crop_appends_chain_and_keeps_base_rect(self):
        context = _axis_integral_context()
        first = CropSelection("2d", ("Y", "E"), (0.0, 2.5, 3.0, 7.0))
        spec = AnalysisPageSpec(
            "axis", "X积分", "axis_integral", "data_process",
            params={"axis_index": 0, "low": 1, "up": 3, "mid": 2,
                    "source_mode": "frame", "source_t_index": 0,
                    "source_t_low": 0, "source_t_up": 2},
        )
        analyzer = self._make_analyzer(spec, context, first)
        analyzer.on_cut()
        child = analyzer.added
        base_rect = {"x_low": 0, "x_up": 2, "y_low": 1, "y_up": 5}
        child.params["crop_base_rect"] = base_rect

        # Second crop from the cropped page.
        analyzer2 = self._make_analyzer(
            child, apply_selection(context, first),
            CropSelection("2d", ("Y", "E"), (0.5, 2.0, 4.0, 6.0)),
        )
        analyzer2._make_page_id = Mock(side_effect=["grandchild"])
        analyzer2.on_cut()
        grandchild = analyzer2.added
        self.assertIsNotNone(grandchild)
        self.assertEqual(len(grandchild.params["crop_regions"]), 2)
        self.assertEqual(grandchild.params["crop_base_rect"], base_rect)

    def test_empty_crop_shows_error_and_adds_no_page(self):
        context = _axis_integral_context()
        # Outside the data range -> no samples -> crop_empty.
        selection = CropSelection("2d", ("Y", "E"), (100.0, 200.0, 3.0, 6.0))
        spec = AnalysisPageSpec("axis", "X积分", "axis_integral", "data_process",
                                params={"axis_index": 0, "low": 1, "up": 3})
        analyzer = self._make_analyzer(spec, context, selection)
        analyzer.on_cut()
        self.assertIsNone(analyzer.added)
        analyzer.crop_controller.popup.set_error.assert_called_once()

    def test_home_volume_crop_uses_rotated_history_and_inherits_source_scope(self):
        context = _grid_context()
        selection = CropSelection("3d", ("X", "Y", "E"), (-1.0, 0.5, 0.5, 2.5, 3.0, 8.0))
        spec = AnalysisPageSpec(
            "home", "原始视图", "home", "system", params={}, data_scope_id="roi-parent"
        )
        analyzer = self._make_analyzer(spec, context, selection)
        analyzer.rotation_angle = 15.0
        analyzer.on_cut()
        child = analyzer.added
        self.assertIsNotNone(child)
        self.assertEqual(child.source_page_id, spec.page_id)
        self.assertEqual(child.data_scope_id, "roi-parent")
        analyzer._register_roi_scope.assert_not_called()
        analyzer._validate_denoise_for_descriptor.assert_called_once()
        region = child.params["crop_regions"][0]
        self.assertEqual(region["rotation_angle"], 15.0)
        self.assertEqual(len(region["logical_bounds"]), 6)
        self.assertNotIn("clip_ranges", child.params)
        self.assertTrue(child.params["local_crop_denoise"])

    def test_home_volume_crop_records_the_source_view_for_the_migration(self):
        """3D 裁剪建页时除单视图退场载荷外，还要落下来源视图的迁移载荷。"""
        context = _grid_context()
        selection = CropSelection("3d", ("X", "Y", "E"), (-1.0, 0.5, 0.5, 2.5, 3.0, 8.0))
        spec = AnalysisPageSpec("home", "原始视图", "home", "system", params={})
        analyzer = self._make_analyzer(spec, context, selection)
        analyzer.__dict__["_active_surfaces"] = SimpleNamespace(view_id="v1")
        # 裸 __new__ 桩没有构造 QWidget：这里只验证载荷，兜底刷新不参与。
        analyzer.global_refresh = lambda: None

        analyzer.on_cut()

        child = analyzer.added
        self.assertIsNotNone(child)
        payload = analyzer.__dict__["_pending_volume_migration"]
        self.assertEqual(payload["page_id"], child.page_id)
        self.assertEqual(payload["source_view_id"], "v1")
        self.assertIs(payload["context"], context)
        self.assertIs(payload["other"]["data"], context["data"])
        self.assertEqual(payload["cmap"], "magma")
        # 单视图退场载荷照旧存在，供放大模式 / 旧插件降级。
        transition = analyzer.__dict__["_pending_volume_transition"]
        self.assertEqual(transition["kind"], "exit")
        self.assertEqual(transition["page_id"], child.page_id)

    def test_home_volume_roi_registers_scope_without_regions(self):
        context = _grid_context()
        selection = CropSelection("3d", ("X", "Y", "E"), (-1.0, 0.5, 0.5, 2.5, 3.0, 8.0))
        spec = AnalysisPageSpec("home", "原始视图", "home", "system", params={})
        analyzer = self._make_analyzer(spec, context, selection)
        analyzer.original_raw_data = np.zeros((6, 7, 8, 1), dtype=np.float32)
        analyzer.global_denoise_methods = {}
        analyzer._validate_denoise_for_descriptor = lambda *a: None
        descriptor = SimpleNamespace(scope_id="roi-1", label="ROI #1")
        analyzer._register_roi_scope = lambda bounds: descriptor
        calls = []
        analyzer._invalidate_denoise_dependents = lambda: calls.append("invalidate")
        analyzer._invalidate_scope_render_state = Mock()
        analyzer._request_scope_denoise_if_needed = lambda _spec: calls.append("denoise")
        analyzer.global_refresh = lambda: calls.append("refresh")
        analyzer.left_workspace.add_page = lambda new_spec: (
            calls.append("publish"), setattr(analyzer, "added", new_spec)
        )[-1]
        analyzer.on_cut()
        child = analyzer.added
        self.assertIsNotNone(child)
        self.assertEqual(child.page_kind, "home")
        self.assertEqual(child.data_scope_id, "roi-1")
        self.assertNotIn("crop_regions", child.params)
        self.assertNotIn("local_crop_denoise", child.params)
        self.assertEqual(child.params["clip_ranges"], list(child.params["precise_logical_bounds"]))
        # 缓存失效必须发生在新页进工作区之前；父视图的体渲染会话不能被清。
        self.assertEqual(calls[:2], ["invalidate", "publish"])
        analyzer._invalidate_scope_render_state.assert_not_called()
        # 旧单视图 add_page 替身不会重新激活页面，保留一次兜底刷新。
        self.assertEqual(calls[2:], ["denoise", "refresh"])

    def test_home_volume_roi_skips_the_follow_up_refresh_when_the_page_is_active(self):
        context = _grid_context()
        selection = CropSelection("3d", ("X", "Y", "E"), (-1.0, 0.5, 0.5, 2.5, 3.0, 8.0))
        spec = AnalysisPageSpec("home", "原始视图", "home", "system", params={})
        analyzer = self._make_analyzer(spec, context, selection)
        analyzer.original_raw_data = np.zeros((6, 7, 8, 1), dtype=np.float32)
        analyzer.global_denoise_methods = {}
        analyzer._validate_denoise_for_descriptor = lambda *a: None
        analyzer._register_roi_scope = lambda bounds: SimpleNamespace(scope_id="roi-1", label="ROI #1")
        calls = []
        analyzer._invalidate_denoise_dependents = lambda: calls.append("invalidate")
        analyzer._invalidate_scope_render_state = Mock()
        analyzer._request_scope_denoise_if_needed = Mock()
        analyzer.global_refresh = Mock()

        def publish(new_spec):
            # 真实宿主：add_result_page 会开新视图并激活页面。
            analyzer.left_workspace = SimpleNamespace(current_spec=lambda: new_spec)
            analyzer.added = new_spec
            calls.append("publish")
            return "view-1"

        analyzer._publish_result_page = publish
        analyzer.on_cut()

        self.assertIsNotNone(analyzer.added)
        self.assertEqual(calls, ["invalidate", "publish"])
        analyzer._request_scope_denoise_if_needed.assert_not_called()
        analyzer.global_refresh.assert_not_called()
        analyzer._invalidate_scope_render_state.assert_not_called()

    def test_3d_result_records_the_parent_camera_for_first_frame_inheritance(self):
        context = _grid_context()
        selection = CropSelection("3d", ("X", "Y", "E"), (-1.0, 0.5, 0.5, 2.5, 3.0, 8.0))
        spec = AnalysisPageSpec("home", "原始视图", "home", "system", params={})
        spec.params["inherit_camera_from"] = {"position": (9.0, 9.0, 9.0)}
        analyzer = self._make_analyzer(spec, context, selection)
        analyzer.original_raw_data = np.zeros((6, 7, 8, 1), dtype=np.float32)
        analyzer.global_denoise_methods = {}
        analyzer._validate_denoise_for_descriptor = lambda *a: None
        analyzer._register_roi_scope = lambda bounds: SimpleNamespace(scope_id="roi-1", label="ROI #1")
        analyzer._invalidate_denoise_dependents = lambda: None
        analyzer._request_scope_denoise_if_needed = lambda _spec: None
        analyzer.global_refresh = lambda: None
        camera = _FakeCamera()
        analyzer.plotter = SimpleNamespace(camera=camera)
        analyzer.__dict__["_camera_e_flip_applied"] = True

        analyzer.on_cut()

        child = analyzer.added
        snapshot = child.params["inherit_camera_from"]
        # 来源页残留的旧快照被覆盖，记录的是父视图此刻的真实姿态。
        self.assertEqual(snapshot["position"], camera.position)
        self.assertEqual(snapshot["focal_point"], camera.focal_point)
        self.assertEqual(snapshot["view_up"], camera.up)
        self.assertTrue(snapshot["parallel_projection"])
        self.assertEqual(snapshot["parallel_scale"], 5.0)
        self.assertTrue(snapshot["e_flip_applied"])
        self.assertEqual(snapshot["bounds"], render_bounds_signature(context))


if __name__ == "__main__":
    unittest.main()
