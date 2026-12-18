# -*- coding: utf-8 -*-
"""画布体渲染显示钩子：优先带元数据的富回调，缺失/异常/None 时回退基础回调。"""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from bandscope.contracts.services import CORE_CANVAS
from bandscope.builtin.canvas.entry import CanvasPlugin
from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakePageProvider,
    ensure_app,
    install_harness_extension_owners,
    make_page,
    make_volume_snapshot,
)
from tests.support.plugin2_harness import HarnessKernel


class _RichHook:
    def __init__(self, *, result=None, raises=False, base_value=0.5):
        self.hook_id = "probe.rich"
        self.owner_plugin_id = "probe.rich.plugin"
        self.result = result
        self.raises = raises
        self.base_value = float(base_value)
        self.rich_calls = []
        self.base_calls = []

    def energy_opacity_multiplier_for(
        self, energy_values, display_range, *, page_id="", view_id="", axis=None
    ):
        self.rich_calls.append(
            {
                "energy": np.array(energy_values, copy=True),
                "display_range": tuple(display_range),
                "page_id": page_id,
                "view_id": view_id,
                "axis": dict(axis) if axis is not None else None,
            }
        )
        if self.raises:
            raise RuntimeError("rich hook failure")
        return None if self.result is None else np.asarray(self.result, dtype=np.float64)

    def energy_opacity_multiplier(self, energy_values, display_range):
        self.base_calls.append((tuple(display_range), int(np.asarray(energy_values).size)))
        size = int(np.asarray(energy_values).size)
        return np.full((size,), self.base_value, dtype=np.float64)


class RichVolumeDisplayHookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.addCleanup(self.kernel.shutdown)
        self.snapshot = make_volume_snapshot(shape=(9, 7, 5))
        self.energy = np.asarray(self.snapshot.axes[2].values, dtype=np.float64)

    def _attach_with_hook(self, hook):
        provider = FakePageProvider("probe:rich3d", surface_kind="3d", model=self.snapshot)
        self.kernel.activate(
            ContribPlugin(page_types=[provider], volume_hooks=[hook]),
            plugin_id="probe.rich.plugin",
        )
        self.canvas.attach_view(
            "v3", make_page("p3", "probe:rich3d", "probe.rich.plugin"), None
        )
        return self.canvas._views["v3"].controller.surface

    def test_rich_hook_receives_page_view_and_axis_metadata(self):
        expected = np.linspace(0.2, 0.8, self.energy.size)
        hook = _RichHook(result=expected)
        surface = self._attach_with_hook(hook)
        np.testing.assert_allclose(surface.volume_opacity_multiplier, expected, atol=1e-12)
        self.assertEqual(len(hook.rich_calls), 1)
        self.assertEqual(hook.base_calls, [])
        call = hook.rich_calls[0]
        self.assertEqual(call["page_id"], "p3")
        self.assertEqual(call["view_id"], "v3")
        self.assertEqual(call["axis"]["unit"], "eV")
        self.assertEqual(call["axis"]["label"], "E")
        self.assertEqual(call["axis"]["source"], "file")
        self.assertEqual(
            call["axis"]["roi"], (float(self.energy.min()), float(self.energy.max()))
        )

    def test_rich_hook_returning_none_falls_back_to_base_hook(self):
        hook = _RichHook(result=None, base_value=0.5)
        surface = self._attach_with_hook(hook)
        np.testing.assert_allclose(
            surface.volume_opacity_multiplier,
            np.full((self.energy.size,), 0.5),
            atol=1e-12,
        )
        self.assertEqual(len(hook.rich_calls), 1)
        self.assertEqual(len(hook.base_calls), 1)

    def test_rich_hook_exception_falls_back_to_base_hook(self):
        hook = _RichHook(raises=True, base_value=0.25)
        surface = self._attach_with_hook(hook)
        np.testing.assert_allclose(
            surface.volume_opacity_multiplier,
            np.full((self.energy.size,), 0.25),
            atol=1e-12,
        )
        self.assertEqual(len(hook.rich_calls), 1)
        self.assertEqual(len(hook.base_calls), 1)


if __name__ == "__main__":
    unittest.main()
