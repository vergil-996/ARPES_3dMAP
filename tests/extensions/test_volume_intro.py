# -*- coding: utf-8 -*-
"""入场叠加层协议与宿主抽样：校验、几何、默认钩子、抽样、场景坐标与逐体素到达场。"""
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
    DIM_ARRIVAL_SPAN,
    ArrivalField,
    RevealCursor,
    build_arrival_field,
    display_positions,
    glide_factor,
    intro_world_positions,
    reindex_display_arrays,
    restrict_mask_to_grid,
    reveal_factor,
    sample_intro_targets,
    shifted_origin,
    smoothstep01,
    vtk_flat_indices,
)

LEVEL_INFO = {
    "black_value": 0.0,
    "white_value": 1.0,
    "gamma_power": 1.0,
    "colormap_start": 0.0,
    "colormap_end": 1.0,
}

WIDTH = 0.06
DISTANCE_TERM = 0.05


def valid_points(count=4):
    return VolumeIntroPoints(
        positions=np.arange(count * 3, dtype=np.float64).reshape(count, 3),
        landing=np.linspace(0.55, 0.89, count),
        scalars=np.linspace(0.0, 1.0, count),
        opacity=0.8,
        size=1.0,
        shape=INTRO_SHAPE_CUBE,
    )


class ValidationTests(unittest.TestCase):
    def test_valid_points_are_frozen_as_float32(self):
        validated = validate_volume_intro_points(valid_points())
        self.assertEqual(validated.positions.dtype, np.float32)
        self.assertEqual(validated.landing.dtype, np.float32)
        self.assertEqual(validated.scalars.dtype, np.float32)
        self.assertFalse(validated.positions.flags.writeable)
        self.assertFalse(validated.landing.flags.writeable)
        self.assertFalse(validated.scalars.flags.writeable)
        self.assertAlmostEqual(validated.opacity, 0.8)
        self.assertEqual(validated.shape, INTRO_SHAPE_CUBE)

    def test_values_are_clamped_instead_of_rejected(self):
        points = VolumeIntroPoints(
            positions=np.zeros((3, 3)),
            landing=np.array([-0.5, 0.5, 3.0]),
            scalars=np.array([-1.0, 0.5, 4.0]),
            opacity=7.0,
            size=0.0,
            shape=INTRO_SHAPE_POINT,
        )
        validated = validate_volume_intro_points(points)
        np.testing.assert_allclose(validated.scalars, [0.0, 0.5, 1.0])
        np.testing.assert_allclose(validated.landing, [0.0, 0.5, 1.0])
        self.assertEqual(validated.opacity, 1.0)
        self.assertGreater(validated.size, 0.0)
        self.assertEqual(validated.shape, INTRO_SHAPE_POINT)

    def test_scalars_are_optional(self):
        validated = validate_volume_intro_points(
            VolumeIntroPoints(positions=np.zeros((2, 3)), landing=np.zeros(2))
        )
        self.assertIsNone(validated.scalars)
        self.assertEqual(validated.landing.shape, (2,))

    def test_wrong_type_is_rejected(self):
        for value in (None, {"positions": np.zeros((2, 3))}, np.zeros((2, 3))):
            with self.subTest(value=type(value).__name__):
                with self.assertRaises(VolumeIntroError):
                    validate_volume_intro_points(value)

    def test_wrong_shapes_are_rejected(self):
        for positions in (np.zeros(3), np.zeros((4, 2)), np.zeros((2, 3, 1))):
            with self.subTest(shape=np.asarray(positions).shape):
                with self.assertRaises(VolumeIntroError):
                    validate_volume_intro_points(
                        VolumeIntroPoints(positions=positions, landing=np.zeros(1))
                    )

    def test_empty_and_oversized_sets_are_rejected(self):
        with self.assertRaises(VolumeIntroError):
            validate_volume_intro_points(
                VolumeIntroPoints(positions=np.zeros((0, 3)), landing=np.zeros(0))
            )
        with self.assertRaises(VolumeIntroError):
            validate_volume_intro_points(valid_points(5), max_points=4)

    def test_non_finite_positions_are_rejected(self):
        positions = np.zeros((3, 3))
        positions[1, 2] = np.nan
        with self.assertRaises(VolumeIntroError):
            validate_volume_intro_points(
                VolumeIntroPoints(positions=positions, landing=np.zeros(3))
            )
        positions[1, 2] = np.inf
        with self.assertRaises(VolumeIntroError):
            validate_volume_intro_points(
                VolumeIntroPoints(positions=positions, landing=np.zeros(3))
            )

    def test_scalar_problems_are_rejected(self):
        with self.assertRaises(VolumeIntroError):
            validate_volume_intro_points(
                VolumeIntroPoints(
                    positions=np.zeros((3, 3)), landing=np.zeros(3), scalars=np.zeros(2)
                )
            )
        with self.assertRaises(VolumeIntroError):
            validate_volume_intro_points(
                VolumeIntroPoints(
                    positions=np.zeros((3, 3)),
                    landing=np.zeros(3),
                    scalars=np.array([0.0, np.nan, 1.0]),
                )
            )

    def test_invalid_scalars_are_rejected(self):
        for opacity, size in ((float("nan"), 1.0), (1.0, float("inf")), ("x", 1.0), (1.0, None)):
            with self.subTest(opacity=opacity, size=size):
                with self.assertRaises(VolumeIntroError):
                    validate_volume_intro_points(
                        VolumeIntroPoints(
                            positions=np.zeros((2, 3)),
                            landing=np.zeros(2),
                            opacity=opacity,
                            size=size,
                        )
                    )

    def test_unknown_shape_is_rejected(self):
        with self.assertRaises(VolumeIntroError):
            validate_volume_intro_points(
                VolumeIntroPoints(
                    positions=np.zeros((2, 3)), landing=np.zeros(2), shape="pyramid"
                )
            )


