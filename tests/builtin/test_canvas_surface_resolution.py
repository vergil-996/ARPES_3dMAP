# -*- coding: utf-8 -*-
"""画布按页解析渲染面回归（G5-014）：3D 二阶导页挂载 3D 渲染面。

覆盖：
- 可选提供者成员 surface_kind_for(page) 优先于静态 surface_kind；
- 未实现该成员的既有页型按页面参数（source_view / 冻结快照 view == "3d"）回退；
- 2D 二阶导页与既有页型行为保持不变；
- 真实能谱分析插件创建的 3D / 2D 二阶导页在离屏画布上分别挂载 3D / 2D 渲染面。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from PyQt5.QtWidgets import QApplication

from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.canvas.surfaces import BuiltinSurface2D, BuiltinSurface3D
from bandscope.contracts.data import DataKind
from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_SHELL, CORE_WORKSPACE
from bandscope.kernel.lifecycle import KernelRuntime
from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakePageProvider,
    ensure_app,
    install_harness_extension_owners,
    make_curve_snapshot,
    make_map_snapshot,
    make_page,
    make_volume_snapshot,
)
from tests.integration._v2_slice_support import write_synthetic_4d
from tests.support.plugin2_harness import HarnessKernel


def _declared_page(page_id, page_kind, owner_plugin_id, params):
    page = make_page(page_id, page_kind, owner_plugin_id)
    return replace(page, provenance={"params": dict(params or {})})


class SurfaceKindResolutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.addCleanup(self.kernel.shutdown)

    def _attach(self, plugin_id, provider, pages):
        self.kernel.activate(ContribPlugin(page_types=[provider]), plugin_id=plugin_id)
        for view_id, page in pages:
            self.canvas.attach_view(view_id, page, None)
        return [self.canvas._views[view_id] for view_id, _page in pages]

    def test_surface_kind_for_hook_overrides_static_kind_per_page(self):
        provider = FakePageProvider(
            "probe:dynamic",
            surface_kind="2d",
            model_factory=lambda page: (
                make_volume_snapshot(shape=(5, 4, 3))
                if page.page_id == "p-3d"
                else make_map_snapshot()
            ),
        )
        provider.surface_kind_for = lambda page: "3d" if page.page_id == "p-3d" else "2d"
        pages = [
            ("v-hook-3d", _declared_page("p-3d", "probe:dynamic", "probe.hook", {})),
            ("v-hook-2d", _declared_page("p-2d", "probe:dynamic", "probe.hook", {})),
        ]
        attached_3d, attached_2d = self._attach("probe.hook", provider, pages)
        self.assertIsInstance(attached_3d.surface, BuiltinSurface3D)
        self.assertEqual(attached_3d.controller.surface_kind, "3d")
        self.assertIsNone(attached_3d.render_error)
        self.assertIs(attached_3d.surface._snapshot.kind, DataKind.VOLUME_3D)
        self.assertEqual(tuple(attached_3d.surface._snapshot.array.shape), (5, 4, 3))

        self.assertIsInstance(attached_2d.surface, BuiltinSurface2D)
        self.assertEqual(attached_2d.controller.surface_kind, "2d")
        self.assertIsNone(attached_2d.render_error)
        self.assertIs(attached_2d.surface._snapshot.kind, DataKind.MAP_2D)

    def test_surface_kind_for_hook_can_downgrade_static_3d_provider(self):
        provider = FakePageProvider(
            "probe:dynamic3d",
            surface_kind="3d",
            model=make_map_snapshot(),
        )
        provider.surface_kind_for = lambda page: "2d"
        page = _declared_page("p-downgrade", "probe:dynamic3d", "probe.hook3d", {})
        (attached,) = self._attach("probe.hook3d", provider, [("v-hook-down", page)])
        self.assertIsInstance(attached.surface, BuiltinSurface2D)
        self.assertEqual(attached.controller.surface_kind, "2d")
        self.assertIsNone(attached.render_error)

    def test_declared_3d_second_derivative_mounts_3d_surface_without_provider_hook(self):
        volume = make_volume_snapshot(shape=(6, 5, 4))
        provider = FakePageProvider(
            "builtin:second_derivative",
            surface_kind="2d",
            model=volume,
        )
        page = _declared_page(
            "p-deriv-3d",
            "builtin:second_derivative",
            "probe.deriv",
            {
                "source_view": "3d",
                "derivative_axis": "E",
                "derivative_snapshot": {"view": "3d", "data": []},
            },
        )
        (attached,) = self._attach("probe.deriv", provider, [("v-deriv-3d", page)])
        self.assertIsInstance(attached.surface, BuiltinSurface3D)
        self.assertEqual(attached.controller.surface_kind, "3d")
        self.assertEqual(attached.surface_kind, "3d")
        self.assertIsNone(attached.render_error)
        self.assertIsNone(attached.controller.render_error)
        self.assertIs(attached.surface._snapshot.kind, DataKind.VOLUME_3D)
        self.assertEqual(tuple(attached.surface._snapshot.array.shape), (6, 5, 4))
        np.testing.assert_allclose(attached.surface._snapshot.array, volume.array)
        self.assertIs(self.canvas.capture_view_snapshot("v-deriv-3d").kind, DataKind.VOLUME_3D)
        # 几何已装载该体积，可进行 3D 射线采样。
        ray = self.canvas.pick_3d_ray("v-deriv-3d", 400.0, 300.0)
        profile = self.canvas.sample_volume_along_ray("v-deriv-3d", ray, samples=5)
        self.assertEqual(profile.sample_count, 5)

    def test_declared_2d_second_derivative_stays_2d(self):
        provider = FakePageProvider(
            "builtin:second_derivative",
            surface_kind="2d",
            model=make_map_snapshot(),
        )
        page = _declared_page(
            "p-deriv-2d",
            "builtin:second_derivative",
            "probe.deriv2d",
            {
                "source_view": "2d",
                "derivative_axis": "E",
                "derivative_snapshot": {"data": [[1.0, 2.0]], "x": [0.0], "y": [0.0, 1.0]},
            },
        )
        (attached,) = self._attach("probe.deriv2d", provider, [("v-deriv-2d", page)])
        self.assertIsInstance(attached.surface, BuiltinSurface2D)
        self.assertEqual(attached.controller.surface_kind, "2d")
        self.assertEqual(attached.surface_kind, "2d")
        self.assertIsNone(attached.render_error)
        self.assertIs(attached.surface._snapshot.kind, DataKind.MAP_2D)
        self.assertIsNotNone(attached.surface.slice_locator)

    def test_provider_without_new_member_keeps_old_behaviour(self):
        providers = [
            FakePageProvider("probe:plain2d", surface_kind="2d", model=make_map_snapshot()),
            FakePageProvider("probe:plain3d", surface_kind="3d", model=make_volume_snapshot()),
            FakePageProvider("probe:plain1d", surface_kind="1d", model=make_curve_snapshot()),
        ]
        self.kernel.activate(
            ContribPlugin(page_types=providers), plugin_id="probe.plain"
        )
        cases = [
            ("v-plain-2d", "p-plain-2d", "probe:plain2d", {"frame_index": 0}),
            ("v-plain-3d", "p-plain-3d", "probe:plain3d", {"camera_pose": {}}),
            ("v-plain-1d", "p-plain-1d", "probe:plain1d", {}),
        ]
        for view_id, page_id, kind, params in cases:
            self.canvas.attach_view(
                view_id, _declared_page(page_id, kind, "probe.plain", params), None
            )
        plain_2d = self.canvas._views["v-plain-2d"]
        plain_3d = self.canvas._views["v-plain-3d"]
        plain_1d = self.canvas._views["v-plain-1d"]
        self.assertIsInstance(plain_2d.surface, BuiltinSurface2D)
        self.assertEqual(plain_2d.controller.surface_kind, "2d")
        self.assertIs(plain_2d.surface._snapshot.kind, DataKind.MAP_2D)
        self.assertIsInstance(plain_3d.surface, BuiltinSurface3D)
        self.assertEqual(plain_3d.controller.surface_kind, "3d")
        self.assertIsInstance(plain_1d.surface, BuiltinSurface2D)
        self.assertEqual(plain_1d.controller.surface_kind, "1d")
        self.assertIsNone(plain_2d.render_error)
        self.assertIsNone(plain_3d.render_error)
        self.assertIsNone(plain_1d.render_error)

    def test_static_3d_provider_is_not_downgraded_by_page_view_param(self):
        provider = FakePageProvider("probe:locked3d", surface_kind="3d", model=make_volume_snapshot())
        page = _declared_page(
            "p-locked3d", "probe:locked3d", "probe.locked3d", {"source_view": "2d"}
        )
        attached = self._attach("probe.locked3d", provider, [("v-locked3d", page)])[0]
        self.assertIsInstance(attached.surface, BuiltinSurface3D)
        self.assertEqual(attached.controller.surface_kind, "3d")
        self.assertIsNone(attached.render_error)

    def test_hook_returning_none_or_raising_falls_back_to_static_surface_kind(self):
        provider_none = FakePageProvider("probe:fallback", surface_kind="2d", model=make_map_snapshot())
        provider_none.surface_kind_for = lambda page: None
        page_none = _declared_page("p-fallback", "probe:fallback", "probe.fallback", {})
        provider_raise = FakePageProvider("probe:broken", surface_kind="2d", model=make_map_snapshot())

        def _raise(_page):
            raise RuntimeError("probe surface_kind_for failure")

        provider_raise.surface_kind_for = _raise
        page_raise = _declared_page("p-broken", "probe:broken", "probe.fallback", {})
        self.kernel.activate(
            ContribPlugin(page_types=[provider_none]), plugin_id="probe.fallback"
        )
        self.kernel.activate(
            ContribPlugin(page_types=[provider_raise]), plugin_id="probe.fallback2"
        )
        self.canvas.attach_view("v-fallback-none", page_none, None)
        with self.assertLogs(level="ERROR"):
            self.canvas.attach_view("v-fallback-raise", page_raise, None)
        attached_none = self.canvas._views["v-fallback-none"]
        attached_raise = self.canvas._views["v-fallback-raise"]
        for attached in (attached_none, attached_raise):
            self.assertIsInstance(attached.surface, BuiltinSurface2D)
            self.assertEqual(attached.controller.surface_kind, "2d")
            self.assertIsNone(attached.render_error)
            self.assertIs(attached.surface._snapshot.kind, DataKind.MAP_2D)


class RealSecondDerivativeSurfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-canvas-deriv-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        self._tmp.cleanup()

    def _boot(self):
        data_root = self.tmp_root / "data"
        settings = data_root / "settings"
        settings.mkdir(parents=True, exist_ok=True)
        (settings / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(self.tmp_root / "derived")}), encoding="utf-8"
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        instance = runtime.active_instance("builtin.spectral_analysis")
        self.assertIsNotNone(instance)
        self.plugin = instance.plugin
        self.workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.data = runtime.services.lookup(CORE_DATA)
        self.shell = runtime.services.lookup(CORE_SHELL)
        self.canvas = runtime.services.lookup(CORE_CANVAS)

    def test_real_3d_and_2d_second_derivative_pages_mount_matching_surfaces(self):
        self._boot()
        fixture = write_synthetic_4d(self.tmp_root / "s4d.npz")
        loaded = self.data.load_source(str(fixture["path"]), display_name="合成 4D")
        self.assertTrue(loaded.ok, loaded.message)
        home_receipt = self.workspace.create_page(
            "builtin:home",
            source_id=loaded.source_id,
            params={"frame_index": 0},
            title="主页",
            open_view=False,
            activate=False,
        )
        self.assertTrue(home_receipt.ok, home_receipt.message)
        home_id = home_receipt.page_id

        # 3D 主页 -> 3D 二阶导页：挂载 3D 渲染面并呈现 VOLUME_3D 快照。
        deriv3d = self.plugin.runtime.create_second_derivative(
            home_id, derivative_axis="E", open_view=False, activate=False
        )
        self.assertTrue(deriv3d.ok, deriv3d.message)
        page3d = self.workspace.get_page(deriv3d.page_id)
        self.assertEqual(page3d.provenance["params"].get("source_view"), "3d")
        self.canvas.attach_view("v-real-deriv-3d", page3d, None)
        attached3d = self.canvas._views["v-real-deriv-3d"]
        self.assertIsInstance(attached3d.surface, BuiltinSurface3D)
        self.assertEqual(attached3d.controller.surface_kind, "3d")
        self.assertEqual(attached3d.surface_kind, "3d")
        self.assertIsNone(attached3d.render_error)
        self.assertIsNone(attached3d.controller.render_error)
        snapshot3d = self.canvas.capture_view_snapshot("v-real-deriv-3d")
        self.assertIsNotNone(snapshot3d)
        self.assertIs(snapshot3d.kind, DataKind.VOLUME_3D)
        self.assertEqual(tuple(snapshot3d.array.shape), tuple(fixture["data"].shape[:3]))
        self.assertEqual([axis.role for axis in snapshot3d.axes[:3]], ["X", "Y", "E"])

        # 3D 主页切二维（轴积分）-> 2D 二阶导页：仍挂载 2D 渲染面并呈现 MAP_2D 快照。
        sliced = self.shell.execute_command(
            "builtin.slicing:slice_three_directions", source_page_id=home_id
        )
        self.assertTrue(sliced.ok, sliced.message)
        target2d = None
        for item in tuple(sliced.result or ()):
            candidate = self.workspace.get_page(item.page_id)
            if int(candidate.provenance["params"].get("axis_index", -1)) in (0, 1):
                target2d = candidate
                break
        self.assertIsNotNone(target2d)
        deriv2d = self.plugin.runtime.create_second_derivative(
            target2d.page_id, open_view=False, activate=False
        )
        self.assertTrue(deriv2d.ok, deriv2d.message)
        page2d = self.workspace.get_page(deriv2d.page_id)
        self.assertEqual(page2d.provenance["params"].get("source_view"), "2d")
        self.canvas.attach_view("v-real-deriv-2d", page2d, None)
        attached2d = self.canvas._views["v-real-deriv-2d"]
        self.assertIsInstance(attached2d.surface, BuiltinSurface2D)
        self.assertEqual(attached2d.controller.surface_kind, "2d")
        self.assertEqual(attached2d.surface_kind, "2d")
        self.assertIsNone(attached2d.render_error)
        self.assertIsNone(attached2d.controller.render_error)
        snapshot2d = self.canvas.capture_view_snapshot("v-real-deriv-2d")
        self.assertIsNotNone(snapshot2d)
        self.assertIs(snapshot2d.kind, DataKind.MAP_2D)
        self.assertGreater(int(np.asarray(snapshot2d.array).size), 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
