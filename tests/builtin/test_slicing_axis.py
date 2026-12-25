# -*- coding: utf-8 -*-
"""builtin.slicing 轴切片与三向切片的 2.0 架构等价覆盖（离屏、合成数据）。"""
from __future__ import annotations

import io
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

from bandscope.contracts.data import DataKind
from bandscope.contracts.plugin import BandScopePlugin, PluginOrigin
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_CANVAS_TOOLS,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
)
from bandscope.kernel.lifecycle import KernelRuntime

from tests.integration._v2_slice_support import write_synthetic_4d


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def process_events(app: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


class _Volume3DProvider:
    page_kind = "test.slicing:volume3d"
    display_name = "测试三维页"
    requires_source = True
    can_duplicate = True
    surface_kind = "3d"
    export_formats = ()

    def create_initial_params(self, init_args, ctx):
        return dict(init_args.get("params") or {})

    def compute_render_model(self, page, data, cancel):
        return data.capture_view_data(page_id=page.page_id, scope="displayed_current")

    def create_view_controller(self, view_id, page, parent_widget, ctx):
        return None

    def serialize_page(self, page):
        return dict(page.provenance.get("params") or {})

    def deserialize_page(self, payload, schema_version):
        return dict(payload or {})

    def export_payload(self, page, format_id, data):
        raise RuntimeError("not used")


class _PagesPlugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.contribute(EXT_PAGE_TYPES, _Volume3DProvider())

    def deactivate(self):
        return None


class _CancelToken:
    cancelled = False

    def cancel(self):
        return None

    def raise_if_cancelled(self):
        return None


class SlicingAxisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-slicing-axis-")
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
        process_events(self.app, rounds=3)
        self._tmp.cleanup()

    def boot(self, *, window: bool = False):
        data_root = self.tmp_root / "data"
        settings_dir = data_root / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        derived = self.tmp_root / "derived"
        (settings_dir / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(derived)}), encoding="utf-8"
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertIn("builtin.slicing", receipt.activated)
        self.assertIn("builtin.local_enhancement", receipt.activated)
        slice_instance = runtime.active_instance("builtin.slicing")
        self.assertIsNotNone(slice_instance)
        self.plugin = slice_instance.plugin
        self.slice_ctx = slice_instance.context
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)
        shell = runtime.services.lookup(CORE_SHELL)
        pages_instance = runtime.activate_plugin_object(
            _PagesPlugin(),
            plugin_id="test.slicing_pages",
            version="2.0.0",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertTrue(pages_instance.active)
        if window:
            self.window = shell._ensure_window_raw()
            self.assertIsNotNone(self.window)
            self.window.resize(1024, 720)
            self.window.show()
            process_events(self.app)
            self.addCleanup(self._close_window)
        return workspace, data, canvas, shell

    def _close_window(self) -> None:
        if self.window is not None:
            try:
                self.window.hide()
                self.window.setParent(None)
                self.window.deleteLater()
            except Exception:
                pass
            self.window = None
            process_events(self.app)

    def load_source(self, data, *, shape=(4, 3, 5, 4), name="synthetic_4d.npz"):
        fixture = write_synthetic_4d(self.tmp_root / name, shape=shape)
        receipt = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(receipt.ok, receipt.message)
        return fixture, receipt.source_id

    def make_volume_page(self, workspace, source_id, params=None):
        receipt = workspace.create_page(
            "test.slicing:volume3d",
            source_id=source_id,
            params=dict(params or {"frame_index": 0}),
            title="三维来源",
            open_view=False,
            activate=False,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return workspace.get_page(receipt.page_id)

    # ------------------------------------------------------------------ 注册面
    def test_registration_page_types_tool_slots_and_module_level_factories(self):
        _workspace, _data, _canvas, _shell = self.boot()
        kinds = {getattr(item, "page_kind", None) for item in self.slice_ctx.contributions(EXT_PAGE_TYPES)}
        self.assertTrue(
            {"builtin:axis_integral", "builtin:axis_integral_crop", "builtin:path_slice"}.issubset(kinds),
            kinds,
        )
        tools = {getattr(item, "tool_id", None) for item in self.slice_ctx.contributions(EXT_CANVAS_TOOLS)}
        self.assertIn("builtin.slicing:path_slice_tool", tools)
        slots = {
            getattr(item, "item_id", ""): item
            for item in self.slice_ctx.contributions(EXT_UI_SLOTS)
            if str(getattr(item, "item_id", "")).startswith("builtin.slicing:")
        }
        expected = {
            "builtin.slicing:slice_xy": ("canvas.floating_toolbar", "anchor:tool.slice_xy"),
            "builtin.slicing:slice_xz": ("canvas.floating_toolbar", "anchor:tool.slice_xz"),
            "builtin.slicing:slice_yz": ("canvas.floating_toolbar", "anchor:tool.slice_yz"),
            "builtin.slicing:path_slice": ("canvas.floating_toolbar", "anchor:tool.path_slice"),
            "builtin.slicing:path_strip": ("canvas.bottom_bar", "anchor:bottom.path_strip"),
        }
        for item_id, (slot_id, anchor_id) in expected.items():
            item = slots.get(item_id)
            self.assertIsNotNone(item, item_id)
            self.assertEqual(item.slot_id, slot_id, item_id)
            self.assertIsNotNone(item.anchor, item_id)
            self.assertEqual(item.anchor.relative_to, anchor_id, item_id)
        for item in slots.values():
            for attr in ("widget_factory", "action_factory"):
                fn = getattr(item, attr, None)
                if callable(fn):
                    self.assertIsNone(getattr(fn, "__self__", None), (item.item_id, attr))
                    self.assertIsNone(getattr(fn, "__closure__", None), (item.item_id, attr))

    # ------------------------------------------------------------------ 四分位与数值求和
    def test_axis_slice_quartiles_and_inclusive_sum(self):
        workspace, data, canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        source = self.make_volume_page(workspace, source_id, {"frame_index": 1})
        receipts = self.plugin.runtime.create_axis_slice((2,), source_page=source)
        self.assertEqual(len(receipts), 1)
        receipt = receipts[0]
        self.assertTrue(receipt.ok, receipt.message)
        self.assertTrue(receipt.page_registered)
        page = workspace.get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "builtin:axis_integral")
        self.assertEqual(page.owner_plugin_id, "builtin.slicing")
        params = page.provenance["params"]
        # E 轴 coords [1.6, 0.8, 0, -0.8, -1.6]：物理四分位 -0.8 / 0.8 -> 下标 1 / 3。
        self.assertEqual(params["axis_index"], 2)
        self.assertEqual((params["low"], params["up"]), (1, 3))
        self.assertEqual(params["mid"], 2)
        self.assertFalse(params["locked"])
        self.assertEqual(params["plane"], "xy")
        snapshot = self.plugin.axis_provider.compute_render_model(page, data, _CancelToken())
        self.assertEqual(snapshot.kind, DataKind.MAP_2D)
        self.assertEqual(tuple(axis.role for axis in snapshot.axes), ("X", "Y"))
        self.assertEqual(snapshot.array.shape, (fixture["data"].shape[1], fixture["data"].shape[0]))
        frame = fixture["data"][..., 1]
        # 包含上下限（E 轴 1..3 三层）。
        expected = np.sum(frame[:, :, 1:4], axis=2, dtype=np.float32).T
        np.testing.assert_allclose(snapshot.array, expected, atol=1e-5)
        self.assertEqual(snapshot.metadata["aggregation"], "single_frame")
        self.assertEqual(snapshot.metadata["frame_index"], 1)
        # 结果页不改科学来源：来源页参数保持原样。
        self.assertEqual(workspace.get_page(source.page_id).provenance["params"]["frame_index"], 1)

    def test_single_available_position_locks_single_layer(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data, shape=(4, 3, 1, 2), name="single_e.npz")
        source = self.make_volume_page(workspace, source_id, {"frame_index": 0})
        receipts = self.plugin.runtime.create_axis_slice((2,), source_page=source)
        receipt = receipts[0]
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        params = page.provenance["params"]
        self.assertTrue(params["locked"])
        self.assertEqual((params["low"], params["up"]), (0, 0))
        snapshot = self.plugin.axis_provider.compute_render_model(page, data, _CancelToken())
        expected = fixture["data"][..., 0][:, :, 0].T
        np.testing.assert_allclose(snapshot.array, expected)

    def test_time_range_source_is_inherited_and_summed_before_axis_integral(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data, name="time_range.npz")
        source = self.make_volume_page(workspace, source_id, {"time_range": [0, 2]})
        receipts = self.plugin.runtime.create_axis_slice((2,), source_page=source)
        receipt = receipts[0]
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        snapshot = self.plugin.axis_provider.compute_render_model(page, data, _CancelToken())
        self.assertEqual(snapshot.metadata["aggregation"], "time_interval_sum")
        self.assertEqual(snapshot.metadata["time_range"], [0, 2])
        summed = np.sum(fixture["data"][..., 0:3], axis=3, dtype=np.float32)
        low = page.provenance["params"]["low"]
        up = page.provenance["params"]["up"]
        expected = np.sum(summed[:, :, low:up + 1], axis=2, dtype=np.float32).T
        np.testing.assert_allclose(snapshot.array, expected, atol=1e-4)

    # ------------------------------------------------------------------ 三向 / 裁剪 / 旋转 / 复制 / 导出
    def test_three_direction_command_and_crop_variant(self):
        workspace, data, _canvas, shell = self.boot()
        fixture, source_id = self.load_source(data, name="three_way.npz")
        source = self.make_volume_page(workspace, source_id, {"frame_index": 0})
        result = shell.execute_command("builtin.slicing:slice_three_directions", source_page_id=source.page_id)
        self.assertTrue(result.ok, result)
        receipts = list(result.result or ())
        self.assertEqual(len(receipts), 3)
        self.assertTrue(all(item.ok for item in receipts))
        planes = [workspace.get_page(item.page_id).provenance["params"]["plane"] for item in receipts]
        self.assertEqual(planes, ["xy", "xz", "yz"])
        volume = fixture["data"][..., 0]
        for receipt, axis_index in zip(receipts, (2, 1, 0)):
            page = workspace.get_page(receipt.page_id)
            params = page.provenance["params"]
            snapshot = self.plugin.axis_provider.compute_render_model(page, data, _CancelToken())
            low, up = params["low"], params["up"]
            slicer = [slice(None)] * 3
            slicer[axis_index] = slice(low, up + 1)
            expected = np.sum(volume[tuple(slicer)], axis=axis_index, dtype=np.float32).T
            np.testing.assert_allclose(snapshot.array, expected, atol=1e-5)
        crop_receipt = workspace.create_page(
            "builtin:axis_integral_crop",
            source_id=source_id,
            parent_page_id=source.page_id,
            params={
                "axis_index": 2,
                "source_page_id": source.page_id,
                "source_3d": dict(source.provenance["params"], source_page_id=source.page_id),
                "low": 1,
                "up": 3,
                "crop_bounds": [1, 2, 0, 1, 0, 2],
                "crop_rect": {"x_low": 0, "x_up": 0, "y_low": 1, "y_up": 1},
            },
            title="XY 裁剪切片",
        )
        self.assertTrue(crop_receipt.ok, crop_receipt.message)
        crop_page = workspace.get_page(crop_receipt.page_id)
        self.assertEqual(crop_page.page_kind, "builtin:axis_integral_crop")
        snapshot = self.plugin.axis_crop_provider.compute_render_model(crop_page, data, _CancelToken())
        # crop_bounds 先裁体积；low/up=1..3 再与裁剪后的 E 轴（0..2）相交为 1..2。
        expected_value = float(np.sum(volume[1:3, 0:2, 1:3], axis=2, dtype=np.float32)[0, 1])
        self.assertEqual(tuple(snapshot.array.shape), (1, 1))
        self.assertAlmostEqual(float(snapshot.array[0, 0]), expected_value, places=4)

    def test_duplicate_independent_params_and_npz_export(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data, name="duplicate.npz")
        source = self.make_volume_page(workspace, source_id, {"frame_index": 0})
        receipt = self.plugin.runtime.create_axis_slice((2,), source_page=source)[0]
        self.assertTrue(receipt.ok, receipt.message)
        duplicate = workspace.duplicate_page(receipt.page_id, open_view=False, activate=False)
        self.assertTrue(duplicate.ok, duplicate.message)
        original = workspace.get_page(receipt.page_id)
        clone = workspace.get_page(duplicate.page_id)
        self.assertNotEqual(original.page_id, clone.page_id)
        self.assertEqual(clone.provenance["params"]["low"], original.provenance["params"]["low"])
        clone.provenance["params"]["low"] = 0
        clone.provenance["params"]["up"] = 0
        self.assertEqual(original.provenance["params"]["low"], 1)
        # 导出载荷（npz）经公开 PageTypeProvider 契约产出。
        payload = self.plugin.axis_provider.export_payload(original, "npz", data)
        self.assertEqual(payload.format_id, "npz")
        self.assertTrue(payload.suggested_filename.endswith(".npz"))
        with np.load(io.BytesIO(payload.data)) as archive:
            self.assertIn("intensity", archive)
            self.assertEqual(archive["intensity"].shape, (3, 4))
            frame = fixture["data"][..., 0]
            expected = np.sum(frame[:, :, 1:4], axis=2, dtype=np.float32).T
            np.testing.assert_allclose(archive["intensity"], expected, atol=1e-5)

    def test_workspace_page_updated_recomputes_live_rotation_without_moving_interval(self):
        workspace, data, canvas, _shell = self.boot(window=True)
        fixture, source_id = self.load_source(data, name="rotation_live.npz")
        source = self.make_volume_page(workspace, source_id, {"frame_index": 0})
        receipts = self.plugin.runtime.create_axis_slice((2,), source_page=source)
        receipt = receipts[0]
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        provider = self.plugin.axis_provider
        initial_calls = len(provider.compute_calls)
        self.assertGreaterEqual(initial_calls, 1, "创建并打开视图应触发首次渲染模型计算")
        params = page.provenance["params"]
        interval_before = dict(params["axis_interval"])
        low_up_before = (params["low"], params["up"])
        # 旋钮实时角度：页面参数经公开工作区 update_page_params 写回并触发重算。
        updated = workspace.update_page_params(page.page_id, {"rotation_deg": 30.0})
        self.assertTrue(updated.ok, updated.message)
        process_events(self.app, rounds=2)
        self.assertGreater(len(provider.compute_calls), initial_calls)
        latest = workspace.get_page(page.page_id)
        params_after = latest.provenance["params"]
        self.assertEqual((params_after["low"], params_after["up"]), low_up_before)
        self.assertEqual(dict(params_after["axis_interval"]), interval_before)
        snapshot = provider.compute_render_model(latest, data, _CancelToken())
        self.assertAlmostEqual(snapshot.rotation_deg, 30.0)
        from scipy.ndimage import rotate as ndimage_rotate

        frame = fixture["data"][..., 0]
        rotated = ndimage_rotate(
            np.asarray(frame, dtype=np.float32),
            30.0,
            axes=(0, 1),
            reshape=False,
            order=1,
            mode="constant",
            cval=0.0,
            prefilter=True,
        )
        expected = np.sum(rotated[:, :, 1:4], axis=2, dtype=np.float32).T
        np.testing.assert_allclose(snapshot.array, expected, rtol=1e-5, atol=1e-5)
        self.assertFalse(
            np.allclose(snapshot.array, np.sum(frame[:, :, 1:4], axis=2, dtype=np.float32).T, atol=1e-4),
            "旋转后数组必须反映来源体按当前角度重建，而不是未旋转求和",
        )
        self.assertEqual(tuple(snapshot.axes[0].values), tuple(fixture["kx"]))
        self.assertEqual(tuple(snapshot.axes[1].values), tuple(fixture["ky"]))

    def test_rotation_samples_volume_once_for_all_planes(self):
        from scipy.ndimage import rotate
        from bandscope.builtin.canvas.surfaces import BuiltinSurface2D

        workspace, data, _, _ = self.boot(window=True)
        fixture, source_id = self.load_source(data, shape=(9, 7, 11, 2))
        source = self.make_volume_page(workspace, source_id, {"frame_index": 0})
        surface = BuiltinSurface2D()
        self.addCleanup(surface.dispose)
        rotated = rotate(fixture["data"][..., 0], 32, reshape=False, order=1)
        for axis in range(3):
            with self.subTest(axis=axis):
                receipt, = self.plugin.runtime.create_axis_slice((axis,), source_page=source)
                workspace.update_page_params(receipt.page_id, {"rotation_deg": 32.0})
                page = workspace.get_page(receipt.page_id)
                snap = self.plugin.axis_provider.compute_render_model(page, data, _CancelToken())
                low, up = snap.metadata["low"], snap.metadata["up"]
                expected = rotated.take(range(low, up + 1), axis=axis).sum(axis=axis).T
                np.testing.assert_allclose(snap.array, expected, rtol=1e-5, atol=1e-5)
                self.assertTrue(snap.metadata["rotation_applied"])
                surface.render_map_snapshot(snap)
                self.assertEqual(surface._rotation_deg, 0.0)
                artist = surface.ax.images[0]
                workspace.update_page_params(receipt.page_id, {"rotation_deg": 11.0})
                updated = workspace.get_page(receipt.page_id)
                preview = self.plugin.axis_provider.compute_render_model(updated, data, _CancelToken())
                surface.render_map_snapshot(preview, rotation_preview=True)
                self.assertIs(surface.ax.images[0], artist)
                self.assertFalse(np.array_equal(snap.array, preview.array))
                np.testing.assert_array_equal(surface._map_record["array"], preview.array)

    def test_axis_provider_consumes_crop_chain_display_state_and_enhancement(self):
        from bandscope.core.crop_model import CropSelection
        from bandscope.core.display_style import new_display_style

        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data, name="axis_wiring.npz")
        source = self.make_volume_page(workspace, source_id, {"frame_index": 0})
        receipts = self.plugin.runtime.create_axis_slice((2,), source_page=source)
        receipt = receipts[0]
        self.assertTrue(receipt.ok, receipt.message)
        style = new_display_style(
            levels=(5.0, 45.0, 95.0), opacity_points=[[0.0, 0.0], [1.0, 1.0]]
        )
        style["opacity"]["interpolation"] = "linear"
        region = CropSelection(
            "2d",
            ("X", "Y"),
            (
                float(fixture["kx"][0]),
                float(fixture["kx"][2]),
                float(fixture["ky"][0]),
                float(fixture["ky"][1]),
            ),
        )
        enhancement_region = {
            "region_id": "r2d",
            "name": "R1",
            "label": "R1",
            "view": "2d",
            "axes": ("X", "Y"),
            "bounds": (0.0, 2.0, 0.0, 1.0),
            "enabled": True,
            "style": style,
            "projection_visible": True,
        }
        updated = workspace.update_page_params(
            receipt.page_id,
            {
                "crop_regions": [region.to_dict()],
                "display_style": style,
                "colormap": "plasma",
                "local_enhancement": {
                    "background": style,
                    "regions": [enhancement_region],
                    "revision": 1,
                    "common": False,
                },
            },
        )
        self.assertTrue(updated.ok, updated.message)
        page = workspace.get_page(receipt.page_id)
        snapshot = self.plugin.axis_provider.compute_render_model(
            page, data, _CancelToken()
        )
        base = np.sum(fixture["data"][:, :, 1:4, 0], axis=2, dtype=np.float32).T
        expected = base[0:2, 0:3]
        self.assertEqual(snapshot.array.shape, expected.shape)
        np.testing.assert_allclose(snapshot.array, expected, atol=1e-5)
        self.assertEqual(tuple(snapshot.axes[0].values), tuple(fixture["kx"][:3]))
        self.assertEqual(tuple(snapshot.axes[1].values), tuple(fixture["ky"][:2]))
        self.assertEqual(snapshot.metadata["colormap"], "plasma")
        self.assertEqual(snapshot.metadata["display_style"]["levels"], (5.0, 45.0, 95.0))
        fields = snapshot.metadata["enhancement"]
        self.assertTrue(fields["active"])
        self.assertEqual(tuple(fields["color"].shape), tuple(snapshot.array.shape))
        self.assertEqual(tuple(fields["alpha"].shape), tuple(snapshot.array.shape))

    def test_axis_provider_applies_locked_background_range(self):
        from bandscope.core.crop_model import CropSelection
        from bandscope.core.display_style import new_display_style

        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data, name="axis_bg_lock.npz")
        source = self.make_volume_page(workspace, source_id, {"frame_index": 0})
        receipt = self.plugin.runtime.create_axis_slice((2,), source_page=source)[0]
        self.assertTrue(receipt.ok, receipt.message)
        style = new_display_style(
            levels=(5.0, 45.0, 95.0), opacity_points=[[0.0, 0.0], [1.0, 1.0]]
        )
        style["opacity"]["interpolation"] = "linear"
        region = CropSelection(
            "2d",
            ("X", "Y"),
            (
                float(fixture["kx"][0]),
                float(fixture["kx"][2]),
                float(fixture["ky"][0]),
                float(fixture["ky"][1]),
            ),
        )
        enhancement_region = {
            "region_id": "r2d",
            "name": "R1",
            "label": "R1",
            "view": "2d",
            "axes": ("X", "Y"),
            "bounds": (0.0, 2.0, 0.0, 1.0),
            "enabled": True,
            "style": style,
            "projection_visible": True,
        }
        locked = (5.0, 40.0)
        updated = workspace.update_page_params(
            receipt.page_id,
            {
                "crop_regions": [region.to_dict()],
                "display_style": style,
                "colormap": "magma",
                "local_enhancement": {
                    "background": style,
                    "regions": [enhancement_region],
                    "revision": 1,
                    "common": False,
                    "background_locked_range": list(locked),
                },
            },
        )
        self.assertTrue(updated.ok, updated.message)
        page = workspace.get_page(receipt.page_id)
        snapshot = self.plugin.axis_provider.compute_render_model(
            page, data, _CancelToken()
        )
        fields = snapshot.metadata["enhancement"]
        self.assertIsNotNone(fields)
        self.assertEqual(tuple(fields["background_range"]), locked)
        self.assertAlmostEqual(
            float(fields["background_level_info"]["data_min"]), locked[0]
        )
        self.assertAlmostEqual(
            float(fields["background_level_info"]["data_max"]), locked[1]
        )
        # 反例：移除锁定范围后，背景统计回到实际数据范围（不再是锁定值）
        state = dict(page.provenance["params"]["local_enhancement"])
        state.pop("background_locked_range", None)
        state["revision"] = 2
        unlocked_update = workspace.update_page_params(
            receipt.page_id, {"local_enhancement": state}
        )
        self.assertTrue(unlocked_update.ok, unlocked_update.message)
        unlocked = self.plugin.axis_provider.compute_render_model(
            workspace.get_page(receipt.page_id), data, _CancelToken()
        )
        unlocked_fields = unlocked.metadata["enhancement"]
        self.assertIsNotNone(unlocked_fields)
        self.assertNotEqual(
            tuple(unlocked_fields["background_range"]), locked
        )

    # ------------------------------------------------------------------ 底栏区间绑定（axis / time）
    def test_axis_and_crop_providers_bind_axis_interval_and_write_params(self):
        from bandscope.core.interval_binding import INTERVAL_KIND_AXIS, IntervalBinding

        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data, name="axis_binding.npz")
        source = self.make_volume_page(workspace, source_id, {"frame_index": 0})
        receipt = self.plugin.runtime.create_axis_slice((2,), source_page=source)[0]
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        crop_receipt = workspace.create_page(
            "builtin:axis_integral_crop",
            source_id=source_id,
            parent_page_id=source.page_id,
            params=dict(page.provenance["params"]),
            title="裁剪轴积分",
        )
        self.assertTrue(crop_receipt.ok, crop_receipt.message)
        crop_page = workspace.get_page(crop_receipt.page_id)
        axes = data.list_axes(source_id)
        expected_low = float(page.provenance["params"]["axis_interval"]["low"])
        expected_up = float(page.provenance["params"]["axis_interval"]["up"])
        expected_pages = (
            (self.plugin.axis_provider, page),
            (self.plugin.axis_crop_provider, crop_page),
        )
        for provider, target_page in expected_pages:
            binding = provider.interval_binding(target_page, axes, kind=INTERVAL_KIND_AXIS)
            self.assertIsInstance(binding, IntervalBinding)
            self.assertEqual(binding.kind, INTERVAL_KIND_AXIS)
            self.assertTrue(binding.editable)
            self.assertEqual(binding.space.key, "E")
            np.testing.assert_allclose(binding.space.coords, fixture["E"])
            self.assertAlmostEqual(binding.interval.low, expected_low)
            self.assertAlmostEqual(binding.interval.up, expected_up)
            new_interval = binding.space.as_interval(
                low=float(fixture["E"][0]), up=float(fixture["E"][2]), locked=False
            )
            updates = binding.write(new_interval)
            self.assertEqual(updates["low"], 0)
            self.assertEqual(updates["up"], 2)
            self.assertEqual(updates["mid"], 1)
            self.assertFalse(updates["locked"])
            self.assertEqual(updates["axis_key"], "E")
            self.assertEqual(updates["axis_interval"]["low"], float(fixture["E"][2]))
            self.assertEqual(updates["axis_interval"]["up"], float(fixture["E"][0]))
            written = workspace.update_page_params(
                target_page.page_id, updates, recompute=False
            )
            self.assertTrue(written.ok, written.message)
            latest = workspace.get_page(target_page.page_id)
            self.assertEqual(latest.provenance["params"]["low"], 0)
            self.assertEqual(latest.provenance["params"]["up"], 2)
            snapshot = provider.compute_render_model(latest, data, _CancelToken())
            expected = np.sum(
                fixture["data"][:, :, 0:3, 0], axis=2, dtype=np.float32
            ).T
            np.testing.assert_allclose(snapshot.array, expected, atol=1e-5)
            self.assertIsNone(provider.interval_binding(target_page, axes, kind="other"))
            missing_e = tuple(
                axis for axis in axes if str(getattr(axis, "role", "")).upper() != "E"
            )
            self.assertIsNone(
                provider.interval_binding(target_page, missing_e, kind=INTERVAL_KIND_AXIS)
            )

    def test_axis_providers_bind_time_interval_from_source_settings(self):
        from bandscope.builtin.slicing.common import capture_source_volume, source_settings
        from bandscope.core.interval_binding import INTERVAL_KIND_TIME, IntervalBinding

        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data, name="axis_time_binding.npz")
        source = self.make_volume_page(workspace, source_id, {"frame_index": 1})
        receipt = self.plugin.runtime.create_axis_slice((2,), source_page=source)[0]
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        axes = data.list_axes(source_id)
        self.assertIn("T", {str(getattr(axis, "role", "")).upper() for axis in axes})
        binding = self.plugin.axis_provider.interval_binding(page, axes, kind=INTERVAL_KIND_TIME)
        self.assertIsInstance(binding, IntervalBinding)
        self.assertEqual(binding.kind, INTERVAL_KIND_TIME)
        self.assertEqual(binding.space.key, "delay")
        np.testing.assert_allclose(binding.space.coords, fixture["scan"])
        self.assertAlmostEqual(binding.interval.low, float(fixture["scan"][1]))
        self.assertAlmostEqual(binding.interval.up, float(fixture["scan"][1]))
        self.assertTrue(binding.interval.locked)
        new_interval = binding.space.as_interval(
            low=float(fixture["scan"][1]), up=float(fixture["scan"][2]), locked=False
        )
        updates = binding.write(new_interval)
        self.assertIsNone(updates["frame_index"])
        self.assertEqual(updates["time_range"], [1, 2])
        self.assertEqual(updates["time_interval"]["low"], float(fixture["scan"][1]))
        written = workspace.update_page_params(page.page_id, updates, recompute=False)
        self.assertTrue(written.ok, written.message)
        latest = workspace.get_page(page.page_id)
        info = capture_source_volume(
            data,
            latest,
            source_settings(latest.provenance["params"]),
            source_page_id=latest.provenance["params"].get("source_page_id"),
        )
        expected = np.sum(fixture["data"][..., 1:3], axis=3, dtype=np.float32)
        np.testing.assert_allclose(np.asarray(info["volume"]), expected, atol=1e-5)
        self.assertEqual(info["aggregation"], "time_interval_sum")
        self.assertEqual(tuple(info["time_range"]), (1, 2))
        single = binding.space.as_interval(
            low=float(fixture["scan"][2]), up=float(fixture["scan"][2]), locked=True
        )
        single_updates = binding.write(single)
        self.assertEqual(single_updates["frame_index"], 2)
        self.assertIsNone(single_updates["time_range"])
        no_t = tuple(
            axis for axis in axes if str(getattr(axis, "role", "")).upper() != "T"
        )
        self.assertIsNone(
            self.plugin.axis_provider.interval_binding(latest, no_t, kind=INTERVAL_KIND_TIME)
        )
        crop_receipt = workspace.create_page(
            "builtin:axis_integral_crop",
            source_id=source_id,
            parent_page_id=source.page_id,
            params=dict(latest.provenance["params"]),
            title="裁剪时间绑定",
        )
        self.assertTrue(crop_receipt.ok, crop_receipt.message)
        crop_binding = self.plugin.axis_crop_provider.interval_binding(
            workspace.get_page(crop_receipt.page_id), axes, kind=INTERVAL_KIND_TIME
        )
        self.assertIsNotNone(crop_binding)
        self.assertEqual(crop_binding.kind, INTERVAL_KIND_TIME)

    # ------------------------------------------------------------------ 切片定位器场景协议
    def test_axis_and_crop_providers_expose_slice_locator_scene(self):
        from bandscope.core.slice_locator_scene import SliceLocatorScene

        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data, name="axis_locator.npz")
        source = self.make_volume_page(workspace, source_id, {"frame_index": 0})
        receipt = self.plugin.runtime.create_axis_slice((1,), source_page=source)[0]
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        crop_receipt = workspace.create_page(
            "builtin:axis_integral_crop",
            source_id=source_id,
            parent_page_id=source.page_id,
            params=dict(page.provenance["params"]),
            title="裁剪定位器",
        )
        self.assertTrue(crop_receipt.ok, crop_receipt.message)
        crop_page = workspace.get_page(crop_receipt.page_id)
        axes = data.list_axes(source_id)
        expected_shape = (int(fixture["kx"].size), int(fixture["ky"].size), int(fixture["E"].size))
        for provider, target_page in (
            (self.plugin.axis_provider, page),
            (self.plugin.axis_crop_provider, crop_page),
        ):
            scene = provider.slice_locator_scene(target_page, data)
            self.assertIsInstance(scene, SliceLocatorScene)
            self.assertEqual(scene.page_id, target_page.page_id)
            self.assertEqual(scene.axis, 1)
            self.assertEqual(scene.space.key, "Y")
            self.assertEqual(tuple(np.asarray(scene.volume).shape), expected_shape)
            np.testing.assert_allclose(scene.volume, fixture["data"][..., 0], atol=1e-5)
            self.assertEqual(len(scene.display), 3)
            self.assertEqual(len(scene.display[0]), 3)
            self.assertEqual(scene.display[1], "magma")
            self.assertFalse(scene.include_zero)
            self.assertFalse(scene.flip_desired)
            self.assertTrue(scene.exact)
            hash(scene.data_key)
            binding = provider.interval_binding(target_page, axes, kind="axis")
            self.assertAlmostEqual(scene.interval.low, binding.interval.low)
            self.assertAlmostEqual(scene.interval.up, binding.interval.up)
        self.assertIsNone(self.plugin.axis_provider.slice_locator_scene(page, None))

    def test_cropped_parent_locator_matches_parent_geometry(self):
        """裁剪结果页生成的切片页：缩略图沿用父页的世界几何，不再拉伸填满盒框。"""
        from bandscope.builtin.crop_selection.model import build_child_params
        from bandscope.builtin.display_controls.render_support import resolve_render_spacing
        from bandscope.core.crop_model import CropSelection
        from bandscope.core.data_scope import ScopedSpatialArray
        from bandscope.core.slice_locator_scene import SliceLocatorScene
        from bandscope.rendering.drawing_geometry import drawing_lengths
        from bandscope.rendering.slice_locator import prepare_locator_volume

        workspace, data, _canvas, _shell = self.boot()
        _fixture, source_id = self.load_source(data, shape=(6, 5, 8, 3), name="locator_crop.npz")
        axes = {
            str(axis.role): np.asarray(axis.values, dtype=float)
            for axis in data.list_axes(source_id)
        }
        full_receipt = workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 0},
            title="完整 3D", open_view=False, activate=False,
        )
        self.assertTrue(full_receipt.ok, full_receipt.message)
        full_page = workspace.get_page(full_receipt.page_id)
        region = CropSelection(
            "3d", ("X", "Y", "E"),
            (
                *sorted((float(axes["X"][1]), float(axes["X"][3]))),
                *sorted((float(axes["Y"][1]), float(axes["Y"][2]))),
                *sorted((float(axes["E"][2]), float(axes["E"][5]))),
            ),
            False, "crop",
        )
        crop_receipt = workspace.create_page(
            "builtin:home", source_id=source_id, parent_page_id=full_page.page_id,
            params=build_child_params(full_page.provenance.get("params") or {}, region),
            title="裁剪 - 完整 3D", open_view=False, activate=False,
        )
        self.assertTrue(crop_receipt.ok, crop_receipt.message)
        crop_page = workspace.get_page(crop_receipt.page_id)

        home_instance = self.runtime.active_instance("builtin.display_controls")
        home_provider = next(
            item for item in home_instance.context.contributions(EXT_PAGE_TYPES)
            if str(getattr(item, "page_kind", "")) == "builtin:home"
        )
        parent_snapshot = home_provider.compute_render_model(crop_page, data, None)
        parent_meta = dict(parent_snapshot.metadata or {})
        parent_shape = tuple(int(size) for size in np.asarray(parent_snapshot.array).shape)
        parent_bounds = tuple(int(value) for value in parent_meta["crop_bounds"])
        parent_spacing = resolve_render_spacing(data, source_id, parent_meta, parent_shape)

        receipt = self.plugin.runtime.create_axis_slice((1,), source_page=crop_page)[0]
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        scene = self.plugin.axis_provider.slice_locator_scene(page, data)
        self.assertIsInstance(scene, SliceLocatorScene)
        self.assertIsInstance(scene.volume, ScopedSpatialArray)

        lengths = drawing_lengths(data, source_id)
        _small, frame = prepare_locator_volume(scene.volume, lengths=lengths)
        self.assertTrue(frame.is_cropped)
        self.assertEqual(
            frame.origin_index, (parent_bounds[0], parent_bounds[2], parent_bounds[4])
        )
        self.assertEqual(
            frame.full_shape, tuple(int(value) for value in parent_meta["source_shape"][:3])
        )
        np.testing.assert_allclose(frame.spacing, parent_spacing)
        locator_box = np.array([
            (frame.extent_index[axis] - frame.origin_index[axis]) * frame.spacing[axis]
            for axis in range(3)
        ])
        parent_box = np.array([
            (parent_bounds[2 * axis + 1] - parent_bounds[2 * axis]) * parent_spacing[axis]
            for axis in range(3)
        ])
        np.testing.assert_allclose(locator_box, parent_box)
        # 不再是「拉伸填满整盒」：裁剪体的世界盒严格小于完整域的世界长度。
        self.assertTrue(np.all(locator_box < np.asarray(lengths, dtype=float) - 1e-9))

        # 轴空间换成完整域坐标：标记下标是全局下标，与裁剪坐标下的同一批采样点对应。
        self.assertEqual(int(scene.space.coords.size), int(axes["Y"].size))
        cropped_y = np.asarray(
            next(axis for axis in parent_snapshot.axes if str(axis.role) == "Y").values,
            dtype=float,
        )
        local_low, local_up = scene.interval.to_indices(cropped_y)
        low, up = scene.interval.to_indices(scene.space.coords)
        self.assertEqual(
            (low, up),
            (local_low + frame.origin_index[1], local_up + frame.origin_index[1]),
        )

    def test_single_layer_crop_parent_locator_matches_parent_geometry(self):
        """单层裁剪（塌缩一根轴）的父页：缩略图同样沿用父页几何，不拉出厚度。"""
        from bandscope.builtin.crop_selection.model import build_child_params
        from bandscope.builtin.display_controls.render_support import resolve_render_spacing
        from bandscope.core.crop_model import CropSelection
        from bandscope.core.data_scope import ScopedSpatialArray
        from bandscope.rendering.drawing_geometry import drawing_lengths
        from bandscope.rendering.slice_locator import prepare_locator_volume

        workspace, data, _canvas, _shell = self.boot()
        _fixture, source_id = self.load_source(
            data, shape=(6, 5, 8, 3), name="locator_single_layer.npz"
        )
        axes = {
            str(axis.role): np.asarray(axis.values, dtype=float)
            for axis in data.list_axes(source_id)
        }
        full_receipt = workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 0},
            title="完整 3D", open_view=False, activate=False,
        )
        self.assertTrue(full_receipt.ok, full_receipt.message)
        full_page = workspace.get_page(full_receipt.page_id)
        region = CropSelection(
            "3d", ("X", "Y", "E"),
            (
                *sorted((float(axes["X"][1]), float(axes["X"][3]))),
                *sorted((float(axes["Y"][1]), float(axes["Y"][2]))),
                float(axes["E"][3]), float(axes["E"][3]),
            ),
            False, "crop",
        )
        crop_receipt = workspace.create_page(
            "builtin:home", source_id=source_id, parent_page_id=full_page.page_id,
            params=build_child_params(full_page.provenance.get("params") or {}, region),
            title="裁剪 - 完整 3D", open_view=False, activate=False,
        )
        self.assertTrue(crop_receipt.ok, crop_receipt.message)
        crop_page = workspace.get_page(crop_receipt.page_id)

        home_instance = self.runtime.active_instance("builtin.display_controls")
        home_provider = next(
            item for item in home_instance.context.contributions(EXT_PAGE_TYPES)
            if str(getattr(item, "page_kind", "")) == "builtin:home"
        )
        parent_snapshot = home_provider.compute_render_model(crop_page, data, None)
        parent_meta = dict(parent_snapshot.metadata or {})
        parent_shape = tuple(int(size) for size in np.asarray(parent_snapshot.array).shape)
        self.assertEqual(parent_shape, (3, 2, 1))
        parent_bounds = tuple(int(value) for value in parent_meta["crop_bounds"])
        parent_spacing = resolve_render_spacing(data, source_id, parent_meta, parent_shape)

        receipt = self.plugin.runtime.create_axis_slice((1,), source_page=crop_page)[0]
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        scene = self.plugin.axis_provider.slice_locator_scene(page, data)
        self.assertIsInstance(scene.volume, ScopedSpatialArray)
        self.assertEqual(
            tuple(int(size) for size in np.asarray(scene.volume).shape), (3, 2, 1)
        )

        lengths = drawing_lengths(data, source_id)
        _small, frame = prepare_locator_volume(scene.volume, lengths=lengths)
        self.assertTrue(frame.is_cropped)
        self.assertEqual(
            frame.origin_index, (parent_bounds[0], parent_bounds[2], parent_bounds[4])
        )
        self.assertEqual(
            frame.extent_index, (parent_bounds[1], parent_bounds[3], parent_bounds[5])
        )
        np.testing.assert_allclose(frame.spacing, parent_spacing)
        locator_box = np.array([
            (frame.extent_index[axis] - frame.origin_index[axis]) * frame.spacing[axis]
            for axis in range(3)
        ])
        parent_box = np.array([
            (parent_bounds[2 * axis + 1] - parent_bounds[2 * axis]) * parent_spacing[axis]
            for axis in range(3)
        ])
        np.testing.assert_allclose(locator_box, parent_box)
        # 塌缩轴上厚度为零：缩略图与父页一致，不再被拉成有厚度的盒子。
        self.assertAlmostEqual(float(locator_box[2]), 0.0)

    def test_uncropped_locator_scene_stays_a_plain_volume(self):
        from bandscope.core.data_scope import ScopedSpatialArray

        workspace, data, _canvas, _shell = self.boot()
        _fixture, source_id = self.load_source(data, shape=(6, 5, 8, 3), name="locator_plain.npz")
        source = self.make_volume_page(workspace, source_id, {"frame_index": 0})
        receipt = self.plugin.runtime.create_axis_slice((1,), source_page=source)[0]
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        scene = self.plugin.axis_provider.slice_locator_scene(page, data)
        self.assertNotIsInstance(scene.volume, ScopedSpatialArray)
        self.assertEqual(int(scene.space.coords.size), 5)

    def test_crop_bounds_setting_keeps_absolute_bounds_in_locator(self):
        from bandscope.core.data_scope import ScopedSpatialArray
        from bandscope.rendering.drawing_geometry import drawing_lengths
        from bandscope.rendering.slice_locator import prepare_locator_volume

        workspace, data, _canvas, _shell = self.boot()
        _fixture, source_id = self.load_source(
            data, shape=(6, 5, 8, 3), name="locator_crop_bounds.npz"
        )
        source = self.make_volume_page(
            workspace, source_id, {"frame_index": 0, "crop_bounds": [1, 3, 1, 2, 2, 5]}
        )
        receipt = self.plugin.runtime.create_axis_slice((1,), source_page=source)[0]
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        scene = self.plugin.axis_provider.slice_locator_scene(page, data)
        self.assertIsInstance(scene.volume, ScopedSpatialArray)
        self.assertEqual(tuple(int(size) for size in np.asarray(scene.volume).shape), (3, 2, 4))
        _small, frame = prepare_locator_volume(
            scene.volume, lengths=drawing_lengths(data, source_id)
        )
        self.assertEqual(frame.origin_index, (1, 1, 2))
        self.assertEqual(frame.extent_index, (3, 2, 5))
        self.assertEqual(frame.full_shape, (6, 5, 8))

    def test_square_xy_slice_levels_and_zero_calibration_keep_orientation(self):
        """方形 XY 切片（nx == ny）在零点定标与色阶调整后不得因形状相等跳过转置。"""
        from bandscope.builtin.calibration.snapshot import slice_zero_three_point
        from bandscope.builtin.display_controls.render_support import (
            integrate_metadata as display_integrate_metadata,
        )
        from bandscope.builtin.slicing.axis_pages import compute_axis_slice_model
        from bandscope.builtin.slicing.render_support import orient_fields as slicing_orient_fields
        from bandscope.builtin.spectral_analysis.render_support import (
            orient_fields as spectral_orient_fields,
        )
        from bandscope.core.display_style import new_display_style

        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data, shape=(6, 6, 4, 2), name="square_xy_orient.npz")
        source = self.make_volume_page(workspace, source_id, {"frame_index": 0})
        receipt = self.plugin.runtime.create_axis_slice((2,), source_page=source)[0]
        self.assertTrue(receipt.ok, receipt.message)
        page_id = receipt.page_id

        # 先做一次原位动量零点平移，再写入 display_style（模拟色阶控件调整）。
        shifted_coords, shifted_units, _meta = slice_zero_three_point(
            fixture["kx"], fixture["ky"], (1.5, 4.2), h_role="X", v_role="Y"
        )
        cal_receipt = data.apply_calibration(
            source_id,
            kind="slice_zero",
            x=shifted_coords["X"],
            y=shifted_coords["Y"],
            units=shifted_units,
        )
        self.assertTrue(cal_receipt.ok, cal_receipt.message)

        before_page = workspace.get_page(page_id)
        before_snap, _ = compute_axis_slice_model(before_page, data, workspace=workspace)
        self.assertIsNone(before_snap.metadata.get("enhancement"))

        style = new_display_style(levels=(0.0, 50.0, 100.0))
        workspace.update_page_params(page_id, {"display_style": style}, recompute=False)
        after_page = workspace.get_page(page_id)
        after_snap, _ = compute_axis_slice_model(after_page, data, workspace=workspace)
        np.testing.assert_array_equal(after_snap.array, before_snap.array)

        enhancement = after_snap.metadata.get("enhancement")
        self.assertIsNotNone(enhancement)
        color = np.asarray(enhancement["color"], dtype=np.float64)
        alpha = np.asarray(enhancement["alpha"], dtype=np.float64)
        arr = np.asarray(after_snap.array, dtype=np.float64)
        expected = (arr - np.min(arr)) / (np.max(arr) - np.min(arr))
        np.testing.assert_allclose(color, expected, rtol=1e-5, atol=1e-5)
        np.testing.assert_allclose(alpha, np.ones_like(expected), rtol=1e-5, atol=1e-5)
        self.assertFalse(np.allclose(color, expected.T, atol=1e-3))

        # 显式 transpose 语义覆盖 slicing / spectral_analysis / display_controls。
        raw = np.arange(16, dtype=np.float32).reshape(4, 4)
        fields = {"color": raw, "alpha": raw, "owners": np.arange(16, dtype=np.int32).reshape(4, 4)}
        for orient_fn in (slicing_orient_fields, spectral_orient_fields):
            transposed = orient_fn(fields, (4, 4), transpose=True)
            np.testing.assert_array_equal(transposed["color"], raw.T)
            np.testing.assert_array_equal(transposed["owners"], fields["owners"].T)
            unchanged = orient_fn(fields, (4, 4), transpose=False)
            np.testing.assert_array_equal(unchanged["color"], raw)

        ctx_2d = {
            "view": "2d",
            "data": raw,
            "coords": {
                "X": np.arange(4, dtype=np.float64),
                "Y": np.arange(4, dtype=np.float64),
                "E": np.arange(2, dtype=np.float64),
            },
            "full_shape": (4, 4, 2),
            "data_bounds": (0, 3, 0, 3, 0, 1),
            "plot_axes": {"x_key": "X", "y_key": "Y", "x_label": "kx", "y_label": "ky"},
            "plot_logical_bounds": {"x_low": 0, "x_up": 3, "y_low": 0, "y_up": 3},
            "slice_info": {"axis": 2, "index": 0, "mode": "integral", "range": (0, 1)},
            "rotation_angle": 0.0,
            "e_flip": False,
            "crop_empty": False,
        }
        disp_meta = display_integrate_metadata(
            {"display_style": style}, (4, 4), context=ctx_2d, transpose_fields=True
        )
        raw_norm = (raw - raw.min()) / (raw.max() - raw.min())
        np.testing.assert_allclose(disp_meta["enhancement"]["color"], raw_norm.T, rtol=1e-5, atol=1e-5)


if __name__ == "__main__":
    unittest.main()