class LandingValidationTests(unittest.TestCase):
    """落位进度 landing 从 API 5 起必填：没有它宿主无法把粒子落位与体素点亮对齐。"""

    def test_landing_is_a_required_field(self):
        # 按 API 4 写的插件会在构造点集时直接失败，宿主把它当「帧生成失败」收尾。
        with self.assertRaises(TypeError):
            VolumeIntroPoints(positions=np.zeros((2, 3)))
        # 字段顺序固定在 positions 之后。
        points = VolumeIntroPoints(np.zeros((2, 3)), np.zeros(2))
        self.assertEqual(points.landing.shape, (2,))

    def test_a_missing_landing_is_refused_as_a_protocol_error(self):
        points = valid_points()
        object.__setattr__(points, "landing", None)
        with self.assertRaises(VolumeIntroError) as caught:
            validate_volume_intro_points(points)
        self.assertIn("landing", str(caught.exception))

    def test_length_must_match_the_point_count(self):
        for landing in (np.zeros(3), np.zeros(5), np.zeros(0)):
            with self.subTest(length=landing.size):
                with self.assertRaises(VolumeIntroError) as caught:
                    validate_volume_intro_points(
                        VolumeIntroPoints(positions=np.zeros((4, 3)), landing=landing)
                    )
                self.assertIn("落位进度长度", str(caught.exception))

    def test_non_finite_landing_is_rejected(self):
        for bad in (np.nan, np.inf, -np.inf):
            with self.subTest(value=bad):
                landing = np.array([0.5, bad, 0.7])
                with self.assertRaises(VolumeIntroError):
                    validate_volume_intro_points(
                        VolumeIntroPoints(positions=np.zeros((3, 3)), landing=landing)
                    )

    def test_non_numeric_landing_is_rejected(self):
        with self.assertRaises(VolumeIntroError):
            validate_volume_intro_points(
                VolumeIntroPoints(positions=np.zeros((2, 3)), landing=["a", "b"])
            )

    def test_point_limit_is_two_hundred_thousand(self):
        self.assertEqual(MAX_INTRO_POINTS, 200000)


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
        # 过渡钩子同样默认不参与。
        for kind in ("exit", "enter"):
            self.assertEqual(plugin.volume_transition_point_count(kind), 0)
            self.assertEqual(plugin.volume_transition_duration(kind), 0.0)
        self.assertIsNone(plugin.on_volume_transition_started(None))
        self.assertIsNone(plugin.volume_transition_frame(None, 0.5))
        self.assertIsNone(plugin.on_volume_transition_finished(None, completed=True))


