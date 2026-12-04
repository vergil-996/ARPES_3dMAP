# -*- coding: utf-8 -*-
"""入场叠加层协议与宿主抽样：校验、几何、默认钩子、抽样与场景坐标换算。"""
import unittest
from unittest import mock

import numpy as np

from bandscope.extensions.api import (
    INTRO_SHAPE_CUBE,
    INTRO_SHAPE_POINT,
    MAX_INTRO_POINTS,
    Plugin,
    VolumeIntroError,
    VolumeIntroPoints,
    VolumeIntroSource,
    validate_volume_intro_points,
)
from bandscope.extensions.compat import (
    SUPPORTED_API_VERSIONS,
    SUPPORTED_CAPABILITIES,
    evaluate_compatibility,
)
from bandscope.extensions.volume_intro import (
    DEFAULT_INTRO_FLOOR,
    display_positions,
    intro_world_positions,
    sample_intro_targets,
)

LEVEL_INFO = {
    "black_value": 0.0,
    "white_value": 1.0,
    "gamma_power": 1.0,
    "colormap_start": 0.0,
    "colormap_end": 1.0,
}


def valid_points(count=4):
    return VolumeIntroPoints(
        positions=np.arange(count * 3, dtype=np.float64).reshape(count, 3),
        scalars=np.linspace(0.0, 1.0, count),
        opacity=0.8,
        size=1.0,
        shape=INTRO_SHAPE_CUBE,
    )


class ValidationTests(unittest.TestCase):
    def test_valid_points_are_frozen_as_float32(self):
        validated = validate_volume_intro_points(valid_points())
        self.assertEqual(validated.positions.dtype, np.float32)
        self.assertEqual(validated.scalars.dtype, np.float32)
        self.assertFalse(validated.positions.flags.writeable)
        self.assertFalse(validated.scalars.flags.writeable)
        self.assertAlmostEqual(validated.opacity, 0.8)
        self.assertEqual(validated.shape, INTRO_SHAPE_CUBE)

    def test_values_are_clamped_instead_of_rejected(self):
        points = VolumeIntroPoints(
            positions=np.zeros((3, 3)),
            scalars=np.array([-1.0, 0.5, 4.0]),
            opacity=7.0,
            size=0.0,
            shape=INTRO_SHAPE_POINT,
        )
        validated = validate_volume_intro_points(points)
        np.testing.assert_allclose(validated.scalars, [0.0, 0.5, 1.0])
        self.assertEqual(validated.opacity, 1.0)
        self.assertGreater(validated.size, 0.0)
        self.assertEqual(validated.shape, INTRO_SHAPE_POINT)

    def test_scalars_are_optional(self):
        validated = validate_volume_intro_points(
            VolumeIntroPoints(positions=np.zeros((2, 3)))
        )
        self.assertIsNone(validated.scalars)

    def test_wrong_type_is_rejected(self):
        for value in (None, {"positions": np.zeros((2, 3))}, np.zeros((2, 3))):
            with self.subTest(value=type(value).__name__):
                with self.assertRaises(VolumeIntroError):
                    validate_volume_intro_points(value)

    def test_wrong_shapes_are_rejected(self):
        for positions in (np.zeros(3), np.zeros((4, 2)), np.zeros((2, 3, 1))):
            with self.subTest(shape=np.asarray(positions).shape):
                with self.assertRaises(VolumeIntroError):
                    validate_volume_intro_points(VolumeIntroPoints(positions=positions))

    def test_empty_and_oversized_sets_are_rejected(self):
        with self.assertRaises(VolumeIntroError):
            validate_volume_intro_points(VolumeIntroPoints(positions=np.zeros((0, 3))))
        with self.assertRaises(VolumeIntroError):
            validate_volume_intro_points(valid_points(5), max_points=4)

    def test_non_finite_positions_are_rejected(self):
        positions = np.zeros((3, 3))
        positions[1, 2] = np.nan
        with self.assertRaises(VolumeIntroError):
            validate_volume_intro_points(VolumeIntroPoints(positions=positions))
        positions[1, 2] = np.inf
        with self.assertRaises(VolumeIntroError):
            validate_volume_intro_points(VolumeIntroPoints(positions=positions))

    def test_scalar_problems_are_rejected(self):
        with self.assertRaises(VolumeIntroError):
            validate_volume_intro_points(
                VolumeIntroPoints(positions=np.zeros((3, 3)), scalars=np.zeros(2))
            )
        with self.assertRaises(VolumeIntroError):
            validate_volume_intro_points(
                VolumeIntroPoints(positions=np.zeros((3, 3)), scalars=np.array([0.0, np.nan, 1.0]))
            )

    def test_invalid_scalars_are_rejected(self):
        for opacity, size in ((float("nan"), 1.0), (1.0, float("inf")), ("x", 1.0), (1.0, None)):
            with self.subTest(opacity=opacity, size=size):
                with self.assertRaises(VolumeIntroError):
                    validate_volume_intro_points(
                        VolumeIntroPoints(positions=np.zeros((2, 3)), opacity=opacity, size=size)
                    )

    def test_unknown_shape_is_rejected(self):
        with self.assertRaises(VolumeIntroError):
            validate_volume_intro_points(
                VolumeIntroPoints(positions=np.zeros((2, 3)), shape="pyramid")
            )


