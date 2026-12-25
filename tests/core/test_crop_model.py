import unittest
from dataclasses import replace

import numpy as np

from bandscope.core.crop_model import (CropSelection, apply_crop_regions, apply_selection, crop_curve_interval,
                        diff_samples_masks, export_cropped_context, missing_samples_mask,
                        retained_samples_mask, selection_for_context,
                        selections_union_mask)


class CropModelTests(unittest.TestCase):
    def setUp(self):
        self.coords = {"X": np.arange(6.), "Y": np.arange(7.), "E": np.arange(8.)}
        self.volume = np.arange(6*7*8, dtype=float).reshape(6, 7, 8)
        self.context = {"view": "3d", "data": self.volume, "coords": self.coords}

    def select(self, view, bounds, axes=None, flip=False):
        axes = axes or (("X", "Y", "E") if view == "3d" else ("X", "E"))
        return CropSelection(view, axes, tuple(bounds), flip)

    def test_curve_interval_keeps_peaks_gaps_order_and_inclusive_endpoints(self):
        context = {"view": "1d", "x_data": [4, 3, 2, 1, 0], "y_data": [1, 100, np.nan, -12, 2]}
        result = crop_curve_interval(context, (1, 3))
        np.testing.assert_array_equal(result["x_data"], [3, 2, 1])
        np.testing.assert_array_equal(result["y_data"], [100, np.nan, -12])
        self.assertTrue(crop_curve_interval(result, (1.5, 2.5))["crop_empty"])
        self.assertFalse(crop_curve_interval(result, (0.5, 1.5))["crop_empty"])
        for invalid in [(1, 1), (2, 1), (1, np.inf), (0, 1, 0, 1)]:
            with self.assertRaises(ValueError):
                crop_curve_interval(context, invalid)

    def test_curve_interval_keeps_empty_series_and_samples_independently(self):
        context = {"view": "1d_comparison", "curves": [
            {"curve_id": "first", "x_data": [1, 2], "y_data": [12, 13]},
            {"curve_id": "second", "x_data": [2.5, 3, 4], "y_data": [0, -5, 7]},
        ]}
        result = crop_curve_interval(context, (2.5, 3.5))
        self.assertFalse(result["crop_empty"])
        self.assertEqual([c["curve_id"] for c in result["curves"]], ["first", "second"])
        np.testing.assert_array_equal(result["curves"][0]["x_data"], [])
        np.testing.assert_array_equal(result["curves"][1]["y_data"], [0, -5])
        self.assertTrue(crop_curve_interval(context, (2.1, 2.4))["crop_empty"])

    def test_volume_crops_without_mutating_or_copying_source(self):
        result = apply_selection(self.context, self.select("3d", (1, 4, 2, 5, 3, 7)))
        np.testing.assert_array_equal(result["data"], self.volume[1:5, 2:6, 3:8])
        self.assertEqual(result["data_bounds"], (1, 4, 2, 5, 3, 7))
        self.assertTrue(np.shares_memory(result["data"], self.volume))
        self.assertNotIn("data_bounds", self.context)

    def test_single_layer_honors_both_other_ranges_and_exports_2d(self):
        result = apply_selection(self.context, self.select("3d", (1, 4, 2, 2, 3, 7)))
        self.assertEqual(result["view"], "2d")
        np.testing.assert_array_equal(result["data"], self.volume[1:5, 2, 3:8])
        self.assertEqual(result["slice_info"]["extent_override"], [1, 4, 3, 7])
        export = export_cropped_context(result)
        np.testing.assert_array_equal(export["kx"], [1, 2, 3, 4])
        np.testing.assert_array_equal(export["E"], [3, 4, 5, 6, 7])

    def test_repeated_volume_crop_uses_absolute_domain(self):
        first = self.select("3d", (1, 4, 2, 5, 3, 7))
        second = self.select("3d", (-100, 3, 3, 100, -100, 5))
        result = apply_crop_regions(self.context, [first.to_dict(), second.to_dict()])
        np.testing.assert_array_equal(result["data"], self.volume[1:4, 3:6, 3:6])
        self.assertEqual(result["data_bounds"], (1, 3, 3, 5, 3, 5))

    def test_ordinary_slice_gets_axis_metadata(self):
        context = {"view": "2d", "data": self.volume[:, 2, :], "slice_info": {"axis": 1, "index": 2}, "coords": self.coords}
        selection = selection_for_context(context)
        self.assertEqual(selection.axes, ("X", "E"))
        result = apply_selection(context, self.select("2d", (1, 4, 3, 6)))
        np.testing.assert_array_equal(result["data"], self.volume[1:5, 2, 3:7])

    def test_descending_axes_and_repeated_2d_crop(self):
        context = {"view": "2d", "data": self.volume[:, 2, :], "slice_info": {"axis": 1, "index": 2},
                   "coords": dict(self.coords, X=self.coords["X"][::-1], E=self.coords["E"][::-1])}
        result = apply_selection(context, self.select("2d", (1, 4, 2, 6)))
        result = apply_selection(result, self.select("2d", (2, 3, 3, 5)))
        np.testing.assert_array_equal(result["data"], self.volume[2:4, 2, 2:5])
        self.assertEqual(result["slice_info"]["extent_override"], [3, 2, 5, 3])

    def test_2d_flip_selection_keeps_visible_samples(self):
        data = self.volume[:, 2, :]
        context = {"view": "2d", "data": data, "slice_info": {"axis": 1, "index": 2}, "coords": self.coords}
        # 翻转只镜像画面：框里的 E 读数仍然选中同一批采样。
        result = apply_selection(context, self.select("2d", (1, 4, 0, 2), flip=True))
        np.testing.assert_array_equal(result["data"], data[1:5, :3])

    def test_curve_removes_middle_points_without_bridging_gaps(self):
        context = {"view": "1d", "x_data": np.arange(6.), "y_data": np.array([0, 2, 9, 3, 8, 4]), "xlabel": "Delay (ps)"}
        result = apply_selection(context, self.select("1d", (1, 5, 1, 4)))
        np.testing.assert_array_equal(result["x_data"], [1, 2, 3, 4, 5])
        np.testing.assert_allclose(result["y_data"], [2, np.nan, 3, np.nan, 4], equal_nan=True)
        np.testing.assert_allclose(export_cropped_context(result)["intensity"], result["y_data"], equal_nan=True)

    def test_curve_flip_mirrors_display_without_reordering_samples(self):
        context = {"view": "1d", "x_data": np.arange(6.), "y_data": np.arange(6.), "xlabel": "Energy (eV)"}
        result = apply_selection(context, self.select("1d", (0, 3, 3, 5), flip=True))
        # 翻转只改显示方向：选中的仍是 x=0..3、强度 3..5 的那些点。
        np.testing.assert_array_equal(result["x_data"], [0, 1, 2, 3])
        np.testing.assert_allclose(result["y_data"], [np.nan, np.nan, np.nan, 3], equal_nan=True)
        result = apply_selection(result, self.select("1d", (-2, 9, -2, 9), flip=True))
        self.assertEqual(np.count_nonzero(np.isfinite(result["y_data"])), 1)

    def test_comparison_uses_one_rectangle_for_all_curves(self):
        context = {"view": "1d_comparison", "curves": [
            {"label": "a", "x_data": np.arange(4.), "y_data": np.arange(4.)},
            {"label": "b", "x_data": np.arange(4.), "y_data": np.arange(4.) + 2},
        ]}
        result = apply_selection(context, self.select("1d_comparison", (1, 3, 1, 3)))
        np.testing.assert_allclose(result["curves"][1]["y_data"], [3, np.nan, np.nan], equal_nan=True)
        self.assertEqual(result["curves"][0]["label"], "a")

    def test_waterfall_uses_display_offsets_and_keeps_raw_mask(self):
        context = {"view": "waterfall", "energy_axis": np.arange(4.), "k_values": np.arange(3.), "offset_step": 2,
                   "curves": np.tile([0., .5, 1., .5], (3, 1)), "raw_curves": np.arange(12.).reshape(3, 4)}
        result = apply_selection(context, self.select("waterfall", (2.3, 3.1, 1, 3)))
        np.testing.assert_array_equal(result["curve_offsets"], [0, 2, 4])
        self.assertTrue(np.isnan(result["curves"][[0, 2]]).all())
        np.testing.assert_array_equal(result["raw_curves"][1], [5, 6, 7])
        self.assertTrue(np.isnan(export_cropped_context(result)["intensity"][[0, 2]]).all())

    def test_fixed_region_reapplies_to_new_data_and_can_be_empty(self):
        region = self.select("1d", (1, 4, 0, 3))
        for shift, empty in ((0, False), (100, True)):
            context = {"view": "1d", "x_data": np.arange(6.), "y_data": np.arange(6.) + shift}
            result = apply_crop_regions(context, [region.to_dict()])
            self.assertEqual(result["crop_empty"], empty)
            if empty:
                with self.assertRaises(ValueError):
                    export_cropped_context(result)

    def test_validation_and_no_overlap(self):
        for bounds in ((2, 1, 0, 1), (0, np.inf, 0, 1), (0, 0, 1, 2)):
            with self.assertRaises(ValueError):
                self.select("2d", bounds)
        result = apply_selection(self.context, self.select("3d", (20, 30, 0, 1, 0, 1)))
        self.assertTrue(result["crop_empty"])


