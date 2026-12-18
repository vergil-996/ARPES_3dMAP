# -*- coding: utf-8 -*-
"""builtin.shell 第 3 阶段：全局快捷键、命令接线与焦点隔离（离屏 + 合成）。"""
from __future__ import annotations

import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PyQt5.QtCore import QEvent, QPoint, Qt
from PyQt5.QtGui import QKeyEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import (
    QApplication,
    QComboBox,
    QLineEdit,
    QPushButton,
    QSlider,
    QTreeWidget,
    QWidget,
)

from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_UI_SLOTS,
    WorkspaceReceipt,
)
from bandscope.contracts.ui import SlotContribution
from bandscope.ui.numeric_wheel import _FILTER_ATTRIBUTE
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
            from PyQt5.QtCore import QCoreApplication, QEvent as QtEvent

            QCoreApplication.sendPostedEvents(None, QtEvent.DeferredDelete)
            app.processEvents()


class _FakeWorkspace:
    def __init__(self):
        self.closed = []
        self.activated = []
        self.view = SimpleNamespace(
            view_id="view-1",
            page_id="p1",
            source_id="s1",
            view_state=SimpleNamespace(value="bound"),
            is_focused=True,
        )
        self.pages = []

    def active_view(self):
        return self.view

    def list_views(self):
        return (self.view,) if self.view is not None else ()

    def list_pages(self, source_id=None):
        return tuple(self.pages)

    def get_page(self, page_id):
        for page in self.pages:
            if getattr(page, "page_id", "") == str(page_id):
                return page
        return None

    def active_page(self):
        return self.pages[0] if self.pages else None

    def list_sources(self):
        return ()

    def close_view(self, view_id):
        self.closed.append(str(view_id))
        return WorkspaceReceipt(True, "ok", "closed", view_id=str(view_id))

    def activate_page(self, page_id):
        self.activated.append(str(page_id))
        return WorkspaceReceipt(True, "ok", "activated", page_id=str(page_id))


class _ServicePlugin(BandScopePlugin):
    def __init__(self, services):
        self.services = dict(services)
        self.ctx = None

    def activate(self, ctx):
        self.ctx = ctx
        for service_id, service in self.services.items():
            ctx.register_service(service_id, service, version="2.0")

    def deactivate(self):
        pass


class _ProbeShortcutPlugin(BandScopePlugin):
    def __init__(self, *, button_clicks=None, copy_calls=None, register_publication=False):
        self.button_clicks = button_clicks if button_clicks is not None else []
        self.copy_calls = copy_calls if copy_calls is not None else []
        self.register_publication = register_publication
        self.ctx = None

    def activate(self, ctx):
        self.ctx = ctx

        def open_button_factory(parent, _ctx):
            button = QPushButton("打开数据", parent)
            button.setObjectName("data_open_button")
            button.clicked.connect(lambda _checked=False: self.button_clicks.append(1))
            return button

        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="probe:open_data",
                slot_id="top_toolbar.left",
                widget_factory=open_button_factory,
            ),
        )
        shell = ctx.get_service(CORE_SHELL, required=False)
        if shell is None:
            return
        for command_id, handler in (
            ("builtin.spectral_analysis:copy_curve", lambda: self.copy_calls.append("copy")),
            ("builtin.spectral_analysis:paste_curve", lambda: self.copy_calls.append("paste")),
        ):
            try:
                disposable = shell.register_command(command_id, command_id, handler)
                ctx.track(disposable)
            except Exception:
                pass
        if self.register_publication:
            try:
                disposable = shell.register_command(
                    "builtin.export:open_publication_dialog",
                    "打开出版图导出",
                    lambda: self.copy_calls.append("publication"),
                )
                ctx.track(disposable)
            except Exception:
                pass

    def deactivate(self):
        pass


