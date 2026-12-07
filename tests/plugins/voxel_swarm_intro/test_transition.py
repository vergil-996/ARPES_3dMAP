# -*- coding: utf-8 -*-
"""体数据过渡：退场运动（散出视野外）、吸回（复用入场）与插件的五个过渡钩子。"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

from bandscope.extensions.api import (
    TRANSITION_KIND_ENTER,
    TRANSITION_KIND_EXIT,
    VolumeIntroSource,
    validate_volume_intro_points,
)
from plugins.voxel_swarm_intro.entry import VoxelSwarmIntroPlugin
from plugins.voxel_swarm_intro.swarm import (
    DEFAULT_DURATION,
    DEFAULT_EXIT_DURATION,
    DEFAULT_POINTS,
    EXIT_FADE_START,
    MAX_EXIT_DURATION,
    MIN_EXIT_DURATION,
    SwarmParams,
    build_exit,
    build_swarm,
    exit_frame,
    swarm_frame,
)


def make_source(count=256, token="token-a", kind=TRANSITION_KIND_EXIT, shape=(30, 30, 40)):
    rng = np.random.default_rng(3)
    return VolumeIntroSource(
        plugin_id="voxel_swarm_intro",
        source_token=token,
        shape=shape,
        spacing=(4.0, 4.0, 3.0),
        origin=(0.0, 0.0, 0.0),
        targets=rng.random((count, 3)).astype(np.float32) * 120.0,
        weights=rng.random(count).astype(np.float32),
        kind=kind,
    )


class ExitMotionTests(unittest.TestCase):
    def test_progress_zero_sits_exactly_on_the_removed_voxels(self):
        source = make_source()
        state = build_exit(source, SwarmParams())
        frame = exit_frame(state, 0.0)
        np.testing.assert_array_equal(frame.positions, source.targets)
        np.testing.assert_allclose(frame.alpha, 1.0)
        np.testing.assert_array_equal(
            frame.landing, np.zeros(source.point_count, dtype=np.float32)
        )
        self.assertAlmostEqual(frame.size, state.params.size)
        self.assertEqual(frame.opacity, 1.0)

    def test_particles_leave_and_fade_out_at_the_end(self):
        source = make_source()
        state = build_exit(source, SwarmParams())
        previous = 0.0
        for progress in np.linspace(0.0, 1.0, 21):
            frame = exit_frame(state, float(progress))
            self.assertTrue(np.all(np.isfinite(frame.positions)))
            distance = float(np.linalg.norm(frame.positions - source.targets, axis=1).mean())
            # 抖动会让平均距离有极小的回落，容差取抖动幅度。
            self.assertGreaterEqual(distance, previous - 0.02 * state.radius)
            previous = distance
            self.assertEqual(frame.alpha.shape, (source.point_count,))
            self.assertTrue(np.all(frame.alpha >= 0.0) and np.all(frame.alpha <= 1.0))
            self.assertTrue(np.all(frame.scalars >= 0.0) and np.all(frame.scalars <= 1.0))
        self.assertTrue(np.all(exit_frame(state, 1.0).alpha <= 1e-6))
        self.assertTrue(np.all(exit_frame(state, EXIT_FADE_START).alpha >= 1.0 - 1e-6))
        self.assertGreater(previous, 0.5 * state.radius)

    def test_a_tiny_volume_still_throws_the_particles_out_of_view(self):
        # 散开半径取被去掉体素所在网格的半对角线：裁剪后新体很小，粒子也要飞出视野。
        source = make_source(shape=(4, 4, 4))
        state = build_exit(source, SwarmParams(spread=1.7))
        frame = exit_frame(state, 1.0)
        distance = np.linalg.norm(frame.positions - source.targets, axis=1)
        self.assertGreater(float(distance.min()), 0.5 * state.radius)

    def test_same_parameters_repeat_and_frames_pass_host_validation(self):
        source = make_source()
        first = build_exit(source, SwarmParams())
        again = build_exit(source, SwarmParams())
        np.testing.assert_array_equal(
            exit_frame(first, 0.4).positions, exit_frame(again, 0.4).positions
        )
        validated = validate_volume_intro_points(exit_frame(first, 0.4))
        self.assertEqual(validated.positions.shape, (source.point_count, 3))
        self.assertIsNotNone(validated.alpha)
        self.assertEqual(validated.alpha.shape, (source.point_count,))

    def test_enter_reuses_the_intro_motion(self):
        source = make_source(kind=TRANSITION_KIND_ENTER)
        frame = swarm_frame(build_swarm(source, SwarmParams()), 0.5)
        again = swarm_frame(build_swarm(source, SwarmParams()), 0.5)
        np.testing.assert_array_equal(frame.positions, again.positions)
        self.assertTrue(np.all(frame.landing > 0.0))
        np.testing.assert_array_equal(
            swarm_frame(build_swarm(source, SwarmParams()), 1.0).positions, source.targets
        )


class TransitionHookTests(unittest.TestCase):
    def setUp(self):
        self.plugin = VoxelSwarmIntroPlugin()

    def test_declarations_follow_the_kind_and_the_switches(self):
        self.assertEqual(
            self.plugin.volume_transition_point_count(TRANSITION_KIND_EXIT), DEFAULT_POINTS
        )
        self.assertEqual(
            self.plugin.volume_transition_point_count(TRANSITION_KIND_ENTER), DEFAULT_POINTS
        )
        self.assertAlmostEqual(
            self.plugin.volume_transition_duration(TRANSITION_KIND_EXIT), DEFAULT_EXIT_DURATION
        )
        self.assertAlmostEqual(
            self.plugin.volume_transition_duration(TRANSITION_KIND_ENTER), DEFAULT_DURATION
        )
        self.assertEqual(self.plugin.volume_transition_point_count("sideways"), 0)
        self.assertEqual(self.plugin.volume_transition_duration("sideways"), 0.0)
        self.plugin.restore_settings({"exit_enabled": False})
        self.assertEqual(self.plugin.volume_transition_point_count(TRANSITION_KIND_EXIT), 0)
        self.assertEqual(
            self.plugin.volume_transition_point_count(TRANSITION_KIND_ENTER), DEFAULT_POINTS
        )

    def test_exit_frames_need_a_prepared_state_and_are_released_on_finish(self):
        source = make_source(token="exit-token")
        self.assertIsNone(self.plugin.volume_transition_frame(source, 0.5))
        self.plugin.on_volume_transition_started(source)
        frame = self.plugin.volume_transition_frame(source, 0.5)
        self.assertIsNotNone(frame)
        self.assertEqual(frame.alpha.shape, (source.point_count,))
        self.assertTrue(np.all(frame.landing == 0.0))
        # 另一个来源的帧请求按协议拒绝。
        self.assertIsNone(self.plugin.volume_transition_frame(make_source(token="other"), 0.5))
        self.plugin.on_volume_transition_finished(source, completed=True)
        self.assertIsNone(self.plugin.volume_transition_frame(source, 0.5))

    def test_enter_lands_on_the_targets_and_is_released(self):
        source = make_source(token="enter-token", kind=TRANSITION_KIND_ENTER)
        self.plugin.on_volume_transition_started(source)
        frame = self.plugin.volume_transition_frame(source, 1.0)
        np.testing.assert_array_equal(frame.positions, source.targets)
        self.plugin.on_volume_transition_finished(source, completed=False)
        self.assertIsNone(self.plugin.volume_transition_frame(source, 0.5))

    def test_parameter_change_and_new_data_drop_the_states(self):
        source = make_source(token="t1")
        self.plugin.on_volume_transition_started(source)
        self.plugin.restore_settings({"points": 20000})
        self.assertIsNone(self.plugin.volume_transition_frame(source, 0.5))
        self.plugin.on_volume_transition_started(source)
        self.plugin.reset_for_new_data()
        self.assertIsNone(self.plugin.volume_transition_frame(source, 0.5))


class ExitParamTests(unittest.TestCase):
    def test_round_trip_carries_the_exit_parameters(self):
        params = SwarmParams.from_state({"exit_enabled": False, "exit_duration": 1.2})
        self.assertFalse(params.exit_enabled)
        self.assertAlmostEqual(params.exit_duration, 1.2)
        state = params.to_state()
        self.assertEqual(state["schema"], 2)
        self.assertEqual(SwarmParams.from_state(state).to_state(), state)

    def test_exit_duration_is_clamped(self):
        self.assertAlmostEqual(
            SwarmParams(exit_duration=0.0).clamped().exit_duration, MIN_EXIT_DURATION
        )
        self.assertAlmostEqual(
            SwarmParams(exit_duration=99.0).clamped().exit_duration, MAX_EXIT_DURATION
        )
        self.assertAlmostEqual(SwarmParams().clamped().exit_duration, DEFAULT_EXIT_DURATION)


if __name__ == "__main__":
    unittest.main()
