# -*- coding: utf-8 -*-
"""R6B-CropSelection：迁移后的裁剪/框选控制器与浮窗行为（原 ui 控件测试等价覆盖）。"""
from __future__ import annotations

import os
import unittest
from dataclasses import replace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from PyQt5.QtCore import QEvent, QPoint, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog, QPushButton, QWidget

from bandscope.core.crop_model import CropSelection
from bandscope.core.page_selections import PageSelections
from bandscope.builtin.crop_selection.crop_controls import (
    CropController,
    CropPopup,
)
from bandscope.builtin.crop_selection.selection_box_controls import (
    SelectionBoxController,
    SelectionBoxPopup,
)
from tests.builtin.test_canvas_helpers import ensure_app
from tests.builtin.test_crop_selection_support import (
    axes_for_snapshot,
    full_axis_specs,
    make_map_snapshot,
    make_volume_snapshot,
)
from bandscope.builtin.crop_selection.model import build_crop_context


def line_context():
    return {
        "view": "1d",
        "x_data": np.arange(5.0),
        "y_data": np.arange(5.0),
        "xlabel": "Delay (ps)",
    }


def map_context(**kwargs):
    snapshot = make_map_snapshot(**kwargs)
    return build_crop_context(snapshot, full_axes=axes_for_snapshot(snapshot))


def volume_context(**kwargs):
    snapshot = make_volume_snapshot(**kwargs)
    return build_crop_context(snapshot, full_axes=axes_for_snapshot(snapshot))


class CropControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.parent = QWidget()
        self.parent.show()
        self.controller = CropController(self.parent)
        self.context = line_context()
        self.controller.activate("a", self.context)

    def tearDown(self):
        self.controller.dispose()
        self.parent.close()
        self.parent.deleteLater()

    def test_curve_popup_exposes_only_two_x_fields_and_crop(self):
        popup = self.controller.popup
        self.controller.enabled = True
        self.controller.ensure_draft()
        self.assertEqual(len(popup.edits), 6)
        self.assertIn("Delay", popup.labels[0].text())
        self.assertTrue(all(edit.isEnabled() for edit in popup.edits[:2]))
        self.assertTrue(all(edit.isHidden() and not edit.isEnabled() for edit in popup.edits[2:]))
        self.assertTrue(popup.erase_button.isHidden())
        self.assertFalse(popup.erase_button.isEnabled())
        self.assertEqual(popup.title_label.text(), "裁剪范围")

    def test_popup_offers_crop_and_erase_only(self):
        popup = self.controller.popup
        self.controller.enabled = True
        self.controller.ensure_draft()
        self.controller.activate("image", map_context())
        self.controller.ensure_draft()
        self.assertFalse(popup.erase_button.isHidden())
        self.assertTrue(all(edit.isEnabled() for edit in popup.edits[:4]))
        self.assertFalse(any(edit.isEnabled() for edit in popup.edits[4:]))
        self.assertEqual(popup.crop_button.text(), "裁剪")
        self.assertEqual(popup.erase_button.text(), "置空")
        self.assertTrue(popup.crop_button.isEnabled())
        self.assertTrue(popup.erase_button.isEnabled())
        self.assertFalse(hasattr(popup, "remove_button"))
        self.assertFalse(hasattr(popup, "apply_button"))
        applied = []
        self.controller.apply_requested.connect(applied.append)
        popup.crop_button.click()
        popup.erase_button.click()
        self.assertEqual(applied, ["crop", "erase"])
        self.controller.set_selection(None)
        self.assertFalse(popup.crop_button.isEnabled())
        self.assertFalse(popup.erase_button.isEnabled())

    def test_valid_edits_emit_once_and_invalid_edits_never_apply(self):
        self.controller.enabled = True
        self.controller.ensure_draft()
        changes, applications = [], []
        self.controller.selection_changed.connect(lambda: changes.append(True))
        self.controller.apply_requested.connect(applications.append)
        self.controller.popup.edits[0].setText("1")
        self.assertTrue(self.controller.commit_edits())
        self.assertEqual(changes, [True])
        self.assertEqual(self.controller.selection.bounds[0], 1)
        self.controller.popup.edits[1].setText("nan")
        self.controller.popup.crop_button.click()
        self.assertEqual(applications, [])
        self.assertEqual(self.controller.selection.bounds[1], 3.6)
        self.assertTrue(self.controller.popup.error_label.text())

    def test_activate_only_restores_and_ensure_draft_creates_one_draft(self):
        self.assertIsNone(self.controller.selection)
        draft = self.controller.ensure_draft()
        self.assertIsNotNone(draft)
        self.assertEqual(self.controller.selection, draft)
        self.assertEqual(draft.bounds, (0.4, 3.6))
        self.assertEqual(self.controller.ensure_draft(), draft)
        self.controller.activate("b", self.context)
        self.assertIsNone(self.controller.selection)
        self.controller.activate("a", self.context)
        self.assertEqual(self.controller.selection, draft)

    def test_drafts_are_per_page_while_mode_is_global(self):
        self.controller.enabled = True
        original = replace(self.controller.ensure_draft(), bounds=(1, 3))
        self.controller.set_selection(original)
        self.controller.activate("b", self.context)
        self.assertIsNone(self.controller.selection)
        other = self.controller.ensure_draft()
        self.assertEqual(other.bounds, (0.4, 3.6))
        self.controller.activate("a", self.context, e_flip=True)
        self.assertEqual(self.controller.selection.bounds, original.bounds)
        self.assertTrue(self.controller.selection.e_flip)
        self.assertTrue(self.controller.enabled)

    def test_2d_default_is_inset_and_restored_exactly_after_flip(self):
        context = map_context()
        controller = CropController(self.parent)
        self.addCleanup(controller.dispose)
        controller.activate("map-page", context, e_flip=False)
        self.assertIsNone(controller.selection)
        draft = controller.ensure_draft()
        # X [0..5], Y [10..50]：二维内缩一成。
        self.assertEqual(draft.bounds, (0.5, 4.5, 14.0, 46.0))
        self.assertEqual(draft.view, "2d")
        self.assertEqual(draft.axes, ("X", "Y"))
        saved = replace(draft, bounds=(-2.0, 12.0, -3.0, 53.0))
        controller.set_selection(saved, notify=False)
        controller.activate("map-page", context, e_flip=True)
        self.assertEqual(controller.selection.bounds, saved.bounds)
        self.assertTrue(controller.selection.e_flip)
        # None 上下文保留缓存：再次 ensure_draft 仍按已存草稿。
        controller.activate("map-page", None, e_flip=True)
        self.assertEqual(controller.selection.bounds, saved.bounds)

    def test_volume_default_is_full_domain_and_flip_keeps_absolute_bounds(self):
        context = volume_context()
        controller = CropController(self.parent)
        self.addCleanup(controller.dispose)
        controller.activate("vol", context, e_flip=False)
        draft = controller.ensure_draft()
        self.assertEqual(draft.view, "3d")
        self.assertEqual(draft.axes, ("X", "Y", "E"))
        self.assertEqual(draft.bounds, (-2.0, 2.0, 0.0, 3.0, 0.0, 2.0))
        shifted = replace(draft, bounds=(-1.0, 1.0, 1.0, 2.0, 0.0, 1.0))
        controller.set_selection(shifted, notify=False)
        controller.activate("vol", context, e_flip=True)
        self.assertEqual(controller.selection.bounds, shifted.bounds)
        self.assertTrue(controller.selection.e_flip)

    def test_ensure_draft_uses_cached_context_after_contextless_activate(self):
        context = map_context()
        self.controller.activate("image", context, e_flip=True)
        self.assertIsNone(self.controller.selection)
        draft = self.controller.ensure_draft()
        self.assertEqual(draft.bounds, (0.5, 4.5, 14.0, 46.0))
        self.assertTrue(draft.e_flip)
        for _ in range(3):
            self.controller.activate("image", context, e_flip=True)
            self.assertEqual(self.controller.selection, draft)
        self.controller.activate("image", None, e_flip=True)
        self.assertEqual(self.controller.selection, draft)
        self.controller.set_selection(None, notify=False)
        restored = self.controller.ensure_draft()
        self.assertIsNotNone(restored)
        self.assertEqual(restored.bounds, draft.bounds)
        self.controller.activate("missing", None)
        self.assertIsNone(self.controller.selection)
        self.assertIsNotNone(self.controller.selection_for_page("image"))

    def test_remove_page_and_clear_drop_drafts(self):
        self.controller.enabled = True
        first = replace(self.controller.ensure_draft(), bounds=(1, 3))
        self.controller.set_selection(first, notify=False)
        self.controller.activate("b", self.context)
        self.assertIsNotNone(self.controller.ensure_draft())
        self.controller.remove_page("a")
        self.assertIsNone(self.controller.selection_for_page("a"))
        self.assertIsNotNone(self.controller.selection_for_page("b"))
        self.controller.remove_page("b")
        self.assertIsNone(self.controller.page_id)
        self.assertIsNone(self.controller.selection)
        self.assertFalse(self.controller.enabled)
        self.controller.clear()
        self.controller.activate("a", self.context)
        self.assertIsNone(self.controller.selection)

    def test_popup_clamps_to_screen_and_escape_preserves_draft(self):
        popup = self.controller.popup
        self.controller.enabled = True
        self.controller.activate("image", map_context())
        self.controller.ensure_draft()
        screen = self.app.primaryScreen().availableGeometry()
        popup.show_at(screen.bottomRight())
        self.assertLessEqual(popup.geometry().right(), screen.right())
        self.assertLessEqual(popup.geometry().bottom(), screen.bottom())
        selection = self.controller.selection
        QTest.keyClick(popup.edits[0], Qt.Key_Escape)
        self.assertFalse(popup.isVisible())
        self.assertEqual(self.controller.selection, selection)
        self.assertTrue(self.controller.enabled)

    def test_popup_drag_remembers_position_per_view(self):
        popup = self.controller.popup
        popup.show_at(QPoint(120, 120), view_key="v1")
        start = popup.pos()
        origin = QPoint(10, 10)
        global_start = popup.mapToGlobal(origin)
        delta = QPoint(20, 20)
        for event in (
            QMouseEvent(QEvent.MouseButtonPress, origin, global_start, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier),
            QMouseEvent(QEvent.MouseMove, origin + delta, global_start + delta, Qt.NoButton, Qt.LeftButton, Qt.NoModifier),
            QMouseEvent(QEvent.MouseButtonRelease, origin + delta, global_start + delta, Qt.LeftButton, Qt.NoButton, Qt.NoModifier),
        ):
            QApplication.sendEvent(popup, event)
        self.assertEqual(popup.pos(), start + delta)
        popup.hide()
        popup.show_near(None, view_key="v1")
        self.assertEqual(popup.pos(), start + delta)
        popup.hide()
        popup.show_near(None, view_key="v2")
        self.assertNotEqual(popup.pos(), start + delta)

    def test_popup_yields_to_a_host_owned_dialog_and_comes_back(self):
        popup = self.controller.popup
        popup.show_at(QPoint(10, 10))
        self.assertTrue(popup.isVisible())
        dialog = QDialog(self.parent)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        for _ in range(3):
            QApplication.processEvents()
        self.assertFalse(popup.isVisible())
        dialog.close()
        for _ in range(3):
            QApplication.processEvents()
        self.assertTrue(popup.isVisible())

    def test_popup_never_leaks_when_host_is_minimized(self):
        """宿主最小化期间，哪怕让位对话框关闭触发重新同步，浮窗也不能回到桌面。"""
        popup = self.controller.popup
        popup.show_at(QPoint(10, 10))
        self.assertTrue(popup.isVisible())

        dialog = QDialog(self.parent)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        for _ in range(3):
            QApplication.processEvents()
        self.assertFalse(popup.isVisible())

        self.parent.showMinimized()
        for _ in range(3):
            QApplication.processEvents()
        QTest.qWait(20)
        self.app.processEvents()
        self.assertTrue(self.parent.isMinimized())

        dialog.close()
        for _ in range(3):
            QApplication.processEvents()
        QTest.qWait(20)
        self.app.processEvents()
        self.assertFalse(popup.isVisible())
        # 最小化期间直接请求显示也不能露出。
        popup.show_at(QPoint(30, 30))
        self.assertFalse(popup.isVisible())

        self.parent.showNormal()
        for _ in range(3):
            QApplication.processEvents()
        QTest.qWait(20)
        self.app.processEvents()
        self.assertFalse(self.parent.isMinimized())
        self.assertTrue(popup.isVisible())

    def test_dispose_safe_and_removes_app_filter(self):
        controller = CropController(self.parent)
        controller.activate("a", line_context())
        controller.popup.show_at(QPoint(10, 10))
        controller.dispose()
        controller.dispose()
        self.assertFalse(controller.popup.isVisible())


class SelectionBoxControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.parent = QWidget()
        self.parent.show()
        self.stores = PageSelections()
        self.controller = SelectionBoxController(self.parent, page_selections=self.stores)
        self.context = map_context()
        self.controller.activate("a", self.context)

    def tearDown(self):
        self.controller.dispose()
        self.parent.close()
        self.parent.deleteLater()

    def _add(self, page_id="a"):
        self.controller.activate(page_id, self.context)
        return self.controller.add_selection()

    def test_each_page_keeps_its_own_id_pool_and_refills_smallest_free_number(self):
        first = self.controller.add_selection()
        second = self.controller.add_selection()
        third = self.controller.add_selection()
        self.assertEqual([first, second, third], [1, 2, 3])
        self.controller.activate("b", self.context)
        self.assertEqual(self.controller.add_selection(), 1)
        self.controller.activate("a", self.context)
        self.assertTrue(self.controller.remove_selection(2))
        self.assertEqual(self.controller.add_selection(), 2)
        self.assertEqual(
            [entry.selection_id for entry in self.controller.entries_for_page("a")],
            [1, 3, 2],
        )
        self.assertEqual(
            [entry.selection_id for entry in self.controller.entries_for_page("b")],
            [1],
        )

    def test_removing_active_box_activates_adjacent_box(self):
        for _ in range(3):
            self.controller.add_selection()
        self.assertEqual(self.controller.active_selection_id, 3)
        self.controller.activate_selection(2)
        self.assertTrue(self.controller.remove_selection(2))
        self.assertEqual(self.controller.active_selection_id, 3)
        self.controller.activate_selection(3)
        self.assertTrue(self.controller.remove_selection(3))
        self.assertEqual(self.controller.active_selection_id, 1)
        self.assertTrue(self.controller.remove_selection(1))
        self.assertIsNone(self.controller.active_selection_id)

    def test_labels_default_to_number_and_rename_updates_title_and_editor(self):
        selection_id = self.controller.add_selection()
        self.assertEqual(self.controller.selection_label(selection_id), f"Z{selection_id}")
        popup = self.controller.popup
        self.assertEqual(popup.title_label.text(), f"框选范围 Z{selection_id}")
        changed = []
        self.controller.entries_changed.connect(lambda: changed.append(True))
        self.assertTrue(self.controller.set_name(selection_id, "  Γ点  "))
        self.assertEqual(self.controller.selection_name(selection_id), "Γ点")
        self.assertEqual(self.controller.selection_label(selection_id), "Γ点")
        self.assertEqual(popup.title_label.text(), "框选范围 Γ点")
        self.assertEqual(popup.name_edit.text(), "Γ点")
        self.assertEqual(changed, [True])
        # 名称未变是 no-op。
        self.assertFalse(self.controller.set_name(selection_id, "Γ点"))
        self.assertFalse(self.controller.set_name(999, "x"))

    def test_typing_name_emits_only_entries_changed(self):
        selection_id = self.controller.add_selection()
        selections, entries = [], []
        self.controller.selection_changed.connect(lambda: selections.append(True))
        self.controller.entries_changed.connect(lambda: entries.append(True))
        self.controller.popup.name_edit.setText("新名称")
        self.controller.popup.name_edited.emit("新名称")
        self.assertEqual(entries, [True])
        self.assertEqual(selections, [])
        self.assertEqual(self.controller.selection_name(selection_id), "新名称")

    def test_renaming_non_active_box_leaves_popup_on_active_box(self):
        first = self.controller.add_selection()
        second = self.controller.add_selection()
        self.controller.set_name(first, "区域一")
        self.assertEqual(self.controller.active_selection_id, second)
        self.assertEqual(self.controller.popup.name_edit.text(), "")
        self.assertEqual(self.controller.popup.title_label.text(), f"框选范围 Z{second}")

    def test_popup_labels_six_fields_and_offers_only_remove(self):
        self.controller.add_selection()
        popup = self.controller.popup
        self.assertEqual(len(popup.edits), 6)
        self.assertIn("kx", popup.labels[0].text())
        self.assertIn("ky", popup.labels[2].text())
        self.assertTrue(all(edit.isEnabled() for edit in popup.edits[:4]))
        self.assertFalse(any(edit.isEnabled() for edit in popup.edits[4:]))
        self.assertEqual(popup.remove_button.text(), "移除选区")
        self.assertTrue(popup.remove_button.isEnabled())
        self.assertFalse(hasattr(popup, "crop_button"))
        self.assertFalse(hasattr(popup, "erase_button"))

    def test_popup_starts_disabled_without_box_and_remove_button_works(self):
        self.controller.activate("empty", self.context)
        popup = self.controller.popup
        self.assertFalse(popup.remove_button.isEnabled())
        self.assertEqual(popup.title_label.text(), "框选范围")
        selection_id = self.controller.add_selection()
        self.assertTrue(popup.remove_button.isEnabled())
        popup.show_at(QPoint(20, 20))
        popup.remove_button.click()
        self.assertIsNone(self.controller.entry(selection_id))
        self.assertFalse(popup.isVisible())

    def test_commit_edits_writes_back_active_box_and_honours_errors(self):
        selection_id = self.controller.add_selection()
        popup = self.controller.popup
        changes = []
        self.controller.selection_changed.connect(lambda: changes.append(True))
        popup.edits[0].setText("0.0")
        popup.edits[1].setText("2.0")
        popup.edits[2].setText("15.0")
        popup.edits[3].setText("45.0")
        self.assertTrue(self.controller.commit_edits())
        self.assertEqual(changes, [True])
        self.assertEqual(self.controller.selection.bounds, (0.0, 2.0, 15.0, 45.0))
        # 无变化的提交不重复通知。
        self.assertTrue(self.controller.commit_edits())
        self.assertEqual(len(changes), 1)
        popup.edits[1].setText("nan")
        self.assertFalse(self.controller.commit_edits())
        self.assertTrue(popup.error_label.text())
        self.assertEqual(self.controller.selection.bounds, (0.0, 2.0, 15.0, 45.0))

    def test_editing_only_touches_the_active_box(self):
        first = self.controller.add_selection()
        second = self.controller.add_selection()
        popup = self.controller.popup
        for edit, value in zip(popup.edits[:4], (1.0, 2.0, 20.0, 30.0)):
            edit.setText(str(value))
        self.assertTrue(self.controller.commit_edits())
        self.assertEqual(self.controller.entry(first).selection.bounds, (0.5, 4.5, 14.0, 46.0))
        self.assertEqual(self.controller.entry(second).selection.bounds, (1.0, 2.0, 20.0, 30.0))

    def test_set_selection_updates_active_box_and_notifies_once(self):
        selection_id = self.controller.add_selection()
        changes = []
        self.controller.selection_changed.connect(lambda: changes.append(True))
        updated = replace(self.controller.selection, bounds=(1.0, 3.5, 12.0, 40.0))
        self.controller.set_selection(updated)
        self.assertEqual(changes, [True])
        self.assertEqual(self.controller.entry(selection_id).selection, updated)
        self.assertEqual(self.controller.selection, updated)
        # None 取消活动编号但不删除条目。
        self.controller.set_selection(None)
        self.assertIsNone(self.controller.active_selection_id)
        self.assertIsNotNone(self.controller.entry(selection_id))

    def test_activate_restores_boxes_active_without_creating(self):
        first = self.controller.add_selection()
        second = self.controller.add_selection()
        self.controller.activate("b", self.context)
        self.assertEqual(self.controller.entries_for_page("b"), ())
        self.assertIsNone(self.controller.selection)
        self.controller.activate("a", self.context)
        self.assertEqual(self.controller.active_selection_id, second)
        self.assertEqual(
            [entry.selection_id for entry in self.controller.entries_for_page("a")],
            [first, second],
        )

    def test_activate_reorients_flip_and_clears_stale_view(self):
        selection_id = self.controller.add_selection()
        self.assertFalse(self.controller.selection.e_flip)
        self.controller.activate("a", self.context, e_flip=True)
        self.assertTrue(self.controller.entry(selection_id).selection.e_flip)
        # 页面换成不同视图/坐标轴：旧盒框整页清掉。
        self.controller.activate("c", line_context())
        self.controller.add_selection()
        self.controller.activate("c", map_context())
        self.assertEqual(self.controller.entries_for_page("c"), ())

    def test_deactivate_keeps_pages_and_remove_page_only_clears_that_page(self):
        first = self.controller.add_selection()
        self.controller.activate("b", self.context)
        self.controller.add_selection()
        self.controller.deactivate()
        self.assertFalse(self.controller.enabled)
        self.assertEqual(len(self.controller.entries_for_page("a")), 1)
        self.assertEqual(len(self.controller.entries_for_page("b")), 1)
        self.controller.activate("a", self.context)
        self.assertEqual(self.controller.active_selection_id, first)
        self.controller.remove_page("a")
        self.assertEqual(self.controller.entries_for_page("a"), ())
        self.assertEqual(len(self.controller.entries_for_page("b")), 1)
        self.controller.clear()
        self.assertEqual(self.controller.entries_for_page("b"), ())

    def test_update_activate_add_remove_rename_emit_expected_signals(self):
        selections, entries = [], []
        self.controller.selection_changed.connect(lambda: selections.append(True))
        self.controller.entries_changed.connect(lambda: entries.append(True))
        first = self.controller.add_selection()
        self.assertEqual((len(selections), len(entries)), (1, 1))
        self.controller.update_selection(first, replace(self.controller.selection, bounds=(0.5, 4.0, 15.0, 40.0)))
        self.assertEqual((len(selections), len(entries)), (2, 1))
        second = self.controller.add_selection()
        self.assertEqual((len(selections), len(entries)), (3, 2))
        self.controller.activate_selection(first)
        self.assertEqual((len(selections), len(entries)), (4, 2))
        self.controller.set_name(first, "峰 A")
        self.assertEqual(entries[-1], True)
        self.assertTrue(self.controller.remove_selection(second))
        self.assertEqual((len(selections), len(entries)), (5, 4))

    def test_labels_default_to_number_placeholder_and_clearing_name(self):
        selection_id = self.controller.add_selection()
        self.assertEqual(self.controller.selection_name(selection_id), "")
        self.assertEqual(self.controller.selection_label(selection_id), "Z1")
        self.assertEqual(self.controller.entry(selection_id).label, "Z1")
        self.assertEqual(self.controller.popup.name_edit.text(), "")
        self.assertEqual(self.controller.popup.name_edit.placeholderText(), "Z1")
        self.assertTrue(self.controller.set_name(selection_id, "区域A"))
        self.assertEqual(self.controller.selection_name(selection_id), "区域A")
        self.assertEqual(self.controller.selection_label(selection_id), "区域A")
        self.assertEqual(self.controller.entry(selection_id).label, "区域A")
        self.assertEqual(self.controller.popup.title_label.text(), "框选范围 区域A")
        self.assertEqual(self.controller.popup.name_edit.text(), "区域A")
        self.assertTrue(self.controller.set_name(selection_id, ""))
        self.assertEqual(self.controller.selection_name(selection_id), "")
        self.assertEqual(self.controller.selection_label(selection_id), "Z1")
        self.assertEqual(self.controller.popup.title_label.text(), "框选范围 Z1")
        self.assertEqual(self.controller.popup.name_edit.text(), "")
        self.assertEqual(self.controller.popup.name_edit.placeholderText(), "Z1")

    def test_popup_fields_labels_and_disabled_defaults_match_legacy_contract(self):
        self.controller.activate("line", line_context())
        popup = self.controller.popup
        self.assertEqual(popup.objectName(), "selection_box_popup")
        self.assertFalse(popup.remove_button.isEnabled())
        self.assertFalse(popup.name_edit.isEnabled())
        self.assertEqual(popup.title_label.text(), "框选范围")
        self.assertFalse(any(edit.isEnabled() for edit in popup.edits))
        self.controller.add_selection()
        self.assertEqual(popup.title_label.text(), "框选范围 Z1")
        self.assertEqual(len(popup.edits), 6)
        self.assertEqual(len(popup.labels), 6)
        self.assertEqual(
            [label.text() for label in popup.labels[:4]],
            [
                "Delay (ps) 下限",
                "Delay (ps) 上限",
                "Intensity (a.u.) 下限",
                "Intensity (a.u.) 上限",
            ],
        )
        self.assertTrue(all(edit.isEnabled() for edit in popup.edits[:4]))
        self.assertFalse(any(edit.isEnabled() for edit in popup.edits[4:]))
        self.assertTrue(all(edit.text() == "—" for edit in popup.edits[4:]))
        self.assertTrue(
            all("无对应维度" in label.text() for label in popup.labels[4:])
        )
        self.assertEqual(popup.edits[0].text(), "0")
        self.assertEqual(popup.edits[1].text(), "4")
        self.assertTrue(popup.name_edit.isEnabled())
        self.assertEqual(
            [button.text() for button in popup.findChildren(QPushButton)],
            ["移除选区"],
        )
        self.assertEqual(popup.actions_layout.count(), 1)
        for legacy in ("crop_button", "erase_button", "apply_button"):
            self.assertFalse(hasattr(popup, legacy))

    def test_invalid_edits_reject_all_error_cases_and_clear_error_after_commit(self):
        selection_id = self.controller.add_selection()
        original = self.controller.entry(selection_id).selection
        changes, entries = [], []
        self.controller.selection_changed.connect(lambda: changes.append(True))
        self.controller.entries_changed.connect(lambda: entries.append(True))
        for text in ("abc", "nan"):
            self.controller.popup.edits[0].setText(text)
            self.assertFalse(self.controller.commit_edits())
            self.assertTrue(self.controller.popup.error_label.text())
            self.assertEqual(self.controller.entry(selection_id).selection, original)
            self.assertEqual(changes, [])
            self.assertEqual(entries, [])
        self.controller.popup.edits[0].setText("3")
        self.controller.popup.edits[1].setText("1")
        self.assertFalse(self.controller.commit_edits())
        self.assertTrue(self.controller.popup.error_label.text())
        self.assertEqual(self.controller.entry(selection_id).selection, original)
        self.controller.popup.edits[0].setText("1")
        self.controller.popup.edits[1].setText("2")
        self.assertTrue(self.controller.commit_edits())
        self.assertEqual(self.controller.popup.error_label.text(), "")
        self.assertEqual(self.controller.selection.bounds[:2], (1.0, 2.0))

    def test_update_selection_respects_active_box_notify_and_missing_ids(self):
        first = self.controller.add_selection()
        second = self.controller.add_selection()
        self.assertTrue(self.controller.activate_selection(first, notify=False))
        changes, entries = [], []
        self.controller.selection_changed.connect(lambda: changes.append(True))
        self.controller.entries_changed.connect(lambda: entries.append(True))
        updated = replace(self.controller.selection, bounds=(1.0, 2.0, 1.0, 2.0))
        self.assertTrue(self.controller.update_selection(first, updated))
        self.assertEqual(changes, [True])
        self.assertEqual(entries, [])
        self.assertEqual(self.controller.entry(first).selection, updated)
        self.assertEqual(self.controller.selection, updated)
        self.assertEqual(self.controller.popup.edits[0].text(), "1")
        changes.clear()
        newer = replace(updated, bounds=(0.0, 3.0, 0.0, 3.0))
        self.assertTrue(self.controller.update_selection(first, newer, notify=False))
        self.assertEqual(changes, [])
        self.assertEqual(self.controller.selection, newer)
        self.assertEqual(self.controller.popup.edits[1].text(), "3")
        active = self.controller.selection
        other = replace(self.controller.entry(second).selection, bounds=(2.0, 3.5, 2.0, 3.5))
        self.assertTrue(self.controller.update_selection(second, other, notify=False))
        self.assertEqual(changes, [])
        self.assertEqual(self.controller.selection, active)
        self.assertEqual(self.controller.entry(second).selection, other)
        self.assertFalse(self.controller.update_selection(99, other))
        self.assertFalse(self.controller.activate_selection(99))
        self.assertFalse(self.controller.activate_selection(99, notify=False))
        self.assertEqual(changes, [])
        self.assertTrue(self.controller.activate_selection(second))
        self.assertEqual(changes, [True])
        self.assertEqual(entries, [])
        self.assertEqual(self.controller.active_selection_id, second)

    def test_activate_clears_page_when_axes_change_and_keeps_other_pages(self):
        self.controller.add_selection()
        self.controller.add_selection()
        self.controller.activate("p", map_context())
        self.assertEqual(self.controller.add_selection(), 1)
        self.assertEqual(self.controller.selection.axes, ("X", "Y"))
        self.controller.activate("p", map_context(normal_axis="Y"))
        self.assertEqual(self.controller.entries_for_page("p"), ())
        self.assertIsNone(self.controller.active_selection_id)
        self.assertIsNone(self.controller.selection)
        self.assertEqual(self.controller.popup.title_label.text(), "框选范围")
        self.assertEqual(
            [entry.selection_id for entry in self.controller.entries_for_page("a")],
            [1, 2],
        )
        self.assertEqual(self.controller.add_selection(), 1)
        self.controller.activate("p", line_context())
        self.assertEqual(self.controller.entries_for_page("p"), ())
        self.assertIsNone(self.controller.active_selection_id)
        self.assertEqual(self.controller.add_selection(), 1)

    def test_remove_button_cycles_active_box_and_deactivate_hides_popup(self):
        first = self.controller.add_selection()
        second = self.controller.add_selection()
        popup = self.controller.popup
        popup.show_at(QPoint(10, 10))
        self.assertTrue(popup.isVisible())
        self.assertEqual(popup.remove_button.text(), "移除选区")
        popup.remove_button.click()
        self.assertFalse(popup.isVisible())
        self.assertEqual(
            [entry.selection_id for entry in self.controller.entries_for_page("a")],
            [first],
        )
        self.assertEqual(self.controller.active_selection_id, first)
        self.assertEqual(popup.title_label.text(), "框选范围 Z1")
        popup.remove_button.click()
        self.assertFalse(popup.isVisible())
        self.assertEqual(self.controller.entries_for_page("a"), ())
        self.assertIsNone(self.controller.active_selection_id)
        self.assertFalse(popup.remove_button.isEnabled())
        # 重新建两个框后停用：弹窗隐藏但每页条目保留。
        self.controller.add_selection()
        self.controller.activate("b", self.context)
        self.controller.add_selection()
        popup.show_at(QPoint(10, 10))
        self.controller.deactivate()
        self.assertFalse(popup.isVisible())
        self.assertFalse(self.controller.enabled)
        self.assertIsNone(self.controller.page_id)
        self.assertIsNone(self.controller.selection)
        self.assertEqual(len(self.controller.entries_for_page("a")), 1)
        self.assertEqual(len(self.controller.entries_for_page("b")), 1)
        self.assertEqual(popup.title_label.text(), "框选范围")
        self.assertFalse(popup.remove_button.isEnabled())

    def test_selection_entry_signal_counts_for_add_rename_remove(self):
        changes, entries = [], []
        self.controller.selection_changed.connect(lambda: changes.append(True))
        self.controller.entries_changed.connect(lambda: entries.append(True))
        selection_id = self.controller.add_selection()
        self.assertEqual((len(changes), len(entries)), (1, 1))
        self.assertTrue(self.controller.set_name(selection_id, "区域A"))
        self.assertEqual((len(changes), len(entries)), (1, 2))
        self.assertTrue(self.controller.remove_selection(selection_id))
        self.assertEqual((len(changes), len(entries)), (2, 3))
        self.assertFalse(self.controller.remove_selection(selection_id))
        self.assertEqual((len(changes), len(entries)), (2, 3))

    def test_copy_page_preserves_ids_gaps_and_active_id(self):
        store = PageSelections()
        for low in (1.0, 2.0, 3.0):
            store.add("p1", CropSelection("2d", ("X", "Y"), (0.0, low, 0.0, low)))
        store.remove("p1", 2)
        store.set_active("p1", 3)
        store.copy_page("p1", "p2")
        self.assertEqual([e.selection_id for e in store.entries_for_page("p2")], [1, 3])
        self.assertEqual(store.active_id("p2"), 3)
        self.assertEqual(store.creation_revision("p2") > store.creation_revision("p1"), True)

    def test_both_controllers_use_cross_cursor_and_dispose(self):
        crop = CropController(self.parent)
        selection = SelectionBoxController(self.parent)
        self.assertEqual(crop.cursor.shape(), Qt.CrossCursor)
        self.assertEqual(selection.cursor.shape(), Qt.CrossCursor)
        crop.dispose()
        selection.dispose()


if __name__ == "__main__":
    unittest.main()
