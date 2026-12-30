# -*- coding: utf-8 -*-
"""edc_waterfall 第 5 阶段：菜单页型过滤与严格输入校验、设置草稿/应用、瀑布页绘制（G6-073/076/077/080）。"""
from __future__ import annotations

import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.services import EXT_UI_SLOTS
from bandscope.contracts.ui import WorkspaceContext
from plugins.edc_waterfall import edc
from plugins.edc_waterfall.entry import (
    EdcWaterfallPlugin,
    EdcWaterfallRuntime,
    build_waterfall_input,
    edc_waterfall_menu_visible,
    waterfall_source_page_allowed,
)
from plugins.edc_waterfall.settings_page import EdcSettingsPage
from plugins.edc_waterfall.waterfall_page import PAGE_KIND, WaterfallPageProvider
from tests.support.plugin2_harness import HarnessKernel


class _Store:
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
        self.plugin_id = "edc_waterfall"
        self.instance_token = "edc-phase5"
        self._store = _Store()
        self.logger = None

    def settings_store(self):
        return self._store

    def publish(self, topic, payload):
        return None


class _Page:
    def __init__(self, page_id, page_kind, *, source_id="source-1", title="", params=None):
        self.page_id = page_id
        self.page_kind = page_kind
        self.source_id = source_id
        self.title = title or page_id
        self.provenance = {"params": dict(params or {})}


class _Workspace:
    def __init__(self, pages, active_page_id):
        self.pages = {page.page_id: page for page in pages}
        self.active_page_id = active_page_id
        self.updates = []
        self.create_calls = []
        self._seq = 0

    def active_page(self):
        return self.pages.get(self.active_page_id)

    def get_page(self, page_id):
        return self.pages.get(str(page_id))

    def list_sources(self):
        return [
            type("Source", (), {"source_id": "source-1", "data_generation": 1})(),
        ]

    def update_page_params(self, page_id, params, *, recompute=True):
        self.updates.append((str(page_id), dict(params), bool(recompute)))
        page = self.pages.get(str(page_id))
        if page is not None:
            merged = dict(page.provenance.get("params") or {})
            merged.update(dict(params))
            page.provenance["params"] = merged
        return type("Receipt", (), {"ok": True, "code": "ok", "message": ""})()

    def create_page(self, page_kind, *, source_id=None, parent_page_id=None, params=None, title="", open_view=True, activate=True):
        self._seq += 1
        page_id = f"w-{self._seq}"
        page = _Page(page_id, page_kind, source_id=source_id, title=title, params=params)
        self.pages[page_id] = page
        self.create_calls.append((page_kind, dict(params or {})))
        if activate:
            self.active_page_id = page_id
        return type(
            "Receipt",
            (),
            {
                "ok": True,
                "code": "ok",
                "message": "",
                "page_id": page_id,
                "view_id": "view-w",
                "view_opened": True,
                "page_registered": True,
            },
        )()


class _SnapshotData:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.calls = []

    def capture_view_data(self, **kwargs):
        self.calls.append(kwargs)
        return self.snapshot


class _Shell:
    def __init__(self):
        self.toasts = []

    def show_toast(self, level, message, **kwargs):
        self.toasts.append((level, message))


def _source_snapshot(*, axis_index=0):
    k_values = np.array([-0.5, -0.25, 0.0, 0.25, 0.5], dtype=np.float64)
    e_values = np.array([-1.5, -0.5, 0.5, 1.5], dtype=np.float64)
    array = np.arange(20, dtype=np.float64).reshape(4, 5) + 1.0
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.MAP_2D,
        source_id="source-1",
        array=array,
        axes=(
            AxisSpec("Y", "ky", "1/Å", k_values, True, True),
            AxisSpec("E", "E", "eV", e_values, True, True),
        ),
        data_generation=1,
        page_id="src-1",
        metadata={
            "axis_index": axis_index,
            "low": 0,
            "up": 2,
            "mid": 1,
            "aggregation": "single_volume",
        },
    )


