"""绘制比例：默认三分支、世界长度与 spacing、二维宽高比。"""
import unittest

import numpy as np

from bandscope.core import drawing_ratio as ratio


def coords(x, y, e):
    return {"X": np.asarray(x, dtype=float), "Y": np.asarray(y, dtype=float),
            "E": np.asarray(e, dtype=float)}


class DefaultBranchTests(unittest.TestCase):
    def test_three_axes_same_unit_use_physical_spans(self):
        values = coords(np.linspace(-1.0, 1.0, 21), np.linspace(-2.0, 2.0, 41),
                        np.linspace(-0.5, 0.5, 11))
        result = ratio.resolve_default(
            values,
            {"X": "file", "Y": "file", "E": "file"},
            {"X": "eV", "Y": "eV", "E": "eV"},
        )
        self.assertEqual(result.branch, ratio.BRANCH_SAME_UNIT)
        lengths = result.lengths
        self.assertAlmostEqual(max(lengths), ratio.WORLD_SPAN)
        self.assertAlmostEqual(lengths[1] / lengths[0], 4.0 / 2.0)
        self.assertAlmostEqual(lengths[2] / lengths[0], 1.0 / 2.0)

    def test_pair_shares_unit_and_third_takes_the_average(self):
        values = coords(np.linspace(-1.0, 1.0, 21), np.linspace(-2.0, 2.0, 41),
                        np.arange(25, dtype=float))
        result = ratio.resolve_default(
            values,
            {"X": "file", "Y": "file", "E": "index"},
            {"X": "Å⁻¹", "Y": "Å⁻¹", "E": None},
        )
        self.assertEqual(result.branch, ratio.BRANCH_PAIR_AVERAGE)
        lengths = result.lengths
        self.assertAlmostEqual(lengths[1] / lengths[0], 2.0)
        self.assertAlmostEqual(lengths[2], 0.5 * (lengths[0] + lengths[1]))
        self.assertAlmostEqual(max(lengths), ratio.WORLD_SPAN)

    def test_pair_branch_also_applies_when_third_axis_has_another_unit(self):
        values = coords(np.linspace(-1.0, 1.0, 21), np.linspace(-2.0, 2.0, 41),
                        np.linspace(-1.0, 1.0, 25))
        result = ratio.resolve_default(
            values,
            {"X": "file", "Y": "file", "E": "file"},
            {"X": "Å⁻¹", "Y": "Å⁻¹", "E": "eV"},
        )
        self.assertEqual(result.branch, ratio.BRANCH_PAIR_AVERAGE)
        self.assertAlmostEqual(result.lengths[2],
                               0.5 * (result.lengths[0] + result.lengths[1]))

    def test_pair_may_be_x_and_energy(self):
        values = coords(np.linspace(0.0, 2.0, 21), np.linspace(0.0, 3.0, 31),
                        np.linspace(0.0, 4.0, 41))
        result = ratio.resolve_default(
            values,
            {"X": "file", "Y": "index", "E": "file"},
            {"X": "eV", "Y": None, "E": "eV"},
        )
        self.assertEqual(result.branch, ratio.BRANCH_PAIR_AVERAGE)
        self.assertAlmostEqual(result.lengths[2] / result.lengths[0], 2.0)
        self.assertAlmostEqual(result.lengths[1],
                               0.5 * (result.lengths[0] + result.lengths[2]))

    def test_missing_units_fall_back_to_equal_lengths(self):
        values = coords(np.arange(150.0), np.arange(200.0), np.arange(25.0))
        result = ratio.resolve_default(
            values,
            {"X": "index", "Y": "index", "E": "index"},
            {"X": None, "Y": None, "E": None},
        )
        self.assertEqual(result.branch, ratio.BRANCH_EQUAL)
        self.assertEqual(result.lengths, (ratio.WORLD_SPAN,) * 3)

    def test_three_different_units_fall_back_to_equal_lengths(self):
        values = coords(np.linspace(0, 1, 11), np.linspace(0, 1, 11), np.linspace(0, 1, 11))
        result = ratio.resolve_default(
            values,
            {"X": "file", "Y": "file", "E": "file"},
            {"X": "Å⁻¹", "Y": "deg", "E": "eV"},
        )
        self.assertEqual(result.branch, ratio.BRANCH_EQUAL)

    def test_index_fallback_axis_is_unitless_even_with_declared_unit(self):
        values = coords(np.linspace(-1.0, 1.0, 21), np.arange(40.0), np.arange(25.0))
        result = ratio.resolve_default(
            values,
            {"X": "file", "Y": "index", "E": "index"},
            {"X": "Å⁻¹", "Y": "Å⁻¹", "E": None},
        )
        self.assertEqual(result.branch, ratio.BRANCH_EQUAL)

    def test_single_sample_axis_has_no_physical_basis(self):
        values = coords(np.linspace(-1.0, 1.0, 21), np.linspace(-2.0, 2.0, 21),
                        np.array([0.0]))
        result = ratio.resolve_default(
            values,
            {"X": "file", "Y": "file", "E": "file"},
            {"X": "eV", "Y": "eV", "E": "eV"},
        )
        # E 只有一个采样点：没有物理依据，但 X / Y 仍同单位 → 两轴按物理比例，
        # 第三轴取平均，而不是退回立方体。
        self.assertFalse(result.axis("E").physical)
        self.assertEqual(result.branch, ratio.BRANCH_PAIR_AVERAGE)
        self.assertAlmostEqual(result.lengths[1] / result.lengths[0], 2.0)
        self.assertAlmostEqual(result.lengths[2],
                               0.5 * (result.lengths[0] + result.lengths[1]))

    def test_units_compare_case_insensitively_but_not_by_synonym(self):
        values = coords(np.linspace(0, 1, 5), np.linspace(0, 2, 5), np.linspace(0, 1, 5))
        same = ratio.resolve_default(
            values, {"X": "file", "Y": "file", "E": "index"},
            {"X": "eV", "Y": "EV", "E": None},
        )
        self.assertEqual(same.branch, ratio.BRANCH_PAIR_AVERAGE)
        different = ratio.resolve_default(
            values, {"X": "file", "Y": "file", "E": "index"},
            {"X": "Å⁻¹", "Y": "1/Å", "E": None},
        )
        self.assertEqual(different.branch, ratio.BRANCH_EQUAL)

    def test_non_uniform_axis_uses_first_last_span(self):
        values = coords(np.array([0.0, 1.0, 5.0]), np.array([0.0, 1.0]),
                        np.array([0.0, 1.0]))
        self.assertAlmostEqual(ratio.axis_span(values["X"]), 5.0)
        result = ratio.resolve_default(
            values, {"X": "file", "Y": "file", "E": "file"},
            {"X": "eV", "Y": "eV", "E": "eV"},
        )
        self.assertAlmostEqual(result.lengths[0] / result.lengths[1], 5.0)

    def test_degenerate_coordinates_do_not_raise(self):
        result = ratio.resolve_default(
            {"X": None, "Y": np.array([np.nan, 1.0]), "E": np.array([0.0])},
            {"X": "file", "Y": "file", "E": "file"},
            {"X": "eV", "Y": "eV", "E": "eV"},
        )
        self.assertEqual(result.branch, ratio.BRANCH_EQUAL)
        self.assertEqual(result.lengths, (ratio.WORLD_SPAN,) * 3)

    def test_default_lengths_is_the_resolved_lengths(self):
        values = coords(np.linspace(0, 1, 5), np.linspace(0, 2, 5), np.linspace(0, 1, 5))
        self.assertEqual(
            ratio.default_lengths(values, {"X": "file", "Y": "file", "E": "file"},
                                  {"X": "eV", "Y": "eV", "E": "eV"}),
            ratio.resolve_default(values, {"X": "file", "Y": "file", "E": "file"},
                                  {"X": "eV", "Y": "eV", "E": "eV"}).lengths,
        )


