"""框选工具（独立于裁剪工具）的离屏单元测试。

覆盖每页独立编号池、标号与改名、浮窗控件与坐标写回、页面切换和通知语义；
全部使用合成数据，不依赖本机实验文件。
"""
import os
import unittest
from dataclasses import replace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QPushButton, QWidget

from bandscope.ui.selection_box_controls import SelectionBoxController


class SelectionBoxControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.parent = QWidget()
        self.controller = SelectionBoxController(self.parent)
        self.popup = self.controller.popup
        self.context = {
            "view": "1d",
            "x_data": np.arange(5.),
            "y_data": np.arange(5.),
            "xlabel": "Delay (ps)",
        }
        coords = {"X": np.arange(11.), "Y": np.arange(11.), "E": np.arange(11.)}
        self.context_2d = {
            "view": "2d",
            "data": np.ones((11, 11)),
            "slice_info": {"axis": 1},
            "coords": coords,
        }
        # 同一种视图、换一组坐标轴：旧盒框同样不再适用。
        self.context_2d_other_axes = dict(self.context_2d, slice_info={"axis": 0})
        self.controller.activate("a", self.context)

    def tearDown(self):
        self.popup.hide()
        self.parent.close()
        self.parent.deleteLater()
        QApplication.processEvents()

    def _watch_signals(self):
        changes, entries = [], []
        self.controller.selection_changed.connect(lambda: changes.append(True))
        self.controller.entries_changed.connect(lambda: entries.append(True))
        return changes, entries

    def _selections(self, page_id=None):
        return dict(self.controller.selections_for_page(page_id))

    def _ids(self, page_id=None):
        return sorted(
            entry.selection_id for entry in self.controller.entries_for_page(page_id)
        )

    # -------------------------------------------------------------- 编号池
    def test_each_page_keeps_its_own_id_pool_and_refills_the_smallest_free_number(self):
        self.assertEqual([self.controller.add_selection() for _ in range(3)], [1, 2, 3])
        self.assertEqual(self.controller.active_selection_id, 3)

        # 删掉中间那个：空出的 2 由下一次新建复填，而不是继续往后递增。
        self.assertTrue(self.controller.remove_selection(2))
        self.assertEqual(self.controller.add_selection(), 2)
        self.assertEqual(self.controller.active_selection_id, 2)
        self.assertEqual(self.controller.selection_label(2), "Z2")
        self.assertEqual(self._ids(), [1, 2, 3])

        # 另一页的编号池从 1 重新开始，也不占用本页的编号。
        self.controller.activate("b", self.context)
        self.assertEqual([self.controller.add_selection() for _ in range(2)], [1, 2])
        self.assertEqual(self._ids("b"), [1, 2])
        self.controller.activate("a", self.context)
        self.assertEqual(self._ids("a"), [1, 2, 3])
        self.assertEqual(self.controller.add_selection(), 4)

    def test_removing_the_active_box_activates_an_adjacent_box(self):
        for _ in range(3):
            self.controller.add_selection()
        self.assertTrue(self.controller.activate_selection(2, notify=False))

        # 先尝试后面的邻居。
        self.assertTrue(self.controller.remove_selection(2))
        self.assertEqual(self.controller.active_selection_id, 3)
        self.assertEqual(self.popup.title_label.text(), "框选范围 Z3")

        # 最后那个删掉后退回前面的邻居。
        self.assertTrue(self.controller.remove_selection(3))
        self.assertEqual(self.controller.active_selection_id, 1)
        self.assertEqual(self.popup.title_label.text(), "框选范围 Z1")

        self.assertTrue(self.controller.remove_selection(1))
        self.assertIsNone(self.controller.active_selection_id)
        self.assertIsNone(self.controller.selection)
        self.assertEqual(self.controller.entries_for_page(), ())
        self.assertEqual(self.popup.title_label.text(), "框选范围")
        self.assertFalse(self.popup.remove_button.isEnabled())
        self.assertFalse(self.controller.remove_selection(1))

    # -------------------------------------------------------------- 标号与改名
    def test_labels_default_to_the_number_and_rename_updates_label_title_and_editor(self):
        selection_id = self.controller.add_selection()
        self.assertEqual(self.controller.selection_name(selection_id), "")
        self.assertEqual(self.controller.selection_label(selection_id), "Z1")
        self.assertEqual(self.controller.entry(selection_id).label, "Z1")
        self.assertEqual(self.popup.title_label.text(), "框选范围 Z1")
        self.assertEqual(self.popup.name_edit.text(), "")
        self.assertEqual(self.popup.name_edit.placeholderText(), "Z1")

        self.assertTrue(self.controller.set_name(selection_id, "区域A"))
        self.assertEqual(self.controller.selection_name(selection_id), "区域A")
        self.assertEqual(self.controller.selection_label(selection_id), "区域A")
        self.assertEqual(self.controller.entry(selection_id).label, "区域A")
        self.assertEqual(self.popup.title_label.text(), "框选范围 区域A")
        self.assertEqual(self.popup.name_edit.text(), "区域A")

        # 清空名称恢复默认标号。
        self.assertTrue(self.controller.set_name(selection_id, ""))
        self.assertEqual(self.controller.selection_name(selection_id), "")
        self.assertEqual(self.controller.selection_label(selection_id), "Z1")
        self.assertEqual(self.popup.title_label.text(), "框选范围 Z1")
        self.assertEqual(self.popup.name_edit.text(), "")
        self.assertEqual(self.popup.name_edit.placeholderText(), "Z1")

    def test_names_are_stripped_and_repeated_values_are_no_ops(self):
        selection_id = self.controller.add_selection()
        self.assertTrue(self.controller.set_name(selection_id, "  区域 A  "))
        self.assertEqual(self.controller.selection_name(selection_id), "区域 A")
        self.assertEqual(self.controller.selection_label(selection_id), "区域 A")
        self.assertFalse(self.controller.set_name(selection_id, "区域 A"))
        self.assertFalse(self.controller.set_name(selection_id, "   区域 A   "))

        self.assertTrue(self.controller.set_name(selection_id, "   "))
        self.assertEqual(self.controller.selection_name(selection_id), "")
        self.assertEqual(self.controller.selection_label(selection_id), "Z1")
        self.assertFalse(self.controller.set_name(99, "不存在"))

    def test_typing_a_name_emits_only_entries_changed(self):
        selection_id = self.controller.add_selection()
        changes, entries = self._watch_signals()

        QTest.keyClicks(self.popup.name_edit, "Zeta")
        self.assertEqual(self.popup.name_edit.text(), "Zeta")
        self.assertEqual(self.controller.selection_name(selection_id), "Zeta")
        self.assertEqual(self.controller.selection_label(selection_id), "Zeta")
        self.assertEqual(self.popup.title_label.text(), "框选范围 Zeta")
        self.assertTrue(entries)
        self.assertEqual(changes, [])

        # 逐字回删到空串：标号恢复 Z{编号}，仍然只发 entries_changed。
        changes.clear()
        entries.clear()
        for _ in range(len("Zeta")):
            QTest.keyClick(self.popup.name_edit, Qt.Key_Backspace)
        self.assertEqual(self.popup.name_edit.text(), "")
        self.assertEqual(self.controller.selection_label(selection_id), "Z1")
        self.assertEqual(self.popup.title_label.text(), "框选范围 Z1")
        self.assertTrue(entries)
        self.assertEqual(changes, [])

        # 输入法提交的中文 / 希腊字母走同一条 textEdited 通道。
        self.popup.name_edit.setText("Γ点A")
        self.popup.name_edit.textEdited.emit("Γ点A")
        self.assertEqual(self.controller.selection_label(selection_id), "Γ点A")
        self.assertEqual(self.popup.title_label.text(), "框选范围 Γ点A")
        self.assertEqual(changes, [])

    def test_renaming_a_non_active_box_leaves_the_popup_on_the_active_box(self):
        first = self.controller.add_selection()
        second = self.controller.add_selection()
        self.assertTrue(self.controller.activate_selection(first, notify=False))

        self.assertTrue(self.controller.set_name(second, "区域B"))
        self.assertEqual(self.controller.selection_label(second), "区域B")
        self.assertEqual(self.popup.title_label.text(), "框选范围 Z1")
        self.assertEqual(self.popup.name_edit.text(), "")

    # -------------------------------------------------------------- 浮窗
    def test_popup_labels_the_six_fields_and_disables_unrelated_dimensions(self):
        self.assertEqual(self.popup.objectName(), "selection_box_popup")
        self.controller.add_selection()
        self.assertEqual(self.popup.title_label.text(), "框选范围 Z1")
        self.assertEqual(len(self.popup.edits), 6)
        self.assertEqual(len(self.popup.labels), 6)
        self.assertEqual(
            [label.text() for label in self.popup.labels[:4]],
            [
                "Delay (ps) 下限",
                "Delay (ps) 上限",
                "Intensity (a.u.) 下限",
                "Intensity (a.u.) 上限",
            ],
        )
        self.assertTrue(all(edit.isEnabled() for edit in self.popup.edits[:4]))
        self.assertFalse(any(edit.isEnabled() for edit in self.popup.edits[4:]))
        self.assertTrue(all(edit.text() == "—" for edit in self.popup.edits[4:]))
        self.assertTrue(
            all("无对应维度" in label.text() for label in self.popup.labels[4:])
        )
        self.assertEqual(self.popup.edits[0].text(), "0")
        self.assertEqual(self.popup.edits[1].text(), "4")

    def test_popup_only_offers_remove_and_starts_disabled_without_a_box(self):
        self.assertEqual(
            [button.text() for button in self.popup.findChildren(QPushButton)],
            ["移除选区"],
        )
        self.assertEqual(self.popup.actions_layout.count(), 1)
        for legacy in ("crop_button", "erase_button", "apply_button"):
            self.assertFalse(hasattr(self.popup, legacy))
        self.assertFalse(self.popup.remove_button.isEnabled())
        self.assertFalse(self.popup.name_edit.isEnabled())
        self.assertEqual(self.popup.title_label.text(), "框选范围")
        self.assertFalse(any(edit.isEnabled() for edit in self.popup.edits))

    def test_remove_button_deletes_the_active_box_and_hides_the_popup(self):
        self.controller.add_selection()
        self.controller.add_selection()
        self.popup.show_at(QPoint(10, 10))
        self.assertTrue(self.popup.isVisible())
        self.assertEqual(self.popup.remove_button.text(), "移除选区")

        self.popup.remove_button.click()
        self.assertFalse(self.popup.isVisible())
        self.assertEqual(self._ids(), [1])
        self.assertEqual(self.controller.active_selection_id, 1)
        self.assertEqual(self.popup.title_label.text(), "框选范围 Z1")

        self.popup.remove_button.click()
        self.assertFalse(self.popup.isVisible())
        self.assertEqual(self.controller.entries_for_page(), ())
        self.assertIsNone(self.controller.active_selection_id)
        self.assertFalse(self.popup.remove_button.isEnabled())

    # -------------------------------------------------------------- 坐标编辑
    def test_commit_edits_writes_back_the_active_box_and_emits_once(self):
        selection_id = self.controller.add_selection()
        changes, entries = self._watch_signals()

        self.popup.edits[0].setText("1")
        self.popup.edits[1].setText("2")
        self.assertTrue(self.controller.commit_edits())

        self.assertEqual(changes, [True])
        self.assertEqual(entries, [])
        self.assertEqual(self._selections()[selection_id].bounds, (1., 2., 0., 4.))
        self.assertEqual(self.controller.selection.bounds, (1., 2., 0., 4.))
        self.assertEqual(self.popup.edits[0].text(), "1")

    def test_commit_without_changes_emits_no_signal(self):
        self.controller.add_selection()
        changes, entries = self._watch_signals()

        self.assertTrue(self.controller.commit_edits())
        self.assertEqual(changes, [])
        self.assertEqual(entries, [])

    def test_invalid_edits_show_an_error_and_keep_the_box_untouched(self):
        selection_id = self.controller.add_selection()
        original = self._selections()[selection_id]
        changes, entries = self._watch_signals()

        for text in ("abc", "nan"):
            self.popup.edits[0].setText(text)
            self.assertFalse(self.controller.commit_edits())
            self.assertTrue(self.popup.error_label.text())
            self.assertEqual(self._selections()[selection_id], original)
            self.assertEqual(changes, [])
            self.assertEqual(entries, [])

        # 下限大于上限同样拒绝。
        self.popup.edits[0].setText("3")
        self.popup.edits[1].setText("1")
        self.assertFalse(self.controller.commit_edits())
        self.assertTrue(self.popup.error_label.text())
        self.assertEqual(self._selections()[selection_id], original)

        # 改回合法值可以提交，错误提示随之清空。
        self.popup.edits[0].setText("1")
        self.popup.edits[1].setText("2")
        self.assertTrue(self.controller.commit_edits())
        self.assertEqual(self.popup.error_label.text(), "")

    def test_editing_only_touches_the_active_box(self):
        first = self.controller.add_selection()
        second = self.controller.add_selection()
        self.assertTrue(self.controller.activate_selection(first, notify=False))
        untouched = self._selections()[second]

        self.popup.edits[0].setText("1.5")
        self.assertTrue(self.controller.commit_edits())
        self.assertEqual(self._selections()[second], untouched)
        self.assertEqual(self.controller.active_selection_id, first)

    def test_set_selection_writes_the_active_box_and_notifies_once(self):
        selection_id = self.controller.add_selection()
        changes, entries = self._watch_signals()
        original = self._selections()[selection_id]
        replacement = replace(original, bounds=(1., 3., 1., 3.))

        self.controller.set_selection(replacement)
        self.assertEqual(changes, [True])
        self.assertEqual(entries, [])
        self.assertEqual(self._selections()[selection_id], replacement)
        self.assertEqual(self.controller.selection, replacement)

        changes.clear()
        self.controller.set_selection(
            replace(replacement, bounds=(2., 3., 2., 3.)), notify=False
        )
        self.assertEqual(changes, [])
        self.assertEqual(self._selections()[selection_id].bounds, (2., 3., 2., 3.))

    # -------------------------------------------------------------- 页面切换
    def test_activate_restores_boxes_and_the_active_id_without_creating(self):
        self.controller.add_selection()
        self.controller.add_selection()
        saved = self._selections()
        active = self.controller.active_selection_id
        changes, entries = self._watch_signals()

        self.controller.activate("b", self.context)
        self.assertEqual(self.controller.entries_for_page(), ())
        self.assertIsNone(self.controller.active_selection_id)
        self.assertIsNone(self.controller.selection)
        self.assertEqual(self.controller.add_selection(), 1)

        changes.clear()
        entries.clear()
        self.controller.activate("a", self.context)
        self.assertEqual(self._selections(), saved)
        self.assertEqual(self.controller.active_selection_id, active)
        self.assertEqual(self.controller.selection, saved[active])
        self.assertEqual(self.popup.title_label.text(), f"框选范围 Z{active}")
        self.assertEqual(changes, [])
        self.assertEqual(entries, [])

        # 换页只恢复，不新建：再切回 b 也不要多出盒框。
        self.controller.activate("b", self.context)
        self.assertEqual(self._ids(), [1])
        self.assertEqual(self.controller.active_selection_id, 1)

    def test_activate_reorients_saved_boxes_to_the_current_flip(self):
        selection_id = self.controller.add_selection()
        self.assertFalse(self._selections()[selection_id].e_flip)

        self.controller.activate("a", self.context, e_flip=True)
        self.assertTrue(self._selections()[selection_id].e_flip)
        self.assertTrue(self.controller.selection.e_flip)

    def test_activate_clears_a_page_when_the_view_or_axes_change(self):
        self.controller.add_selection()
        self.controller.add_selection()
        self.controller.activate("p", self.context_2d)
        self.assertEqual(self.controller.add_selection(), 1)
        self.assertEqual(self.controller.selection.axes, ("X", "E"))

        # 同一种视图、换一组坐标轴：整页盒框不再适用。
        self.controller.activate("p", self.context_2d_other_axes)
        self.assertEqual(self.controller.entries_for_page(), ())
        self.assertIsNone(self.controller.active_selection_id)
        self.assertIsNone(self.controller.selection)
        self.assertEqual(self.popup.title_label.text(), "框选范围")
        self.assertEqual(self._ids("a"), [1, 2])

        # 视图类型变了同样清掉，编号池从 1 重来。
        self.assertEqual(self.controller.add_selection(), 1)
        self.controller.activate("p", self.context)
        self.assertEqual(self.controller.entries_for_page(), ())
        self.assertIsNone(self.controller.active_selection_id)
        self.assertEqual(self.controller.add_selection(), 1)

    def test_deactivate_hides_the_popup_but_keeps_every_page(self):
        self.controller.enabled = True
        self.controller.add_selection()
        self.controller.activate("b", self.context)
        self.controller.add_selection()
        self.popup.show_at(QPoint(10, 10))
        self.assertTrue(self.popup.isVisible())
        first_page = self.controller.entries_for_page("a")

        self.controller.deactivate()
        self.assertFalse(self.popup.isVisible())
        self.assertFalse(self.controller.enabled)
        self.assertIsNone(self.controller.page_id)
        self.assertIsNone(self.controller.selection)
        self.assertEqual(self.controller.entries_for_page("a"), first_page)
        self.assertEqual(self._ids("b"), [1])
        self.assertEqual(self.popup.title_label.text(), "框选范围")
        self.assertFalse(self.popup.remove_button.isEnabled())

        # 回到那一页：盒框与活动编号都在。
        self.controller.activate("a", self.context)
        self.assertEqual(self._ids("a"), [1])
        self.assertEqual(self.controller.active_selection_id, 1)

    def test_remove_page_and_clear_drop_boxes_and_stop_the_current_page(self):
        self.controller.enabled = True
        self.controller.add_selection()
        self.controller.activate("b", self.context)
        self.controller.add_selection()
        self.controller.add_selection()

        # 删别的页不影响当前页。
        self.controller.remove_page("a")
        self.assertEqual(self.controller.entries_for_page("a"), ())
        self.assertEqual(self.controller.page_id, "b")
        self.assertEqual(self.controller.active_selection_id, 2)
        self.assertEqual(self._ids("b"), [1, 2])

        # 删当前页：停用并收起，其他页照旧。
        self.controller.remove_page("b")
        self.assertEqual(self.controller.entries_for_page("b"), ())
        self.assertIsNone(self.controller.page_id)
        self.assertIsNone(self.controller.selection)
        self.assertFalse(self.controller.enabled)

        self.controller.activate("a", self.context)
        self.controller.add_selection()
        self.controller.activate("b", self.context)
        self.controller.add_selection()
        self.controller.clear()
        self.assertEqual(self.controller.entries_for_page("a"), ())
        self.assertEqual(self.controller.entries_for_page("b"), ())
        self.assertIsNone(self.controller.page_id)
        self.assertIsNone(self.controller.active_selection_id)
        self.assertIsNone(self.controller.selection)

    # -------------------------------------------------------------- 通知语义
    def test_update_selection_notifies_once_for_the_active_box(self):
        first = self.controller.add_selection()
        second = self.controller.add_selection()
        self.assertTrue(self.controller.activate_selection(first, notify=False))
        changes, entries = self._watch_signals()
        updated = replace(self.controller.selection, bounds=(1., 2., 1., 2.))

        self.assertTrue(self.controller.update_selection(first, updated))
        self.assertEqual(changes, [True])
        self.assertEqual(entries, [])
        self.assertEqual(self._selections()[first], updated)
        self.assertEqual(self.controller.selection, updated)
        self.assertEqual(self.popup.edits[0].text(), "1")

        changes.clear()
        newer = replace(updated, bounds=(0., 3., 0., 3.))
        self.assertTrue(self.controller.update_selection(first, newer, notify=False))
        self.assertEqual(changes, [])
        self.assertEqual(self.controller.selection, newer)
        self.assertEqual(self.popup.edits[1].text(), "3")

        # 非活动盒框的更新只改自己，不动活动盒框也不发信号。
        active_selection = self.controller.selection
        other = replace(self._selections()[second], bounds=(2., 3.5, 2., 3.5))
        self.assertTrue(self.controller.update_selection(second, other, notify=False))
        self.assertEqual(changes, [])
        self.assertEqual(self.controller.selection, active_selection)
        self.assertEqual(self._selections()[second], other)
        self.assertFalse(self.controller.update_selection(99, other))
        self.assertEqual(changes, [])

    def test_activate_selection_moves_the_pointer_and_notifies_once(self):
        first = self.controller.add_selection()
        second = self.controller.add_selection()
        saved = self._selections()
        changes, entries = self._watch_signals()

        self.assertTrue(self.controller.activate_selection(first))
        self.assertEqual(changes, [True])
        self.assertEqual(entries, [])
        self.assertEqual(self.controller.active_selection_id, first)
        self.assertEqual(self.controller.selection, saved[first])
        self.assertEqual(self.popup.title_label.text(), "框选范围 Z1")

        self.assertTrue(self.controller.activate_selection(second, notify=False))
        self.assertEqual(changes, [True])
        self.assertEqual(self.controller.active_selection_id, second)
        self.assertFalse(self.controller.activate_selection(99))
        self.assertFalse(self.controller.activate_selection(99, notify=False))
        self.assertEqual(changes, [True])

    def test_adding_removing_and_renaming_emit_entries_changed(self):
        changes, entries = self._watch_signals()
        selection_id = self.controller.add_selection()
        self.assertEqual(len(changes), 1)
        self.assertEqual(len(entries), 1)

        self.assertTrue(self.controller.set_name(selection_id, "区域A"))
        self.assertEqual(len(changes), 1)
        self.assertEqual(len(entries), 2)

        self.assertTrue(self.controller.remove_selection(selection_id))
        self.assertEqual(len(changes), 2)
        self.assertEqual(len(entries), 3)
        self.assertFalse(self.controller.remove_selection(selection_id))
        self.assertEqual(len(changes), 2)
        self.assertEqual(len(entries), 3)


if __name__ == "__main__":
    unittest.main()
