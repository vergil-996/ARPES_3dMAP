# -*- coding: utf-8 -*-
"""voxel_swarm_intro 第 5 阶段：粒子数生效、设置草稿/保存、快速切源/关视图清理与同类替换（G6-084/085/087/088/089）。"""
from __future__ import annotations

import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from plugins.voxel_swarm_intro.entry import VoxelSwarmIntroPlugin
from plugins.voxel_swarm_intro.settings_page import SwarmSettingsPage
from plugins.voxel_swarm_intro.swarm import (
    DEFAULT_MAGNET,
    DEFAULT_POINTS,
    MAX_POINTS,
    MIN_POINTS,
    SwarmParams,
)
from tests.plugins.voxel_swarm_intro._voxel_test_support import (
    FakeCanvas,
    FakeContext,
    event_payload,
    make_runtime,
)
from tests.support.plugin2_harness import HarnessKernel


def _targets(count):
    return np.arange(count * 3, dtype=np.float32).reshape(count, 3) * 0.01


def _weights(count):
    return np.linspace(0.1, 1.0, count, dtype=np.float32)


class _AppCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])


class ParticleCountTests(_AppCase):
    def test_points_setting_controls_intro_exit_and_migration_particle_count(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        self.addCleanup(runtime.close)
        targets = _targets(6000)
        weights = _weights(6000)
        payload = event_payload(
            "view-1", "tok-a", targets=targets, weights=weights, source_id="src-a", page_id="page-1"
        )

        runtime.update_params({"points": 2000})
        self.assertEqual(runtime.params.points, 2000)
        runtime.handle_loaded(payload)
        self.assertEqual(len(runtime.active_runs), 1)
        run = runtime.active_runs[0]
        self.assertEqual(run.state.targets.shape, (2000, 3))
        self.assertEqual(runtime.run_summaries()[0]["point_count"], 2000)
        self.assertTrue(np.all(np.diff(run.state.targets[:, 0]) >= 0.0))

        # 确定性：同一载荷与参数得到同一子集
        runtime.clear_runs()
        runtime.handle_loaded(payload)
        again = runtime.active_runs[0]
        np.testing.assert_array_equal(again.state.targets, run.state.targets)
        np.testing.assert_array_equal(again.state.weights, run.state.weights)

        # 退场 / 迁移同样按设置点数下采样
        runtime.clear_runs()
        runtime.handle_transition(
            event_payload(
                "view-1",
                "exit-tok",
                targets=targets,
                weights=weights,
                source_id="src-a",
                page_id="page-1",
                kind="exit",
            )
        )
        self.assertEqual(runtime.run_summaries()[0]["point_count"], 2000)
        runtime.clear_runs()
        runtime.handle_migration(
            event_payload(
                "view-1",
                "mig-tok",
                targets=targets,
                weights=weights,
                source_id="src-a",
                page_id="page-1",
                kind="migrate_out",
            )
        )
        self.assertEqual(runtime.run_summaries()[0]["point_count"], 2000)

    def test_points_are_clamped_and_never_upsampled_beyond_payload(self):
        runtime = make_runtime(canvas=FakeCanvas())
        self.addCleanup(runtime.close)
        small = event_payload(
            "view-1", "tok-small", targets=_targets(1200), weights=_weights(1200)
        )
        runtime.update_params({"points": 10})
        self.assertEqual(runtime.params.points, MIN_POINTS)
        runtime.handle_loaded(small)
        self.assertEqual(runtime.run_summaries()[0]["point_count"], 1200)
        runtime.clear_runs()

        runtime.update_params({"points": 10 ** 7})
        self.assertEqual(runtime.params.points, MAX_POINTS)
        runtime.handle_loaded(small)
        self.assertEqual(runtime.run_summaries()[0]["point_count"], 1200)

        medium = event_payload(
            "view-1", "tok-med", targets=_targets(4000), weights=_weights(4000)
        )
        runtime.clear_runs()
        runtime.update_params({"points": 3000})
        runtime.handle_loaded(medium)
        self.assertEqual(runtime.run_summaries()[0]["point_count"], 3000)


class SettingsDraftSaveTests(_AppCase):
    def test_draft_save_revert_and_discard_on_close(self):
        ctx = FakeContext()
        runtime = make_runtime(ctx=ctx)
        self.addCleanup(runtime.close)
        page = SwarmSettingsPage(None, runtime)
        panel = page.panel
        panel._sliders["magnet"][0].setValue(30)
        # 草稿立即对下一次入场生效，但未保存为插件级新建默认值
        self.assertAlmostEqual(runtime.params.magnet, 3.0)
        self.assertAlmostEqual(runtime.saved_params.magnet, DEFAULT_MAGNET)
        self.assertIsNone(ctx.settings_store().get("params"))

        page.btn_revert.click()
        self.assertAlmostEqual(runtime.params.magnet, DEFAULT_MAGNET)
        self.assertEqual(panel._sliders["magnet"][0].value(), 24)

        panel._sliders["magnet"][0].setValue(30)
        page.btn_save.click()
        self.assertAlmostEqual(runtime.saved_params.magnet, 3.0)
        stored = ctx.settings_store().get("params")
        self.assertAlmostEqual(float(stored["magnet"]), 3.0)
        reloaded = make_runtime(ctx=ctx)
        self.addCleanup(reloaded.close)
        self.assertAlmostEqual(reloaded.params.magnet, 3.0)

        # 修改后关闭设置页未保存：丢弃回上次保存值
        panel._sliders["magnet"][0].setValue(40)
        self.assertAlmostEqual(runtime.params.magnet, 4.0)
        page._on_destroyed()
        self.assertAlmostEqual(runtime.params.magnet, 3.0)
        stored_after = ctx.settings_store().get("params")
        self.assertAlmostEqual(float(stored_after["magnet"]), 3.0)
        self.assertEqual(runtime.run_summaries(), [])
        page.deleteLater()

    def test_agent_set_params_persists_saved_defaults(self):
        ctx = FakeContext()
        runtime = make_runtime(ctx=ctx)
        self.addCleanup(runtime.close)
        result = runtime.set_params_from_payload({"params": {"points": 12000, "magnet": 3.0}})
        self.assertTrue(result["ok"])
        self.assertEqual(runtime.saved_params.points, 12000)
        self.assertAlmostEqual(runtime.saved_params.magnet, 3.0)
        stored = ctx.settings_store().get("params")
        self.assertEqual(stored["points"], 12000)
        reloaded = make_runtime(ctx=ctx)
        self.addCleanup(reloaded.close)
        self.assertEqual(reloaded.params.points, 12000)


class RunLifecycleTests(_AppCase):
    def _payload(self, view="view-1", token="tok-a", source_id="src-a", page_id="page-1", count=3000):
        return event_payload(
            view,
            token,
            targets=_targets(count),
            weights=_weights(count),
            source_id=source_id,
            page_id=page_id,
        )

    def test_same_kind_replaces_existing_run_and_rejects_stale_frames(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        self.addCleanup(runtime.close)
        runtime.update_params({"points": 2000})
        runtime.handle_loaded(self._payload(token="tok-a"))
        first = runtime.active_runs[0]
        layer_key = (first.view_id, first.layer_id)
        layer = canvas.layers[layer_key]
        self.assertEqual(first.layer_id, "voxel_swarm_intro:intro")

        runtime.handle_loaded(self._payload(token="tok-b"))
        self.assertEqual(len(runtime.active_runs), 1)
        second = runtime.active_runs[0]
        self.assertEqual(second.token, "tok-b")
        self.assertEqual(second.layer_id, first.layer_id)
        self.assertGreaterEqual(layer.cleared, 1)
        self.assertGreaterEqual(layer.released, 1)
        self.assertEqual(len(layer.items), 1)

        # 旧 run 的帧被拒绝，且不影响新 run
        self.assertIsNone(runtime._frame_cloud(first, 0.5))
        self.assertFalse(runtime._submit_frame(first, 0.5))
        self.assertIs(runtime.active_runs[0], second)
        self.assertEqual(len(layer.items), 1)

        # 帧内 source_token 与 run.token 不一致时拒绝
        saved_token = second.token
        second.token = "mismatched"
        self.assertIsNone(runtime._frame_cloud(second, 0.5))
        second.token = saved_token
        self.assertIsNotNone(runtime._frame_cloud(second, 0.5))

    def test_migration_out_and_in_coexist_while_repeat_replaces_its_direction(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        self.addCleanup(runtime.close)
        runtime.update_params({"points": 2000})

        runtime.handle_migration(
            event_payload(
                "view-1", "out-a", targets=_targets(2500), weights=_weights(2500),
                source_id="src-a", page_id="page-1", kind="migrate_out",
            )
        )
        runtime.handle_migration(
            event_payload(
                "view-2", "in-a", targets=_targets(2500), weights=_weights(2500),
                source_id="src-a", page_id="page-1", kind="migrate_in",
            )
        )
        self.assertEqual(len(runtime.active_runs), 2)
        layer_ids = sorted(run.layer_id for run in runtime.active_runs)
        self.assertEqual(len(set(layer_ids)), 2)

        runtime.handle_migration(
            event_payload(
                "view-1", "out-b", targets=_targets(2500), weights=_weights(2500),
                source_id="src-a", page_id="page-1", kind="migrate_out",
            )
        )
        self.assertEqual(len(runtime.active_runs), 2)
        out_runs = [run for run in runtime.active_runs if run.kind == "migrate_out"]
        self.assertEqual(len(out_runs), 1)
        self.assertEqual(out_runs[0].token, "out-b")

    def test_source_switch_cancels_runs_and_releases_layers(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        self.addCleanup(runtime.close)
        runtime.update_params({"points": 2000})
        runtime.handle_loaded(self._payload(view="view-1", token="a", source_id="src-a", page_id="page-1"))
        runtime.handle_loaded(self._payload(view="view-2", token="b", source_id="src-a", page_id="page-2"))
        self.assertEqual(len(runtime.active_runs), 2)
        layers = list(canvas.layers.values())
        frames_before = [layer.set_calls for layer in layers]
        self.assertIsNotNone(runtime._timer)
        self.assertTrue(runtime._timer.isActive())

        runtime.handle_source_changed({"source_id": "src-b"})
        self.assertEqual(runtime.active_runs, ())
        self.assertEqual(runtime.run_summaries(), [])
        for layer in layers:
            self.assertEqual(layer.items, [])
            self.assertGreaterEqual(layer.cleared, 1)
            self.assertGreaterEqual(layer.released, 1)
        self.assertFalse(runtime._timer.isActive())
        # 清理后不再推进旧帧
        runtime.step_animations(1.0)
        self.assertEqual([layer.set_calls for layer in layers], frames_before)

    def test_source_changed_keeps_runs_of_newly_loaded_source(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        self.addCleanup(runtime.close)
        runtime.update_params({"points": 2000})
        runtime.handle_loaded(self._payload(view="view-1", token="a", source_id="src-a", page_id="page-1"))
        runtime.handle_loaded(self._payload(view="view-2", token="b", source_id="src-b", page_id="page-2"))
        # 首次加载顺序：volume_loaded(src-b) 先到、source_changed(src-b) 后到，新源入场须保留
        runtime.handle_source_changed({"source_id": "src-b", "previous_source_id": "src-a"})
        self.assertEqual([run.source_id for run in runtime.active_runs], ["src-b"])
        self.assertEqual(len(runtime.run_summaries()), 1)
        # 切到第三个源时旧源运行仍被取消
        runtime.handle_source_changed({"source_id": "src-c", "previous_source_id": "src-b"})
        self.assertEqual(runtime.active_runs, ())

    def test_view_close_page_delete_and_source_unload_clean_only_matching_runs(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        self.addCleanup(runtime.close)
        runtime.update_params({"points": 2000})
        runtime.handle_loaded(self._payload(view="view-1", token="a", source_id="src-a", page_id="page-1"))
        runtime.handle_loaded(self._payload(view="view-2", token="b", source_id="src-b", page_id="page-2"))
        run1 = next(run for run in runtime.active_runs if run.view_id == "view-1")
        run2 = next(run for run in runtime.active_runs if run.view_id == "view-2")
        layer1 = canvas.layers[(run1.view_id, run1.layer_id)]
        layer2 = canvas.layers[(run2.view_id, run2.layer_id)]

        runtime.handle_view_closed({"view_id": "view-1"})
        self.assertEqual([run.view_id for run in runtime.active_runs], ["view-2"])
        self.assertEqual(layer1.items, [])
        self.assertGreaterEqual(layer1.cleared, 1)
        self.assertGreaterEqual(layer1.released, 1)
        self.assertEqual(len(layer2.items), 1)
        self.assertTrue(runtime._timer.isActive())

        runtime.handle_view_closed({"view_id": "view-2"})
        self.assertEqual(runtime.active_runs, ())
        self.assertFalse(runtime._timer.isActive())

        # 页面删除与数据源卸载
        runtime.handle_loaded(self._payload(view="view-1", token="c", source_id="src-a", page_id="page-1"))
        runtime.handle_loaded(self._payload(view="view-2", token="d", source_id="src-b", page_id="page-2"))
        runtime.handle_page_deleted({"page_id": "page-1"})
        self.assertEqual([run.page_id for run in runtime.active_runs], ["page-2"])
        runtime.handle_data_source_unloaded({"source_id": "src-b"})
        self.assertEqual(runtime.active_runs, ())

    def test_plugin_subscribes_to_workspace_cancel_events(self):
        kernel = HarnessKernel()
        plugin = VoxelSwarmIntroPlugin()
        instance = kernel.activate(plugin, plugin_id="voxel_swarm_intro", version="2.0.0")
        try:
            runtime = plugin.runtime
            self.assertIsNotNone(runtime)
            runtime.canvas = FakeCanvas()
            runtime.update_params({"points": 2000})
            payload = self._payload(token="k1")
            runtime.handle_loaded(payload)
            self.assertEqual(len(runtime.active_runs), 1)
            instance.context.publish("workspace.source_changed", {"source_id": "src-b"})
            self.assertEqual(runtime.active_runs, ())

            runtime.handle_loaded(payload)
            instance.context.publish("workspace.view_closed", {"view_id": "view-1"})
            self.assertEqual(runtime.active_runs, ())

            runtime.handle_loaded(payload)
            instance.context.publish("workspace.page_deleted", {"page_id": "page-1"})
            self.assertEqual(runtime.active_runs, ())

            runtime.handle_loaded(payload)
            instance.context.publish("data.source_unloaded", {"source_id": "src-a"})
            self.assertEqual(runtime.active_runs, ())
        finally:
            instance.deactivate()
            kernel.shutdown()


if __name__ == "__main__":
    unittest.main()
