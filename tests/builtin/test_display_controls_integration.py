# -*- coding: utf-8 -*-
"""``builtin:home`` 与显示控制插件在真实微内核中的集成回归（合成 4D 数据）。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from bandscope.builtin.display_controls.entry import STATE_SERVICE_ID
from bandscope.contracts.data import DataKind
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
)
from tests.builtin.test_display_controls_support import (
    boot_wave2_runtime,
    ensure_app,
    process_events,
    write_synthetic_4d,
)


class DisplayControlsRuntimeIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-r6a-display-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=4)
        try:
            import bandscope.ui.theme as theme

            theme.set_theme("light")
        except Exception:
            pass
        self._tmp.cleanup()

    def _boot(self):
        runtime, receipt = boot_wave2_runtime(self.tmp_root)
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertIn("builtin.display_controls", receipt.activated)
        self.assertIn("builtin.denoise", receipt.activated)
        shell = runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.resize(1280, 800)
        window.show()
        process_events(self.app)
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz")
        loaded = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(loaded.ok, loaded.message)
        return runtime, window, data, workspace, canvas, fixture, loaded.source_id

    def test_home_page_creation_mount_duplicate_and_invalid_params(self):
        runtime, window, data, workspace, canvas, fixture, source_id = self._boot()

        invalid = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": 1, "time_range": [0, 2]},
            open_view=True,
            activate=True,
        )
        self.assertFalse(invalid.ok)
        self.assertEqual(invalid.code, "invalid_params")
        self.assertFalse(invalid.page_registered)

        single = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": 1},
            open_view=True,
            activate=True,
        )
        self.assertTrue(single.ok, single.message)
        self.assertTrue(single.page_registered and single.view_opened and single.focused)
        page = workspace.get_page(single.page_id)
        self.assertEqual(page.page_kind, "builtin:home")
        self.assertEqual(page.owner_plugin_id, "builtin.display_controls")
        self.assertEqual(page.provenance["params"]["frame_index"], 1)
        self.assertIn(single.view_id, canvas.attached_views())
        attached = canvas._views[single.view_id]
        self.assertEqual(attached.controller.surface_kind, "3d")
        self.assertIsNone(attached.render_error)
        np.testing.assert_array_equal(
            attached.controller.surface._snapshot.array,
            fixture["data"][..., 1],
        )
        snapshot = data.capture_view_data(page_id=page.page_id, scope="displayed_current")
        self.assertEqual(snapshot.kind, DataKind.VOLUME_3D)
        np.testing.assert_array_equal(snapshot.array, fixture["data"][..., 1])

        duplicated = workspace.duplicate_page(page_id=page.page_id, open_view=True, activate=True)
        self.assertTrue(duplicated.ok, duplicated.message)
        self.assertTrue(duplicated.page_registered and duplicated.view_opened)
        self.assertNotEqual(duplicated.page_id, page.page_id)
        clone = workspace.get_page(duplicated.page_id)
        self.assertEqual(clone.page_kind, "builtin:home")
        self.assertEqual(clone.owner_plugin_id, "builtin.display_controls")
        self.assertEqual(clone.provenance["params"]["frame_index"], 1)
        self.assertEqual(clone.provenance["duplicated_from"], page.page_id)
        self.assertIn(duplicated.view_id, canvas.attached_views())
        clone_attached = canvas._views[duplicated.view_id]
        self.assertIsNone(clone_attached.render_error)
        np.testing.assert_array_equal(
            clone_attached.controller.surface._snapshot.array,
            fixture["data"][..., 1],
        )

        # 时间区间页面与复制页共享同一求和口径。
        interval_page = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"time_range": [0, 2], "e_flipped": True},
            open_view=True,
            activate=True,
        )
        self.assertTrue(interval_page.ok, interval_page.message)
        expected_sum = np.sum(fixture["data"][..., 0:3], axis=3, dtype=np.float32)
        interval_snapshot = data.capture_view_data(
            page_id=interval_page.page_id, scope="displayed_current"
        )
        np.testing.assert_array_equal(interval_snapshot.array, expected_sum)
        self.assertEqual(interval_snapshot.metadata["aggregation"], "time_interval_sum")
        self.assertTrue(interval_snapshot.e_flipped)
        interval_attached = canvas._views[interval_page.view_id]
        self.assertIsNone(interval_attached.render_error)
        np.testing.assert_array_equal(
            interval_attached.controller.surface._snapshot.array, expected_sum
        )
        interval_clone = workspace.duplicate_page(
            page_id=interval_page.page_id, open_view=False, activate=False
        )
        self.assertTrue(interval_clone.ok, interval_clone.message)
        self.assertTrue(interval_clone.page_registered)
        self.assertFalse(interval_clone.view_opened)
        cloned_params = workspace.get_page(interval_clone.page_id).provenance["params"]
        self.assertEqual(cloned_params["time_range"], [0, 2])
        self.assertTrue(cloned_params["e_flipped"])
        clone_snapshot = data.capture_view_data(
            page_id=interval_clone.page_id, scope="displayed_current"
        )
        np.testing.assert_array_equal(clone_snapshot.array, expected_sum)
        self.assertEqual(len(workspace.list_views()), 3)
        self.assertEqual(len(workspace.list_pages()), 4)

        # 视角/显示控制状态服务存在且健康。
        state = runtime.services.lookup(STATE_SERVICE_ID)
        self.assertIsNotNone(state)
        self.assertTrue(state.health_check())
        self.assertEqual(state.colormap(), "magma")

        runtime.shutdown()
        self.runtime = None
        process_events(self.app, rounds=4)
        self.assertEqual(tuple(runtime.instances()), ())

    def test_display_control_state_tracks_workspace_focus_events(self):
        runtime, window, data, workspace, canvas, fixture, source_id = self._boot()
        state = runtime.services.lookup(STATE_SERVICE_ID)
        self.assertIsNotNone(state)

        first = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": 0},
            open_view=True,
            activate=True,
        )
        self.assertTrue(first.ok, first.message)
        self.assertEqual(state.active_view_id, first.view_id)
        self.assertEqual(state.active_page_id, first.page_id)

        second = workspace.duplicate_page(open_view=True, activate=True)
        self.assertTrue(second.ok, second.message)
        self.assertEqual(state.active_view_id, second.view_id)
        self.assertEqual(state.active_page_id, second.page_id)

        # 关闭聚焦视图后焦点回到剩余视图，状态服务随之更新。
        closed = workspace.close_view(second.view_id)
        self.assertTrue(closed.ok, closed.message)
        remaining = workspace.active_view()
        self.assertIsNotNone(remaining)
        self.assertEqual(state.active_view_id, remaining.view_id)
        self.assertEqual(state.active_page_id, remaining.page_id)

        # 旋转代次守卫在真实运行时上下文中同样丢弃过期结果。
        preview = state.preview_rotation(first.view_id, 30.0)
        self.assertAlmostEqual(preview, 30.0)
        request = state.commit_rotation(first.view_id, 45.0)
        self.assertTrue(state.accept_rotation_result(first.view_id, request, 45.0))
        state.preview_rotation(first.view_id, 60.0)
        self.assertFalse(state.accept_rotation_result(first.view_id, request, 45.0))
        self.assertAlmostEqual(state.rotation(first.view_id).applied_angle, 45.0)

    def test_deactivating_display_controls_unloads_home_views_but_keeps_page_records(self):
        runtime, window, data, workspace, canvas, fixture, source_id = self._boot()
        home = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": 1},
            open_view=True,
            activate=True,
        )
        self.assertTrue(home.ok, home.message)
        self.assertIn(home.view_id, canvas.attached_views())
        shell = runtime.services.lookup(CORE_SHELL)
        host = window.slot_host("sidebar.right.cards")
        self.assertTrue(host.widgets_for_item("anchor:card.camera"))

        self.assertTrue(runtime.deactivate_plugin("builtin.display_controls"))
        process_events(self.app, rounds=4)
        self.assertNotIn(home.view_id, canvas.attached_views())
        # 页面记录保留，但视图已卸载，锚点控件全部销毁。
        self.assertIsNotNone(workspace.get_page(home.page_id))
        self.assertEqual(host.widgets_for_item("anchor:card.camera"), [])
        self.assertEqual(host.widgets_for_item("anchor:card.levels"), [])
        self.assertIsNone(runtime.services.lookup(STATE_SERVICE_ID))
        runtime.shutdown()
        self.runtime = None
        process_events(self.app, rounds=4)
        self.assertEqual(tuple(runtime.instances()), ())


if __name__ == "__main__":
    unittest.main()