class _FakeSlider:
    def __init__(self, minimum=0, maximum=20, value=10):
        self._minimum = int(minimum)
        self._maximum = int(maximum)
        self._value = int(value)
        self._enabled = True
        self._bar = None

    def minimum(self):
        return self._minimum

    def maximum(self):
        return self._maximum

    def value(self):
        return self._value

    def setValue(self, value):
        self._value = int(value)

    def isEnabled(self):
        return self._enabled


class _ShortcutCase(_AppMixin, unittest.TestCase):
    def setUp(self):
        self.kernel = make_harness_kernel()
        self.shell_instance = self.kernel.activate(
            _shell_plugin(), plugin_id="builtin.shell", version="2.0.0"
        )
        self.shell = self.kernel.service(CORE_SHELL)

    def tearDown(self):
        try:
            self.kernel.shutdown()
        except Exception:
            pass
        app = QApplication.instance()
        if app is not None:
            app.processEvents()
        super().tearDown()

    def ensure_window(self):
        window = self.shell._ensure_window_raw()
        window.show()
        self.app.processEvents()
        return window

    def key_event(self, key, modifiers=Qt.NoModifier, *, autorep=False):
        return QKeyEvent(QEvent.KeyPress, key, modifiers, "", autorep)


class GlobalCommandShortcutTests(_ShortcutCase):
    def test_global_command_shortcuts_registered_on_window(self):
        window = self.ensure_window()
        expected = {
            "builtin.shell:open_data": "Ctrl+O",
            "builtin.shell:open_publication": "Ctrl+S",
            "builtin.shell:show_control_panel": "Ctrl+1",
            "builtin.shell:close_current_view": "Ctrl+W",
        }
        for command_id, key in expected.items():
            self.assertIn(command_id, self.shell._commands)
            self.assertIn(command_id, self.shell._shortcuts)
            shortcut = self.shell._shortcuts[command_id]
            self.assertIs(shortcut.parent(), window)
            self.assertEqual(shortcut.key().toString(), key)
            self.assertEqual(shortcut.context(), Qt.WindowShortcut)

        # 重复键位不会创建第二条 QShortcut（避免歧义）。
        shells = []
        disposable = self.shell.register_command(
            "probe:dup_shortcut", "重复键位", lambda: shells.append(1), shortcut="Ctrl+O"
        )
        self.assertNotIn("probe:dup_shortcut", self.shell._shortcuts)
        disposable.release()
        self.assertIn("builtin.shell:open_data", self.shell._shortcuts)

    def test_ctrl_o_triggers_open_data_button(self):
        clicks = []
        self.kernel.activate(
            _ProbeShortcutPlugin(button_clicks=clicks),
            plugin_id="probe.shortcuts",
            version="1.0.0",
        )
        self.ensure_window()
        self.assertTrue(self.shell._shortcuts["builtin.shell:open_data"].isEnabled())
        self.shell._shortcuts["builtin.shell:open_data"].activated.emit()
        self.app.processEvents()
        self.assertEqual(clicks, [1])
        receipt = self.shell.execute_command("builtin.shell:open_data")
        self.assertTrue(receipt.ok)
        self.assertEqual(clicks, [1, 1])

    def test_ctrl_s_opens_publication_command_or_button(self):
        calls = []
        self.kernel.activate(
            _ProbeShortcutPlugin(copy_calls=calls, register_publication=True),
            plugin_id="probe.shortcuts",
            version="1.0.0",
        )
        self.ensure_window()
        self.shell._shortcuts["builtin.shell:open_publication"].activated.emit()
        self.app.processEvents()
        self.assertEqual(calls, ["publication"])

    def test_ctrl_o_control_panel_and_close_view(self):
        window = self.ensure_window()
        focus_calls = []
        window.focus_control_panel = lambda: focus_calls.append(1) or True
        self.shell._shortcuts["builtin.shell:show_control_panel"].activated.emit()
        self.assertEqual(focus_calls, [1])

        workspace = _FakeWorkspace()
        self.kernel.activate(
            _ServicePlugin({CORE_WORKSPACE: workspace}),
            plugin_id="probe.workspace",
            version="1.0.0",
        )
        self.shell._shortcuts["builtin.shell:close_current_view"].activated.emit()
        self.app.processEvents()
        self.assertEqual(workspace.closed, ["view-1"])
        self.assertEqual(workspace.activated, [])

    def test_numeric_wheel_filter_installed(self):
        self.assertIsNotNone(QApplication.instance())
        self.ensure_window()
        filter_obj = getattr(QApplication.instance(), _FILTER_ATTRIBUTE, None)
        self.assertIsNotNone(filter_obj)


