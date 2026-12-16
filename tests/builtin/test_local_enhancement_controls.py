# -*- coding: utf-8 -*-
"""builtin.local_enhancement.enhancement_controls：可编辑区域下拉框的 2.0 回归。"""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from bandscope.builtin.local_enhancement.enhancement_controls import (
    SHOW_ALL_REGIONS_ID,
    RegionComboBox,
)


class RegionComboBoxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.combo = RegionComboBox()
        self.addCleanup(self.combo.deleteLater)
        self.regions = [
            {"name": "R1", "region_id": "id-1"},
            {"name": "R2", "region_id": "id-2"},
        ]

    def test_editable_combo_exposes_region_entries_and_target_data(self):
        self.combo.sync(self.regions, "id-1")
        self.assertEqual(self.combo.accessibleName(), "显示对象")
        self.assertTrue(self.combo.isEditable())
        self.assertEqual(self.combo.count(), 4)
        self.assertEqual(
            [self.combo.itemText(index) for index in range(self.combo.count())],
            ["全局（背景）", "全部显示", "R1", "R2"],
        )
        self.assertEqual(self.combo.currentData(), "id-1")
        self.assertEqual(self.combo.currentText(), "R1")
        self.assertEqual(self.combo.lineEdit().text(), "R1")
        self.assertEqual(self.combo.itemData(0), "")
        self.assertEqual(self.combo.itemData(1), SHOW_ALL_REGIONS_ID)

    def test_sync_selects_show_all_and_reemits_current_selection(self):
        self.combo.sync(self.regions, "id-2", show_all=True)
        self.assertEqual(self.combo.currentData(), SHOW_ALL_REGIONS_ID)
        self.combo.sync(self.regions, "missing", show_all=False)
        # 找不到目标回退到「全局（背景）」。
        self.assertEqual(self.combo.currentIndex(), 0)
        self.assertEqual(self.combo.lineEdit().text(), "全局（背景）")

    def test_selection_change_emits_target_changed_with_region_data(self):
        self.combo.sync(self.regions, "")
        targets = []
        self.combo.target_changed.connect(targets.append)
        self.combo.setCurrentIndex(2)
        self.assertEqual(targets, ["id-1"])
        self.combo.setCurrentIndex(1)
        self.assertEqual(targets, ["id-1", SHOW_ALL_REGIONS_ID])
        self.combo.setCurrentIndex(0)
        self.assertEqual(targets, ["id-1", SHOW_ALL_REGIONS_ID, ""])

    def test_commit_rename_updates_item_and_emits(self):
        self.combo.sync(self.regions, "id-1")
        renamed = []
        self.combo.rename_committed.connect(renamed.append)
        self.combo.lineEdit().setText("  新区域  ")
        self.combo.lineEdit().editingFinished.emit()
        self.assertEqual(renamed, ["新区域"])
        self.assertEqual(self.combo.itemText(2), "新区域")
        self.assertEqual(self.combo.lineEdit().text(), "新区域")

        self.combo.lineEdit().setText("新区域")
        self.combo.lineEdit().editingFinished.emit()
        self.assertEqual(renamed, ["新区域"])

    def test_background_and_show_all_entries_cannot_be_renamed(self):
        self.combo.sync(self.regions, "id-1")
        renamed = []
        self.combo.rename_committed.connect(renamed.append)
        for index, original in ((0, "全局（背景）"), (1, "全部显示")):
            self.combo.setCurrentIndex(index)
            self.combo.lineEdit().setText("非法名称")
            self.combo.lineEdit().editingFinished.emit()
            self.assertEqual(self.combo.lineEdit().text(), original)
        self.assertEqual(renamed, [])


if __name__ == "__main__":
    unittest.main()
