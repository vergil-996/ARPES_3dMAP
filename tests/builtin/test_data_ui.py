# -*- coding: utf-8 -*-
"""R4B 数据源界面层离屏回归：打开数据、源切换、轴分配、绘制比例与资源释放。

全部使用合成 NPZ 与临时目录；通过真实 KernelRuntime 引导（壳、工作区、数据、画布等），
不读取真实实验文件、用户注册表或已安装插件。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtCore import QTimer, Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QComboBox, QDialog, QDialogButtonBox, QPushButton

from bandscope.builtin.data import ui_bridge
from bandscope.builtin.data.settings_page import (
    GPU_UNAVAILABLE_TEXT,
    UI_PAGE_OBJECT_NAME as SETTINGS_PAGE_OBJECT_NAME,
)
from bandscope.builtin.data.widgets import (
    AxisAssignmentButton,
    DrawingRatioButton,
    OpenDataButton,
)
from bandscope.contracts.services import CORE_DATA, CORE_SHELL, CORE_WORKSPACE
from bandscope.core import drawing_ratio as ratio_model
from bandscope.core.axis_interval import (
    AUTO_DOCKING,
    CONTINUOUS_DOCKING,
    PAN_FRAMES,
    PAN_PHYSICAL,
)
from bandscope.core.drawing_ratio import DrawingRatio
from tests.builtin.test_display_controls_support import (
    boot_wave2_runtime,
    ensure_app,
    process_events,
    write_synthetic_4d,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class DataUiFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-data-ui-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None
        self.window = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=5)
        self._tmp.cleanup()

    # ------------------------------------------------------------------ 引导与定位
    def boot(self, *, show_window: bool = True):
        runtime, receipt = boot_wave2_runtime(self.tmp_root)
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertIn("builtin.data", receipt.activated)
        self.assertIn("builtin.shell", receipt.activated)
        self.assertIn("builtin.workspace", receipt.activated)
        self.shell = runtime.services.lookup(CORE_SHELL)
        self.workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.data = runtime.services.lookup(CORE_DATA)
        self.assertIsNotNone(self.shell)
        self.assertIsNotNone(self.workspace)
        self.assertIsNotNone(self.data)
        if show_window:
            self.window = self.shell._ensure_window_raw()
            self.window.resize(1280, 800)
            self.window.show()
            process_events(self.app)
        return runtime

    def host(self):
        return self.window.slot_host("top_toolbar.left")

    def open_button(self):
        cell = self.host().anchor_cell("anchor:tb.open_data")
        self.assertIsNotNone(cell)
        buttons = cell.findChildren(OpenDataButton)
        self.assertTrue(buttons)
        return buttons[0]


    def action_button(self, item_id, cls):
        widgets = self.host().widgets_for_item(item_id)
        self.assertTrue(widgets, item_id)
        matches = [widget for widget in widgets if isinstance(widget, cls)]
        self.assertTrue(matches, item_id)
        return matches[0]

    def write_fixture(self, name="synthetic_4d.npz", shape=(4, 3, 5, 4)):
        return write_synthetic_4d(self.tmp_root / name, shape=shape)

    def wait_for_open(self, button, timeout: float = 10.0) -> None:
        """等待异步「打开数据」完成（读盘在工作线程，登记/建页在界面线程）。"""
        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            process_events(self.app)
            if not button.is_loading:
                break
            time.sleep(0.005)
        process_events(self.app)
        self.assertFalse(button.is_loading, "打开数据在超时前未完成")

    def open_fixture_via_button(self, name="synthetic_4d.npz", shape=(4, 3, 5, 4)):
        fixture = self.write_fixture(name, shape=shape)
        button = self.open_button()
        button.file_picker = lambda _parent: str(fixture["path"])
        button.click()
        self.wait_for_open(button)
        self.assertIsNotNone(button.last_outcome)
        self.assertTrue(button.last_outcome.receipt.ok, button.last_outcome.receipt)
        return fixture, button.last_outcome

    # ------------------------------------------------------------------ 清单与槽位
    def test_manifest_declares_data_ui_slots(self):
        payload = json.loads(
            (REPO_ROOT / "bandscope" / "builtin" / "data" / "plugin.json").read_text(
                encoding="utf-8"
            )
        )
        slots = payload["contributes"]["ui_slots"]
        # G2-009：数据源切换器只由 builtin.workspace 贡献，数据插件不再声明顶栏切换器。
        self.assertEqual(set(slots), {"anchor:tb.open_data"})
        self.assertNotIn("anchor:tb.source_switcher", slots)
        self.assertEqual(
            payload["contributes"]["settings_pages"], ["builtin.data:settings"]
        )
        declared_services = {
            item["service_id"] for item in payload["provides_services"]
        }
        self.assertEqual(declared_services, {CORE_DATA, "core.compute"})

    def test_top_toolbar_renders_open_data_switcher_and_source_actions(self):
        self.boot()
        host = self.host()
        ordered = [entry[0] for entry in host.ordered_items()]
        self.assertIn("anchor:tb.open_data", ordered)

        open_button = self.open_button()
        self.assertTrue(open_button.isEnabled())
        # anchor 未被其他插件重复贡献
        self.assertEqual(len(host.widgets_for_item("anchor:tb.open_data")), 1)
        # 数据插件只贡献「打开数据」；顶栏只读数据源切换器已移除（G2-009）。
        self.assertEqual(
            [item.item_id for item in ui_bridge.build_slot_contributions()],
            ["anchor:tb.open_data"],
        )
        self.assertFalse(hasattr(ui_bridge, "create_source_switcher"))
        self.assertFalse(
            [
                combo
                for combo in host.findChildren(QComboBox)
                if combo.objectName() == "data_source_switcher"
            ]
        )
        # 控制器可经贡献方上下文解析
        instance = self.runtime.active_instance("builtin.data")
        controller = ui_bridge.controller_for(instance.context)
        self.assertIsNotNone(controller)
        self.assertIs(controller, open_button._controller)

    # ------------------------------------------------------------------ 打开数据
    def test_open_data_button_success_failure_and_cancel(self):
        self.boot()
        button = self.open_button()
        fixture = self.write_fixture()
        button.file_picker = lambda _parent: str(fixture["path"])
        button.click()
        self.wait_for_open(button)
        outcome = button.last_outcome
        self.assertIsNotNone(outcome)
        self.assertFalse(outcome.cancelled)
        self.assertTrue(outcome.receipt.ok, outcome.receipt)
        self.assertEqual(len(list(self.workspace.list_sources())), 1)
        self.assertEqual(len(self.data.list_sources()), 1)
        controller = button._controller
        self.assertEqual(controller.notices[-1][0], "info")
        self.assertIn("已加载数据源", controller.notices[-1][1])

        # 控制器状态随数据源刷新
        self.assertTrue(button.isEnabled())
        self.assertEqual(controller.active_source_id(), outcome.receipt.source_id)
        self.assertEqual(len(controller.list_source_items()), 1)

        # 不支持的扩展名
        unsupported = self.tmp_root / "notes.txt"
        unsupported.write_text("not data", encoding="utf-8")
        button.file_picker = lambda _parent: str(unsupported)
        button.click()
        self.wait_for_open(button)
        bad = button.last_outcome
        self.assertFalse(bad.cancelled)
        self.assertFalse(bad.receipt.ok)
        self.assertEqual(bad.receipt.code, "input_unavailable")
        self.assertIn("不支持", bad.receipt.message)
        self.assertEqual(controller.notices[-1][0], "error")
        self.assertIn("无法加载数据源", controller.notices[-1][1])
        self.assertEqual(len(list(self.workspace.list_sources())), 1)

        # 损坏的 NPZ
        corrupt = self.tmp_root / "corrupt.npz"
        corrupt.write_bytes(b"this is not a valid npz payload")
        button.file_picker = lambda _parent: str(corrupt)
        button.click()
        self.wait_for_open(button)
        broken = button.last_outcome
        self.assertFalse(broken.receipt.ok)
        self.assertIn(broken.receipt.code, ("input_unavailable", "invalid_params"))
        self.assertEqual(controller.notices[-1][0], "error")
        self.assertEqual(len(list(self.workspace.list_sources())), 1)

        # 取消选择
        before = len(list(self.workspace.list_sources()))
        button.file_picker = lambda _parent: ""
        button.click()
        self.wait_for_open(button)
        cancelled = button.last_outcome
        self.assertTrue(cancelled.cancelled)
        self.assertIsNone(cancelled.receipt)
        self.assertEqual(controller.notices[-1][0], "info")
        self.assertIn("取消", controller.notices[-1][1])
        self.assertEqual(len(list(self.workspace.list_sources())), before)

    def test_load_uses_shell_command_and_checks_source_receipt(self):
        self.boot()
        controller = self.open_button()._controller
        fixture = self.write_fixture(name="command.npz")
        receipt = controller.load_source_via_command(str(fixture["path"]), display_name="命令加载")
        self.assertTrue(receipt.ok, receipt)
        self.assertIsNotNone(receipt.source_id)
        names = [str(record.display_name) for record in self.workspace.list_sources()]
        self.assertIn("命令加载", names)

        # 命令层错误（路径为空）必须被检查为失败回执而不是只看 CommandReceipt.ok
        failure = controller.load_source_via_command("")
        self.assertFalse(failure.ok)
        self.assertEqual(failure.code, "invalid_params")

        # 外壳退出该命令或服务缺失时给出清晰失败
        controller._shell_provider = None
        missing = controller.load_source_via_command(str(fixture["path"]))
        self.assertFalse(missing.ok)
        self.assertEqual(missing.code, "shell_unavailable")
        self.assertIn("外壳服务不可用", missing.message)

    # ------------------------------------------------------------------ 数据源切换
    def test_source_switcher_switches_active_source_and_reports_failure(self):
        self.boot()
        self.open_fixture_via_button("first.npz")
        self.open_fixture_via_button("second.npz")
        controller = self.open_button()._controller
        self.assertEqual(len(controller.list_source_items()), 2)
        # 按工作区登记顺序取两条来源 ID
        records = list(self.workspace.list_sources())
        first_source_id = str(records[0].source_id)
        second_source_id = str(records[1].source_id)
        self.assertEqual(str(self.workspace.active_source_id()), second_source_id)
        self.assertEqual(controller.active_source_id(), second_source_id)

        switched = controller.switch_source(first_source_id)
        self.assertTrue(switched.ok, switched)
        process_events(self.app)
        self.assertEqual(str(self.workspace.active_source_id()), first_source_id)
        self.assertEqual(controller.active_source_id(), first_source_id)

        rejected = controller.switch_source("missing-source")
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.code, "source_not_found")
        self.assertEqual(controller.notices[-1][0], "error")
        self.assertIn("无法切换数据源", controller.notices[-1][1])

    # ------------------------------------------------------------------ 轴分配
    def test_axis_assignment_dialog_has_calibration_buttons(self):
        self.boot()
        self.open_fixture_via_button()
        controller = self.open_button()._controller
        source_id = str(self.workspace.active_source_id())
        sources_before = list(self.workspace.list_sources())
        pages_before = [page.page_id for page in self.workspace.list_pages()]
        coords_before = [axis.values.copy() for axis in self.data.list_axes(source_id)]
        dialog = controller.build_axis_dialog()
        self.assertIsNotNone(dialog)
        try:
            buttons = list(dialog.findChildren(QPushButton))
            names = [button.accessibleName() for button in buttons]
            # 旧定标按钮已迁移至二维切片悬浮工具栏，轴分配窗口仅保留图标按钮。
            self.assertFalse(hasattr(dialog, "calibration_button"))
            self.assertFalse(hasattr(dialog, "energy_calibration_button"))
            self.assertFalse(hasattr(dialog, "calibration_requested"))
            self.assertFalse(hasattr(dialog, "energy_calibration_requested"))
            self.assertIn("恢复自动分配", names)
            self.assertIn("绘制比例设置", names)
            self.assertLess(names.index("恢复自动分配"), names.index("绘制比例设置"))
            for button in buttons:
                self.assertEqual(button.text(), "")
                self.assertFalse(button.icon().isNull())
            dialog.reject()
            self.assertFalse(dialog.result() == QDialog.Accepted)
            self.assertEqual(list(self.workspace.list_sources()), sources_before)
            self.assertEqual([page.page_id for page in self.workspace.list_pages()], pages_before)
            for original, current in zip(coords_before, self.data.list_axes(source_id)):
                np.testing.assert_array_equal(current.values, original)
            self.assertTrue(dialog.drawing_ratio_button.isEnabled())
        finally:
            dialog.deleteLater()
            process_events(self.app)

    def test_axis_assignment_full_chain_reassign_restore_and_invalid(self):
        self.boot()
        self.open_fixture_via_button()
        controller = self.open_button()._controller
        source_id = str(self.workspace.active_source_id())
        original = self.data.get_assignment(source_id)
        original_raw = np.array(
            self.data.capture_view_data(scope="source_raw").array, copy=True
        )

        captured = {}

        def runner(dialog):
            captured["dialog"] = dialog
            captured["names"] = [button.accessibleName() for button in dialog.findChildren(QPushButton)]
            dialog.scan_kind.setCurrentIndex(dialog.scan_kind.findData("temperature"))
            dialog.scan_unit.setText("K")
            self.assertTrue(dialog.assignment_changed())
            dialog.accept()
            return int(QDialog.Accepted)

        controller.dialog_runner = runner
        cmd_receipt = self.shell.execute_command("builtin.data.open_axis_dialog")
        self.assertTrue(cmd_receipt.ok, cmd_receipt)
        process_events(self.app)
        self.assertIn("dialog", captured)
        self.assertIn("恢复自动分配", captured["names"])
        self.assertIn("绘制比例设置", captured["names"])
        updated = self.data.get_assignment(source_id)
        self.assertEqual(updated.scan_kind, "temperature")
        self.assertEqual(updated.scan_name, "温度")
        self.assertEqual(updated.scan_unit, "K")
        self.assertEqual(len(self.data.list_sources()), 1)
        self.assertIn("轴分配", controller.notices[-1][1])
        np.testing.assert_array_equal(
            self.data.capture_view_data(scope="source_raw").array, original_raw
        )

        # 恢复自动分配：走 reset_axes 事务，回到自动布局与原始坐标
        def restore_runner(dialog):
            dialog.restore_automatic()
            self.assertTrue(dialog.restore_original_requested())
            self.assertEqual(dialog.assignment().axis_roles, self.data.auto_assignment(source_id).axis_roles)
            dialog.accept()
            return int(QDialog.Accepted)

        controller.dialog_runner = restore_runner
        self.shell.execute_command("builtin.data.open_axis_dialog")
        process_events(self.app)
        restored = self.data.get_assignment(source_id)
        automatic = self.data.auto_assignment(source_id)
        self.assertEqual(restored.axis_roles, automatic.axis_roles)
        self.assertEqual(restored.coord_keys, automatic.coord_keys)
        self.assertEqual(restored.scan_kind, original.scan_kind)

        # 非法分配被拒绝且不修改原源
        dialog = controller.build_axis_dialog(source_id)
        self.assertIsNotNone(dialog)
        try:
            x_index = dialog._rows["X"]["dimension"].currentIndex()
            dialog._rows["Y"]["dimension"].setCurrentIndex(x_index)
            before = self.data.get_assignment(source_id)
            receipt = controller.apply_axis_dialog(dialog, source_id=source_id)
            self.assertFalse(receipt.ok)
            self.assertEqual(receipt.code, "invalid_params")
            self.assertEqual(controller.notices[-1][0], "error")
            self.assertIn("无法应用轴分配", controller.notices[-1][1])
            self.assertEqual(self.data.get_assignment(source_id).axis_roles, before.axis_roles)
        finally:
            dialog.deleteLater()
            process_events(self.app)

        # 仅修改扫描轴滑块停靠设置：不触发轴重设，并记录供下次打开回显
        dialog = controller.build_axis_dialog(source_id)
        self.assertIsNotNone(dialog)
        try:
            dialog.pan_combo.setCurrentIndex(dialog.pan_combo.findData("frames"))
            receipt = controller.apply_axis_dialog(dialog, source_id=source_id)
            self.assertTrue(receipt.ok)
            self.assertIn("滑块", receipt.message)
            self.assertEqual(self.data.get_assignment(source_id).axis_roles, restored.axis_roles)
        finally:
            dialog.deleteLater()
            process_events(self.app)
        reopened = controller.build_axis_dialog(source_id)
        try:
            self.assertEqual(reopened.fourth_axis_drag().continuous_pan, "frames")
        finally:
            reopened.deleteLater()
            process_events(self.app)

    def test_axis_assignment_opens_new_source_when_analysis_pages_exist(self):
        self.boot()
        self.open_fixture_via_button()
        controller = self.open_button()._controller
        source_id = str(self.workspace.active_source_id())
        root = self.workspace.create_page("builtin:home", source_id=source_id, title="主页")
        self.assertTrue(root.ok, root.message)
        child = self.workspace.create_page(
            "builtin:home",
            source_id=source_id,
            parent_page_id=root.page_id,
            title="派生分析",
        )
        self.assertTrue(child.ok, child.message)
        dialog = controller.build_axis_dialog(source_id)
        self.assertIsNotNone(dialog)
        try:
            self.assertTrue(dialog.is_new_source_target())
            self.assertEqual(
                dialog.button_box.button(dialog.button_box.Ok).accessibleName(), "作为新数据源打开"
            )
            self.assertEqual(dialog.button_box.button(dialog.button_box.Ok).text(), "")
            dialog.scan_kind.setCurrentIndex(dialog.scan_kind.findData("temperature"))
            receipt = controller.apply_axis_dialog(dialog, source_id=source_id)
            self.assertTrue(receipt.ok, receipt)
            self.assertIsNotNone(receipt.source_id)
            self.assertNotEqual(receipt.source_id, source_id)
            self.assertEqual(len(self.data.list_sources()), 2)
            self.assertEqual(self.data.get_assignment(source_id).scan_kind, "time")
            self.assertEqual(
                self.data.get_assignment(receipt.source_id).scan_kind, "temperature"
            )
        finally:
            dialog.deleteLater()
            process_events(self.app)

    # ------------------------------------------------------------------ 绘制比例
    def test_axis_command_keeps_ratio_above_main_window_without_blocking_it(self):
        self.boot()
        self.open_fixture_via_button()
        controller = self.open_button()._controller
        observed = {}

        def open_ratio():
            axis = self.app.activeModalWidget()
            try:
                axis.drawing_ratio_button.click()
                dialog = controller.build_drawing_ratio_dialog()
                observed["axis_owner"] = axis.parentWidget()
                observed["owner"] = dialog.parentWidget()
                observed["transient_parent"] = dialog.windowHandle().transientParent()
                observed["global_top"] = bool(dialog.windowFlags() & Qt.WindowStaysOnTopHint)
                observed["nonmodal"] = dialog.isVisible() and self.app.activeModalWidget() is None
                dialog.reject()
                observed["returned"] = self.app.activeModalWidget() is axis
            except Exception as exc:
                observed["error"] = str(exc)
            finally:
                if axis is not None:
                    axis.reject()

        QTimer.singleShot(0, open_ratio)
        result = self.shell.execute_command("builtin.data.open_axis_dialog")
        self.assertTrue(result.ok, result)
        self.assertEqual(observed, {
            "axis_owner": self.window, "owner": self.window,
            "transient_parent": self.window.windowHandle(),
            "global_top": False, "nonmodal": True, "returned": True,
        })

    def test_drawing_ratio_dialog_full_chain_and_axis_reset_helpers(self):
        self.boot()
        self.open_fixture_via_button()
        controller = self.open_button()._controller
        source_id = str(self.workspace.active_source_id())
        adapter = controller.drawing_ratio_source(source_id)
        self.assertEqual(adapter.default_ratio, self.data.default_drawing_ratio(source_id))
        self.assertEqual(sorted(adapter.coords.keys()), ["E", "T", "X", "Y"])
        self.assertEqual(adapter.coord_sources, {"X": "file", "Y": "file", "E": "file"})

        captured = {}

        def runner(dialog):
            captured["dialog"] = dialog
            self.assertEqual(dialog._default, self.data.default_drawing_ratio(source_id))
            self.assertEqual(dialog.ratio(), DrawingRatio())
            x, y, _ = dialog._default.lengths
            dialog.slice_views["XY"].stretchRequested.emit(2 * x, y)
            self.app.processEvents()
            self.assertAlmostEqual(dialog.ratio().x, 2.0)
            dialog.accept()
            return int(QDialog.Accepted)

        controller.dialog_runner = runner
        controller.open_drawing_ratio_dialog(None, source_id=source_id)
        process_events(self.app)
        self.assertIn("dialog", captured)
        self.assertAlmostEqual(self.data.drawing_ratio(source_id).x, 2.0)
        self.assertAlmostEqual(self.data.drawing_ratio(source_id).y, 1.0)
        self.assertAlmostEqual(self.data.drawing_ratio(source_id).e, 1.0)
        self.assertIn("绘制比例", controller.notices[-1][1])

        # 单轴事务与非法值拒绝
        axis_receipt = controller.apply_drawing_ratio_axis(source_id, "Y", 1.5)
        self.assertTrue(axis_receipt.ok, axis_receipt)
        self.assertAlmostEqual(self.data.drawing_ratio(source_id).y, 1.5)
        self.assertAlmostEqual(self.data.drawing_ratio(source_id).x, 2.0)
        rejected = controller.apply_drawing_ratio_axis(source_id, "Y", 0.0)
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.code, "invalid_params")
        self.assertEqual(controller.notices[-1][0], "error")
        self.assertAlmostEqual(self.data.drawing_ratio(source_id).y, 1.5)

        # 对话框回显当前比例；“恢复默认”后确定 → reset_drawing_ratio
        def reset_runner(dialog):
            self.assertAlmostEqual(dialog.ratio().x, 2.0)
            self.assertAlmostEqual(dialog.ratio().y, 1.5)
            dialog.reset_button.click()
            self.app.processEvents()
            self.assertTrue(dialog.ratio().is_default())
            dialog.accept()
            return int(QDialog.Accepted)

        controller.dialog_runner = reset_runner
        controller.open_drawing_ratio_dialog(None, source_id=source_id)
        process_events(self.app)
        self.assertTrue(self.data.drawing_ratio(source_id).is_default())

        # 直接调用 set_drawing_ratio 与 reset_drawing_ratio
        applied = controller.apply_drawing_ratio(source_id, DrawingRatio(x=1.25, y=1.5, e=0.75))
        self.assertTrue(applied.ok)
        self.assertEqual(self.data.drawing_ratio(source_id), DrawingRatio(x=1.25, y=1.5, e=0.75))
        cleared = controller.apply_drawing_ratio(source_id, DrawingRatio())
        self.assertTrue(cleared.ok)
        self.assertTrue(self.data.drawing_ratio(source_id).is_default())

    def test_drawing_ratio_dialog_previews_sliders_and_diagonal(self):
        self.boot()
        self.open_fixture_via_button()
        controller = self.open_button()._controller
        source_id = str(self.workspace.active_source_id())
        dialog = controller.build_drawing_ratio_dialog(source_id)
        self.assertIsNotNone(dialog)
        dialog.show()
        try:
            self.assertEqual(dialog._default.branch, ratio_model.BRANCH_PAIR_AVERAGE)
            self.assertAlmostEqual(
                dialog._lengths[2], 0.5 * (dialog._lengths[0] + dialog._lengths[1])
            )
            for view in dialog.slice_views.values():
                self.assertTrue(view.default_ratio)
            x, y, _ = dialog._default.lengths
            dialog.slice_views["XY"].stretchRequested.emit(2 * x, y)
            self.app.processEvents()
            expected = ratio_model.world_lengths(dialog.ratio(), dialog._default.lengths)
            self.assertEqual(dialog._lengths, expected)
            self.assertEqual(dialog.preview._lengths, expected)
            for key, axis in (("XY", 2), ("XZ", 1), ("YZ", 0)):
                view = dialog.slice_views[key]
                wanted = ratio_model.slice_aspect(axis, dialog.core.coords, expected)
                rect = view.plot_rect()
                xspan, yspan = (ratio_model.axis_span(dialog.core.coords[ax])
                                for ax in (view.horizontal, view.vertical))
                self.assertAlmostEqual(rect.height() / rect.width() * xspan / yspan, wanted)
                self.assertFalse(view.default_ratio)

            # 预览滑条只改预览，不改比例
            committed = []
            dialog.ratioCommitted.connect(committed.append)
            QTest.mouseClick(dialog.slice_views["XY"], Qt.LeftButton)
            dialog.slice_slider.set_indices(1, 1)
            self.app.processEvents()
            self.assertEqual(dialog.slice_slider.selected_indices(), (1, 1))
            self.assertEqual(committed, [])
            self.assertAlmostEqual(dialog.ratio().x, 2.0)

            # 扫描轴滑条只改预览帧
            self.assertIsNotNone(dialog.scan_slider)
            dialog.scan_slider.set_indices(2, 2)
            self.app.processEvents()
            self.assertEqual(dialog.scan_slider.selected_indices(), (2, 2))
            np.testing.assert_array_equal(dialog._volume, dialog.core.raw_data[..., 2])
            self.assertAlmostEqual(dialog.ratio().x, 2.0)

            # 恢复默认比例时可再次提示橙色对角虚线，且确认只发一次
            dialog.reset_button.click()
            self.app.processEvents()
            self.assertTrue(dialog.ratio().is_default())
            for view in dialog.slice_views.values():
                self.assertTrue(view.default_ratio)
            dialog.accept_button.click()
            self.assertEqual(len(committed), 1)
            self.assertTrue(committed[0].is_default())
        finally:
            dialog.close()
            dialog.deleteLater()
            process_events(self.app)


    # ------------------------------------------------------------------ 迁自 1.x：轴分配对话框断言
    def test_axis_assignment_dialog_fields_custom_scan_and_static_toggle(self):
        self.boot()
        self.open_fixture_via_button()
        controller = self.open_button()._controller
        source_id = str(self.workspace.active_source_id())
        dialog = controller.build_axis_dialog(source_id)
        self.assertIsNotNone(dialog)
        try:
            # 原始维度、坐标候选与预览可见
            self.assertIn("4 × 3 × 5 × 4", dialog.shape_label.text())
            coordinates = dialog._rows["T"]["coordinate"]
            items = [coordinates.itemText(index) for index in range(coordinates.count())]
            self.assertIn("time", items)
            self.assertIn("索引", items)
            self.assertEqual(dialog._rows["T"]["preview"].text(), "0 … 60")
            # 停靠设置只在对话框内，不标记轴分配脏，但记录变更
            self.assertFalse(dialog.assignment_changed())
            self.assertFalse(dialog.fourth_axis_drag_changed())
            self.assertEqual(dialog.docking_combo.currentData(), AUTO_DOCKING)
            self.assertEqual(dialog.pan_combo.currentData(), PAN_PHYSICAL)
            dialog.pan_combo.setCurrentIndex(dialog.pan_combo.findData(PAN_FRAMES))
            dialog.docking_combo.setCurrentIndex(
                dialog.docking_combo.findData(CONTINUOUS_DOCKING)
            )
            self.assertTrue(dialog.fourth_axis_drag_changed())
            self.assertFalse(dialog.assignment_changed())
            self.assertEqual(dialog.fourth_axis_drag().continuous_pan, PAN_FRAMES)
            self.assertEqual(dialog.fourth_axis_drag().docking, CONTINUOUS_DOCKING)
            # 恢复自动分配保留滑块停靠设置，并标记恢复原始坐标请求
            dialog.restore_automatic()
            self.assertTrue(dialog.restore_original_requested())
            self.assertEqual(dialog.pan_combo.currentData(), PAN_FRAMES)
            self.assertEqual(dialog.docking_combo.currentData(), CONTINUOUS_DOCKING)
            self.assertEqual(
                dialog.assignment().axis_roles, self.data.auto_assignment(source_id).axis_roles
            )
            # 自定义扫描类型保留可编辑名称/单位与帧顺序
            dialog.scan_kind.setCurrentIndex(dialog.scan_kind.findData("custom"))
            dialog.scan_name.setText("磁场")
            dialog.scan_unit.setText("mT")
            updated = dialog.assignment()
            self.assertEqual(updated.scan_kind, "custom")
            self.assertEqual(updated.scan_name, "磁场")
            self.assertEqual(updated.scan_unit, "mT")
            self.assertEqual(updated.coord_keys["T"], "time")
            # 静态数据（无扫描维度）禁用扫描轴类型与滑块停靠设置
            scan_dimension = dialog._rows["T"]["dimension"]
            static_index = scan_dimension.findData(-1)
            self.assertGreaterEqual(static_index, 0)
            scan_dimension.setCurrentIndex(static_index)
            self.assertFalse(dialog.docking_combo.isEnabled())
            self.assertFalse(dialog.pan_combo.isEnabled())
            self.assertFalse(dialog.scan_kind.isEnabled())
        finally:
            dialog.deleteLater()
            process_events(self.app)

    def test_axis_assignment_dialog_slider_only_keeps_apply_button_text(self):
        self.boot()
        self.open_fixture_via_button()
        controller = self.open_button()._controller
        source_id = str(self.workspace.active_source_id())
        root = self.workspace.create_page("builtin:home", source_id=source_id, title="主页")
        self.assertTrue(root.ok, root.message)
        child = self.workspace.create_page(
            "builtin:home",
            source_id=source_id,
            parent_page_id=root.page_id,
            title="派生分析",
        )
        self.assertTrue(child.ok, child.message)
        dialog = controller.build_axis_dialog(source_id)
        self.assertIsNotNone(dialog)
        try:
            self.assertTrue(dialog.is_new_source_target())
            ok = dialog.button_box.button(QDialogButtonBox.Ok)
            self.assertEqual(ok.text(), "")
            self.assertEqual(ok.accessibleName(), "作为新数据源打开")
            dialog.pan_combo.setCurrentIndex(dialog.pan_combo.findData(PAN_FRAMES))
            self.assertEqual(ok.accessibleName(), "应用轴分配")
            dialog.scan_kind.setCurrentIndex(dialog.scan_kind.findData("temperature"))
            self.assertEqual(ok.accessibleName(), "作为新数据源打开")
        finally:
            dialog.deleteLater()
            process_events(self.app)

    # ------------------------------------------------------------------ 迁自 1.x：绘制比例对话框断言
    def test_drawing_ratio_dialog_snap_stretch_and_all_axes(self):
        self.boot()
        self.open_fixture_via_button()
        controller = self.open_button()._controller
        source_id = str(self.workspace.active_source_id())
        dialog = controller.build_drawing_ratio_dialog(source_id)
        self.assertIsNotNone(dialog)
        dialog.show()
        try:
            # 接近默认值的输入吸附回默认
            x, y, e = dialog._default.lengths
            dialog.slice_views["XY"].stretchRequested.emit(x * 1.005, y)
            self.app.processEvents()
            self.assertTrue(dialog.ratio().is_default())
            # 拖拽拉伸请求只缩放被拖拽轴
            dialog.slice_views["XY"].stretchRequested.emit(x * 2.0, y)
            self.assertAlmostEqual(dialog.ratio().x, 2.0)
            self.assertAlmostEqual(dialog.ratio().y, 1.0)
            self.assertAlmostEqual(dialog.ratio().e, 1.0)
            # 任意轴改动都同步到四视图
            for axis, key, width, height in (
                ("X", "XY", 1.5 * x, y),
                ("Y", "XY", 1.5 * x, 1.5 * y),
                ("E", "XZ", 1.5 * x, 1.5 * e),
            ):
                with self.subTest(axis=axis):
                    view = dialog.slice_views[key]
                    QTest.mouseClick(view, Qt.LeftButton)
                    view.stretchRequested.emit(width, height)
                    self.app.processEvents()
                    self.assertAlmostEqual(getattr(dialog.ratio(), axis.lower()), 1.5)
                    expected = ratio_model.world_lengths(
                        dialog.ratio(), dialog._default.lengths
                    )
                    self.assertEqual(dialog.preview._lengths, expected)
                    rect = dialog.slice_views["XY"].plot_rect()
                    self.assertAlmostEqual(rect.height() / rect.width(), expected[1] / expected[0])
        finally:
            dialog.close()
            dialog.deleteLater()
            process_events(self.app)

    # ------------------------------------------------------------------ 迁自 1.x：设置窗口计算后端页
    def test_compute_backend_settings_page_contribution_and_switch(self):
        self.boot()
        specs = {
            spec.page_id: spec for spec in self.shell.settings_page_specs()
        }
        spec = specs.get("builtin.data:settings")
        self.assertIsNotNone(spec, sorted(specs))
        self.assertEqual(spec.title, "数据与计算")
        self.assertEqual(spec.category, "anchor:settings.general")
        self.assertIsNone(getattr(spec.factory, "__self__", None))
        self.assertIsNone(getattr(spec.factory, "__closure__", None))
        dialog = self.shell._open_settings_dialog("builtin.data:settings")
        self.app.processEvents()
        try:
            self.assertEqual(dialog.current_page_id, "builtin.data:settings")
            page = dialog.page_widget("builtin.data:settings")
            self.assertEqual(page.objectName(), SETTINGS_PAGE_OBJECT_NAME)
            modes = [page.backend.itemText(index) for index in range(page.backend.count())]
            self.assertEqual(modes, ["Auto", "CPU", "NVIDIA GPU"])
            plugin = self.runtime.active_instance("builtin.data").plugin
            compute = plugin.compute_service
            store = self.runtime.active_instance("builtin.data").context.settings_store()
            gpu_index = page.backend.findText("NVIDIA GPU")
            if not compute.is_cuda_available():
                self.assertFalse(page.backend.model().item(gpu_index).isEnabled())
                self.assertEqual(
                    page.backend.itemData(gpu_index, Qt.ToolTipRole),
                    GPU_UNAVAILABLE_TEXT,
                )
                self.assertIsNotNone(page.gpu_label)
                self.assertEqual(page.gpu_label.text(), GPU_UNAVAILABLE_TEXT)
            # 切换后端直接作用于 core.compute 并持久化到插件设置
            page.backend.setCurrentText("CPU")
            self.app.processEvents()
            self.assertEqual(page.backend_mode(), "CPU")
            self.assertEqual(compute.backend_mode(), "CPU")
            self.assertEqual(store.get("backend_mode"), "CPU")
            if not compute.is_cuda_available():
                # 无 CUDA 时强制选择 NVIDIA GPU 回落到实际可用模式
                page._on_backend_changed("NVIDIA GPU")
                self.assertIn(page.backend_mode(), ("Auto", "CPU"))
                self.assertIn(store.get("backend_mode"), ("Auto", "CPU"))
            page.backend.setCurrentText("Auto")
            self.app.processEvents()
            self.assertEqual(compute.backend_mode(), "Auto")
            self.assertEqual(store.get("backend_mode"), "Auto")
        finally:
            dialog.close()
            self.app.processEvents()

    # ------------------------------------------------------------------ 资源释放
    def test_deactivate_data_plugin_releases_ui_controller(self):
        self.boot()
        self.open_fixture_via_button()
        open_button = self.open_button()
        controller = open_button._controller
        instance = self.runtime.active_instance("builtin.data")
        token = instance.instance_token
        self.assertIs(ui_bridge.controller_for(instance.context), controller)
        self.assertFalse(controller.closed)
        self.assertIn(
            "builtin.data:settings",
            {spec.page_id for spec in self.shell.settings_page_specs()},
        )
        self.assertTrue(self.runtime.deactivate_plugin("builtin.data"))
        process_events(self.app, rounds=5)
        self.assertTrue(controller.closed)
        self.assertIsNone(ui_bridge.controller_for(instance.context))
        self.assertIsNone(controller.data_service)
        self.assertNotIn(token, ui_bridge._CONTROLLERS)
        # 该插件对顶栏的贡献已由外壳刷新移除
        host = self.host()
        self.assertEqual(host.widgets_for_item("anchor:tb.open_data"), [])
        self.assertNotIn(
            "builtin.data:settings",
            {spec.page_id for spec in self.shell.settings_page_specs()},
        )
        self.assertFalse(self.data.health_check())


if __name__ == "__main__":  # pragma: no cover - 手动运行入口
    unittest.main()
