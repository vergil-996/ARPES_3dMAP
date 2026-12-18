# -*- coding: utf-8 -*-
"""flat_band_opacity 第 5 阶段：按页状态隔离、活动页 3D 合并刷新、能量轴元数据（G6-059/060/061）。"""
from __future__ import annotations

import os
import sys
import time
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from plugins.flat_band_opacity.entry import FlatBandCard, FlatBandRuntime
from plugins.flat_band_opacity.effect import EffectState, FlatBand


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
        self.instance_token = "phase5-token"
        self._store = _SettingsStore()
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
        self.updates = []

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

    def update_page_params(self, page_id, params, *, recompute=True):
        self.updates.append((str(page_id), dict(params), bool(recompute)))
        page = self.pages.get(str(page_id))
        if page is not None:
            page.provenance.setdefault("params", {}).update(dict(params))
        return SimpleNamespace(ok=True, code="ok", page_id=str(page_id))


class _Canvas:
    def __init__(self, attached, snapshots, *, with_request_refresh=True):
        self._attached = list(attached)
        self.snapshots = dict(snapshots)
        self.refresh_requests = []
        self.legacy_refreshed = []
        if with_request_refresh:
            self.request_refresh = self._request_refresh

    def _request_refresh(self, view_id, *, cause, quality="exact", page_id=None, source_id=None, display_only=False):
        self.refresh_requests.append(
            {
                "view_id": str(view_id),
                "cause": cause,
                "quality": quality,
                "page_id": page_id,
                "source_id": source_id,
                "display_only": display_only,
            }
        )

    def attached_views(self):
        return tuple(self._attached)

    def capture_view_snapshot(self, view_id):
        return self.snapshots.get(str(view_id))

    def refresh_view(self, view_id):
        self.legacy_refreshed.append(str(view_id))


def _axis(values, unit="eV", label="E", role="E"):
    return SimpleNamespace(
        role=role,
        values=np.asarray(values, dtype=np.float64),
        unit=unit,
        label=label,
    )


def _volume_snapshot(energy, unit="eV", label="E"):
    return SimpleNamespace(
        axes=(
            _axis(np.linspace(-1, 1, 4), unit="1/Å", label="kx", role="X"),
            _axis(np.linspace(-1, 1, 5), unit="1/Å", label="ky", role="Y"),
            _axis(energy, unit=unit, label=label, role="E"),
        )
    )


def _map_snapshot(energy, unit="eV", label="E"):
    return SimpleNamespace(
        axes=(
            _axis(np.linspace(-1, 1, 4), unit="1/Å", label="k", role="Y"),
            _axis(energy, unit=unit, label=label, role="E"),
        )
    )


def _state_with_band(*, background=0.2, center=0.0, fwhm=0.4, gain=0.8, enabled=True):
    state = EffectState(enabled=enabled, background=background)
    band = FlatBand()
    band.center = center
    band.fwhm = fwhm
    band.gain = gain
    state.bands = [band]
    return state


