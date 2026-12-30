"""曲线裁剪在渲染、时间重算、读取和导出中的一致性。"""
from __future__ import annotations

import copy
import csv
import io
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.spectral_analysis.common import page_params
from bandscope.contracts.services import CORE_DATA, CORE_WORKSPACE
from bandscope.core.crop_model import CropSelection
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.processing.denoise_config import GAUSSIAN_1D_METHOD_NAME, MEDIAN_1D_METHOD_NAME
from tests.support.view_recipe import synthetic_npz


def curve(name, x, y):
    return {
        "curve_id": name, "label": name, "x_axis_key": "E", "xlabel": "E (eV)",
        "x_data": list(x), "y_data": list(y),
    }


class SpectralCurveCropTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        runtime = KernelRuntime(data_root=root / "kernel")
        self.addCleanup(self.app.processEvents)
        self.addCleanup(runtime.shutdown)
        receipt = runtime.boot()
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.data = runtime.services.lookup(CORE_DATA)
        self.service = runtime.services.lookup("builtin.spectral_analysis.curve_pages")
        self.denoise = runtime.services.lookup("builtin.denoise.pipeline")
        self.instance = runtime.active_instance("builtin.spectral_analysis")
        source = root / "sample.npz"
        synthetic_npz(source)
        loaded = self.data.load_source(str(source), display_name="合成曲线")
        self.assertTrue(loaded.ok, loaded.message)
        self.source_id = loaded.source_id

    def create(self, kind, params, parent=None):
        result = self.workspace.create_page(
            kind, source_id=self.source_id, parent_page_id=parent,
            title="曲线", params=params, open_view=False, activate=False,
        )
        self.assertTrue(result.ok, result.message)
        return self.workspace.get_page(result.page_id)

    def crop(self, page, low, high):
        params = copy.deepcopy(page_params(page))
        params.setdefault("curve_x_crops", []).append(
            {"bounds": [low, high], "source_page_id": page.page_id}
        )
        return self.create(page.page_kind, params, page.page_id)

    def read(self, page):
        state = self.service.read_curve_axes(page.page_id)
        self.assertTrue(state["ok"], state)
        return state

    def apply_filter(self, page, label, **params):
        nodes = [{"id": "smooth", "label": label, "params": params}]
        self.denoise.set_pipeline(nodes, page_id=page.page_id)
        result = self.denoise.apply_async(page_id=page.page_id)
        self.assertTrue(result["ok"], result)

    def exported(self, page):
        provider = self.instance.plugin.provider(page.page_kind)
        payload = provider.export_payload(page, "npz", self.data)
        return np.load(io.BytesIO(payload.data))

    def test_repeated_crop_replays_each_locked_filter_before_its_interval(self):
        page = self.create("builtin:generic_curve", {
            "base_curve": curve("main", [4, 3, 2, 1, 0, -1], [1, 90, 3, 4, 7, 8]),
            "e_flipped": True,
        })
        self.apply_filter(page, MEDIAN_1D_METHOD_NAME, size=3)
        original = self.read(page)
        self.assertTrue(original["e_flipped"])
        self.assertEqual(original["x_axis_key"], "E")
        self.assertEqual(original["curves"][0]["y_data"][1], 3)
        first = self.crop(page, 0, 3)
        values = self.read(first)["curves"][0]
        self.assertEqual(values["x_data"], [3, 2, 1, 0])
        self.assertEqual(values["y_data"], original["curves"][0]["y_data"][1:5])
        self.apply_filter(first, GAUSSIAN_1D_METHOD_NAME, sigma=1)
        filtered = self.read(first)["curves"][0]["y_data"]
        self.assertNotEqual(filtered, values["y_data"])
        second = self.crop(first, 1, 2)
        # 后续更改来源页去噪，子页仍使用创建时锁定的设置。
        self.denoise.set_pipeline([], page_id=page.page_id)
        self.assertTrue(self.denoise.apply_async(page_id=page.page_id)["ok"])
        self.assertEqual(self.read(page)["curves"][0]["y_data"][1], 90)
        self.assertEqual(self.read(second)["curves"][0]["y_data"], filtered[1:3])
        model = self.instance.plugin.provider(page.page_kind).compute_render_model(second, self.data, None)
        np.testing.assert_array_equal(model.array, filtered[1:3])
        np.testing.assert_array_equal(model.axes[0].values, [1, 2])
        with self.exported(second) as data:
            np.testing.assert_array_equal(data["E"], [2, 1])
            np.testing.assert_array_equal(data["intensity"], filtered[1:3])
            np.testing.assert_array_equal(data["crop_range"], [1, 2])

    def test_generic_group_denoise_and_export_preserve_each_curve(self):
        page = self.create("builtin:generic_curves", {"curves": {
            "xlabel": "Delay (fs)", "ylabel": "Intensity",
            "series": [curve("A", range(5), [0, 50, 0, 1, 0]),
                       curve("B", range(5), [9, 1, 9, 9, 9])],
        }})
        self.apply_filter(page, MEDIAN_1D_METHOD_NAME, size=3)
        child = self.crop(page, 1, 3)
        curves = self.read(child)["curves"]
        self.assertEqual([item["label"] for item in curves], ["A", "B"])
        self.assertEqual([item["y_data"] for item in curves], [[0, 1, 0], [9, 9, 9]])
        with self.exported(child) as data:
            np.testing.assert_array_equal(data["curves"], [[0, 1, 0], [9, 9, 9]])

    def test_per_curve_empty_and_one_point_still_render_and_export(self):
        page = self.create("builtin:curve_comparison_1d", {
            "comparison_kind": "builtin:edc_curve",
            "x_match_policy": "per_curve",
            "base_curve": curve("A", [-2, -1], [1, 2]),
            "overlay_curves": [curve("B", [1, 2], [3, 4])],
        })
        child = self.crop(page, 0.5, 1.5)
        data = self.read(child)["curves"]
        self.assertEqual([row["x_data"] for row in data], [[], [1]])
        provider = self.instance.plugin.provider(child.page_kind)
        controller = provider.create_view_controller("test", child, None, self.instance.context)
        self.addCleanup(controller.dispose)
        self.assertEqual(controller._axes.lines[1].get_marker(), "o")
        with self.exported(child) as exported:
            np.testing.assert_array_equal(exported["E_1"], [])
            np.testing.assert_array_equal(exported["intensity_2"], [3])

    def test_non_edc_comparison_and_log_export_the_same_samples_as_the_view(self):
        for kind in ("builtin:curve_comparison_1d", "builtin:log_curve"):
            with self.subTest(kind=kind):
                page = self.create(kind, {
                    "comparison_kind": "builtin:energy_dos",
                    "base_curve": curve("A", [0, 1, 3], [9, 8, 7]),
                    "overlay_curves": [curve("B", [0, 1, 3], [3, 2, 1])],
                })
                child = self.crop(page, 0.5, 3)
                with self.exported(child) as data:
                    np.testing.assert_array_equal(data["E"], [1, 3])
                    np.testing.assert_array_equal(data["curves"], [[8, 7], [2, 1]])

    def test_uncropped_time_trace_comparison_exports_all_columns(self):
        times = [-70, 0, 35, 190]
        traces = [dict(curve(f"K{i}", times, [100*i+j for j in range(4)]),
                       x_axis_key="delay", xlabel="t (fs)", curve_kind="builtin:slice_dos")
                  for i in range(1, 7)]
        traces[0]["label"] = 'K1 ("上", 0.0)'
        params = dict(comparison_kind="builtin:slice_dos", x_match_policy="shared",
                      base_curve=traces[0], overlay_curves=traces[1:])
        page = self.create("builtin:curve_comparison_1d", params)
        provider = self.instance.plugin.provider(page.page_kind)
        self.assertIn("csv", provider.export_formats_for(page))
        with self.exported(page) as data:
            np.testing.assert_array_equal(data["time"], times)
            np.testing.assert_array_equal(data["curves"], [c["y_data"] for c in traces])
        payload = provider.export_payload(page, "csv", self.data)
        rows = list(csv.reader(io.StringIO(payload.text)))
        self.assertEqual(rows[0][1:], [c["label"] for c in traces])
        np.testing.assert_array_equal(np.asarray(rows[1:], dtype=float),
                                      np.array([times]+[c["y_data"] for c in traces]).T)
        params["x_match_policy"] = "per_curve"
        traces[-1]["x_data"] = [-70, 0, 35, 200]
        separate = self.create("builtin:curve_comparison_1d", params)
        self.assertNotIn("csv", provider.export_formats_for(separate))
        with self.exported(separate) as data:
            self.assertEqual(len(data["curve_labels"]), 6)

    def test_old_rectangle_still_masks_y_before_new_interval(self):
        legacy = CropSelection("1d", ("E", "I"), (-2, 2, 0, 4))
        page = self.create("builtin:edc_curve", {
            "base_curve": curve("A", [-2, -1, 0, 1, 2], [1, 2, 90, 3, 2]),
            "crop_regions": [legacy.to_dict()],
        })
        child = self.crop(page, -1, 1)
        np.testing.assert_allclose(
            self.read(child)["curves"][0]["y_data"], [2, np.nan, 3], equal_nan=True,
        )

    def test_scan_axis_and_single_log_curve_keep_original_intensities(self):
        for kind, params in (
            ("builtin:slice_dos", {"measured_scan": {"x": [0, 1, 2], "y": [1, 100, 2]}}),
            ("builtin:log_curve", {"base_curve": curve("log", range(3), [1, 100, 2])}),
        ):
            with self.subTest(kind=kind):
                page = self.create(kind, params)
                child = self.crop(page, 1, 2)
                self.assertEqual(self.read(child)["curves"][0]["y_data"], [100, 2])
                with self.exported(child) as data:
                    np.testing.assert_array_equal(data["intensity"], [100, 2])
