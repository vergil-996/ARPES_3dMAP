# -*- coding: utf-8 -*-
"""flat_band_opacity 富显示钩子：相同能量轴的多个页面各自得到独立倍率。"""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

from plugins.flat_band_opacity.entry import EnergyOpacityHook, FlatBandRuntime
from plugins.flat_band_opacity.effect import EffectState, FlatBand


class _Store:
    def __init__(self):
        self.values = {}

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = value

    def delete(self, key):
        self.values.pop(key, None)


class _Ctx:
    def __init__(self):
        self.plugin_id = "flat_band_opacity"
        self.instance_token = "rich-hook-token"
        self._store = _Store()
        self.published = []

    def settings_store(self):
        return self._store

    def publish(self, topic, payload):
        self.published.append((topic, dict(payload)))


class _Page:
    def __init__(self, page_id, params=None):
        self.page_id = page_id
        self.provenance = {"params": dict(params or {})}


class _Workspace:
    def __init__(self, pages, views, active_page_id):
        self.pages = {page.page_id: page for page in pages}
        self.views = list(views)
        self.active_page_id = active_page_id

    def active_page(self):
        return self.pages.get(self.active_page_id)

    def active_view(self):
        for view in self.views:
            if view.page_id == self.active_page_id:
                return view
        return None

    def list_views(self):
        return tuple(self.views)

    def get_page(self, page_id):
        return self.pages.get(str(page_id))


class _Canvas:
    def __init__(self, attached, snapshot):
        self._attached = list(attached)
        self._snapshot = snapshot

    def attached_views(self):
        return tuple(self._attached)

    def capture_view_snapshot(self, view_id):
        return self._snapshot

    def refresh_view(self, view_id):
        return None


def _state_with_band(*, background, center, fwhm, gain):
    state = EffectState(enabled=True, background=background)
    band = FlatBand()
    band.center = center
    band.fwhm = fwhm
    band.gain = gain
    state.bands = [band]
    return state


def _volume_snapshot(energy):
    axis = lambda values, unit, label, role: SimpleNamespace(
        values=np.asarray(values, dtype=np.float64), unit=unit, label=label, role=role
    )
    return SimpleNamespace(
        axes=(
            axis(np.linspace(-1.0, 1.0, 4), "1/Å", "kx", "X"),
            axis(np.linspace(-1.0, 1.0, 5), "1/Å", "ky", "Y"),
            axis(energy, "eV", "E", "E"),
        )
    )


class FlatBandRichHookTests(unittest.TestCase):
    def test_identical_energy_axes_on_different_pages_get_own_multiplier(self):
        energy = np.linspace(-1.0, 1.0, 11)
        state_a = _state_with_band(background=0.2, center=0.0, fwhm=0.4, gain=0.8)
        state_b = _state_with_band(background=0.4, center=0.6, fwhm=0.2, gain=0.6)
        page_a = _Page("page-a", {"flat_band_opacity": state_a.to_state()})
        page_b = _Page("page-b", {"flat_band_opacity": state_b.to_state()})
        views = [
            SimpleNamespace(view_id="view-a", page_id="page-a"),
            SimpleNamespace(view_id="view-b", page_id="page-b"),
        ]
        workspace = _Workspace([page_a, page_b], views, "page-a")
        canvas = _Canvas(["view-a", "view-b"], _volume_snapshot(energy))
        runtime = FlatBandRuntime(_Ctx(), workspace=workspace, canvas=canvas)
        self.addCleanup(runtime.close)
        hook = EnergyOpacityHook(runtime, "flat_band_opacity")
        axis_meta = {"unit": "eV", "label": "E", "source": "file", "roi": (-1.0, 1.0)}

        mult_a = hook.energy_opacity_multiplier_for(
            energy.copy(),
            (-1.0, 1.0),
            page_id="page-a",
            view_id="view-a",
            axis=axis_meta,
        )
        mult_b = hook.energy_opacity_multiplier_for(
            energy.copy(),
            (-1.0, 1.0),
            page_id="page-b",
            view_id="view-b",
            axis=axis_meta,
        )
        self.assertAlmostEqual(float(mult_a[5]), 1.0, places=5)
        self.assertAlmostEqual(float(mult_a[0]), 0.2, places=3)
        self.assertAlmostEqual(float(mult_b[8]), 1.0, places=5)
        self.assertAlmostEqual(float(mult_b[0]), 0.4, places=3)
        self.assertFalse(np.allclose(mult_a, mult_b))

        # 不传元数据的旧入口保持原有行为：按活动页（page-a）取倍率。
        legacy = hook.energy_opacity_multiplier(energy.copy(), (-1.0, 1.0))
        np.testing.assert_allclose(legacy, mult_a, atol=1e-12)
        self.assertIsNotNone(runtime.axis)
        self.assertEqual(runtime.axis.unit, "eV")
        self.assertEqual(runtime.axis.label, "E")
        self.assertEqual(runtime.axis.source, "file")
        self.assertEqual(tuple(runtime.axis.roi_range), (-1.0, 1.0))


if __name__ == "__main__":
    unittest.main()
