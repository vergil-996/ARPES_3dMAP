# -*- coding: utf-8 -*-
"""voxel_swarm_intro 2.0 入口：清单、事件帧生命周期、设置与停用零残留。"""
from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.services import EXT_AGENT_TOOLS, EXT_SETTINGS_PAGES
from plugins.voxel_swarm_intro.entry import VoxelSwarmIntroPlugin
from plugins.voxel_swarm_intro.settings_page import SwarmSettingsPage
from plugins.voxel_swarm_intro.swarm import (
    DEFAULT_DURATION,
    DEFAULT_POINTS,
    MAX_POINTS,
    SCHEMA_VERSION,
    SwarmParams,
)
from tests.plugins.voxel_swarm_intro._voxel_test_support import (
    FakeCanvas,
    FakeContext,
    event_payload,
    make_runtime,
)
from tests.support.plugin2_harness import HarnessKernel

TARGETS = np.array([[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32)
WEIGHTS = np.array([0.1, 0.4, 0.7, 1.0], dtype=np.float32)


class ManifestTests(unittest.TestCase):
    def test_manifest_is_v2_and_declares_contributions(self):
        manifest = Path(__file__).resolve().parents[3] / "plugins" / "voxel_swarm_intro" / "plugin.json"
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(payload["manifest_version"], 2)
        self.assertEqual(payload["id"], "voxel_swarm_intro")
        self.assertEqual(payload["version"], "2.0.0")
        self.assertEqual(payload["api_version"], "2.0")
        self.assertEqual(payload["requires_app"], ">=2.0.0,<3.0.0")
        self.assertFalse(payload["id"].startswith("builtin."))
        self.assertIn("voxel_swarm_intro:settings", payload["contributes"]["settings_pages"])
        self.assertIn("voxel_swarm_intro:set_params", payload["contributes"]["agent_tools"])
        self.assertEqual(payload["selftest"]["numeric"], "tests/selftest.json")
        self.assertEqual(payload["selftest"]["interaction"], "tests/ui_selftest.py")


class EntryTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])


class DeclarationTests(EntryTestCase):
    def test_defaults_follow_parameters_and_switches(self):
        runtime = make_runtime()
        self.assertEqual(runtime.params.points, DEFAULT_POINTS)
        self.assertAlmostEqual(runtime.params.duration, DEFAULT_DURATION)
        runtime.update_params({"enabled": False})
        payload = event_payload("view-1", "intro-off", targets=TARGETS, weights=WEIGHTS)
        runtime.handle_loaded(payload)
        self.assertEqual(runtime.active_runs, ())
        runtime.update_params({"enabled": True, "points": 30000, "duration": 3.5})
        self.assertEqual(runtime.params.points, 30000)
        self.assertAlmostEqual(runtime.params.duration, 3.5)
        runtime.update_params({"points": 10 ** 7})
        self.assertEqual(runtime.params.points, MAX_POINTS)