class SelectionUnionMaskTests(unittest.TestCase):
    """多盒框按并集生效：重叠只算一次，每个盒框保留自己的创建角度。"""

    def setUp(self):
        self.coords = {"X": np.arange(6.), "Y": np.arange(7.), "E": np.arange(8.)}
        self.volume = np.arange(6 * 7 * 8, dtype=float).reshape(6, 7, 8)
        self.context = {"view": "3d", "data": self.volume, "coords": self.coords}

    def box(self, bounds, *, view="3d", axes=None, **changes):
        axes = axes or (("X", "Y", "E") if view == "3d" else ("X", "E"))
        return replace(CropSelection(view, axes, tuple(bounds)), **changes)

    def test_disjoint_boxes_union_into_one_mask(self):
        mask = selections_union_mask(self.context, [self.box((0, 1, 0, 1, 0, 1)), self.box((4, 5, 5, 6, 6, 7))])
        expected = np.zeros(self.volume.shape, dtype=bool)
        expected[0:2, 0:2, 0:2] = True
        expected[4:6, 5:7, 6:8] = True
        self.assertEqual(mask.dtype, np.dtype(bool))
        np.testing.assert_array_equal(mask, expected)

    def test_overlapping_boxes_count_each_voxel_once(self):
        first, second = self.box((0, 3, 0, 3, 0, 3)), self.box((2, 5, 2, 5, 2, 5))
        mask = selections_union_mask(self.context, [first, second])
        expected = np.zeros(self.volume.shape, dtype=bool)
        expected[0:4, 0:4, 0:4] = True
        expected[2:6, 2:6, 2:6] = True
        np.testing.assert_array_equal(mask, expected)
        self.assertEqual(int(mask.sum()), 120)
        # 顺序重放会变成交集，这正是需要并集掩膜的原因。
        self.assertEqual(apply_crop_regions(self.context, [first, second])["data"].shape, (2, 2, 2))

    def test_saved_dicts_and_erase_boxes_are_included_without_touching_context(self):
        box = self.box((0, 1, 0, 1, 0, 1))
        for selections in ([box.to_dict(), box.to_dict()], [self.box((0, 1, 0, 1, 0, 1), operation="erase")]):
            self.assertEqual(int(selections_union_mask(self.context, selections).sum()), 8)
        self.assertEqual(set(self.context), {"view", "data", "coords"})

    def test_selections_for_other_views_or_axes_contribute_nothing(self):
        self.assertFalse(selections_union_mask(self.context, []).any())
        self.assertFalse(selections_union_mask(self.context, [self.box((0, 1, 0, 1), view="2d")]).any())
        slice_context = {"view": "2d", "data": self.volume[:, 2, :], "slice_info": {"axis": 1, "index": 2},
                        "coords": self.coords}
        mask = selections_union_mask(slice_context, [
            self.box((1, 4, 3, 6), view="2d"),
            self.box((1, 4, 3, 6), view="2d", axes=("Y", "E")),
            self.box((0, 1, 0, 1, 0, 1)),
        ])
        expected = np.zeros((6, 8), dtype=bool)
        expected[1:5, 3:7] = True
        np.testing.assert_array_equal(mask, expected)

    def test_mask_stays_on_a_cropped_volume_grid(self):
        cropped = apply_selection(self.context, self.box((1, 4, 2, 5, 3, 7)))
        mask = selections_union_mask(cropped, [self.box((2, 3, 2, 3, 3, 4))])
        expected = np.zeros(cropped["data"].shape, dtype=bool)
        expected[1:3, 0:2, 0:2] = True
        np.testing.assert_array_equal(mask, expected)
        self.assertEqual(float(np.where(mask, cropped["data"], 0.0).sum()),
                         float(self.volume[2:4, 2:4, 3:5].sum()))

    def test_each_box_keeps_its_own_creation_angle(self):
        created = self.box((1, 4, 2, 5, 3, 7), rotation_angle=30.0)
        aligned = selections_union_mask(self.context, [created], rotation_angle=30.0)
        turned = selections_union_mask(self.context, [created], rotation_angle=0.0)
        self.assertEqual(int(aligned.sum()), 80)
        self.assertTrue(turned.any())
        self.assertFalse(np.array_equal(turned, aligned))
        upright = self.box((0, 1, 0, 1, 0, 1))
        union = selections_union_mask(self.context, [created, upright], rotation_angle=0.0)
        self.assertTrue(union[0:2, 0:2, 0:2].all())
        np.testing.assert_array_equal(
            union, turned | selections_union_mask(self.context, [upright], rotation_angle=0.0))

    def test_curve_contexts_have_no_spatial_mask(self):
        curve = {"view": "1d", "x_data": np.arange(6.), "y_data": np.arange(6.), "xlabel": "Energy (eV)"}
        self.assertIsNone(selections_union_mask(curve, []))
        self.assertIsNone(selections_union_mask(None, []))


