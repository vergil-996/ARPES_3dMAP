"""Exercise the actual shell, frozen page specs, and plugin lifecycle in one window."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PyQt5.QtCore import QLocale
from PyQt5.QtWidgets import QLineEdit, QToolButton

from bandscope.core import i18n
from bandscope.kernel.language_startup import initialize_language
from bandscope.ui import i18n as ui
from tests.plugins._official_support import (
    activate_plugin_dir, boot_runtime, ensure_app, process_events, REPO_ROOT,
)


class LanguageSwitchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.addCleanup(ui.refresh_windows)
        self.addCleanup(i18n.configure, i18n.language_preference(), i18n._system,
                        i18n.publication_language())
        self.addCleanup(QLocale.setDefault, QLocale())
        old_store = getattr(self.app, "_bs_language_store", None)
        self.addCleanup(setattr, self.app, "_bs_language_store", old_store)
        self.app._bs_language_store = None
        i18n.configure("zh", "de-DE")

    def _boot(self):
        runtime, receipt = boot_runtime(self.root)
        self.assertTrue(receipt.healthy, receipt.to_dict())
        self.addCleanup(process_events, self.app)
        self.addCleanup(runtime.shutdown)
        return runtime, runtime.services.lookup("core.shell")

    def test_two_entries_retranslate_without_recreating_or_committing_edc_page(self):
        runtime, shell = self._boot()
        extension = activate_plugin_dir(runtime, REPO_ROOT / "plugins" / "edc_waterfall")
        service = extension.context.get_service("kernel.i18n")
        changes = []
        extension.context.subscribe("shell.language_changed", lambda event: changes.append(event["language"]))
        window = shell._ensure_window_raw()
        window.show()
        dialog = shell._open_settings_dialog("edc_waterfall:settings")
        process_events(self.app)
        button = window.findChild(QToolButton, "ShellLanguageButton")
        self.assertIsNotNone(button)
        self.assertEqual([a.data() for a in button.menu().actions()], ["system", "zh", "en", "de"])
        page = dialog.page_widget("edc_waterfall:settings")
        page.panel.combo_mode.setCurrentIndex(page.panel.combo_mode.findData("manual"))
        page.panel.box_step.setValue(0.25)
        before = page.panel.export_state()
        stored = extension.context.settings_store().all()
        language = dialog.page_widget("builtin.shell:language")
        field = QLineEdit(dialog)
        field.setText("删除页面")
        field.selectAll()
        button.menu().actions()[-1].trigger()
        process_events(self.app)
        self.assertEqual(service.current_language(), "de")
        self.assertEqual(button.text(), "DE")
        self.assertEqual(dialog.windowTitle(), "Einstellungen")
        self.assertEqual(dialog.current_page_id, "edc_waterfall:settings")
        self.assertIs(dialog.page_widget(dialog.current_page_id), page)
        self.assertEqual(language.interface.currentData(), "de")
        self.assertIn("Wasserfall", dialog.navigation.currentItem().text(0))
        self.assertEqual(language.publication.currentData(), "en")
        language.publication.setCurrentIndex(language.publication.findData("zh"))
        self.assertEqual(service.publication_language(), "zh")
        self.assertEqual(service.current_language(), "de")
        for code, title in [("en", "Settings"), ("zh", "设置"), ("system", "Einstellungen")]:
            language.interface.setCurrentIndex(language.interface.findData(code))
            process_events(self.app)
            self.assertEqual(button.text(), service.current_language().upper())
            self.assertEqual(dialog.windowTitle(), title)
            self.assertEqual(field.selectedText(), "删除页面")
            self.assertEqual(page.panel.export_state(), before)
            self.assertEqual(extension.context.settings_store().all(), stored)
        shell.set_language("de")
        self.assertEqual(changes, ["de", "en", "zh", "de"])
        self.assertEqual(language.interface.currentData(), "de")
        self.assertEqual(i18n.publication_language(), "zh")
        self.assertEqual(runtime.active_instance("builtin.shell").context.settings_store().get("language"), "de")
        dialog.close()

    def test_first_start_upgrade_and_explicit_preferences(self):
        class German:
            def uiLanguages(self):
                return ["de-AT", "en-GB"]

        old = self.root / "old"
        (old / "settings").mkdir(parents=True)
        (old / "settings/builtin.shell.json").write_text('{"theme":"dark"}', encoding="utf-8")
        with patch.object(QLocale, "system", return_value=German()):
            initialize_language(self.app, old, installed=False)
            self.assertEqual(i18n.language_preference(), "zh")
            new = self.root / "new"
            initialize_language(self.app, new, installed=False)
            self.assertEqual((i18n.language_preference(), i18n.current_language()), ("system", "de"))
            self.assertEqual(QLocale().decimalPoint(), ".")
            _, shell = self._boot()
            shell.set_language("en")
            shell.set_publication_language("de")
            initialize_language(self.app, new, installed=False)
            self.assertEqual((i18n.current_language(), i18n.publication_language()), ("en", "de"))
        self.assertEqual(i18n.system_language("fr-CH"), "en")
        self.assertEqual(i18n.system_language("zh-Hant"), "zh")

    def test_cancelled_edit_and_dynamic_controls_do_not_change_underlying_values(self):
        from bandscope.builtin.denoise.pipeline_widget import _ElidedLabel
        from bandscope.builtin.local_enhancement.enhancement_controls import RegionComboBox
        from PyQt5.QtWidgets import QLabel
        _, shell = self._boot()
        combo = RegionComboBox()
        self.addCleanup(combo.deleteLater)
        combo.sync([{"name": "导出", "region_id": "m"}], "m")
        combo.lineEdit().setText("未提交")
        label = QLabel("当前实际后端：CPU")
        self.addCleanup(label.deleteLater)
        hint = _ElidedLabel("修改后自动更新")
        self.addCleanup(hint.deleteLater)
        hint.show()
        shell.set_language("de")
        hint.resize(54, 24)
        process_events(self.app)
        self.assertEqual(hint.toolTip(), "Automatisch aktualisieren")
        hint.resize(470, 24)
        process_events(self.app)
        self.assertEqual(hint.text(), "Automatisch aktualisieren")
        self.assertEqual(combo.itemText(2), "导出")
        self.assertEqual(combo.currentData(), "m")
        self.assertEqual(combo.lineEdit().text(), "未提交")
        self.assertIn("CPU", label.text())
        self.assertNotIn("后端", label.text())
        user = QLineEdit()
        self.addCleanup(user.deleteLater)
        user.setText("取消")
        user.setPlaceholderText("保存")
        user.show()
        process_events(self.app)
        self.assertEqual(user.text(), "取消")
        self.assertEqual(user.placeholderText(), "Speichern")
        shell.set_language("zh")
        self.assertEqual(hint.text(), "修改后自动更新")
        self.assertEqual(label.text(), "当前实际后端：CPU")
        self.assertEqual(user.placeholderText(), "保存")