class GeometryTests(unittest.TestCase):
    def test_extent_center_and_half_diagonal(self):
        source = VolumeIntroSource(
            plugin_id="p",
            source_token="t",
            shape=(11, 21, 6),
            spacing=(2.0, 1.0, 4.0),
            origin=(10.0, 20.0, 30.0),
        )
        np.testing.assert_allclose(source.extent, [20.0, 20.0, 20.0])
        np.testing.assert_allclose(source.center, [20.0, 30.0, 40.0])
        self.assertAlmostEqual(source.half_diagonal, float(np.sqrt(3.0) * 10.0))
        self.assertEqual(source.point_count, 0)
        self.assertEqual(source.max_points, MAX_INTRO_POINTS)

    def test_single_voxel_axis_has_no_extent(self):
        source = VolumeIntroSource(
            plugin_id="p", source_token="t", shape=(1, 5, 5), spacing=(3.0, 1.0, 1.0)
        )
        np.testing.assert_allclose(source.extent, [0.0, 4.0, 4.0])


class DefaultHookTests(unittest.TestCase):
    class Minimal(Plugin):
        def create_panel(self, host):
            return None

    def test_old_plugins_do_not_take_part(self):
        plugin = self.Minimal()
        self.assertEqual(plugin.volume_intro_point_count(), 0)
        self.assertEqual(plugin.volume_intro_duration(), 0.0)
        self.assertIsNone(plugin.volume_intro_frame(None, 0.5))
        # 生命周期钩子默认什么都不做，旧插件不会因为它们被迫实现新方法。
        self.assertIsNone(plugin.on_volume_intro_started(None))
        self.assertIsNone(plugin.on_volume_intro_finished(None, completed=True))


class CompatibilityTests(unittest.TestCase):
    def test_api_four_and_the_capability_are_supported(self):
        self.assertIn(4, SUPPORTED_API_VERSIONS)
        self.assertIn("volume_intro_overlay", SUPPORTED_CAPABILITIES)
        verdict = evaluate_compatibility(
            name="体素蜂群入场",
            requires_app=">=1.24.0,<2.0.0",
            api_version=4,
            capabilities=("volume_intro_overlay",),
            app_version="1.24.0",
        )
        self.assertTrue(verdict.ok, verdict.reason)

    def test_unknown_capability_is_still_refused(self):
        verdict = evaluate_compatibility(
            name="x",
            requires_app=">=1.24.0",
            api_version=4,
            capabilities=("volume_intro_overlay", "time_travel"),
            app_version="1.24.0",
        )
        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.missing_capabilities, ("time_travel",))


class DisplayPositionTests(unittest.TestCase):
    def test_positions_follow_black_white_and_gamma(self):
        info = dict(LEVEL_INFO, black_value=10.0, white_value=20.0, gamma_power=2.0)
        np.testing.assert_allclose(
            display_positions(np.array([5.0, 10.0, 15.0, 20.0, 25.0]), info),
            [0.0, 0.0, 0.25, 1.0, 1.0],
        )

    def test_degenerate_range_does_not_divide_by_zero(self):
        info = dict(LEVEL_INFO, black_value=3.0, white_value=3.0)
        self.assertTrue(np.all(np.isfinite(display_positions(np.array([1.0, 3.0, 9.0]), info))))


