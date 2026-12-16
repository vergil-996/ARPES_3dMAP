# -*- coding: utf-8 -*-
"""2.0 画布体积事件端到端：真实内核 + 真实 voxel_swarm_intro 插件，无手动发事件。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from bandscope.contracts.canvas import ParticleCloud3D
from tests.plugins._official_support import (
    boot_runtime,
    build_plugin_package,
    ensure_app,
    load_source_via_shell,
    write_synthetic_4d,
)

PLUGIN_ID = "voxel_swarm_intro"
SHAPE = (8, 7, 9, 3)
CROP_REGION = {
    "view": "3d",
    "axes": ("X", "Y", "E"),
    "bounds": (1.0, 6.0, 1.0, 5.0, 2.0, 7.0),
    "operation": "crop",
}


class V2VolumeEventPluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from bandscope.kernel import packaging

        cls.app = ensure_app()
        cls._tmp = tempfile.TemporaryDirectory(prefix="bandscope-v2-volume-plugin-")
        cls.addClassCleanup(cls._tmp.cleanup)
        base = Path(cls._tmp.name)
        built = build_plugin_package(PLUGIN_ID, base / "dist")
        cls.plugins_root = base / "plugins"
        packaging.extract_archive(
            built.path, cls.plugins_root / PLUGIN_ID, app_version="2.0.0"
        )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-v2-volume-run-")
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.runtime, receipt = boot_runtime(
            base, external_roots=[self.plugins_root]
        )
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.addCleanup(self.runtime.shutdown)
        instance = self.runtime.active_instance(PLUGIN_ID)
        self.assertIsNotNone(instance)
        self.assertTrue(instance.active)
        self.plugin = instance.plugin
        self.swarm = self.plugin.runtime
        self.assertIsNotNone(self.swarm)
        npz = write_synthetic_4d(base / "synthetic.npz", shape=SHAPE)
        self.source_id = load_source_via_shell(self.runtime, npz)
        self.workspace = self.runtime.services.lookup("core.workspace")
        self.canvas = self.runtime.services.lookup("core.canvas")

    def _create_page(self, title="主页", params=None, parent_page_id=None):
        receipt = self.workspace.create_page(
            "builtin:home",
            source_id=self.source_id,
            parent_page_id=parent_page_id,
            params=dict(params or {}),
            title=title,
            open_view=True,
            activate=True,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return receipt

    def test_intro_transition_and_unload_never_leave_ghost_overlays(self):
        page = self._create_page()
        surface = self.canvas._views[page.view_id].surface
        self.assertFalse(getattr(surface, "native_backend", False))
        runs = list(self.swarm.active_runs)
        self.assertEqual(len(runs), 1)
        run = runs[0]
        self.assertEqual(run.kind, "intro")
        self.assertEqual(run.view_id, page.view_id)
        self.assertIn("voxel_swarm_intro:intro", run.layer_id)
        self.assertTrue(surface.overlay_items)
        self.assertTrue(
            all(isinstance(item, ParticleCloud3D) for item in surface.overlay_items)
        )
        first_frame = run.frame_count
        first_progress = run.progress
        self.assertEqual(self.swarm.step_animations(0.25), 1)
        self.assertGreater(run.frame_count, first_frame)
        self.assertGreater(run.progress, first_progress)
        self.assertEqual(self.swarm.step_animations(10.0), 0)
        self.assertEqual(len(self.swarm.active_runs), 0)
        self.assertEqual(len(surface.overlay_items), 0)
        self.assertEqual(len(self.canvas._overlays.overlays(page.view_id)), 0)

        cropped = self.workspace.update_page_params(
            page.page_id, {"crop_regions": [dict(CROP_REGION)]}, recompute=True
        )
        self.assertTrue(cropped.ok, cropped.message)
        runs = list(self.swarm.active_runs)
        self.assertEqual([item.kind for item in runs], ["exit"])
        self.assertEqual(runs[0].view_id, page.view_id)
        self.assertEqual(len(surface.overlay_items), 1)
        self.assertEqual(self.swarm.step_animations(10.0), 0)
        self.assertEqual(len(surface.overlay_items), 0)

        uncropped = self.workspace.update_page_params(
            page.page_id, {"crop_regions": []}, recompute=True
        )
        self.assertTrue(uncropped.ok, uncropped.message)
        runs = list(self.swarm.active_runs)
        self.assertEqual([item.kind for item in runs], ["enter"])
        self.assertTrue(surface.overlay_items)

        self.assertTrue(self.runtime.deactivate_plugin(PLUGIN_ID))
        self.assertEqual(len(self.swarm.active_runs), 0)
        self.assertEqual(len(self.canvas._overlays.overlays(page.view_id)), 0)
        self.assertEqual(len(surface.overlay_items), 0)
        for view_id in self.canvas.attached_views():
            attached = self.canvas._views[view_id]
            if attached.surface is not None:
                self.assertEqual(len(attached.surface.overlay_items), 0)

    def test_page_migration_drives_paired_swarm_runs_in_two_views(self):
        page = self._create_page()
        self.assertEqual(self.swarm.step_animations(10.0), 0)
        empty = self.workspace.open_empty_view(activate=False)
        self.assertTrue(empty.ok, empty.message)
        attached = self.workspace.attach_page_to_view(
            empty.view_id, page.page_id, activate=True
        )
        self.assertTrue(attached.ok, attached.message)
        runs = {run.kind: run for run in self.swarm.active_runs}
        self.assertIn("migrate_out", runs)
        self.assertIn("migrate_in", runs)
        self.assertEqual(runs["migrate_out"].view_id, page.view_id)
        self.assertEqual(runs["migrate_in"].view_id, empty.view_id)
        self.assertNotEqual(runs["migrate_out"].layer_id, runs["migrate_in"].layer_id)
        self.assertNotEqual(runs["migrate_out"].token, runs["migrate_in"].token)
        source_surface = self.canvas._views[page.view_id].surface
        target_surface = self.canvas._views[empty.view_id].surface
        self.assertTrue(source_surface.overlay_items)
        self.assertTrue(target_surface.overlay_items)
        self.assertEqual(
            {type(item).__name__ for item in target_surface.overlay_items},
            {"ParticleCloud3D"},
        )
        self.assertEqual(self.swarm.step_animations(10.0), 0)
        self.assertEqual(len(self.swarm.active_runs), 0)
        self.assertEqual(len(source_surface.overlay_items), 0)
        self.assertEqual(len(target_surface.overlay_items), 0)
        self.assertEqual(len(self.canvas._overlays.overlays(page.view_id)), 0)
        self.assertEqual(len(self.canvas._overlays.overlays(empty.view_id)), 0)

        # 再次触发迁移并在播放中途卸载插件：不得留下幽灵叠加层。
        second_empty = self.workspace.open_empty_view(activate=False)
        self.assertTrue(second_empty.ok, second_empty.message)
        retarget = self.workspace.attach_page_to_view(
            second_empty.view_id, page.page_id, activate=True
        )
        self.assertTrue(retarget.ok, retarget.message)
        self.assertTrue(self.swarm.active_runs)
        self.assertTrue(self.runtime.deactivate_plugin(PLUGIN_ID))
        self.assertEqual(len(self.swarm.active_runs), 0)
        for view_id in self.canvas.attached_views():
            self.assertEqual(len(self.canvas._overlays.overlays(view_id)), 0)
            attached_view = self.canvas._views[view_id]
            if attached_view.surface is not None:
                self.assertEqual(len(attached_view.surface.overlay_items), 0)


if __name__ == "__main__":
    unittest.main()
