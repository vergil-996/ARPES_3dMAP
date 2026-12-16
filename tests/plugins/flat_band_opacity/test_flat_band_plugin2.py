# -*- coding: utf-8 -*-
"""flat_band_opacity 2.0：清单、贡献、显示钩子、页面参数写回与预设。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.services import (
    EXT_AGENT_TOOLS,
    EXT_UI_SLOTS,
    EXT_VOLUME_DISPLAY_HOOKS,
)
from plugins.flat_band_opacity.entry import FlatBandOpacityPlugin, FlatBandRuntime
from plugins.flat_band_opacity.effect import EffectState, FlatBand
from tests.support.plugin2_harness import HarnessKernel


class _SettingsStore:
    def __init__(self):
        self.values = {}

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = value

    def delete(self, key):
        self.values.pop(key, None)

    def all(self):
        return dict(self.values)

    def clear(self):
        self.values.clear()


class _Ctx:
    def __init__(self):
        self.plugin_id = "flat_band_opacity"
        self.instance_token = "tok"
        self._store = _SettingsStore()
        self.published = []
        self.toasts = []

    def settings_store(self):
        return self._store

    def publish(self, topic, payload):
        self.published.append((topic, dict(payload)))


class _Page:
    def __init__(self):
        self.page_id = "page-1"
        self.provenance = {"params": {}}


class _Workspace:
    def __init__(self):
        self.page = _Page()
        self.view = SimpleNamespace(view_id="view-1")
        self.updates = []

    def active_page(self):
        return self.page

    def active_view(self):
        return self.view

    def update_page_params(self, page_id, params, *, recompute=True):
        self.updates.append((page_id, dict(params), recompute))
        self.page.provenance["params"].update(dict(params))
        return SimpleNamespace(ok=True, code="ok")


class _Canvas:
    def __init__(self):
        self.refreshed = []
        self._snapshot = None

    def attached_views(self):
        return ("view-1",)

    def refresh_view(self, view_id):
        self.refreshed.append(view_id)

    def capture_view_snapshot(self, view_id):
        return self._snapshot


class _Shell:
    def __init__(self):
        self.toasts = []

    def show_toast(self, level, message, **kwargs):
        self.toasts.append((level, message))


class _ContextAdapter:
    def __init__(self, axis):
        self.energy = axis
        self.view = "3d"
        self.page_id = "page-1"
        self.display_e_flip = False


class Plugin2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_manifest_is_v2_and_contributions_match(self):
        manifest = json.loads(
            (Path(__file__).resolve().parents[3] / "plugins" / "flat_band_opacity" / "plugin.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(manifest["manifest_version"], 2)
        self.assertEqual(manifest["id"], "flat_band_opacity")
        self.assertEqual(manifest["version"], "2.0.0")
        self.assertEqual(manifest["api_version"], "2.0")
        self.assertEqual(manifest["requires_app"], ">=2.0.0,<3.0.0")
        self.assertEqual(manifest["contributes"]["ui_slots"], ["flat_band_opacity:card"])
        self.assertEqual(
            manifest["contributes"]["volume_display_hooks"], ["flat_band_opacity.energy_opacity"]
        )
        self.assertEqual(
            set(manifest["contributes"]["agent_tools"]),
            {"flat_band_opacity:set_state", "flat_band_opacity:clear"},
        )
        self.assertEqual(manifest["selftest"], {"numeric": "tests/selftest.json", "interaction": "tests/ui_selftest.py"})

    def test_harness_activation_hook_and_release(self):
        kernel = HarnessKernel()
        plugin = FlatBandOpacityPlugin()
        instance = kernel.activate(plugin, plugin_id="flat_band_opacity", version="2.0.0")
        try:
            hooks = kernel.contributions(EXT_VOLUME_DISPLAY_HOOKS)
            self.assertEqual(len(hooks), 1)
            hook = hooks[0]
            self.assertEqual(hook.hook_id, "flat_band_opacity.energy_opacity")
            energy = np.linspace(-1.0, 1.0, 11)
            baseline = hook.energy_opacity_multiplier(energy, (-1.0, 1.0))
            np.testing.assert_allclose(baseline, np.ones_like(energy))
            state = EffectState(background=0.2)
            band = FlatBand()
            band.center = 0.0
            band.fwhm = 0.4
            band.gain = 0.8
            state.bands = [band]
            plugin.restore_state({"schema_version": 1, "state": state.to_state()})
            multiplier = hook.energy_opacity_multiplier(energy, (-1.0, 1.0))
            self.assertEqual(multiplier.shape, energy.shape)
            self.assertAlmostEqual(float(multiplier[5]), 1.0, places=6)
            self.assertAlmostEqual(float(multiplier[0]), 0.2, places=3)
            plugin.restore_state({"schema_version": 1, "state": {"enabled": False, "bands": state.to_state()["bands"]}})
            np.testing.assert_allclose(
                hook.energy_opacity_multiplier(energy, (-1.0, 1.0)), np.ones_like(energy)
            )

            slots = [getattr(item, "item_id", "") for item in kernel.contributions(EXT_UI_SLOTS)]
            self.assertIn("flat_band_opacity:card", slots)
            slot = next(item for item in kernel.contributions(EXT_UI_SLOTS) if item.item_id == "flat_band_opacity:card")
            self.assertEqual(slot.slot_id, "sidebar.right.cards")
            self.assertEqual(slot.anchor.relative_to, "anchor:card.denoise")
            self.assertEqual(slot.anchor.position, "after")
            self.assertEqual(slot.when.view_kinds, ("3d",))
            tools = [getattr(item, "tool_id", "") for item in kernel.contributions(EXT_AGENT_TOOLS)]
            self.assertEqual(
                set(tools), {"flat_band_opacity:set_state", "flat_band_opacity:clear"}
            )
        finally:
            instance.deactivate()
        self.assertEqual(kernel.contributions(EXT_VOLUME_DISPLAY_HOOKS), [])
        self.assertEqual(kernel.contributions(EXT_UI_SLOTS), [])
        self.assertEqual(kernel.contributions(EXT_AGENT_TOOLS), [])
        self.assertFalse(instance.active)

    def test_runtime_writes_page_params_refreshes_views_and_handles_presets(self):
        ctx = _Ctx()
        workspace = _Workspace()
        canvas = _Canvas()
        shell = _Shell()
        runtime = FlatBandRuntime(ctx, shell=shell, workspace=workspace, canvas=canvas)
        state = EffectState(background=0.25)
        band = FlatBand()
        band.center = 0.1
        band.fwhm = 0.2
        band.gain = 0.8
        state.bands = [band]
        runtime.state = state
        runtime.on_panel_changed()
        self.assertEqual(len(workspace.updates), 1)
        page_id, params, recompute = workspace.updates[0]
        self.assertEqual(page_id, "page-1")
        self.assertFalse(recompute)
        self.assertTrue(params["flat_band_opacity"]["bands"])
        self.assertIn("view-1", canvas.refreshed)
        self.assertTrue(any(topic == "flat_band_opacity.state_changed" for topic, _ in ctx.published))
        # 预设导出/导入往返
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "preset.json")
            self.assertEqual(runtime.export_preset(path), path)
            before = runtime.state.to_state()
            runtime.clear_state()
            self.assertEqual(runtime.state.bands, [])
            self.assertTrue(runtime.import_preset(path))
            self.assertEqual(runtime.state.to_state(), before)
            self.assertIn("已导入 1 条平带", shell.toasts[-1][1])
        # 命令式状态设置与清除
        result = runtime.apply_state_payload({"enabled": False, "background": 0.4, "bands": []})
        self.assertTrue(result["ok"])
        self.assertFalse(runtime.state.enabled)
        self.assertAlmostEqual(runtime.state.background, 0.4)
        result = runtime.clear_state()
        self.assertTrue(result["ok"])
        self.assertEqual(runtime.state.bands, [])
        runtime.close()

    def test_panel_context_uses_adaptor_and_preserves_units(self):
        from plugins.flat_band_opacity.controls import FlatBandPanel
        from plugins.flat_band_opacity.effect import EnergyAxisView

        axis = EnergyAxisView.from_values(np.linspace(-1.0, 1.0, 21), unit="meV", label="E", source="file")
        panel = FlatBandPanel(EffectState())
        self.addCleanup(panel.deleteLater)
        panel.sync_context(_ContextAdapter(axis))
        panel.add_band()
        row = panel._rows[panel.state.bands[0].band_id]
        self.assertIn("meV", row.lbl_center.text())
        row.field_center.setText("0.2")
        row.field_center.edited.emit()
        self.assertAlmostEqual(panel.state.bands[0].center, 0.2)


if __name__ == "__main__":
    unittest.main()
