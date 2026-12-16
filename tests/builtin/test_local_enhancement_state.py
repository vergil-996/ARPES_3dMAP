# -*- coding: utf-8 -*-
"""builtin.local_enhancement 状态语义：等价覆盖 1.x enhancement_integration 的区段管理断言。"""
from __future__ import annotations

import unittest

from bandscope.builtin.local_enhancement.state import (
    SHOW_ALL_REGIONS_ID,
    add_region,
    create_state,
    delete_region,
    describe_enhancement,
    lock_active,
    regions_for,
    rename_region,
    select_target,
    set_regions_locked,
    snapshot_context,
)
from bandscope.core.display_style import new_display_style
from tests.builtin.test_crop_selection_support import (
    make_map_snapshot,
    make_volume_snapshot,
)


class LocalEnhancementStateTests(unittest.TestCase):
    def setUp(self):
        self.context = snapshot_context(make_map_snapshot())
        self.state = create_state()
        self.state["background"] = new_display_style(levels=(10.0, 50.0, 90.0))

    def test_add_inherits_background_style_and_delete_releases_locks(self):
        first = add_region(self.state, self.context)
        self.assertEqual(first["name"], "R1")
        self.assertEqual(first["style"], self.state["background"])
        self.assertIsNot(first["style"], self.state["background"])
        second = add_region(self.state, self.context)
        self.assertEqual(second["name"], "R2")
        self.assertEqual(self.state["selected_id"], second["region_id"])
        self.assertFalse(self.state["show_all_regions"])
        self.assertTrue(lock_active(self.state, context=self.context))
        self.assertIsNotNone(self.state["regions"][1].get("locked_range"))
        # 删除非选中区域：选中区域保留，但区域删除解除锁定意图。
        self.assertTrue(delete_region(self.state, first["region_id"]))
        self.assertEqual(self.state["selected_id"], second["region_id"])
        self.assertEqual(len(self.state["regions"]), 1)
        self.assertIsNone(self.state["regions"][0].get("locked_range"))
        self.assertTrue(delete_region(self.state, second["region_id"]))
        self.assertEqual(self.state["regions"], [])
        self.assertIsNone(self.state["selected_id"])
        self.assertFalse(delete_region(self.state, second["region_id"]))
        # 编号不回收：删除后新区域继续 R3。
        third = add_region(self.state, self.context)
        self.assertEqual(third["name"], "R3")

    def test_rename_trims_and_repeated_or_blank_values_are_noops(self):
        region = add_region(self.state, self.context)
        region_id = region["region_id"]
        self.assertTrue(rename_region(self.state, region_id, "  区域 A  "))
        self.assertEqual(region["name"], "区域 A")
        self.assertEqual(region["label"], "区域 A")
        self.assertFalse(rename_region(self.state, region_id, "区域 A"))
        self.assertFalse(rename_region(self.state, region_id, "   区域 A   "))
        self.assertFalse(rename_region(self.state, region_id, "   "))
        self.assertFalse(rename_region(self.state, "missing", "区域 B"))

    def test_show_all_blocks_single_lock_and_target_switching(self):
        first = add_region(self.state, self.context)
        second = add_region(self.state, self.context)
        self.assertTrue(select_target(self.state, SHOW_ALL_REGIONS_ID))
        self.assertTrue(self.state["show_all_regions"])
        self.assertFalse(lock_active(self.state, context=self.context))
        self.assertFalse(select_target(self.state, "missing"))
        self.assertTrue(select_target(self.state, first["region_id"]))
        self.assertFalse(self.state["show_all_regions"])
        self.assertEqual(self.state["selected_id"], first["region_id"])
        self.assertTrue(select_target(self.state, ""))
        self.assertIsNone(self.state["selected_id"])
        self.assertTrue(select_target(self.state, second["region_id"]))
        self.assertEqual(self.state["selected_id"], second["region_id"])

    def test_global_lock_freezes_each_regions_own_data_range(self):
        first = add_region(self.state, self.context)
        second = add_region(self.state, self.context)
        second["bounds"] = (4.0, 5.0, 0.0, 2.0)
        described = describe_enhancement(self.context, self.state)
        ranges = {
            item["region_id"]: tuple(item["data_range"])
            for item in described["regions"]
        }
        self.assertNotEqual(ranges[first["region_id"]], ranges[second["region_id"]])
        self.assertTrue(
            set_regions_locked(
                self.state, True, context=self.context, fields=described
            )
        )
        for region in self.state["regions"]:
            self.assertEqual(
                tuple(region["locked_range"]), ranges[region["region_id"]]
            )
        self.assertTrue(
            set_regions_locked(
                self.state, False, context=self.context, fields=described
            )
        )
        for region in self.state["regions"]:
            self.assertIsNone(region.get("locked_range"))

    def test_regions_for_filters_by_view_and_regions_are_view_bound(self):
        add_region(self.state, self.context)
        self.assertEqual(len(regions_for(self.context, self.state)), 1)
        volume_context = snapshot_context(make_volume_snapshot())
        self.assertEqual(list(regions_for(volume_context, self.state)), [])
        self.assertEqual(len(regions_for(self.context, self.state)), 1)
        volume_region = add_region(self.state, volume_context)
        self.assertEqual(volume_region["view"], "3d")
        self.assertEqual(len(regions_for(volume_context, self.state)), 1)
        self.assertEqual(len(regions_for(self.context, self.state)), 1)


if __name__ == "__main__":
    unittest.main()