class MenuAndInputValidationTests(unittest.TestCase):
    def test_menu_visibility_filters_page_kind_axis_and_erasure(self):
        allowed = [
            ("builtin:axis_integral", {"axis_index": 0}),
            ("builtin:axis_integral_crop", {"axis_index": 1, "crop_regions": [{"operation": "crop"}]}),
            ("axis_integral", {"axis_index": "X"}),
        ]
        rejected = [
            ("builtin:home", {"axis_index": 0}),
            ("builtin:slice_xy", {"axis_index": 0}),
            ("builtin:axis_integral", {"axis_index": 2}),
            ("builtin:axis_integral", {}),
            ("builtin:axis_integral", {"axis_index": 0, "crop_regions": [{"operation": "erase"}]}),
            (
                "builtin:axis_integral",
                {"axis_index": 0, "source_3d": {"crop_regions": [{"operation": "erase"}]}},
            ),
            ("builtin:generic_map2d", {"axis_index": 0}),
        ]
        for kind, params in allowed:
            self.assertTrue(waterfall_source_page_allowed(kind, params), (kind, params))
            context = WorkspaceContext(
                view_kind="2d", page_kind=kind, has_source=True, page_params=params
            )
            self.assertTrue(edc_waterfall_menu_visible(context), (kind, params))
            self.assertTrue(
                edc_waterfall_menu_visible(
                    type("C", (), {"page_kind": kind, "page_params": params})()
                )
            )
        for kind, params in rejected:
            self.assertFalse(waterfall_source_page_allowed(kind, params), (kind, params))
            context = WorkspaceContext(
                view_kind="2d", page_kind=kind, has_source=True, page_params=params
            )
            self.assertFalse(edc_waterfall_menu_visible(context), (kind, params))

    def test_slot_visibility_uses_page_kind_and_axis_rules(self):
        kernel = HarnessKernel()
        plugin = EdcWaterfallPlugin()
        instance = kernel.activate(plugin, plugin_id="edc_waterfall", version="2.0.2")
        try:
            slot = next(
                item
                for item in kernel.contributions(EXT_UI_SLOTS)
                if getattr(item, "item_id", "") == "edc_waterfall:create_action"
            )
            self.assertEqual(slot.anchor.relative_to, "anchor:ctx.analysis_submenu")
            self.assertEqual(slot.order, 20.0)
            self.assertIsNotNone(slot.when.page_kinds)
            self.assertIn("builtin:axis_integral", slot.when.page_kinds)
            self.assertIn("builtin:axis_integral_crop", slot.when.page_kinds)
            self.assertTrue(
                slot.when.matches(
                    WorkspaceContext(
                        view_kind="2d",
                        page_kind="builtin:axis_integral",
                        has_source=True,
                        page_params={"axis_index": 0},
                    )
                )
            )
            self.assertFalse(
                slot.when.matches(
                    WorkspaceContext(
                        view_kind="2d",
                        page_kind="builtin:axis_integral",
                        has_source=True,
                        page_params={"axis_index": 0, "crop_regions": [{"operation": "erase"}]},
                    )
                )
            )
            self.assertFalse(
                slot.when.matches(
                    WorkspaceContext(
                        view_kind="3d",
                        page_kind="builtin:home",
                        has_source=True,
                        page_params={"axis_index": 0},
                    )
                )
            )
        finally:
            instance.deactivate()
            kernel.shutdown()

    def test_build_waterfall_input_enforces_page_kind_axis_index_and_no_erasure(self):
        snapshot = _source_snapshot(axis_index=0)
        valid_page = _Page(
            "src-1",
            "builtin:axis_integral",
            params={"source_page_id": "home", "axis_index": 0},
        )
        input2d = build_waterfall_input(
            snapshot, valid_page, None, {"k_step_mode": "manual", "k_step": 0.5}
        )
        self.assertEqual(input2d.source.axis_index, 0)
        self.assertEqual(input2d.data.shape, (5, 4))

        crop_page = _Page(
            "src-2",
            "builtin:axis_integral_crop",
            params={
                "source_page_id": "home",
                "axis_index": 1,
                "crop_regions": [{"operation": "crop"}],
            },
        )
        snapshot_y = _source_snapshot(axis_index=1)
        input_y = build_waterfall_input(snapshot_y, crop_page, None, {})
        self.assertEqual(input_y.source.axis_index, 1)

        invalid_pages = [
            (_Page("p", "builtin:home", params={"axis_index": 0}), snapshot),
            (_Page("p", "builtin:slice_xy", params={"axis_index": 0}), snapshot),
            (_Page("p", "builtin:axis_integral", params={"source_page_id": "home"}), snapshot),
            (
                _Page("p", "builtin:axis_integral", params={"axis_index": 0, "crop_regions": [{"operation": "erase"}]}),
                snapshot,
            ),
            (
                _Page("p", "builtin:axis_integral", params={"axis_index": 2}),
                snapshot,
            ),
        ]
        none_metadata = DataSnapshot(
            scope=DataScope.DISPLAYED_CURRENT,
            kind=DataKind.MAP_2D,
            source_id="source-1",
            array=np.ones((4, 5), dtype=np.float64),
            axes=snapshot.axes,
            data_generation=1,
            page_id="src-1",
            metadata={},
        )
        invalid_pages.append(
            (_Page("p", "builtin:axis_integral", params={"source_page_id": "home"}), none_metadata)
        )
        for page, snap in invalid_pages:
            with self.assertRaises(ValueError, msg=(page.page_kind, page.provenance)):
                build_waterfall_input(snap, page, None, {})

    def test_runtime_create_waterfall_rejects_invalid_page_without_creating(self):
        ctx = _Ctx()
        shell = _Shell()
        invalid_page = _Page("home-1", "builtin:home", params={"axis_index": 0})
        workspace = _Workspace([invalid_page], "home-1")
        data = _SnapshotData(_source_snapshot())
        runtime = EdcWaterfallRuntime(
            ctx, shell=shell, workspace=workspace, data=data, canvas=None
        )
        self.addCleanup(runtime.close)
        result = runtime.create_waterfall()
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "invalid_params")
        self.assertEqual(workspace.create_calls, [])
        self.assertTrue(shell.toasts)

        # 缺少 axis_index 的二维页也不得被默认按 0 号轴接受
        workspace.pages["p2"] = _Page(
            "p2", "builtin:axis_integral", params={"source_page_id": "home"}
        )
        workspace.active_page_id = "p2"
        missing_axis = runtime.create_waterfall()
        self.assertFalse(missing_axis["ok"])
        self.assertEqual(workspace.create_calls, [])


class SettingsAndApplyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def tearDown(self):
        app = QApplication.instance()
        if app is not None:
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()

    def _runtime(self):
        ctx = _Ctx()
        shell = _Shell()
        source_page = _Page(
            "src-1",
            "builtin:axis_integral",
            params={"source_page_id": "home", "axis_index": 0},
        )
        workspace = _Workspace([source_page], "src-1")
        data = _SnapshotData(_source_snapshot(axis_index=0))
        runtime = EdcWaterfallRuntime(
            ctx, shell=shell, workspace=workspace, data=data, canvas=None
        )
        self.addCleanup(runtime.close)
        created = runtime.create_waterfall()
        self.assertTrue(created["ok"], created)
        return runtime, workspace, workspace.get_page(created["page_id"]), ctx

    def test_settings_page_draft_save_revert_and_discard_on_close(self):
        runtime, _workspace, _page, ctx = self._runtime()
        self.assertEqual(ctx.settings_store().get("settings"), None)
        settings_page = EdcSettingsPage(None, runtime)
        panel = settings_page.panel
        panel.combo_mode.setCurrentIndex(panel.combo_mode.findData(edc.MODE_MANUAL))
        panel.box_step.setValue(0.25)
        # 草稿立即生效，但未保存为新建默认值
        self.assertEqual(runtime.settings["k_step_mode"], edc.MODE_MANUAL)
        self.assertAlmostEqual(float(runtime.settings["k_step"]), 0.25)
        self.assertAlmostEqual(float(runtime.saved_settings["k_step"]), 0.01)
        self.assertIsNone(ctx.settings_store().get("settings"))

        settings_page.btn_revert.click()
        self.assertEqual(runtime.settings["k_step_mode"], edc.MODE_AUTO)
        self.assertEqual(panel.export_state()["k_step_mode"], edc.MODE_AUTO)
        self.assertAlmostEqual(float(runtime.settings["k_step"]), 0.01)

        panel.combo_mode.setCurrentIndex(panel.combo_mode.findData(edc.MODE_MANUAL))
        panel.box_step.setValue(0.25)
        settings_page.btn_save.click()
        self.assertEqual(runtime.saved_settings["k_step_mode"], edc.MODE_MANUAL)
        self.assertAlmostEqual(float(runtime.saved_settings["k_step"]), 0.25)
        stored = ctx.settings_store().get("settings")
        self.assertEqual(stored["k_step_mode"], edc.MODE_MANUAL)
        self.assertAlmostEqual(float(stored["k_step"]), 0.25)

        # 再改未保存草稿，关闭设置页后丢弃回已保存值
        panel.box_step.setValue(0.5)
        self.assertAlmostEqual(float(runtime.settings["k_step"]), 0.5)
        settings_page._on_destroyed()
        self.assertAlmostEqual(float(runtime.settings["k_step"]), 0.25)
        self.assertEqual(runtime.settings["k_step_mode"], edc.MODE_MANUAL)
        stored_after = ctx.settings_store().get("settings")
        self.assertAlmostEqual(float(stored_after["k_step"]), 0.25)
        settings_page.deleteLater()

    def test_apply_to_current_waterfall_recomputes_params_and_preserves_offset(self):
        runtime, workspace, waterfall_page, _ctx = self._runtime()
        initial_params = dict(waterfall_page.provenance["params"])
        self.assertEqual(len(initial_params["k"]), 5)
        # 页内已有偏移 1.8：重算后保留
        waterfall_page.provenance["params"]["offset_step"] = 1.8
        settings_page = EdcSettingsPage(None, runtime)
        panel = settings_page.panel
        panel.combo_mode.setCurrentIndex(panel.combo_mode.findData(edc.MODE_MANUAL))
        panel.box_step.setValue(0.5)
        settings_page.btn_apply.click()
        updated = waterfall_page.provenance["params"]
        self.assertEqual(updated["params"]["k_step_mode"], edc.MODE_MANUAL)
        self.assertAlmostEqual(float(updated["params"]["k_step"]), 0.5)
        self.assertEqual(len(updated["k"]), 3)
        self.assertEqual(len(updated["sample_indices"]), 3)
        self.assertAlmostEqual(float(updated["offset_step"]), 1.8)
        recompute_flags = [recompute for page_id, params, recompute in workspace.updates if page_id == waterfall_page.page_id]
        self.assertIn(True, recompute_flags)
        self.assertIn("已按新设置重算", settings_page.status_label.text())
        settings_page.deleteLater()

    def test_apply_to_current_page_requires_open_waterfall_page(self):
        runtime, workspace, _page, _ctx = self._runtime()
        workspace.active_page_id = "src-1"
        result = runtime.apply_settings_to_current_page({"k_step_mode": "manual", "k_step": 0.25})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "no_waterfall_page")


class WaterfallRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def _controller(self, *, descending=False, display_e_flip=False):
        e_values = np.array([1.0, 0.5, 0.0, -0.5, -1.0]) if descending else np.array([-1.0, -0.5, 0.0, 0.5, 1.0])
        input2d = edc.Input2D(
            plugin_id="edc_waterfall",
            source=edc.Source2D("edc_waterfall", "create", "src-1", "axis_integral", 0, 0, 1, 1, data_generation=1),
            params={"k_step_mode": "manual", "k_step": 0.5},
            data=np.array(
                [
                    [1.0, 2.0, 0.5, 1.0, 2.5],
                    [0.5, 1.0, 1.5, 0.0, 1.0],
                    [2.0, 0.0, 1.0, 3.0, 0.5],
                    [1.0, 3.0, 0.0, 2.0, 1.5],
                    [0.0, 1.0, 2.0, 0.5, 1.0],
                ]
            ),
            k_axis=edc.AxisView("Y", "ky", np.array([-0.5, -0.25, 0.0, 0.25, 0.5]), "1/Å", "file"),
            e_axis=edc.AxisView("E", "E", e_values, "eV", "file"),
            k_axis_full=edc.AxisView("Y", "ky", np.array([-0.5, -0.25, 0.0, 0.25, 0.5]), "1/Å", "file"),
            e_axis_full=edc.AxisView("E", "E", e_values, "eV", "file"),
            integrated_axis=edc.AxisView("X", "X", np.array([0.0, 1.0, 2.0]), "1/Å", "file"),
            data_generation=1,
        )
        result = edc.compute_waterfall(input2d)
        params = edc.result_to_page_params(result)
        if display_e_flip:
            params["display_e_flip"] = True
        page = type(
            "WPage",
            (),
            {
                "page_id": "w-1",
                "source_id": "source-1",
                "page_kind": PAGE_KIND,
                "title": "EDC瀑布图",
                "provenance": {"params": params},
            },
        )()
        provider = WaterfallPageProvider()
        controller = provider.create_view_controller("view-w", page, None, None)
        self.addCleanup(controller.dispose)
        return controller, page, params

    def test_render_restores_descending_energy_flip_k_labels_and_unified_colour(self):
        controller, _page, params = self._controller(descending=True)
        axes = controller._axes
        lines = [line for line in axes.get_lines() if len(line.get_xdata()) > 0]
        expected_curves = len(params["k"])
        self.assertEqual(len(lines), expected_curves)
        # 能量轴降序 -> 翻转为物理升序
        energy = np.asarray(params["energy"], dtype=np.float64)
        expected_energy = np.flip(energy)
        for line in lines:
            np.testing.assert_allclose(np.asarray(line.get_ydata(), dtype=np.float64), expected_energy)
        colours = {tuple(line.get_color()) if not isinstance(line.get_color(), str) else line.get_color() for line in lines}
        self.assertEqual(len(colours), 1)
        labels = [text.get_text() for text in axes.texts]
        self.assertEqual(labels, [f"{float(k):.2f}" for k in params["k"]])
        expected_xlim = (-0.1, max(1.25, (expected_curves - 1) * float(params["offset_step"]) + 1.1))
        self.assertAlmostEqual(axes.get_xlim()[0], expected_xlim[0], places=6)
        self.assertAlmostEqual(axes.get_xlim()[1], expected_xlim[1], places=6)
        self.assertIn(str(params["plot_title"]), axes.get_title())
        self.assertFalse(axes.yaxis_inverted())

    def test_render_honours_display_e_flip_and_keeps_last_result_on_stale_error(self):
        controller, page, _params = self._controller(descending=False, display_e_flip=True)
        self.assertTrue(controller._axes.yaxis_inverted())
        lines_before = len(controller._axes.get_lines())
        title_before = controller._axes.get_title()
        # 参数损坏时保留上次成功图并加警示标题
        page.provenance["params"] = {"schema": 1}
        controller.on_page_updated(page)
        self.assertIn("Showing the last valid result.", controller._axes.get_title())
        self.assertIn(title_before, controller._axes.get_title())
        self.assertEqual(len(controller._axes.get_lines()), lines_before)


if __name__ == "__main__":
    unittest.main()
