# -*- coding: utf-8 -*-
"""蜂群数学：落位、收拢、确定性、参数容错与宿主校验。"""
import unittest

import numpy as np

from bandscope.extensions.api import VolumeIntroSource, validate_volume_intro_points
from plugins.voxel_swarm_intro.swarm import (
    DEFAULT_POINTS,
    MAX_POINTS,
    MIN_POINTS,
    SCHEMA_VERSION,
    SwarmParams,
    build_swarm,
    swarm_frame,
)


def make_source(count=512, seed=0, token="token"):
    rng = np.random.default_rng(seed)
    return VolumeIntroSource(
        plugin_id="voxel_swarm_intro",
        source_token=token,
        shape=(40, 40, 60),
        spacing=(5.0, 5.0, 3.4),
        origin=(0.0, 0.0, 0.0),
        targets=rng.random((count, 3)).astype(np.float32) * 200.0,
        weights=rng.random(count).astype(np.float32),
    )


def mean_distance(frame, source):
    return float(np.linalg.norm(frame.positions - source.targets, axis=1).mean())


class LandingTests(unittest.TestCase):
    def test_progress_one_lands_exactly_on_the_targets(self):
        source = make_source()
        state = build_swarm(source, SwarmParams())
        frame = swarm_frame(state, 1.0)
        np.testing.assert_array_equal(frame.positions, source.targets)
        np.testing.assert_array_equal(frame.scalars, source.weights)
        self.assertEqual(frame.opacity, 1.0)
        self.assertAlmostEqual(frame.size, state.params.size)
        self.assertEqual(frame.shape, "cube")

    def test_start_is_spread_around_the_volume(self):
        source = make_source()
        state = build_swarm(source, SwarmParams())
        frame = swarm_frame(state, 0.0)
        self.assertEqual(frame.positions.shape, source.targets.shape)
        self.assertTrue(np.all(np.isfinite(frame.positions)))
        # 起点至少离目标一个数据体半径量级，不能已经贴在体素上。
        self.assertGreater(mean_distance(frame, source), 0.5 * source.half_diagonal)

    def test_landing_tail_keeps_the_approach_moving_until_landing(self):
        source = make_source()
        state = build_swarm(source, SwarmParams())
        progress = 0.95
        frame = swarm_frame(state, progress)
        distance = np.linalg.norm(frame.positions - state.targets, axis=1)
        local = np.clip(
            (progress - state.delays) / np.maximum(1.0 - state.delays, 1e-6), 0.0, 1.0
        )
        pure_magnet = np.linalg.norm(state.offsets, axis=1) * np.power(
            1.0 - local, state.params.magnet
        )
        # 纯磁力曲线到这里几乎停住；保留的线性速度让粒子还在往目标靠。
        self.assertGreater(float(np.mean(distance)), 2.0 * float(np.mean(pure_magnet)))
        # 进度 1 仍然精确落位。
        np.testing.assert_array_equal(swarm_frame(state, 1.0).positions, source.targets)

    def test_distance_shrinks_monotonically(self):
        source = make_source()
        state = build_swarm(source, SwarmParams())
        distances = [mean_distance(swarm_frame(state, p), source) for p in (0.0, 0.25, 0.5, 0.75, 1.0)]
        self.assertEqual(distances, sorted(distances, reverse=True))
        self.assertEqual(distances[-1], 0.0)

    def test_out_of_range_progress_is_clipped(self):
        source = make_source()
        state = build_swarm(source, SwarmParams())
        np.testing.assert_array_equal(
            swarm_frame(state, -3.0).positions, swarm_frame(state, 0.0).positions
        )
        np.testing.assert_array_equal(
            swarm_frame(state, 7.5).positions, swarm_frame(state, 1.0).positions
        )
        self.assertTrue(np.all(np.isfinite(swarm_frame(state, float("nan")).positions)))

    def test_every_frame_passes_host_validation(self):
        source = make_source()
        state = build_swarm(source, SwarmParams())
        for progress in (0.0, 0.1, 0.4, 0.7, 0.95, 1.0):
            validated = validate_volume_intro_points(swarm_frame(state, progress))
            self.assertEqual(validated.positions.shape, source.targets.shape)
            self.assertTrue(np.all((validated.scalars >= 0.0) & (validated.scalars <= 1.0)))


