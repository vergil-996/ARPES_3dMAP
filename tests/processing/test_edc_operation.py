"""零 Qt 的选区 EDC 操作单测：不创建 QApplication，不导入 Qt，不构造主窗口。"""
import json
import subprocess
import sys
import unittest
from types import SimpleNamespace

import numpy as np

from bandscope.core.crop_model import CropSelection
from bandscope.core.data_scope import DataScopeDescriptor, ScopedSpatialArray
from bandscope.processing.edc_operation import (
    EDC_SOURCE_KEY,
    EdcOperationError,
    EdcPreparedSource,
    EdcSelectionInput,
    build_time_metadata,
    compute_edc_from_prepared_source,
    freeze_edc_source,
    normalize_selection_inputs,
    replay_axis_source_crops,
    source_scope_metadata,
)


def _creation_grid_mask(shape, box, creation_angle, current_angle):
    """独立参考：当前角度网格上的样本落在创建角度网格的哪个盒框里。"""
    x_low, x_up, y_low, y_up = box
    x, y = np.meshgrid(
        np.arange(shape[0], dtype=np.float64),
        np.arange(shape[1], dtype=np.float64),
        indexing="ij",
    )
    center_x, center_y = (shape[0] - 1) / 2.0, (shape[1] - 1) / 2.0
    delta = np.deg2rad(creation_angle - current_angle)
    cosine, sine = np.cos(delta), np.sin(delta)
    creation_x = center_x + cosine * (x - center_x) - sine * (y - center_y)
    creation_y = center_y + sine * (x - center_x) + cosine * (y - center_y)
    xy = (
        (creation_x >= x_low - 1e-9)
        & (creation_x <= x_up + 1e-9)
        & (creation_y >= y_low - 1e-9)
        & (creation_y <= y_up + 1e-9)
    )
    return np.broadcast_to(xy[:, :, None], shape).copy()


def _sum_mask_reference(frame, mask, valid_mask=None):
    selected = np.where(mask, frame, np.nan)
    if valid_mask is not None:
        selected = np.where(np.asarray(valid_mask, dtype=bool), selected, np.nan)
    intensity = np.nansum(selected, axis=(0, 1), dtype=np.float64)
    return np.where(np.any(~np.isnan(selected), axis=(0, 1)), intensity, np.nan)


