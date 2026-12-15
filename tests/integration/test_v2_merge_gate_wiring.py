# -*- coding: utf-8 -*-
"""Merge Gate 2 真实内核集成测试：裁剪链、显示态写回、刷新与局部增强。"""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_CANVAS_TOOLS,
)
from bandscope.core.axis_interval import AxisInterval
from bandscope.core.crop_model import CropSelection
from bandscope.kernel.lifecycle import KernelRuntime
from tests.integration._v2_slice_support import write_synthetic_4d

BOUNDS_3D = (-1.6, 0.4, -2.0, 0.0, 0.0, 1.6)


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def process_events(app: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


class MergeGateWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-merge-gate2-")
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

    # ------------------------------------------------------------------ 引导辅助
    def _boot(self):
        data_root = self.tmp_root / "data"
        settings_dir = data_root / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        derived = self.tmp_root / "derived"
        (settings_dir / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(derived)}, ensure_ascii=False),
            encoding="utf-8",
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertIn("builtin.crop_selection", receipt.activated)
        self.assertIn("builtin.local_enhancement", receipt.activated)
        self.assertIn("builtin.slicing", receipt.activated)
        shell = runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.resize(1280, 800)
        window.show()
        process_events(self.app, rounds=2)
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz")
        loaded = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(loaded.ok, loaded.message)
        return runtime, data, workspace, canvas, fixture, loaded.source_id

    def _make_home(self, workspace, source_id, *, frame_index=0):
        receipt = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": int(frame_index)},
            title="主页",
            open_view=True,
            activate=True,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return receipt

    def _crop_manager(self, runtime):
        instance = runtime.active_instance("builtin.crop_selection")
        self.assertIsNotNone(instance)
        from bandscope.kernel.caller import caller_scope

        with caller_scope(instance.plugin_id, context=instance.context):
            for item in runtime.extensions.contributions(EXT_CANVAS_TOOLS):
                manager = getattr(item, "manager", None)
                if manager is not None:
                    return manager
        self.fail("未找到裁剪管理器")

    def _crop_home(self, runtime, workspace, fixture, home_receipt):
        manager = self._crop_manager(runtime)
        selection = CropSelection(
            "3d",
            ("X", "Y", "E"),
            (
                float(fixture["kx"][0]),
                float(fixture["kx"][2]),
                float(fixture["ky"][0]),
                float(fixture["ky"][1]),
                float(fixture["E"][2]),
                float(fixture["E"][0]),
            ),
        )
        result = manager.execute_crop(home_receipt.view_id, "crop", selection=selection)
        self.assertTrue(result.ok, result.message)
        self.assertIsNotNone(result.page_id)
        return result

    # ------------------------------------------------------------------ ② 裁剪 → 主页
    def test_crop_chain_reaches_home_render_model(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=0)
        result = self._crop_home(runtime, workspace, fixture, home)
        child = workspace.get_page(result.page_id)
        self.assertEqual(child.page_kind, "builtin:home")
        self.assertEqual(len(child.provenance["params"]["crop_regions"]), 1)
        self.assertIn(result.view_id, canvas.attached_views())
        attached = canvas._views[result.view_id]
        self.assertIsNone(attached.render_error)
        snapshot = attached.controller.surface._snapshot
        expected = fixture["data"][0:3, 0:2, 0:3, 0]
        np.testing.assert_allclose(snapshot.array, expected, rtol=1e-6, atol=1e-6)
        self.assertEqual(tuple(int(axis.values.size) for axis in snapshot.axes), (3, 2, 3))
        np.testing.assert_allclose(snapshot.axes[0].values, fixture["kx"][:3])
        np.testing.assert_allclose(snapshot.axes[1].values, fixture["ky"][:2])
        np.testing.assert_allclose(snapshot.axes[2].values, fixture["E"][:3])

    # ------------------------------------------------------------------ ① 裁剪 → 切片
    def test_crop_chain_reaches_axis_slice_provider(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=0)
        cropped = self._crop_home(runtime, workspace, fixture, home)
        slicing_instance = runtime.active_instance("builtin.slicing")
        self.assertIsNotNone(slicing_instance)
        slicing_runtime = slicing_instance.plugin.runtime
        source_page = workspace.get_page(cropped.page_id)
        receipts = slicing_runtime.create_axis_slice((2,), source_page=source_page)
        self.assertEqual(len(receipts), 1)
        receipt = receipts[0]
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "builtin:axis_integral")
        self.assertEqual(
            len(page.provenance["params"]["source_3d"]["crop_regions"]), 1
        )
        self.assertIn(receipt.view_id, canvas.attached_views())
        attached = canvas._views[receipt.view_id]
        self.assertIsNone(attached.render_error)
        snapshot = attached.controller.surface._snapshot
        # 轴积分范围默认四分位映射到裁剪后的 E 本地 1..2 → 原始 E 1..2。
        expected = np.sum(fixture["data"][0:3, 0:2, 1:3, 0], axis=2, dtype=np.float32).T
        np.testing.assert_allclose(snapshot.array, expected, rtol=1e-5, atol=1e-5)
        self.assertEqual(tuple(int(axis.values.size) for axis in snapshot.axes), (3, 2))
        np.testing.assert_allclose(snapshot.axes[0].values, fixture["kx"][:3])
        np.testing.assert_allclose(snapshot.axes[1].values, fixture["ky"][:2])

    # ------------------------------------------------------------------ ③ 显示态写回
    def test_display_state_writeback_changes_render_model_and_interval(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=0)
        state = runtime.services.lookup("builtin.display_controls.state")
        self.assertIsNotNone(state)
        attached = canvas._views[home.view_id]
        surface = attached.controller.surface

        state.set_levels(home.page_id, 10.0, 40.0, 90.0)
        page = workspace.get_page(home.page_id)
        self.assertEqual(page.provenance["params"]["display_style"]["levels"], (10.0, 40.0, 90.0))
        self.assertEqual(surface._snapshot.metadata["display_style"]["levels"], (10.0, 40.0, 90.0))

        state.set_opacity_points(
            home.page_id,
            [[0.0, 0.0], [0.5, 0.2], [1.0, 1.0]],
            interpolation="linear",
        )
        page = workspace.get_page(home.page_id)
        opacity = page.provenance["params"]["display_style"]["opacity"]
        self.assertEqual(opacity["interpolation"], "linear")
        self.assertEqual(opacity["points"], [[0.0, 0.0], [0.5, 0.2], [1.0, 1.0]])
        self.assertEqual(
            surface._snapshot.metadata["display_style"]["opacity"]["points"],
            [[0.0, 0.0], [0.5, 0.2], [1.0, 1.0]],
        )
        alpha_after_style = np.array(surface._snapshot.metadata["enhancement"]["alpha"], copy=True)

        state.set_colormap(home.page_id, "viridis")
        page = workspace.get_page(home.page_id)
        self.assertEqual(page.provenance["params"]["colormap"], "viridis")
        self.assertEqual(surface._snapshot.metadata["colormap"], "viridis")

        state.set_camera_pose(
            home.view_id,
            {"azimuth": 120.0, "elevation": 30.0, "roll": 0.0, "distance": 220.0},
        )
        page = workspace.get_page(home.page_id)
        self.assertAlmostEqual(page.provenance["params"]["camera_pose"]["azimuth"], 120.0)
        self.assertAlmostEqual(surface._snapshot.metadata["camera_pose"]["azimuth"], 120.0)

        request = state.commit_rotation(home.view_id, 25.0)
        self.assertTrue(state.accept_rotation_result(home.view_id, request, 25.0))
        page = workspace.get_page(home.page_id)
        self.assertAlmostEqual(page.provenance["params"]["rotation_deg"], 25.0)
        self.assertAlmostEqual(surface._snapshot.rotation_deg, 25.0)

        # 区间写回：轴切片按新区间重新出数。
        slicing_instance = runtime.active_instance("builtin.slicing")
        receipts = slicing_instance.plugin.runtime.create_axis_slice(
            (2,), source_page=workspace.get_page(home.page_id)
        )
        self.assertEqual(len(receipts), 1)
        axis_receipt = receipts[0]
        self.assertTrue(axis_receipt.ok, axis_receipt.message)
        space = state.time_space(
            fixture["E"], label="E", unit="eV", source="file", key="E"
        )
        interval = AxisInterval(
            float(np.min(fixture["E"])),
            float(np.max(fixture["E"])),
            low=-1.6,
            up=-0.8,
            axis_key="E",
        )
        state.remember_interval(axis_receipt.page_id, "axis", space, interval)
        axis_page = workspace.get_page(axis_receipt.page_id)
        params = axis_page.provenance["params"]
        self.assertEqual((params["low"], params["up"]), (3, 4))
        self.assertAlmostEqual(params["axis_interval"]["low"], -1.6)
        self.assertAlmostEqual(params["axis_interval"]["up"], -0.8)
        axis_attached = canvas._views[axis_receipt.view_id]
        self.assertIsNone(axis_attached.render_error)
        from scipy.ndimage import rotate as ndimage_rotate

        rotated_source = ndimage_rotate(
            np.asarray(fixture["data"][..., 0], dtype=np.float32),
            25.0,
            axes=(0, 1),
            reshape=False,
            order=1,
            mode="constant",
            cval=0.0,
            prefilter=True,
        )
        expected = np.sum(rotated_source[..., 3:5], axis=2, dtype=np.float32).T
        np.testing.assert_allclose(
            axis_attached.controller.surface._snapshot.array, expected, rtol=1e-5, atol=1e-5
        )
        # 局部增强的元数据通道受显示样式影响（这里同时验证其与样式共存）。
        self.assertEqual(alpha_after_style.shape, tuple(surface._snapshot.array.shape))

    # ------------------------------------------------------------------ ④ 局部增强渲染结果
    def test_local_enhancement_region_changes_render_model(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=0)
        enh_instance = runtime.active_instance("builtin.local_enhancement")
        enh_runtime = enh_instance.plugin.runtime
        before_page = workspace.get_page(home.page_id)
        before_state = before_page.provenance["params"].get("local_enhancement") or {}
        self.assertEqual(len(before_state.get("regions", [])), 0)
        region = enh_runtime.add_region()
        self.assertIsNotNone(region)
        page = workspace.get_page(home.page_id)
        self.assertEqual(page.title, before_page.title)
        self.assertEqual(page.is_custom_title, before_page.is_custom_title)
        state = page.provenance["params"]["local_enhancement"]
        self.assertEqual(len(state["regions"]), 1)
        attached = canvas._views[home.view_id]
        surface = attached.controller.surface
        fields = surface._snapshot.metadata.get("enhancement")
        self.assertIsInstance(fields, dict)
        self.assertTrue(fields["active"])
        self.assertEqual(fields["regions"][0]["status"], "ready")
        self.assertEqual(tuple(fields["color"].shape), tuple(surface._snapshot.array.shape))
        self.assertEqual(tuple(fields["alpha"].shape), tuple(surface._snapshot.array.shape))

        from bandscope.builtin.local_enhancement.state import snapshot_context
        from bandscope.processing.local_enhancement import resolve_display

        snapshot = data.capture_view_data(page_id=home.page_id, scope="displayed_current")
        context = snapshot_context(snapshot)
        baseline_state = copy.deepcopy(state)
        baseline_state["regions"] = []
        baseline = resolve_display(context, baseline_state)
        self.assertIsNotNone(baseline)
        changed = (
            not np.allclose(fields["color"], baseline["color"], equal_nan=True)
            or not np.allclose(fields["alpha"], baseline["alpha"], equal_nan=True)
        )
        self.assertTrue(changed, "局部增强区域应改变渲染通道")

    # ------------------------------------------------------------------ 刷新视图与参数更新
    def test_refresh_view_recomputes_and_unknown_view_is_silent(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=0)
        slicing_instance = runtime.active_instance("builtin.slicing")
        receipts = slicing_instance.plugin.runtime.create_axis_slice(
            (2,), source_page=workspace.get_page(home.page_id)
        )
        receipt = receipts[0]
        self.assertTrue(receipt.ok, receipt.message)
        provider = slicing_instance.plugin.axis_provider
        attached = canvas._views[receipt.view_id]
        self.assertIsNotNone(attached)
        calls_before = len(provider.compute_calls)

        # 页面参数变更走 update_page_params；recompute=False 时只写回不重算。
        updated = workspace.update_page_params(
            receipt.page_id, {"rotation_deg": 35.0}, recompute=False
        )
        self.assertTrue(updated.ok, updated.message)
        self.assertEqual(len(provider.compute_calls), calls_before)
        self.assertEqual(workspace.get_page(receipt.page_id).provenance["params"]["rotation_deg"], 35.0)

        canvas.refresh_view("missing-view")
        before_refresh = len(provider.compute_calls)
        canvas.refresh_view(receipt.view_id)
        self.assertGreater(len(provider.compute_calls), before_refresh)
        self.assertAlmostEqual(attached.controller.surface._snapshot.rotation_deg, 35.0)

        # 默认 recompute=True：发布 workspace.page_updated 直接触发画布重算。
        before_event = len(provider.compute_calls)
        updated2 = workspace.update_page_params(receipt.page_id, {"rotation_deg": 50.0})
        self.assertTrue(updated2.ok, updated2.message)
        self.assertGreater(len(provider.compute_calls), before_event)
        self.assertAlmostEqual(
            canvas._views[receipt.view_id].controller.surface._snapshot.rotation_deg, 50.0
        )

        # 缺页与停用实例回执。
        missing = workspace.update_page_params("missing-page", {"rotation_deg": 10.0})
        self.assertFalse(missing.ok)
        self.assertEqual(missing.code, "page_not_found")
        raw_workspace = workspace
        instance = runtime.active_instance("builtin.workspace")
        instance.deactivate()
        stale = raw_workspace.update_page_params(receipt.page_id, {"rotation_deg": 5.0})
        self.assertFalse(stale.ok)
        self.assertEqual(stale.code, "stale_instance")
        # 画布停用后 refresh_view 静默返回。
        canvas.shutdown()
        canvas.refresh_view(receipt.view_id)


if __name__ == "__main__":
    unittest.main()
