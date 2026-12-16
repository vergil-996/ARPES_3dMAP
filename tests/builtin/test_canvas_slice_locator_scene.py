# -*- coding: utf-8 -*-
"""画布经可选协议 slice_locator_scene 驱动 SliceLocatorHost（假提供者）。"""
from __future__ import annotations

import unittest

import numpy as np
from PyQt5.QtWidgets import QWidget

from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.contracts.services import CORE_CANVAS
from bandscope.core.axis_interval import AxisSpace
from bandscope.core.slice_locator_scene import SliceLocatorScene
from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakePageProvider,
    ensure_app,
    install_harness_extension_owners,
    make_map_snapshot,
    make_page,
)
from tests.support.plugin2_harness import HarnessKernel


def _make_scene(page_id, *, axis=2, low=-0.5, up=0.5):
    volume = np.zeros((6, 7, 8), dtype=np.float32)
    volume[1:4, 1:5, 2:6] = 1.0
    space = AxisSpace("E", np.linspace(-1.0, 1.0, 8), unit="eV")
    interval = space.as_interval(low=low, up=up, locked=False)
    return SliceLocatorScene(
        page_id=page_id,
        axis=axis,
        space=space,
        interval=interval,
        volume=volume,
        display=((0.0, 0.5, 1.0), "viridis", "mean"),
        include_zero=False,
        flip_desired=False,
        exact=True,
        data_key="probe-key",
    )


class CanvasSliceLocatorSceneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.canvas_instance = self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.addCleanup(self.kernel.shutdown)
        self.parent = QWidget()
        self.parent.resize(600, 400)
        self.parent.show()
        self.addCleanup(self.parent.deleteLater)

    def _attach(self, view_id, provider, page_id="p-locator"):
        plugin_id = f"probe.locator.pages.{view_id}"
        self.kernel.activate(
            ContribPlugin(page_types=[provider]), plugin_id=plugin_id
        )
        page = make_page(page_id, provider.page_kind, plugin_id)
        self.canvas.attach_view(view_id, page, self.parent)
        surface = self.canvas._views[view_id].surface
        host = surface._slice_locator_host
        self.assertIsNotNone(host)
        return page, surface, host

    def test_protocol_scene_drives_locator_widget_on_attach_focus_and_update(self):
        provider = FakePageProvider(
            "probe:slice2d",
            surface_kind="2d",
            model=make_map_snapshot(),
        )
        scenes = {"next": _make_scene("p-locator")}
        calls = []

        def scene_for(page, data):
            calls.append((page.page_id, data))
            return scenes["next"]

        provider.slice_locator_scene = scene_for
        page, surface, host = self._attach("v1", provider, "p-locator")
        widget = surface.slice_locator
        self.assertEqual(len(calls), 1)
        self.assertTrue(widget.scene_ready)
        self.assertEqual(widget.axis, 2)
        self.assertEqual(widget.page_key, "p-locator")
        low, up = widget._slab_range()
        space = scenes["next"].space
        expected = scenes["next"].interval.to_indices(space.coords)
        self.assertEqual((int(low), int(up)), tuple(sorted(expected)))
        # 焦点获得时重新取场景并驱动宿主。
        scenes["next"] = _make_scene("p-locator", low=-0.2, up=0.8)
        self.canvas.set_view_focused("v1", True)
        self.assertEqual(len(calls), 2)
        low, up = widget._slab_range()
        expected = scenes["next"].interval.to_indices(space.coords)
        self.assertEqual((int(low), int(up)), tuple(sorted(expected)))
        # 页面更新时刷新场景（轴向变化）。
        scenes["next"] = _make_scene("p-locator", axis=1, low=-0.5, up=0.5)
        self.assertEqual(self.canvas.notify_page_updated(page), 1)
        self.assertGreaterEqual(len(calls), 3)
        self.assertEqual(widget.axis, 1)
        widget.reposition()
        del host

    def test_collapsed_locator_resyncs_when_expanded_and_clears_when_scene_missing(self):
        provider = FakePageProvider(
            "probe:slice2d",
            surface_kind="2d",
            model=make_map_snapshot(),
        )
        scenes = {"next": _make_scene("p-locator")}
        calls = []

        def scene_for(page, data):
            calls.append((page.page_id, data))
            return scenes["next"]

        provider.slice_locator_scene = scene_for
        page, surface, host = self._attach("v2", provider, "p-locator")
        widget = surface.slice_locator
        self.assertTrue(widget.scene_ready)
        widget.set_collapsed(True)
        before = len(calls)
        scenes["next"] = _make_scene("p-locator", axis=0)
        self.canvas.notify_page_updated(page)
        # 收起时保持收起，但展开会经宿主 resync 回调重新取数并应用新场景。
        self.assertTrue(widget.collapsed)
        widget.set_collapsed(False)
        self.assertGreater(len(calls), before)
        self.assertTrue(widget.scene_ready)
        self.assertEqual(widget.axis, 0)
        # 场景返回 None：清空定位器。
        scenes["next"] = None
        self.canvas.set_view_focused("v2", True)
        self.assertFalse(widget.scene_ready)
        del host

    def test_provider_without_protocol_or_invalid_scene_leaves_locator_hidden(self):
        provider = FakePageProvider(
            "probe:map2d",
            surface_kind="2d",
            model=make_map_snapshot(),
        )
        _page, surface, host = self._attach("v3", provider, "p-plain")
        self.assertIsNone(host.widget._frame)
        self.assertFalse(surface.slice_locator.scene_ready)
        # 返回非 SliceLocatorScene 对象时失败关闭（清空且不抛错）。
        bad = FakePageProvider(
            "probe:badscene",
            surface_kind="2d",
            model=make_map_snapshot(),
        )
        bad.slice_locator_scene = lambda page, data: {"axis": 2}
        _page2, surface2, host2 = self._attach("v4", bad, "p-bad")
        self.assertFalse(surface2.slice_locator.scene_ready)
        del host, host2


if __name__ == "__main__":
    unittest.main()