class EdcOperationTestCase(unittest.TestCase):
    def setUp(self):
        self.raw = np.arange(4 * 3 * 5 * 3, dtype=np.float64).reshape(4, 3, 5, 3)
        self.coords = {
            "X": np.asarray([-1.0, -0.5, 0.5, 1.0]),
            "Y": np.asarray([0.0, 1.0, 3.0]),
            "E": np.asarray([2.0, 0.5, 0.0, -0.5, -2.0]),
            "delay": np.asarray([0.0, 100.0, 300.0]),
        }
        self.source = np.sum(self.raw[..., 1:3], axis=3, dtype=np.float64)
        self.full_shape = (4, 3, 5)
        self.time_interval = {
            "axis_key": "delay",
            "low": 100.0,
            "up": 300.0,
            "center": 200.0,
            "locked": True,
        }
        self.time_metadata = build_time_metadata(
            self.coords, (1, 2), self.time_interval
        )

    def _home_source(
        self,
        *,
        data=None,
        valid_mask=None,
        angle=0.0,
        descriptor=None,
        page_kind="home",
        time_metadata=None,
        edc_source_allowed=None,
    ):
        data = self.source if data is None else data
        if descriptor is not None:
            data = ScopedSpatialArray(data, descriptor)
            full_shape = tuple(descriptor.full_shape[:3])
            data_bounds = tuple(descriptor.spatial_bounds)
        else:
            full_shape = tuple(int(size) for size in np.asarray(data).shape)
            data_bounds = tuple(value for size in full_shape for value in (0, size - 1))
        return EdcPreparedSource(
            data=data,
            coords=self.coords,
            full_shape=full_shape,
            view="3d",
            data_bounds=data_bounds,
            axis_index=None,
            normal_index_bounds=None,
            valid_mask=valid_mask,
            rotation_angle=angle,
            source_page_id="home",
            source_page_kind=page_kind,
            source_title="Home",
            data_scope_id="full",
            frozen_source=freeze_edc_source(
                page_kind, {"home_slice_info": None}, data_scope_id="full",
                rotation_angle=angle, clip_ranges=None,
            ),
            source_scope_metadata={"data_scope_id": np.asarray(["full"])},
            time_metadata=self.time_metadata if time_metadata is None else time_metadata,
            edc_source_allowed=edc_source_allowed,
        )

    def _axis_source(
        self,
        *,
        axis_index,
        low,
        up,
        page_kind="axis_integral",
        regions=(),
        base_rect=None,
        angle=0.0,
        source_data=None,
    ):
        plot_keys = tuple(
            key for index, key in enumerate(("X", "Y", "E")) if index != axis_index
        )
        plot_axes = {"x_key": plot_keys[0], "y_key": plot_keys[1]}
        normal = (
            (0, self.full_shape[2] - 1)
            if axis_index == 2
            else tuple(sorted((int(low), int(up))))
        )
        params = {
            "axis_index": axis_index,
            "low": int(low),
            "up": int(up),
            "mid": round((int(low) + int(up)) / 2),
            "crop_regions": [region.to_dict() for region in regions],
        }
        if base_rect is not None:
            params["crop_base_rect"] = base_rect
        context = {
            "view": "3d",
            "data": self.source if source_data is None else source_data,
            "coords": self.coords,
            "rotation_angle": angle,
        }
        data, full_shape, data_bounds, valid_mask = replay_axis_source_crops(
            page_kind=page_kind,
            params=params,
            source_context=context,
            coords=self.coords,
            raw_data=self.raw,
            plot_axes=plot_axes,
            normal_index_bounds=normal,
            rotation_angle=angle,
        )
        return EdcPreparedSource(
            data=data,
            coords=self.coords,
            full_shape=full_shape,
            view="2d",
            data_bounds=data_bounds,
            axis_index=axis_index,
            normal_index_bounds=normal,
            valid_mask=valid_mask,
            rotation_angle=angle,
            source_page_id="axis-page",
            source_page_kind=page_kind,
            source_title="Axis",
            data_scope_id="full",
            frozen_source=freeze_edc_source(
                page_kind, params, data_scope_id="full", rotation_angle=angle,
                resolved_axis_params={"axis_index": axis_index, "low": low, "up": up},
            ),
            source_scope_metadata={"data_scope_id": np.asarray(["full"])},
            time_metadata=self.time_metadata,
        )

    @staticmethod
    def _curves(result):
        return list(result.curves)


