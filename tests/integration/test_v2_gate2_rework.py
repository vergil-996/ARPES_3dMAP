# -*- coding: utf-8 -*-
"""Merge Gate 2 第二轮返工回归：B1–B7 与页型参数写回约束。

全部使用真实 KernelRuntime、临时目录、合成 4D 数据与离屏平台，不读取真实实验文件。
"""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from scipy.ndimage import rotate as ndimage_rotate
from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.canvas.surfaces import BuiltinSurface3D
from bandscope.builtin.crop_selection.entry import (
    COMMAND_APPLY_CROP,
    COMMAND_APPLY_ERASE,
    COMMAND_LIST_SELECTIONS,
)
from bandscope.builtin.denoise.pipeline import PIPELINE_SERVICE_ID
from bandscope.builtin.slicing.common import (
    COMMAND_GENERATE_PATH,
    COMMAND_SLICE_THREE,
    COMMAND_TOGGLE_PATH,
)
from bandscope.contracts.canvas import EventAction, PointerEvent2D
from bandscope.contracts.data import DataKind
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EXT_AGENT_TOOLS,
    EXT_CANVAS_TOOLS,
    EXT_UI_SLOTS,
    PageRecord,
)
from bandscope.contracts.ui import WorkspaceContext
from bandscope.core.crop_model import CropSelection
from bandscope.core.path_slice import PathNode, write_draft
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.processing.denoise_engines import DenoiseEngines
from bandscope.core.camera_pose import vectors_from_pose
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


def _rotate_volume(volume: np.ndarray, angle: float) -> np.ndarray:
    return ndimage_rotate(
        np.asarray(volume, dtype=np.float32),
        float(angle),
        axes=(0, 1),
        reshape=False,
        order=1,
        mode="constant",
        cval=0.0,
        prefilter=True,
    )


def _view_for_page(workspace, page_id: str) -> str:
    for record in workspace.list_views() or ():
        if str(getattr(record, "page_id", "") or "") == str(page_id):
            return str(record.view_id)
    return ""


