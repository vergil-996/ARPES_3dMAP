# -*- coding: utf-8 -*-
"""内置曲线只开放横轴裁剪，瀑布图与编号框选维持原有边界。"""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from bandscope.builtin.crop_selection import model as crop_model
from bandscope.builtin.crop_selection.manager import CropSelectionManager
from bandscope.contracts.services import EXT_CANVAS_TOOLS
from tests.builtin.test_crop_selection_support import CropFixture

CURVE_PAGE_KINDS = (
    "builtin:edc_curve",
    "builtin:slice_dos",
    "builtin:energy_dos",
    "builtin:generic_curve",
    "builtin:curve_comparison_1d",
    "builtin:log_curve",
    "builtin:generic_curves",
    "edc_waterfall:waterfall",
)


class CropCurvePageGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fx = CropFixture(with_shell=True)

    @classmethod
    def tearDownClass(cls):
        cls.fx.close()

    def _manager(self):
        providers = {
            item.tool_id: item
            for item in self.fx.kernel.contributions(EXT_CANVAS_TOOLS)
            if getattr(item, "tool_id", "").startswith("builtin.crop_selection:")
        }
        return providers[crop_model.CROP_TOOL_ID].manager

    def test_curve_page_kinds_are_listed_in_the_model(self):
        self.assertEqual(set(crop_model.CURVE_PAGE_KINDS), set(CURVE_PAGE_KINDS))
        self.assertFalse(hasattr(crop_model, "CROP_VISIBLE_VIEW_KINDS"))

    def test_only_builtin_curve_pages_can_crop_without_source(self):
        check = CropSelectionManager._page_can_crop
        for kind in CURVE_PAGE_KINDS:
            for source in ("s1", None):
                page = SimpleNamespace(source_id=source, page_kind=kind)
                self.assertEqual(check(page), kind != "edc_waterfall:waterfall", kind)
                self.assertFalse(check(page, crop_model.SELECTION_TOOL_ID), kind)
        for kind in ("builtin:home", "builtin:path_slice", "builtin:second_derivative"):
            self.assertTrue(check(SimpleNamespace(source_id="s1", page_kind=kind)), kind)
        self.assertFalse(check(SimpleNamespace(source_id=None, page_kind="builtin:home")))
        self.assertFalse(check(SimpleNamespace(page_kind="builtin:home")))
        self.assertFalse(check(None))

    def test_tool_provider_only_exposes_crop_on_curve_page(self):
        manager = self._manager()
        original = manager._page_for_view
        original_active = manager.active_view_id
        try:
            manager.active_view_id = lambda: "v-curve"
            manager._page_for_view = lambda view_id: SimpleNamespace(
                source_id="s1", page_kind="builtin:edc_curve"
            )
            providers = [
                item
                for item in self.fx.kernel.contributions(EXT_CANVAS_TOOLS)
                if getattr(item, "tool_id", "") in (
                    crop_model.CROP_TOOL_ID,
                    crop_model.SELECTION_TOOL_ID,
                )
            ]
            self.assertEqual(len(providers), 2)
            for provider in providers:
                self.assertEqual(provider.tool is not None, provider.tool_id == crop_model.CROP_TOOL_ID)
            manager._page_for_view = lambda view_id: SimpleNamespace(
                source_id="s1", page_kind="edc_waterfall:waterfall"
            )
            for provider in providers:
                self.assertIsNone(provider.tool)
            # 有数据源的 2D / 3D 页照常给出工具。
            manager._page_for_view = lambda view_id: SimpleNamespace(
                source_id="s1", page_kind="builtin:home"
            )
            for provider in providers:
                self.assertIsNotNone(provider.tool)
        finally:
            manager._page_for_view = original
            manager.active_view_id = original_active
