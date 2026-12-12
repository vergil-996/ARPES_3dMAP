# -*- coding: utf-8 -*-
"""插件条目后的设置入口与独立设置对话框：挂载、默认值往返、释放与失败提示。

用真实管理面板 + 测试替身会话驱动：设置控件由插件提供，宿主只负责挂载、默认值
读写、对话框生命周期与「应用到当前结果页」的结果页归属校验。
"""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QLabel, QScrollArea, QVBoxLayout, QWidget

from bandscope.app.qt_bootstrap import configure_qt_plugin_path
from bandscope.extensions.api import PluginRecord
from bandscope.extensions.plugin_dialog import SETTINGS_COLUMN, PluginManagerPanel
from bandscope.extensions.plugin_settings_dialog import SAVED_TEXT

configure_qt_plugin_path()

PLUGIN_ID = "edc_test"
OTHER_PLUGIN_ID = "settings_only"
DERIVED_CAPABILITIES = ("integration_action", "derived_result", "plugin_settings")
SETTINGS_ONLY_CAPABILITIES = ("plugin_settings",)


class _SettingsPlugin:
    """最小设置插件替身：面板一个空控件，状态可读写。"""

    def __init__(self):
        self.state = {"enabled": False}
        self.panel = None
        self.applied = []
        self.created = 0

    def create_settings_panel(self, host):
        self.created += 1
        self.panel = QWidget()
        return self.panel

    def export_settings(self):
        return dict(self.state)

    def restore_settings(self, state):
        self.state = {"enabled": bool(state.get("enabled", False))}


class _WrappedPanel(QWidget):
    """带换行提示的面板：模拟插件自己提供的说明文字。"""

    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.hint = QLabel(
            "自动：按完整未裁剪 k 轴的中位相邻间距（下限 0.0001，回退 0.01）。"
            "手动：0.0001–10。设置只影响之后新建的瀑布图；"
            "「应用到当前结果页」才会更新已经打开的页面。",
            self,
        )
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)


class _WrappedSettingsPlugin(_SettingsPlugin):
    """面板里有换行文字的插件替身。"""

    def create_settings_panel(self, host):
        self.created += 1
        self.panel = _WrappedPanel()
        return self.panel


class _Session:
    def __init__(self, manager, plugin, *, fail_panel=False, errors=None):
        self.manager = manager
        self.plugin = plugin
        self.defaults = {}
        self.released = []
        self.shutdown = mock.Mock()
        self.errors = lambda: dict(errors or {})
        self._fail_panel = fail_panel

    def restore_plugin_settings(self, plugin_id):
        self.plugin.restore_settings(self.defaults.get(plugin_id, {}))

    def create_settings_panel(self, plugin_id):
        if self._fail_panel:
            return None
        return self.plugin.create_settings_panel(self)

    def release_settings_panel(self, plugin_id):
        self.released.append(plugin_id)
        self.plugin.panel = None

    def plugin_settings_state(self, plugin_id):
        return self.plugin.export_settings()

    def save_derived_defaults(self, plugin_id, values):
        self.defaults[plugin_id] = dict(values)

    def apply_settings_to_current_page(self, plugin_id):
        self.plugin.applied.append(dict(self.plugin.export_settings()))
        return (True, "已应用到当前结果页；其他页面保留各自参数。")


def _record(plugin_id=PLUGIN_ID, *, capabilities=DERIVED_CAPABILITIES, ready=True, **overrides):
    """真实 ``PluginRecord``：状态文案与行内入口判定都按它的字段来。"""
    record = PluginRecord(
        plugin_id=plugin_id,
        manifest=SimpleNamespace(name="测试派生", capabilities=tuple(capabilities)),
        version="1.0.0",
        running=bool(ready),
        instance=object() if ready else None,
    )
    for key, value in overrides.items():
        setattr(record, key, value)
    return record


class _Manager:
    def __init__(self, *records):
        self._records = {record.plugin_id: record for record in records}
        self.root = "C:/tmp/extensions"
        self.registry_error = ""
        self.cleanup_deferred = False

    def plugins(self):
        return [self._records[key] for key in sorted(self._records)]

    def record(self, plugin_id):
        return self._records.get(str(plugin_id))

    def incompatible(self):
        return []


class _WindowStub(SimpleNamespace):
    def __init__(self):
        super().__init__()
        self.messages = []

    def _show_message(self, title, text, icon=None):
        self.messages.append((title, text))


class PluginSettingsDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_panel(self, *, records=None, plugin=None, **session_options):
        plugin = plugin or _SettingsPlugin()
        window = _WindowStub()
        manager = _Manager(*(records if records is not None else (_record(),)))
        session = _Session(manager, plugin, **session_options)
        panel = PluginManagerPanel(window, session)
        self.addCleanup(panel.deleteLater)
        self.addCleanup(panel.shutdown)
        return panel, window, session, plugin

    def _entry(self, panel, plugin_id):
        row = panel._row_for_plugin(plugin_id)
        self.assertGreaterEqual(row, 0)
        return panel.table.cellWidget(row, SETTINGS_COLUMN)

    # ------------------------------------------------------------------ 入口
    def test_row_entry_opens_the_dialog_for_that_plugin(self):
        panel, _window, _session, plugin = self.make_panel()
        button = self._entry(panel, PLUGIN_ID)
        self.assertIsNotNone(button)
        self.assertEqual(button.text(), "设置")
        self.assertEqual(button.property("pluginId"), PLUGIN_ID)
        self.assertTrue(button.isEnabled())

        button.click()

        self.assertIn(PLUGIN_ID, panel._settings_dialogs)
        dialog = panel._settings_dialogs[PLUGIN_ID]
        self.assertEqual(dialog.plugin_id, PLUGIN_ID)
        self.assertIs(dialog.panel(), plugin.panel)
        self.assertFalse(dialog.isModal())
        self.assertIs(dialog.parent(), panel)
        # 点击入口同时选中该行，详情与操作按钮跟着走。
        self.assertEqual(panel.selected_record().plugin_id, PLUGIN_ID)

    def test_plugins_without_the_capability_get_no_entry(self):
        record = _record(capabilities=("opacity_multiplier",))
        panel, _window, _session, _plugin = self.make_panel(records=(record,))
        self.assertIsNone(self._entry(panel, PLUGIN_ID))

    def test_reopening_the_same_plugin_reuses_the_dialog(self):
        panel, _window, _session, plugin = self.make_panel()
        first = panel.open_plugin_settings(PLUGIN_ID)
        second = panel.open_plugin_settings(PLUGIN_ID)

        self.assertIs(first, second)
        self.assertEqual(plugin.created, 1)

    # ------------------------------------------------------------------ 宿主操作
    def test_dialog_mounts_the_panel_and_both_host_operations(self):
        panel, _window, _session, plugin = self.make_panel()
        dialog = panel.open_plugin_settings(PLUGIN_ID)

        self.assertEqual(dialog.btn_save.text(), "保存为新建默认值")
        self.assertEqual(dialog.btn_apply.text(), "应用到当前结果页")
        self.assertIs(dialog.panel(), plugin.panel)

    def test_save_defaults_round_trip_and_reopen_restores_them(self):
        panel, window, session, plugin = self.make_panel()
        dialog = panel.open_plugin_settings(PLUGIN_ID)
        plugin.state = {"enabled": True}

        dialog.btn_save.click()

        self.assertEqual(session.defaults[PLUGIN_ID], {"enabled": True})
        self.assertEqual(dialog.status.text(), SAVED_TEXT)
        self.assertTrue(any("已保存" in title for title, _text in window.messages))

        # 关闭后重新打开：新面板按保存的默认值复位。
        dialog.close()
        reopened = panel.open_plugin_settings(PLUGIN_ID)
        self.assertIsNot(reopened, dialog)
        self.assertTrue(plugin.state["enabled"])
        self.assertEqual(plugin.created, 2)

    def test_apply_uses_current_settings_and_reports_the_result(self):
        panel, window, _session, plugin = self.make_panel()
        dialog = panel.open_plugin_settings(PLUGIN_ID)
        plugin.state = {"enabled": True}

        dialog.btn_apply.click()

        self.assertEqual(plugin.applied, [{"enabled": True}])
        self.assertIn("已应用到当前结果页", dialog.status.text())
        self.assertTrue(any("已应用" in title for title, _text in window.messages))

    def test_failed_apply_reports_the_reason(self):
        panel, window, session, _plugin = self.make_panel()
        session.apply_settings_to_current_page = lambda plugin_id: (
            False,
            "当前页不是该插件的派生结果页，已保留各页原有参数。",
        )
        dialog = panel.open_plugin_settings(PLUGIN_ID)

        dialog.btn_apply.click()

        title, text = window.messages[-1]
        self.assertEqual(title, "未应用")
        self.assertIn("不是该插件的派生结果页", text)
        self.assertIn("不是该插件的派生结果页", dialog.status.text())

    def test_forget_only_removes_the_dialog_it_is_given(self):
        panel, _window, _session, _plugin = self.make_panel()
        first = panel.open_plugin_settings(PLUGIN_ID)
        # 旧窗口的延迟关闭事件：按插件 ID 找窗口时不能把新窗口忘掉。
        panel._settings_dialogs[PLUGIN_ID] = object()
        panel._forget_settings_dialog(PLUGIN_ID, first)
        self.assertIn(PLUGIN_ID, panel._settings_dialogs)
        panel._settings_dialogs[PLUGIN_ID] = first
        panel._forget_settings_dialog(PLUGIN_ID, first)
        self.assertNotIn(PLUGIN_ID, panel._settings_dialogs)

    def test_entry_is_disabled_while_the_instance_is_being_replaced(self):
        record = _record()
        panel, _window, session, _plugin = self.make_panel(records=(record,))
        session.plugin_lifecycle = (
            lambda plugin_id: ("exiting", "插件仍在退出：上一个分析任务还没有结束。")
        )

        visible, enabled, reason = panel._settings_entry_state(record)

        self.assertTrue(visible)
        self.assertFalse(enabled)
        self.assertIn("仍在退出", reason)

    def test_apply_button_only_exists_for_derived_plugins(self):
        records = (
            _record(),
            _record(OTHER_PLUGIN_ID, capabilities=SETTINGS_ONLY_CAPABILITIES),
        )
        panel, _window, _session, _plugin = self.make_panel(records=records)

        derived = panel.open_plugin_settings(PLUGIN_ID)
        plain = panel.open_plugin_settings(OTHER_PLUGIN_ID)

        self.assertIsNotNone(derived.btn_apply)
        self.assertIsNone(plain.btn_apply)
        self.assertEqual(plain.btn_save.text(), "保存为新建默认值")

    def test_wrapped_panel_text_is_not_clipped(self):
        """面板在滚动区里，窗口按实际宽度撑高：换行提示不被裁掉。"""
        plugin = _WrappedSettingsPlugin()
        panel, _window, _session, _plugin = self.make_panel(plugin=plugin)
        dialog = panel.open_plugin_settings(PLUGIN_ID)
        self.app.processEvents()

        scroll = dialog.findChild(QScrollArea)
        self.assertIsNotNone(scroll)
        self.assertIs(scroll.widget(), plugin.panel)
        hint = plugin.panel.hint
        self.assertGreaterEqual(
            hint.height(),
            hint.heightForWidth(hint.width()),
            "换行提示被裁切：对话框没有按面板实际宽度撑高",
        )

    # ------------------------------------------------------------------ 生命周期与失败
    def test_closing_releases_the_panel_and_shutdown_closes_every_dialog(self):
        panel, _window, session, plugin = self.make_panel()
        dialog = panel.open_plugin_settings(PLUGIN_ID)
        first_panel = plugin.panel
        self.assertIsNotNone(first_panel)

        dialog.close()

        self.assertEqual(session.released, [PLUGIN_ID])
        self.assertEqual(panel._settings_dialogs, {})
        self.assertIsNone(plugin.panel)

        panel.open_plugin_settings(PLUGIN_ID)
        panel.shutdown()
        panel.shutdown()

        self.assertEqual(session.released, [PLUGIN_ID, PLUGIN_ID])
        self.assertEqual(panel._settings_dialogs, {})
        self.assertIsNone(plugin.panel)
        self.assertIsNot(plugin.panel, first_panel)
        session.shutdown.assert_not_called()

    def test_panel_creation_failure_reports_the_reason_without_a_dialog(self):
        reason = "设置面板创建失败：RuntimeError: boom"
        panel, window, _session, _plugin = self.make_panel(
            fail_panel=True, errors={PLUGIN_ID: reason}
        )

        self.assertIsNone(panel.open_plugin_settings(PLUGIN_ID))

        self.assertEqual(panel._settings_dialogs, {})
        title, text = window.messages[-1]
        self.assertEqual(title, "无法打开插件设置")
        self.assertEqual(text, reason)

    def test_missing_panel_without_diagnostic_still_explains_itself(self):
        panel, window, _session, _plugin = self.make_panel(fail_panel=True)

        self.assertIsNone(panel.open_plugin_settings(PLUGIN_ID))

        title, text = window.messages[-1]
        self.assertEqual(title, "无法打开插件设置")
        self.assertIn("没有提供设置界面", text)


if __name__ == "__main__":
    unittest.main()
