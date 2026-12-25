# -*- coding: utf-8 -*-
"""第 3 阶段插件侧贡献验收：框选次栏、工具栏显隐/启用、右键分析与曲线操作。"""
from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QAction, QApplication

import bandscope.ui.theme as theme
from bandscope.contracts.services import EXT_CANVAS_TOOLS, EXT_PAGE_TYPES, PageRecord
from bandscope.contracts.ui import ANCHOR_IDS, WorkspaceContext

from bandscope.builtin.crop_selection import entry as crop_entry
from bandscope.builtin.crop_selection.entry import (
    CROP_BUTTON_OBJECT_NAME,
    SELECTION_BUTTON_OBJECT_NAME,
)
from bandscope.builtin.crop_selection.model import (
    CROP_ANCHOR_ID,
    CROP_TOOL_ID,
    NEW_REGION_ITEM_ID,
    SELECTION_ANCHOR_ID,
    SELECTION_TOOL_ID,
)
from bandscope.builtin.slicing import entry as slicing_entry
from bandscope.builtin.slicing.common import (
    PATH_BUTTON_NAME,
    PATH_TOOLTIP,
    SLICE_TOOLTIPS,
)
from bandscope.builtin.slicing.registry import (
    register_runtime as register_slicing_runtime,
    unregister_runtime as unregister_slicing_runtime,
)
from bandscope.builtin.slicing.runtime import SlicingRuntime
from bandscope.builtin.spectral_analysis import entry as spectral_entry
from bandscope.builtin.spectral_analysis.registry import (
    register_runtime as register_spectral_runtime,
    unregister_runtime as unregister_spectral_runtime,
)
from tests.builtin.test_crop_selection_support import CropFixture

SELECTION_TOOL = "builtin.crop_selection:selection"


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


class _FakeContext:
    def __init__(self, plugin_id: str, token: str) -> None:
        self.plugin_id = plugin_id
        self.instance_token = token
        self.logger = None

    def contributions(self, _extension_id: str):
        return ()


class _FakeSpectralRuntime:
    def __init__(self) -> None:
        self.calls: list = []
        self.can_copy = True
        self.can_paste = True
        self.can_log = True
        self.curve_clipboard = None

    def create_edc(self, *args, **kwargs):
        self.calls.append("edc")

    def create_slice_dos(self, *args, **kwargs):
        self.calls.append("slice_dos")

    def create_energy_dos(self, *args, **kwargs):
        self.calls.append("energy_dos")

    def create_second_derivative(self, *args, **kwargs):
        self.calls.append("second_derivative")

    def copy_curve(self, *args, **kwargs):
        self.calls.append("copy")

    def paste_curve(self, *args, **kwargs):
        self.calls.append("paste")

    def apply_log_curve(self, *args, **kwargs):
        self.calls.append("log")

    def can_copy_curve(self, *args, **kwargs):
        return bool(self.can_copy)

    def can_paste_curve(self, *args, **kwargs):
        return bool(self.can_paste)

    def can_log_curve(self, *args, **kwargs):
        return bool(self.can_log)


class _FakeSlicingRuntime:
    def __init__(self) -> None:
        self.slices: list = []
        self.toggled = 0
        self.registered: list = []

    def create_axis_slice_from_action(self, axis_index):
        self.slices.append(int(axis_index))

    def toggle_path_tool(self):
        self.toggled += 1
        return False

    def register_action(self, action):
        self.registered.append(action)



def _context(**kwargs) -> WorkspaceContext:
    return WorkspaceContext(**kwargs)


def _spectral_items():
    return {item.item_id: item for item in spectral_entry._slot_contributions()}


def _slicing_items():
    """按真实激活流程获取 slicing 的 UI 槽位贡献（不启动内核）。"""
    captured = []

    class _PluginCtx:
        instance_token = "phase3-slicing-ctx"
        plugin_id = "builtin.slicing"
        logger = None

        def get_service(self, *_args, **_kwargs):
            return None

        def contribute(self, extension_id, contribution):
            if extension_id == "ui.slot":
                captured.append(contribution)

        def subscribe(self, *_args, **_kwargs):
            return None

        def track(self, *_args, **_kwargs):
            return None

    plugin = slicing_entry.SlicingPlugin()
    plugin.activate(_PluginCtx())
    try:
        return {
            item.item_id: item
            for item in captured
            if item.slot_id == "canvas.floating_toolbar"
        }
    finally:
        plugin.deactivate()


class SecondaryBarContributionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.token = "phase3-spectral-select"
        self.ctx = _FakeContext("builtin.spectral_analysis", self.token)
        self.runtime = _FakeSpectralRuntime()
        register_spectral_runtime(self.token, self.runtime)
        self.addCleanup(unregister_spectral_runtime, self.token)
        self.items = _spectral_items()

    def _make(self, item):
        widget = item.action_factory(self.ctx)
        if widget is not None:
            self.addCleanup(widget.deleteLater)
        return widget

    def test_main_toolbar_has_no_edc_or_t_slice_dos(self):
        self.assertEqual(
            {item.item_id for item in self.items.values() if item.slot_id == "canvas.floating_toolbar"},
            {spectral_entry.SLOT_LOG_CURVE, spectral_entry.SLOT_SECOND_DERIVATIVE},
        )
        edc = self.items[spectral_entry.SLOT_EDC]
        dos = self.items[spectral_entry.SLOT_SLICE_DOS]
        self.assertEqual(edc.slot_id, "canvas.selection_toolbar")
        self.assertEqual(dos.slot_id, "canvas.selection_toolbar")
        self.assertEqual(edc.anchor.relative_to, "anchor:sel.edc")
        self.assertEqual(dos.anchor.relative_to, "anchor:sel.slice_dos")

    def test_secondary_bar_text_order_and_geometry_match_1x(self):
        selection = [
            item
            for item in self.items.values()
            if item.slot_id == "canvas.selection_toolbar"
        ]
        anchor_order = list(ANCHOR_IDS["canvas.selection_toolbar"])
        selection.sort(key=lambda item: (anchor_order.index(item.anchor.relative_to), item.order))
        self.assertEqual(
            [item.item_id for item in selection],
            [spectral_entry.SLOT_EDC, spectral_entry.SLOT_SLICE_DOS],
        )
        edc = self._make(selection[0])
        dos = self._make(selection[1])
        for button, name, letter in (
            (edc, "生成 EDC", "E"),
            (dos, "切片内强度积分", "T"),
        ):
            self.assertEqual(button.text(), "")
            self.assertEqual(button.accessibleName(), name)
            self.assertEqual(button.toolTip(), name)
            self.assertEqual(button.property("iconLetter"), letter)
            self.assertEqual(button.property("buttonKind"), "quiet")
            self.assertTrue(button.property("compactIconButton"))
            self.assertEqual((button.width(), button.height()), (28, 26))
            self.assertEqual(button.focusPolicy(), Qt.StrongFocus)
            self.assertFalse(button.icon().isNull())
        edc.click()
        dos.click()
        self.assertEqual(self.runtime.calls, ["edc", "slice_dos"])

    def test_secondary_bar_visibility_requires_selection_tool(self):
        edc = self.items[spectral_entry.SLOT_EDC]
        dos = self.items[spectral_entry.SLOT_SLICE_DOS]
        for item in (edc, dos):
            self.assertFalse(item.when.matches(_context(
                view_kind="3d", page_kind="builtin:home", has_source=True,
                scan_frames=4, active_tool_ids=(),
            )))
            self.assertTrue(item.when.matches(_context(
                view_kind="3d", page_kind="builtin:home", has_source=True,
                scan_frames=4, active_tool_ids=(SELECTION_TOOL,),
            )))

    def test_edc_and_slice_dos_enable_matrix(self):
        edc = self.items[spectral_entry.SLOT_EDC]
        dos = self.items[spectral_entry.SLOT_SLICE_DOS]
        cases = [
            ("static_3d_home", dict(view_kind="3d", page_kind="builtin:home", page_params={}), 0, True, False),
            ("single_frame_4d_home", dict(view_kind="3d", page_kind="builtin:home", page_params={}), 1, True, False),
            ("multi_frame_4d_home", dict(view_kind="3d", page_kind="builtin:home", page_params={}), 4, True, True),
            ("home_slice_e", dict(view_kind="3d", page_kind="builtin:home", page_params={"slice_axis": 2}), 4, True, True),
            ("axis_integral_0", dict(view_kind="2d", page_kind="builtin:axis_integral", page_params={"axis_index": 0}), 4, True, True),
            ("axis_integral_1", dict(view_kind="2d", page_kind="builtin:axis_integral", page_params={"axis_index": 1}), 4, True, True),
            ("axis_integral_2_xy", dict(view_kind="2d", page_kind="builtin:axis_integral", page_params={"axis_index": 2}), 4, True, True),
            ("axis_integral_2_xy_single", dict(view_kind="2d", page_kind="builtin:axis_integral", page_params={"axis_index": 2}), 1, True, False),
            ("axis_integral_missing_axis", dict(view_kind="2d", page_kind="builtin:axis_integral", page_params={}), 4, False, False),
            ("axis_integral_crop_0", dict(view_kind="2d", page_kind="builtin:axis_integral_crop", page_params={"axis_index": 0}), 4, True, True),
            ("axis_integral_crop_2", dict(view_kind="2d", page_kind="builtin:axis_integral_crop", page_params={"axis_index": 2}), 4, True, True),
            ("path_page", dict(view_kind="2d", page_kind="builtin:path_slice", page_params={}), 4, False, False),
            ("result_2d", dict(view_kind="2d", page_kind="builtin:second_derivative", page_params={}), 4, False, False),
            ("result_1d_edc", dict(view_kind="1d", page_kind="builtin:edc_curve", page_params={}), 4, False, False),
            ("result_1d_dos", dict(view_kind="1d", page_kind="builtin:energy_dos", page_params={}), 4, False, False),
            ("comparison_custom", dict(view_kind="custom", page_kind="builtin:curve_comparison_1d", page_params={}), 4, False, False),
            ("empty_slot", dict(view_kind="empty", page_kind="", page_params={}), 4, False, False),
        ]
        for name, base, scan_frames, expect_edc, expect_dos in cases:
            context = _context(
                has_source=True,
                scan_frames=scan_frames,
                active_tool_ids=(SELECTION_TOOL,),
                **base,
            )
            self.assertEqual(bool(edc.enabled_when.matches(context)), expect_edc, (name, "EDC"))
            self.assertEqual(bool(dos.enabled_when.matches(context)), expect_dos, (name, "T"))
        no_source = _context(
            view_kind="3d", page_kind="builtin:home", has_source=False,
            scan_frames=4, active_tool_ids=(SELECTION_TOOL,),
        )
        self.assertFalse(edc.enabled_when.matches(no_source))
        self.assertFalse(dos.enabled_when.matches(no_source))
        # min_scan_frames=2 以接口字段表达，拒绝 0/1 帧
        self.assertEqual(dos.enabled_when.min_scan_frames, 2)
        self.assertFalse(dos.enabled_when.matches(_context(
            view_kind="3d", page_kind="builtin:home", has_source=True,
            scan_frames=1, active_tool_ids=(SELECTION_TOOL,),
        )))


class AnalysisMenuContributionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.token = "phase3-spectral-menu"
        self.ctx = _FakeContext("builtin.spectral_analysis", self.token)
        self.runtime = _FakeSpectralRuntime()
        register_spectral_runtime(self.token, self.runtime)
        self.addCleanup(unregister_spectral_runtime, self.token)
        self.items = _spectral_items()
        self.energy = self.items[spectral_entry.SLOT_ENERGY_DOS]
        self.second = self.items[spectral_entry.SLOT_SECOND_DERIVATIVE]

    def test_dos_in_menu_and_derivative_before_export(self):
        self.assertEqual(self.energy.slot_id, "canvas.context_menu")
        self.assertEqual(self.second.slot_id, "canvas.floating_toolbar")
        self.assertEqual(self.energy.anchor.relative_to, "anchor:ctx.analysis_submenu")
        self.assertEqual(self.second.anchor.relative_to, "anchor:tool.export")
        self.assertEqual(self.second.anchor.position, "before")
        self.assertEqual(self.energy.order, 10.0)
        self.assertEqual(self.second.order, 40.0)
        energy_action = self.energy.action_factory(self.ctx)
        second_action = self.second.action_factory(self.ctx)
        self.addCleanup(energy_action.deleteLater)
        self.addCleanup(second_action.deleteLater)
        self.assertIsInstance(energy_action, QAction)
        self.assertFalse(second_action.isCheckable())
        self.assertEqual(energy_action.text(), "能级态密度")
        self.assertEqual(second_action.text(), "∂²")
        self.assertEqual(second_action.accessibleName(), "二阶导")
        self.assertEqual((second_action.width(), second_action.height()), (28, 26))
        second_action.click()
        self.assertEqual(self.runtime.calls, ["second_derivative"])

    def test_energy_dos_and_second_derivative_availability_matrix(self):
        cases = [
            ("home_3d", "3d", "builtin:home", {}, True, True),
            ("home_slice_x", "3d", "builtin:home", {"slice_axis": 0}, True, True),
            ("home_slice_e", "3d", "builtin:home", {"slice_axis": 2}, True, False),
            ("home_slice_info_e", "3d", "builtin:home", {"slice_info": {"axis": 2}}, True, False),
            ("home_slice_info_y", "3d", "builtin:home", {"slice_info": {"axis": 1}}, True, True),
            ("axis_integral_0", "2d", "builtin:axis_integral", {"axis_index": 0}, True, True),
            ("axis_integral_1", "2d", "builtin:axis_integral", {"axis_index": 1}, True, True),
            ("axis_integral_2_xy", "2d", "builtin:axis_integral", {"axis_index": 2}, False, False),
            ("axis_integral_crop_0", "2d", "builtin:axis_integral_crop", {"axis_index": 0}, True, True),
            ("axis_integral_crop_1", "2d", "builtin:axis_integral_crop", {"axis_index": 1}, True, True),
            ("axis_integral_crop_2", "2d", "builtin:axis_integral_crop", {"axis_index": 2}, False, False),
            ("axis_integral_missing", "2d", "builtin:axis_integral", {}, False, False),
            ("energy_dos_result", "1d", "builtin:energy_dos", {}, False, False),
            ("edc_result", "1d", "builtin:edc_curve", {}, False, False),
            ("second_derivative_result", "2d", "builtin:second_derivative", {}, False, False),
            ("path_page", "2d", "builtin:path_slice", {}, False, True),
            ("empty", "empty", "", {}, False, False),
        ]
        for name, view_kind, page_kind, params, expect_energy, expect_second in cases:
            context = _context(
                view_kind=view_kind,
                page_kind=page_kind,
                page_params=params,
                has_source=True,
            )
            self.assertEqual(bool(self.energy.when.matches(context)), expect_energy, (name, "energy_dos"))
            self.assertEqual(bool(self.second.when.matches(context)), expect_second, (name, "second_derivative"))

    def test_curve_ops_visibility_and_1x_wording(self):
        copy_item = self.items[spectral_entry.SLOT_COPY_CURVE]
        paste_item = self.items[spectral_entry.SLOT_PASTE_CURVE]
        log_item = self.items[spectral_entry.SLOT_LOG_CURVE]
        for item in (copy_item, paste_item):
            self.assertEqual(item.slot_id, "canvas.context_menu")
            self.assertEqual(item.anchor.relative_to, "anchor:ctx.curve_ops")

        self.assertEqual(log_item.slot_id, "canvas.floating_toolbar")
        self.assertEqual(log_item.anchor.relative_to, "anchor:tool.export")
        self.assertEqual(log_item.anchor.position, "before")
        for kind in ("generic_curve", "generic_curves", "slice_dos", "energy_dos", "edc_curve"):
            self.assertTrue(log_item.when.matches(
                _context(view_kind="1d", page_kind="builtin:" + kind, has_source=False)
            ), kind)
        self.assertFalse(log_item.when.matches(
            _context(view_kind="custom", page_kind="builtin:log_curve", has_source=True)
        ))
        edc_page = _context(view_kind="1d", page_kind="builtin:edc_curve", has_source=True)
        compare_page = _context(view_kind="custom", page_kind="builtin:curve_comparison_1d", has_source=True)
        compare_view = _context(view_kind="1d_comparison", page_kind="builtin:curve_comparison_1d", has_source=True)
        map_page = _context(view_kind="2d", page_kind="builtin:second_derivative", has_source=True)
        home_page = _context(view_kind="3d", page_kind="builtin:home", has_source=True)
        waterfall_page = _context(view_kind="custom", page_kind="edc_waterfall:waterfall", has_source=True)

        # 1D 单曲线：可复制
        self.assertTrue(copy_item.when.matches(edc_page))
        self.assertTrue(paste_item.when.matches(edc_page))
        self.assertTrue(log_item.when.matches(edc_page))
        # 1D 比较页：单曲线复制不出现
        self.assertFalse(copy_item.when.matches(compare_page))
        self.assertTrue(paste_item.when.matches(compare_page))
        self.assertTrue(log_item.when.matches(compare_page))
        self.assertFalse(copy_item.when.matches(compare_view))
        self.assertTrue(log_item.when.matches(compare_view))
        # 2D / 3D / 外部 custom 页不出现
        for context in (map_page, home_page, waterfall_page):
            for item in (copy_item, paste_item, log_item):
                self.assertFalse(item.when.matches(context), item.item_id)

        copy_action = copy_item.action_factory(self.ctx)
        paste_action = paste_item.action_factory(self.ctx)
        log_action = log_item.action_factory(self.ctx)
        for action in (copy_action, paste_action, log_action):
            self.addCleanup(action.deleteLater)
        self.assertEqual(copy_action.text(), "复制")
        self.assertEqual(paste_action.text(), "粘贴")
        self.assertEqual(log_action.text(), "log")
        self.assertEqual(log_action.toolTip(), "取对数（log₁₀）")
        copy_action.trigger()
        paste_action.trigger()
        log_action.click()
        self.assertEqual(self.runtime.calls, ["copy", "paste", "log"])

    def test_curve_ops_factories_omit_items_when_unavailable(self):
        copy_item = self.items[spectral_entry.SLOT_COPY_CURVE]
        paste_item = self.items[spectral_entry.SLOT_PASTE_CURVE]
        log_item = self.items[spectral_entry.SLOT_LOG_CURVE]
        self.runtime.can_copy = False
        self.runtime.can_paste = False
        self.runtime.can_log = False
        self.assertIsNone(copy_item.action_factory(self.ctx))
        self.assertIsNone(paste_item.action_factory(self.ctx))
        # 工具栏工厂只运行一次；首次切到曲线页前也必须能构建按钮。
        button = log_item.action_factory(self.ctx)
        self.addCleanup(button.deleteLater)
        button.click()
        self.assertEqual(self.runtime.calls, [])
        self.runtime.can_log = True
        button.click()
        self.assertEqual(self.runtime.calls, ["log"])


class SlicingToolbarContributionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.token = "phase3-slicing-factory"
        self.ctx = _FakeContext("builtin.slicing", self.token)
        self.runtime = _FakeSlicingRuntime()
        register_slicing_runtime(self.token, self.runtime)
        self.addCleanup(unregister_slicing_runtime, self.token)
        self.items = _slicing_items()
        self.xy = self.items[slicing_entry.SLOT_SLICE_XY]
        self.xz = self.items[slicing_entry.SLOT_SLICE_XZ]
        self.yz = self.items[slicing_entry.SLOT_SLICE_YZ]
        self.path = self.items[slicing_entry.SLOT_PATH_SLICE]

    def _make(self, item):
        widget = item.action_factory(self.ctx)
        if widget is not None:
            self.addCleanup(widget.deleteLater)
        return widget

    def test_slice_buttons_visible_only_in_3d_volume_state(self):
        visible = _context(
            view_kind="3d", page_kind="builtin:home", has_source=True, page_params={}
        )
        hidden = [
            _context(view_kind="3d", page_kind="builtin:home", has_source=True, page_params={"slice_axis": 2}),
            _context(view_kind="3d", page_kind="builtin:home", has_source=True, page_params={"slice_info": {"axis": 1}}),
            _context(view_kind="2d", page_kind="builtin:axis_integral", has_source=True, page_params={"axis_index": 2}),
            _context(view_kind="2d", page_kind="builtin:second_derivative", has_source=True),
            _context(view_kind="2d", page_kind="builtin:path_slice", has_source=True),
            _context(view_kind="1d", page_kind="builtin:edc_curve", has_source=True),
            _context(view_kind="custom", page_kind="builtin:curve_comparison_1d", has_source=True),
            _context(view_kind="empty", page_kind="", has_source=False),
        ]
        for item in (self.xy, self.xz, self.yz):
            self.assertTrue(item.when.matches(visible), item.item_id)
            self.assertTrue(item.enabled_when.matches(visible), item.item_id)
            self.assertEqual(item.when.view_kinds, ("3d",), item.item_id)
            for context in hidden:
                self.assertFalse(item.when.matches(context), (item.item_id, context))
                self.assertFalse(item.enabled_when.matches(context), (item.item_id, context))

    def test_slice_buttons_use_1x_tooltips_and_34x26_preset_geometry(self):
        for item, label, axis, tooltip in (
            (self.xy, "XY", 2, SLICE_TOOLTIPS["xy"]),
            (self.xz, "XZ", 1, SLICE_TOOLTIPS["xz"]),
            (self.yz, "YZ", 0, SLICE_TOOLTIPS["yz"]),
        ):
            button = self._make(item)
            self.assertEqual(button.text(), label)
            self.assertEqual(button.toolTip(), tooltip)
            self.assertEqual((button.width(), button.height()), (28, 26))
            self.assertEqual(button.property("buttonKind"), "quiet")
            self.assertFalse(button.isCheckable())
            button.click()
            self.assertEqual(self.runtime.slices[-1], axis)
        self.assertEqual(self.runtime.slices, [2, 1, 0])

    def test_path_button_visibility_matches_1x_source_rules(self):
        self.assertEqual(self.path.anchor.relative_to, "anchor:tool.path_slice")
        allowed = [
            _context(view_kind="3d", page_kind="builtin:home", has_source=True, page_params={"slice_axis": 2}),
            _context(view_kind="3d", page_kind="builtin:home", has_source=True, page_params={"slice_info": {"axis": 2}}),
            _context(view_kind="2d", page_kind="builtin:axis_integral", has_source=True, page_params={"axis_index": 2}),
            _context(view_kind="2d", page_kind="builtin:axis_integral_crop", has_source=True, page_params={"axis_index": 2}),
        ]
        denied = [
            _context(view_kind="3d", page_kind="builtin:home", has_source=True, page_params={}),
            _context(view_kind="3d", page_kind="builtin:home", has_source=True, page_params={"slice_axis": 1}),
            _context(view_kind="2d", page_kind="builtin:axis_integral", has_source=True, page_params={"axis_index": 0}),
            _context(view_kind="2d", page_kind="builtin:axis_integral", has_source=True, page_params={"axis_index": 1}),
            _context(view_kind="2d", page_kind="builtin:axis_integral_crop", has_source=True, page_params={"axis_index": 1}),
            _context(view_kind="2d", page_kind="builtin:second_derivative", has_source=True),
            _context(view_kind="2d", page_kind="builtin:path_slice", has_source=True),
            _context(view_kind="1d", page_kind="builtin:edc_curve", has_source=True),
            _context(view_kind="2d", page_kind="builtin:axis_integral", has_source=False, page_params={"axis_index": 2}),
        ]
        for context in allowed:
            self.assertTrue(self.path.when.matches(context), context)
            self.assertTrue(self.path.enabled_when.matches(context), context)
        for context in denied:
            self.assertFalse(self.path.when.matches(context), context)
            self.assertFalse(self.path.enabled_when.matches(context), context)

    def test_path_button_uses_1x_icon_tooltip_and_quiet_geometry(self):
        button = self._make(self.path)
        self.assertEqual(button.text(), "")
        self.assertEqual(button.accessibleName(), PATH_BUTTON_NAME)
        self.assertEqual(button.toolTip(), PATH_TOOLTIP)
        self.assertTrue(button.isCheckable())
        self.assertTrue(button.property("compactIconButton"))
        self.assertEqual(button.property("buttonKind"), "quiet")
        self.assertEqual(button.property("fluentIconName"), "ic_fluent_bezier_curve_square_regular")
        self.assertEqual((button.width(), button.height()), (28, 26))
        self.assertFalse(button.icon().isNull())
        self.assertIn(button, self.runtime.registered)
        button.click()
        self.assertEqual(self.runtime.toggled, 1)



    def test_no_return_action(self):
        self.assertNotIn("builtin.slicing:return_3d", self.items)
        self.assertFalse(hasattr(SlicingRuntime, "return_to_3d_source"))


