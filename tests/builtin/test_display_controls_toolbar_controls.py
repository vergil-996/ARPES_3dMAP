# -*- coding: utf-8 -*-
"""Phase 3 显示控制工具条回归：重置/坐标/翻转/专注/3D 预设与底栏共享状态。"""
from __future__ import annotations

import copy
import os
import unittest
from dataclasses import replace
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5.QtWidgets import QWidget

from bandscope.builtin.display_controls import entry as display_entry
from bandscope.builtin.display_controls.entry import (
    STATE_SERVICE_ID,
    DisplayControlsPlugin,
    build_slot_contributions,
)
from bandscope.builtin.display_controls.state import (
    CAMERA_PRESET_ANGLES,
    DEFAULT_CAMERA_AZIMUTH,
    DEFAULT_CAMERA_ELEVATION,
)
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_WORKSPACE,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EXT_UI_SLOTS,
    PageRecord,
    WorkspaceReceipt,
)
from bandscope.contracts.ui import SlotContribution
from tests.builtin.test_display_controls_support import (
    ensure_app,
    make_harness_kernel,
    process_events,
)


class _FakeWorkspace:
    def __init__(self):
        self.emit = None
        self.pages = {}
        self.views = []
        self.active_page_id = None
        self.active_view_record = None
        self.calls = []
        self.zoom_calls = []

    def add_page(self, page, *, active=False, view_id="view-1", is_zoomed=False):
        self.pages[str(page.page_id)] = page
        view = SimpleNamespace(
            view_id=str(view_id),
            page_id=str(page.page_id),
            source_id=getattr(page, "source_id", None),
            is_zoomed=bool(is_zoomed),
        )
        self.views = [item for item in self.views if item.view_id != str(view_id)]
        self.views.append(view)
        if active:
            self.active_page_id = str(page.page_id)
            self.active_view_record = view
        return page

    def active_page(self):
        return self.pages.get(self.active_page_id)

    def get_page(self, page_id):
        return self.pages.get(str(page_id))

    def active_view(self):
        return self.active_view_record

    def list_views(self):
        return tuple(self.views)

    def list_pages(self, source_id=None):
        return tuple(self.pages.values())

    def list_sources(self):
        return ()

    def _store(self, page_id, params):
        page = self.pages.get(str(page_id))
        if page is None:
            return None
        provenance = copy.deepcopy(dict(page.provenance or {}))
        existing = dict(provenance.get("params") or {})
        existing.update(copy.deepcopy(dict(params)))
        provenance["params"] = existing
        updated = replace(page, provenance=provenance)
        self.pages[str(page_id)] = updated
        return updated

    def update_page_params(self, page_id, params, *, recompute=True):
        self.calls.append(
            {
                "page_id": str(page_id),
                "params": copy.deepcopy(dict(params)),
                "recompute": bool(recompute),
            }
        )
        updated = self._store(str(page_id), params)
        if updated is None:
            return WorkspaceReceipt(False, "page_not_found", "missing", page_id=str(page_id))
        if callable(self.emit):
            self.emit(
                EVENT_WORKSPACE_PAGE_UPDATED,
                {
                    "page_id": updated.page_id,
                    "source_id": updated.source_id,
                    "reason": "params",
                    "recompute": bool(recompute),
                    "page": updated,
                    "params": copy.deepcopy(dict(params)),
                },
            )
        return WorkspaceReceipt(True, "ok", "ok", page_id=updated.page_id, source_id=updated.source_id)

    def set_view_zoomed(self, view_id, zoomed):
        self.zoom_calls.append((str(view_id), bool(zoomed)))
        for view in self.views:
            if view.view_id == str(view_id):
                view.is_zoomed = bool(zoomed)
                if self.active_view_record is view:
                    self.active_view_record = view
                return WorkspaceReceipt(True, "ok", "ok", view_id=view.view_id, page_id=view.page_id)
        return WorkspaceReceipt(False, "view_not_found", "missing", view_id=str(view_id))

    def focus(self, page_id, view_id="view-1"):
        page = self.pages.get(str(page_id))
        self.active_page_id = str(page_id) if page is not None else None
        self.active_view_record = next(
            (view for view in self.views if view.view_id == str(view_id) and view.page_id == str(page_id)),
            None,
        )
        if callable(self.emit) and page is not None and self.active_view_record is not None:
            self.emit(
                EVENT_WORKSPACE_FOCUS_CHANGED,
                {
                    "view_id": self.active_view_record.view_id,
                    "page_id": page.page_id,
                    "source_id": page.source_id,
                },
            )