class HomeSourceTests(EdcOperationTestCase):
    def test_two_3d_boxes_keep_their_own_energy_ranges_and_metadata(self):
        first = CropSelection(
            "3d", ("X", "Y", "E"), (-1.0, -0.5, 0.0, 1.0, 0.0, 2.0)
        )
        second = CropSelection(
            "3d", ("X", "Y", "E"), (0.5, 1.0, 1.0, 3.0, -2.0, -0.5)
        )
        source = self._home_source()

        result = compute_edc_from_prepared_source(
            source,
            [EdcSelectionInput("box-a", first), EdcSelectionInput("box-b", second)],
        )

        self.assertEqual(result.page_kind, "curve_comparison_1d")
        self.assertEqual(result.title, "EDC Curves (2 selections)")
        self.assertEqual(result.source_page_id, "home")
        self.assertEqual(result.source_title, "Home")
        self.assertEqual(result.data_scope_id, "full")
        curves = self._curves(result)
        self.assertEqual([curve["title"] for curve in curves], ["EDC #1", "EDC #2"])
        self.assertEqual([curve["label"] for curve in curves], ["EDC #1", "EDC #2"])
        self.assertEqual([curve["palette_slot"] for curve in curves], [0, 1])
        self.assertEqual([curve["is_base"] for curve in curves], [True, False])
        self.assertEqual({curve["curve_kind"] for curve in curves}, {"edc_curve"})
        self.assertEqual({curve["xlabel"] for curve in curves}, {"Energy (eV)"})
        self.assertEqual({curve["source_title"] for curve in curves}, {"Home"})
        self.assertEqual(len({curve["curve_id"] for curve in curves}), 2)

        np.testing.assert_array_equal(curves[0]["x_data"], [2.0, 0.5, 0.0])
        np.testing.assert_array_equal(curves[1]["x_data"], [-0.5, -2.0])
        np.testing.assert_allclose(
            curves[0]["y_data"], np.sum(self.source[0:2, 0:2, 0:3], axis=(0, 1))
        )
        np.testing.assert_allclose(
            curves[1]["y_data"], np.sum(self.source[2:4, 1:3, 3:5], axis=(0, 1))
        )

        first_metadata, second_metadata = result.curve_metadata
        self.assertEqual(first_metadata["selection_id"], "box-a")
        self.assertEqual(first_metadata["selection_index"], 1)
        self.assertEqual(second_metadata["selection_index"], 2)
        self.assertEqual(first_metadata["index_bounds"], (0, 1, 0, 1, 0, 2))
        self.assertEqual(second_metadata["index_bounds"], (2, 3, 1, 2, 3, 4))
        self.assertEqual(first_metadata["kx_range"], (-1.0, -0.5))
        self.assertEqual(first_metadata["ky_range"], (0.0, 1.0))
        self.assertEqual(first_metadata["energy_range"], (2.0, 0.0))
        self.assertEqual(second_metadata["kx_range"], (0.5, 1.0))
        self.assertEqual(second_metadata["ky_range"], (1.0, 3.0))
        self.assertEqual(second_metadata["energy_range"], (-0.5, -2.0))
        self.assertEqual(
            first_metadata["crop_rect"],
            {"x_low": 0, "x_up": 1, "y_low": 0, "y_up": 1},
        )
        self.assertEqual(first_metadata["operation"], "crop")
        self.assertEqual(first_metadata["source_t_indices"], (1, 2))
        self.assertEqual(first_metadata["source_t_range"], (100.0, 300.0))
        self.assertEqual(first_metadata["time_interval"], self.time_interval)
        # 选区几何按来源角度冻结：没有创建角度的选区补上角度与绝对逻辑边界。
        self.assertEqual(first_metadata["selection"]["rotation_angle"], 0.0)
        self.assertEqual(first_metadata["selection"]["logical_bounds"], (0, 1, 0, 1, 0, 2))

        params = result.page_params
        self.assertEqual(params["comparison_kind"], "edc_curve")
        self.assertEqual(params["x_match_policy"], "per_curve")
        self.assertIs(params["base_curve"], curves[0])
        self.assertEqual(params["overlay_curves"], [curves[1]])
        self.assertEqual(list(params["curve_metadata"]), list(result.curve_metadata))
        self.assertEqual(params["source_page_id"], "home")
        self.assertEqual(params["source_page_kind"], "home")
        self.assertEqual(params["source_view"], "3d")
        self.assertEqual(params["source_full_shape"], (4, 3, 5))
        self.assertEqual(params["source_data_bounds"], (0, 3, 0, 2, 0, 4))
        self.assertEqual(params["source_rotation_angle"], 0.0)
        self.assertEqual(params["time_interval"], self.time_interval)
        self.assertEqual(params[EDC_SOURCE_KEY]["page_kind"], "home")
        self.assertEqual(params[EDC_SOURCE_KEY]["rotation_angle"], 0.0)

    def test_single_unnamed_box_uses_the_coordinate_title_and_host_formatter(self):
        selection = CropSelection(
            "3d", ("X", "Y", "E"), (-1.0, -0.5, 0.0, 1.0, 0.0, 2.0)
        )
        source = self._home_source()

        result = compute_edc_from_prepared_source(
            source, [EdcSelectionInput("box", selection)]
        )
        self.assertEqual(result.page_kind, "edc_curve")
        self.assertEqual(result.title, "EDC #1 [kx -1~-0.5, ky 0~1, E 2~0]")
        self.assertEqual(result.page_params["overlay_curves"], [])

        formatted = compute_edc_from_prepared_source(
            source,
            [EdcSelectionInput("box", selection)],
            format_number=lambda value: f"{float(value):.2f}",
        )
        self.assertEqual(
            formatted.title, "EDC #1 [kx -1.00~-0.50, ky 0.00~1.00, E 2.00~0.00]"
        )

    def test_custom_names_override_titles_and_coexist_with_unnamed_boxes(self):
        first = CropSelection(
            "3d", ("X", "Y", "E"), (-1.0, -0.5, 0.0, 1.0, 0.0, 2.0)
        )
        second = CropSelection(
            "3d", ("X", "Y", "E"), (0.5, 1.0, 1.0, 3.0, -2.0, -0.5)
        )
        source = self._home_source()

        single = compute_edc_from_prepared_source(
            source, [EdcSelectionInput("3", first, "Γ点 A")]
        )
        self.assertEqual(single.page_kind, "edc_curve")
        self.assertEqual(single.curves[0]["title"], "Γ点 A")
        self.assertEqual(single.curves[0]["label"], "Γ点 A")
        self.assertEqual(single.title, "Γ点 A")
        self.assertEqual(single.curve_metadata[0]["selection_id"], "3")

        mixed = compute_edc_from_prepared_source(
            source,
            [
                EdcSelectionInput("1", first),
                EdcSelectionInput("2", second, "  区域B "),
            ],
        )
        self.assertEqual(
            [curve["title"] for curve in mixed.curves], ["EDC #1", "区域B"]
        )
        self.assertEqual(mixed.title, "EDC Curves (2 selections)")

    def test_compact_scoped_source_uses_absolute_indices(self):
        bounds = (1, 3, 0, 1, 1, 4)
        descriptor = DataScopeDescriptor("roi", self.raw.shape, bounds)
        compact = self.source[1:4, 0:2, 1:5]
        selection = CropSelection(
            "3d", ("X", "Y", "E"), (-1.0, -0.5, 0.0, 3.0, -2.0, 2.0)
        )
        source = self._home_source(data=compact, descriptor=descriptor)

        result = compute_edc_from_prepared_source(
            source, [EdcSelectionInput("box", selection)]
        )

        curve = result.curves[0]
        np.testing.assert_array_equal(curve["x_data"], [0.5, 0.0, -0.5, -2.0])
        np.testing.assert_allclose(
            curve["y_data"], np.sum(self.source[1:2, 0:2, 1:5], axis=(0, 1))
        )
        self.assertEqual(result.curve_metadata[0]["index_bounds"], (1, 1, 0, 1, 1, 4))
        self.assertEqual(result.page_params["source_data_bounds"], bounds)
        self.assertEqual(result.page_params["source_full_shape"], (4, 3, 5))

    def test_valid_mask_excludes_samples_and_keeps_partial_energy_nans(self):
        selection = CropSelection(
            "3d", ("X", "Y", "E"), (-1.0, -0.5, 0.0, 1.0, -2.0, 2.0)
        )
        mask = np.ones(self.full_shape, dtype=bool)
        mask[0:2, 0:2, 1:3] = False
        source = self._home_source(valid_mask=mask)

        result = compute_edc_from_prepared_source(
            source, [EdcSelectionInput("box", selection)]
        )

        intensity = np.asarray(result.curves[0]["y_data"])
        self.assertTrue(np.isnan(intensity[1:3]).all())
        expected = np.sum(self.source[0:2, 0:2, :], axis=(0, 1))
        np.testing.assert_allclose(intensity[[0, 3, 4]], expected[[0, 3, 4]])

    def test_selection_created_at_another_angle_follows_the_creation_grid(self):
        angle = 30.0
        box = (1, 2, 0, 1)
        selection = CropSelection(
            "3d",
            ("X", "Y", "E"),
            (
                self.coords["X"][box[0]],
                self.coords["X"][box[1]],
                self.coords["Y"][box[2]],
                self.coords["Y"][box[3]],
                self.coords["E"][-1],
                self.coords["E"][0],
            ),
            rotation_angle=0.0,
            logical_bounds=(box[0], box[1], box[2], box[3], 0, 4),
        )
        source = self._home_source(angle=angle)

        result = compute_edc_from_prepared_source(
            source, [EdcSelectionInput("rotated", selection)]
        )

        mask = _creation_grid_mask(self.full_shape, box, 0.0, angle)
        np.testing.assert_allclose(
            result.curves[0]["y_data"],
            _sum_mask_reference(self.source, mask),
            rtol=1e-12,
            atol=1e-12,
        )
        self.assertEqual(result.page_params["source_rotation_angle"], angle)
        self.assertEqual(
            result.curve_metadata[0]["selection"]["rotation_angle"], 0.0
        )


