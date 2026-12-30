# -*- coding: utf-8 -*-
"""Phase 5 导出验收（G5-013/016/018/023/024/025/026/027/028/029/030）。"""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.data import DataScope
from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_EXPORT, CORE_SHELL, CORE_WORKSPACE
from bandscope.core.axis_interval import AxisInterval
from bandscope.core.crop_model import CropSelection
from bandscope.core.display_style import new_display_style
from bandscope.kernel.lifecycle import KernelRuntime
from tests.builtin.test_display_controls_support import process_events
from tests.integration._v2_slice_support import write_synthetic_4d


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _curve(curve_id, label, x, y, *, x_axis_key="E", curve_kind="builtin:edc_curve"):
    return {
        "curve_kind": curve_kind,
        "curve_id": curve_id,
        "title": label,
        "source_title": label,
        "label": label,
        "xlabel": "Energy (eV)",
        "x_axis_key": x_axis_key,
        "x_data": [float(v) for v in np.asarray(x, dtype=np.float64)],
        "y_data": [float(v) for v in np.asarray(y, dtype=np.float64)],
    }


class _PageReader(BandScopePlugin):
    def activate(self, ctx):
        self.data = ctx.get_service(CORE_DATA)
        self.export = ctx.get_service(CORE_EXPORT)


class _LiveLensCamera:
    """离屏测试用的真实相机替身：提供位置、焦点、上方向与镜头参数。"""

    def __init__(
        self,
        *,
        position,
        focal_point,
        up,
        view_angle=26.5,
        clipping_range=(0.4, 512.0),
        parallel_projection=False,
        parallel_scale=1.0,
    ):
        self.position = tuple(float(v) for v in position)
        self.focal_point = tuple(float(v) for v in focal_point)
        self.up = tuple(float(v) for v in up)
        self._view_angle = float(view_angle)
        self._clipping_range = tuple(float(v) for v in clipping_range)
        self._parallel_projection = bool(parallel_projection)
        self._parallel_scale = float(parallel_scale)

    def GetParallelProjection(self):  # noqa: N802 - VTK 命名
        return self._parallel_projection

    def GetParallelScale(self):  # noqa: N802
        return self._parallel_scale

    def GetViewAngle(self):  # noqa: N802
        return self._view_angle

    def GetClippingRange(self):  # noqa: N802
        return self._clipping_range


class _LiveLensPlotter:
    def __init__(self, camera):
        self.camera = camera
        self.renderer = None