class MissingSamplesMaskTests(unittest.TestCase):
    """过渡用的缺失体素掩码：full 里有限、reduced 里不存在的体素。"""

    def setUp(self):
        self.coords = {"X": np.arange(6.), "Y": np.arange(7.), "E": np.arange(8.)}
        self.volume = np.arange(6 * 7 * 8, dtype=float).reshape(6, 7, 8)
        self.context = {"view": "3d", "data": self.volume, "coords": self.coords,
                        "full_shape": (6, 7, 8)}

    def box(self, bounds, **changes):
        return replace(CropSelection("3d", ("X", "Y", "E"), tuple(bounds)), **changes)

    def test_crop_marks_everything_outside_the_kept_box(self):
        cropped = apply_selection(self.context, self.box((1, 4, 2, 5, 3, 7)))
        mask = missing_samples_mask(self.context, cropped)
        expected = np.ones(self.volume.shape, dtype=bool)
        expected[1:5, 2:6, 3:8] = False
        np.testing.assert_array_equal(mask, expected)
        self.assertEqual(int(mask.sum()), int(self.volume.size - cropped["data"].size))

    def test_erase_marks_only_the_erased_samples(self):
        erased = apply_selection(self.context, self.box((2, 3, 2, 3, 2, 3), operation="erase"))
        mask = missing_samples_mask(self.context, erased)
        expected = np.zeros(self.volume.shape, dtype=bool)
        expected[2:4, 2:4, 2:4] = True
        np.testing.assert_array_equal(mask, expected)
        self.assertEqual(int(mask.sum()), 8)

    def test_the_same_pair_answers_both_directions(self):
        # 退场（full = 来源页，reduced = 新页）与吸回（full = 新页，reduced = 上一页）
        # 在「整页 ↔ 裁剪页」这一对上问的是同一批体素，掩码落在完整一侧的网格上。
        cropped = apply_selection(self.context, self.box((1, 4, 2, 5, 3, 7)))
        removed = np.ones(self.volume.shape, dtype=bool)
        removed[1:5, 2:6, 3:8] = False
        np.testing.assert_array_equal(missing_samples_mask(self.context, cropped), removed)

    def test_compact_source_page_maps_by_relative_bounds(self):
        # 来源页本身已经是裁剪页：它的紧凑网格从 (1, 4, 2, 5, 3, 7) 开始，新页再在里面裁一次。
        source = apply_selection(self.context, self.box((1, 4, 2, 5, 3, 7)))
        reduced = apply_selection(source, self.box((2, 3, 3, 4, 4, 5)))
        mask = missing_samples_mask(source, reduced)
        expected = np.ones(source["data"].shape, dtype=bool)
        expected[1:3, 1:3, 1:3] = False
        np.testing.assert_array_equal(mask, expected)

    def test_non_finite_full_samples_are_never_marked(self):
        volume = self.volume.copy()
        volume[0, 0, 0] = np.nan
        full = dict(self.context, data=volume)
        cropped = apply_selection(self.context, self.box((1, 4, 2, 5, 3, 7)))
        mask = missing_samples_mask(full, cropped)
        self.assertFalse(bool(mask[0, 0, 0]))
        self.assertTrue(bool(mask[0, 1, 0]))

    def test_explicit_none_keys_are_treated_as_defaults(self):
        # 待播载荷按最小上下文保存：来源页本来就没有 full_shape / data_bounds，键在值为 None。
        cropped = apply_selection(self.context, self.box((1, 4, 2, 5, 3, 7)))
        minimal = {"data": self.volume, "full_shape": None, "data_bounds": None}
        mask = missing_samples_mask(minimal, cropped)
        expected = np.ones(self.volume.shape, dtype=bool)
        expected[1:5, 2:6, 3:8] = False
        np.testing.assert_array_equal(mask, expected)

    def test_zero_filled_corners_are_removed_only_with_the_valid_mask(self):
        # 旋转裁剪：紧凑数组是包围盒，选区外被填成 0。只看有限性时这些体素算「存在」，
        # 不会飞出也不会飞回；带有效掩码时它们按「被去掉」处理。
        selection = self.box((1, 4, 2, 5, 3, 7), rotation_angle=0.0)
        cropped = apply_selection(self.context, selection, rotation_angle=30.0)
        self.assertEqual(cropped["view"], "3d")
        valid = np.asarray(cropped["spatial_valid_mask"], dtype=bool)
        self.assertFalse(bool(valid.all()))
        self.assertTrue(bool((cropped["data"][~valid] == 0).all()))

        with_mask = missing_samples_mask(self.context, cropped)
        without = missing_samples_mask(
            self.context,
            {key: value for key, value in cropped.items() if key != "spatial_valid_mask"},
        )
        # 带掩码的结果只会更多：多出来的正是包围盒里被填零的体素。
        self.assertFalse(bool(np.any(without & ~with_mask)))
        extra = with_mask & ~without
        self.assertTrue(bool(extra.any()))
        bounds = cropped["data_bounds"]
        inside = np.zeros(self.volume.shape, dtype=bool)
        inside[bounds[0]:bounds[1] + 1, bounds[2]:bounds[3] + 1, bounds[4]:bounds[5] + 1] = True
        self.assertTrue(bool(np.all(inside[extra])))

    def test_mismatched_or_missing_contexts_return_none(self):
        cropped = apply_selection(self.context, self.box((1, 4, 2, 5, 3, 7)))
        other = dict(self.context, full_shape=(5, 7, 8), data=self.volume[:5])
        self.assertIsNone(missing_samples_mask(self.context, other))
        self.assertIsNone(missing_samples_mask(self.context, {"view": "3d"}))
        self.assertIsNone(missing_samples_mask(None, cropped))
        self.assertIsNone(
            missing_samples_mask(self.context, dict(cropped, data=cropped["data"][:2]))
        )
        self.assertIsNone(
            missing_samples_mask(self.context, dict(cropped, data=cropped["data"][:, :2]))
        )