class FrameTests(EntryTestCase):
    def test_frames_carry_stable_landing_and_alpha(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        runtime.handle_loaded(event_payload("view-1", "token-a", targets=TARGETS, weights=WEIGHTS))
        self.assertEqual(len(runtime.active_runs), 1)
        run = runtime.active_runs[0]
        first = runtime._frame_cloud(run, 0.0)
        self.assertEqual(first.positions.shape, TARGETS.shape)
        self.assertEqual(first.landing.shape, TARGETS.shape)
        np.testing.assert_array_equal(np.asarray(first.landing), TARGETS)
        self.assertEqual(first.scalars.shape, (4,))
        self.assertEqual(first.alpha.shape, (4,))
        second = runtime._frame_cloud(run, 0.7)
        np.testing.assert_array_equal(np.asarray(second.landing), np.asarray(first.landing))
        layer = canvas.layers[(run.view_id, run.layer_id)]
        self.assertEqual(layer.set_calls, 1)
        runtime.step_animations(float(runtime.params.duration) * 0.5)
        self.assertEqual(len(runtime.active_runs), 1)
        self.assertGreaterEqual(runtime.active_runs[0].frame_count, 2)
        runtime.step_animations(float(runtime.params.duration) + 0.1)
        self.assertEqual(runtime.active_runs, ())
        self.assertEqual(layer.items, [])
        self.assertGreaterEqual(layer.released, 1)

    def test_failed_preparation_warns_and_takes_no_part(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        runtime.handle_loaded(event_payload("view-1", "empty", targets=np.zeros((0, 3)), weights=np.zeros(0)))
        self.assertEqual(runtime.active_runs, ())
        self.assertTrue(runtime.last_warning)

    def test_new_parameters_drop_prepared_runs_and_keep_parameters(self):
        canvas = FakeCanvas()
        runtime = make_runtime(canvas=canvas)
        runtime.update_params({"points": 12000})
        runtime.handle_loaded(event_payload("view-1", "token-a", targets=TARGETS, weights=WEIGHTS))
        self.assertEqual(len(runtime.active_runs), 1)
        runtime.update_params({"points": 20000})
        self.assertEqual(runtime.active_runs, ())
        self.assertEqual(runtime.params.points, 20000)


class SettingsTests(EntryTestCase):
    def test_settings_persist_and_load_in_new_runtime(self):
        ctx = FakeContext()
        runtime = make_runtime(ctx=ctx)
        runtime.update_params({"enabled": False, "points": 8000, "magnet": 3.0})
        state = runtime.snapshot_state()
        self.assertFalse(state["params"]["enabled"])
        self.assertEqual(state["params"]["points"], 8000)
        self.assertAlmostEqual(state["params"]["magnet"], 3.0)
        reloaded = make_runtime(ctx=ctx)
        self.assertFalse(reloaded.params.enabled)
        self.assertEqual(reloaded.params.points, 8000)
        self.assertAlmostEqual(reloaded.params.magnet, 3.0)

    def test_garbage_settings_fall_back_to_defaults(self):
        ctx = FakeContext()
        runtime = make_runtime(ctx=ctx)
        runtime.update_params({"points": None, "duration": "x", "schema": "y", "size": float("inf")})
        state = runtime.params.to_state()
        self.assertEqual(state["points"], DEFAULT_POINTS)
        self.assertEqual(state["duration"], DEFAULT_DURATION)
        self.assertEqual(state["size"], 1.0)

    def test_empty_settings_reset_to_factory_defaults(self):
        ctx = FakeContext()
        runtime = make_runtime(ctx=ctx)
        runtime.update_params({"enabled": False, "points": 8000})
        runtime.update_params({})
        self.assertTrue(runtime.params.enabled)
        self.assertEqual(runtime.params.points, DEFAULT_POINTS)

    def test_newer_schema_warns_but_restores(self):
        ctx = FakeContext()
        runtime = make_runtime(ctx=ctx)
        runtime.restore_snapshot({"schema_version": 1, "params": {"schema": 99, "points": 9000}})
        self.assertEqual(runtime.params.points, 9000)
        self.assertEqual(runtime.params.schema, SCHEMA_VERSION)

    def test_state_snapshot_round_trip_and_restore_replaces_previous(self):
        source_runtime = make_runtime()
        source_runtime.update_params({"enabled": False, "points": 5000})
        snapshot = source_runtime.snapshot_state()
        target = make_runtime()
        target.restore_snapshot(snapshot)
        self.assertFalse(target.params.enabled)
        self.assertEqual(target.params.points, 5000)
        self.assertEqual(target.snapshot_state(), snapshot)


class PluginContributionTests(EntryTestCase):
    def test_harness_activation_contributions_and_release(self):
        kernel = HarnessKernel()
        plugin = VoxelSwarmIntroPlugin()
        instance = kernel.activate(plugin, plugin_id="voxel_swarm_intro", version="2.0.0")
        try:
            settings_pages = [
                item for item in kernel.contributions(EXT_SETTINGS_PAGES)
                if getattr(item, "page_id", None) == "voxel_swarm_intro:settings"
            ]
            self.assertEqual(len(settings_pages), 1)
            tools = [
                getattr(item, "tool_id", "")
                for item in kernel.contributions(EXT_AGENT_TOOLS)
            ]
            self.assertIn("voxel_swarm_intro:set_params", tools)
            self.assertIn("voxel_swarm_intro:clear_overlays", tools)
            state = plugin.export_state()
            self.assertEqual(state["schema_version"], 1)
            plugin.restore_state({"params": {"points": 9000, "enabled": False}})
            self.assertEqual(plugin.runtime.params.points, 9000)
            self.assertFalse(plugin.runtime.params.enabled)
            page = SwarmSettingsPage(None, plugin.runtime)
            self.assertEqual(page.objectName(), "voxel_swarm_settings_page")
            page.panel.set_params(SwarmParams(points=30000))
            self.assertEqual(page.panel._sliders["points"][0].value(), 30)
            page.deleteLater()
        finally:
            instance.deactivate()
        self.assertEqual(kernel.contributions(EXT_SETTINGS_PAGES), [])
        self.assertEqual(kernel.contributions(EXT_AGENT_TOOLS), [])
        self.assertFalse(instance.active)


if __name__ == "__main__":
    unittest.main()