class PageAndFrameShortcutTests(_ShortcutCase):
    def setUp(self):
        super().setUp()
        self.workspace = _FakeWorkspace()
        self.kernel.activate(
            _ServicePlugin({CORE_WORKSPACE: self.workspace}),
            plugin_id="probe.workspace",
            version="1.0.0",
        )
        self.window = self.ensure_window()
        self.controller = self.window.shortcut_controller
        self.tree_probe = QWidget(self.window.left_container)
        self.tree_probe.visible_page_ids = lambda: ["p1", "p2", "p3"]

    def test_numeric_page_shortcut_follows_visible_rows(self):
        controller = self.controller
        with patch.object(controller, "_cursor_inside_widget", return_value=True):
            event = self.key_event(Qt.Key_2)
            self.assertTrue(controller._handle_number_page_shortcut(event))
            self.assertEqual(self.workspace.activated, ["p2"])
            self.assertTrue(
                controller._handle_number_page_shortcut(self.key_event(Qt.Key_3))
            )
            self.assertEqual(self.workspace.activated, ["p2", "p3"])
            self.assertFalse(
                controller._handle_number_page_shortcut(self.key_event(Qt.Key_4))
            )
            # 被搜索隐藏的页面不在可见顺序中，因此不编号。
            self.tree_probe.visible_page_ids = lambda: ["p1"]
            self.assertFalse(
                controller._handle_number_page_shortcut(self.key_event(Qt.Key_2))
            )
            self.assertEqual(self.workspace.activated, ["p2", "p3"])

    def test_numeric_page_shortcut_cursor_and_focus_isolation(self):
        controller = self.controller
        # 鼠标不在左侧页面树区域（右栏）时不生效。
        with patch.object(controller, "_cursor_inside_widget", return_value=False):
            self.assertFalse(
                controller._handle_number_page_shortcut(self.key_event(Qt.Key_1))
            )
        self.assertEqual(self.workspace.activated, [])

        # 文本输入框持焦时数字输入不被抢占。
        line_edit = QLineEdit()
        with patch.object(QApplication, "focusWidget", return_value=line_edit):
            self.assertTrue(controller._focus_accepts_number_input())
            with patch.object(controller, "_cursor_inside_widget", return_value=True):
                self.assertFalse(
                    controller._handle_number_page_shortcut(self.key_event(Qt.Key_1))
                )
        self.assertEqual(self.workspace.activated, [])

        combo = QComboBox()
        combo.setEditable(True)
        with patch.object(QApplication, "focusWidget", return_value=combo):
            self.assertTrue(controller._focus_accepts_number_input())
        combo.setEditable(False)
        with patch.object(QApplication, "focusWidget", return_value=combo):
            self.assertFalse(controller._focus_accepts_number_input())

        # 带修饰键或自动重复时数字不切页。
        with patch.object(controller, "_cursor_inside_widget", return_value=True):
            self.assertFalse(
                controller._handle_number_page_shortcut(
                    self.key_event(Qt.Key_1, Qt.ControlModifier)
                )
            )
            self.assertFalse(
                controller._handle_number_page_shortcut(
                    self.key_event(Qt.Key_1, autorep=True)
                )
            )
        self.assertEqual(self.workspace.activated, [])

    def test_frame_step_shortcut_and_focus_guard(self):
        controller = self.controller
        slider = _FakeSlider()
        self.shell.timeline_slider = lambda: slider

        with patch.object(QApplication, "focusWidget", return_value=None):
            self.assertTrue(
                controller._handle_frame_step_shortcut(self.key_event(Qt.Key_Right))
            )
            self.assertEqual(slider.value(), 11)
            self.assertTrue(
                controller._handle_frame_step_shortcut(
                    self.key_event(Qt.Key_Right, Qt.ShiftModifier)
                )
            )
            self.assertEqual(slider.value(), 20)  # clamped at maximum 20
            self.assertTrue(
                controller._handle_frame_step_shortcut(self.key_event(Qt.Key_Left))
            )
            self.assertEqual(slider.value(), 19)

            # 焦点守卫：文本框 / 页面树 / 其它滑条 / 下拉框阻止逐帧。
            line_edit = QLineEdit()
            tree = QTreeWidget()
            other_slider = QSlider()
            combo = QComboBox()
            for widget in (line_edit, tree, other_slider, combo):
                self.assertTrue(controller._focus_blocks_frame_step(widget))
            self.assertFalse(controller._focus_blocks_frame_step(None))
            self.assertFalse(controller._focus_blocks_frame_step(slider))
            bar = QWidget()
            slider._bar = bar
            child = QWidget(bar)
            self.assertFalse(controller._focus_blocks_frame_step(bar))
            self.assertFalse(controller._focus_blocks_frame_step(child))

            with patch.object(QApplication, "focusWidget", return_value=tree):
                before = slider.value()
                self.assertFalse(
                    controller._handle_frame_step_shortcut(self.key_event(Qt.Key_Right))
                )
                self.assertEqual(slider.value(), before)

            # 最大/最小处返回已处理但不越界；禁用或无范围时不处理。
            slider.setValue(20)
            self.assertTrue(
                controller._handle_frame_step_shortcut(self.key_event(Qt.Key_Right))
            )
            self.assertEqual(slider.value(), 20)
            slider._enabled = False
            self.assertFalse(
                controller._handle_frame_step_shortcut(self.key_event(Qt.Key_Right))
            )
            slider._enabled = True
            slider._minimum = 5
            slider._maximum = 5
            self.assertFalse(
                controller._handle_frame_step_shortcut(self.key_event(Qt.Key_Right))
            )

    def test_curve_clipboard_shortcut_focus_isolation(self):
        calls = []
        self.kernel.activate(
            _ProbeShortcutPlugin(copy_calls=calls),
            plugin_id="probe.shortcuts",
            version="1.0.0",
        )
        controller = self.controller
        line_edit = QLineEdit()
        with patch.object(QApplication, "focusWidget", return_value=line_edit):
            self.assertFalse(
                controller._handle_curve_clipboard_shortcut(
                    self.key_event(Qt.Key_C, Qt.ControlModifier)
                )
            )
        self.assertEqual(calls, [])

        with patch.object(QApplication, "focusWidget", return_value=None), patch.object(
            controller, "_cursor_inside_widget", return_value=True
        ):
            self.assertTrue(
                controller._handle_curve_clipboard_shortcut(
                    self.key_event(Qt.Key_C, Qt.ControlModifier)
                )
            )
            self.assertTrue(
                controller._handle_curve_clipboard_shortcut(
                    self.key_event(Qt.Key_V, Qt.ControlModifier)
                )
            )
            self.assertFalse(
                controller._handle_curve_clipboard_shortcut(
                    self.key_event(Qt.Key_C, Qt.ShiftModifier)
                )
            )
            self.assertFalse(
                controller._handle_curve_clipboard_shortcut(
                    self.key_event(Qt.Key_X, Qt.ControlModifier)
                )
            )
        self.assertEqual(calls, ["copy", "paste"])


if __name__ == "__main__":
    unittest.main()
