"""Public plugin bindings and language-independent message parameters."""
import json
from pathlib import Path
import tempfile
import unittest

from PyQt5.QtWidgets import QApplication, QLabel

from bandscope.core import i18n
from bandscope.ui.i18n import display_text, refresh_windows
from bandscope.ui.plugin_text import PluginText


class LanguageCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.addCleanup(i18n.set_language, i18n.language_preference())
        i18n.set_language("de")
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.root = Path(data.name)
        loc = self.root / "i18n"
        loc.mkdir()
        for code, entries in {
            "zh": {"title": "设置", "count": "选中 {n} 条", "other": "保留原文"},
            "en": {"title": "Plugin options", "count": "{n} selected"},
            "de": {"title": "Pluginoptionen"},
        }.items():
            (loc / (code + ".json")).write_text(json.dumps(entries), encoding="utf-8")
        i18n.register_catalog("test.plugin", self.root, self)
        self.addCleanup(i18n.unregister_catalog, "test.plugin", self)

    def test_scope_fallback_and_private_text(self):
        self.assertEqual(i18n.tr("title", scope="test.plugin"), "Pluginoptionen")
        self.assertEqual(display_text("设置"), "Einstellungen")
        self.assertEqual(i18n.tr("count", scope="test.plugin", n=2), "2 selected")
        self.assertEqual(i18n.tr("other", scope="test.plugin"), "保留原文")
        self.assertEqual(i18n.tr("missing", scope="test.plugin"), "missing")
        self.assertEqual(i18n.tr("数据源: {name}", name="取消{tag}"), "Datenquelle: 取消{tag}")
        self.assertEqual(i18n.tr("{obj.__class__}", obj=self), "{obj.__class__}")

    def test_invalid_catalog_does_not_break_unrelated_display(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            (root / "i18n").mkdir()
            (root / "i18n/de.json").write_text("{", encoding="utf-8")
            with self.assertLogs("bandscope.core.i18n", level="WARNING"):
                i18n.register_catalog("test.plugin", root, "new")
            self.addCleanup(i18n.unregister_catalog, "test.plugin", "new")
            self.assertEqual(i18n.tr("Original", scope="test.plugin"), "Original")
            self.assertEqual(display_text("设置"), "Einstellungen")
            i18n.unregister_catalog("test.plugin", "new")
            self.assertEqual(i18n.tr("title", scope="test.plugin"), "Pluginoptionen")

    def test_plugin_binding_and_callback_lifetime(self):
        class Context:
            plugin_id = "test.plugin"
            def get_service(self, name, required):
                assert name == "kernel.i18n" and not required
                return i18n.LanguageService()
            def subscribe(self, topic, callback):
                assert topic == "shell.language_changed"
                self.callback = callback
                return self
            def release(self):
                self.callback = None

        ctx = Context()
        text = PluginText(ctx)
        label = QLabel()
        self.addCleanup(label.deleteLater)
        text.bind(label, "选中 {n} 条", n=3)
        self.assertEqual(label.text(), "3 selected")
        i18n.set_language("zh")
        ctx.callback({"language": "zh"})
        self.assertEqual(label.text(), "选中 3 条")
        text.close()
        self.assertIsNone(ctx.callback)
        text.close()