class RatioStateTests(unittest.TestCase):
    def test_default_ratio_is_all_ones(self):
        self.assertEqual(ratio.DrawingRatio().as_tuple(), (1.0, 1.0, 1.0))
        self.assertTrue(ratio.DrawingRatio().is_default())
        self.assertTrue(ratio.is_default(None))

    def test_with_axis_replaces_only_one_axis(self):
        updated = ratio.DrawingRatio().with_axis("E", 2.5)
        self.assertEqual(updated.as_tuple(), (1.0, 1.0, 2.5))
        self.assertFalse(updated.is_default())

    def test_with_axis_rejects_unknown_axis(self):
        with self.assertRaises(ValueError):
            ratio.DrawingRatio().with_axis("T", 2.0)

    def test_invalid_values_are_rejected(self):
        for bad in (0.0, -1.0, float("nan"), float("inf"), 1e9, "abc", None):
            with self.assertRaises(ValueError):
                ratio.DrawingRatio(x=bad)

    def test_from_mapping_defaults_missing_axes(self):
        self.assertEqual(ratio.DrawingRatio.from_mapping({"y": 2.0}).as_tuple(),
                         (1.0, 2.0, 1.0))
        self.assertEqual(ratio.DrawingRatio.from_mapping(None).as_tuple(),
                         (1.0, 1.0, 1.0))

    def test_mapping_round_trip(self):
        original = ratio.DrawingRatio(x=0.5, y=1.25, e=3.0)
        self.assertEqual(ratio.DrawingRatio.from_mapping(original.as_mapping()), original)

    def test_snapped_ratio_returns_to_default(self):
        self.assertEqual(ratio.snapped_ratio(1.005), 1.0)
        self.assertEqual(ratio.snapped_ratio(0.995), 1.0)
        self.assertEqual(ratio.snapped_ratio(1.2), 1.2)