class _FakeCanvas:
    def __init__(self):
        self.show_axes = True
        self.reset_calls = []
        self.set_axes_calls = []
        self.refreshed = []

    def show_3d_axes(self):
        return bool(self.show_axes)

    def set_show_3d_axes(self, show):
        self.show_axes = bool(show)
        self.set_axes_calls.append(bool(show))
        return self.show_axes

    def reset_view_camera(self, view_id):
        self.reset_calls.append(str(view_id))

    def refresh_view(self, view_id):
        self.refreshed.append(str(view_id))


class _BackendPlugin:
    def __init__(self, workspace, canvas):
        self.workspace = workspace
        self.canvas = canvas

    def activate(self, ctx):
        self.workspace.emit = ctx.publish
        ctx.register_service(CORE_WORKSPACE, self.workspace, version="2.0")
        ctx.register_service(CORE_CANVAS, self.canvas, version="2.0")

    def deactivate(self):
        return None


class _ToolbarCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = make_harness_kernel()
        self.workspace = _FakeWorkspace()
        self.canvas = _FakeCanvas()
        self.page = PageRecord(
            page_id="page-1",
            source_id="s",
            parent_page_id=None,
            page_kind="builtin:home",
            owner_plugin_id="builtin.display_controls",
            title="home",
            provenance={"params": {"frame_index": 0}},
        )
        self.workspace.add_page(self.page, active=True, view_id="view-1")
        self.kernel.activate(
            _BackendPlugin(self.workspace, self.canvas),
            plugin_id="test.backend",
            version="2.0.0",
        )
        self.plugin = DisplayControlsPlugin()
        self.controls_instance = self.kernel.activate(
            self.plugin, plugin_id="builtin.display_controls", version="2.0.0"
        )
        self.ctx = self.controls_instance.context
        self.state = self.kernel.service(STATE_SERVICE_ID)
        self.parent = QWidget()

    def tearDown(self):
        try:
            self.parent.close()
            self.parent.deleteLater()
            process_events(self.app)
            self.kernel.shutdown()
        finally:
            process_events(self.app)

    def _make(self, factory):
        return factory(self.parent, self.ctx)

    def _params(self, page_id="page-1"):
        return dict(self.workspace.get_page(page_id).provenance["params"])