class RetainedSamplesMaskTests(unittest.TestCase):
    """迁移与双向过渡共用的保留体素掩码：full 里有限、reduced 里依然存在。"""

    def setUp(self):
        self.coords = {"X": np.arange(6.), "Y": np.arange(7.), "E": np.arange(8.)}
        self.volume = np.arange(6 * 7 * 8, dtype=float).reshape(6, 7, 8)
        self.context = {"view": "3d", "data": self.volume, "coords": self.coords,
                        "full_shape": (6, 7, 8)}

    def box(self, bounds, **changes):
        return replace(CropSelection("3d", ("X", "Y", "E"), tuple(bounds)), **changes)

    def test_axis_aligned_crop_keeps_the_samples_inside_the_box(self):
        cropped = apply_selection(self.context, self.box((1, 4, 2, 5, 3, 7)))
        mask = retained_samples_mask(self.context, cropped)
        expected = np.zeros(self.volume.shape, dtype=bool)
        expected[1:5, 2:6, 3:8] = True
        np.testing.assert_array_equal(mask, expected)
        self.assertEqual(int(mask.sum()), int(cropped["data"].size))

    def test_erase_keeps_everything_outside_the_erased_box(self):
        erased = apply_selection(
            self.context, self.box((2, 3, 2, 3, 2, 3), operation="erase")
        )
        mask = retained_samples_mask(self.context, erased)
        expected = np.ones(self.volume.shape, dtype=bool)
        expected[2:4, 2:4, 2:4] = False
        np.testing.assert_array_equal(mask, expected)
        self.assertEqual(int(mask.sum()), int(self.volume.size - 8))

    def test_rotated_crop_excludes_the_zero_filled_corners(self):
        selection = self.box((1, 4, 2, 5, 3, 7), rotation_angle=0.0)
        cropped = apply_selection(self.context, selection, rotation_angle=30.0)
        valid = np.asarray(cropped["spatial_valid_mask"], dtype=bool)
        self.assertFalse(bool(valid.all()))
        mask = retained_samples_mask(self.context, cropped)
        bounds = cropped["data_bounds"]
        expected = np.zeros(self.volume.shape, dtype=bool)
        expected[
            bounds[0]:bounds[1] + 1,
            bounds[2]:bounds[3] + 1,
            bounds[4]:bounds[5] + 1,
        ] = np.isfinite(cropped["data"]) & valid
        np.testing.assert_array_equal(mask, expected)
        # 包围盒里被填零的角落不参与保留：它们不在迁移 / 滑移的可见集合里。
        inside = np.zeros(self.volume.shape, dtype=bool)
        inside[bounds[0]:bounds[1] + 1, bounds[2]:bounds[3] + 1, bounds[4]:bounds[5] + 1] = True
        self.assertTrue(bool(np.any(inside & ~mask)))

    def test_non_finite_full_samples_are_never_retained(self):
        volume = self.volume.copy()
        volume[1, 2, 3] = np.nan
        full = dict(self.context, data=volume)
        cropped = apply_selection(self.context, self.box((0, 4, 0, 5, 0, 7)))
        mask = retained_samples_mask(full, cropped)
        self.assertFalse(bool(mask[1, 2, 3]))
        self.assertTrue(bool(mask[1, 2, 4]))

    def test_stacked_crops_keep_only_the_final_intersection(self):
        first = apply_selection(self.context, self.box((1, 4, 2, 5, 3, 7)))
        second = apply_selection(first, self.box((2, 3, 3, 4, 4, 5)))
        mask = retained_samples_mask(first, second)
        expected = np.zeros(first["data"].shape, dtype=bool)
        expected[1:3, 1:3, 1:3] = True
        np.testing.assert_array_equal(mask, expected)

        chain = apply_crop_regions(
            self.context,
            [self.box((1, 4, 2, 5, 3, 7)).to_dict(),
             self.box((2, 3, 3, 4, 4, 5)).to_dict()],
        )
        full_mask = retained_samples_mask(self.context, chain)
        expected_full = np.zeros(self.volume.shape, dtype=bool)
        expected_full[2:4, 3:5, 4:6] = True
        np.testing.assert_array_equal(full_mask, expected_full)

    def test_mismatched_or_missing_contexts_return_none(self):
        cropped = apply_selection(self.context, self.box((1, 4, 2, 5, 3, 7)))
        other = dict(self.context, full_shape=(5, 7, 8), data=self.volume[:5])
        self.assertIsNone(retained_samples_mask(self.context, other))
        self.assertIsNone(retained_samples_mask(None, cropped))
        self.assertIsNone(
            retained_samples_mask(self.context, dict(cropped, data=cropped["data"][:2]))
        )