class Phase5ExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-phase5-export-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=3)
        self._tmp.cleanup()

    def boot(self):
        data_root = self.tmp_root / "data"
        settings = data_root / "settings"
        settings.mkdir(parents=True, exist_ok=True)
        derived = self.tmp_root / "derived"
        (settings / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(derived)}), encoding="utf-8"
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        shell = runtime.services.lookup(CORE_SHELL)
        instance = runtime.active_instance("builtin.export")
        raw_service = instance.plugin.service
        return workspace, data, shell, instance.context, raw_service, runtime

    def load_4d(self, data, shape=(4, 3, 5, 4)):
        fixture = write_synthetic_4d(self.tmp_root / "syn4d.npz", shape=shape)
        receipt = data.load_source(str(fixture["path"]), display_name="合成 4D")
        self.assertTrue(receipt.ok, receipt.message)
        return fixture, receipt.source_id

    def make_home(self, workspace, source_id, params=None, *, title="主页", open_view=False, activate=False):
        receipt = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params=dict(params or {"frame_index": 0}),
            title=title,
            open_view=open_view,
            activate=activate,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return workspace.get_page(receipt.page_id)

    def make_edc_page(self, workspace, fixture, source_id, home, *, curve_id="main"):
        x = fixture["E"]
        y = np.linspace(1.0, 5.0, x.size)
        scan = fixture["scan"]
        interval = AxisInterval.from_indices(scan, 1, 1, locked=True, axis_key="delay")
        params = {
            "source_page_id": home.page_id,
            "source_page_kind": "builtin:home",
            "source_params": {"frame_index": 1},
            "base_curve": _curve(curve_id, "EDC 1", x, y),
            "curve_metadata": [
                {
                    "curve_id": curve_id,
                    "selection_id": "1",
                    "index_bounds": [0, 1, 0, 1, 1, 3],
                    "crop_rect": {"x_low": 0, "x_up": 1, "y_low": 1, "y_up": 3},
                    "source_t_index": 1,
                    "source_t_value": float(scan[1]),
                    "source_t_indices": [1, 1],
                    "source_t_range": [float(scan[1]), float(scan[1])],
                }
            ],
            "source_scope_metadata": {
                "data_scope_id": "roi_1",
                "data_scope_label": "选区 1",
                "roi_index_bounds": [0, 1, 0, 1, 1, 3],
            },
            "time_interval": interval.as_dict(),
            "x_axis_key": "E",
        }
        receipt = workspace.create_page(
            "builtin:edc_curve", source_id=source_id, parent_page_id=home.page_id,
            params=params, title="EDC 结果", open_view=False, activate=False,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return workspace.get_page(receipt.page_id)

    # ---------------------------------------------------------------- G5-028
    def test_page_scopes_use_the_result_including_unbound_and_closed_pages(self):
        ws, data, _, _, _, runtime = self.boot()
        client = _PageReader()
        runtime.activate_plugin_object(client, plugin_id="lab_data_client", version="1.0.0")
        curve = ws.create_page(
            "builtin:generic_curve", params={"base_curve": _curve(
                "three", "Three", [0, 1, 2], [33, 22, 11], curve_kind="builtin:generic_curve"
            )}, open_view=False, activate=False,
        )
        self.assertTrue(curve.ok, curve)
        self.assertIsNone(ws.get_page(curve.page_id).source_id)
        first = client.data.capture_view_data(page_id=curve.page_id, scope="page_raw")
        np.testing.assert_array_equal(first.array, [33, 22, 11])
        self.assertEqual(first.source_id, "")
        fixture, source_id = self.load_4d(data)
        home = self.make_home(ws, source_id)
        edc = self.make_edc_page(ws, fixture, source_id, home)
        xy = np.array([[7, 8], [9, 10], [11, 12]], dtype=float)
        x, y = [1.0, 2.0, 4.0], [0.1, -1.0]
        image = ws.create_page(
            "builtin:generic_map2d", source_id=source_id,
            params={"map": {
                "x": x, "y": y, "data": xy.tolist(), "xlabel": "k", "ylabel": "E",
                "x_unit": "Å⁻¹", "y_unit": "eV", "value_label": "Width", "value_unit": "meV",
            }}, open_view=True, activate=False,
        )
        self.assertTrue(image.ok, image)
        live = client.data.capture_view_data(view_id=image.view_id)
        np.testing.assert_array_equal(live.array, xy.T)
        self.assertEqual(live.view_id, image.view_id)
        self.assertTrue(ws.close_view(image.view_id).ok)
        other = self.tmp_root / "other.npz"
        np.savez(other, data=np.full((4, 3, 5, 4), 99.0))
        switched = data.load_source(str(other), activate=True)
        self.assertTrue(switched.ok, switched)
        self.assertNotEqual(source_id, switched.source_id)
        with self.assertRaises(BandScopeError):
            client.data.capture_view_data(view_id=image.view_id)
        with self.assertRaises(BandScopeError):
            client.data.capture_view_data(page_id=curve.page_id, scope="source_raw")
        for page, values, coords, source in (
            (curve, [33, 22, 11], ([0, 1, 2],), ""),
            (edc, [1, 2, 3, 4, 5], (fixture["E"],), source_id),
            (image, xy, (x, y), source_id),
        ):
            for scope in (None, "page_raw", "displayed_current"):
                with self.subTest(page=page.page_id, scope=scope):
                    snap = client.data.capture_view_data(page_id=page.page_id, scope=scope or "displayed_current")
                    self.assertEqual(snap.scope, DataScope(scope or "displayed_current"))
                    self.assertEqual(snap.page_id, page.page_id)
                    self.assertEqual(snap.source_id, source)
                    self.assertEqual(bool(snap.data_generation), bool(source))
                    self.assertTrue(snap.is_read_only)
                    self.assertEqual(snap.metadata["array_axis_order"], (1, 0) if page is image else (0,))
                    np.testing.assert_array_equal(snap.array, np.asarray(values).T)
                    for axis, expected in zip(snap.axes, coords):
                        np.testing.assert_array_equal(axis.values, expected)
                    path = self.tmp_root / f"{page.page_id}_{scope}.npz"
                    receipt = client.export.export_page(page.page_id, "npz", str(path), scope=scope)
                    self.assertTrue(receipt.ok, receipt)
                    with np.load(path, allow_pickle=False) as saved:
                        np.testing.assert_array_equal(saved["intensity"], values)
                        self.assertEqual(saved["source_id"].item(), source)
                        self.assertEqual(saved["page_id"].item(), page.page_id)
                        if page is curve:
                            self.assertNotIn("time", saved.files)
                            self.assertNotIn("source_t_index", saved.files)
                        if page is image:
                            np.testing.assert_array_equal(saved["k"], x)
                            np.testing.assert_array_equal(saved["E"], y)
                            self.assertEqual(saved["x_unit"].item(), "Å⁻¹")
                            self.assertEqual(saved["y_unit"].item(), "eV")
                            self.assertEqual(saved["value_label"].item(), "Width")
                            self.assertEqual(saved["value_unit"].item(), "meV")
                        else:
                            np.testing.assert_array_equal(saved["E"], coords[0])
        denied = self.tmp_root / "borrowed.npz"
        self.assertFalse(client.export.export_page(curve.page_id, "npz", str(denied), scope="source_raw").ok)
        self.assertFalse(denied.exists())
        whole = self.tmp_root / "source.npz"
        self.assertTrue(client.export.export_page(image.page_id, "npz", str(whole), scope="source_raw").ok)
        with np.load(whole, allow_pickle=False) as saved:
            np.testing.assert_array_equal(saved["intensity"], fixture["data"])
            np.testing.assert_array_equal(saved["time"], fixture["scan"])
        self.assertEqual(data.active_source_id(), switched.source_id)

    def test_scoped_volume_keeps_crops_mask_and_current_frame(self):
        workspace, data, _, _, service, _ = self.boot()
        fixture, source_id = self.load_4d(data)
        mask = np.ones(fixture["data"].shape[:3], dtype=bool)
        mask[0, 1, 2] = False
        page = self.make_home(workspace, source_id, {
            "frame_index": 2, "mask": mask.tolist(), "crop_regions": [{
                "view": "3d", "axes": ["X", "Y", "E"],
                "bounds": [fixture["kx"][0], fixture["kx"][1], fixture["ky"][0], fixture["ky"][1],
                           fixture["E"][1], fixture["E"][3]],
            }],
        })
        for scope in ("page_raw", "displayed_current"):
            path = self.tmp_root / f"{scope}.npz"
            receipt = service.export_page(page.page_id, "npz", str(path), scope=scope)
            self.assertTrue(receipt.ok, receipt)
            with np.load(path, allow_pickle=False) as saved:
                np.testing.assert_array_equal(saved["intensity"], fixture["data"][:2, :2, 1:4, 2])
                np.testing.assert_array_equal(saved["mask"], mask[:2, :2, 1:4])
                np.testing.assert_array_equal(saved["E"], fixture["E"][1:4])

    def test_g5_028_publication_snapshot_freezes_home_state_and_recipe(self):
        workspace, data, _shell, _ctx, service, runtime = self.boot()
        fixture, source_id = self.load_4d(data)
        kx, ky, energy, scan = fixture["kx"], fixture["ky"], fixture["E"], fixture["scan"]
        style = new_display_style(levels=(5.0, 40.0, 95.0), opacity_points=[[0.0, 0.0], [1.0, 1.0]])
        style["opacity"]["interpolation"] = "linear"
        bounds = (float(kx[0]), float(kx[1]), float(ky[0]), float(ky[1]), float(energy[3]), float(energy[1]))
        region = CropSelection("3d", ("X", "Y", "E"), bounds)
        full_bounds = (
            float(np.min(kx)), float(np.max(kx)),
            float(np.min(ky)), float(np.max(ky)),
            float(np.min(energy)), float(np.max(energy)),
        )
        enhancement_region = {
            "region_id": "r1", "name": "R1", "label": "R1", "view": "3d",
            "axes": ("X", "Y", "E"), "bounds": full_bounds, "enabled": True,
            "style": style, "projection_visible": True,
        }
        quality = {"mode": "explicit", "samples": 64}
        params = {
            "time_range": [1, 2],
            "crop_regions": [region.to_dict()],
            "display_style": style,
            "colormap": "viridis",
            "camera_pose": {"azimuth": 30.0, "elevation": 20.0, "roll": 10.0, "distance": 240.0},
            "local_enhancement": {
                "background": style, "regions": [enhancement_region], "revision": 1, "common": False,
            },
            "render_quality": quality,
        }
        home = self.make_home(workspace, source_id, params)
        canvas_state = runtime.services.lookup("builtin.canvas.state")
        self.assertTrue(callable(getattr(canvas_state, "apply_three_d_axis_title_texts", None)))
        canvas_state.apply_three_d_axis_title_texts({"X": "Kx Custom", "E": ""}, page_id=home.page_id)
        core_canvas = runtime.services.lookup(CORE_CANVAS)
        self.assertIsNotNone(core_canvas)
        core_canvas.set_show_3d_axes(False)

        snapshot = service.capture_publication_snapshot(home.page_id)
        self.assertEqual((snapshot.view, snapshot.view_family), ("3d", "3d"))
        self.assertEqual(snapshot.cmap_name, "viridis")
        self.assertEqual(tuple(snapshot.levels_params), (5.0, 40.0, 95.0))
        # 真实相机：位姿角冻结并与 vectors_from_pose 一致
        from bandscope.core.camera_pose import vectors_from_pose

        position, view_up = vectors_from_pose(30.0, 20.0, 10.0, 240.0, (100.0, 100.0, 100.0))
        self.assertEqual(snapshot.camera["pose"]["azimuth"], 30.0)
        np.testing.assert_allclose(snapshot.camera["position"], position, atol=1e-6)
        np.testing.assert_allclose(snapshot.camera["view_up"], view_up, atol=1e-6)
        # 无实时视图时不得伪造 35° 镜头/裁剪范围，需显式标注来源与缺失。
        self.assertEqual(snapshot.camera.get("camera_source"), "page_pose")
        self.assertEqual(snapshot.camera.get("lens_source"), "unavailable")
        self.assertIsNone(snapshot.camera.get("view_angle"))
        self.assertIsNone(snapshot.camera.get("clipping_range"))
        # 时间区间 / 裁剪 / 增强 / 渲染质量 / 轴标题
        self.assertEqual(snapshot.payload["time_range"], [1, 2])
        self.assertEqual(tuple(snapshot.payload["crop_bounds"]), (0, 1, 0, 1, 1, 3))
        self.assertEqual(tuple(snapshot.payload["full_shape"]), (4, 3, 5))
        self.assertEqual(tuple(snapshot.payload["volume"].shape), (2, 2, 3))
        self.assertEqual(snapshot.payload["render_quality"], quality)
        self.assertEqual(snapshot.payload["axis_titles"][0], "Kx Custom")
        self.assertIn("ky", snapshot.payload["axis_titles"][1].lower())
        self.assertEqual(snapshot.payload["axis_titles"][2], "")
        self.assertFalse(snapshot.payload["show_axes"])
        enhancement = snapshot.payload["enhancement"]
        self.assertIsNotNone(enhancement)
        self.assertTrue(enhancement["active"])
        self.assertEqual(tuple(enhancement["color"].shape), (2, 2, 3))
        self.assertEqual(snapshot.payload["display"]["background_style"]["levels"], (5.0, 40.0, 95.0))
        # 坐标轴与单位来自全量源坐标
        self.assertEqual(snapshot.coord_sources["delay"], "file")
        np.testing.assert_allclose(snapshot.coords["X"], kx)
        np.testing.assert_allclose(snapshot.coords["delay"], scan)
        # 同一时刻配方：Schema 8，无绝对路径，含摘要，目标页为该页
        recipe = snapshot.view_recipe
        self.assertIsInstance(recipe, dict)
        self.assertEqual(snapshot.recipe_error, "")
        self.assertEqual(recipe["schema_version"], 8)
        page_ids = [page["page_id"] for page in recipe["pages"]]
        self.assertIn(home.page_id, page_ids)
        self.assertEqual(recipe["extra"]["target_page_id"], home.page_id)
        for source in recipe["sources"]:
            self.assertNotIn("path", source)
            self.assertNotIn("file_path", source)
            self.assertEqual(len(str(source.get("sha256", ""))), 64)
        # 复现文件重开：写盘后经 ViewRecipeDocument.load 校验并取回目标页
        from bandscope.core.view_recipe import ViewRecipeDocument

        recipe_path = self.tmp_root / "home_capture.bsview.json"
        recipe_path.write_text(json.dumps(recipe, ensure_ascii=False), encoding="utf-8")
        reopened = ViewRecipeDocument.load(str(recipe_path))
        self.assertEqual(reopened.data["extra"]["target_page_id"], home.page_id)
        self.assertIn(home.page_id, [p["page_id"] for p in reopened.data["pages"]])
        self.assertEqual(reopened.data["pages"][0]["page_kind"], "builtin:home")

    def test_g5_028_publication_snapshot_freezes_live_camera_lens_clipping_and_pose(self):
        workspace, data, _shell, _ctx, service, runtime = self.boot()
        _fixture, source_id = self.load_4d(data)
        home = self.make_home(
            workspace, source_id, {"frame_index": 0}, open_view=True, activate=True
        )
        views = [
            view for view in workspace.list_views()
            if str(getattr(view, "page_id", "") or "") == home.page_id
        ]
        self.assertEqual(len(views), 1)
        view_id = str(views[0].view_id)
        canvas = runtime.services.lookup(CORE_CANVAS)
        self.assertIsNotNone(canvas)
        self.assertIn(view_id, canvas.attached_views())
        attached = canvas._views[view_id]
        from bandscope.builtin.canvas.surfaces import BuiltinSurface3D
        from bandscope.core.camera_pose import vectors_from_pose

        surface = attached.surface
        self.assertIsInstance(surface, BuiltinSurface3D)
        self.assertIsNone(attached.render_error)
        position, view_up = vectors_from_pose(30.0, 20.0, 10.0, 240.0, (100.0, 100.0, 100.0))
        surface.plotter = _LiveLensPlotter(
            _LiveLensCamera(
                position=position,
                focal_point=(100.0, 100.0, 100.0),
                up=view_up,
                view_angle=26.5,
                clipping_range=(0.4, 512.0),
            )
        )
        expected_lens = surface.camera_lens()
        self.assertEqual(
            expected_lens, {"view_angle": 26.5, "clipping_range": (0.4, 512.0)}
        )
        expected_pose = surface.read_camera_pose()
        self.assertIsNotNone(expected_pose)
        canvas_state = runtime.services.lookup("builtin.canvas.state")
        self.assertEqual(canvas_state.view_camera_lens(view_id), expected_lens)
        snapshot = service.capture_publication_snapshot(home.page_id)
        self.assertEqual(snapshot.view, "3d")
        # 实时分支：镜头/裁剪范围原样冻结，且带真实位姿。
        self.assertEqual(snapshot.camera.get("camera_source"), "live")
        self.assertEqual(snapshot.camera.get("lens_source"), "live")
        self.assertEqual(snapshot.camera["view_angle"], expected_lens["view_angle"])
        self.assertEqual(
            tuple(snapshot.camera["clipping_range"]), expected_lens["clipping_range"]
        )
        self.assertNotEqual(snapshot.camera["view_angle"], 35.0)
        self.assertNotEqual(tuple(snapshot.camera["clipping_range"]), (1.0, 2000.0))
        np.testing.assert_allclose(snapshot.camera["position"], position, atol=1e-6)
        np.testing.assert_allclose(
            snapshot.camera["focal_point"], (100.0, 100.0, 100.0), atol=1e-6
        )
        np.testing.assert_allclose(snapshot.camera["view_up"], view_up, atol=1e-6)
        self.assertEqual(
            snapshot.camera["pose"],
            {key: float(expected_pose[key]) for key in ("azimuth", "elevation", "roll", "distance")},
        )
        self.assertAlmostEqual(snapshot.camera["pose"]["azimuth"] % 360.0, 30.0, places=4)
        self.assertAlmostEqual(snapshot.camera["pose"]["elevation"], 20.0, places=4)
        self.assertAlmostEqual(snapshot.camera["pose"]["roll"], 10.0, places=4)
        self.assertAlmostEqual(snapshot.camera["pose"]["distance"], 240.0, places=4)

    def test_g5_028_publication_snapshot_freezes_flat_band_opacity_multiplier(self):
        workspace, data, _shell, _ctx, service, runtime = self.boot()
        from plugins.flat_band_opacity.effect import EffectState, FlatBand
        from plugins.flat_band_opacity.entry import FlatBandOpacityPlugin

        instance = runtime.activate_plugin_object(
            FlatBandOpacityPlugin(), plugin_id="flat_band_opacity", version="2.0.0"
        )
        _fixture, source_id = self.load_4d(data)
        home = self.make_home(
            workspace, source_id, {"frame_index": 0}, open_view=True, activate=True
        )
        views = [
            view for view in workspace.list_views()
            if str(getattr(view, "page_id", "") or "") == home.page_id
        ]
        self.assertEqual(len(views), 1)
        view_id = str(views[0].view_id)
        canvas = runtime.services.lookup(CORE_CANVAS)
        self.assertIsNotNone(canvas)
        self.assertIn(view_id, canvas.attached_views())
        surface = canvas._views[view_id].surface
        state = EffectState(enabled=True, background=0.2)
        band = FlatBand()
        band.center = 0.0
        band.fwhm = 0.4
        band.gain = 0.8
        state.bands = [band]
        plugin_runtime = instance.plugin.runtime
        applied = plugin_runtime.apply_state_payload(
            {"page_id": home.page_id, "state": state.to_state()}
        )
        self.assertTrue(applied.get("ok"), applied)
        self.assertEqual(canvas.refresh_volume_display(), 1)
        screen_multiplier = surface.volume_opacity_multiplier
        self.assertIsNotNone(screen_multiplier)
        self.assertLess(float(np.min(screen_multiplier)), 1.0)
        self.assertGreater(float(np.max(screen_multiplier)), float(np.min(screen_multiplier)))
        snapshot = service.capture_publication_snapshot(home.page_id)
        self.assertEqual(snapshot.view, "3d")
        payload_multiplier = snapshot.payload["opacity_multiplier"]
        self.assertIsNotNone(payload_multiplier)
        np.testing.assert_allclose(payload_multiplier, screen_multiplier, atol=1e-12)
        from bandscope.builtin.export import blender as blender_support

        export_ctx = runtime.active_instance("builtin.export").context
        blender_snapshot = blender_support.publication_snapshot_for_page(
            export_ctx, home.page_id
        )
        np.testing.assert_allclose(
            blender_snapshot.payload["opacity_multiplier"], screen_multiplier, atol=1e-12
        )

    def test_g5_028_publication_3d_spacing_uses_drawing_ratio_like_screen(self):
        workspace, data, _shell, _ctx, service, _runtime = self.boot()
        _fixture, source_id = self.load_4d(data)
        home = self.make_home(workspace, source_id, {"frame_index": 0})
        ratio = {"x": 3.0, "y": 1.0, "e": 1.0}
        data.set_drawing_ratio(source_id, ratio)
        self.assertEqual(data.drawing_ratio(source_id).as_mapping(), ratio)

        snapshot = service.capture_publication_snapshot(home.page_id)
        full_shape = tuple(int(value) for value in snapshot.payload["full_shape"])
        from bandscope.builtin.display_controls.render_support import resolve_render_spacing
        from bandscope.core.drawing_ratio import (
            legacy_full_spacing,
            world_lengths,
            world_spacing,
        )

        ratio_value = data.drawing_ratio(source_id)
        default_ratio = data.default_drawing_ratio(source_id)
        expected = tuple(
            float(value)
            for value in world_spacing(
                full_shape, world_lengths(ratio_value, default_ratio.lengths)
            )
        )
        # 屏幕渲染面（主页渲染通道与画布同源）使用同一绘制比例间距
        screen_spacing = resolve_render_spacing(data, source_id, None, full_shape)
        self.assertEqual(tuple(snapshot.payload["spacing"]), expected)
        self.assertEqual(tuple(snapshot.payload["spacing"]), tuple(screen_spacing))
        # 非默认比例必须真正生效，不能退回历史全轴等长口径
        legacy = tuple(float(value) for value in legacy_full_spacing(full_shape))
        self.assertNotEqual(tuple(snapshot.payload["spacing"]), legacy)

    # ---------------------------------------------------------------- G5-029
    def test_g5_029_publication_snapshots_use_result_data_not_source(self):
        workspace, data, shell, _ctx, service, _runtime = self.boot()
        fixture, source_id = self.load_4d(data)
        home = self.make_home(workspace, source_id)
        edc = self.make_edc_page(workspace, fixture, source_id, home)
        edc_snapshot = service.capture_publication_snapshot(edc.page_id)
        self.assertEqual((edc_snapshot.view, edc_snapshot.view_family), ("1d", "1d"))
        self.assertEqual(len(edc_snapshot.payload["curve"]["y"]), fixture["E"].size)
        self.assertEqual(edc_snapshot.payload["title"], "EDC 结果")
        self.assertIn("Energy", edc_snapshot.payload["xlabel"])
        self.assertEqual(edc_snapshot.payload["metadata"]["data_scope_id"].tolist(), ["roi_1"])
        self.assertEqual(edc_snapshot.payload["metadata"]["source_t_index"].tolist(), [1])
        self.assertEqual(edc_snapshot.coord_sources["delay"], "file")
        self.assertIsNotNone(edc_snapshot.view_recipe)

        # Energy-DOS 结果页（时间覆盖后重算）取结果曲线而非来源体
        created = _runtime_spectral(self.runtime).create_energy_dos(home.page_id, open_view=False, activate=False)
        self.assertTrue(created.ok, created.message)
        dos_page = workspace.get_page(created.page_id)
        interval = AxisInterval.from_indices(fixture["scan"], 1, 2, locked=False, axis_key="delay")
        workspace.update_page_params(dos_page.page_id, {"time_interval": interval.as_dict()})
        dos_page = workspace.get_page(dos_page.page_id)
        dos_snapshot = service.capture_publication_snapshot(dos_page.page_id)
        self.assertEqual(dos_snapshot.view_family, "1d")
        expected_dos = spectral_provider(self.runtime, "builtin:energy_dos")._build_context(dos_page, data, None)
        from bandscope.core.result_1d import ascending_xy

        _ex, expected_y = ascending_xy(expected_dos["x_data"], expected_dos["y_data"])
        np.testing.assert_allclose(
            dos_snapshot.payload["curve"]["y"], expected_y, atol=1e-9
        )
        np.testing.assert_allclose(
            np.asarray(dos_snapshot.payload["metadata"]["time_range"], dtype=float),
            fixture["scan"][1:3],
        )

        slice_created = _runtime_spectral(self.runtime).create_slice_dos(home.page_id, open_view=False, activate=False)
        self.assertTrue(slice_created.ok, slice_created.message)
        slice_page = workspace.get_page(slice_created.page_id)
        slice_provider = spectral_provider(self.runtime, "builtin:slice_dos")
        slice_context = slice_provider._build_context(slice_page, data, None)
        slice_snapshot = service.capture_publication_snapshot(slice_page.page_id)
        np.testing.assert_allclose(
            slice_snapshot.payload["curve"]["y"], slice_context["y_data"], atol=1e-9
        )

        # 多曲线比较 / 对数 / 通用曲线组：payload 是多条结果曲线，不是来源数据
        x = fixture["E"]
        curve1 = _curve("c1", "A", x, np.ones_like(x))
        curve2 = _curve("c2", "B", x, np.full_like(x, 2.0))
        comp_receipt = workspace.create_page(
            "builtin:curve_comparison_1d", source_id=source_id, parent_page_id=home.page_id,
            params={
                "comparison_kind": "builtin:edc_curve",
                "base_curve": curve1,
                "overlay_curves": [curve2],
                "x_match_policy": "per_curve",
            },
            title="比较", open_view=False, activate=False,
        )
        self.assertTrue(comp_receipt.ok, comp_receipt.message)
        comp_snapshot = service.capture_publication_snapshot(comp_receipt.page_id)
        self.assertEqual((comp_snapshot.view, comp_snapshot.view_family), ("1d_comparison", "1d"))
        self.assertEqual(len(comp_snapshot.payload["curves"]), 2)
        self.assertNotIn("volume", comp_snapshot.payload)
        self.assertNotIn("image", comp_snapshot.payload)
        np.testing.assert_allclose(comp_snapshot.payload["curves"][1]["y"], 2.0)

        log_receipt = workspace.create_page(
            "builtin:log_curve", source_id=source_id, parent_page_id=home.page_id,
            params={
                "log_base": "log10",
                "comparison_kind": "builtin:edc_curve",
                "x_match_policy": "per_curve",
                "base_curve": _curve("l1", "A", x, np.ones_like(x)),
                "overlay_curves": [_curve("l2", "B", x, np.full_like(x, 2.0))],
            },
            title="对数", open_view=False, activate=False,
        )
        self.assertTrue(log_receipt.ok, log_receipt.message)
        log_snapshot = service.capture_publication_snapshot(log_receipt.page_id)
        self.assertEqual(log_snapshot.view, "1d_comparison")
        self.assertEqual(len(log_snapshot.payload["curves"]), 2)

        curves_receipt = workspace.create_page(
            "builtin:generic_curves", params={
                "curves": {
                    "xlabel": "E (eV)", "ylabel": "Intensity (a.u.)",
                    "series": [
                        {"label": "A", "x_data": [0, 1, 2], "y_data": [1, 2, 3]},
                        {"label": "B", "x_data": [0, 1, 2], "y_data": [2, 4, 6]},
                    ],
                }
            },
            title="曲线组", open_view=False, activate=False,
        )
        self.assertTrue(curves_receipt.ok, curves_receipt.message)
        curves_snapshot = service.capture_publication_snapshot(curves_receipt.page_id)
        self.assertEqual(curves_snapshot.view_family, "1d")
        self.assertEqual([c["label"] for c in curves_snapshot.payload["curves"]], ["A", "B"])

        # 二阶导 2D + 通用二维：完整 2D 上下文
        result = shell.execute_command("builtin.slicing:slice_three_directions", source_page_id=home.page_id)
        self.assertTrue(result.ok, result)
        axis_page = None
        for item in tuple(result.result or ()):
            candidate = workspace.get_page(item.page_id)
            if int(candidate.provenance["params"].get("axis_index", -1)) == 0:
                axis_page = candidate
                break
        self.assertIsNotNone(axis_page)
        derivative = _runtime_spectral(self.runtime).create_second_derivative(
            axis_page.page_id, threshold=0.25, open_view=False, activate=False
        )
        self.assertTrue(derivative.ok, derivative.message)
        derivative_snapshot = service.capture_publication_snapshot(derivative.page_id)
        self.assertEqual((derivative_snapshot.view, derivative_snapshot.view_family), ("2d", "2d"))
        self.assertIn("image", derivative_snapshot.payload)
        self.assertEqual(derivative_snapshot.payload["intensity_label"], "Second derivative")
        self.assertIn("display", derivative_snapshot.payload)
        self.assertIn("render_quality", derivative_snapshot.payload)
        self.assertEqual(derivative_snapshot.payload["image"].ndim, 2)

        map_receipt = workspace.create_page(
            "builtin:generic_map2d", params={
                "map": {
                    "x": [0.0, 1.0, 2.0], "y": [0.0, 1.0],
                    "data": [[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]],
                    "xlabel": "kx", "ylabel": "ky",
                    "value_label": "Intensity", "value_unit": "a.u.",
                    "x_unit": "Å⁻¹", "y_unit": "Å⁻¹",
                }
            },
            title="二维结果", open_view=False, activate=False,
        )
        self.assertTrue(map_receipt.ok, map_receipt.message)
        map_snapshot = service.capture_publication_snapshot(map_receipt.page_id)
        self.assertEqual(map_snapshot.view_family, "2d")
        self.assertEqual(tuple(map_snapshot.payload["image"].shape), (2, 3))
        self.assertEqual(map_snapshot.payload["title"], "二维结果")
        self.assertIn("Intensity", map_snapshot.payload["intensity_label"])
        self.assertEqual(map_snapshot.payload["xlabel"], "kx (Å⁻¹)")
        self.assertIsNotNone(map_snapshot.view_recipe)

    # ---------------------------------------------------------------- G5-024
    def test_g5_024_home_and_axis_integral_data_exports(self):
        workspace, data, shell, _ctx, service, _runtime = self.boot()
        fixture, source_id = self.load_4d(data)
        kx, ky, energy, scan = fixture["kx"], fixture["ky"], fixture["E"], fixture["scan"]
        bounds = (float(kx[0]), float(kx[1]), float(ky[0]), float(ky[1]), float(energy[3]), float(energy[1]))
        region = CropSelection("3d", ("X", "Y", "E"), bounds)
        home = self.make_home(
            workspace, source_id,
            {"frame_index": 1, "crop_regions": [region.to_dict()]},
        )
        export = _export_proxy(self.runtime)
        self.assertIn("mat", export.list_formats(home.page_id))
        self.assertIn("npz", export.list_formats(home.page_id))
        self.assertEqual(tuple(export.list_formats(home.page_id)), ("npz", "mat"))
        spec = service.dialog_spec(home.page_id)
        self.assertEqual(spec["title"], "Save current slice cube")
        self.assertEqual(spec["default_name"], "slice_cube.mat")
        self.assertEqual(tuple(spec["data_formats"]), ("mat", "npz"))
        self.assertFalse(spec["allow_tabular"])

        npz_path = self.tmp_root / "home_cube.npz"
        receipt = export.export_page(home.page_id, "npz", str(npz_path))
        self.assertTrue(receipt.ok, receipt.message)
        with np.load(str(npz_path), allow_pickle=False) as archive:
            self.assertEqual(
                set(archive.files),
                {"sample", "kx", "ky", "E", "time", "data_scope_id", "data_scope_label", "crop_bounds"},
            )
            np.testing.assert_array_equal(archive["sample"], fixture["data"][0:2, 0:2, 1:4, :])
            self.assertEqual(tuple(archive["sample"].shape), (2, 2, 3, 4))
            np.testing.assert_allclose(archive["kx"], kx[0:2])
            np.testing.assert_allclose(archive["ky"], ky[0:2])
            np.testing.assert_allclose(archive["E"], energy[1:4])
            np.testing.assert_allclose(archive["time"], scan)
            self.assertEqual(archive["crop_bounds"].tolist(), [0, 1, 0, 1, 1, 3])
            self.assertEqual(archive["data_scope_id"].tolist(), ["full"])
        mat_path = self.tmp_root / "home_cube.mat"
        receipt = export.export_page(home.page_id, "mat", str(mat_path))
        self.assertTrue(receipt.ok, receipt.message)
        from scipy.io import loadmat

        loaded = loadmat(str(mat_path))
        np.testing.assert_array_equal(loaded["sample"], fixture["data"][0:2, 0:2, 1:4, :])
        self.assertIn("time", loaded)
        self.assertIn("kx", loaded)
        # 图片格式不再走数据导出入口
        self.assertNotIn("png", export.list_formats(home.page_id))
        rejected = export.export_page(home.page_id, "png", str(self.tmp_root / "home.png"))
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.code, ErrorCode.UNSUPPORTED_FORMAT.value)

        # 轴积分页：MAT/NPZ/TXT/CSV + 1.x 载荷
        result = shell.execute_command("builtin.slicing:slice_three_directions", source_page_id=home.page_id)
        self.assertTrue(result.ok, result)
        pages = [workspace.get_page(item.page_id) for item in tuple(result.result or ())]
        axis2 = next(p for p in pages if int(p.provenance["params"].get("axis_index", -1)) == 2)
        axis0 = next(p for p in pages if int(p.provenance["params"].get("axis_index", -1)) == 0)
        formats = set(export.list_formats(axis2.page_id))
        self.assertTrue({"npz", "mat", "txt", "csv"}.issubset(formats), formats)
        axis_spec = service.dialog_spec(axis2.page_id)
        self.assertEqual(axis_spec["title"], "Save axis-integral result")
        self.assertIn("_z_", axis_spec["default_name"])

        npz_axis = self.tmp_root / "axis_integral.npz"
        receipt = export.export_page(axis2.page_id, "npz", str(npz_axis))
        self.assertTrue(receipt.ok, receipt.message)
        provider = _slicing_provider(self.runtime, "builtin:axis_integral")
        displayed = provider.compute_render_model(axis2, data, None)
        summary = provider.summaries[axis2.page_id]
        with np.load(str(npz_axis), allow_pickle=False) as archive:
            self.assertIn("sample", archive.files)
            self.assertEqual(archive["integrated_axis"].tolist(), ["E"])
            self.assertEqual(tuple(archive["sample"].shape), tuple(displayed.array.T.shape))
            np.testing.assert_allclose(archive["sample"], displayed.array.T, atol=1e-6)
            np.testing.assert_allclose(archive["kx"], displayed.axes[0].values)
            np.testing.assert_allclose(archive["ky"], displayed.axes[1].values)
            low, up, mid = summary["low"], summary["up"], summary["mid"]
            np.testing.assert_allclose(archive["integrated_range"], [energy[low], energy[up]])
            np.testing.assert_allclose(archive["integrated_center"], [energy[mid]])
            self.assertIn("source_t_indices", archive.files)
            self.assertIn("source_t_range", archive.files)
            self.assertEqual(archive["data_scope_id"].tolist(), ["full"])
        # 轴 0：被积轴 X，坐标键 ky / E
        npz_axis0 = self.tmp_root / "axis_integral_x.npz"
        receipt = export.export_page(axis0.page_id, "npz", str(npz_axis0))
        self.assertTrue(receipt.ok, receipt.message)
        with np.load(str(npz_axis0), allow_pickle=False) as archive:
            self.assertEqual(archive["integrated_axis"].tolist(), ["X"])
            self.assertIn("ky", archive.files)
            self.assertIn("E", archive.files)
            low, up = int(archive["source_t_indices"][0]), int(archive["source_t_indices"][1])
            np.testing.assert_allclose(archive["source_t_range"], [scan[low], scan[up]])
        # TXT / CSV 矩阵网格（tabular_export）
        csv_axis = self.tmp_root / "axis_integral.csv"
        receipt = export.export_page(axis2.page_id, "csv", str(csv_axis))
        self.assertTrue(receipt.ok, receipt.message)
        lines = csv_axis.read_text(encoding="utf-8").splitlines()
        self.assertTrue(lines[0].startswith("kx / ky,"), lines[0])
        txt_axis = self.tmp_root / "axis_integral.txt"
        receipt = export.export_page(axis2.page_id, "txt", str(txt_axis))
        self.assertTrue(receipt.ok, receipt.message)
        text_lines = txt_axis.read_text(encoding="utf-8").splitlines()
        self.assertTrue(text_lines[0].startswith("# rows = kx"))
        self.assertIn("columns = ky", text_lines[0])
        self.assertTrue(any(line.startswith("# integrated_axis") for line in text_lines))
        mat_axis = self.tmp_root / "axis_integral.mat"
        receipt = export.export_page(axis2.page_id, "mat", str(mat_axis))
        self.assertTrue(receipt.ok, receipt.message)
        loaded_axis = loadmat(str(mat_axis))
        self.assertIn("integrated_range", loaded_axis)
        self.assertIn("sample", loaded_axis)

    # ---------------------------------------------------------------- G5-025
    def test_g5_025_dialog_title_default_filters_and_overwrite(self):
        workspace, data, _shell, _ctx, service, runtime = self.boot()
        fixture, source_id = self.load_4d(data)
        home = self.make_home(workspace, source_id)
        edc = self.make_edc_page(workspace, fixture, source_id, home)
        spec = service.dialog_spec(edc.page_id)
        self.assertEqual(spec["title"], "Save EDC curve result")
        self.assertEqual(spec["default_name"], "edc_curve.mat")
        self.assertEqual(tuple(spec["data_formats"]), ("mat", "npz", "txt", "csv"))
        self.assertTrue(spec["allow_tabular"])
        # 比较页（per_curve 索引布局）不给 TXT/CSV
        x = fixture["E"]
        comp = workspace.create_page(
            "builtin:curve_comparison_1d", source_id=source_id, parent_page_id=home.page_id,
            params={
                "comparison_kind": "builtin:edc_curve",
                "base_curve": _curve("c1", "A", x, np.ones_like(x)),
                "overlay_curves": [_curve("c2", "B", x, np.full_like(x, 2.0))],
                "x_match_policy": "per_curve",
            },
            title="比较", open_view=False, activate=False,
        )
        self.assertTrue(comp.ok, comp.message)
        comp_spec = service.dialog_spec(comp.page_id)
        self.assertEqual(comp_spec["title"], "Save EDC comparison result")
        self.assertEqual(comp_spec["default_name"], "比较.mat")
        self.assertEqual(tuple(comp_spec["data_formats"]), ("mat", "npz"))
        self.assertFalse(comp_spec["allow_tabular"])

        # UI 对话框：按页标题 / 默认名 / 多过滤器 + 覆盖确认后允许替换
        from bandscope.builtin.export import ui

        export_ctx = runtime.active_instance("builtin.export").context
        target = self.tmp_root / "dialog_out.npz"
        calls = []

        def fake_save(*args, **kwargs):
            calls.append(args)
            return (str(target), "NumPy Files (*.npz)")

        with patch("PyQt5.QtWidgets.QFileDialog.getSaveFileName", side_effect=fake_save):
            ui._run_export_dialog(export_ctx, edc.page_id, "npz")
        self.assertEqual(len(calls), 1)
        parent, title, default_name, filters = calls[0]
        self.assertEqual(title, "Save EDC curve result")
        self.assertEqual(default_name, "edc_curve.mat")
        for token in ("*.mat", "*.npz", "*.txt", "*.csv"):
            self.assertIn(token, filters)
        self.assertTrue(target.is_file())
        with np.load(str(target), allow_pickle=False) as archive:
            self.assertIn("E", archive.files)
            self.assertIn("intensity", archive.files)
        # 已存在文件：确认覆盖后替换成功，旧内容不保留
        target.write_bytes(b"OLD-DATA")
        with patch("PyQt5.QtWidgets.QFileDialog.getSaveFileName", return_value=(str(target), "NumPy Files (*.npz)")):
            ui._run_export_dialog(export_ctx, edc.page_id, "npz")
        self.assertNotEqual(target.read_bytes(), b"OLD-DATA")
        with np.load(str(target), allow_pickle=False) as archive:
            self.assertIn("E", archive.files)
        # 覆盖失败时旧文件完整、无残留临时文件
        target.write_bytes(b"KEEP-OLD")
        before_files = set(os.listdir(self.tmp_root))
        with patch("bandscope.builtin.export.service.os.replace", side_effect=OSError("disk full")):
            receipt = service.export_page(edc.page_id, "npz", str(target), overwrite=True)
        self.assertFalse(receipt.ok)
        self.assertEqual(target.read_bytes(), b"KEEP-OLD")
        after_files = set(os.listdir(self.tmp_root))
        self.assertEqual(after_files - before_files, set())

        # 右键「导出当前页…」不再静默取 formats[0]，而是打开多过滤器对话框
        self.assertTrue(workspace.activate_page(edc.page_id).ok)
        action = ui.export_menu_action_factory(export_ctx)
        with patch("PyQt5.QtWidgets.QFileDialog.getSaveFileName", return_value=("", "")) as mocked:
            action.trigger()
        self.assertEqual(mocked.call_count, 1)
        args = mocked.call_args[0]
        self.assertIn("*.mat", args[3])
        self.assertIn("*.txt", args[3])

    # ------------------------------------------------- G5-026/027/013/016/018
    def test_auto_curve_names_are_localized_only_for_display(self):
        from bandscope.core import i18n
        from bandscope.exporting.publication_text import figure_snapshot

        workspace, _, _, _, export, _ = self.boot()
        made = workspace.create_page(
            "builtin:generic_curves", title="原始标题", open_view=False, activate=False,
            params={"curves": {"xlabel": "Energy (eV)", "ylabel": "Intensity (a.u.)", "series": [
                {"x_data": [0, 1], "y_data": [1, 2]},
                {"label": "曲线 2", "x_data": [0, 1], "y_data": [2, 3]},
            ]}},
        )
        self.assertTrue(made.ok, made.message)
        self.addCleanup(i18n.set_publication_language, i18n.publication_language())
        i18n.set_publication_language("de")
        snapshot = export.capture_publication_snapshot(made.page_id)
        original = snapshot.payload["curves"]
        for language, automatic in (("zh", "曲线 1"), ("en", "Curve 1"), ("de", "Kurve 1")):
            localized = figure_snapshot(snapshot, language)
            self.assertEqual([c["label"] for c in localized.payload["curves"]], [automatic, "曲线 2"])
            self.assertIs(localized.payload["curves"][0]["x"], original[0]["x"])
        self.assertEqual(original[0]["label"], "曲线 1")
        path = self.tmp_root / "curves.svg"
        self.assertTrue(export.export_page(made.page_id, "svg", str(path)).ok)
        rendered = path.read_text(encoding="utf-8")
        for text in ("Kurve 1", "曲线 2", "Energy (eV)", "Intensity (a.u.)"):
            self.assertIn(text, rendered)
        path = self.tmp_root / "curves.npz"
        self.assertTrue(export.export_page(made.page_id, "npz", str(path)).ok)
        with np.load(path, allow_pickle=False) as archive:
            self.assertEqual(archive["curve_labels"].tolist(), ["曲线 1", "曲线 2"])

    def test_headless_publication_language_never_changes_data_and_units(self):
        from scipy.io import loadmat
        from bandscope.builtin.export.direct import Result1DExportRequest, export_1d_result
        from bandscope.core import i18n
        from bandscope.exporting.publication_models import OutputOptions

        workspace, data, _, ctx, export, runtime = self.boot()
        fixture, source_id = self.load_4d(data)
        page = self.make_edc_page(workspace, fixture, source_id, self.make_home(workspace, source_id))
        self.addCleanup(i18n.set_publication_language, i18n.publication_language())
        self.addCleanup(i18n.set_language, i18n.language_preference())
        reference = {}
        for ui, language, intensity in (("zh", "en", "Intensity"), ("de", "zh", "强度"), ("en", "de", "Intensität")):
            i18n.set_language(ui)
            i18n.set_publication_language(language)
            for fmt in ("svg", "csv", "mat", "npz"):
                path = self.tmp_root / f"{language}.{fmt}"
                outcome = export.export_page(page.page_id, fmt, str(path))
                self.assertTrue(outcome.ok, outcome.message)
                if fmt == "svg":
                    self.assertIn(intensity + " (a.u.)", path.read_text(encoding="utf-8"))
                    continue
                if fmt == "csv":
                    self.assertEqual(path.read_bytes(), reference.setdefault(fmt, path.read_bytes()))
                    self.assertEqual(path.read_text(encoding="utf-8").splitlines()[0], "E,intensity")
                    continue
                if fmt == "npz":
                    with np.load(path, allow_pickle=False) as archive:
                        values = dict(archive)
                else:
                    values = {k: v for k, v in loadmat(path).items() if not k.startswith("__")}
                baseline = reference.setdefault(fmt, values)
                self.assertEqual(values.keys(), baseline.keys())
                for key, array in values.items():
                    np.testing.assert_array_equal(array, baseline[key])
                np.testing.assert_allclose(values["E"].ravel(), fixture["E"])
        # A restored output setting applies to its own page for direct and
        # provider exports. An explicit request overrides just this render.
        persistence = runtime.services.lookup("core.persistence")
        with patch.object(persistence, "restored_publication", return_value={"language": "zh"}):
            for name, options, label in (
                ("provider", None, "强度"),
                ("styled", OutputOptions(), "强度"),
                ("explicit", OutputOptions(language="en"), "Intensity"),
            ):
                path = self.tmp_root / f"{name}.svg"
                result = export_1d_result(ctx, Result1DExportRequest(
                    page_id=page.page_id, output_path=str(path), kind="figure", fmt="svg",
                    output_options=options,
                ))
                self.assertTrue(result.ok, result.error_message)
                self.assertIn(label + " (a.u.)", path.read_text(encoding="utf-8"))
        self.assertEqual(i18n.publication_language(), "de")

    def test_g5_026_027_1d_metadata_and_tabular_export(self):
        workspace, data, _shell, _ctx, service, runtime = self.boot()
        fixture, source_id = self.load_4d(data)
        home = self.make_home(workspace, source_id)
        edc = self.make_edc_page(workspace, fixture, source_id, home)
        export = _export_proxy(self.runtime)

        npz_path = self.tmp_root / "edc.npz"
        receipt = export.export_page(edc.page_id, "npz", str(npz_path))
        self.assertTrue(receipt.ok, receipt.message)
        with np.load(str(npz_path), allow_pickle=False) as archive:
            self.assertIn("E", archive.files)
            self.assertIn("intensity", archive.files)
            self.assertEqual(archive["data_scope_id"].tolist(), ["roi_1"])
            self.assertEqual(archive["data_scope_label"].tolist(), ["选区 1"])
            self.assertEqual(archive["roi_index_bounds"].tolist(), [0, 1, 0, 1, 1, 3])
            self.assertEqual(archive["crop_rect"].tolist(), [0, 1, 1, 3])
            self.assertEqual(archive["source_t_index"].tolist(), [1])
            np.testing.assert_allclose(archive["source_t_value"], [fixture["scan"][1]])
            np.testing.assert_allclose(archive["intensity"], np.linspace(1.0, 5.0, fixture["E"].size))
        # CSV：E,intensity；TXT：注释元数据 + tab；8g 格式
        csv_path = self.tmp_root / "edc.csv"
        receipt = export.export_page(edc.page_id, "csv", str(csv_path))
        self.assertTrue(receipt.ok, receipt.message)
        lines = csv_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "E,intensity")
        self.assertEqual(len(lines), 1 + fixture["E"].size)
        self.assertEqual(lines[1].split(",")[1], "1")
        txt_path = self.tmp_root / "edc.txt"
        receipt = export.export_page(edc.page_id, "txt", str(txt_path))
        self.assertTrue(receipt.ok, receipt.message)
        text_lines = txt_path.read_text(encoding="utf-8").splitlines()
        self.assertTrue(any(line.startswith("# data_scope_id") for line in text_lines))
        self.assertTrue(any(line.startswith("# source_t_index") for line in text_lines))
        self.assertIn("\t", text_lines[-1])

        # NaN 处理（泛型曲线 csv/txt：空单元，不写 nan 文本）
        nan_curve = workspace.create_page(
            "builtin:generic_curve", params={
                "base_curve": _curve("n1", "NaN", [0.0, 1.0, 2.0], [1.0, float("nan"), 3.0], curve_kind="builtin:generic_curve")
            },
            title="NaN 曲线", open_view=False, activate=False,
        )
        self.assertTrue(nan_curve.ok, nan_curve.message)
        nan_csv = self.tmp_root / "nan.csv"
        receipt = export.export_page(nan_curve.page_id, "csv", str(nan_csv))
        self.assertTrue(receipt.ok, receipt.message)
        nan_lines = nan_csv.read_text(encoding="utf-8").splitlines()
        self.assertEqual(nan_lines[2], "1,")
        nan_txt = self.tmp_root / "nan.txt"
        receipt = export.export_page(nan_curve.page_id, "txt", str(nan_txt))
        self.assertTrue(receipt.ok, receipt.message)
        self.assertIn("1\t\n", nan_txt.read_text(encoding="utf-8") + "\n")

        # per_curve 比较页：不声明 TXT/CSV；NPZ 完整保留多条曲线（不截断）
        x = fixture["E"]
        comp = workspace.create_page(
            "builtin:curve_comparison_1d", source_id=source_id, parent_page_id=home.page_id,
            params={
                "comparison_kind": "builtin:edc_curve",
                "base_curve": _curve("c1", "A", x, np.ones_like(x)),
                "overlay_curves": [_curve("c2", "B", x, np.full_like(x, 2.0))],
                "x_match_policy": "per_curve",
            },
            title="比较", open_view=False, activate=False,
        )
        self.assertTrue(comp.ok, comp.message)
        comp_formats = set(export.list_formats(comp.page_id))
        self.assertNotIn("csv", comp_formats)
        self.assertNotIn("txt", comp_formats)
        rejected = export.export_page(comp.page_id, "csv", str(self.tmp_root / "comp.csv"))
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.code, ErrorCode.UNSUPPORTED_FORMAT.value)
        comp_npz = self.tmp_root / "comp.npz"
        receipt = export.export_page(comp.page_id, "npz", str(comp_npz))
        self.assertTrue(receipt.ok, receipt.message)
        with np.load(str(comp_npz), allow_pickle=False) as archive:
            self.assertEqual(set(archive.files) >= {"E_1", "intensity_1", "E_2", "intensity_2"}, True)
            np.testing.assert_allclose(archive["intensity_2"], 2.0)

        # 多曲线对数页（索引布局）不给 TXT/CSV；NPZ 两条曲线完整
        log = workspace.create_page(
            "builtin:log_curve", source_id=source_id, parent_page_id=home.page_id,
            params={
                "log_base": "log10",
                "comparison_kind": "builtin:edc_curve",
                "x_match_policy": "per_curve",
                "base_curve": _curve("l1", "A", x, np.ones_like(x)),
                "overlay_curves": [_curve("l2", "B", x, np.full_like(x, 2.0))],
            },
            title="对数", open_view=False, activate=False,
        )
        self.assertTrue(log.ok, log.message)
        log_formats = set(export.list_formats(log.page_id))
        self.assertNotIn("csv", log_formats)
        self.assertNotIn("txt", log_formats)
        log_npz = self.tmp_root / "log.npz"
        receipt = export.export_page(log.page_id, "npz", str(log_npz))
        self.assertTrue(receipt.ok, receipt.message)
        with np.load(str(log_npz), allow_pickle=False) as archive:
            self.assertIn("intensity_1", archive.files)
            self.assertIn("intensity_2", archive.files)
            self.assertEqual(archive["intensity_1"].size, x.size)

        # Energy-DOS：默认标题/文件名 + 时间区间元数据（time_range / time）
        created = _runtime_spectral(self.runtime).create_energy_dos(home.page_id, open_view=False, activate=False)
        self.assertTrue(created.ok, created.message)
        dos_page = workspace.get_page(created.page_id)
        dos_spec = service.dialog_spec(dos_page.page_id)
        self.assertEqual(dos_spec["title"], "Save Energy-DOS result")
        self.assertEqual(dos_spec["default_name"], "energy_dos.mat")
        interval = AxisInterval.from_indices(fixture["scan"], 1, 2, locked=False, axis_key="delay")
        workspace.update_page_params(dos_page.page_id, {"time_interval": interval.as_dict()})
        dos_page = workspace.get_page(dos_page.page_id)
        dos_npz = self.tmp_root / "dos.npz"
        receipt = export.export_page(dos_page.page_id, "npz", str(dos_npz))
        self.assertTrue(receipt.ok, receipt.message)
        with np.load(str(dos_npz), allow_pickle=False) as archive:
            np.testing.assert_allclose(archive["time_range"], fixture["scan"][1:3])
            self.assertIn("data_scope_id", archive.files)
            expected = spectral_provider(self.runtime, "builtin:energy_dos")._build_context(dos_page, data, None)
            np.testing.assert_allclose(archive["intensity"], expected["y_data"], atol=1e-9)
        single = AxisInterval.from_indices(fixture["scan"], 1, 1, locked=True, axis_key="delay")
        workspace.update_page_params(dos_page.page_id, {"time_interval": single.as_dict()})
        dos_page = workspace.get_page(dos_page.page_id)
        dos_single = self.tmp_root / "dos_single.txt"
        receipt = export.export_page(dos_page.page_id, "txt", str(dos_single))
        self.assertTrue(receipt.ok, receipt.message)
        single_lines = dos_single.read_text(encoding="utf-8").splitlines()
        self.assertTrue(any(line.startswith("# time =") for line in single_lines))
        self.assertFalse(any(line.startswith("# time_range") for line in single_lines))

        # G5-018 复制曲线：冻结单页复现或显式降级记录，导出/粘贴不依赖不存在的 recipe_id
        copied = _runtime_spectral(self.runtime).copy_curve(edc.page_id)
        self.assertTrue(copied["ok"], copied)
        clipboard = _runtime_spectral(self.runtime).curve_clipboard
        self.assertIsInstance(clipboard, dict)
        if clipboard.get("recipe_id"):
            self.assertEqual(len(str(clipboard["recipe_id"])), 64)
        else:
            self.assertTrue(clipboard.get("provenance_error"))
            self.assertTrue(str(clipboard.get("source_path") or "").endswith("syn4d.npz"))
            self.assertNotIn("recipe_id", clipboard)

    def test_g5_016_second_derivative_2d_payload_and_tabular(self):
        workspace, data, shell, _ctx, service, runtime = self.boot()
        fixture, source_id = self.load_4d(data)
        home = self.make_home(workspace, source_id)
        result = shell.execute_command("builtin.slicing:slice_three_directions", source_page_id=home.page_id)
        self.assertTrue(result.ok, result)
        axis_page = None
        for item in tuple(result.result or ()):
            candidate = workspace.get_page(item.page_id)
            if int(candidate.provenance["params"].get("axis_index", -1)) == 0:
                axis_page = candidate
                break
        self.assertIsNotNone(axis_page)
        created = _runtime_spectral(self.runtime).create_second_derivative(
            axis_page.page_id, threshold=0.5, open_view=False, activate=False
        )
        self.assertTrue(created.ok, created.message)
        page = workspace.get_page(created.page_id)
        export = _export_proxy(self.runtime)
        spec = service.dialog_spec(page.page_id)
        self.assertEqual(spec["title"], "Save second-derivative result")
        self.assertEqual(spec["default_name"], "second_derivative.mat")
        self.assertEqual(tuple(spec["data_formats"]), ("mat", "npz", "txt", "csv"))
        provider = spectral_provider(self.runtime, "builtin:second_derivative")
        info = provider.derivative_context(page, data, None)
        npz_path = self.tmp_root / "second_derivative.npz"
        receipt = export.export_page(page.page_id, "npz", str(npz_path))
        self.assertTrue(receipt.ok, receipt.message)
        with np.load(str(npz_path), allow_pickle=False) as archive:
            self.assertEqual(
                set(archive.files) >= {"sample", "E", "ky", "derivative_axis", "threshold"}, True
            )
            self.assertNotIn("x", archive.files)
            self.assertEqual(archive["derivative_axis"].tolist(), ["E"])
            self.assertAlmostEqual(float(archive["threshold"]), 0.5)
            self.assertEqual(tuple(archive["sample"].shape), (len(fixture["ky"]), len(fixture["E"])))
            np.testing.assert_allclose(archive["sample"], info["data_xy"], atol=1e-5)
            np.testing.assert_allclose(archive["E"], info["y_values"], atol=1e-6)
            np.testing.assert_allclose(archive["ky"], info["x_values"], atol=1e-6)
            self.assertTrue("source_t_indices" in archive.files or "source_t_index" in archive.files)
        csv_path = self.tmp_root / "second_derivative.csv"
        receipt = export.export_page(page.page_id, "csv", str(csv_path))
        self.assertTrue(receipt.ok, receipt.message)
        lines = csv_path.read_text(encoding="utf-8").splitlines()
        self.assertTrue(lines[0].startswith("ky / E,"), lines[0])
        self.assertEqual(len(lines), 1 + len(fixture["ky"]))
        first = [float(v) for v in lines[1].split(",")]
        np.testing.assert_allclose(first[0], info["x_values"][0], atol=1e-5)
        txt_path = self.tmp_root / "second_derivative.txt"
        receipt = export.export_page(page.page_id, "txt", str(txt_path))
        self.assertTrue(receipt.ok, receipt.message)
        text_lines = txt_path.read_text(encoding="utf-8").splitlines()
        self.assertTrue(text_lines[0].startswith("# rows = ky"))
        self.assertTrue(any(line.startswith("# derivative_axis") for line in text_lines))
        self.assertTrue(any(line.startswith("# threshold") for line in text_lines))
        mat_path = self.tmp_root / "second_derivative.mat"
        receipt = export.export_page(page.page_id, "mat", str(mat_path))
        self.assertTrue(receipt.ok, receipt.message)
        from scipy.io import loadmat

        loaded = loadmat(str(mat_path))
        np.testing.assert_allclose(loaded["sample"], info["data_xy"], atol=1e-5)


def _runtime_spectral(runtime):
    return runtime.active_instance("builtin.spectral_analysis").plugin.runtime


def spectral_provider(runtime, kind):
    return runtime.active_instance("builtin.spectral_analysis").plugin.provider(kind)


def _slicing_provider(runtime, kind):
    plugin = runtime.active_instance("builtin.slicing").plugin
    if kind == "builtin:axis_integral_crop":
        return plugin.axis_crop_provider
    return plugin.axis_provider


def _export_proxy(runtime):
    return runtime.services.lookup(CORE_EXPORT)


if __name__ == "__main__":
    unittest.main()