class ToolbarContributionTests(_ToolbarCase):
    def test_new_contributions_and_1x_button_geometry(self):
        contributions = {item.item_id: item for item in build_slot_contributions()}
        self.assertNotIn("builtin.display_controls:preset_3d", contributions)
        for item_id in (
            "anchor:tool.reset",
            "anchor:tool.flip",
            "anchor:tool.focus",
        ):
            self.assertEqual(contributions[item_id].slot_id, "canvas.floating_toolbar")
            self.assertIsNone(contributions[item_id].anchor)

        reset = self._make(display_entry.create_reset_button)
        self.assertEqual(reset.objectName(), "display_tool_reset")
        self.assertEqual(reset.size().width(), 28)
        self.assertEqual(reset.size().height(), 26)
        self.assertEqual(reset.accessibleName(), "重置视角")
        self.assertEqual(reset.toolTip(), "重置视角")
        self.assertFalse(reset.isCheckable())

        flip = self._make(display_entry.create_flip_button)
        self.assertEqual((flip.width(), flip.height()), (28, 26))
        self.assertEqual(flip.accessibleName(), "图像翻转")
        self.assertEqual(flip.toolTip(), "图像翻转")
        self.assertTrue(flip.isCheckable())

        focus = self._make(display_entry.create_focus_button)
        self.assertEqual((focus.width(), focus.height()), (28, 26))
        self.assertEqual(focus.accessibleName(), "专注画布")
        self.assertTrue(focus.isCheckable())
        self.assertIn("放大", focus.toolTip())

        rotation = self._make(display_entry.create_rotation_dial)
        self.assertEqual((rotation.width(), rotation.height()), (28, 26))
        self.assertEqual((rotation.toggle_button.width(), rotation.toggle_button.height()), (28, 26))

    def test_reset_button_calls_canvas_service_with_active_view(self):
        reset = self._make(display_entry.create_reset_button)
        reset.click()
        self.assertEqual(self.canvas.reset_calls, ["view-1"])

        page2 = PageRecord(
            page_id="page-2",
            source_id="s",
            parent_page_id=None,
            page_kind="builtin:home",
            owner_plugin_id="builtin.display_controls",
            title="second",
            provenance={"params": {}},
        )
        self.workspace.add_page(page2, active=True, view_id="view-2")
        reset.click()
        self.assertEqual(self.canvas.reset_calls, ["view-1", "view-2"])

    def test_focus_button_toggles_workspace_zoom_and_tooltip(self):
        focus = self._make(display_entry.create_focus_button)
        self.assertFalse(focus.isChecked())
        self.assertIn("放大", focus.toolTip())
        focus.click()
        self.assertEqual(self.workspace.zoom_calls, [("view-1", True)])
        self.assertTrue(self.workspace.active_view().is_zoomed)
        self.assertTrue(focus.isChecked())
        self.assertIn("恢复多视图", focus.toolTip())
        focus.click()
        self.assertEqual(self.workspace.zoom_calls, [("view-1", True), ("view-1", False)])
        self.assertFalse(self.workspace.active_view().is_zoomed)
        self.assertFalse(focus.isChecked())
        self.assertIn("放大", focus.toolTip())

    def test_camera_service_keeps_1x_angle_table(self):
        self.assertEqual(CAMERA_PRESET_ANGLES["xy"], (0.0, 89.999, 0.0))
        self.assertEqual(CAMERA_PRESET_ANGLES["xz"], (0.0, 0.0, 0.0))
        self.assertEqual(CAMERA_PRESET_ANGLES["yz"], (90.0, 0.0, 0.0))
        self.assertAlmostEqual(CAMERA_PRESET_ANGLES["3d"][0], DEFAULT_CAMERA_AZIMUTH)
        self.assertAlmostEqual(CAMERA_PRESET_ANGLES["3d"][1], DEFAULT_CAMERA_ELEVATION)

        # 当前距离保留。
        self.state.set_camera_pose("view-1", {"distance": 123.5})
        for preset, (azimuth, elevation, roll) in CAMERA_PRESET_ANGLES.items():
            pose = self.state.apply_camera_preset("view-1", preset)
            self.assertIsNotNone(pose, preset)
            self.assertAlmostEqual(pose["azimuth"], azimuth, places=6)
            self.assertAlmostEqual(pose["elevation"], elevation, places=6)
            self.assertAlmostEqual(pose["roll"], roll, places=6)
            self.assertAlmostEqual(pose["distance"], 123.5, places=6)
            stored = self._params()["camera_pose"]
            self.assertAlmostEqual(stored["elevation"], elevation, places=6)
            self.assertAlmostEqual(stored["distance"], 123.5, places=6)
        self.assertIsNone(self.state.apply_camera_preset("view-1", "nope"))

        self.state.apply_camera_preset("view-1", "3d")
        stored = self._params()["camera_pose"]
        self.assertAlmostEqual(stored["azimuth"], DEFAULT_CAMERA_AZIMUTH, places=6)
        self.assertAlmostEqual(stored["elevation"], DEFAULT_CAMERA_ELEVATION, places=6)
        self.assertEqual(self.workspace.calls[-1]["params"].keys(), {"camera_pose"})
        self.assertFalse(self.workspace.calls[-1]["recompute"])