class SamplerTests(unittest.TestCase):
    def test_count_uniqueness_and_weight_range(self):
        data = np.random.default_rng(0).random((20, 20, 20)).astype(np.float32)
        indices, weights = sample_intro_targets(data, LEVEL_INFO, count=500, seed=1)
        self.assertEqual(indices.shape, (500,))
        self.assertEqual(len(set(indices.tolist())), 500)
        self.assertTrue(np.all(indices >= 0) and np.all(indices < data.size))
        self.assertTrue(np.all(weights > DEFAULT_INTRO_FLOOR))
        self.assertTrue(np.all(weights <= 1.0))
        # 权重就是被抽中体素的显示位置。
        np.testing.assert_allclose(weights, display_positions(data.reshape(-1)[indices], LEVEL_INFO))

    def test_same_seed_repeats_and_other_seed_differs(self):
        data = np.random.default_rng(1).random((16, 16, 16)).astype(np.float32)
        first = sample_intro_targets(data, LEVEL_INFO, count=200, seed=7)[0]
        again = sample_intro_targets(data, LEVEL_INFO, count=200, seed=7)[0]
        other = sample_intro_targets(data, LEVEL_INFO, count=200, seed=8)[0]
        np.testing.assert_array_equal(first, again)
        self.assertFalse(np.array_equal(first, other))

    def test_bright_voxels_are_preferred(self):
        data = np.full((4, 4, 6), 0.13, dtype=np.float32)
        data[1, 2, :] = 1.0
        indices, weights = sample_intro_targets(data, LEVEL_INFO, count=20, seed=3)
        self.assertEqual(indices.size, 20)
        bright_share = float(np.mean(weights > 0.99))
        # 均匀抽样时 20 个里期望只有 20 * 6 / 96 ≈ 1.25 个亮体素；加权后 6 个全部入选。
        # 无放回抽样的占比上限是 6 / 20，所以断言「全部入选」而不是某个更高的占比。
        self.assertEqual(int(np.count_nonzero(weights > 0.99)), 6)
        self.assertGreater(bright_share, 6.0 / data.size)

    def test_background_only_data_falls_back_to_uniform(self):
        data = np.zeros((6, 6, 6), dtype=np.float32)
        indices, weights = sample_intro_targets(data, LEVEL_INFO, count=10, seed=0)
        self.assertEqual(indices.size, 10)
        self.assertTrue(np.all(weights == 0.0))

    def test_missing_voxels_are_never_sampled(self):
        data = np.random.default_rng(2).random((10, 10, 10)).astype(np.float32)
        data[:5] = np.nan
        indices, _weights = sample_intro_targets(data, LEVEL_INFO, count=300, seed=0)
        self.assertTrue(np.all(np.isfinite(data.reshape(-1)[indices])))

    def test_count_is_capped_by_the_candidate_pool(self):
        data = np.full((3, 3, 3), 0.9, dtype=np.float32)
        indices, _weights = sample_intro_targets(data, LEVEL_INFO, count=1000, seed=0)
        self.assertEqual(indices.size, 27)

    def test_non_positive_count_and_wrong_rank(self):
        data = np.zeros((4, 4, 4), dtype=np.float32)
        indices, weights = sample_intro_targets(data, LEVEL_INFO, count=0)
        self.assertEqual(indices.size, 0)
        self.assertEqual(weights.size, 0)
        with self.assertRaises(ValueError):
            sample_intro_targets(np.zeros((4, 4)), LEVEL_INFO, count=5)

    def test_all_missing_data_yields_nothing(self):
        data = np.full((4, 4, 4), np.nan, dtype=np.float32)
        indices, weights = sample_intro_targets(data, LEVEL_INFO, count=10)
        self.assertEqual(indices.size, 0)
        self.assertEqual(weights.size, 0)

    def test_candidate_cap_bounds_the_work_on_huge_volumes(self):
        data = np.random.default_rng(4).random((10, 10, 10)).astype(np.float32)
        with mock.patch("bandscope.extensions.volume_intro.MAX_INTRO_CANDIDATES", 100):
            indices, _weights = sample_intro_targets(data, LEVEL_INFO, count=50, seed=0)
        self.assertEqual(indices.size, 50)
        # 步长为 10：候选只取每 10 个体素里的第一个。
        self.assertTrue(np.all(indices % 10 == 0))


class WorldPositionTests(unittest.TestCase):
    def test_flat_index_maps_to_xyz_in_c_order(self):
        shape = (3, 4, 5)
        indices = np.array([0, 1, 5, 6, 59], dtype=np.int64)
        world = intro_world_positions(indices, shape, origin=(0.0, 0.0, 0.0), spacing=(2.0, 3.0, 4.0))
        np.testing.assert_allclose(
            world,
            [
                [0.0, 0.0, 0.0],
                [0.0, 0.0, 4.0],
                [0.0, 3.0, 0.0],
                [0.0, 3.0, 4.0],
                [4.0, 9.0, 16.0],
            ],
        )

    def test_origin_shifts_every_point(self):
        world = intro_world_positions(
            np.array([7], dtype=np.int64), (2, 2, 2), origin=(10.0, 20.0, 30.0), spacing=(1.0, 1.0, 1.0)
        )
        np.testing.assert_allclose(world, [[11.0, 21.0, 31.0]])

    def test_empty_and_invalid_input(self):
        empty = intro_world_positions(np.zeros(0, dtype=np.int64), (2, 2, 2), origin=(0, 0, 0), spacing=(1, 1, 1))
        self.assertEqual(empty.shape, (0, 3))
        with self.assertRaises(ValueError):
            intro_world_positions(np.array([0]), (2, 2), origin=(0, 0, 0), spacing=(1, 1, 1))
        with self.assertRaises(ValueError):
            intro_world_positions(np.array([0]), (0, 2, 2), origin=(0, 0, 0), spacing=(1, 1, 1))


if __name__ == "__main__":
    unittest.main()
