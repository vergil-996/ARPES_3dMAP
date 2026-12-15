# -*- coding: utf-8 -*-
"""Agent 设置页与对话框：滚轮不改值，点击、键盘、程序设置和下拉弹层照常。"""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtGui import QWheelEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QAbstractSpinBox, QApplication, QComboBox, QSpinBox

from bandscope.agent.credentials import Provider, ProviderStore
from bandscope.agent.deepseek import ENDPOINT, MODEL
from bandscope.agent.sessions import SessionStore
from bandscope.ui.agent_common import WheelLockedComboBox, WheelLockedSpinBox
from bandscope.ui.agent_config import AgentConfig
from bandscope.ui.agent_dialog import AgentDialog
from bandscope.ui.agent_settings import AgentSettingsPanel
from bandscope.ui.numeric_wheel import install_numeric_wheel_filter
from tests.support.agent import MemoryStore
from tests.ui.test_agent_dialog_composer import _Host, fake_models


def send_wheel(widget, delta):
    """One wheel notch on a widget; True when something accepted the event."""
    position = QPoint(5, 5)
    event = QWheelEvent(position, position, QPoint(0, 0), QPoint(0, delta), Qt.NoButton,
                        Qt.NoModifier, Qt.NoScrollPhase, False)
    QApplication.sendEvent(widget, event)
    return event.isAccepted()


def _targets(widget):
    """The widget itself and its text field, which is where a real wheel usually lands."""
    editor = widget.lineEdit()
    return [widget] if editor is None else [widget, editor]


def _watch(widget):
    """Every value signal of a combo box or spin box, as a list the test can empty."""
    seen = []
    if isinstance(widget, QComboBox):
        widget.currentIndexChanged.connect(lambda *_args: seen.append("index"))
        widget.activated.connect(lambda *_args: seen.append("activated"))
    else:
        widget.valueChanged.connect(lambda *_args: seen.append("value"))
    return seen


def _state(widget):
    if isinstance(widget, QComboBox):
        return widget.currentIndex(), widget.currentText()
    return widget.value()


def _assert_has_room(test, widget):
    """The wheel has somewhere to move the control; otherwise the test would pass for free."""
    if isinstance(widget, QComboBox):
        test.assertGreaterEqual(widget.currentIndex(), 0, widget)
        test.assertGreater(widget.count(), 1, widget)
    else:
        test.assertTrue(widget.minimum() < widget.value() < widget.maximum(), widget)


class LockedWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        install_numeric_wheel_filter(cls.app)

    def test_plain_controls_still_follow_the_wheel(self):
        """对照：同样的事件下，未锁的控件会变值。"""
        combo = QComboBox()
        combo.addItems(["a", "b", "c"])
        spin = QSpinBox()
        spin.setRange(0, 1000)
        spin.setValue(500)
        self.addCleanup(combo.deleteLater)
        self.addCleanup(spin.deleteLater)
        send_wheel(combo, -120)
        send_wheel(spin, -120)
        self.assertEqual(combo.currentIndex(), 1)
        self.assertNotEqual(spin.value(), 500)

    def test_locked_controls_ignore_the_wheel(self):
        combo = WheelLockedComboBox()
        combo.addItems(["a", "b", "c"])
        combo.setCurrentIndex(1)
        spin = WheelLockedSpinBox()
        spin.setRange(0, 1000)
        spin.setValue(500)
        self.addCleanup(combo.deleteLater)
        self.addCleanup(spin.deleteLater)
        for widget in (combo, spin):
            _assert_has_room(self, widget)
            seen = _watch(widget)
            before = _state(widget)
            for delta in (120, -120):
                for target in _targets(widget):
                    # 事件留为未接受，外层页面才能照常滚动。
                    self.assertFalse(send_wheel(target, delta), widget)
            self.assertEqual(_state(widget), before, widget)
            self.assertEqual(seen, [], widget)

    def test_open_dropdown_still_scrolls(self):
        combo = WheelLockedComboBox()
        combo.addItems([f"item {index}" for index in range(40)])
        combo.setMaxVisibleItems(5)
        combo.resize(160, 28)
        self.addCleanup(combo.deleteLater)
        combo.show()
        self.app.processEvents()
        combo.showPopup()
        self.app.processEvents()
        bar = combo.view().verticalScrollBar()
        self.assertGreater(bar.maximum(), 0)
        bar.setValue(0)
        send_wheel(combo.view().viewport(), -120)
        self.app.processEvents()
        self.assertGreater(bar.value(), 0)
        self.assertEqual(combo.currentIndex(), 0)
        combo.hidePopup()

    def test_keyboard_and_programmatic_changes_still_work(self):
        combo = WheelLockedComboBox()
        combo.addItems(["a", "b", "c"])
        spin = WheelLockedSpinBox()
        spin.setRange(0, 100)
        spin.setValue(10)
        self.addCleanup(combo.deleteLater)
        self.addCleanup(spin.deleteLater)
        seen = _watch(combo)
        combo.setCurrentIndex(1)
        self.assertEqual(seen, ["index"])
        combo.show()
        self.app.processEvents()
        combo.setFocus(Qt.OtherFocusReason)
        self.app.processEvents()
        QTest.keyClick(combo, Qt.Key_Down)
        self.app.processEvents()
        self.assertEqual(combo.currentIndex(), 2)
        values = _watch(spin)
        spin.setValue(20)
        self.assertEqual(values, ["value"])
        spin.show()
        self.app.processEvents()
        spin.setFocus(Qt.OtherFocusReason)
        self.app.processEvents()
        QTest.keyClick(spin, Qt.Key_Up)
        self.app.processEvents()
        self.assertEqual(spin.value(), 21)


class AgentSettingsWheelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        install_numeric_wheel_filter(cls.app)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = MemoryStore()
        self.config = AgentConfig(store=self.store, sessions=SessionStore(root / "sessions"))
        self.panel = panel = AgentSettingsPanel(self.config)
        self.addCleanup(panel.close)
        panel.show()
        self.app.processEvents()
        # 新建草稿态：常用服务会改写地址、名称和模型。改上限会触发整页回填并清空模型列表，
        # 所以先改上限，再把两个下拉框停在中间一格，两侧都有可走的格。
        panel._add()
        panel.context.setValue(500_000)
        panel.steps.setValue(10)
        panel.session_tokens.setValue(500_000)
        panel.preset.setCurrentIndex(2)
        panel.model.addItems(["alpha", "beta", "gamma"])
        panel.model.setCurrentIndex(1)

    def _form(self):
        panel, config = self.panel, self.config
        return (panel.name.text(), panel.endpoint.text(), panel.model.currentText(),
                config.context_tokens, config.steps, config.session_tokens)

    def test_value_controls_ignore_the_wheel(self):
        panel = self.panel
        form = self._form()
        for widget in (panel.preset, panel.model, panel.context, panel.steps, panel.session_tokens):
            _assert_has_room(self, widget)
            seen = _watch(widget)
            before = _state(widget)
            for delta in (120, -120):
                for target in _targets(widget):
                    self.assertFalse(send_wheel(target, delta), widget)
            self.assertEqual(_state(widget), before, widget)
            self.assertEqual(seen, [], widget)
        self.assertEqual(self._form(), form)

    def test_every_value_control_is_wheel_locked(self):
        panel = self.panel
        for widget in (panel.preset, panel.model):
            self.assertIsInstance(widget, WheelLockedComboBox)
        for widget in (panel.context, panel.steps, panel.session_tokens):
            self.assertIsInstance(widget, WheelLockedSpinBox)
        for widget in panel.findChildren(QComboBox) + panel.findChildren(QAbstractSpinBox):
            self.assertIsInstance(widget, (WheelLockedComboBox, WheelLockedSpinBox), widget)


class AgentDialogWheelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        install_numeric_wheel_filter(cls.app)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = MemoryStore()
        self.first = Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "test-only")
        self.second = Provider(ProviderStore.new_id(), "本机", "http://localhost:11434/v1", "qwen", "")
        self.store.save(self.first)
        self.store.save(self.second)
        self.config = AgentConfig(store=self.store, sessions=SessionStore(root / "sessions"))
        self.host = _Host(self.config)
        self.addCleanup(self.host.close)
        models = patch("bandscope.ui.agent_dialog.list_models", fake_models)
        models.start()
        self.addCleanup(models.stop)
        self.panel = panel = AgentDialog(self.host)
        self.addCleanup(panel.close)
        self._spin(lambda: all(self.config.models.get(p.id) is not None
                               for p in (self.first, self.second)))
        panel.show()
        self.app.processEvents()
        # 思考强度停在中间一档，两侧都有可走的格。
        panel.effort.setCurrentIndex(2)

    def _spin(self, done, timeout=10):
        deadline = time.monotonic() + timeout
        while not done() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertTrue(done())

    def _row(self, provider_id, model):
        return next(index for index in range(self.panel.model.count())
                    if self.panel.model.itemData(index) == (provider_id, model))

    def _choices(self):
        panel, config = self.panel, self.config
        return (panel.model.currentIndex(), panel.model.currentText(),
                panel.effort.currentData(), panel.mode.currentData(),
                config.active_id, self.store.items[config.active_id].model)

    def test_composer_combos_ignore_the_wheel(self):
        panel = self.panel
        choices = self._choices()
        for combo in (panel.model, panel.effort, panel.mode):
            _assert_has_room(self, combo)
            seen = _watch(combo)
            for delta in (120, -120):
                for target in _targets(combo):
                    self.assertFalse(send_wheel(target, delta), combo)
            self.assertEqual(seen, [], combo)
        self.assertEqual(self._choices(), choices)

    def test_model_combo_never_switches_provider_by_wheel(self):
        """从当前提供商的模型往下滚两格就是另一个提供商的模型：不能切换，更不能保存。"""
        panel, config = self.panel, self.config
        start = self._row(self.second.id, "qwen") - 2
        self.assertEqual(panel.model.itemData(start), (self.first.id, "deepseek-v4-pro"))
        panel.model.setCurrentIndex(start)
        choices = self._choices()
        for _notch in range(2):
            for target in _targets(panel.model):
                self.assertFalse(send_wheel(target, -120), panel.model)
        self.assertEqual(self._choices(), choices)
        self.assertEqual(config.active_id, self.first.id)

    def test_every_value_control_is_wheel_locked(self):
        panel = self.panel
        for combo in (panel.model, panel.effort, panel.mode):
            self.assertIsInstance(combo, WheelLockedComboBox)
        for widget in panel.findChildren(QComboBox) + panel.findChildren(QAbstractSpinBox):
            self.assertIsInstance(widget, (WheelLockedComboBox, WheelLockedSpinBox), widget)
