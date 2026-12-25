# -*- coding: utf-8 -*-
"""builtin.canvas.state 窄门面与 3D 相机镜头快照回归。

覆盖：
- `builtin.canvas.state` 只暴露已批准的视图/轴/相机状态只读与恢复方法，特权方法
  （attach_view / detach_view / set_view_focused / shutdown / 全局配置修改等）不可达；
- 已批准方法经门面与插件上下文代理仍可工作；
- 3D 相机快照冻结实时 view_angle 与 clipping_range，并经服务/门面只读访问器暴露。
"""
from __future__ import annotations

import os
import sys
import unittest
from dataclasses import replace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5.QtWidgets import QApplication

from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.canvas.state_facade import CANVAS_STATE_SERVICE
from bandscope.builtin.canvas.surfaces import BuiltinSurface3D
from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_WORKSPACE
from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakePageProvider,
    ensure_app,
    install_harness_extension_owners,
    make_page,
    make_volume_snapshot,
)
from tests.support.plugin2_harness import HarnessKernel


class _LensCamera:
    def __init__(self, view_angle=26.5, clipping_range=(0.4, 512.0)):
        self.position = (1.0, 2.0, 3.0)
        self.focal_point = (0.0, 0.0, 0.0)
        self.up = (0.0, 1.0, 0.0)
        self._view_angle = float(view_angle)
        self._clipping_range = tuple(clipping_range)

    def GetParallelProjection(self):  # noqa: N802 - VTK 命名
        return False

    def GetParallelScale(self):  # noqa: N802
        return 1.0

    def GetViewAngle(self):  # noqa: N802
        return self._view_angle

    def GetClippingRange(self):  # noqa: N802
        return self._clipping_range


class _LensPlotter:
    def __init__(self, camera=None):
        self.camera = camera or _LensCamera()
        self.renderer = None


class _LensDataService:
    def capture_view_data(
        self,
        view_id=None,
        page_id=None,
        *,
        scope="displayed_current",
        include_source_transforms=True,
    ):
        return replace(make_volume_snapshot(shape=(5, 4, 3)), page_id=page_id or "p-lens")

    def list_axes(self, source_id=None):
        return ()


class _LensWorkspace:
    def __init__(self):
        self.pages = {}
        self.return_3d_page = None

    def list_views(self):
        return [object()]

    def get_page(self, page_id):
        return self.pages.get(str(page_id))

    def update_page_params(self, page_id, params, *, recompute=True):
        return object()

    def resolve_return_3d_page(self, page_id):
        return self.return_3d_page


class CanvasStateFacadeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.addCleanup(self.kernel.shutdown)
        self.canvas_instance = self.kernel.activate(
            CanvasPlugin(), plugin_id="builtin.canvas"
        )
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.facade = self.kernel.service(CANVAS_STATE_SERVICE)
        self.assertIsNotNone(self.facade)

    def test_facade_is_narrow_and_not_the_canvas_service(self):
        self.assertIsNot(self.facade, self.canvas)
        self.assertEqual(CANVAS_STATE_SERVICE, "builtin.canvas.state")
        expected = {
            "health_check",
            "export_axis_title_state",
            "restore_axis_title_state",
            "apply_three_d_axis_title_texts",
            "export_view_state",
            "restore_view_state",
            "export_view_limits",
            "restore_view_limits",
            "render_quality_config",
            "show_3d_axes",
            "show_view_axes",
            "view_camera_pose",
            "capture_camera_snapshot",
            "view_camera_lens",
            "set_view_camera_pose",
            "viewport_snapshot",
        }
        public = {name for name in dir(self.facade) if not name.startswith("_")}
        self.assertEqual(public, expected)

    def test_privileged_canvas_methods_are_absent_through_service_and_proxy(self):
        privileged = (
            "attach_view",
            "detach_view",
            "set_view_focused",
            "shutdown",
            "set_theme",
            "set_show_3d_axes",
            "set_render_quality_config",
            "activate_tool",
            "deactivate_tool",
            "release_owner",
            "reload_owner_views",
            "acquire_overlay_layer",
            "owner_scope",
            "refresh_view",
            "request_refresh",
        )
        for name in privileged:
            self.assertFalse(hasattr(self.facade, name), name)
        proxy = self.canvas_instance.context.get_service(CANVAS_STATE_SERVICE)
        for name in privileged:
            with self.assertRaises(AttributeError, msg=name):
                getattr(proxy, name)
        with self.assertRaises(AttributeError):
            proxy.attach_view("v-illegal", None, None)
        self.assertEqual(dict(self.canvas._views), {})
        self.assertTrue(self.canvas.health_check())

    def test_approved_state_methods_work_through_facade(self):
        records = [
            {
                "page_id": "p1",
                "view": "3d",
                "axes": ["X", "Y", "E"],
                "texts": {"X": "Kx Custom"},
                "positions": {},
            }
        ]
        self.assertTrue(self.facade.restore_axis_title_state(records, replace=False))
        self.assertTrue(
            self.facade.apply_three_d_axis_title_texts({"Y": "Ky Custom"}, page_id="p1")
        )
        exported = self.facade.export_axis_title_state(["p1"])
        self.assertEqual(len(exported), 1)
        self.assertEqual(exported[0]["texts"]["X"], "Kx Custom")
        self.assertEqual(exported[0]["texts"]["Y"], "Ky Custom")
        self.assertIsInstance(self.facade.show_3d_axes(), bool)
        self.assertIsInstance(self.facade.show_view_axes("missing"), bool)
        quality = self.facade.render_quality_config()
        self.assertTrue(quality is None or isinstance(quality, dict))
        self.assertIsNone(self.facade.export_view_state("missing"))
        self.assertIsNone(self.facade.export_view_limits("missing"))
        self.assertIsNone(self.facade.view_camera_pose("missing"))
        self.assertIsNone(self.facade.capture_camera_snapshot("missing"))
        self.assertIsNone(self.facade.view_camera_lens("missing"))
        self.assertFalse(self.facade.restore_view_state("missing", {}))
        self.assertFalse(self.facade.restore_view_limits("missing", {}))


class CameraLensSnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def test_surface_camera_snapshot_and_lens_expose_live_view_angle_and_clipping(self):
        surface = BuiltinSurface3D(view_id="v-lens-surface")
        self.addCleanup(surface.dispose)
        surface.set_page_context("p-lens")
        surface.native_backend = True
        surface.plotter = _LensPlotter(_LensCamera(26.5, (0.4, 512.0)))
        snapshot = surface.camera_snapshot()
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["view_angle"], 26.5)
        self.assertEqual(tuple(snapshot["clipping_range"]), (0.4, 512.0))
        self.assertEqual(
            surface.camera_lens(),
            {"view_angle": 26.5, "clipping_range": (0.4, 512.0)},
        )

    def test_surface_without_lens_api_keeps_legacy_snapshot_keys(self):
        surface = BuiltinSurface3D(view_id="v-nolens")
        self.addCleanup(surface.dispose)
        surface.set_page_context("p-nolens")

        class _PlainCamera:
            position = (1.0, 2.0, 3.0)
            focal_point = (0.0, 0.0, 0.0)
            up = (0.0, 1.0, 0.0)

        surface.plotter = _LensPlotter(_PlainCamera())
        snapshot = surface.camera_snapshot()
        self.assertIsNotNone(snapshot)
        self.assertNotIn("view_angle", snapshot)
        self.assertNotIn("clipping_range", snapshot)
        self.assertIsNone(surface.camera_lens())

    def test_canvas_service_and_facade_expose_camera_lens_from_attached_view(self):
        kernel = HarnessKernel()
        install_harness_extension_owners(kernel)
        self.addCleanup(kernel.shutdown)
        data = _LensDataService()
        workspace = _LensWorkspace()
        provider = FakePageProvider(
            "probe:lens3d",
            surface_kind="3d",
            model=make_volume_snapshot(shape=(5, 4, 3)),
        )
        kernel.activate(
            ContribPlugin(service_id=CORE_DATA, service_impl=data),
            plugin_id="probe.lens.data",
        )
        kernel.activate(
            ContribPlugin(service_id=CORE_WORKSPACE, service_impl=workspace),
            plugin_id="probe.lens.workspace",
        )
        kernel.activate(
            ContribPlugin(page_types=[provider]), plugin_id="probe.lens.pages"
        )
        kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        canvas = kernel.service(CORE_CANVAS)
        facade = kernel.service(CANVAS_STATE_SERVICE)
        page = make_page("p-lens", "probe:lens3d", "probe.lens.pages", source_id="src-lens")
        workspace.pages[page.page_id] = page
        canvas.attach_view("v-lens", page, None)
        attached = canvas._views["v-lens"]
        self.assertIsInstance(attached.surface, BuiltinSurface3D)
        attached.surface.plotter = _LensPlotter(_LensCamera(31.25, (0.5, 900.0)))
        expected_lens = {"view_angle": 31.25, "clipping_range": (0.5, 900.0)}
        self.assertEqual(canvas.view_camera_lens("v-lens"), expected_lens)
        self.assertEqual(facade.view_camera_lens("v-lens"), expected_lens)
        snapshot = facade.capture_camera_snapshot("v-lens")
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["view_angle"], 31.25)
        self.assertEqual(tuple(snapshot["clipping_range"]), (0.5, 900.0))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