class AxisSourceTests(EdcOperationTestCase):
    def test_xy_page_replays_crop_and_erase_regions_on_the_3d_source(self):
        selection = CropSelection("2d", ("X", "Y"), (-1.0, 1.0, 0.0, 3.0))
        source = self._axis_source(
            axis_index=2,
            low=1,
            up=2,
            page_kind="axis_integral_crop",
            regions=(
                CropSelection("2d", ("X", "Y"), (-0.5, 1.0, 0.0, 3.0)),
                CropSelection("2d", ("X", "Y"), (0.5, 1.0, 1.0, 3.0), operation="erase"),
            ),
        )

        result = compute_edc_from_prepared_source(
            source, [EdcSelectionInput("sel", selection)]
        )

        expected = np.sum(self.source[1:4, :, :], axis=(0, 1)) - np.sum(
            self.source[2:4, 1:3, :], axis=(0, 1)
        )
        np.testing.assert_allclose(result.curves[0]["y_data"], expected)
        np.testing.assert_array_equal(result.curves[0]["x_data"], self.coords["E"])
        self.assertEqual(result.page_params["source_data_bounds"], (1, 3, 0, 2, 0, 4))
        self.assertEqual(
            result.curve_metadata[0]["index_bounds"], (1, 3, 0, 2, 0, 4)
        )
        self.assertEqual(result.page_params["source_view"], "2d")

    def test_xz_page_uses_selected_energy_and_normal_y_interval(self):
        selection = CropSelection("2d", ("X", "E"), (-0.5, 1.0, 0.0, 0.5))
        source = self._axis_source(axis_index=1, low=1, up=2)

        result = compute_edc_from_prepared_source(
            source, [EdcSelectionInput("xz", selection)]
        )

        np.testing.assert_array_equal(result.curves[0]["x_data"], [0.5, 0.0])
        np.testing.assert_allclose(
            result.curves[0]["y_data"],
            np.sum(self.source[1:4, 1:3, 1:3], axis=(0, 1)),
        )
        metadata = result.curve_metadata[0]
        self.assertEqual(metadata["index_bounds"], (1, 3, 1, 2, 1, 2))
        self.assertEqual(metadata["kx_range"], (-0.5, 1.0))
        self.assertEqual(metadata["ky_range"], (1.0, 3.0))
        self.assertEqual(metadata["energy_range"], (0.5, 0.0))
        self.assertIn("E 0.5~0", result.curves[0]["title"])

    def test_yz_page_with_swapped_axes_uses_normal_x_interval(self):
        selection = CropSelection("2d", ("E", "Y"), (-0.5, 2.0, 1.0, 3.0))
        source = self._axis_source(axis_index=0, low=1, up=2)

        result = compute_edc_from_prepared_source(
            source, [EdcSelectionInput("yz", selection)]
        )

        np.testing.assert_array_equal(
            result.curves[0]["x_data"], [2.0, 0.5, 0.0, -0.5]
        )
        np.testing.assert_allclose(
            result.curves[0]["y_data"],
            np.sum(self.source[1:3, 1:3, 0:4], axis=(0, 1)),
        )
        metadata = result.curve_metadata[0]
        self.assertEqual(metadata["index_bounds"], (1, 2, 1, 2, 0, 3))
        self.assertEqual(metadata["kx_range"], (-0.5, 0.5))
        self.assertEqual(metadata["ky_range"], (1.0, 3.0))
        self.assertEqual(metadata["energy_range"], (2.0, -0.5))

    def test_legacy_crop_rectangle_limits_the_restored_xy_source(self):
        selection = CropSelection("2d", ("X", "Y"), (-1.0, 1.0, 0.0, 3.0))
        source = self._axis_source(
            axis_index=2, low=1, up=2, page_kind="axis_integral_crop"
        )
        # 旧版参数直接写在 params 里：这里用等价的基础矩形走同一条重放链路。
        replayed = replay_axis_source_crops(
            page_kind="axis_integral_crop",
            params={
                "crop_k_low": 1,
                "crop_k_up": 1,
                "crop_e_low": 1,
                "crop_e_up": 1,
            },
            source_context={
                "view": "3d",
                "data": self.source,
                "coords": self.coords,
                "rotation_angle": 0.0,
            },
            coords=self.coords,
            raw_data=self.raw,
            plot_axes={"x_key": "X", "y_key": "Y"},
            normal_index_bounds=(0, 4),
            rotation_angle=0.0,
        )
        data, full_shape, data_bounds, valid_mask = replayed
        self.assertEqual(data_bounds, (1, 1, 1, 1, 0, 4))
        legacy = EdcPreparedSource(
            data=data,
            coords=self.coords,
            full_shape=full_shape,
            view="2d",
            data_bounds=data_bounds,
            axis_index=2,
            normal_index_bounds=(0, 4),
            valid_mask=valid_mask,
            rotation_angle=0.0,
            source_page_id="axis-page",
            source_page_kind="axis_integral_crop",
            source_title="Axis",
        )

        result = compute_edc_from_prepared_source(
            legacy, [EdcSelectionInput("sel", selection)]
        )
        np.testing.assert_allclose(
            result.curves[0]["y_data"],
            np.sum(self.source[1:2, 1:2, :], axis=(0, 1)),
        )
        self.assertEqual(result.page_params["source_data_bounds"], (1, 1, 1, 1, 0, 4))
        # 未传冻结快照时结果页仍带一个空快照键，桌面路径由宿主填充。
        self.assertEqual(result.page_params[EDC_SOURCE_KEY], {})

    def test_axis_page_keeps_full_energy_when_only_the_e_slider_is_narrowed(self):
        selection = CropSelection("2d", ("X", "Y"), (-1.0, -0.5, 0.0, 1.0))
        source = self._axis_source(axis_index=2, low=1, up=2)

        result = compute_edc_from_prepared_source(
            source, [EdcSelectionInput("xy", selection)]
        )

        np.testing.assert_array_equal(result.curves[0]["x_data"], self.coords["E"])
        np.testing.assert_allclose(
            result.curves[0]["y_data"],
            np.sum(self.source[0:2, 0:2, :], axis=(0, 1)),
        )
        self.assertEqual(
            result.curve_metadata[0]["index_bounds"], (0, 1, 0, 1, 0, 4)
        )

    def test_axis_page_title_omits_energy_for_an_xy_integral_page(self):
        selection = CropSelection("2d", ("X", "Y"), (-1.0, -0.5, 0.0, 1.0))
        source = self._axis_source(axis_index=2, low=1, up=2)

        result = compute_edc_from_prepared_source(
            source, [EdcSelectionInput("xy", selection)]
        )

        self.assertEqual(result.title, "EDC #1 [kx -1~-0.5, ky 0~1]")