class CropSelectionPhase3Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.fx = CropFixture()
        self.addCleanup(self.fx.close)
        self.items = {
            item.item_id: item
            for item in self.fx.kernel.contributions("ui.slot")
            if item.slot_id in (
                "canvas.floating_toolbar",
                "canvas.selection_toolbar",
                "canvas.context_menu",
            )
            and item.item_id.startswith(("anchor:tool.", "builtin.crop_selection:", "anchor:sel."))
        }

    def test_crop_and_selection_enable_conditions(self):
        crop_item = self.items[CROP_ANCHOR_ID]
        selection_item = self.items[SELECTION_ANCHOR_ID]
        for item in (crop_item, selection_item):
            self.assertEqual(item.slot_id, "canvas.floating_toolbar")
            # 2D/3D 且有数据源：可见且启用
            for view_kind in ("2d", "3d"):
                context = _context(view_kind=view_kind, page_kind="builtin:home", has_source=True)
                self.assertTrue(item.when.matches(context))
                self.assertTrue(item.enabled_when.matches(context))
            # 内置单曲线和多曲线有横轴裁剪，独立插件和编号框选保持关闭。
            for view_kind, page_kind in (
                ("1d", "builtin:edc_curve"),
                ("1d", "builtin:generic_curve"),
                ("custom", "builtin:curve_comparison_1d"),
                ("custom", "builtin:generic_curves"),
                ("custom", "builtin:log_curve"),
                ("custom", "edc_waterfall:waterfall"),
                ("custom", "other:plot"),
            ):
                expected = item is crop_item and page_kind.startswith("builtin:")
                for has_source in (True, False):
                    context = _context(view_kind=view_kind, page_kind=page_kind, has_source=has_source)
                    self.assertEqual(item.when.matches(context), expected, context)
                    self.assertEqual(item.enabled_when.matches(context), expected, context)
            # 路径页有数据源：与普通 2D 页一样可见且启用
            path_context = _context(view_kind="2d", page_kind="builtin:path_slice", has_source=True)
            self.assertTrue(item.when.matches(path_context))
            self.assertTrue(item.enabled_when.matches(path_context))
            # 路径页无数据源 / 无数据页：不可激活（禁用）
            for context in (
                _context(view_kind="2d", page_kind="builtin:path_slice", has_source=False),
                _context(view_kind="2d", page_kind="builtin:home", has_source=False),
                _context(view_kind="3d", page_kind="builtin:home", has_source=False),
            ):
                self.assertFalse(item.enabled_when.matches(context), context)
            # 空视图槽不显示
            self.assertFalse(item.when.matches(_context(view_kind="empty", page_kind="", has_source=False)))

    def test_crop_and_selection_button_geometry_and_accessible_names(self):
        crop_button = self.fx.make_toolbar_widget(CROP_ANCHOR_ID)
        selection_button = self.fx.make_toolbar_widget(SELECTION_ANCHOR_ID)
        self.addCleanup(crop_button.deleteLater)
        self.addCleanup(selection_button.deleteLater)
        for button, name, object_name, icon_name, tooltip in (
            (crop_button, "裁剪", CROP_BUTTON_OBJECT_NAME, "ic_fluent_crop_regular",
             "拖动曲线的两条竖线或图中的选框，在浮窗中确认裁剪。按 Esc 取消。"),
            (selection_button, "框选范围", SELECTION_BUTTON_OBJECT_NAME, "ic_fluent_select_object_regular",
             "框选范围"),
        ):
            self.assertEqual(button.objectName(), object_name)
            self.assertEqual(button.accessibleName(), name)
            self.assertEqual(button.toolTip(), tooltip)
            self.assertEqual(button.text(), "")
            self.assertTrue(button.isCheckable())
            self.assertTrue(button.property("compactIconButton"))
            self.assertEqual(button.property("buttonKind"), "quiet")
            self.assertEqual(button.property("fluentIconName"), icon_name)
            self.assertEqual((button.width(), button.height()), (28, 26))
            self.assertEqual(button.focusPolicy(), Qt.StrongFocus)
            self.assertFalse(button.icon().isNull())

    def test_new_region_secondary_bar_item(self):
        item = self.items[NEW_REGION_ITEM_ID]
        self.assertEqual(item.slot_id, "canvas.selection_toolbar")
        self.assertEqual(item.anchor.relative_to, "anchor:sel.new_region")
        self.assertEqual(item.order, 30.0)
        self.assertIsNotNone(item.widget_factory)
        active = _context(
            view_kind="2d", page_kind="builtin:home", has_source=True,
            active_tool_ids=(SELECTION_TOOL_ID,),
        )
        inactive = _context(
            view_kind="2d", page_kind="builtin:home", has_source=True, active_tool_ids=(),
        )
        path_active = _context(
            view_kind="2d", page_kind="builtin:path_slice", has_source=True,
            active_tool_ids=(SELECTION_TOOL_ID,),
        )
        self.assertTrue(item.when.matches(active))
        self.assertTrue(item.enabled_when.matches(active))
        self.assertFalse(item.when.matches(inactive))
        self.assertTrue(item.when.matches(path_active))
        self.assertTrue(item.enabled_when.matches(path_active))
        with self.fx.as_plugin():
            button = item.widget_factory(None, self.fx.plugin_ctx)
        self.addCleanup(button.deleteLater)
        self.assertEqual(button.accessibleName(), "新增框选范围")
        self.assertEqual(button.toolTip(), "新增框选范围")
        self.assertEqual(button.text(), "")
        self.assertFalse(button.isCheckable())
        self.assertEqual(button.property("fluentIconName"), "ic_fluent_add_regular")
        self.assertEqual(button.property("buttonKind"), "quiet")
        self.assertTrue(button.property("compactIconButton"))
        self.assertEqual((button.width(), button.height()), (28, 26))

    def test_plugin_contributes_no_context_menu_items(self):
        """1.x 右键不常驻裁剪 / 置空 / 新建选区 / 移除当前选区（G4-007）。

        裁剪 / 置空只在裁剪浮窗，「移除选区」只在框选浮窗，新增范围在框选次栏；
        本插件因此不再向 ``canvas.context_menu`` 贡献任何动作。
        """
        menu_items = [
            item for item in self.items.values() if item.slot_id == "canvas.context_menu"
        ]
        self.assertEqual(menu_items, [])
        for item_id in (
            "builtin.crop_selection:menu_crop",
            "builtin.crop_selection:menu_erase",
            "builtin.crop_selection:menu_selection_add",
            "builtin.crop_selection:menu_selection_remove",
        ):
            self.assertNotIn(item_id, self.items)

    def test_manager_accepts_path_page_and_rejects_no_data_page(self):
        fx = self.fx
        path_page = PageRecord(
            page_id="p-path",
            source_id="synth-source",
            parent_page_id=None,
            page_kind="builtin:path_slice",
            owner_plugin_id="probe.pages",
            title="路径切片",
            provenance={"params": {}},
        )
        fx.workspace.register_page(path_page, view_id="v-path", focused=True)
        providers = {
            item.tool_id: item
            for item in fx.kernel.contributions(EXT_CANVAS_TOOLS)
            if getattr(item, "tool_id", "").startswith("builtin.crop_selection:")
        }
        # 路径页（2.0 起）有数据源即可用：页面可裁剪，工具随聚焦登记。
        self.assertTrue(fx.manager._page_can_crop(path_page))
        self.assertIsNotNone(providers[CROP_TOOL_ID].tool)
        self.assertIsNotNone(providers[SELECTION_TOOL_ID].tool)
        # 带快照的路径页上的真实激活与序号锚见 tests.builtin.test_crop_selection_path_slice。

        nodata_page = PageRecord(
            page_id="p-nosource",
            source_id=None,
            parent_page_id=None,
            page_kind="builtin:home",
            owner_plugin_id="probe.pages",
            title="无数据页",
            provenance={"params": {}},
        )
        fx.workspace.register_page(nodata_page, view_id="v-nosource", focused=True)
        self.assertFalse(fx.manager.user_toggled_tool("crop", True))
        self.assertFalse(fx.manager.user_toggled_tool("selection", True))
        with fx.as_plugin():
            fx.manager.tool_activated(CROP_TOOL_ID, "v-nosource")
            fx.manager.tool_activated(SELECTION_TOOL_ID, "v-nosource")
        self.assertIsNone(fx.active_tool("v-nosource"))
        self.assertEqual(fx.layers("v-nosource"), [])
        self.assertIsNone(fx.manager.crop_controller.selection_for_page("p-nosource"))
        self.assertFalse(tuple(fx.manager.selection_controller.entries_for_page("p-nosource")))


if __name__ == "__main__":
    unittest.main()