class WorldGeometryTests(unittest.TestCase):
    def test_world_lengths_multiplies_default(self):
        default = (200.0, 100.0, 50.0)
        self.assertEqual(
            ratio.world_lengths(ratio.DrawingRatio(x=2.0, y=0.5, e=1.0), default),
            (400.0, 50.0, 50.0),
        )

    def test_world_spacing_matches_legacy_for_equal_lengths(self):
        full_shape = (150, 150, 200)
        self.assertEqual(
            ratio.world_spacing(full_shape, (200.0, 200.0, 200.0)),
            ratio.legacy_full_spacing(full_shape),
        )

    def test_world_spacing_uses_one_for_single_sample_axis(self):
        self.assertEqual(ratio.world_spacing((1, 5, 3), (200.0, 200.0, 200.0)),
                         (1.0, 50.0, 100.0))

    def test_logical_and_world_bounds_are_inverse(self):
        spacing = (2.0, 0.5, 4.0)
        shape = (10, 20, 30)
        bounds = [1.0, 8.0, 2.0, 15.0, 3.0, 25.0]
        world = ratio.logical_to_world(bounds, spacing, shape=shape)
        self.assertEqual(world, [2.0, 16.0, 1.0, 7.5, 12.0, 100.0])
        self.assertEqual(ratio.world_to_logical(world, spacing, shape=shape), bounds)

    def test_logical_bounds_clamp_to_the_domain(self):
        world = ratio.logical_to_world([-5.0, 50.0, 0.0, 3.0, 0.0, 1.0],
                                       (2.0, 2.0, 2.0), shape=(4, 5, 6))
        self.assertEqual(world, [0.0, 6.0, 0.0, 6.0, 0.0, 2.0])

    def test_bounds_helpers_accept_none(self):
        self.assertIsNone(ratio.logical_to_world(None, (1.0, 1.0, 1.0)))
        self.assertIsNone(ratio.world_to_logical(None, (1.0, 1.0, 1.0)))


class AspectTests(unittest.TestCase):
    def setUp(self):
        self.values = coords(np.linspace(-1.0, 1.0, 21), np.linspace(-1.0, 1.0, 21),
                             np.linspace(-0.5, 0.5, 11))
        self.lengths = (200.0, 200.0, 100.0)

    def test_equal_physical_scale_gives_unit_aspect(self):
        self.assertAlmostEqual(ratio.aspect_2d(("X", "Y"), self.values, self.lengths), 1.0)

    def test_energy_slice_aspect_follows_world_lengths(self):
        # XZ：横轴 X 每单位 100 世界单位，纵轴 E 每单位 100/1.0 = 100 → 1.0
        self.assertAlmostEqual(ratio.slice_aspect(1, self.values, self.lengths), 1.0)
        # YZ 同理
        self.assertAlmostEqual(ratio.slice_aspect(0, self.values, self.lengths), 1.0)

    def test_stretched_axis_changes_aspect(self):
        stretched = (200.0, 200.0, 400.0)
        self.assertAlmostEqual(ratio.slice_aspect(1, self.values, stretched), 4.0)

    def test_degenerate_span_falls_back_to_one(self):
        values = coords(np.array([0.0]), np.linspace(0, 1, 5), np.linspace(0, 1, 5))
        self.assertEqual(ratio.aspect_2d(("X", "Y"), values, self.lengths), 1.0)

    def test_unknown_slice_axis_uses_the_xy_pair(self):
        self.assertEqual(ratio.slice_aspect("nope", self.values, self.lengths),
                         ratio.slice_aspect(2, self.values, self.lengths))


class RotationGateTests(unittest.TestCase):
    def test_same_or_missing_units_allow_rotation(self):
        self.assertTrue(ratio.rotation_allowed({"X": "Å⁻¹", "Y": "Å⁻¹"}))
        self.assertTrue(ratio.rotation_allowed({"X": None, "Y": None}))
        self.assertTrue(ratio.rotation_allowed({}))

    def test_different_units_block_rotation(self):
        self.assertFalse(ratio.rotation_allowed({"X": "Å⁻¹", "Y": "deg"}))
        self.assertFalse(ratio.rotation_allowed({"X": "Å⁻¹", "Y": None}))

    def test_units_compare_case_insensitively(self):
        self.assertTrue(ratio.rotation_allowed({"X": "eV", "Y": "EV"}))

    def test_stretching_x_and_y_apart_blocks_rotation(self):
        self.assertTrue(ratio.rotation_allowed({}, ratio.DrawingRatio(x=2.0, y=2.0)))
        self.assertFalse(ratio.rotation_allowed({}, ratio.DrawingRatio(x=2.0)))
        self.assertFalse(ratio.rotation_allowed({}, ratio.DrawingRatio(y=0.5)))

    def test_equal_scales_diagnostic(self):
        values = coords(np.linspace(-1.0, 1.0, 21), np.linspace(-2.0, 2.0, 21),
                        np.linspace(0.0, 1.0, 11))
        self.assertTrue(ratio.xy_scales_equal(values, (200.0, 400.0, 200.0)))
        self.assertFalse(ratio.xy_scales_equal(values, (200.0, 200.0, 200.0)))


if __name__ == "__main__":
    unittest.main()
