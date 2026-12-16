# -*- coding: utf-8 -*-
"""双视图定向迁移：流出 / 涌入数学模型、方向单调性、落位顺序与插件钩子隔离。"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from scipy.spatial import cKDTree

from tests.plugins.voxel_swarm_intro._voxel_test_support import (
    FakeCanvas,
    TRANSITION_KIND_MIGRATE_IN,
    TRANSITION_KIND_MIGRATE_OUT,
    SwarmSource as VolumeIntroSource,
    event_payload,
    make_runtime,
    validate_volume_intro_points,
)
from plugins.voxel_swarm_intro.swarm import (
    DEFAULT_EXIT_DURATION,
    DEFAULT_POINTS,
    MIGRATE_IN_LANDING_END,
    MIGRATE_IN_LANDING_START,
    MIGRATE_OUT_FADE_END,
    MIGRATE_OUT_MAX_DELAY,
    SwarmParams,
    build_migrate_in,
    build_migrate_out,
    migrate_in_frame,
    migrate_out_frame,
)


def make_source(
    count=512,
    token="token-a",
    kind=TRANSITION_KIND_MIGRATE_OUT,
    direction=(0.0, 1.0, 0.0),
    distance=60.0,
    phase=(0.0, 1.0),
    seed=3,
):
    rng = np.random.default_rng(seed)
    targets = (rng.random((count, 3)) * np.array([40.0, 30.0, 20.0])).astype(np.float32)
    return VolumeIntroSource(
        plugin_id="voxel_swarm_intro",
        source_token=token,
        shape=(41, 31, 21),
        spacing=(1.0, 1.0, 1.0),
        origin=(0.0, 0.0, 0.0),
        targets=targets,
        weights=rng.random(count).astype(np.float32),
        kind=kind,
        flow_direction=direction,
        flow_distance=distance,
        flow_phase=phase,
    )


def flow_projection(positions, source, direction):
    return float(
        ((positions - source.targets) @ np.asarray(direction, dtype=np.float64)).mean()
    )


class MigrateOutTests(unittest.TestCase):
    def test_progress_zero_sits_exactly_on_the_emptied_voxels(self):
        source = make_source()
        state = build_migrate_out(source, SwarmParams())
        frame = migrate_out_frame(state, 0.0)
        np.testing.assert_array_equal(frame.positions, source.targets)
        np.testing.assert_allclose(frame.alpha, 1.0)
        np.testing.assert_array_equal(
            frame.landing, np.zeros(source.point_count, dtype=np.float32)
        )
        self.assertEqual(frame.opacity, 1.0)

    def test_the_voxels_nearest_the_target_view_leave_first(self):
        source = make_source()
        state = build_migrate_out(source, SwarmParams())
        projection = source.targets.astype(np.float64) @ state.direction.astype(np.float64)
        order = np.argsort(projection)
        # 投影越大（越靠近目标视图边界）延迟越小。
        self.assertTrue(np.all(np.diff(state.delays[order]) <= 1e-6))
        self.assertAlmostEqual(float(state.delays.min()), 0.0, places=6)
        self.assertAlmostEqual(
            float(state.delays.max()), MIGRATE_OUT_MAX_DELAY, places=6
        )

    def test_particles_accelerate_along_the_flow_and_clear_the_viewport(self):
        source = make_source()
        state = build_migrate_out(source, SwarmParams())
        travel = [
            flow_projection(
                migrate_out_frame(state, float(progress)).positions,
                source,
                state.direction,
            )
            for progress in np.linspace(0.0, 1.0, 11)
        ]
        self.assertEqual(travel, sorted(travel))
        # 加速：前半段走得比线性少，末段把剩余距离补齐。
        self.assertLess(travel[5], 0.5 * travel[-1])
        self.assertGreaterEqual(travel[-1], 0.98 * state.distance)

    def test_particles_fade_after_crossing_and_every_frame_validates(self):
        source = make_source()
        state = build_migrate_out(source, SwarmParams())
        self.assertTrue(np.all(migrate_out_frame(state, 0.0).alpha >= 1.0 - 1e-6))
        # 淡出按每个粒子自己的局部进度：最早出发的粒子在全局 FADE_END 时已经消失，
        # 其余粒子按各自的出发延迟依次淡出；进度 1 时全部不可见。
        earliest = int(np.argmin(state.delays))
        self.assertLessEqual(
            float(migrate_out_frame(state, MIGRATE_OUT_FADE_END).alpha[earliest]),
            1e-5,
        )
        self.assertTrue(np.all(migrate_out_frame(state, 1.0).alpha <= 1e-5))
        for progress in (0.0, 0.2, 0.45, 0.7, 1.0):
            frame = migrate_out_frame(state, float(progress))
            self.assertTrue(np.all(np.isfinite(frame.positions)))
            self.assertTrue(np.all(np.isfinite(frame.alpha)))
            validate_volume_intro_points(frame)

    def test_flow_distance_scales_the_excursion(self):
        near = build_migrate_out(make_source(distance=20.0), SwarmParams())
        far = build_migrate_out(make_source(distance=120.0), SwarmParams())
        self.assertLess(near.distance, far.distance)
        reached = flow_projection(
            migrate_out_frame(far, 1.0).positions, far, far.direction
        )
        self.assertAlmostEqual(reached, 120.0, delta=1.0)

    def test_missing_flow_fields_fall_back_to_a_finite_direction_and_distance(self):
        source = make_source(direction=None, distance=0.0, phase=(1.0, 0.2))
        state = build_migrate_out(source, SwarmParams())
        np.testing.assert_allclose(state.direction, [1.0, 0.0, 0.0], atol=1e-6)
        self.assertGreater(state.distance, float(source.half_diagonal))
        self.assertEqual(state.phase, (0.0, 1.0))
        self.assertTrue(
            np.all(np.isfinite(migrate_out_frame(state, 0.5).positions))
        )


class MigrateInTests(unittest.TestCase):
    PHASE = (0.12, 0.92)

    def test_start_is_behind_the_targets_along_the_reverse_flow(self):
        source = make_source(kind=TRANSITION_KIND_MIGRATE_IN, phase=self.PHASE)
        state = build_migrate_in(source, SwarmParams())
        frame = migrate_in_frame(state, self.PHASE[0])
        distance = np.linalg.norm(frame.positions - source.targets, axis=1)
        # 起点在目标体素反方向 flow_distance 附近；横向流束只带来很小散度。
        self.assertGreater(float(distance.min()), 0.9 * state.distance)
        self.assertLess(float(distance.max()), 1.2 * state.distance)
        projection = flow_projection(frame.positions, source, state.direction)
        self.assertLess(projection, -0.9 * state.distance)

    def test_landing_lies_in_the_phase_window_and_stays_constant(self):
        source = make_source(kind=TRANSITION_KIND_MIGRATE_IN, phase=self.PHASE)
        state = build_migrate_in(source, SwarmParams())
        span = self.PHASE[1] - self.PHASE[0]
        low = self.PHASE[0] + MIGRATE_IN_LANDING_START * span
        high = self.PHASE[1] - (1.0 - MIGRATE_IN_LANDING_END) * span
        self.assertGreaterEqual(float(state.landing.min()), low - 1e-6)
        self.assertLessEqual(float(state.landing.max()), high + 1e-6)
        self.assertAlmostEqual(float(state.landing.min()), low, places=5)
        self.assertAlmostEqual(float(state.landing.max()), high, places=5)
        for progress in (0.0, 0.3, 0.8, 1.0):
            frame = migrate_in_frame(state, float(progress))
            np.testing.assert_array_equal(frame.landing, state.landing)

    def test_arrival_follows_the_flow_and_stays_spatially_coherent(self):
        source = make_source(
            count=8000, kind=TRANSITION_KIND_MIGRATE_IN, phase=self.PHASE
        )
        state = build_migrate_in(source, SwarmParams())
        projection = source.targets.astype(np.float64) @ state.direction.astype(np.float64)
        self.assertGreater(float(np.corrcoef(state.landing, projection)[0, 1]), 0.5)
        low = np.argsort(projection)[:2000]
        high = np.argsort(projection)[-2000:]
        # 最先进入画面的一侧略早落位。
        self.assertLess(
            float(state.landing[low].mean()), float(state.landing[high].mean())
        )
        # 相邻体素共用低频场，落位时间差远小于整个窗口。
        points = source.targets.astype(np.float64)
        _distance, index = cKDTree(points).query(points, k=2)
        gap = np.abs(state.landing - state.landing[index[:, 1]])
        span = float(state.landing.max() - state.landing.min())
        self.assertLess(float(np.median(gap)), 0.2 * span)

    def test_distance_shrinks_until_the_exact_landing(self):
        source = make_source(kind=TRANSITION_KIND_MIGRATE_IN, phase=self.PHASE)
        state = build_migrate_in(source, SwarmParams())
        previous = None
        for progress in np.linspace(self.PHASE[0], 1.0, 23):
            frame = migrate_in_frame(state, float(progress))
            distance = float(
                np.linalg.norm(frame.positions - source.targets, axis=1).mean()
            )
            if previous is not None:
                self.assertLessEqual(distance, previous + 0.02 * state.distance)
            previous = distance
        self.assertEqual(previous, 0.0)
        final = migrate_in_frame(state, 1.0)
        np.testing.assert_array_equal(final.positions, source.targets)
        np.testing.assert_array_equal(final.scalars, source.weights)

    def test_every_frame_passes_host_validation(self):
        source = make_source(kind=TRANSITION_KIND_MIGRATE_IN, phase=self.PHASE)
        state = build_migrate_in(source, SwarmParams())
        for progress in (0.12, 0.3, 0.55, 0.85, 1.0):
            validated = validate_volume_intro_points(
                migrate_in_frame(state, float(progress))
            )
            self.assertEqual(validated.positions.shape, (source.point_count, 3))
            self.assertEqual(validated.landing.shape, (source.point_count,))

    def test_missing_flow_fields_fall_back(self):
        source = make_source(
            kind=TRANSITION_KIND_MIGRATE_IN, direction=None, distance=0.0, phase=None
        )
        state = build_migrate_in(source, SwarmParams())
        np.testing.assert_allclose(state.direction, [1.0, 0.0, 0.0], atol=1e-6)
        self.assertEqual(state.phase, (0.0, 1.0))
        self.assertGreater(state.distance, float(source.half_diagonal))
        self.assertGreaterEqual(
            float(state.landing.min()),
            MIGRATE_IN_LANDING_START - 1e-6,
        )
        self.assertLessEqual(
            float(state.landing.max()),
            MIGRATE_IN_LANDING_END + 1e-6,
        )


class MigrationEventTests(unittest.TestCase):
    TARGETS = np.array(
        [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
        dtype=np.float32,
    )
    WEIGHTS = np.array([0.1, 0.4, 0.7, 1.0], dtype=np.float32)

    def payload(self, view_id, token, kind, **extra):
        body = event_payload(view_id, token, targets=self.TARGETS, weights=self.WEIGHTS, kind=kind)
        body.update(extra)
        return body

    def test_switches_control_migration_events(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        self.assertEqual(runtime.params.points, DEFAULT_POINTS)
        self.assertAlmostEqual(runtime.params.exit_duration, DEFAULT_EXIT_DURATION)
        runtime.update_params({"exit_enabled": False})
        runtime.handle_migration(self.payload("view-1", "mig-off", TRANSITION_KIND_MIGRATE_OUT))
        self.assertEqual(runtime.active_runs, ())
        runtime.update_params({"exit_enabled": True, "enabled": False})
        runtime.handle_migration(self.payload("view-1", "mig-on", TRANSITION_KIND_MIGRATE_OUT))
        self.assertEqual(len(runtime.active_runs), 1)
        self.assertEqual(runtime.active_runs[0].kind, TRANSITION_KIND_MIGRATE_OUT)

    def test_out_and_in_states_coexist_and_finish_independently(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        runtime.handle_migration(
            self.payload("view-1", "view-v1", TRANSITION_KIND_MIGRATE_OUT, flow_phase=[0.0, 0.55])
        )
        runtime.handle_migration(
            self.payload("view-2", "view-v2", TRANSITION_KIND_MIGRATE_IN, flow_phase=[0.12, 0.92])
        )
        self.assertEqual(len(runtime.active_runs), 2)
        out_run = next(run for run in runtime.active_runs if run.kind == TRANSITION_KIND_MIGRATE_OUT)
        in_run = next(run for run in runtime.active_runs if run.kind == TRANSITION_KIND_MIGRATE_IN)
        out_cloud = runtime._frame_cloud(out_run, 0.2)
        in_cloud = runtime._frame_cloud(in_run, 0.2)
        self.assertIsNotNone(out_cloud)
        self.assertIsNotNone(in_cloud)
        self.assertIsNone(out_cloud.landing)
        self.assertIsNotNone(in_cloud.landing)
        self.assertEqual(np.asarray(in_cloud.landing).shape, (4, 3))
        runtime.step_animations(0.2)
        self.assertEqual(len(runtime.active_runs), 2)
        runtime._finish_run(in_run, completed=True)
        self.assertEqual([run.kind for run in runtime.active_runs], [TRANSITION_KIND_MIGRATE_OUT])
        runtime.step_animations(float(runtime.params.exit_duration) + 0.1)
        self.assertEqual(runtime.active_runs, ())

    def test_the_same_token_in_both_directions_does_not_overwrite(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        token = "shared-token"
        runtime.handle_migration(
            self.payload("view-1", token, TRANSITION_KIND_MIGRATE_OUT, flow_phase=[0.0, 0.55])
        )
        runtime.handle_migration(
            self.payload("view-2", token, TRANSITION_KIND_MIGRATE_IN, flow_phase=[0.12, 0.92])
        )
        self.assertEqual(len(runtime.active_runs), 2)
        layer_ids = sorted(run.layer_id for run in runtime.active_runs)
        self.assertEqual(len(set(layer_ids)), 2)
        self.assertEqual(
            sorted(run.kind for run in runtime.active_runs),
            sorted([TRANSITION_KIND_MIGRATE_OUT, TRANSITION_KIND_MIGRATE_IN]),
        )

    def test_bad_payload_or_unknown_kind_is_refused_with_warning(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        runtime.handle_migration({"view_id": "view-1", "kind": TRANSITION_KIND_MIGRATE_OUT})
        self.assertEqual(runtime.active_runs, ())
        self.assertTrue(runtime.last_warning)
        runtime.last_warning = ""
        runtime.handle_migration(
            self.payload("view-1", "x", "unknown-kind")
        )
        self.assertEqual(runtime.active_runs, ())
        mismatched = event_payload("view-1", "y", targets=self.TARGETS, weights=[1.0, 2.0])
        mismatched["kind"] = TRANSITION_KIND_MIGRATE_OUT
        runtime.handle_migration(mismatched)
        self.assertEqual(runtime.active_runs, ())
        self.assertTrue(runtime.last_warning)

    def test_migration_state_leaves_the_intro_run_alone(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        runtime.handle_loaded(self.payload("view-1", "intro-token", "intro"))
        runtime.handle_migration(
            self.payload("view-2", "mig-token", TRANSITION_KIND_MIGRATE_OUT)
        )
        self.assertEqual(
            sorted(run.kind for run in runtime.active_runs), ["intro", TRANSITION_KIND_MIGRATE_OUT]
        )
        runtime.step_animations(0.2)
        self.assertEqual(len(runtime.active_runs), 2)

    def test_parameter_change_and_clear_drop_both_sides(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        runtime.handle_migration(self.payload("view-1", "v1", TRANSITION_KIND_MIGRATE_OUT))
        runtime.handle_migration(self.payload("view-2", "v2", TRANSITION_KIND_MIGRATE_IN))
        self.assertEqual(len(runtime.active_runs), 2)
        runtime.update_params({"points": 20000})
        self.assertEqual(runtime.active_runs, ())
        runtime.handle_migration(self.payload("view-1", "v1", TRANSITION_KIND_MIGRATE_OUT))
        runtime.handle_migration(self.payload("view-2", "v2", TRANSITION_KIND_MIGRATE_IN))
        self.assertEqual(runtime.clear_runs(), 2)
        self.assertEqual(runtime.active_runs, ())

    def test_failed_preparation_warns_and_takes_no_part(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        runtime.handle_migration(
            event_payload("view-1", "empty", targets=np.zeros((0, 3)), weights=np.zeros(0), kind=TRANSITION_KIND_MIGRATE_OUT)
        )
        self.assertEqual(runtime.active_runs, ())
        self.assertTrue(runtime.last_warning)


if __name__ == "__main__":
    unittest.main()