class DiffSamplesMaskTests(unittest.TestCase):
    """两张同源三维页的体素差：退场抽样源与吸回抽样源。"""

    def setUp(self):
        self.coords = {"X": np.arange(6.), "Y": np.arange(7.), "E": np.arange(8.)}
        self.volume = np.arange(6 * 7 * 8, dtype=float).reshape(6, 7, 8)
        self.context = {"view": "3d", "data": self.volume, "coords": self.coords,
                        "full_shape": (6, 7, 8)}

    def box(self, bounds, **changes):
        return replace(CropSelection("3d", ("X", "Y", "E"), tuple(bounds)), **changes)

    def test_parent_to_child_reports_removed_and_no_added(self):
        child = apply_selection(self.context, self.box((1, 4, 2, 5, 3, 7)))
        diff = diff_samples_masks(self.context, child)
        expected = np.ones(self.volume.shape, dtype=bool)
        expected[1:5, 2:6, 3:8] = False
        np.testing.assert_array_equal(diff["removed_in_old"], expected)
        self.assertFalse(bool(diff["added_in_new"].any()))
        self.assertTrue(diff["has_removed"])
        self.assertFalse(diff["has_added"])

    def test_child_to_parent_reports_added_and_no_removed(self):
        child = apply_selection(self.context, self.box((1, 4, 2, 5, 3, 7)))
        diff = diff_samples_masks(child, self.context)
        self.assertFalse(bool(diff["removed_in_old"].any()))
        expected = np.zeros(self.volume.shape, dtype=bool)
        expected[1:5, 2:6, 3:8] = True
        np.testing.assert_array_equal(diff["added_in_new"], ~expected)
        self.assertFalse(diff["has_removed"])
        self.assertTrue(diff["has_added"])

    def test_ancestor_to_grandchild_only_reports_the_outer_ring(self):
        middle = apply_selection(self.context, self.box((1, 4, 2, 5, 3, 7)))
        leaf = apply_selection(middle, self.box((2, 3, 3, 4, 4, 5)))
        diff = diff_samples_masks(self.context, leaf)
        expected = np.ones(self.volume.shape, dtype=bool)
        expected[2:4, 3:5, 4:6] = False
        np.testing.assert_array_equal(diff["removed_in_old"], expected)
        self.assertFalse(bool(diff["added_in_new"].any()))
        # 反过来：祖先相对孙页只多不少，新增掩码正好是孙页那块以外的全部体素。
        reverse = diff_samples_masks(leaf, self.context)
        self.assertFalse(bool(reverse["removed_in_old"].any()))
        self.assertTrue(reverse["has_added"])
        expected_added = np.ones(self.volume.shape, dtype=bool)
        expected_added[2:4, 3:5, 4:6] = False
        np.testing.assert_array_equal(reverse["added_in_new"], expected_added)
        self.assertEqual(
            int(reverse["added_in_new"].sum()),
            int(self.volume.size - leaf["data"].size),
        )

    def test_sibling_crops_report_both_directions(self):
        first = apply_selection(self.context, self.box((0, 3, 0, 3, 0, 3)))
        second = apply_selection(self.context, self.box((2, 5, 2, 5, 2, 5)))
        diff = diff_samples_masks(first, second)
        # first 网格上，落在 second 框里的那一段（本地 2:4）仍然存在，其余被去掉。
        expected_removed = np.ones(first["data"].shape, dtype=bool)
        expected_removed[2:4, 2:4, 2:4] = False
        np.testing.assert_array_equal(diff["removed_in_old"], expected_removed)
        # second 网格上，本地 0:2 与 first 重叠，其余是新出现的体素。
        expected_added = np.ones(second["data"].shape, dtype=bool)
        expected_added[0:2, 0:2, 0:2] = False
        np.testing.assert_array_equal(diff["added_in_new"], expected_added)
        self.assertTrue(diff["has_removed"])
        self.assertTrue(diff["has_added"])

    def test_disjoint_sibling_crops_report_everything_on_both_sides(self):
        first = apply_selection(self.context, self.box((0, 1, 0, 1, 0, 1)))
        second = apply_selection(self.context, self.box((4, 5, 5, 6, 6, 7)))
        diff = diff_samples_masks(first, second)
        self.assertTrue(bool(diff["removed_in_old"].all()))
        self.assertTrue(bool(diff["added_in_new"].all()))
        self.assertEqual(int(diff["removed_in_old"].sum()), int(first["data"].size))
        self.assertEqual(int(diff["added_in_new"].sum()), int(second["data"].size))

    def test_identical_pages_have_an_empty_diff(self):
        child = apply_selection(self.context, self.box((1, 4, 2, 5, 3, 7)))
        diff = diff_samples_masks(child, child)
        self.assertFalse(diff["has_removed"])
        self.assertFalse(diff["has_added"])
        self.assertFalse(bool(diff["removed_in_old"].any()))
        self.assertFalse(bool(diff["added_in_new"].any()))
        # 存在性只看有限 / 有效，不看强度值：同一网格里换数值不算差异。
        scaled = dict(child, data=np.asarray(child["data"]) * 2.0)
        self.assertFalse(diff_samples_masks(child, scaled)["has_removed"])
        self.assertFalse(diff_samples_masks(child, scaled)["has_added"])

    def test_rotated_crops_ignore_invalid_corners_on_both_sides(self):
        first = apply_selection(
            self.context, self.box((1, 4, 2, 5, 3, 7), rotation_angle=0.0),
            rotation_angle=30.0,
        )
        valid = np.asarray(first["spatial_valid_mask"], dtype=bool)
        self.assertFalse(bool(valid.all()))
        diff = diff_samples_masks(first, first)
        # 两侧都按「有限且有效」判定存在性：填零角落既不算被去掉也不算新出现。
        self.assertFalse(diff["has_removed"])
        self.assertFalse(diff["has_added"])
        np.testing.assert_array_equal(
            diff["removed_in_old"], np.zeros(first["data"].shape, dtype=bool)
        )
        # 同一网格里换强度值不算差异。
        changed = diff_samples_masks(first, dict(first, data=np.abs(first["data"])))
        self.assertFalse(changed["has_removed"])
        self.assertFalse(changed["has_added"])

    def test_mismatched_full_shape_or_invalid_bounds_return_none(self):
        child = apply_selection(self.context, self.box((1, 4, 2, 5, 3, 7)))
        self.assertIsNone(diff_samples_masks(self.context, None))
        self.assertIsNone(diff_samples_masks(None, child))
        self.assertIsNone(
            diff_samples_masks(
                dict(self.context, full_shape=(6, 7, 9), data=self.volume), child
            )
        )
        for bounds in ((-1, 4, 0, 5, 0, 7), (0, 100, 0, 5, 0, 7), (1, 4, 2, 5, 3, 7)):
            with self.subTest(bounds=bounds):
                broken = dict(self.context, data_bounds=bounds)
                self.assertIsNone(diff_samples_masks(broken, child))
        self.assertIsNone(diff_samples_masks(self.context, {"data": np.zeros((6, 7))}))


if __name__ == "__main__":
    unittest.main()
