# -*- coding: utf-8 -*-
"""builtin.canvas 3D 渲染质量：设置存储与渲染会话/定位器两条路径（设置页已移除）。"""
from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from PyQt5.QtWidgets import QWidget

from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.canvas.quality_settings import RENDER_QUALITY_SETTING_KEY
from bandscope.builtin.canvas.service import CanvasService
from bandscope.builtin.canvas.slice_locator_host import SliceLocatorHost
from bandscope.contracts.services import CORE_CANVAS
from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakePageProvider,
    ensure_app,
    install_harness_extension_owners,
    make_map_snapshot,
    make_page,
    make_volume_snapshot,
)
from tests.support.plugin2_harness import HarnessKernel


class _Store:
    def __init__(self, data=None):
        self.data = dict(data or {})

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value


class _Ctx:
    plugin_id = "test.canvas.quality"
    version = "2.0.0"

    def __init__(self, store=None):
        self._store = store if store is not None else _Store()
        self.logger = None
        self.published = []

    def settings_store(self):
        return self._store

    def get_service(self, service_id, *, required=False):
        return None

    def contributions(self, extension_point):
        return ()

    def publish(self, topic, payload):
        self.published.append((topic, dict(payload)))


class CanvasRenderQualitySettingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def test_service_reads_quality_config_from_settings_store_or_none(self):
        ctx = _Ctx(_Store())
        service = CanvasService(ctx)
        self.assertIsNone(service.render_quality_config())
        stored = {"mode": "explicit", "interpolation": "nearest", "resting": "fine"}
        ctx2 = _Ctx(_Store({RENDER_QUALITY_SETTING_KEY: stored}))
        service2 = CanvasService(ctx2)
        self.assertEqual(service2.render_quality_config(), stored)
        # 畸形存档回退缺省。
        ctx3 = _Ctx(_Store({RENDER_QUALITY_SETTING_KEY: {"mode": "bogus"}}))
        self.assertIsNone(CanvasService(ctx3).render_quality_config())
        del service, service2

    def test_canvas_contributes_no_render_quality_settings_page(self):
        """设置窗口不再有「3D 渲染质量」页：画布插件不再贡献任何设置页。"""
        kernel = HarnessKernel()
        install_harness_extension_owners(kernel)
        instance = kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.addCleanup(kernel.shutdown)
        specs = list(instance.context.contributions("ext.settings_pages"))
        self.assertEqual([getattr(item, "page_id", "") for item in specs], [])
        self.assertEqual([getattr(item, "title", "") for item in specs], [])
        # 服务仍按设置存储读取存档质量（缺省保持 None）。
        canvas = kernel.service(CORE_CANVAS)
        self.assertIsNone(canvas.render_quality_config())
        self.assertIsNone(instance.context.settings_store().get(RENDER_QUALITY_SETTING_KEY))

    def test_3d_surface_forwards_quality_config_to_volume_render_session(self):
        kernel = HarnessKernel()
        install_harness_extension_owners(kernel)
        kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.addCleanup(kernel.shutdown)
        canvas = kernel.service(CORE_CANVAS)
        provider = FakePageProvider(
            "probe:vol3d", surface_kind="3d", model=make_volume_snapshot()
        )
        kernel.activate(ContribPlugin(page_types=[provider]), plugin_id="probe.vol3d.quality")
        canvas.attach_view("v3d", make_page("p3d", "probe:vol3d", "probe.vol3d.quality"), QWidget())
        surface = canvas._views["v3d"].surface
        self.assertIsNone(surface._quality_config)
        calls = []

        class _FakeSession:
            def render(self, data, levels, opac_mode, **kwargs):
                calls.append((np.asarray(data).shape, tuple(levels), opac_mode, dict(kwargs)))

        class _FakePlotter:
            camera = None

            def render(self):
                return None

        surface.native_backend = True
        surface.volume_session = _FakeSession()
        surface.plotter = _FakePlotter()
        # 缺省：仍传 quality="exact" 且 quality_config=None（保持既有行为）。
        surface.set_quality_config(None)
        self.assertTrue(calls)
        self.assertEqual(calls[-1][3]["quality"], "exact")
        self.assertIn("quality_config", calls[-1][3])
        self.assertIsNone(calls[-1][3]["quality_config"])
        config = {"mode": "explicit", "interpolation": "nearest", "resting": "fine"}
        canvas.set_render_quality_config(config)
        self.assertEqual(surface._quality_config, config)
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(calls[-1][3]["quality"], "exact")
        self.assertEqual(calls[-1][3]["quality_config"], config)

    def test_configure_volume_quality_receives_both_preview_and_exact_quality_config(self):
        from bandscope.rendering.render_core import VolumeRenderSession

        session = VolumeRenderSession(None)
        session.volume = SimpleNamespace()
        session.plotter = SimpleNamespace()
        config = {"mode": "explicit", "interpolation": "linear", "resting": "standard"}
        with patch(
            "bandscope.rendering.render_core.configure_volume_quality"
        ) as configure:
            session._set_interactive_quality("preview", config)
            self.assertEqual(
                configure.call_args[0][2:4], ("preview", config)
            )
            session._set_interactive_quality("exact", config)
            self.assertEqual(
                configure.call_args[0][2:4], ("exact", config)
            )

    def test_slice_locator_preview_and_exact_paths_receive_quality_config(self):
        parent = QWidget()
        parent.resize(600, 400)
        parent.show()
        self.addCleanup(parent.deleteLater)
        config = {"mode": "explicit", "interpolation": "nearest", "resting": "fine"}
        host = SliceLocatorHost(parent, quality_config=config)
        self.addCleanup(host.shutdown)
        volume = np.ones((5, 6, 7), dtype=np.float32)
        from bandscope.core.axis_interval import AxisSpace

        space = AxisSpace("E", np.linspace(-1.0, 1.0, 7), unit="eV")
        interval = space.as_interval(low=-0.5, up=0.5, locked=False)
        rendered = SimpleNamespace(
            rgba=np.zeros((148, 148, 4), dtype=np.uint8), projection=None,
            residual=0.0, fallback_deviation=0.0,
        )
        with patch(
            "bandscope.builtin.canvas.slice_locator_host.render_mini_volume",
            return_value=rendered,
        ) as render:
            self.assertTrue(
                host.sync_scene(
                    page_id="p1", axis=2, space=space, interval=interval,
                    volume=volume, display=((0, 50, 100), "viridis", "mean"),
                    exact=True, size_px=(64, 64),
                )
            )
            self.assertEqual(render.call_args.kwargs["quality_config"], config)
            host._last_render = time.monotonic() - 10.0
            self.assertTrue(
                host.sync_scene(
                    page_id="p1", axis=2, space=space, interval=interval,
                    volume=volume, display=((0, 50, 100), "viridis", "mean"),
                    exact=False, size_px=(64, 64), data_key="new-key",
                )
            )
            self.assertEqual(render.call_count, 2)
            self.assertEqual(render.call_args.kwargs["quality_config"], config)
        host.set_quality_config(None)
        self.assertIsNone(host._quality_config)

    def test_2d_surface_receives_quality_config_via_locator_host(self):
        kernel = HarnessKernel()
        install_harness_extension_owners(kernel)
        kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.addCleanup(kernel.shutdown)
        canvas = kernel.service(CORE_CANVAS)
        provider = FakePageProvider(
            "probe:map2d", surface_kind="2d", model=make_map_snapshot()
        )
        kernel.activate(ContribPlugin(page_types=[provider]), plugin_id="probe.map2d.quality")
        canvas.attach_view("v2d", make_page("p2d", "probe:map2d", "probe.map2d.quality"), QWidget())
        surface = canvas._views["v2d"].surface
        config = {"mode": "explicit", "interpolation": "linear", "resting": "standard"}
        canvas.set_render_quality_config(config)
        self.assertEqual(surface._slice_locator_host._quality_config, config)


if __name__ == "__main__":
    unittest.main()
