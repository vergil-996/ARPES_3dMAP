# -*- coding: utf-8 -*-
"""Agent 窗口输入栏：上下文进度圈、思考强度五档、无边框控件与按提供商分组的模型列表。"""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QLabel, QWidget

from bandscope.agent.credentials import Provider, ProviderStore
from bandscope.agent.deepseek import ENDPOINT, MODEL, Settings
from bandscope.agent.sessions import SessionStore
from bandscope.ui.agent_config import AgentConfig
from bandscope.ui.agent_dialog import AgentDialog, _CAPTION, _ContextRing
from tests.support.agent import MemoryStore


class _NoSources:
    """没有打开任何数据源：Agent 窗口只需要可迭代的列表与活动标识。"""

    active_id = None

    def __iter__(self):
        return iter(())


class _Host(QWidget):
    """Agent 窗口的宿主替身：只给配置与数据源列表，不启动主窗口。"""

    def __init__(self, config):
        super().__init__()
        self.agent_config = config
        self.source_manager = _NoSources()


def fake_models(key, endpoint, timeout=30):
    """The official service lists its models; the local one does not answer."""
    if "deepseek" in endpoint:
        return ["deepseek-flash", "deepseek-v4-pro"]
    raise RuntimeError("no list here")


class ContextRingTests(unittest.TestCase):
    def test_label_is_the_percentage_of_the_window(self):
        ring = _ContextRing()
        for used, window, label in ((0, 1_000_000, "0%"), (800, 1_000_000, "<1%"),
                                    (420_000, 1_000_000, "42%"), (1_000_000, 1_000_000, "100%"),
                                    (2_000_000, 1_000_000, "100%")):
            ring.set_usage(used, window)
            self.assertEqual(ring.label, label)
        ring.set_usage(800_000, 1_000_000)
        self.assertAlmostEqual(ring.share, 0.8)


class ComposerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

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

    def _spin(self, done, timeout=10):
        deadline = time.monotonic() + timeout
        while not done() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertTrue(done())

    def _rows(self):
        p = self.panel
        return [(p.model.itemText(i), bool(p.model.itemData(i, _CAPTION)), p.model.itemData(i))
                for i in range(p.model.count())]

    def _row(self, provider_id, model):
        return next(i for i in range(self.panel.model.count())
                    if self.panel.model.itemData(i) == (provider_id, model))

    def test_ring_sits_left_of_send_and_keeps_the_counts_in_its_tooltip(self):
        p = self.panel
        p.resize(1180, 760)
        p.show()
        self.app.processEvents()
        ring, send = p.usage, p.go
        self.assertIs(ring.parentWidget(), send.parentWidget())
        self.assertLess(ring.geometry().right(), send.geometry().left())
        self.assertLessEqual(send.geometry().left() - ring.geometry().right(), 8)
        self.assertLessEqual(abs(ring.geometry().center().y() - send.geometry().center().y()), 2)
        # 输入框里只有提问框和这一行控件，下面不再叠一行文字。
        self.assertEqual(ring.parentWidget().layout().count(), 2)
        # 用量以控制器持有的会话为准；没有真实控制器时退回视图自己的会话。
        session = getattr(p.controller, "session", None) or p.current
        session.context_tokens = 420_000
        session.tokens = 84
        p._read_snapshot()
        p._sync_usage()
        self.assertEqual(p.usage.label, "42%")
        self.assertIn("上下文 420K / 1M", p.usage.toolTip())
        self.assertIn("本会话累计 84 tokens", p.usage.toolTip())
        self.assertFalse([w for w in p.findChildren(QLabel) if w.text().startswith("上下文 ")])

    def test_effort_offers_five_levels_and_stays_on_max(self):
        p = self.panel
        self.assertEqual([(p.effort.itemText(i), p.effort.itemData(i)) for i in range(p.effort.count())],
                         [("关闭", "off"), ("low", "low"), ("medium", "medium"),
                          ("high", "high"), ("xhigh", "xhigh"), ("max", "max")])
        self.assertEqual(p.effort.currentData(), "max")
        self.assertTrue(p.effort.isEnabled())

    def test_model_list_groups_models_under_their_provider(self):
        p = self.panel
        self.assertEqual(self._rows(), [
            ("DeepSeek", True, None),
            ("deepseek-flash", False, (self.first.id, "deepseek-flash")),
            ("deepseek-v4-pro", False, (self.first.id, "deepseek-v4-pro")),
            ("本机", True, None),
            ("qwen", False, (self.second.id, "qwen")),
        ])
        self.assertEqual(p.model.currentText(), MODEL)
        self.assertFalse(hasattr(p, "provider"))
        # 提供商只是分组标题：不能被选中，只能选它下面的模型。
        for row in (0, 3):
            self.assertEqual(p.model.model().item(row).flags(), Qt.ItemIsEnabled)

    def test_picking_a_model_switches_to_its_provider(self):
        p = self.panel
        p.model.activated[int].emit(self._row(self.second.id, "qwen"))
        self.assertEqual(p.config.active_id, self.second.id)
        self.assertEqual(p._settings(), Settings("", "http://localhost:11434/v1", "qwen"))
        self.assertEqual(p.model.currentText(), "qwen")
        self.assertFalse(p.effort.isEnabled())
        # 手输的模型名留在当前提供商上。
        p.model.setCurrentText("qwen2")
        p.model.lineEdit().editingFinished.emit()
        self.assertEqual(p._settings().model, "qwen2")
        self.assertEqual(p.config.active_id, self.second.id)

    def test_bottom_controls_have_no_border(self):
        p = self.panel
        for widget in (p.plus, p.model, p.effort, p.mode):
            self.assertIn("border: 1px solid transparent", widget.styleSheet())
            self.assertIn("background: transparent", widget.styleSheet())
        self.assertIn("border-color: transparent", p.go.styleSheet())
        self.assertIn("border-radius: 13px", p.go.styleSheet())


if __name__ == "__main__":
    unittest.main()