def _pump(app, predicate, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return predicate()


class FlatBandPhase5Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def test_page_state_is_isolated_and_restart_has_no_carried_band(self):
        energy_a = np.linspace(-1.0, 1.0, 11)
        energy_b = np.linspace(-2.0, 2.0, 21)
        state_a = _state_with_band(center=0.0, fwhm=0.4, gain=0.8)
        page_a = _Page("page-a", {"flat_band_opacity": state_a.to_state()})
        page_b = _Page("page-b", {})
        view_a = SimpleNamespace(view_id="view-a", page_id="page-a")
        view_b = SimpleNamespace(view_id="view-b", page_id="page-b")
        workspace = _Workspace([page_a, page_b], [view_a, view_b], "page-a")
        canvas = _Canvas(
            ["view-a", "view-b"],
            {
                "view-a": _volume_snapshot(energy_a),
                "view-b": _volume_snapshot(energy_b, unit="meV"),
            },
        )
        ctx = _Ctx()
        runtime = FlatBandRuntime(ctx, workspace=workspace, canvas=canvas)
        self.addCleanup(runtime.close)

        # A 页有自己的状态与倍率
        self.assertEqual(len(runtime.state.bands), 1)
        mult_a = runtime.multiplier_for(energy_a, (-1.0, 1.0))
        self.assertAlmostEqual(float(mult_a[5]), 1.0, places=5)
        self.assertAlmostEqual(float(mult_a[0]), 0.2, places=3)

        # 切到未保存参数的 B 页：面板回到空状态，倍率全 1，不沿用 A 的状态
        workspace.active_page_id = "page-b"
        runtime.on_workspace_event({"reason": "focus", "page_id": "page-b", "view_id": "view-b"})
        self.assertEqual(runtime.state.bands, [])
        mult_b = runtime.multiplier_for(energy_b, (-2.0, 2.0))
        np.testing.assert_allclose(mult_b, np.ones_like(energy_b))

        # 两个 3D 视图同时渲染：按各自页面的能量轴取各自倍率
        mult_a_again = runtime.multiplier_for(energy_a, (-1.0, 1.0))
        self.assertAlmostEqual(float(mult_a_again[5]), 1.0, places=5)
        self.assertAlmostEqual(float(mult_a_again[0]), 0.2, places=3)
        mult_b_again = runtime.multiplier_for(energy_b, (-2.0, 2.0))
        np.testing.assert_allclose(mult_b_again, np.ones_like(energy_b))

        # 在 B 页编辑只写 B 页参数，不动 A 页
        workspace.active_page_id = "page-a"
        runtime.on_workspace_event({"reason": "focus", "page_id": "page-a", "view_id": "view-a"})
        workspace.active_page_id = "page-b"
        runtime.on_workspace_event({"reason": "focus", "page_id": "page-b", "view_id": "view-b"})
        runtime.state = _state_with_band(center=0.5, fwhm=0.5, gain=0.6, background=0.3)
        runtime.on_panel_changed()
        written_pages = {page_id for page_id, _params, _recompute in workspace.updates}
        self.assertIn("page-b", written_pages)
        self.assertNotIn("page-a", written_pages)
        self.assertEqual(
            page_a.provenance["params"]["flat_band_opacity"]["bands"][0]["center"], 0.0
        )
        self.assertEqual(
            page_b.provenance["params"]["flat_band_opacity"]["bands"][0]["center"], 0.5
        )

        # 重启后新 runtime 在无参数页上不出现 A 的平带（全局设置里也不再存状态）
        ctx2 = _Ctx()
        ctx2._store.values.update(ctx._store.values)
        page_c = _Page("page-c", {})
        workspace2 = _Workspace(
            [page_c],
            [SimpleNamespace(view_id="view-c", page_id="page-c")],
            "page-c",
        )
        canvas2 = _Canvas(["view-c"], {"view-c": _volume_snapshot(energy_a)})
        runtime2 = FlatBandRuntime(ctx2, workspace=workspace2, canvas=canvas2)
        self.addCleanup(runtime2.close)
        self.assertEqual(runtime2.state.bands, [])
        np.testing.assert_allclose(
            runtime2.multiplier_for(energy_a, (-1.0, 1.0)), np.ones_like(energy_a)
        )

    def test_panel_changes_refresh_only_active_page_3d_views_and_are_coalesced(self):
        energy = np.linspace(-1.0, 1.0, 11)
        page_a = _Page("page-a", {})
        page_b = _Page("page-b", {})
        views = [
            SimpleNamespace(view_id="view-a-3d", page_id="page-a"),
            SimpleNamespace(view_id="view-a-2d", page_id="page-a"),
            SimpleNamespace(view_id="view-b-3d", page_id="page-b"),
        ]
        workspace = _Workspace([page_a, page_b], views, "page-a")
        canvas = _Canvas(
            ["view-a-3d", "view-a-2d", "view-b-3d"],
            {
                "view-a-3d": _volume_snapshot(energy),
                "view-a-2d": _map_snapshot(energy),
                "view-b-3d": _volume_snapshot(energy),
            },
        )
        runtime = FlatBandRuntime(_Ctx(), workspace=workspace, canvas=canvas)
        self.addCleanup(runtime.close)
        runtime.state = _state_with_band()
        for index in range(5):
            runtime.state.background = 0.1 * (index + 1)
            runtime.on_panel_changed()
        # 连续变更先进入合并调度：尚未同步地逐次刷新
        self.assertEqual(canvas.refresh_requests, [])
        self.assertTrue(
            _pump(self.app, lambda: len(canvas.refresh_requests) == 1),
            canvas.refresh_requests,
        )
        self.app.processEvents()
        self.assertEqual(len(canvas.refresh_requests), 1)
        request = canvas.refresh_requests[0]
        self.assertEqual(request["view_id"], "view-a-3d")
        self.assertEqual(request["cause"], "flat_band_opacity")
        self.assertEqual(request["quality"], "preview")
        self.assertTrue(request["display_only"])
        self.assertEqual(request["page_id"], "page-a")
        self.assertEqual(canvas.legacy_refreshed, [])

    def test_axis_hook_does_not_fabricate_axis_and_refreshes_after_length_change(self):
        energy = np.linspace(-1.0, 1.0, 11)
        page = _Page("page-a", {})
        view = SimpleNamespace(view_id="view-a", page_id="page-a")
        workspace = _Workspace([page], [view], "page-a")
        # 首次渲染前服务快照尚不可用：钩子不应构造 unit="" / source="index" 的假轴
        canvas = _Canvas(["view-a"], {})
        runtime = FlatBandRuntime(_Ctx(), workspace=workspace, canvas=canvas)
        self.addCleanup(runtime.close)
        self.assertIsNone(runtime.axis)
        # 调用钩子路径（无状态时返回全 1）后轴保持为空
        result = runtime.multiplier_for(energy, (-1.0, 1.0))
        np.testing.assert_allclose(result, np.ones_like(energy))
        self.assertIsNone(runtime.axis)

        # 服务快照可用后刷新真实轴（含单位/标签），面板跟随
        canvas.snapshots["view-a"] = _volume_snapshot(energy, unit="eV", label="E")
        runtime.refresh_axis_from_services()
        self.assertIsNotNone(runtime.axis)
        self.assertEqual(runtime.axis.unit, "eV")
        self.assertEqual(runtime.axis.label, "E")
        self.assertEqual(runtime.axis.source, "file")
        card = FlatBandCard(None, runtime)
        self.addCleanup(card.dispose)
        self.assertIs(card.panel._axis, runtime.axis)
        self.assertAlmostEqual(runtime.axis.sample_spacing(), float(energy[1] - energy[0]))

        # 切换到不同长度/单位的能量轴后，面板轴随之更新
        energy2 = np.linspace(-5.0, 5.0, 21)
        canvas.snapshots["view-a"] = _volume_snapshot(energy2, unit="meV", label="E")
        runtime.multiplier_for(energy2, (-5.0, 5.0))
        self.assertEqual(runtime.axis.unit, "meV")
        self.assertEqual(runtime.axis.values.shape, (21,))
        self.assertIs(card.panel._axis, runtime.axis)

        # 服务快照滞后但钩子长度已变化：不丢单位/标签，只更新坐标值并刷新面板
        energy3 = np.linspace(-3.0, 3.0, 15)
        runtime.multiplier_for(energy3, (-3.0, 3.0))
        self.assertEqual(runtime.axis.unit, "meV")
        self.assertEqual(runtime.axis.label, "E")
        self.assertEqual(runtime.axis.values.shape, (15,))
        self.assertTrue(
            np.allclose(runtime.axis.values, energy3, rtol=0.0, atol=1e-12)
        )


    def test_newer_schema_warns_and_corrupted_state_keeps_current(self):
        import tempfile, json

        shell = SimpleNamespace(toasts=[])
        def _show(level, message, **kwargs):
            shell.toasts.append((level, message))
        shell.show_toast = _show
        runtime = FlatBandRuntime(_Ctx(), shell=shell)
        self.addCleanup(runtime.close)
        initial = _state_with_band(center=0.25, fwhm=0.3, gain=0.7, background=0.4)
        runtime.state = initial

        newer = initial.to_state()
        newer["schema"] = 999
        runtime.restore_state_snapshot({"state": newer, "page_id": None})
        self.assertTrue(any("更新的插件版本" in message for _level, message in shell.toasts))
        self.assertEqual(len(runtime.state.bands), 1)
        self.assertAlmostEqual(runtime.state.background, 0.4)

        before = runtime.state.to_state()
        shell.toasts.clear()
        runtime.restore_state_snapshot({"state": "broken"})
        self.assertTrue(any("参数恢复失败，已保留当前设置" in message for _level, message in shell.toasts))
        self.assertEqual(runtime.state.to_state(), before)

        shell.toasts.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "newer.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(newer, handle)
            self.assertTrue(runtime.import_preset(path))
        self.assertTrue(any("更新的插件版本" in message for _level, message in shell.toasts))


if __name__ == "__main__":
    unittest.main()