class FailureTests(EdcOperationTestCase):
    def _assert_error(self, code, source, selections, **kwargs):
        with self.assertRaises(EdcOperationError) as caught:
            compute_edc_from_prepared_source(source, selections, **kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertTrue(str(caught.exception.message))
        return caught.exception

    def test_empty_selection_list_reports_no_selections(self):
        self._assert_error("no_selections", self._home_source(), ())

    def test_view_or_axis_mismatch_reports_invalid_selection(self):
        flat = CropSelection("2d", ("X", "Y"), (-1.0, -0.5, 0.0, 1.0))
        volume = CropSelection(
            "3d", ("X", "Y", "E"), (-1.0, -0.5, 0.0, 1.0, 0.0, 2.0)
        )
        self._assert_error(
            "invalid_selection", self._home_source(), [EdcSelectionInput("s", flat)]
        )
        axis_source = self._axis_source(axis_index=2, low=1, up=2)
        self._assert_error(
            "invalid_selection", axis_source, [EdcSelectionInput("s", volume)]
        )
        wrong_axes = CropSelection("2d", ("X", "E"), (-0.5, 1.0, 0.0, 0.5))
        self._assert_error(
            "invalid_selection", axis_source, [EdcSelectionInput("s", wrong_axes)]
        )

    def test_unsupported_source_page_kind(self):
        source = self._home_source(page_kind="second_derivative", edc_source_allowed=False)
        volume = CropSelection(
            "3d", ("X", "Y", "E"), (-1.0, -0.5, 0.0, 1.0, 0.0, 2.0)
        )
        self._assert_error(
            "unsupported_page_kind", source, [EdcSelectionInput("s", volume)]
        )

    def test_disjoint_coordinate_selection_fails_atomically(self):
        valid = CropSelection("2d", ("X", "Y"), (-1.0, -0.5, 0.0, 1.0))
        disjoint = CropSelection("2d", ("X", "Y"), (10.0, 11.0, 0.0, 1.0))
        source = self._axis_source(axis_index=2, low=1, up=2)

        self._assert_error(
            "no_valid_samples",
            source,
            [EdcSelectionInput("valid", valid), EdcSelectionInput("disjoint", disjoint)],
        )

    def test_selection_outside_the_source_roi_fails(self):
        descriptor = DataScopeDescriptor("roi", self.raw.shape, (1, 2, 0, 2, 0, 4))
        roi_data = self.source[1:3, 0:3, :]
        outside = CropSelection(
            "3d", ("X", "Y", "E"), (1.0, 1.0, 0.0, 1.0, 0.0, 2.0)
        )
        source = self._home_source(data=roi_data, descriptor=descriptor)

        self._assert_error(
            "no_valid_samples", source, [EdcSelectionInput("outside", outside)]
        )

    def test_all_nan_selection_fails_but_partial_nans_are_retained(self):
        invalid = CropSelection(
            "3d", ("X", "Y", "E"), (-1.0, -0.5, 0.0, 1.0, -2.0, 2.0)
        )
        valid = CropSelection(
            "3d", ("X", "Y", "E"), (0.5, 1.0, 0.0, 1.0, -2.0, 2.0)
        )
        invalid_source = self.source.copy()
        invalid_source[0:2, 0:2, :] = np.nan

        self._assert_error(
            "no_valid_samples",
            self._home_source(data=invalid_source),
            [EdcSelectionInput("invalid", invalid), EdcSelectionInput("valid", valid)],
        )

        partial = self.source.copy()
        partial[0:2, 0:2, 1:3] = np.nan
        result = compute_edc_from_prepared_source(
            self._home_source(data=partial), [EdcSelectionInput("partial", invalid)]
        )
        intensity = np.asarray(result.curves[0]["y_data"])
        self.assertTrue(np.isnan(intensity[1:3]).all())
        self.assertTrue(np.isfinite(intensity[[0, 3, 4]]).all())

    def test_time_interval_outside_the_source_coordinates(self):
        with self.assertRaises(EdcOperationError) as caught:
            build_time_metadata(self.coords, (1, 9), self.time_interval)
        self.assertEqual(caught.exception.code, "source_unavailable")

    def test_time_metadata_is_empty_without_a_delay_axis(self):
        coords = {key: value for key, value in self.coords.items() if key != "delay"}
        self.assertEqual(build_time_metadata(coords, (0, 0)), {})

    def test_invalid_selection_payload(self):
        with self.assertRaises(EdcOperationError) as caught:
            normalize_selection_inputs([{"view": "3d"}])
        self.assertEqual(caught.exception.code, "invalid_selection")
        with self.assertRaises(EdcOperationError) as caught:
            normalize_selection_inputs([object()])
        self.assertEqual(caught.exception.code, "invalid_selection")


class ContractTests(EdcOperationTestCase):
    def test_selection_inputs_normalize_from_entries_selections_and_dicts(self):
        selection = CropSelection(
            "3d", ("X", "Y", "E"), (-1.0, -0.5, 0.0, 1.0, 0.0, 2.0)
        )
        entry = SimpleNamespace(selection_id=3, name=" Γ点 A ", selection=selection)
        serialized = selection.to_dict()
        serialized["selection_id"] = "7"
        serialized["name"] = "区域B"

        inputs = normalize_selection_inputs(
            [
                entry,
                selection,
                serialized,
                {"selection_id": "9", "name": "嵌套", "selection": selection.to_dict()},
                EdcSelectionInput("11", selection, "已有"),
            ]
        )

        self.assertEqual(
            [(item.selection_id, item.name) for item in inputs],
            [("3", "Γ点 A"), ("2", ""), ("7", "区域B"), ("9", "嵌套"), ("11", "已有")],
        )
        for item in inputs:
            self.assertIsInstance(item.selection, CropSelection)
        # 新建的输入持有独立快照；已是 EdcSelectionInput 的原样返回。
        for item in inputs[:4]:
            self.assertIsNot(item.selection, selection)
        self.assertIs(inputs[4].selection, selection)

        result = compute_edc_from_prepared_source(self._home_source(), inputs[:1])
        self.assertEqual(result.title, "Γ点 A")

    def test_summary_dict_is_json_serializable_with_basic_types_only(self):
        descriptor = DataScopeDescriptor("roi", self.raw.shape, (1, 3, 0, 2, 0, 4))
        compact = self.source[1:4, 0:3, :]
        selection = CropSelection(
            "3d", ("X", "Y", "E"), (-0.5, 1.0, 0.0, 3.0, -2.0, 2.0)
        )
        source = self._home_source(data=compact, descriptor=descriptor)
        source = EdcPreparedSource(
            **{
                **source.__dict__,
                "source_scope_metadata": source_scope_metadata(source, descriptor),
            }
        )

        result = compute_edc_from_prepared_source(
            source, [EdcSelectionInput("box", selection, "Γ点 A")]
        )
        summary = result.to_summary_dict()
        payload = json.dumps(summary)

        self.assertIsInstance(payload, str)
        self.assertEqual(summary["page_kind"], "edc_curve")
        self.assertEqual(summary["title"], "Γ点 A")
        self.assertEqual(summary["curve_count"], 1)
        self.assertEqual(summary["source_full_shape"], [4, 3, 5])
        self.assertEqual(summary["source_data_bounds"], [1, 3, 0, 2, 0, 4])
        self.assertEqual(summary["source_rotation_angle"], 0.0)
        self.assertEqual(summary["source_scope_metadata"]["data_scope_id"], ["roi"])
        self.assertEqual(summary["time_interval"], self.time_interval)
        curve = summary["curves"][0]
        self.assertEqual(curve["title"], "Γ点 A")
        self.assertEqual(curve["point_count"], 5)
        self.assertEqual(curve["index_bounds"], [1, 3, 0, 2, 0, 4])
        self.assertEqual(curve["kx_range"], [-0.5, 1.0])
        self.assertEqual(curve["energy_range"], [2.0, -2.0])
        self.assertNotIn("x_data", curve)

        def assert_basic(value):
            if value is None or isinstance(value, (str, bool, int, float)):
                return
            self.assertIsInstance(value, (list, dict))
            items = value.values() if isinstance(value, dict) else value
            for item in items:
                assert_basic(item)

        assert_basic(summary)

    def test_source_scope_metadata_falls_back_to_full_domain(self):
        source = self._home_source()
        metadata = source_scope_metadata(source)
        np.testing.assert_array_equal(metadata["data_scope_id"], ["full"])
        np.testing.assert_array_equal(metadata["data_scope_label"], ["完整数据"])

    def test_module_does_not_import_qt(self):
        script = (
            "import sys; import bandscope.processing.edc_operation as module; "
            "print(any(name.startswith('PyQt5') or name.startswith('vtk') "
            "for name in sys.modules))"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            cwd=".",
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "False")


if __name__ == "__main__":
    unittest.main()
