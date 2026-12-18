"""v1.28.0 绘制比例在真实数据、切片、画布和出版快照之间的传递。"""
from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
from matplotlib.backend_bases import MouseEvent

from bandscope.builtin.canvas.geometry3d import Camera3D
from bandscope.builtin.export import blender, publication_state
from bandscope.contracts.canvas import ImageOverlay2D
from bandscope.contracts.services import EXT_EXPORTERS
from bandscope.exporting import publication_renderers
from bandscope.exporting.blender_scene import prepare_blender_scene
from bandscope.rendering.drawing_geometry import display_map
from tests.integration._parity_flow_support import (
    boot_flow_runtime, ensure_app, load_source_via_command, make_home,
    wait_until, wait_view_snapshot, write_npz,
)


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


class DrawingRatioRenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        root = tempfile.TemporaryDirectory(prefix="bandscope-ratio-")
        self.addCleanup(root.cleanup)
        self.runtime, booted = boot_flow_runtime(Path(root.name))
        self.addCleanup(self.runtime.shutdown)
        self.assertTrue(booted.ok, booted)
        self.canvas = self.runtime.services.lookup("core.canvas")
        self.data = self.runtime.services.lookup("core.data")
        self.workspace = self.runtime.services.lookup("core.workspace")
        self.volume = np.arange(9 * 5 * 7, dtype=np.float32).reshape(9, 5, 7) + 1
        path = write_npz(
            Path(root.name) / "axes.npz", data=self.volume,
            kx=np.linspace(-2, 2, 9), ky=np.linspace(1, -1, 5), energy=np.linspace(-3, 3, 7),
        )
        self.sid = load_source_via_command(self.runtime, path, auto_open=False)
        self.home = make_home(self.workspace, self.sid, params={})
        self.snapshot, self.volume_surface, _ = wait_view_snapshot(self.canvas, self.home.page_id)
        self.assertIsNotNone(self.snapshot)

    def slice(self, axis, **extra):
        opened = self.workspace.create_page(
            "builtin:axis_integral_crop" if extra else "builtin:axis_integral",
            source_id=self.sid, parent_page_id=self.home.page_id,
            params={"axis_index": axis, "low": 1, "up": 2,
                    "source_page_id": self.home.page_id, **extra},
            open_view=True, activate=True,
        )
        self.assertTrue(opened.ok, opened)
        snapshot, surface, _ = wait_view_snapshot(self.canvas, opened.page_id)
        self.assertIsNotNone(snapshot)
        return self.workspace.get_page(opened.page_id), snapshot, surface

    def change_ratio(self, x, y, e):
        result = self.runtime.services.lookup("core.shell").execute_command(
            "builtin.data.set_drawing_ratio", source_id=self.sid, ratio={"x": x, "y": y, "e": e}
        )
        self.assertTrue(result.ok, result)
        self.assertTrue(result.result.ok, result.result)

    def assert_box(self, surface, expected):
        surface.canvas.draw()
        box = surface.ax.get_window_extent()
        self.assertAlmostEqual(box.height / box.width, expected)

    def test_all_planes_keep_physical_units_through_refresh_overlay_and_publication(self):
        # X、Y 同单位，E 的默认长度是两者平均。采样数不决定绘制长度。
        np.testing.assert_allclose(self.volume_surface.geometry.render_span, (200, 100, 150))
        planes = []
        for axis, ratio, physical in ((2, 0.5, 1), (1, 0.75, 0.5), (0, 1.5, 0.5)):
            page, snapshot, surface = self.slice(axis)
            self.assert_box(surface, ratio)
            np.testing.assert_array_equal(snapshot.array, self.volume.take([1, 2], axis).sum(axis).T)
            frozen = publication_state.publication_snapshot_from_data(page, snapshot, data_service=self.data)
            self.assertAlmostEqual(frozen.payload["aspect"], physical)
            np.testing.assert_array_equal(frozen.payload["image"], snapshot.array)
            planes.append(surface)
        self.change_ratio(2, 0.5, 1)
        self.assertTrue(wait_until(lambda: all(s.drawing_lengths == (400, 50, 150) for s in planes)))
        for surface, ratio in zip(planes, (0.125, 0.375, 3.0)):
            self.assertEqual(surface.ensure_slice_locator_host()._drawing_lengths_value(), (400, 50, 150))
            surface.restore_view_state({"e_flipped": True})
            surface.set_overlay_items([ImageOverlay2D("overlay", np.ones((2, 3)), (-1, 1, -1, 1))])
            self.assert_box(surface, ratio)
        np.testing.assert_allclose(self.volume_surface.geometry.render_span, (400, 50, 150))
        self.change_ratio(1, 1, 1)
        self.assertTrue(wait_until(lambda: all(s.drawing_lengths == (200, 100, 150) for s in planes)))
        self.assert_box(planes[0], 0.5)

    def test_descending_axis_labels_tooltip_and_frozen_extent_follow_display_direction(self):
        page, snapshot, surface = self.slice(2)
        surface.set_focused(True)
        self.assert_box(surface, 0.5)
        frozen = publication_state.publication_snapshot_from_data(page, snapshot, data_service=self.data)
        self.assertEqual(frozen.payload["extent"], (-2, 2, 1, -1))
        for axis, start, end in ((surface.ax.xaxis, -2, 2), (surface.ax.yaxis, 1, -1)):
            ticks = axis.get_majorticklocs()
            self.assertGreater(len(ticks), 1)
            for tick in ticks:
                self.assertAlmostEqual(float(axis.get_major_formatter()(tick)), start + tick * (end - start))
        px, py = surface.ax.transData.transform((0.25, 0.75))
        surface._tooltip._on_motion(MouseEvent("motion_notify_event", surface.canvas, px, py))
        text = surface._tooltip.annotation.get_text()
        self.assertIn(": -1\n", text)
        self.assertTrue(text.endswith(": -0.5"), text)
        page, snapshot, surface = self.slice(1, e_flipped=True)
        self.assert_box(surface, 0.75)
        self.assertEqual(float(surface.ax.yaxis.get_major_formatter()(0.0)), 3)
        frozen = publication_state.publication_snapshot_from_data(page, snapshot, data_service=self.data)
        self.assertEqual(frozen.payload["extent"], (-2, 2, 3, -3))
        np.testing.assert_array_equal(frozen.payload["image"], snapshot.array[::-1])

    def test_cropped_domains_keep_full_spacing_and_match_projected_picks(self):
        page, snapshot, surface = self.slice(
            2, crop_rect={"x_low": 1, "x_up": 5, "y_low": 1, "y_up": 4}
        )
        self.assertEqual(snapshot.array.shape, (4, 5))
        self.assert_box(surface, 0.75)
        frozen = publication_state.publication_snapshot_from_data(page, snapshot, data_service=self.data)
        self.assertAlmostEqual(frozen.payload["aspect"], 1.0)
        bounds = (1, 5, 1, 4, 0, 5)
        cropped = make_home(self.workspace, self.sid, params={
            "crop_regions": [{"view": "3d", "axes": ("X", "Y", "E"),
                              "bounds": (-1.5, 0.5, -1.0, 0.5, -3, 2), "operation": "crop"}]
        })
        volume, rendered, _ = wait_view_snapshot(self.canvas, cropped.page_id)
        self.assertEqual(tuple(volume.metadata["crop_bounds"]), bounds)
        geometry = rendered.geometry
        np.testing.assert_allclose(geometry.render_center, (75, 62.5, 62.5))
        np.testing.assert_allclose(geometry.render_span, (100, 75, 125))
        geometry.set_camera(Camera3D(position=(0, 0, 3), up=(0, 1, 0), projection="orthographic"))
        start = np.asarray(rendered.map_world_to_display((-0.5, -0.5, 0)))
        end = np.asarray(rendered.map_world_to_display((0.5, 0.5, 0)))
        self.assertAlmostEqual(abs((end[1] - start[1]) / (end[0] - start[0])), 0.75)
        screen = rendered.map_world_to_display((0.25, -0.25, 0.5))
        np.testing.assert_allclose(rendered.pick_ray(screen).entry_world, (0.25, -0.25, 0.5))
        ctx = SimpleNamespace(get_service=lambda key, **kw: self.runtime.services.lookup(key))
        frozen = blender.publication_snapshot_from_data(self.workspace.get_page(cropped.page_id), volume, ctx=ctx)
        np.testing.assert_allclose(frozen.payload["spacing"], (25, 25, 25))

    def test_ratio_change_preserves_camera_orientation_and_scales_orthographic_zoom_once(self):
        import pyvista as pv

        surface = self.volume_surface
        camera = pv.Camera()
        plotter = SimpleNamespace(camera=camera, render=Mock())
        session = SimpleNamespace(render=Mock())
        with patch.multiple(surface, native_backend=True, plotter=plotter, volume_session=session):
            surface.set_snapshot(self.snapshot)
            camera.focal_point = (100, 50, 75)
            camera.position = (200, -150, 275)
            camera.up = (0, 1, 1)
            camera.SetParallelProjection(True)
            camera.SetParallelScale(130)
            surface._on_native_camera_interaction()
            self.change_ratio(2, 0.5, 1)
            self.assertTrue(wait_until(lambda: surface._last_drawing_lengths == (400, 50, 150)))
            scale = np.linalg.norm((400, 50, 150)) / np.linalg.norm((200, 100, 150))
            center = np.array([200, 25, 75])
            for _ in range(2):
                np.testing.assert_allclose(camera.focal_point, center)
                np.testing.assert_allclose(camera.position, center + np.array([100, -200, 200]) * scale)
                self.assertAlmostEqual(camera.GetParallelScale(), 130 * scale)
                np.testing.assert_allclose(session.render.call_args.kwargs["spacing"], (50, 12.5, 25))
                surface.set_snapshot(self.snapshot)

    def test_raw_slice_and_mask_are_transposed_only_at_the_image_boundary(self):
        page, snapshot, surface = self.slice(2)
        raw = replace(snapshot, array=snapshot.array.T, mask=snapshot.array.T > 500,
                      metadata={"slice": {"axis": 2}, "axes_roles": ("X", "Y")})
        image = display_map(raw)
        self.assertIs(display_map(image), image)
        self.assertEqual(raw.array.shape, (9, 5))
        np.testing.assert_array_equal(image.mask, snapshot.array > 500)
        np.testing.assert_array_equal(image.array, snapshot.array)
        frozen = publication_state.publication_snapshot_from_data(page, raw, data_service=self.data)
        np.testing.assert_array_equal(frozen.payload["image"], snapshot.array)
        surface.render_map_arrays(
            image.array, image.axes[0].values, image.axes[1].values,
            rgba=np.ones((5, 9, 4)), metadata={"drawing_aspect": 1.0},
        )
        self.assert_box(surface, 0.5)

    def test_generic_publication_exporter_writes_figure_from_the_same_frozen_state(self):
        page, _snapshot, _surface = self.slice(
            2, crop_rect={"x_low": 1, "x_up": 5, "y_low": 1, "y_up": 4}
        )
        self.change_ratio(2, 0.5, 1)
        export = self.runtime.services.lookup("core.export")
        exporter = next(
            item for item in tuple(self.runtime.extensions.contributions(EXT_EXPORTERS))
            if getattr(item, "exporter_id", "") == "builtin.export.publication"
        )
        data = export.capture_page_snapshot(page.page_id)
        root = tempfile.TemporaryDirectory(prefix="bandscope-ratio-export-")
        self.addCleanup(root.cleanup)
        target = Path(root.name) / "generic-2d.png"
        captured = {}
        real_render = publication_renderers.render_snapshot

        def spy(snapshot, style, overrides, options, *args, **kwargs):
            captured["snapshot"] = snapshot
            return real_render(snapshot, style, overrides, options, *args, **kwargs)

        with patch.object(publication_renderers, "render_snapshot", spy):
            receipt = exporter.export(page, "png", data, str(target))
        self.assertTrue(receipt.ok, receipt)
        self.assertEqual(receipt.path, str(target))
        self.assertEqual(target.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        frozen = captured["snapshot"]
        reference = export.capture_publication_snapshot(page.page_id)
        self.assertEqual((frozen.view, frozen.view_family), ("2d", "2d"))
        self.assertEqual(frozen.payload["image"].shape, (4, 5))
        # 裁剪范围 + 倒序轴：X 取 kx[1..5]，Y 取 ky[1..4]（降序）。
        self.assertEqual(tuple(frozen.payload["extent"]), (-1.5, 0.5, 0.5, -1.0))
        # 非默认倍率：纵轴每单位 50/2 ÷ 横轴每单位 400/4 = 0.25。
        self.assertAlmostEqual(frozen.payload["aspect"], 0.25)
        self.assertEqual(tuple(frozen.payload["extent"]), tuple(reference.payload["extent"]))
        self.assertAlmostEqual(frozen.payload["aspect"], reference.payload["aspect"])
        np.testing.assert_array_equal(frozen.payload["image"], reference.payload["image"])

    def test_blender_snapshot_keeps_absolute_crop_bounds_full_domain_and_recipe(self):
        cropped = make_home(self.workspace, self.sid, params={
            "crop_regions": [{"view": "3d", "axes": ("X", "Y", "E"),
                              "bounds": (-1.5, 0.5, -1.0, 0.5, -3, 2), "operation": "crop"}]
        })
        volume, _rendered, _ = wait_view_snapshot(self.canvas, cropped.page_id)
        page = self.workspace.get_page(cropped.page_id)
        ctx = SimpleNamespace(get_service=lambda key, **kw: self.runtime.services.lookup(key))
        generic = publication_state.publication_snapshot_from_data(
            page, volume, data_service=self.data, ctx=ctx, workspace=self.workspace)
        adapted = blender.publication_snapshot_from_data(page, volume, ctx=ctx)
        # 1.x 口径：Blender 工程与出版图是同一份冻结快照（绝对裁剪边界 + 完整域）。
        self.assertEqual(tuple(adapted.payload["data_bounds"]), (1, 5, 1, 4, 0, 5))
        self.assertEqual(tuple(adapted.payload["full_shape"]), (9, 5, 7))
        self.assertEqual(tuple(np.asarray(adapted.payload["volume"]).shape), (5, 4, 6))
        self.assertEqual(
            tuple(adapted.payload["data_bounds"]), tuple(generic.payload["data_bounds"]))
        self.assertEqual(
            tuple(adapted.payload["full_shape"]), tuple(generic.payload["full_shape"]))
        for role in ("X", "Y", "E"):
            np.testing.assert_array_equal(adapted.coords[role], generic.coords[role])
        self.assertEqual(adapted.camera.get("camera_source"), generic.camera.get("camera_source"))
        np.testing.assert_allclose(adapted.camera["focal_point"], generic.camera["focal_point"])
        np.testing.assert_allclose(adapted.camera["position"], generic.camera["position"])
        self.assertEqual(adapted.recipe_error, "")
        self.assertEqual(adapted.view_recipe["schema_version"], 8)
        self.assertEqual(adapted.view_recipe["extra"]["target_page_id"], cropped.page_id)
        # 场景库按绝对边界摆放体数据：裁剪页不在原点。
        generic_scene = prepare_blender_scene(generic)
        adapted_scene = prepare_blender_scene(adapted)
        np.testing.assert_allclose(adapted_scene.display_origin, generic_scene.display_origin)
        np.testing.assert_allclose(adapted_scene.blender_origin, generic_scene.blender_origin)
        np.testing.assert_allclose(adapted_scene.display_origin, (25.0, 25.0, 0.0))
        self.assertEqual(
            adapted_scene.metadata()["display_mapping"]["roi_absolute_start"], [1, 1, 0])

    def test_blender_snapshot_freezes_the_same_live_camera_as_publication(self):
        cropped = make_home(self.workspace, self.sid, params={
            "crop_regions": [{"view": "3d", "axes": ("X", "Y", "E"),
                              "bounds": (-1.5, 0.5, -1.0, 0.5, -3, 2), "operation": "crop"}]
        })
        volume, rendered, _view_id = wait_view_snapshot(self.canvas, cropped.page_id)
        page = self.workspace.get_page(cropped.page_id)
        # 实时相机：Blender 快照与出版图必须冻结同一台相机（1.x 用 _capture_camera）。
        rendered.plotter = _LiveLensPlotter(_LiveLensCamera(
            position=(200.0, -150.0, 275.0),
            focal_point=(75.0, 62.5, 62.5),
            up=(0.0, 1.0, 1.0),
            view_angle=26.5,
            clipping_range=(0.4, 512.0),
        ))
        ctx = SimpleNamespace(get_service=lambda key, **kw: self.runtime.services.lookup(key))
        generic = publication_state.publication_snapshot_from_data(
            page, volume, data_service=self.data, ctx=ctx, workspace=self.workspace)
        adapted = blender.publication_snapshot_from_data(page, volume, ctx=ctx)
        for snapshot in (generic, adapted):
            self.assertEqual(snapshot.camera.get("camera_source"), "live")
            self.assertEqual(snapshot.camera.get("lens_source"), "live")
            self.assertEqual(snapshot.camera["view_angle"], 26.5)
            self.assertEqual(tuple(snapshot.camera["clipping_range"]), (0.4, 512.0))
        np.testing.assert_allclose(adapted.camera["position"], (200.0, -150.0, 275.0))
        np.testing.assert_allclose(adapted.camera["focal_point"], (75.0, 62.5, 62.5))
        np.testing.assert_allclose(adapted.camera["position"], generic.camera["position"])
        np.testing.assert_allclose(adapted.camera["focal_point"], generic.camera["focal_point"])
        np.testing.assert_allclose(adapted.camera["view_up"], generic.camera["view_up"])
        self.assertEqual(adapted.camera.get("pose"), generic.camera.get("pose"))