class CompatibilityTests(unittest.TestCase):
    def test_api_five_and_the_capability_are_supported(self):
        self.assertIn(5, SUPPORTED_API_VERSIONS)
        self.assertIn("volume_intro_overlay", SUPPORTED_CAPABILITIES)
        verdict = evaluate_compatibility(
            name="体素蜂群入场",
            requires_app=">=1.25.0,<2.0.0",
            api_version=5,
            capabilities=("volume_intro_overlay",),
            app_version="1.25.0",
        )
        self.assertTrue(verdict.ok, verdict.reason)

    def test_transition_capability_is_additive(self):
        # 新增能力名本身不会让只声明入场能力的旧插件包被拒。
        self.assertIn("volume_transition_overlay", SUPPORTED_CAPABILITIES)
        verdict = evaluate_compatibility(
            name="体素蜂群过渡",
            requires_app=">=1.25.0,<2.0.0",
            api_version=5,
            capabilities=("volume_intro_overlay", "volume_transition_overlay"),
            app_version="1.25.0",
        )
        self.assertTrue(verdict.ok, verdict.reason)

    def test_api_four_is_refused_with_a_reason(self):
        # 已发布的 1.1.0 插件声明 API 4：点集没有落位进度，宿主统一拒绝。
        self.assertNotIn(4, SUPPORTED_API_VERSIONS)
        verdict = evaluate_compatibility(
            name="体素蜂群入场",
            requires_app=">=1.24.0,<2.0.0",
            api_version=4,
            capabilities=("volume_intro_overlay",),
            app_version="1.25.0",
        )
        self.assertFalse(verdict.ok)
        self.assertIn("4", verdict.reason)

    def test_unknown_capability_is_still_refused(self):
        verdict = evaluate_compatibility(
            name="x",
            requires_app=">=1.25.0",
            api_version=5,
            capabilities=("volume_intro_overlay", "time_travel"),
            app_version="1.25.0",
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


class VtkOrderTests(unittest.TestCase):
    def test_c_order_index_becomes_the_vtk_point_index(self):
        shape = (3, 4, 5)
        indices = np.arange(int(np.prod(shape)), dtype=np.int64)
        converted = vtk_flat_indices(indices, shape)
        coords = np.unravel_index(indices, shape)  # (ix, iy, iz)
        expected = np.ravel_multi_index(coords, shape, order="F")
        np.testing.assert_array_equal(converted, expected)
        # VTK 点序下标按 F 序展开，落在与 C 序下标同一个体素上。
        world = np.stack(np.unravel_index(converted, shape, order="F"), axis=1)
        np.testing.assert_allclose(
            intro_world_positions(indices, shape, origin=(0, 0, 0), spacing=(1, 1, 1)),
            world.astype(np.float64),
        )

    def test_empty_and_invalid_input(self):
        self.assertEqual(vtk_flat_indices(np.zeros(0, dtype=np.int64), (2, 2, 2)).size, 0)
        with self.assertRaises(ValueError):
            vtk_flat_indices(np.array([0]), (2, 2))
        with self.assertRaises(ValueError):
            vtk_flat_indices(np.array([0]), (0, 2, 2))


class RevealWindowTests(unittest.TestCase):
    def test_smoothstep_is_flat_at_both_ends(self):
        np.testing.assert_allclose(smoothstep01([-1.0, 0.0, 1.0, 2.0]), [0.0, 0.0, 1.0, 1.0])
        self.assertAlmostEqual(float(smoothstep01(0.5)), 0.5, places=12)
        samples = [float(smoothstep01(index / 20)) for index in range(21)]
        self.assertEqual(samples, sorted(samples))
        self.assertLessEqual(max(b - a for a, b in zip(samples, samples[1:])), 0.08)

    def test_reveal_factor_rises_over_the_window(self):
        arrival = np.array([0.5])
        self.assertEqual(float(reveal_factor(0.49, arrival, WIDTH)[0]), 0.0)
        self.assertEqual(float(reveal_factor(0.5, arrival, WIDTH)[0]), 0.0)
        self.assertAlmostEqual(
            float(reveal_factor(0.5 + WIDTH / 2, arrival, WIDTH)[0]), 0.5, places=9
        )
        self.assertEqual(float(reveal_factor(0.5 + WIDTH, arrival, WIDTH)[0]), 1.0)
        self.assertEqual(float(reveal_factor(1.0, arrival, WIDTH)[0]), 1.0)


class RevealCursorTests(unittest.TestCase):
    """滑动窗口：每帧返回到达时间落在 (上一帧淡入带起点, 本帧进度] 的体素。"""

    def test_window_covers_fading_and_just_finished_voxels(self):
        cursor = RevealCursor(np.array([0.2, 0.5, 0.8]))
        # 第一帧：所有已到达的体素都要写。
        self.assertEqual(cursor.advance(0.5, WIDTH), (0, 2))
        self.assertEqual(cursor.position, 1)
        # 第二帧：0.2 已经淡入结束（不再重写），0.5 还在窗口里。
        self.assertEqual(cursor.advance(0.6, WIDTH), (1, 2))
        self.assertEqual(cursor.position, 2)
        # 第三帧：只剩 0.8。
        self.assertEqual(cursor.advance(0.9, WIDTH), (2, 3))
        self.assertEqual(cursor.position, 3)
        self.assertEqual(cursor.advance(1.0, WIDTH), (3, 3))

    def test_position_matches_the_arrival_field(self):
        rng = np.random.default_rng(3)
        arrival = np.sort(rng.random(500).astype(np.float32))
        field = ArrivalField(np.arange(arrival.size, dtype=np.int64), arrival)
        cursor = RevealCursor(arrival)
        for progress in np.linspace(0.0, 1.0, 51):
            cursor.advance(float(progress), WIDTH)
            self.assertEqual(
                cursor.position / arrival.size, field.revealed(float(progress), WIDTH)
            )

    def test_window_never_runs_backwards(self):
        cursor = RevealCursor(np.array([0.2, 0.5, 0.8]))
        cursor.advance(0.6, WIDTH)
        start, stop = cursor.advance(0.3, WIDTH)
        self.assertGreaterEqual(start, 1)
        self.assertGreaterEqual(stop, start)


class ArrivalFieldTests(unittest.TestCase):
    SHAPE = (4, 3, 5)
    ORIGIN = (0.0, 0.0, 0.0)
    SPACING = (1.0, 1.0, 1.0)
    TARGETS = np.array([[0.0, 0.0, 0.0], [3.0, 2.0, 4.0]], dtype=np.float32)
    LANDING = np.array([0.5, 0.8], dtype=np.float32)

    def _alpha(self):
        rng = np.random.default_rng(0)
        alpha = rng.random(int(np.prod(self.SHAPE))).astype(np.float32)
        alpha[::7] = 0.0
        return alpha

    def _field(self, alpha=None, **kwargs):
        alpha = self._alpha() if alpha is None else alpha
        field = build_arrival_field(
            alpha,
            self.SHAPE,
            origin=self.ORIGIN,
            spacing=self.SPACING,
            targets=self.TARGETS,
            landing=self.LANDING,
            width=WIDTH,
            distance_term=DISTANCE_TERM,
            **kwargs,
        )
        return field, alpha

    def _expected(self, alpha, visible_threshold=0.02):
        visible = np.flatnonzero(alpha > visible_threshold)
        coords = np.unravel_index(visible, self.SHAPE, order="F")
        world = np.stack(coords, axis=1).astype(np.float64)
        delta = world[:, None, :] - self.TARGETS[None, :, :].astype(np.float64)
        distance = np.linalg.norm(delta, axis=2)
        nearest = np.argmin(distance, axis=1)
        closest = distance[np.arange(visible.size), nearest]
        arrival = self.LANDING[nearest] + DISTANCE_TERM * closest / max(float(closest.max()), 1e-6)
        return visible, np.clip(arrival, 0.0, 1.0 - WIDTH)

    def test_only_visible_voxels_take_part_and_arrival_is_sorted(self):
        field, alpha = self._field()
        visible, expected = self._expected(alpha)
        self.assertEqual(len(field), visible.size)
        np.testing.assert_array_equal(field.order, visible[np.argsort(expected, kind="stable")])
        np.testing.assert_allclose(field.arrival, np.sort(expected), rtol=0, atol=1e-6)
        self.assertTrue(np.all(np.diff(field.arrival) >= 0))
        self.assertTrue(np.all(field.arrival <= 1.0 - WIDTH + 1e-6))

    def test_a_voxel_on_a_target_arrives_when_its_particle_lands(self):
        alpha = np.full(int(np.prod(self.SHAPE)), 0.5, dtype=np.float32)
        field, _ = self._field(alpha)
        lookup = dict(zip(field.order.tolist(), field.arrival.tolist()))
        first = 0 + self.SHAPE[0] * (0 + self.SHAPE[1] * 0)
        second = 3 + self.SHAPE[0] * (2 + self.SHAPE[1] * 4)
        self.assertAlmostEqual(lookup[first], 0.5, places=6)
        self.assertAlmostEqual(lookup[second], 0.8, places=6)
        # 其余体素按离最近粒子的距离略微延后。
        self.assertGreater(field.arrival.max(), 0.8)
        self.assertLessEqual(field.arrival.max(), 1.0 - WIDTH + 1e-6)

    def test_revealed_counts_fully_lit_voxels(self):
        field, _ = self._field()
        for progress in (0.0, 0.5, 0.7, 0.9, 1.0):
            expected = float(np.mean(field.arrival <= progress - WIDTH))
            self.assertAlmostEqual(field.revealed(progress, WIDTH), expected, places=9)
        self.assertEqual(field.revealed(1.0, WIDTH), 1.0)

    def test_nothing_visible_means_nothing_to_reveal(self):
        field, _ = self._field(np.zeros(int(np.prod(self.SHAPE)), dtype=np.float32))
        self.assertEqual(len(field), 0)
        self.assertEqual(field.revealed(1.0, WIDTH), 0.0)

    def test_inconsistent_input_is_refused(self):
        alpha = self._alpha()
        with self.assertRaises(ValueError):
            build_arrival_field(
                alpha, (2, 2, 2), origin=self.ORIGIN, spacing=self.SPACING,
                targets=self.TARGETS, landing=self.LANDING, width=WIDTH,
            )
        with self.assertRaises(ValueError):
            build_arrival_field(
                alpha, self.SHAPE, origin=self.ORIGIN, spacing=self.SPACING,
                targets=self.TARGETS[:1], landing=self.LANDING, width=WIDTH,
            )

    def test_visible_cap_keeps_the_darkest_voxels_for_the_end(self):
        alpha = self._alpha()
        with mock.patch("bandscope.extensions.volume_intro.MAX_REVEAL_VISIBLE", 10):
            field, _ = self._field(alpha)
        visible = np.flatnonzero(alpha > 0.02)
        self.assertEqual(len(field), visible.size)
        # 参与查询的 10 个按到达时间排在前面，其余统一在时间线末段淡入。
        self.assertTrue(np.all(field.arrival[:10] <= 1.0 - WIDTH + 1e-6))
        np.testing.assert_allclose(field.arrival[10:], 1.0 - WIDTH, rtol=0, atol=1e-6)
        self.assertTrue(np.all(np.diff(field.arrival) >= 0))
        brightest = visible[np.argsort(alpha[visible], kind="stable")][-10:]
        self.assertEqual(set(brightest.tolist()), set(field.order[:10].tolist()))


class AlphaValidationTests(unittest.TestCase):
    """逐点不透明度 alpha：可选；给出时必须与点数等长、有限。"""

    def test_alpha_is_optional(self):
        self.assertIsNone(validate_volume_intro_points(valid_points()).alpha)

    def test_alpha_is_clamped_and_read_only(self):
        points = valid_points(3)
        object.__setattr__(points, "alpha", np.array([-1.0, 0.5, 4.0]))
        validated = validate_volume_intro_points(points)
        np.testing.assert_allclose(validated.alpha, [0.0, 0.5, 1.0])
        self.assertEqual(validated.alpha.dtype, np.float32)
        self.assertFalse(validated.alpha.flags.writeable)

    def test_alpha_problems_are_rejected(self):
        for bad in (np.zeros(3), np.array([0.0, np.nan, 1.0, 0.5]), ["a", "b", "c", "d"]):
            with self.subTest(value=type(bad).__name__):
                points = valid_points(4)
                object.__setattr__(points, "alpha", bad)
                with self.assertRaises(VolumeIntroError):
                    validate_volume_intro_points(points)


class RestrictedSamplerTests(unittest.TestCase):
    """restrict：只在被去掉 / 新出现的体素里抽样；不传时行为不变。"""

    def setUp(self):
        self.data = np.random.default_rng(5).random((8, 8, 8)).astype(np.float32)

    def test_mask_restricts_every_sample(self):
        mask = np.zeros(self.data.shape, dtype=bool)
        mask[1:6, 2:7, 1:6] = True
        indices, weights = sample_intro_targets(
            self.data, LEVEL_INFO, count=40, seed=2, restrict=mask
        )
        flat = self.data.reshape(-1)
        self.assertEqual(indices.size, 40)
        self.assertTrue(np.all(mask.reshape(-1)[indices]))
        np.testing.assert_allclose(weights, display_positions(flat[indices], LEVEL_INFO))

    def test_flat_index_array_restricts_every_sample(self):
        allowed = np.array([3, 17, 42, 100, 255, 400, 511], dtype=np.int64)
        indices, _weights = sample_intro_targets(
            self.data, LEVEL_INFO, count=5, seed=1, restrict=allowed
        )
        self.assertTrue(np.all(np.isin(indices, allowed)))

    def test_restrict_caps_the_pool_and_keeps_determinism(self):
        mask = np.zeros(self.data.shape, dtype=bool)
        mask[0, 0, :3] = True
        first = sample_intro_targets(self.data, LEVEL_INFO, count=50, seed=4, restrict=mask)[0]
        again = sample_intro_targets(self.data, LEVEL_INFO, count=50, seed=4, restrict=mask)[0]
        np.testing.assert_array_equal(first, again)
        self.assertEqual(first.size, 3)

    def test_empty_restrict_yields_nothing(self):
        mask = np.zeros(self.data.shape, dtype=bool)
        indices, weights = sample_intro_targets(self.data, LEVEL_INFO, count=10, restrict=mask)
        self.assertEqual(indices.size, 0)
        self.assertEqual(weights.size, 0)

    def test_wrong_mask_size_is_refused(self):
        with self.assertRaises(ValueError):
            sample_intro_targets(
                self.data, LEVEL_INFO, count=5, restrict=np.zeros(10, dtype=bool)
            )

    def test_without_restrict_the_result_is_unchanged(self):
        explicit = sample_intro_targets(self.data, LEVEL_INFO, count=100, seed=9, restrict=None)
        implicit = sample_intro_targets(self.data, LEVEL_INFO, count=100, seed=9)
        np.testing.assert_array_equal(explicit[0], implicit[0])
        np.testing.assert_allclose(explicit[1], implicit[1])


class ShiftedOriginTests(unittest.TestCase):
    """原点平移换算：参考网格的世界坐标等于当前原点减去偏移。"""

    def test_reference_origin_is_the_render_origin_minus_the_offset(self):
        origin = shifted_origin((10.0, 20.0, 30.0), (2, 3, 4), (1.5, 2.0, 0.5))
        np.testing.assert_allclose(origin, [7.0, 14.0, 28.0])

    def test_world_positions_match_the_reference_grid(self):
        start = (2, 3, 4)
        spacing = (1.5, 2.0, 0.5)
        origin_new = (10.0, 20.0, 30.0)
        shape = (4, 4, 4)
        indices = np.array([0, 1, 7, 59], dtype=np.int64)
        world = intro_world_positions(
            indices, shape, origin=shifted_origin(origin_new, start, spacing), spacing=spacing
        )
        coords = np.stack(np.unravel_index(indices, shape), axis=1).astype(np.float64)
        expected = origin_new + (coords - np.asarray(start, dtype=np.float64)) * np.asarray(spacing)
        np.testing.assert_allclose(world, expected, rtol=1e-6, atol=1e-6)


class RestrictedArrivalFieldTests(unittest.TestCase):
    """restrict：到达场只覆盖给定体素；暗的取上限，在进度 1 之前全部淡入。"""

    SHAPE = (4, 3, 5)
    TARGETS = np.array([[0.0, 0.0, 0.0], [3.0, 2.0, 4.0]], dtype=np.float32)
    LANDING = np.array([0.5, 0.8], dtype=np.float32)

    def _field(self, alpha, restrict):
        return build_arrival_field(
            alpha,
            self.SHAPE,
            origin=(0.0, 0.0, 0.0),
            spacing=(1.0, 1.0, 1.0),
            targets=self.TARGETS,
            landing=self.LANDING,
            width=WIDTH,
            distance_term=DISTANCE_TERM,
            restrict=restrict,
        )

    def test_field_covers_exactly_the_restricted_voxels(self):
        alpha = np.full(int(np.prod(self.SHAPE)), 0.5, dtype=np.float32)
        restrict = np.array([0, 5, 11, 40, 59], dtype=np.int64)
        field = self._field(alpha, restrict)
        self.assertEqual(len(field), restrict.size)
        self.assertEqual(set(field.order.tolist()), set(restrict.tolist()))
        self.assertTrue(np.all(np.diff(field.arrival) >= 0))

    def test_dim_restricted_voxels_arrive_in_the_last_window(self):
        alpha = np.zeros(int(np.prod(self.SHAPE)), dtype=np.float32)
        alpha[0] = 0.5
        alpha[7] = 0.4
        restrict = np.array([0, 1, 7, 9], dtype=np.int64)
        field = self._field(alpha, restrict)
        lookup = dict(zip(field.order.tolist(), field.arrival.tolist()))
        self.assertEqual(len(lookup), 4)
        for index in (1, 9):
            self.assertGreaterEqual(lookup[index], 1.0 - WIDTH - DIM_ARRIVAL_SPAN - 1e-6)
            self.assertLessEqual(lookup[index], 1.0 - WIDTH + 1e-6)
        self.assertLess(lookup[0], 1.0 - WIDTH)
        self.assertLess(lookup[7], 1.0 - WIDTH)

    def test_only_dim_restricted_voxels_still_cover_the_subset(self):
        alpha = np.zeros(int(np.prod(self.SHAPE)), dtype=np.float32)
        restrict = np.array([2, 3, 4], dtype=np.int64)
        field = self._field(alpha, restrict)
        self.assertEqual(len(field), 3)
        self.assertTrue(np.all(np.diff(field.arrival) >= 0))
        # 末段窗口里均匀淡入：最晚的一个正好在上限，全部在进度 1 之前完成。
        self.assertAlmostEqual(float(field.arrival.max()), 1.0 - WIDTH, places=6)
        self.assertGreaterEqual(
            float(field.arrival.min()), 1.0 - WIDTH - DIM_ARRIVAL_SPAN - 1e-6
        )

    def test_out_of_range_and_empty_restrictions(self):
        alpha = np.full(int(np.prod(self.SHAPE)), 0.5, dtype=np.float32)
        field = self._field(alpha, np.array([-3, 0, 10_000], dtype=np.int64))
        self.assertEqual(field.order.tolist(), [0])
        self.assertEqual(len(self._field(alpha, np.zeros(0, dtype=np.int64))), 0)

    def test_without_restrict_the_field_is_unchanged(self):
        alpha = np.random.default_rng(6).random(int(np.prod(self.SHAPE))).astype(np.float32)
        explicit = self._field(alpha, None)
        implicit = build_arrival_field(
            alpha,
            self.SHAPE,
            origin=(0.0, 0.0, 0.0),
            spacing=(1.0, 1.0, 1.0),
            targets=self.TARGETS,
            landing=self.LANDING,
            width=WIDTH,
            distance_term=DISTANCE_TERM,
        )
        np.testing.assert_array_equal(explicit.order, implicit.order)
        np.testing.assert_allclose(explicit.arrival, implicit.arrival)

class ReindexDisplayArraysTests(unittest.TestCase):
    """显示数组按两侧 data_bounds 重索引；域外为 0，形状或长度不符时显式失败。"""

    def _source(self, shape, value=0.5):
        size = int(np.prod(shape))
        return np.full((size, 2), value, dtype=np.float32)

    def test_sub_grid_lands_on_the_matching_voxels(self):
        # 非对称形状：子网格 (2, 3, 4) 落在父网格 (5, 7, 9) 的 (1, 2, 3) 起点上。
        source = self._source((2, 3, 4))
        result = reindex_display_arrays(
            source, (2, 3, 4), (1, 2, 2, 4, 3, 6), (5, 7, 9), (0, 4, 0, 6, 0, 8)
        )
        self.assertEqual(result.shape, (5 * 7 * 9, 2))
        view = result.reshape(9, 7, 5, 2)
        np.testing.assert_array_equal(view[3:7, 2:5, 1:3], 0.5)
        outside = np.ones((9, 7, 5), dtype=bool)
        outside[3:7, 2:5, 1:3] = False
        np.testing.assert_array_equal(view[outside], 0.0)

    def test_parent_grid_is_cut_down_to_the_child(self):
        parent = self._source((5, 7, 9), value=0.25)
        result = reindex_display_arrays(
            parent, (5, 7, 9), (0, 4, 0, 6, 0, 8), (2, 3, 4), (1, 2, 2, 4, 3, 6)
        )
        self.assertEqual(result.shape, (2 * 3 * 4, 2))
        np.testing.assert_array_equal(result, 0.25)

    def test_disjoint_grids_give_zeros(self):
        result = reindex_display_arrays(
            self._source((2, 2, 2)), (2, 2, 2), (0, 1, 0, 1, 0, 1), (2, 2, 2), (5, 6, 5, 6, 5, 6)
        )
        np.testing.assert_array_equal(result, 0.0)

    def test_components_are_carried_independently(self):
        size = 2 * 3 * 4
        source = np.empty((size, 2), dtype=np.float32)
        source[:, 0] = np.linspace(0.0, 1.0, size)
        source[:, 1] = np.linspace(1.0, 0.0, size)
        result = reindex_display_arrays(
            source, (2, 3, 4), (0, 1, 0, 2, 0, 3), (2, 3, 4), (0, 1, 0, 2, 0, 3)
        )
        np.testing.assert_array_equal(result, source)

    def test_wrong_shapes_are_rejected(self):
        with self.assertRaises(ValueError):
            reindex_display_arrays(
                self._source((2, 2, 2)), (3, 2, 2), (0, 1, 0, 1, 0, 1), (2, 2, 2), (0, 1, 0, 1, 0, 1)
            )
        with self.assertRaises(ValueError):
            reindex_display_arrays(
                np.zeros((8, 3), dtype=np.float32), (2, 2, 2), (0, 1, 0, 1, 0, 1),
                (2, 2, 2), (0, 1, 0, 1, 0, 1),
            )


class RestrictMaskToGridTests(unittest.TestCase):
    """退场方向把「被去掉体素」掩码从完整网格搬到当前（新页）网格。"""

    def test_mask_is_cut_to_the_reduced_bounds(self):
        mask = np.zeros((5, 7, 9), dtype=bool)
        mask[1:3, 2:5, 3:7] = True
        restricted = restrict_mask_to_grid(mask, (0, 4, 0, 6, 0, 8), (1, 2, 2, 4, 3, 6), (2, 3, 4))
        self.assertEqual(restricted.shape, (2, 3, 4))
        self.assertTrue(bool(restricted.all()))

    def test_grid_outside_the_full_mask_returns_none(self):
        mask = np.zeros((5, 7, 9), dtype=bool)
        self.assertIsNone(
            restrict_mask_to_grid(mask, (0, 4, 0, 6, 0, 8), (4, 6, 0, 6, 0, 8), (3, 7, 9))
        )
        self.assertIsNone(
            restrict_mask_to_grid(mask, (0, 4, 0, 6, 0, 8), (1, 2, 2, 4, 3, 6), (2, 3))
        )


class GlideFactorTests(unittest.TestCase):
    """映射滑移因子：窗口内 smoothstep，两端钳位。"""

    def test_window_clamps_at_both_ends(self):
        window = (0.0, 0.6)
        self.assertEqual(glide_factor(0.0, window), 0.0)
        self.assertEqual(glide_factor(-0.5, window), 0.0)
        self.assertEqual(glide_factor(0.6, window), 1.0)
        self.assertEqual(glide_factor(1.0, window), 1.0)

    def test_midpoint_is_half_and_monotonic(self):
        window = (0.0, 1.0)
        self.assertAlmostEqual(glide_factor(0.5, window), 0.5, places=9)
        values = [glide_factor(p, window) for p in np.linspace(0.0, 1.0, 21)]
        self.assertEqual(values, sorted(values))

    def test_offset_window_and_degenerate_span(self):
        self.assertEqual(glide_factor(0.2, (0.2, 0.8)), 0.0)
        self.assertEqual(glide_factor(0.9, (0.2, 0.8)), 1.0)
        self.assertAlmostEqual(glide_factor(0.5, (0.2, 0.8)), 0.5, places=9)
        self.assertEqual(glide_factor(0.4, (0.5, 0.5)), 0.0)
        self.assertEqual(glide_factor(0.6, (0.5, 0.5)), 1.0)


if __name__ == "__main__":
    unittest.main()
