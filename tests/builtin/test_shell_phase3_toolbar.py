# -*- coding: utf-8 -*-
"""builtin.shell 第 3 阶段：悬浮工具栏、框选次栏、每视图状态与让位（离屏 + 合成）。"""
from __future__ import annotations

import sys
import unittest

from PyQt5.QtCore import QPoint, QSize, Qt
from PyQt5.QtGui import QIcon, QPixmap
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import (
    QAbstractButton,
    QAction,
    QApplication,
    QDialog,
    QFrame,
    QLabel,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_SHELL, EXT_UI_SLOTS
from bandscope.contracts.ui import (
    AnchorSpec,
    SlotContribution,
    VisibilityPredicate,
    WorkspaceContext,
)
from tests.builtin.test_shell_slots import _shell_plugin, make_harness_kernel


class _AppMixin:
    app = None

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def tearDown(self):
        import bandscope.ui.theme as theme

        theme.set_theme("light")
        app = QApplication.instance()
        if app is not None:
            from PyQt5.QtCore import QCoreApplication, QEvent

            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()


class _ContributionPlugin(BandScopePlugin):
    def __init__(self, items):
        self.items = list(items)
        self.ctx = None

    def activate(self, ctx):
        self.ctx = ctx
        for item in self.items:
            ctx.contribute(EXT_UI_SLOTS, item)

    def deactivate(self):
        pass


def _button_factory(text="", *, object_name="", checkable=False):
    def factory(parent, ctx):
        button = QToolButton(parent)
        button.setText(text)
        if object_name:
            button.setObjectName(object_name)
        if checkable:
            button.setCheckable(True)
        button.setAccessibleName(text or object_name)
        return button

    return factory


def _action_with_icon(text):
    def factory(ctx):
        pixmap = QPixmap(16, 16)
        pixmap.fill(Qt.black)
        action = QAction(text)
        action.setIcon(QIcon(pixmap))
        return action

    return factory


def _action_text(text):
    def factory(ctx):
        return QAction(text)

    return factory


class _Phase3ToolbarCase(_AppMixin, unittest.TestCase):
    def setUp(self):
        self.kernel = make_harness_kernel()
        self.shell_instance = self.kernel.activate(
            _shell_plugin(), plugin_id="builtin.shell", version="2.0.0"
        )
        self.shell = self.kernel.service(CORE_SHELL)
        self.window = self.shell._ensure_window_raw()
        self.window.show()
        self.app.processEvents()

    def tearDown(self):
        try:
            self.kernel.shutdown()
        except Exception:
            pass
        app = QApplication.instance()
        if app is not None:
            app.processEvents()
        super().tearDown()

    def activate(self, items, plugin_id="probe.toolbar"):
        return self.kernel.activate(
            _ContributionPlugin(items), plugin_id=plugin_id, version="1.0.0"
        )

    def set_context(self, **kwargs):
        self.shell.set_workspace_context(WorkspaceContext(**kwargs))
        self.app.processEvents()


class SelectionToolbarHostTests(_Phase3ToolbarCase):
    def test_new_slot_host_exists_and_enabled_when_predicate(self):
        host = self.window.slot_host("canvas.selection_toolbar")
        self.assertIsNotNone(host)
        self.assertTrue(self.shell.health_check())
        self.assertIsNotNone(self.shell._ensure_window_raw().floating_selection_panel)

        self.activate(
            [
                SlotContribution(
                    item_id="anchor:sel.edc",
                    slot_id="canvas.selection_toolbar",
                    when=VisibilityPredicate(tool_ids=("builtin.crop_selection:selection",)),
                    enabled_when=VisibilityPredicate(min_scan_frames=2),
                    widget_factory=_button_factory("生成 EDC"),
                ),
                SlotContribution(
                    item_id="anchor:sel.slice_dos",
                    slot_id="canvas.selection_toolbar",
                    enabled_when=VisibilityPredicate(min_scan_frames=2),
                    widget_factory=_button_factory("切片内强度积分"),
                ),
                SlotContribution(
                    item_id="anchor:sel.new_region",
                    slot_id="canvas.selection_toolbar",
                    when=VisibilityPredicate(tool_ids=("builtin.crop_selection:selection",)),
                    widget_factory=_button_factory("新增框选范围"),
                ),
            ]
        )
        self.shell.refresh_slots()
        self.app.processEvents()

        # 框选工具未激活：带 tool_ids 条件的两项隐藏，无 when 项可见但按帧数禁用。
        self.set_context(
            view_kind="2d", has_source=True, active_tool_ids=(), scan_frames=1
        )
        self.assertFalse(host.entry_visible("anchor:sel.edc"))
        self.assertFalse(host.entry_visible("anchor:sel.new_region"))
        self.assertTrue(host.entry_visible("anchor:sel.slice_dos"))
        self.assertFalse(host.entry_enabled("anchor:sel.slice_dos"))
        edc_widget = host.widgets_for_item("anchor:sel.edc")[0]
        self.assertTrue(edc_widget.isHidden())
        dos_widget = host.widgets_for_item("anchor:sel.slice_dos")[0]
        self.assertFalse(dos_widget.isHidden())
        self.assertFalse(dos_widget.isEnabled())

        # 工具激活但仅 1 帧：EDC 可见但禁用；新增框选范围可见可用。
        self.set_context(
            view_kind="2d",
            has_source=True,
            active_tool_ids=("builtin.crop_selection:selection",),
            scan_frames=1,
        )
        self.assertTrue(host.entry_visible("anchor:sel.edc"))
        self.assertFalse(host.entry_enabled("anchor:sel.edc"))
        edc_widget = host.widgets_for_item("anchor:sel.edc")[0]
        self.assertFalse(edc_widget.isHidden())
        self.assertFalse(edc_widget.isEnabled())
        self.assertTrue(host.entry_enabled("anchor:sel.new_region"))
        self.assertFalse(host.entry_enabled("anchor:sel.slice_dos"))

        # 至少两个扫描帧：条件满足的项恢复可用。
        self.set_context(
            view_kind="2d",
            has_source=True,
            active_tool_ids=("builtin.crop_selection:selection",),
            scan_frames=25,
        )
        self.assertTrue(host.entry_enabled("anchor:sel.edc"))
        self.assertTrue(host.entry_enabled("anchor:sel.slice_dos"))
        self.assertTrue(host.entry_enabled("anchor:sel.new_region"))
        self.assertTrue(host.widgets_for_item("anchor:sel.edc")[0].isEnabled())
        self.shell.set_workspace_context(None)

    def test_selection_panel_visibility_driven_by_active_tool_ids(self):
        self.activate(
            [
                SlotContribution(
                    item_id="anchor:tool.selection",
                    slot_id="canvas.floating_toolbar",
                    widget_factory=_button_factory("框选范围", object_name="probe_selection"),
                ),
                SlotContribution(
                    item_id="anchor:sel.edc",
                    slot_id="canvas.selection_toolbar",
                    widget_factory=_button_factory("生成 EDC"),
                ),
            ]
        )
        self.shell.refresh_slots()
        self.app.processEvents()
        panel = self.window.floating_selection_panel
        self.assertIsNotNone(panel)

        self.set_context(view_kind="2d", view_id="view-1", has_source=True, active_tool_ids=())
        self.assertFalse(panel._visible_requested)

        self.set_context(
            view_kind="2d",
            view_id="view-1",
            has_source=True,
            active_tool_ids=("builtin.crop_selection:selection",),
        )
        self.assertTrue(panel._visible_requested)
        self.assertIsNotNone(panel._target_widget)
        anchor = self.window._selection_tool_anchor_widget()
        self.assertIsNotNone(anchor)
        self.assertIs(panel._anchor_widget, anchor)

        self.set_context(
            view_kind="2d", view_id="view-1", has_source=True, active_tool_ids=("other",)
        )
        self.assertFalse(panel._visible_requested)
        self.shell.set_workspace_context(None)

        # 锚定在框选按钮左侧的几何计算（离屏记录逻辑落点）。
        target = QWidget()
        target.resize(500, 400)
        target.show()
        anchor = QWidget(target)
        anchor.setGeometry(360, 120, 28, 26)
        anchor.show()
        self.app.processEvents()
        panel.update_state(visible=True, target=target, anchor=anchor)
        self.assertIsNotNone(panel.last_local_position)
        local_x, local_y = panel.last_local_position
        self.assertLess(local_x, 360)
        self.assertGreaterEqual(local_x, 4)
        self.assertGreaterEqual(local_y, 4)
        self.assertLessEqual(local_y, 400)
        panel.update_state(visible=False, target=target, anchor=anchor)
        target.close()
        target.deleteLater()
        self.app.processEvents()


class FloatingToolbarVisibilityTests(_Phase3ToolbarCase):
    def test_1d_page_keeps_toolbar_and_hides_inapplicable_tools(self):
        self.activate(
            [
                SlotContribution(
                    item_id="probe:slice3d",
                    slot_id="canvas.floating_toolbar",
                    anchor=AnchorSpec(relative_to="anchor:tool.slice_xy", position="after"),
                    when=VisibilityPredicate(view_kinds=("3d",)),
                    action_factory=_action_text("XY"),
                ),
                SlotContribution(
                    item_id="probe:export1d",
                    slot_id="canvas.floating_toolbar",
                    anchor=AnchorSpec(relative_to="anchor:tool.export", position="after"),
                    when=VisibilityPredicate(view_kinds=("1d",)),
                    widget_factory=_button_factory("导出结果"),
                ),
            ]
        )
        self.shell.refresh_slots()
        self.app.processEvents()
        overlay = self.window.floating_toolbar_overlay
        host = self.window.slot_host("canvas.floating_toolbar")

        self.set_context(view_kind="1d", has_source=True, view_id="view-1d")
        self.assertTrue(overlay._should_show)
        self.assertIsNotNone(overlay.target_widget)
        self.assertEqual(overlay.active_view_id, "view-1d")
        self.assertFalse(host.entry_visible("probe:slice3d"))
        self.assertTrue(host.widgets_for_item("probe:slice3d")[0].isHidden())
        self.assertTrue(host.entry_visible("probe:export1d"))
        self.assertFalse(host.widgets_for_item("probe:export1d")[0].isHidden())
        self.assertTrue(overlay._has_visible_items())

        # 空视图仍不显示工具栏。
        self.set_context(view_kind="empty", has_source=False, view_id="view-empty")
        self.assertFalse(overlay._should_show)
        self.assertIsNone(overlay.target_widget)
        self.shell.set_workspace_context(None)

    def test_1x_visual_order_grouping_and_button_geometry(self):
        items = [
            SlotContribution(
                item_id="probe:preset3d",
                slot_id="canvas.floating_toolbar",
                anchor=AnchorSpec(relative_to="anchor:tool.preset_3d", position="after"),
                widget_factory=_button_factory("3D"),
            ),
            SlotContribution(
                item_id="probe:slice_xy",
                slot_id="canvas.floating_toolbar",
                anchor=AnchorSpec(relative_to="anchor:tool.slice_xy", position="after"),
                action_factory=_action_text("XY"),
            ),
            SlotContribution(
                item_id="probe:slice_xz",
                slot_id="canvas.floating_toolbar",
                anchor=AnchorSpec(relative_to="anchor:tool.slice_xz", position="after"),
                action_factory=_action_text("XZ"),
            ),
            SlotContribution(
                item_id="probe:slice_yz",
                slot_id="canvas.floating_toolbar",
                anchor=AnchorSpec(relative_to="anchor:tool.slice_yz", position="after"),
                action_factory=_action_text("YZ"),
            ),
            SlotContribution(
                item_id="anchor:tool.reset",
                slot_id="canvas.floating_toolbar",
                widget_factory=_button_factory("重置视角", object_name="probe_reset"),
            ),
            SlotContribution(
                item_id="anchor:tool.axes",
                slot_id="canvas.floating_toolbar",
                widget_factory=_button_factory("显示坐标", object_name="probe_axes"),
            ),
            SlotContribution(
                item_id="anchor:tool.flip",
                slot_id="canvas.floating_toolbar",
                widget_factory=_button_factory("图像翻转", object_name="probe_flip"),
            ),
            SlotContribution(
                item_id="anchor:tool.rotation",
                slot_id="canvas.floating_toolbar",
                widget_factory=_button_factory("Z 轴旋转", object_name="probe_rotation"),
            ),
            SlotContribution(
                item_id="probe:path",
                slot_id="canvas.floating_toolbar",
                anchor=AnchorSpec(relative_to="anchor:tool.path_slice", position="after"),
                action_factory=_action_with_icon("路径"),
            ),
            SlotContribution(
                item_id="anchor:tool.selection",
                slot_id="canvas.floating_toolbar",
                widget_factory=_button_factory("框选范围", object_name="probe_selection"),
            ),
            SlotContribution(
                item_id="anchor:tool.crop",
                slot_id="canvas.floating_toolbar",
                widget_factory=_button_factory("裁剪", object_name="probe_crop"),
            ),
            SlotContribution(
                item_id="anchor:tool.export",
                slot_id="canvas.floating_toolbar",
                widget_factory=_button_factory("导出结果", object_name="probe_export"),
            ),
            SlotContribution(
                item_id="anchor:tool.focus",
                slot_id="canvas.floating_toolbar",
                widget_factory=_button_factory("专注画布", object_name="probe_focus"),
            ),
        ]
        self.activate(items)
        self.shell.refresh_slots()
        self.app.processEvents()
        self.set_context(view_kind="3d", has_source=True, view_id="view-3d")
        host = self.window.slot_host("canvas.floating_toolbar")

        # 普通工具：28×26 + 16px 图标；预设：34×26 nav_tab。
        reset = host.widgets_for_item("anchor:tool.reset")[0]
        self.assertIsInstance(reset, QToolButton)
        self.assertEqual((reset.width(), reset.height()), (28, 26))
        self.assertEqual(reset.iconSize(), QSize(16, 16))
        self.assertEqual(reset.focusPolicy(), Qt.StrongFocus)
        self.assertEqual(reset.property("bandscopeToolbarRole"), "tool")

        path_button = host.widgets_for_item("probe:path")[0]
        self.assertEqual((path_button.width(), path_button.height()), (28, 26))
        self.assertEqual(path_button.iconSize(), QSize(16, 16))

        preset = host.widgets_for_item("probe:preset3d")[0]
        self.assertEqual((preset.width(), preset.height()), (34, 26))
        self.assertEqual(preset.text(), "3D")
        self.assertTrue(preset.isCheckable())
        self.assertTrue(preset.styleSheet())
        self.assertEqual(preset.property("bandscopeToolbarRole"), "preset")

        for item_id, label in (
            ("probe:slice_xy", "XY"),
            ("probe:slice_xz", "XZ"),
            ("probe:slice_yz", "YZ"),
        ):
            button = host.widgets_for_item(item_id)[0]
            self.assertEqual((button.width(), button.height()), (28, 26), label)
            self.assertEqual(button.text(), label)
            self.assertTrue(button.styleSheet())
            self.assertEqual(button.property("bandscopeToolbarRole"), "preset")

        # 1.x 视觉顺序：预设 → 重置 → axes/flip/rotation → 路径/框选/裁剪/导出 → 专注。
        layout = host.layout()
        sequence = []
        for index in range(layout.count()):
            widget = layout.itemAt(index).widget()
            if widget is None:
                continue
            if widget.property("bandscopeToolbarSeparator"):
                sequence.append("sep")
            elif widget.property("bandscopeItemId"):
                sequence.append(str(widget.property("bandscopeItemId")))
            elif widget.property("bandscopeAnchorId"):
                sequence.append(str(widget.property("bandscopeAnchorId")))
        expected_order = [
            "probe:preset3d",
            "probe:slice_xy",
            "probe:slice_xz",
            "probe:slice_yz",
            "anchor:tool.reset",
            "anchor:tool.axes",
            "anchor:tool.flip",
            "anchor:tool.rotation",
            "probe:path",
            "anchor:tool.selection",
            "anchor:tool.crop",
            "anchor:tool.export",
            "anchor:tool.focus",
        ]
        positions = []
        for item_id in expected_order:
            target = item_id
            if item_id.startswith("anchor:"):
                cell = host.anchor_cell(item_id)
                target = cell
                index = sequence.index(item_id) if item_id in sequence else -1
                if index < 0:
                    # 锚点 cell 在布局序列里以 anchor id 记录。
                    index = next(
                        i for i, entry in enumerate(sequence) if entry == item_id
                    )
            else:
                index = sequence.index(item_id)
            positions.append((item_id, index))
        ordered_indices = [index for _item, index in positions]
        self.assertEqual(ordered_indices, sorted(ordered_indices))
        # 分组之间有分隔线：top|view、view|actions、actions|focus。
        self.assertGreaterEqual(sequence.count("sep"), 3)
        self.assertLess(
            sequence.index("anchor:tool.reset"),
            sequence.index("sep"),
        )
        self.assertLess(sequence.index("sep"), sequence.index("anchor:tool.axes"))
        last_export = max(
            i for i, entry in enumerate(sequence) if entry == "anchor:tool.export"
        )
        focus_index = sequence.index("anchor:tool.focus")
        self.assertIn("sep", sequence[last_export + 1:focus_index])
        self.shell.set_workspace_context(None)

    def test_per_view_state_saved_and_restored(self):
        self.activate(
            [
                SlotContribution(
                    item_id="probe:toggle",
                    slot_id="canvas.floating_toolbar",
                    anchor=AnchorSpec(relative_to="anchor:tool.rotation", position="after"),
                    widget_factory=_button_factory(
                        "切换", object_name="probe_toggle", checkable=True
                    ),
                )
            ]
        )
        self.shell.refresh_slots()
        self.app.processEvents()
        overlay = self.window.floating_toolbar_overlay
        host = self.window.slot_host("canvas.floating_toolbar")

        self.set_context(view_kind="2d", view_id="view-A", has_source=True)
        toggle = host.widgets_for_item("probe:toggle")[0]
        self.assertTrue(toggle.isCheckable())
        overlay.set_user_ratio((0.25, 0.40))
        toggle.setChecked(True)

        self.set_context(view_kind="2d", view_id="view-B", has_source=True)
        self.assertIsNone(overlay.user_ratio)
        overlay.set_user_ratio((0.75, 0.20))
        toggle.setChecked(False)

        self.set_context(view_kind="2d", view_id="view-A", has_source=True)
        self.assertEqual(overlay.user_ratio, (0.25, 0.40))
        self.assertTrue(toggle.isChecked())

        self.set_context(view_kind="2d", view_id="view-B", has_source=True)
        self.assertEqual(overlay.user_ratio, (0.75, 0.20))
        self.assertFalse(toggle.isChecked())

        # capture_state / restore_state 直接往返也保留勾选与位置比例。
        state = overlay.capture_state()
        self.assertEqual(state["position_ratio"], (0.75, 0.20))
        overlay.set_user_ratio((0.1, 0.1))
        toggle.setChecked(True)
        overlay.restore_state(state)
        self.assertEqual(overlay.user_ratio, (0.75, 0.20))
        self.assertFalse(toggle.isChecked())
        self.shell.set_workspace_context(None)

    def test_repositions_when_target_geometry_changes(self):
        self.set_context(view_kind="2d", view_id="view-geo", has_source=True)
        overlay = self.window.floating_toolbar_overlay
        target = QWidget()
        target.resize(500, 400)
        target.show()
        self.app.processEvents()
        overlay.set_target_widget(target, visible=True, view_id="view-geo")
        width, height = overlay._last_size or (42, 42)
        self.assertEqual(
            overlay.last_local_position[0], max(4, 500 - width - 12)
        )
        overlay.set_user_ratio((0.5, 0.5))
        first = overlay.last_local_position
        self.assertIsNotNone(first)

        target.resize(800, 400)
        self.app.processEvents()
        moved = overlay.last_local_position
        self.assertNotEqual(moved, first)
        expected_x = int(round(0.5 * (800 - width)))
        self.assertAlmostEqual(moved[0], max(4, min(800 - width - 4, expected_x)), delta=2)
        target.close()
        target.deleteLater()
        self.app.processEvents()
        self.shell.set_workspace_context(None)


class _FakePopup(QFrame):
    def __init__(self, parent):
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint)
        self.dismiss_calls = 0
        self.hide_events = 0
        self.committed = 0
        self._dirty = True

    def dismiss(self):
        self.dismiss_calls += 1
        self._dirty = False
        self.hide()

    def hideEvent(self, event):  # noqa: N802
        self.hide_events += 1
        if self._dirty:
            self.committed += 1
        super().hideEvent(event)