class DeterminismTests(unittest.TestCase):
    def test_same_progress_gives_identical_frames(self):
        source = make_source()
        state = build_swarm(source, SwarmParams())
        first = swarm_frame(state, 0.42)
        second = swarm_frame(state, 0.42)
        np.testing.assert_array_equal(first.positions, second.positions)
        np.testing.assert_array_equal(first.scalars, second.scalars)

    def test_same_seed_rebuilds_the_same_swarm(self):
        source = make_source()
        first = build_swarm(source, SwarmParams())
        second = build_swarm(source, SwarmParams())
        np.testing.assert_array_equal(first.offsets, second.offsets)
        np.testing.assert_array_equal(first.delays, second.delays)

    def test_seed_changes_the_start_positions(self):
        source = make_source()
        first = build_swarm(source, SwarmParams(seed=1))
        second = build_swarm(source, SwarmParams(seed=2))
        self.assertFalse(np.allclose(first.offsets, second.offsets))
        # 目标不变：换种子只改出发位置。
        np.testing.assert_array_equal(first.targets, second.targets)


class ParameterTests(unittest.TestCase):
    def test_stronger_magnet_pulls_particles_in_earlier(self):
        source = make_source()
        weak = build_swarm(source, SwarmParams(magnet=1.0))
        strong = build_swarm(source, SwarmParams(magnet=4.0))
        self.assertLess(
            mean_distance(swarm_frame(strong, 0.6), source),
            mean_distance(swarm_frame(weak, 0.6), source),
        )

    def test_spread_scales_the_start_distance(self):
        source = make_source()
        tight = build_swarm(source, SwarmParams(spread=1.0))
        wide = build_swarm(source, SwarmParams(spread=3.0))
        self.assertGreater(
            mean_distance(swarm_frame(wide, 0.0), source),
            mean_distance(swarm_frame(tight, 0.0), source),
        )

    def test_zero_swirl_keeps_particles_on_their_start_ray(self):
        source = make_source(count=64)
        state = build_swarm(source, SwarmParams(swirl=0.0, magnet=1.0))
        frame = swarm_frame(state, 0.5)
        offset = frame.positions - state.targets
        # 没有旋进时偏移方向应与出发方向基本平行（只剩幅度很小的抖动）。
        sine = np.linalg.norm(np.cross(offset, state.offsets), axis=1) / (
            np.linalg.norm(offset, axis=1) * np.linalg.norm(state.offsets, axis=1)
        )
        self.assertLess(float(sine.max()), 0.25)
        # 有旋进时同一批粒子明显偏离出发方向。
        swirled = build_swarm(source, SwarmParams(swirl=1.0, magnet=1.0))
        turned = swarm_frame(swirled, 0.5).positions - swirled.targets
        turned_sine = np.linalg.norm(np.cross(turned, swirled.offsets), axis=1) / (
            np.linalg.norm(turned, axis=1) * np.linalg.norm(swirled.offsets, axis=1)
        )
        self.assertGreater(float(np.median(turned_sine)), 0.5)

    def test_state_round_trips_and_clamps(self):
        params = SwarmParams.from_state(
            {"points": "abc", "duration": float("nan"), "magnet": 99, "enabled": 0, "extra": 1}
        )
        self.assertEqual(params.points, DEFAULT_POINTS)
        self.assertFalse(params.enabled)
        self.assertEqual(params.magnet, 4.0)
        state = params.to_state()
        self.assertEqual(state["schema"], SCHEMA_VERSION)
        self.assertEqual(SwarmParams.from_state(state).to_state(), state)

    def test_out_of_range_values_are_clamped(self):
        params = SwarmParams(points=10 ** 9, duration=0.0, swirl=-5.0, size=100.0).clamped()
        self.assertEqual(params.points, MAX_POINTS)
        self.assertEqual(params.duration, 0.8)
        self.assertEqual(params.swirl, 0.0)
        self.assertEqual(params.size, 2.5)
        self.assertEqual(SwarmParams(points=1).clamped().points, MIN_POINTS)

    def test_build_rejects_sources_without_targets(self):
        empty = make_source(count=0)
        with self.assertRaises(ValueError):
            build_swarm(empty, SwarmParams())
        mismatched = make_source(count=8)
        object.__setattr__(mismatched, "weights", np.zeros(3, dtype=np.float32))
        with self.assertRaises(ValueError):
            build_swarm(mismatched, SwarmParams())


if __name__ == "__main__":
    unittest.main()
