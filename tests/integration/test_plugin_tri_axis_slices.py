# -*- coding: utf-8 -*-
"""API 7 tri-axis slices on a real window with a synthetic API 7 plugin.

The plugin is installed into an isolated extension root in a temporary directory;
data is synthetic. Expected slices are computed independently with SciPy rotation
and NumPy sums, matching the existing canvas slice acceptance test.
"""
from __future__ import annotations

import copy
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication
from scipy.ndimage import rotate as scipy_rotate

from bandscope.extensions.plugin_host import PluginSession
from bandscope.extensions.plugin_manager import PluginManager
from tests.support.plugin_v7 import V7_PLUGIN_ID, install_v7
from tests.support.view_recipe import control_window, synthetic_npz


def assert_close(actual, expected):
    np.testing.assert_allclose(actual, expected, rtol=2e-6, atol=2e-6, equal_nan=True)


def rotate_linear(frame, angle):
    return scipy_rotate(
        np.asarray(frame, dtype=np.float32), float(angle), axes=(0, 1),
        reshape=False, order=1, mode="constant", cval=0.0, prefilter=True,
    )


class PluginTriAxisSliceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        self.ext_root = self.root / "extensions"
        install_v7(self.ext_root)
        self.manager = PluginManager(root=self.ext_root)
        self.addCleanup(self.manager.shutdown)
        self.manager.startup()
        self.record = self.manager.record(V7_PLUGIN_ID)
        self.assertTrue(self.record.ready, self.record.load_error)

        self.path = self.root / "source.npz"
        self.data = synthetic_npz(self.path, seed=4, descending=True)
        self.window = control_window()
        self.addCleanup(self.window.close)
        self.assertTrue(self.window.load_data(str(self.path)))
        identity = self.window.core.source_identity
        if identity is not None and identity.future is not None:
            identity.future.result(timeout=30)
        self.source_id = self.window.source_manager.active_id
        self.home_id = self.window.left_workspace.home_page_id
        self.session = PluginSession(self.window, manager=self.manager)
        self.addCleanup(self.session.shutdown)
        self.session.mount_cards(self.window.page_render)
        self.plugin = self.record.instance
        self.assertTrue(hasattr(self.plugin, "button"))
        self.workspace = self.window.left_workspace

    def _context(self, spec):
        raw, coords = self.window._get_display_state_for_spec(spec)
        if spec.page_kind == "axis_integral_crop":
            return self.window._get_axis_integral_crop_context(spec, raw, coords)
        return self.window._get_axis_integral_context(spec, raw, coords)

    def _expected(self, spec, angle):
        axis = int(spec.params["axis_index"])
        low, up = int(spec.params["low"]), int(spec.params["up"])
        rotated = rotate_linear(self.data[..., 0], angle)
        slices = [slice(None)] * 3
        slices[axis] = slice(low, up + 1)
        return np.sum(rotated[tuple(slices)], axis=axis, dtype=np.float64)

    def test_button_creates_xy_xz_yz_pages_with_same_source_and_correct_values(self):
        self.window.timeline_bar.set_rotation_angle(30.0)
        self.window.on_rotation_angle_changed()
        self.workspace.activate_page(self.home_id)

        self.plugin.button.click()
        receipt = self.plugin.last_receipt
        self.assertIsInstance(receipt, dict)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["status"], "succeeded")
        self.assertEqual(receipt["source_page_id"], self.home_id)
        self.assertEqual(receipt["registered"], 3)
        self.assertEqual(
            [item["plane"] for item in receipt["slices"]], ["xy", "xz", "yz"]
        )
        self.assertEqual(receipt["completed_planes"], ["xy", "xz", "yz"])

        snapshots = []
        for item, plane, axis_index in zip(receipt["slices"], ("XY", "XZ", "YZ"), (2, 1, 0)):
            with self.subTest(plane=item["plane"]):
                self.assertTrue(item["registered"])
                page_id = item["page_id"]
                self.assertIn(page_id, self.workspace.page_specs)
                self.assertEqual(self.window.source_manager.owner_of(page_id), self.source_id)
                spec = self.workspace.page_by_id(page_id)
                self.assertEqual(spec.page_kind, "axis_integral")
                self.assertEqual(spec.params["axis_index"], axis_index)
                self.assertEqual(spec.title, f"{plane} 切片")
                self.assertEqual(item["title"], spec.title)
                snapshot = copy.deepcopy(spec.params["source_3d"])
                snapshots.append(snapshot)
                self.assertEqual(snapshot["rotation_angle"], 30.0)
                self.assertEqual(snapshot["cache_page_id"], self.home_id)
                self.assertIn("clip_ranges", snapshot["params"])
                self.assertIn("time_interval", snapshot["params"])
                self.assert_close_data(spec, 30.0)

        self.assertEqual(snapshots[0], snapshots[1])
        self.assertEqual(snapshots[1], snapshots[2])

    def assert_close_data(self, spec, angle):
        expected = self._expected(spec, angle)
        context = self._context(spec)
        assert_close(context["data"], expected)

    def test_show_false_keeps_current_page_and_views_and_registers_under_source(self):
        self.workspace.activate_page(self.home_id)
        before_page_ids = set(self.workspace.page_specs)
        before_views = list(self.workspace.view_order)
        receipt = self.plugin.create_slices(self.home_id, show=False)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["registered"], 3)
        self.assertTrue(all(item["registered"] for item in receipt["slices"]))
        self.assertTrue(all(not item["view_opened"] for item in receipt["slices"]))
        self.assertEqual(self.workspace.current_spec().page_id, self.home_id)
        self.assertEqual(self.workspace.view_order, before_views)
        new_ids = [item["page_id"] for item in receipt["slices"]]
        self.assertTrue(set(new_ids).issubset(self.workspace.page_specs))
        self.assertEqual(len(set(new_ids)), 3)
        self.assertEqual(len(self.workspace.page_specs), len(before_page_ids) + 3)
        for page_id in new_ids:
            self.assertEqual(self.window.source_manager.owner_of(page_id), self.source_id)

    def test_show_true_opens_views_when_slots_available(self):
        self.workspace.activate_page(self.home_id)
        before_views = len(self.workspace.view_order)
        self.assertLess(before_views, 4)
        receipt = self.plugin.create_slices(self.home_id, show=True)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["registered"], 3)
        for item in receipt["slices"]:
            self.assertTrue(item["view_opened"])
            self.assertTrue(item["view_id"])
            self.assertEqual(self.workspace.view_for_page(item["page_id"]), item["view_id"])
        self.assertEqual(len(self.workspace.view_order), before_views + 3)

    def test_six_views_full_keeps_pages_and_marks_view_not_opened(self):
        self.workspace.activate_page(self.home_id)
        home_spec = self.workspace.page_by_id(self.home_id)
        while len(self.workspace.view_order) < 6:
            filler = self.window._build_canvas_axis_slice_spec(home_spec, 2)
            self.assertIsNotNone(filler)
            self.workspace.add_page_inactive(filler)
            self.assertIsNotNone(self.workspace.open_view_for_page(filler.page_id))
        self.assertEqual(len(self.workspace.view_order), 6)
        self.workspace.activate_page(self.home_id)
        before_pages = len(self.workspace.page_specs)
        receipt = self.plugin.create_slices(self.home_id, show=True)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["status"], "succeeded")
        self.assertEqual(receipt["registered"], 3)
        self.assertEqual(len(self.workspace.view_order), 6)
        self.assertEqual(len(self.workspace.page_specs), before_pages + 3)
        for item in receipt["slices"]:
            self.assertIn(item["page_id"], self.workspace.page_specs)
            self.assertFalse(item["view_opened"])
            self.assertEqual(item["code"], "max_views")
            self.assertIn("六个视图", item["message"])
            self.assertIn("关闭一格", item["message"])

    def test_2d_page_reports_not_3d_page_and_creates_no_pages(self):
        home_spec = self.workspace.page_by_id(self.home_id)
        slice_spec = self.window._build_canvas_axis_slice_spec(home_spec, 2)
        self.assertIsNotNone(slice_spec)
        self.workspace.add_page(slice_spec)
        self.assertEqual(self.workspace.current_spec().page_id, slice_spec.page_id)
        before = len(self.workspace.page_specs)
        receipt = self.plugin.create_slices()
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], "not_3d_page")
        self.assertIn("三维图", receipt["message"])
        self.assertEqual(len(self.workspace.page_specs), before)
        receipt = self.plugin.create_slices(slice_spec.page_id)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], "not_3d_page")
        self.assertEqual(len(self.workspace.page_specs), before)

    def test_deleted_page_and_closed_source_report_input_unavailable(self):
        self.workspace.activate_page(self.home_id)
        receipt = self.plugin.create_slices(self.home_id, planes=("xy",), show=False)
        self.assertTrue(receipt["ok"], receipt)
        page_id = receipt["slices"][0]["page_id"]
        self.assertIn(page_id, self.workspace.page_specs)
        before = len(self.workspace.page_specs)
        self.assertTrue(self.workspace.delete_pages([page_id]))
        receipt = self.plugin.create_slices(page_id)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], "input_unavailable")
        self.assertEqual(len(self.workspace.page_specs), before - 1)

        self.assertTrue(self.window.close_source(self.source_id))
        receipt = self.plugin.create_slices(self.home_id)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], "input_unavailable")

    def test_inactive_source_and_non_current_page_are_rejected(self):
        second_path = self.root / "second.npz"
        synthetic_npz(second_path, seed=9, descending=True)
        self.assertTrue(self.window.load_data(str(second_path)))
        active_b = self.window.source_manager.active_id
        self.assertNotEqual(active_b, self.source_id)
        source_a = self.window.source_manager.get(self.source_id)
        alias_a = source_a.alias
        before_b_pages = set(self.workspace.page_specs)
        before_b_views = list(self.workspace.view_order)
        before_a_pages = list(source_a.page_ids)

        receipt = self.plugin.create_slices(self.home_id, planes=("xy",), show=False)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["status"], "rejected")
        self.assertEqual(receipt["code"], "inactive_source")
        self.assertEqual(
            receipt["message"],
            f"这张图属于「{alias_a}」，它不是当前数据源。请先切回该数据源。",
        )
        self.assertEqual([item["plane"] for item in receipt["failed_planes"]], ["xy"])
        self.assertEqual([item["plane"] for item in receipt["slices"]], ["xy"])
        self.assertEqual(receipt["slices"][0]["code"], "inactive_source")
        self.assertTrue(all(not item["registered"] for item in receipt["slices"]))
        self.assertEqual(set(self.workspace.page_specs), before_b_pages)
        self.assertEqual(self.workspace.view_order, before_b_views)
        self.assertEqual(list(source_a.page_ids), before_a_pages)

        self.assertTrue(self.window.activate_source(self.source_id))
        self.workspace.activate_page(self.home_id)
        created = self.plugin.create_slices(self.home_id, planes=("xy",), show=False)
        self.assertTrue(created["ok"], created)
        other_page = created["slices"][0]["page_id"]
        self.workspace.activate_page(other_page)
        before_pages = len(self.workspace.page_specs)
        before_views = list(self.workspace.view_order)
        receipt = self.plugin.create_slices(self.home_id, planes=("xy",), show=False)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["status"], "rejected")
        self.assertEqual(receipt["code"], "not_current_page")
        self.assertEqual(
            receipt["message"], "这张图不是当前显示的图。请先切到它，再点这个按钮。"
        )
        self.assertEqual([item["plane"] for item in receipt["failed_planes"]], ["xy"])
        self.assertEqual([item["plane"] for item in receipt["slices"]], ["xy"])
        self.assertEqual(receipt["slices"][0]["code"], "not_current_page")
        self.assertEqual(len(self.workspace.page_specs), before_pages)
        self.assertEqual(self.workspace.view_order, before_views)

    def test_running_trial_of_installed_plugin_does_not_register_pages(self):
        from bandscope.extensions.projects import ProjectStore
        from bandscope.extensions.trial import TrialManager
        from tests.support.plugin_v7 import (
            V7_CAPABILITIES,
            V7_ENTRY_SOURCE,
            V7_PLUGIN_VERSION,
        )
        from tests.support.plugins import manifest_payload

        project_store = ProjectStore(
            root=self.root / "projects", extension_root=self.ext_root
        )
        project_store.create(
            V7_PLUGIN_ID,
            manifest=manifest_payload(
                V7_PLUGIN_ID,
                name="三向切片演示",
                version=V7_PLUGIN_VERSION,
                api_version=7,
                capabilities=list(V7_CAPABILITIES),
            ),
            files={"entry.py": V7_ENTRY_SOURCE},
        )
        trial = TrialManager(self.session, project_store)
        self.addCleanup(trial.shutdown)
        result = trial.load(V7_PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(result.state, "loaded", result.message)
        self.assertTrue(trial.is_trial_active(V7_PLUGIN_ID))
        record = self.manager.record(V7_PLUGIN_ID)
        self.assertEqual(record.origin, "installed")
        self.workspace.activate_page(self.home_id)
        before_pages = set(self.workspace.page_specs)
        before_views = list(self.workspace.view_order)
        bridge = self.session.host_for(V7_PLUGIN_ID)
        receipt = bridge.create_axis_slices()
        self.assertTrue(receipt["ok"], receipt)
        self.assertTrue(receipt["trial"])
        self.assertEqual(receipt["registered"], 0)
        self.assertEqual(receipt["completed_planes"], ["xy", "xz", "yz"])
        self.assertTrue(all(not item["registered"] for item in receipt["slices"]))
        self.assertTrue(all(item["page_id"] == "" for item in receipt["slices"]))
        self.assertEqual(set(self.workspace.page_specs), before_pages)
        self.assertEqual(self.workspace.view_order, before_views)
        ended = trial.end(V7_PLUGIN_ID)
        self.assertEqual(ended.state, "ended", ended.message)
        self.assertFalse(trial.is_trial_active(V7_PLUGIN_ID))

    def test_planes_retry_only_adds_missing_directions(self):
        self.workspace.activate_page(self.home_id)
        before = set(self.workspace.page_specs)
        first = self.plugin.create_slices(self.home_id, planes=("xy",), show=False)
        self.assertTrue(first["ok"], first)
        self.assertEqual([item["plane"] for item in first["slices"]], ["xy"])
        added_first = set(self.workspace.page_specs) - before
        self.assertEqual(len(added_first), 1)

        second = self.plugin.create_slices(self.home_id, planes=("xz", "yz"), show=False)
        self.assertTrue(second["ok"], second)
        self.assertEqual([item["plane"] for item in second["slices"]], ["xz", "yz"])
        added_second = set(self.workspace.page_specs) - before - added_first
        self.assertEqual(len(added_second), 2)
        self.assertEqual(len(set(self.workspace.page_specs)), len(before) + 3)
        for item in second["slices"]:
            spec = self.workspace.page_by_id(item["page_id"])
            self.assertEqual(spec.params["axis_index"], 1 if item["plane"] == "xz" else 0)


if __name__ == "__main__":
    unittest.main()