class Gate2ReworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-gate2-rework-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None
        self.window = None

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
        for plugin_id in (
            "builtin.display_controls",
            "builtin.denoise",
            "builtin.crop_selection",
            "builtin.local_enhancement",
            "builtin.slicing",
        ):
            self.assertIn(plugin_id, receipt.activated)
        shell = runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        self.window = window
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

    def _make_home(self, workspace, source_id, *, frame_index=0, activate=True):
        receipt = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": int(frame_index)},
            title="主页",
            open_view=True,
            activate=activate,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return receipt

    def _make_axis_slice(self, runtime, workspace, source_page, axis_indices=(2,)):
        instance = runtime.active_instance("builtin.slicing")
        receipts = instance.plugin.runtime.create_axis_slice(
            axis_indices, source_page=source_page
        )
        self.assertEqual(len(receipts), len(axis_indices))
        for receipt in receipts:
            self.assertTrue(receipt.ok, receipt.message)
        return receipts[0]

    def _make_path(self, runtime, workspace, slice_page):
        params = workspace.get_page(slice_page.page_id).provenance["params"]
        write_draft(params, [PathNode(0, 1, "P1"), PathNode(3, 1, "P2")])
        instance = runtime.active_instance("builtin.slicing")
        receipt = instance.plugin.runtime.generate_path_slice()
        self.assertIsNotNone(receipt)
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

    def _enhancement_runtime(self, runtime):
        instance = runtime.active_instance("builtin.local_enhancement")
        self.assertIsNotNone(instance)
        return instance.plugin.runtime

    def _rendered_snapshot(self, canvas, view_id):
        attached = canvas._views[view_id]
        self.assertIsNone(attached.render_error)
        return attached.controller.surface._snapshot

    def _crop_selection_3d(self, fixture, bounds=BOUNDS_3D):
        return CropSelection("3d", ("X", "Y", "E"), tuple(float(v) for v in bounds))

    # ------------------------------------------------------------------ B1
    def test_b1_surface3d_consumes_style_enhancement_camera_and_rotation(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=0)
        enh_runtime = self._enhancement_runtime(runtime)
        region = enh_runtime.add_region()
        self.assertIsNotNone(region)
        style = {
            "display_mode": "independent",
            "levels": (10.0, 40.0, 90.0),
            "opacity_mode": "线性",
            "colormap_range": (0.1, 0.9),
            "normalization": {"mode": "full"},
            "opacity": {
                "points": [[0.0, 0.0], [0.5, 0.8], [1.0, 1.0]],
                "interpolation": "linear",
            },
        }
        updated = workspace.update_page_params(
            home.page_id,
            {
                "display_style": style,
                "colormap": "viridis",
                "camera_pose": {
                    "azimuth": 120.0,
                    "elevation": 30.0,
                    "roll": 15.0,
                    "distance": 220.0,
                },
                "rotation_deg": 15.0,
            },
        )
        self.assertTrue(updated.ok, updated.message)
        snapshot = self._rendered_snapshot(canvas, home.view_id)
        self.assertTrue(snapshot.metadata.get("rotation_applied"))

        surface = BuiltinSurface3D(view_id="gate2-b1")
        calls = []

        class _FakeSession:
            def render(self, volume, levels, opac_mode, **kwargs):
                calls.append(
                    {
                        "volume": np.array(volume, copy=True),
                        "levels": tuple(levels),
                        "opac_mode": opac_mode,
                        **kwargs,
                    }
                )
                return None

        class _FakeCamera:
            focal_point = (0.0, 0.0, 0.0)
            position = None
            up = None

            def OrthogonalizeViewUp(self):
                return None

        class _FakePlotter:
            def __init__(self):
                self.camera = _FakeCamera()
                self.rendered = 0

            def render(self):
                self.rendered += 1

        plotter = _FakePlotter()
        surface.native_backend = True
        surface.volume_session = _FakeSession()
        surface.plotter = plotter
        surface.set_snapshot(snapshot)
        self.assertTrue(calls)
        last = calls[-1]
        self.assertEqual(last["levels"], (10.0, 40.0, 90.0))
        self.assertEqual(last["cmap"], "viridis")
        self.assertEqual(last["opac_mode"], "线性")
        fields = last.get("display_fields")
        self.assertIsInstance(fields, dict)
        self.assertTrue(fields.get("active"))
        self.assertEqual(tuple(fields["color"].shape), tuple(snapshot.array.shape))
        self.assertEqual(tuple(fields["alpha"].shape), tuple(snapshot.array.shape))
        self.assertAlmostEqual(float(fields["background_level_info"]["black_pos"]), 0.1, places=6)
        self.assertAlmostEqual(float(fields["background_level_info"]["white_pos"]), 0.9, places=6)
        # VolumeRenderSession rotates the native lattice. The fixed-grid
        # snapshot used for analysis has already been resampled independently.
        native = np.asarray(fixture["data"][..., 0], dtype=np.float32)
        np.testing.assert_array_equal(last["volume"], native)
        self.assertAlmostEqual(last["rotation_angle"], 15.0)
        self.assertEqual(len(last["clip_ranges"]), 6)
        np.testing.assert_allclose(snapshot.array, _rotate_volume(native, 15.0), rtol=1e-6, atol=1e-6)
        np.testing.assert_allclose(_rotate_volume(last["volume"], last["rotation_angle"]),
                                   snapshot.array, rtol=1e-6, atol=1e-6)
        expected_position, expected_up = vectors_from_pose(
            120.0, 30.0, 15.0, 220.0, (0.0, 0.0, 0.0)
        )
        np.testing.assert_allclose(plotter.camera.position, expected_position, atol=1e-9)
        np.testing.assert_allclose(plotter.camera.up, expected_up, atol=1e-9)
        self.assertGreaterEqual(plotter.rendered, 1)
        self.assertAlmostEqual(surface.rotation_deg, 15.0)

        # 独立快照只带 rotation_deg 元数据时，3D 表面也必须真正旋转体数据。
        raw = copy.deepcopy(snapshot)
        raw = raw.__class__(
            scope=raw.scope,
            kind=raw.kind,
            source_id=raw.source_id,
            array=np.asarray(fixture["data"][..., 0], dtype=np.float32),
            axes=raw.axes,
            data_generation=raw.data_generation,
            metadata={"rotation_deg": 23.0, "display_style": style, "colormap": "plasma"},
        )
        calls.clear()
        surface.set_snapshot(raw)
        expected_rotated = _rotate_volume(fixture["data"][..., 0], 23.0)
        np.testing.assert_allclose(calls[-1]["volume"], expected_rotated, rtol=1e-5, atol=1e-5)
        self.assertEqual(calls[-1]["cmap"], "plasma")

    # ------------------------------------------------------------------ B2
    def test_b2_live_rotation_home_axis_slice_and_3d_rotation_slot(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=0)
        state = runtime.services.lookup("builtin.display_controls.state")
        request = state.commit_rotation(home.view_id, 30.0)
        self.assertTrue(state.accept_rotation_result(home.view_id, request, 30.0))
        page = workspace.get_page(home.page_id)
        self.assertAlmostEqual(page.provenance["params"]["rotation_deg"], 30.0)
        home_snapshot = self._rendered_snapshot(canvas, home.view_id)
        expected_home = _rotate_volume(fixture["data"][..., 0], 30.0)
        np.testing.assert_allclose(home_snapshot.array, expected_home, rtol=1e-5, atol=1e-5)
        self.assertAlmostEqual(home_snapshot.rotation_deg, 30.0)

        # 旋转入口在 3D 上同样可见（槽位可见性判定）。
        rotation_items = [
            item
            for item in runtime.extensions.contributions(EXT_UI_SLOTS)
            if getattr(item, "item_id", "") == "anchor:tool.rotation"
        ]
        self.assertTrue(rotation_items)
        self.assertTrue(
            rotation_items[0].when.matches(WorkspaceContext(view_kind="3d", has_source=True))
        )

        # 直接轴切片按页面当前角度重建来源体后再积分，法向区间/坐标保持固定。
        slice_receipt = self._make_axis_slice(runtime, workspace, workspace.get_page(home.page_id))
        slice_page = workspace.get_page(slice_receipt.page_id)
        params_before = copy.deepcopy(slice_page.provenance["params"])
        low, up = int(params_before["low"]), int(params_before["up"])
        interval_before = dict(params_before["axis_interval"])
        snapshot30 = self._rendered_snapshot(canvas, slice_receipt.view_id)
        expected30 = np.sum(expected_home[:, :, low : up + 1], axis=2, dtype=np.float32).T
        np.testing.assert_allclose(snapshot30.array, expected30, rtol=1e-5, atol=1e-5)
        np.testing.assert_allclose(snapshot30.axes[0].values, fixture["kx"])
        np.testing.assert_allclose(snapshot30.axes[1].values, fixture["ky"])

        updated = workspace.update_page_params(slice_receipt.page_id, {"rotation_deg": 55.0})
        self.assertTrue(updated.ok, updated.message)
        latest_page = workspace.get_page(slice_receipt.page_id)
        self.assertEqual((latest_page.provenance["params"]["low"], latest_page.provenance["params"]["up"]), (low, up))
        self.assertEqual(dict(latest_page.provenance["params"]["axis_interval"]), interval_before)
        snapshot55 = self._rendered_snapshot(canvas, slice_receipt.view_id)
        expected55 = np.sum(
            _rotate_volume(fixture["data"][..., 0], 55.0)[:, :, low : up + 1],
            axis=2,
            dtype=np.float32,
        ).T
        np.testing.assert_allclose(snapshot55.array, expected55, rtol=1e-4, atol=1e-4)
        np.testing.assert_allclose(snapshot55.axes[0].values, fixture["kx"])
        np.testing.assert_allclose(snapshot55.axes[1].values, fixture["ky"])
        self.assertFalse(np.allclose(snapshot30.array, snapshot55.array, atol=1e-4))

        # axis_integral_crop 同样按当前角度重建来源体。
        crop_params = copy.deepcopy(latest_page.provenance["params"])
        crop_params["rotation_deg"] = 20.0
        crop_page_receipt = workspace.create_page(
            "builtin:axis_integral_crop",
            source_id=source_id,
            parent_page_id=slice_page.page_id,
            params=crop_params,
            title="裁剪切片",
            open_view=True,
            activate=True,
        )
        self.assertTrue(crop_page_receipt.ok, crop_page_receipt.message)
        crop_snapshot = self._rendered_snapshot(canvas, crop_page_receipt.view_id)
        expected_crop = np.sum(
            _rotate_volume(fixture["data"][..., 0], 20.0)[:, :, low : up + 1],
            axis=2,
            dtype=np.float32,
        ).T
        np.testing.assert_allclose(crop_snapshot.array, expected_crop, rtol=1e-4, atol=1e-4)
        np.testing.assert_allclose(crop_snapshot.axes[0].values, fixture["kx"])
        np.testing.assert_allclose(crop_snapshot.axes[1].values, fixture["ky"])
        self.assertAlmostEqual(crop_snapshot.rotation_deg, 20.0)

    # ------------------------------------------------------------------ B3
    def test_b3_denoise_source_transform_reaches_home_and_slice_render(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=0)
        raw_before = data.capture_view_data(page_id=home.page_id, scope="displayed_current")
        self.assertNotIn("applied_transforms", raw_before.metadata)
        np.testing.assert_array_equal(raw_before.array, fixture["data"][..., 0])

        pipeline = runtime.services.lookup(PIPELINE_SERVICE_ID)
        self.assertIsNotNone(pipeline)
        pipeline.set_pipeline(
            [
                {
                    "id": "g1",
                    "label": "高斯平滑",
                    "params": {"sigma_kx": 0.7, "sigma_ky": 0.7, "sigma_e": 0.7},
                }
            ]
        )
        receipt = pipeline.apply_async()
        self.assertTrue(receipt["ok"], receipt)
        deadline = time.time() + 15.0
        while time.time() < deadline and pipeline.status() != "applied":
            process_events(self.app, rounds=1)
            time.sleep(0.05)
        process_events(self.app, rounds=4)
        self.assertEqual(pipeline.status(), "applied", pipeline.info())
        methods = pipeline.active_methods()
        expected_full = DenoiseEngines.apply_pipeline(fixture["data"], methods)
        self.assertEqual(tuple(expected_full.shape), tuple(fixture["data"].shape))

        transformed = data.capture_view_data(page_id=home.page_id, scope="displayed_current")
        self.assertIn("builtin.denoise:source", transformed.metadata.get("applied_transforms", []))
        np.testing.assert_allclose(transformed.array, expected_full[..., 0], rtol=1e-5, atol=1e-5)
        home_snapshot = self._rendered_snapshot(canvas, home.view_id)
        np.testing.assert_allclose(home_snapshot.array, expected_full[..., 0], rtol=1e-5, atol=1e-5)

        slice_receipt = self._make_axis_slice(runtime, workspace, workspace.get_page(home.page_id))
        slice_page = workspace.get_page(slice_receipt.page_id)
        low = int(slice_page.provenance["params"]["low"])
        up = int(slice_page.provenance["params"]["up"])
        expected_slice = np.sum(
            expected_full[..., 0][:, :, low : up + 1], axis=2, dtype=np.float32
        ).T
        slice_snapshot = self._rendered_snapshot(canvas, slice_receipt.view_id)
        np.testing.assert_allclose(slice_snapshot.array, expected_slice, rtol=1e-4, atol=1e-4)
        self.assertNotAlmostEqual(
            float(np.max(slice_snapshot.array)), float(np.sum(fixture["data"][..., 0][:, :, low : up + 1], axis=2).T.max()), places=2
        )

    # ------------------------------------------------------------------ BF-1 / NB-1
    def test_bf1_pending_denoise_edit_keeps_committed_render_and_blocks(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=0)
        pipeline = runtime.services.lookup(PIPELINE_SERVICE_ID)
        self.assertIsNotNone(pipeline)
        pipeline.set_pipeline(
            [
                {
                    "id": "g1",
                    "label": "高斯平滑",
                    "params": {"sigma_kx": 0.7, "sigma_ky": 0.7, "sigma_e": 0.7},
                }
            ]
        )
        receipt = pipeline.apply_async()
        self.assertTrue(receipt["ok"], receipt)
        deadline = time.time() + 15.0
        while time.time() < deadline and pipeline.status() != "applied":
            process_events(self.app, rounds=1)
            time.sleep(0.05)
        process_events(self.app, rounds=4)
        self.assertEqual(pipeline.status(), "applied", pipeline.info())
        committed_signature = pipeline.signature()
        expected_full = DenoiseEngines.apply_pipeline(fixture["data"], pipeline.active_methods())
        rendered_before = self._rendered_snapshot(canvas, home.view_id)
        np.testing.assert_allclose(
            rendered_before.array, expected_full[..., 0], rtol=1e-5, atol=1e-5
        )
        self.assertIn(
            "builtin.denoise:source",
            rendered_before.metadata.get("applied_transforms", []),
        )

        # 真实改参数：签名变化、管线进入 pending，但并未提交新结果。
        edit = pipeline.set_pipeline(
            [
                {
                    "id": "g1",
                    "label": "高斯平滑",
                    "params": {"sigma_kx": 2.5, "sigma_ky": 0.7, "sigma_e": 0.7},
                }
            ]
        )
        self.assertTrue(edit["ok"], edit)
        self.assertEqual(pipeline.status(), "pending")
        self.assertNotEqual(pipeline.signature(), committed_signature)
        self.assertEqual(pipeline.committed_signature(), committed_signature)
        self.assertIsNotNone(pipeline.result_array())

        # 任意刷新（refresh_view + 显示参数更新）都必须保持已提交的去噪结果。
        canvas.refresh_view(home.view_id)
        process_events(self.app, rounds=2)
        updated = workspace.update_page_params(home.page_id, {"colormap": "viridis"})
        self.assertTrue(updated.ok, updated.message)
        process_events(self.app, rounds=2)
        rendered_after = self._rendered_snapshot(canvas, home.view_id)
        np.testing.assert_allclose(
            rendered_after.array, expected_full[..., 0], rtol=1e-5, atol=1e-5
        )
        self.assertIn(
            "builtin.denoise:source",
            rendered_after.metadata.get("applied_transforms", []),
        )
        displayed = data.capture_view_data(page_id=home.page_id, scope="displayed_current")
        self.assertIn(
            "builtin.denoise:source",
            displayed.metadata.get("applied_transforms", []),
        )
        np.testing.assert_allclose(
            displayed.array, expected_full[..., 0], rtol=1e-5, atol=1e-5
        )
        raw = data.capture_view_data(scope="source_raw")
        self.assertIn("builtin.denoise:source", raw.metadata.get("applied_transforms", []))
        np.testing.assert_allclose(raw.array, expected_full, rtol=1e-5, atol=1e-5)

        # NB-1：source_raw 分块读取与已应用变换后的整块一致，不得静默返回原始体。
        size = 2 if int(raw.array.shape[0]) >= 2 else 1
        blocks = tuple(raw.blocks("X", size))
        self.assertTrue(blocks)
        reconstructed = np.concatenate([np.asarray(block.array) for block in blocks], axis=0)
        np.testing.assert_allclose(reconstructed, raw.array, rtol=1e-5, atol=1e-5)
        np.testing.assert_allclose(reconstructed, expected_full, rtol=1e-5, atol=1e-5)
        for block in blocks:
            np.testing.assert_allclose(
                block.array,
                raw.array[block.start : block.stop + 1],
                rtol=1e-5,
                atol=1e-5,
            )

    # ------------------------------------------------------------------ 二次去噪回归
    def test_reapply_denoise_computes_single_pass_from_raw(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=0)
        pipeline = runtime.services.lookup(PIPELINE_SERVICE_ID)
        self.assertIsNotNone(pipeline)

        def wait_applied():
            deadline = time.time() + 15.0
            while time.time() < deadline and pipeline.status() != "applied":
                process_events(self.app, rounds=1)
                time.sleep(0.05)
            process_events(self.app, rounds=4)
            self.assertEqual(pipeline.status(), "applied", pipeline.info())

        pipeline.set_pipeline(
            [
                {
                    "id": "g1",
                    "label": "高斯平滑",
                    "params": {"sigma_kx": 0.7, "sigma_ky": 0.7, "sigma_e": 0.7},
                }
            ]
        )
        receipt = pipeline.apply_async()
        self.assertTrue(receipt["ok"], receipt)
        wait_applied()
        expected_a = DenoiseEngines.apply_pipeline(fixture["data"], pipeline.active_methods())

        # 已提交 A 后真实改参数：pending 期间刷新仍显示 A（BF-1），随后提交 B。
        edit = pipeline.set_pipeline(
            [
                {
                    "id": "g1",
                    "label": "高斯平滑",
                    "params": {"sigma_kx": 2.5, "sigma_ky": 0.7, "sigma_e": 0.7},
                }
            ]
        )
        self.assertTrue(edit["ok"], edit)
        self.assertEqual(pipeline.status(), "pending")
        canvas.refresh_view(home.view_id)
        process_events(self.app, rounds=2)
        rendered_pending = self._rendered_snapshot(canvas, home.view_id)
        np.testing.assert_allclose(
            rendered_pending.array, expected_a[..., 0], rtol=1e-5, atol=1e-5
        )

        receipt = pipeline.apply_async()
        self.assertTrue(receipt["ok"], receipt)
        wait_applied()
        second_methods = pipeline.active_methods()
        expected_b = DenoiseEngines.apply_pipeline(fixture["data"], second_methods)
        double = DenoiseEngines.apply_pipeline(expected_a, second_methods)
        committed = pipeline.result_array()
        self.assertIsNotNone(committed)
        # 必须等于「对原始体单次应用 B」，不得是「A 之后再应用 B」的二次去噪。
        np.testing.assert_allclose(committed, expected_b, rtol=1e-5, atol=1e-5)
        self.assertGreater(
            float(np.max(np.abs(np.asarray(committed, dtype=np.float64) - double))), 1e-3
        )

        canvas.refresh_view(home.view_id)
        process_events(self.app, rounds=2)
        rendered = self._rendered_snapshot(canvas, home.view_id)
        np.testing.assert_allclose(rendered.array, expected_b[..., 0], rtol=1e-5, atol=1e-5)
        raw = data.capture_view_data(scope="source_raw")
        np.testing.assert_allclose(raw.array, expected_b, rtol=1e-5, atol=1e-5)

        # 新契约参数：显式跳过源级变换时必须拿到未变换原始体。
        untransformed = data.capture_view_data(
            scope="source_raw", include_source_transforms=False
        )
        self.assertNotIn("applied_transforms", untransformed.metadata or {})
        np.testing.assert_allclose(untransformed.array, fixture["data"], rtol=1e-5, atol=1e-5)

    # ------------------------------------------------------------------ NB-2
    def test_nb2_local_enhancement_reads_copy_and_writes_initial_state_by_event(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=0)
        enh_runtime = self._enhancement_runtime(runtime)
        page_before = workspace.get_page(home.page_id)
        params_obj = page_before.provenance["params"]
        snapshot_before = copy.deepcopy(params_obj)
        # 读侧（聚焦、渲染、卡片、描述与显示字段）不得就地改写页面参数活字典。
        enh_runtime.sync_view(home.view_id)
        canvas.refresh_view(home.view_id)
        enh_runtime._on_workspace_focus()
        enh_runtime.sync_cards()
        enh_runtime.card_state()
        enh_runtime.describe(workspace.get_page(home.page_id))
        enh_runtime.display_fields(workspace.get_page(home.page_id))
        page_after = workspace.get_page(home.page_id)
        self.assertEqual(page_after.provenance["params"], snapshot_before)
        self.assertEqual(page_before.provenance["params"], snapshot_before)
        self.assertIs(page_before.provenance["params"], params_obj)
        self.assertNotIn("local_enhancement", page_after.provenance["params"])

        # 初始状态创建必须经 workspace.update_page_params(..., recompute=False) 写回并发布事件。
        events = []
        calls = []
        disposable = runtime.events.subscribe(
            EVENT_WORKSPACE_PAGE_UPDATED,
            lambda payload: events.append(dict(payload)),
        )
        self.addCleanup(disposable.release)
        raw_workspace = enh_runtime._workspace

        class _SpyWorkspace:
            def __getattr__(self, name):
                return getattr(raw_workspace, name)

            def update_page_params(self, page_id, params, *, recompute=True):
                calls.append((str(page_id), copy.deepcopy(dict(params)), bool(recompute)))
                return raw_workspace.update_page_params(
                    page_id, params, recompute=recompute
                )

        enh_runtime._workspace = _SpyWorkspace()
        try:
            context = enh_runtime.context_for(page_after)
            self.assertIsNotNone(context)
            state = enh_runtime.state_for(page_after, context, create=True)
            self.assertIsInstance(state, dict)
            self.assertEqual(list(state.get("regions") or []), [])
        finally:
            enh_runtime._workspace = raw_workspace
        self.assertTrue(calls, "初始状态创建必须经 workspace.update_page_params 写回")
        self.assertEqual(calls[-1][0], home.page_id)
        self.assertFalse(calls[-1][2], "初始状态创建必须以 recompute=False 写回")
        self.assertIn("local_enhancement", calls[-1][1])
        self.assertTrue(events, "初始状态写回必须发布 workspace.page_updated 事件")
        self.assertEqual(events[-1].get("reason"), "params")
        self.assertFalse(bool(events[-1].get("recompute", True)))
        self.assertIn(
            "local_enhancement",
            workspace.get_page(home.page_id).provenance["params"],
        )

        # 非工作区页面：state_for 同样不得就地改写其 provenance 参数字典。
        synthetic_params = {"frame_index": 0}
        synthetic_page = PageRecord(
            page_id="nb2-synthetic-page",
            source_id=source_id,
            parent_page_id=None,
            page_kind="builtin:home",
            owner_plugin_id="builtin.display_controls",
            title="synthetic",
            provenance={"params": synthetic_params},
        )
        synthetic_before = copy.deepcopy(synthetic_params)
        synthetic_state = enh_runtime.state_for(synthetic_page, context, create=True)
        self.assertIsInstance(synthetic_state, dict)
        self.assertEqual(synthetic_page.provenance["params"], synthetic_before)
        self.assertIs(synthetic_page.provenance["params"], synthetic_params)
        self.assertNotIn("local_enhancement", synthetic_params)
        enh_runtime._fallback_states.pop("nb2-synthetic-page", None)

    # ------------------------------------------------------------------ B4
    def test_b4_crop_chain_and_local_enhancement_use_rendered_view_snapshot(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=0)
        manager = self._crop_manager(runtime)
        first = manager.execute_crop(
            home.view_id, "crop", selection=self._crop_selection_3d(fixture)
        )
        self.assertTrue(first.ok, first.message)
        child = workspace.get_page(first.page_id)
        child_view = first.view_id
        child_snapshot = self._rendered_snapshot(canvas, child_view)
        np.testing.assert_allclose(
            child_snapshot.array, fixture["data"][0:3, 0:2, 0:3, 0], rtol=1e-5, atol=1e-5
        )
        # 裁剪子页上的裁剪上下文来自画布当前快照：坐标/显示边界必须匹配裁剪后的 3x2x3 域。
        def _pair(values):
            return tuple(sorted((float(values[0]), float(values[1]))))

        x0, x1 = _pair(child_snapshot.axes[0].values)
        y0, y1 = _pair(child_snapshot.axes[1].values)
        e0, e1 = _pair(child_snapshot.axes[2].values)
        second_selection = CropSelection("3d", ("X", "Y", "E"), (x0, x1, y0, y1, e0, e1))
        second = manager.execute_crop(child_view, "crop", selection=second_selection)
        self.assertTrue(second.ok, second.message)
        grandchild = workspace.get_page(second.page_id)
        self.assertEqual(len(grandchild.provenance["params"]["crop_regions"]), 2)
        grand_snapshot = self._rendered_snapshot(canvas, second.view_id)
        np.testing.assert_allclose(
            grand_snapshot.array, fixture["data"][0:2, 0:2, 0:2, 0], rtol=1e-5, atol=1e-5
        )
        self.assertEqual(tuple(int(a.values.size) for a in grand_snapshot.axes), (2, 2, 2))

        # 裁剪 → 局部增强：增强区域基于裁剪后的显示上下文，渲染元数据必须生效且形状一致。
        workspace.activate_page(child.page_id)
        enh_runtime = self._enhancement_runtime(runtime)
        before = self._rendered_snapshot(canvas, child_view)
        before_meta = before.metadata.get("enhancement")
        region = enh_runtime.add_region()
        self.assertIsNotNone(region)
        self.assertEqual(tuple(region["axes"]), ("X", "Y", "E"))
        after = self._rendered_snapshot(canvas, child_view)
        fields = after.metadata.get("enhancement")
        self.assertIsInstance(fields, dict)
        self.assertTrue(fields.get("active"))
        self.assertEqual(fields["regions"][0]["status"], "ready")
        self.assertEqual(tuple(fields["color"].shape), tuple(after.array.shape))
        self.assertEqual(tuple(fields["alpha"].shape), tuple(after.array.shape))
        self.assertTrue(np.any(np.asarray(fields.get("owners", 0)) > 0))
        self.assertIsNotNone(fields["regions"][0].get("data_range"))
        del before_meta

    def test_b4_2d_crop_and_enhancement_on_axis_slice_and_path_pages(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=0)
        slice_receipt = self._make_axis_slice(runtime, workspace, workspace.get_page(home.page_id))
        slice_page = workspace.get_page(slice_receipt.page_id)
        slice_view = slice_receipt.view_id
        slice_snapshot = self._rendered_snapshot(canvas, slice_view)
        self.assertEqual(slice_snapshot.kind, DataKind.MAP_2D)

        # 轴积分页上的局部增强：上下文必须是当前 2D 派生结果，而非数据服务的原始 3D 体。
        enh_runtime = self._enhancement_runtime(runtime)
        region = enh_runtime.add_region()
        self.assertIsNotNone(region)
        self.assertEqual(region["view"], "2d")
        self.assertEqual(tuple(region["axes"]), ("X", "Y"))
        enhanced = self._rendered_snapshot(canvas, slice_view)
        fields = enhanced.metadata.get("enhancement")
        self.assertIsInstance(fields, dict)
        self.assertTrue(fields.get("active"))
        self.assertEqual(fields["regions"][0]["status"], "ready")

        # 轴积分页上的 2D 裁剪：子页必须追加 2D 裁剪区域并缩小渲染结果。
        manager = self._crop_manager(runtime)
        slice_x = sorted(float(v) for v in slice_snapshot.axes[0].values)
        slice_y = sorted(float(v) for v in slice_snapshot.axes[1].values)
        axis_crop_selection = CropSelection(
            "2d", ("X", "Y"), (slice_x[0], slice_x[1], slice_y[0], slice_y[1])
        )
        cropped = manager.execute_crop(slice_view, "crop", selection=axis_crop_selection)
        self.assertTrue(cropped.ok, cropped.message)
        self.assertEqual(cropped.selection["view"], "2d")
        self.assertEqual(tuple(cropped.selection["axes"]), ("X", "Y"))
        cropped_page = workspace.get_page(cropped.page_id)
        self.assertEqual(cropped_page.page_kind, "builtin:axis_integral")
        self.assertEqual(len(cropped_page.provenance["params"]["crop_regions"]), 1)
        cropped_snapshot = self._rendered_snapshot(canvas, cropped.view_id)
        self.assertLess(cropped_snapshot.array.shape[0], slice_snapshot.array.shape[0])
        self.assertLess(cropped_snapshot.array.shape[1], slice_snapshot.array.shape[1])

        # 路径切片页上的局部增强与 2D 裁剪。
        workspace.activate_page(slice_page.page_id)
        path_receipt = self._make_path(runtime, workspace, slice_page)
        path_page = workspace.get_page(path_receipt.page_id)
        path_view = path_receipt.view_id
        path_snapshot = self._rendered_snapshot(canvas, path_view)
        self.assertEqual(tuple(axis.role for axis in path_snapshot.axes), ("K", "E"))
        workspace.activate_page(path_page.page_id)
        path_region = enh_runtime.add_region()
        self.assertIsNotNone(path_region)
        self.assertEqual(path_region["view"], "2d")
        self.assertEqual(tuple(path_region["axes"]), ("K", "E"))
        path_enhanced = self._rendered_snapshot(canvas, path_view)
        path_fields = path_enhanced.metadata.get("enhancement")
        self.assertIsInstance(path_fields, dict)
        self.assertTrue(path_fields.get("active"))
        self.assertEqual(tuple(path_fields["color"].shape), tuple(path_enhanced.array.shape))
        path_k = sorted(float(v) for v in path_snapshot.axes[0].values)
        path_e = sorted(float(v) for v in path_snapshot.axes[1].values)
        path_selection = CropSelection(
            "2d", ("X", "E"), (path_k[0], path_k[1], path_e[0], path_e[1])
        )
        path_cropped = manager.execute_crop(path_view, "crop", selection=path_selection)
        self.assertTrue(path_cropped.ok, path_cropped.message)
        self.assertEqual(path_cropped.selection["view"], "2d")
        path_child = workspace.get_page(path_cropped.page_id)
        self.assertEqual(path_child.page_kind, "builtin:path_slice")
        self.assertEqual(len(path_child.provenance["params"]["crop_regions"]), 1)
        path_child_snapshot = self._rendered_snapshot(canvas, path_cropped.view_id)
        self.assertLess(path_child_snapshot.array.shape[0], path_snapshot.array.shape[0])
        self.assertLess(path_child_snapshot.array.shape[1], path_snapshot.array.shape[1])

    # ------------------------------------------------------------------ B5
    def test_b5_crop_chain_frozen_from_slice_to_path(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=0)
        manager = self._crop_manager(runtime)
        crop_bounds = (
            float(fixture["kx"][0]),
            float(fixture["kx"][2]),
            float(fixture["ky"][0]),
            float(fixture["ky"][1]),
            float(np.min(fixture["E"])),
            float(np.max(fixture["E"])),
        )
        cropped_home = manager.execute_crop(
            home.view_id,
            "crop",
            selection=self._crop_selection_3d(fixture, crop_bounds),
        )
        self.assertTrue(cropped_home.ok, cropped_home.message)
        cropped_page = workspace.get_page(cropped_home.page_id)
        slice_receipt = self._make_axis_slice(runtime, workspace, cropped_page)
        slice_page = workspace.get_page(slice_receipt.page_id)
        self.assertEqual(len(slice_page.provenance["params"]["source_3d"]["crop_regions"]), 1)
        params = slice_page.provenance["params"]
        write_draft(params, [PathNode(0.0, 1.0, "P1"), PathNode(3.0, 1.0, "P2")])
        runtime.active_instance("builtin.slicing").plugin.runtime._context_cache.clear()
        path_receipt = runtime.active_instance("builtin.slicing").plugin.runtime.generate_path_slice()
        self.assertIsNotNone(path_receipt)
        self.assertTrue(path_receipt.ok, path_receipt.message)
        path_page = workspace.get_page(path_receipt.page_id)
        path_source = path_page.provenance["params"]["path_source"]
        self.assertEqual(len(path_source.get("crop_regions") or []), 1)
        self.assertEqual(path_source["crop_regions"][0]["view"], "3d")
        self.assertAlmostEqual(float(path_source.get("rotation_deg", 0.0)), 0.0)
        path_snapshot = self._rendered_snapshot(canvas, path_receipt.view_id)
        self.assertEqual(int(path_snapshot.metadata.get("crop_regions_applied", 0)), 1)
        array = np.asarray(path_snapshot.array)
        # 裁剪域内（x<=2）沿 y=1 的列等于原始体对应能量列；裁剪外（x>2）必须为 NaN。
        volume = fixture["data"][..., 0]
        finite_columns = np.isfinite(array)
        self.assertTrue(np.any(finite_columns))
        self.assertTrue(np.any(~finite_columns), "裁剪外样本必须为 NaN，证明 3D 裁剪链已冻结进路径来源")
        # 第一个采样列位于 x=0、y=1，对应原始体素列。
        np.testing.assert_allclose(array[:, 0], volume[0, 1, :], atol=1e-5)

    # ------------------------------------------------------------------ B6
    def test_b6_crop_commands_tracked_deactivate_and_hot_reload(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        shell = runtime.services.lookup(CORE_SHELL)
        home = self._make_home(workspace, source_id)
        listed = shell.execute_command(COMMAND_LIST_SELECTIONS, view_id=home.view_id)
        self.assertTrue(listed.ok, listed.message)
        for command_id in (COMMAND_APPLY_CROP, COMMAND_APPLY_ERASE):
            receipt = shell.execute_command(command_id, view_id="missing-view")
            self.assertNotEqual(receipt.code, "unknown_command", command_id)
        # 热重载：旧实例的命令 Disposable 必须释放，新实例才能重新注册同名命令。
        reload_receipt = runtime.reload_plugin("builtin.crop_selection")
        self.assertTrue(reload_receipt.ok, reload_receipt.to_dict() if hasattr(reload_receipt, "to_dict") else reload_receipt)
        process_events(self.app, rounds=2)
        listed = shell.execute_command(COMMAND_LIST_SELECTIONS, view_id=home.view_id)
        self.assertTrue(listed.ok, listed.message)
        for command_id in (COMMAND_APPLY_CROP, COMMAND_APPLY_ERASE):
            receipt = shell.execute_command(command_id, view_id="missing-view")
            self.assertNotEqual(receipt.code, "unknown_command", command_id)
        self.assertTrue(runtime.deactivate_plugin("builtin.crop_selection"))
        process_events(self.app, rounds=2)
        for command_id in (COMMAND_APPLY_CROP, COMMAND_APPLY_ERASE, COMMAND_LIST_SELECTIONS):
            receipt = shell.execute_command(command_id, view_id=home.view_id)
            self.assertFalse(receipt.ok, command_id)
            self.assertEqual(receipt.code, "unknown_command", command_id)

    # ------------------------------------------------------------------ B7
    def test_b7_local_enhancement_and_slicing_required_contributions(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id)
        contributions = tuple(runtime.extensions.contributions(EXT_UI_SLOTS))
        card_items = [
            item for item in contributions if getattr(item, "item_id", "") == "anchor:card.display_target"
        ]
        self.assertEqual(len(card_items), 1)
        card = card_items[0]
        self.assertIsNone(card.anchor)
        self.assertEqual(card.slot_id, "sidebar.right.cards")
        self.assertIsNotNone(card.widget_factory)
        self.assertIsNone(getattr(card.widget_factory, "__self__", None))
        self.assertIsNone(getattr(card.widget_factory, "__closure__", None))
        self.assertEqual(card.when.view_kinds, ("2d", "3d"))
        slot_host = self.window.slot_host("sidebar.right.cards")
        self.assertIsNotNone(slot_host)
        self.assertTrue(slot_host.widgets_for_item("anchor:card.display_target"))
        menu_items = [
            item
            for item in contributions
            if getattr(item, "slot_id", "") == "canvas.context_menu"
            and getattr(getattr(item, "anchor", None), "relative_to", None) == "anchor:ctx.enhancement"
        ]
        self.assertGreaterEqual(len(menu_items), 1)
        enh_instance = runtime.active_instance("builtin.local_enhancement")
        for item in menu_items:
            self.assertIsNotNone(item.action_factory)
            self.assertIsNone(getattr(item.action_factory, "__self__", None))
            action = item.action_factory(enh_instance.context)
            self.assertIsNotNone(action)
            self.assertTrue(action.objectName())
        tools = tuple(runtime.extensions.contributions(EXT_AGENT_TOOLS))
        by_id = {tool.tool_id: tool for tool in tools}
        self.assertIn("builtin.local_enhancement:add_region", by_id)
        self.assertIn("builtin.slicing:slice_three_directions", by_id)
        self.assertIn("builtin.slicing:generate_path_slice", by_id)
        self.assertIn("builtin.slicing:toggle_path_selection", by_id)
        for tool_id in (
            "builtin.local_enhancement:add_region",
            "builtin.slicing:slice_three_directions",
            "builtin.slicing:generate_path_slice",
            "builtin.slicing:toggle_path_selection",
        ):
            tool = by_id[tool_id]
            self.assertTrue((tool.handler is None) != (tool.command_id is None), tool_id)
            self.assertTrue(tool.description_plain)
        add_tool = by_id["builtin.local_enhancement:add_region"]
        result = add_tool.handler({})
        self.assertTrue(result["ok"], result)
        page = workspace.get_page(home.page_id)
        self.assertEqual(len(page.provenance["params"]["local_enhancement"]["regions"]), 1)
        shell = runtime.services.lookup(CORE_SHELL)
        slice_result = shell.execute_command(COMMAND_SLICE_THREE)
        self.assertTrue(slice_result.ok, slice_result.message)
        toggle_result = shell.execute_command(COMMAND_TOGGLE_PATH)
        self.assertTrue(toggle_result.ok, toggle_result.message)

    # ------------------------------------------------------------------ 非阻断：不就地改写活字典
    def test_providers_do_not_mutate_live_params_dict_in_place(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=0)
        slice_receipt = self._make_axis_slice(runtime, workspace, workspace.get_page(home.page_id))
        instance = runtime.active_instance("builtin.slicing")
        provider = instance.plugin.axis_provider
        from types import SimpleNamespace

        from bandscope.contracts.services import PageRecord

        bare_params = {
            "source_page_id": home.page_id,
            "source_3d": {"source_page_id": home.page_id, "frame_index": 0},
            "axis_index": 2,
        }
        bare_page = PageRecord(
            page_id="bare-axis-page",
            source_id=source_id,
            parent_page_id=home.page_id,
            page_kind="builtin:axis_integral",
            owner_plugin_id="builtin.slicing",
            title="bare",
            provenance={"params": copy.deepcopy(bare_params)},
        )
        before = copy.deepcopy(bare_page.provenance["params"])
        provider.compute_render_model(bare_page, data, None)
        self.assertEqual(bare_page.provenance["params"], before)
        self.assertEqual(set(bare_page.provenance["params"]), set(before))

        # path_tool 写回草稿必须经工作区 update_page_params，而不是直接改活字典。
        slice_page = workspace.get_page(slice_receipt.page_id)
        runtime.active_instance("builtin.slicing").plugin.runtime.source_map_context(slice_page)
        tool = instance.plugin.tool
        tool.on_activate(slice_receipt.view_id)
        calls = []
        raw_workspace = workspace

        class _SpyWorkspace:
            def __getattr__(self, name):
                return getattr(raw_workspace, name)

            def update_page_params(self, page_id, params, *, recompute=True):
                calls.append((page_id, dict(params), bool(recompute)))
                return raw_workspace.update_page_params(page_id, params, recompute=recompute)

        instance.plugin.runtime._workspace = _SpyWorkspace()
        # 在 2D 轴切片页上落点（物理坐标 -> 逻辑索引），触发草稿写回。
        snapshot = self._rendered_snapshot(canvas, slice_receipt.view_id)
        x_axis = snapshot.axes[0]
        y_axis = snapshot.axes[1]
        physical = (float(x_axis.values[0]), float(y_axis.values[1]))
        event = PointerEvent2D(
            view_id=slice_receipt.view_id,
            page_id=slice_page.page_id,
            phase="press",
            button="left",
            modifiers=frozenset(),
            viewport_xy=(0.0, 0.0),
            data_xy=physical,
            in_axes=True,
            pixel_tolerance_data=(0.0, 0.0),
        )
        action = tool.on_pointer_event(event)
        self.assertIs(action, EventAction.CONSUME)
        draft_calls = [call for call in calls if "_path_draft" in call[1]]
        self.assertTrue(draft_calls, calls)
        latest = workspace.get_page(slice_page.page_id)
        self.assertEqual(len(latest.provenance["params"].get("_path_draft", [])), 1)


if __name__ == "__main__":
    unittest.main()