class _PopupTool(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.button = QToolButton(self)
        self.button.setAccessibleName("Z 轴旋转")
        self.button.setToolTip("Z 轴旋转")
        layout.addWidget(self.button)
        self.popup = _FakePopup(self)
        self.popup.resize(120, 60)
        self.toggle_calls = 0

    def toggle_panel(self):
        self.toggle_calls += 1
        if self.popup.isVisible():
            self.popup.hide()
        else:
            self.popup.show()


class DialogYieldTests(_Phase3ToolbarCase):
    def test_popup_yields_to_dialog_without_commit_and_restores(self):
        def factory(parent, ctx):
            return _PopupTool(parent)

        self.activate(
            [
                SlotContribution(
                    item_id="probe:rotation_popup",
                    slot_id="canvas.floating_toolbar",
                    anchor=AnchorSpec(relative_to="anchor:tool.rotation", position="after"),
                    widget_factory=factory,
                )
            ]
        )
        self.shell.refresh_slots()
        self.app.processEvents()
        self.set_context(view_kind="2d", view_id="view-pop", has_source=True)
        overlay = self.window.floating_toolbar_overlay
        host = self.window.slot_host("canvas.floating_toolbar")
        tool = host.widgets_for_item("probe:rotation_popup")[0]
        popup = tool.popup
        popup.show()
        self.app.processEvents()
        self.assertTrue(popup.isVisible())

        dialog = QDialog(self.window)
        dialog.setModal(False)
        dialog.show()
        self.app.processEvents()
        QTest.qWait(30)
        self.app.processEvents()
        self.assertFalse(popup.isVisible())
        self.assertEqual(popup.dismiss_calls, 1)
        self.assertEqual(popup.committed, 0)
        self.assertTrue(overlay._popups_suspended)

        dialog.close()
        self.app.processEvents()
        QTest.qWait(30)
        self.app.processEvents()
        self.assertTrue(popup.isVisible())
        self.assertGreaterEqual(tool.toggle_calls, 1)
        self.assertEqual(popup.committed, 0)
        self.assertEqual(popup.dismiss_calls, 1)
        self.assertFalse(overlay._popups_suspended)
        dialog.deleteLater()
        self.app.processEvents()
        self.shell.set_workspace_context(None)

    def test_non_blocking_companion_window_keeps_floating_toolbar_active(self):
        from bandscope.ui.floating_layer import NON_BLOCKING_WINDOW_PROP

        self.activate(
            [
                SlotContribution(
                    item_id="anchor:tool.focus",
                    slot_id="canvas.floating_toolbar",
                    widget_factory=_button_factory("聚焦"),
                )
            ]
        )
        self.shell.refresh_slots()
        self.app.processEvents()
        self.set_context(view_kind="2d", view_id="view-companion", has_source=True)
        overlay = self.window.floating_toolbar_overlay
        self.assertFalse(overlay._host_suspended)

        companion = QDialog(self.window)
        companion.setModal(False)
        companion.setProperty(NON_BLOCKING_WINDOW_PROP, True)
        companion.show()
        self.app.processEvents()
        QTest.qWait(30)
        self.app.processEvents()
        self.assertFalse(overlay._host_suspended)

        companion.close()
        companion.deleteLater()
        self.app.processEvents()
        self.shell.set_workspace_context(None)


if __name__ == "__main__":
    unittest.main()
