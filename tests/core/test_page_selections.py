"""页级选区数据对象的单元测试。

只构造纯数据对象和选区几何：不创建 QApplication、框选控制器或渲染面。
"""
import inspect
import unittest
from dataclasses import FrozenInstanceError, replace

from bandscope.core import page_selections as page_selections_module
from bandscope.core.crop_model import CropSelection
from bandscope.core.page_selections import PageSelections, SelectionBoxEntry


def volume_box(bounds):
    return CropSelection("3d", ("X", "Y", "E"), tuple(float(value) for value in bounds))


def slice_box(bounds):
    return CropSelection("2d", ("X", "E"), tuple(float(value) for value in bounds))


class PageSelectionsTests(unittest.TestCase):
    def setUp(self):
        self.selections = PageSelections()
        self.page_a = "page-a"
        self.page_b = "page-b"
        # 两页各建 Z1、Z2：同号框的名称和范围都不同。
        self.a_first = volume_box((0, 2, 0, 4, 0, 6))
        self.a_second = volume_box((1, 3, 1, 5, 1, 7))
        self.b_first = slice_box((0, 4, 0, 6))
        self.b_second = slice_box((1, 5, 1, 7))
        self.assertEqual(
            [
                self.selections.add(self.page_a, self.a_first, name="甲-1"),
                self.selections.add(self.page_a, self.a_second, name="甲-2"),
                self.selections.add(self.page_b, self.b_first, name="乙-1"),
                self.selections.add(self.page_b, self.b_second, name="乙-2"),
            ],
            [1, 2, 1, 2],
        )

    def _entries(self, page_id):
        return self.selections.entries_for_page(page_id)

    def test_data_object_does_not_import_qt(self):
        self.assertNotIn("PyQt5", inspect.getsource(page_selections_module))

    def test_pages_keep_their_own_entries_and_active_box(self):
        self.assertTrue(self.selections.set_active(self.page_a, 2))
        self.assertTrue(self.selections.set_active(self.page_b, 1))

        self.assertEqual(
            self._entries(self.page_a),
            (
                SelectionBoxEntry(1, "甲-1", self.a_first),
                SelectionBoxEntry(2, "甲-2", self.a_second),
            ),
        )
        self.assertEqual(
            self._entries(self.page_b),
            (
                SelectionBoxEntry(1, "乙-1", self.b_first),
                SelectionBoxEntry(2, "乙-2", self.b_second),
            ),
        )
        self.assertEqual(self.selections.active_id(self.page_a), 2)
        self.assertEqual(self.selections.active_id(self.page_b), 1)
        self.assertEqual(
            self.selections.selections_for_page(self.page_a),
            ((1, self.a_first), (2, self.a_second)),
        )
        self.assertEqual(self.selections.page_ids(), (self.page_a, self.page_b))

    def test_labels_default_to_the_number_and_names_win(self):
        unnamed = self.selections.add(self.page_a, volume_box((2, 3, 2, 3, 2, 3)))
        self.assertEqual(self.selections.entry(self.page_a, unnamed).name, "")
        self.assertEqual(self.selections.entry(self.page_a, unnamed).label, "Z3")
        self.assertEqual(self.selections.entry(self.page_a, 2).label, "甲-2")
        self.assertEqual(self.selections.entry(self.page_b, 2).label, "乙-2")

    def test_renaming_and_replacing_touch_only_the_named_page(self):
        self.assertTrue(self.selections.set_active(self.page_a, 2))
        self.assertTrue(self.selections.set_active(self.page_b, 1))
        moved = volume_box((0.5, 1.5, 0.5, 3.5, 0.5, 5.5))

        self.assertTrue(self.selections.rename(self.page_a, 2, "  甲-2 改名  "))
        self.assertTrue(self.selections.replace_selection(self.page_a, 2, moved))

        self.assertEqual(
            self._entries(self.page_a),
            (
                SelectionBoxEntry(1, "甲-1", self.a_first),
                SelectionBoxEntry(2, "甲-2 改名", moved),
            ),
        )
        self.assertEqual(
            self._entries(self.page_b),
            (
                SelectionBoxEntry(1, "乙-1", self.b_first),
                SelectionBoxEntry(2, "乙-2", self.b_second),
            ),
        )
        self.assertEqual(self.selections.active_id(self.page_a), 2)
        self.assertEqual(self.selections.active_id(self.page_b), 1)

    def test_names_are_stripped_and_repeated_values_are_no_ops(self):
        self.assertTrue(self.selections.rename(self.page_a, 1, "  甲-1 改名  "))
        self.assertEqual(self.selections.entry(self.page_a, 1).name, "甲-1 改名")
        self.assertFalse(self.selections.rename(self.page_a, 1, "甲-1 改名"))
        self.assertFalse(self.selections.rename(self.page_a, 1, "   甲-1 改名   "))
        self.assertTrue(self.selections.rename(self.page_a, 1, "   "))
        self.assertEqual(self.selections.entry(self.page_a, 1).name, "")
        self.assertFalse(self.selections.rename(self.page_a, 99, "不存在"))
        self.assertFalse(self.selections.rename("没有这一页", 1, "不存在"))

    def test_removing_a_page_leaves_the_other_untouched(self):
        before = self._entries(self.page_b)
        self.selections.clear_page(self.page_a)

        self.assertEqual(self._entries(self.page_a), ())
        self.assertIsNone(self.selections.active_id(self.page_a))
        self.assertEqual(self.selections.selections_for_page(self.page_a), ())
        self.assertEqual(self._entries(self.page_b), before)
        self.assertEqual(self.selections.active_id(self.page_b), 2)

    def test_empty_and_unknown_pages_read_empty(self):
        self.assertEqual(self.selections.entries_for_page("没有这一页"), ())
        self.assertEqual(self.selections.selections_for_page("没有这一页"), ())
        self.assertIsNone(self.selections.active_id("没有这一页"))
        self.assertIsNone(self.selections.entry("没有这一页", 1))
        self.assertEqual(self.selections.entries_for_page(None), ())
        self.assertIsNone(self.selections.active_id(None))

    def test_unknown_pages_and_ids_reject_writes(self):
        self.assertIsNone(self.selections.add(None, self.a_first))
        self.assertFalse(self.selections.replace_selection(self.page_a, 99, self.a_first))
        self.assertFalse(self.selections.replace_selection("没有这一页", 1, self.a_first))
        self.assertFalse(self.selections.set_active(self.page_a, 99))
        self.assertFalse(self.selections.set_active("没有这一页", 1))
        self.assertFalse(self.selections.remove(self.page_a, 99))
        self.assertFalse(self.selections.remove("没有这一页", 1))
        self.assertEqual(
            [entry.selection_id for entry in self._entries(self.page_a)], [1, 2]
        )

    def test_ids_refill_the_smallest_free_number(self):
        self.assertEqual(self.selections.next_id(self.page_a), 3)
        self.assertTrue(self.selections.remove(self.page_a, 1))
        self.assertEqual(self.selections.next_id(self.page_a), 1)
        self.assertEqual(self.selections.add(self.page_a, self.a_first), 1)
        self.assertEqual(self.selections.next_id(self.page_a), 3)
        # 另一页的编号池互不占用。
        self.assertEqual(self.selections.next_id(self.page_b), 3)

    def test_removing_the_active_box_activates_an_adjacent_box(self):
        self.assertEqual(self.selections.add(self.page_a, volume_box((2, 3, 2, 3, 2, 3))), 3)
        self.assertTrue(self.selections.set_active(self.page_a, 2))

        # 先尝试后面的邻居。
        self.assertTrue(self.selections.remove(self.page_a, 2))
        self.assertEqual(self.selections.active_id(self.page_a), 3)

        # 最后那个删掉后退回前面的邻居。
        self.assertTrue(self.selections.remove(self.page_a, 3))
        self.assertEqual(self.selections.active_id(self.page_a), 1)

        # 删的不是活动框：活动编号不动。
        self.assertTrue(self.selections.add(self.page_a, self.a_second))
        self.assertTrue(self.selections.set_active(self.page_a, 1))
        self.assertTrue(self.selections.remove(self.page_a, 2))
        self.assertEqual(self.selections.active_id(self.page_a), 1)

        # 最后一个删掉后没有活动编号，另一页原样保留。
        self.assertTrue(self.selections.remove(self.page_a, 1))
        self.assertIsNone(self.selections.active_id(self.page_a))
        self.assertEqual(self._entries(self.page_a), ())
        self.assertEqual(
            [entry.selection_id for entry in self._entries(self.page_b)], [1, 2]
        )

    def test_clearing_the_active_box_leaves_the_page_empty(self):
        self.assertTrue(self.selections.set_active(self.page_b, 2))
        self.assertTrue(self.selections.set_active(self.page_b, None))
        self.assertIsNone(self.selections.active_id(self.page_b))
        self.assertEqual(len(self._entries(self.page_b)), 2)

        self.selections.clear()
        self.assertEqual(self.selections.entries_for_page(self.page_a), ())
        self.assertEqual(self.selections.entries_for_page(self.page_b), ())
        self.assertIsNone(self.selections.active_id(self.page_a))
        self.assertIsNone(self.selections.active_id(self.page_b))
        self.assertEqual(self.selections.page_ids(), ())

    def test_entries_are_immutable_snapshots(self):
        entry = self.selections.entry(self.page_a, 1)
        with self.assertRaises(FrozenInstanceError):
            entry.name = "改不动"
        moved = replace(entry.selection, bounds=(0.0, 1.0, 0.0, 1.0, 0.0, 1.0))
        self.assertTrue(self.selections.replace_selection(self.page_a, 1, moved))
        self.assertEqual(self.selections.entry(self.page_a, 1).selection, moved)
        self.assertEqual(entry.selection, self.a_first)


if __name__ == "__main__":
    unittest.main()
