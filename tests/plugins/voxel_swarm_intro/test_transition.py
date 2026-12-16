# -*- coding: utf-8 -*-
"""体数据过渡：退场运动（散出视野外）、吸回（复用入场）与插件的五个过渡钩子。"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

from tests.plugins.voxel_swarm_intro._voxel_test_support import (
    FakeCanvas,
    TRANSITION_KIND_ENTER,
    TRANSITION_KIND_EXIT,
    SwarmSource as VolumeIntroSource,
    event_payload,
    make_runtime,
    validate_volume_intro_points,
)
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


class TransitionEventTests(unittest.TestCase):
    TARGETS = np.array([[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32)
    WEIGHTS = np.array([0.1, 0.4, 0.7, 1.0], dtype=np.float32)

    def payload(self, token, kind):
        return event_payload("view-1", token, targets=self.TARGETS, weights=self.WEIGHTS, kind=kind)

    def test_switches_and_durations_follow_the_parameters(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        self.assertEqual(runtime.params.points, DEFAULT_POINTS)
        runtime.update_params({"enabled": False})
        runtime.handle_loaded(self.payload("intro-off", "intro"))
        self.assertEqual(runtime.active_runs, ())
        runtime.update_params({"enabled": True, "exit_enabled": False})
        runtime.handle_transition(self.payload("exit-off", TRANSITION_KIND_EXIT))
        self.assertEqual(runtime.active_runs, ())
        runtime.handle_transition(self.payload("enter-on", TRANSITION_KIND_ENTER))
        self.assertEqual(len(runtime.active_runs), 1)
        self.assertAlmostEqual(runtime.active_runs[0].duration, float(runtime.params.duration))
        runtime.clear_runs()
        runtime.update_params({"exit_enabled": True})
        runtime.handle_transition(self.payload("exit-on", TRANSITION_KIND_EXIT))
        self.assertEqual(len(runtime.active_runs), 1)
        self.assertAlmostEqual(runtime.active_runs[0].duration, float(runtime.params.exit_duration))
        self.assertEqual(runtime.handle_transition({"view_id": "view-1", "kind": "sideways"}), None)
        self.assertEqual(len(runtime.active_runs), 1)

    def test_exit_frames_need_a_prepared_state_and_are_released_on_finish(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        runtime.handle_transition(self.payload("exit-token", TRANSITION_KIND_EXIT))
        self.assertEqual(len(runtime.active_runs), 1)
        run = runtime.active_runs[0]
        layer = canvas.layers[(run.view_id, run.layer_id)]
        self.assertEqual(layer.set_calls, 1)
        cloud = layer.items[0]
        self.assertEqual(cloud.positions.shape, (4, 3))
        self.assertIsNone(cloud.landing)
        self.assertEqual(cloud.alpha.shape, (4,))
        runtime.step_animations(float(runtime.params.exit_duration) * 0.5)
        self.assertEqual(len(runtime.active_runs), 1)
        self.assertGreaterEqual(layer.set_calls, 2)
        self.assertGreaterEqual(run.frame_count, 2)
        runtime.step_animations(float(runtime.params.exit_duration) + 0.1)
        self.assertEqual(runtime.active_runs, ())
        self.assertEqual(layer.items, [])
        self.assertGreaterEqual(layer.released, 1)
        # 另一次事件重新获取图层并正常播放。
        runtime.handle_transition(self.payload("other", TRANSITION_KIND_EXIT))
        self.assertEqual(len(runtime.active_runs), 1)

    def test_enter_lands_on_the_targets_and_is_released(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        runtime.handle_transition(self.payload("enter-token", TRANSITION_KIND_ENTER))
        run = runtime.active_runs[0]
        cloud = runtime._frame_cloud(run, 1.0)
        np.testing.assert_array_equal(np.asarray(cloud.positions), self.TARGETS)
        self.assertIsNotNone(cloud.landing)
        np.testing.assert_array_equal(np.asarray(cloud.landing), self.TARGETS)
        layer = canvas.layers[(run.view_id, run.layer_id)]
        runtime.step_animations(float(runtime.params.duration) + 0.1)
        self.assertEqual(runtime.active_runs, ())
        self.assertEqual(layer.items, [])
        self.assertGreaterEqual(layer.released, 1)

    def test_parameter_change_and_clear_drop_the_states(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        runtime.handle_transition(self.payload("t1", TRANSITION_KIND_EXIT))
        self.assertEqual(len(runtime.active_runs), 1)
        runtime.update_params({"points": 20000})
        self.assertEqual(runtime.active_runs, ())
        runtime.handle_transition(self.payload("t1", TRANSITION_KIND_EXIT))
        self.assertEqual(len(runtime.active_runs), 1)
        self.assertEqual(runtime.clear_runs(), 1)
        self.assertEqual(runtime.active_runs, ())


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