class SharedViewControlsTests(_ToolbarCase):
    def test_flip_button_and_bottom_bar_share_state_and_write_only_e_flipped(self):
        flip_button = self._make(display_entry.create_flip_button)
        timeline = self._make(display_entry.create_timeline_bar)
        self.assertFalse(flip_button.isChecked())
        self.assertFalse(timeline.bar.switch_flip.isChecked())
        self.assertEqual(timeline.bar.switch_flip.toolTip(), flip_button.toolTip())

        self.workspace.calls.clear()
        flip_button.click()
        self.assertTrue(flip_button.isChecked())
        self.assertTrue(timeline.bar.switch_flip.isChecked())
        self.assertTrue(self.state.e_flipped())
        self.assertEqual(len(self.workspace.calls), 1)
        call = self.workspace.calls[-1]
        self.assertEqual(call["page_id"], "page-1")
        self.assertEqual(call["params"], {"e_flipped": True})
        self.assertFalse(call["recompute"])
        # 其他页面参数与读取到的原始数据不变；仅翻转显示方向。
        self.assertEqual(self._params()["frame_index"], 0)
        self.assertTrue(self._params()["e_flipped"])
        self.assertIn("view-1", self.canvas.refreshed)

        # 底栏开关翻转 -> 悬浮栏按钮同步；两次翻转回到原方向。
        timeline.bar.switch_flip.setChecked(False)
        self.assertFalse(flip_button.isChecked())
        self.assertFalse(self.state.e_flipped())
        self.assertFalse(self._params()["e_flipped"])
        self.assertEqual(self._params()["frame_index"], 0)
        self.assertEqual(self.workspace.calls[-1]["params"], {"e_flipped": False})
        self.assertFalse(self.workspace.calls[-1]["recompute"])
        self.assertEqual(
            {key for call in self.workspace.calls for key in call["params"].keys()},
            {"e_flipped"},
        )

    def test_rotation_input_and_tooltips_shared_between_bottom_bar_and_toolbar(self):
        timeline = self._make(display_entry.create_timeline_bar)
        rotation = self._make(display_entry.create_rotation_dial)
        self.assertEqual(timeline.bar.edit_rotation.toolTip(), rotation.toggle_button.toolTip())
        self.assertEqual(timeline.bar.edit_rotation.toolTip(), "Kx–Ky 平面旋转 0°")

        # 底栏输入 -7.5° 并提交 -> 悬浮栏旋钮/角度/提示同步，写入页面 rotation_deg。
        timeline.bar.edit_rotation.lineEdit().setText("-7.5")
        timeline.bar.edit_rotation.editingFinished.emit()
        self.assertAlmostEqual(self.state.rotation("view-1").angle, -7.5)
        self.assertAlmostEqual(rotation.edit_rotation.value(), -7.5)
        self.assertAlmostEqual(rotation.dial.angle(), -7.5)
        expected_tip = "Kx–Ky 平面旋转 −7.5°"
        self.assertEqual(timeline.bar.edit_rotation.toolTip(), expected_tip)
        self.assertEqual(rotation.toggle_button.toolTip(), expected_tip)
        self.assertEqual(rotation.edit_rotation.toolTip(), expected_tip)
        self.assertAlmostEqual(timeline.export_state()["rotation_angle"], -7.5)
        self.assertAlmostEqual(self._params()["rotation_deg"], -7.5)

        # 悬浮栏圆盘预览/提交 -> 底栏输入框与导出状态同步。
        rotation.dial.angle_changed.emit(30.0)
        self.assertAlmostEqual(timeline.bar.edit_rotation.value(), 30.0)
        self.assertEqual(timeline.bar.edit_rotation.toolTip(), "Kx–Ky 平面旋转 30°")
        self.assertAlmostEqual(timeline.export_state()["rotation_angle"], 30.0)
        rotation.dial.drag_finished.emit(30.0)
        self.assertAlmostEqual(self.state.rotation("view-1").angle, 30.0)
        self.assertAlmostEqual(timeline.export_state()["rotation_angle"], 30.0)
        self.assertAlmostEqual(self._params()["rotation_deg"], 30.0)

        # 状态恢复只回写共享控件，不触发页面写回/预览提交。
        calls_before = len(self.workspace.calls)
        timeline.restore_state({"switch_flip": True, "rotation_angle": 12.5})
        self.assertEqual(len(self.workspace.calls), calls_before)
        exported = timeline.export_state()
        self.assertTrue(exported["switch_flip"])
        self.assertAlmostEqual(exported["rotation_angle"], 12.5)
        self.assertAlmostEqual(rotation.edit_rotation.value(), 12.5)
        self.assertAlmostEqual(rotation.dial.angle(), 12.5)
        self.assertEqual(rotation.toggle_button.toolTip(), "Kx–Ky 平面旋转 12.5°")
        self.assertEqual(timeline.bar.edit_rotation.toolTip(), rotation.toggle_button.toolTip())

    def test_toolbar_state_events_follow_active_view(self):
        timeline = self._make(display_entry.create_timeline_bar)
        flip_button = self._make(display_entry.create_flip_button)
        page2 = PageRecord(
            page_id="page-2",
            source_id="s",
            parent_page_id=None,
            page_kind="builtin:home",
            owner_plugin_id="builtin.display_controls",
            title="second",
            provenance={"params": {"e_flipped": True, "rotation_deg": 15.0}},
        )
        self.workspace.add_page(page2, view_id="view-2")
        self.workspace.focus("page-2", view_id="view-2")
        self.state.set_active("view-2", "page-2")
        self.state.load_page_state("page-2", {"e_flipped": True, "rotation_deg": 15.0}, view_id="view-2")
        self.assertTrue(flip_button.isChecked())
        self.assertTrue(timeline.bar.switch_flip.isChecked())
        self.assertAlmostEqual(timeline.bar.edit_rotation.value(), 15.0)


if __name__ == "__main__":
    unittest.main()
