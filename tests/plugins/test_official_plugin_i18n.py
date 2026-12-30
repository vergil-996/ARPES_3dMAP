"""Plugin-owned translations, live Qt state, and non-localized host compatibility."""
from __future__ import annotations

import json
from pathlib import Path
import re
from string import Formatter
import tempfile
from types import SimpleNamespace
import unittest

from bandscope.contracts.services import CORE_SHELL, EXT_SETTINGS_PAGES, EXT_UI_SLOTS
from bandscope.core import i18n
from bandscope.ui.plugin_text import PluginText
from tests.plugins._official_support import (
    PLUGIN_IDS, REPO_ROOT, boot_runtime, build_plugin_package, ensure_app, plugin_manifest, process_events,
)


def _fields(pattern):
    return sorted((field, spec, conversion or "") for _, field, spec, conversion
                  in Formatter().parse(pattern) if field is not None)


class OfficialPluginLanguages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def test_translations_are_complete_and_keep_format_arguments(self):
        for plugin in PLUGIN_IDS:
            path = REPO_ROOT / "plugins" / plugin / "i18n"
            tables = {language: json.loads((path / (language + ".json")).read_text(encoding="utf-8"))
                      for language in ("zh", "en", "de")}
            manifest = plugin_manifest(plugin)
            self.assertEqual(tables["zh"]["plugin.name"], manifest["name"])
            self.assertEqual(tables["zh"]["plugin.description"], manifest["description"])
            for language in ("en", "de"):
                table = tables[language]
                self.assertEqual(table.keys(), tables["zh"].keys())
                for key, value in table.items():
                    with self.subTest(plugin=plugin, language=language, key=key):
                        self.assertTrue(value.strip())
                        self.assertIsNone(re.search(r"[\u3400-\u9fff]", value))
                        self.assertEqual(_fields(value), _fields(tables["zh"][key]))

    def test_optional_service_and_literal_arguments(self):
        from PyQt5.QtWidgets import QLabel

        ctx = SimpleNamespace(plugin_id="sample", get_service=lambda key, required: None)
        text = PluginText(ctx)
        label = QLabel()
        text.bind(label, "样品 {name}", name="A-{name}")
        self.assertEqual(label.text(), "样品 A-{name}")
        text.close()
        text.close()
        label.deleteLater()
        process_events(self.app)

    def test_cold_start_uses_plugin_locale_before_first_window_is_shown(self):
        from PyQt5.QtWidgets import QAbstractButton, QLabel
        from bandscope.kernel import packaging
        from bandscope.ui import i18n as language_ui

        previous = i18n.language_preference()
        self.addCleanup(language_ui.refresh_windows)
        self.addCleanup(i18n.set_language, previous)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            external = root / "plugins"
            for plugin_id in PLUGIN_IDS:
                package = build_plugin_package(plugin_id, root / "dist")
                packaging.extract_archive(package.path, external / plugin_id)
            for code in ("de", "en"):
                with self.subTest(language=code):
                    i18n.set_language(code)
                    kernel, receipt = boot_runtime(root, external_roots=[external], name=code)
                    widgets = []
                    try:
                        self.assertTrue(receipt.healthy, receipt.to_dict())
                        slots = {item.item_id: item for item in kernel.extensions.contributions(EXT_UI_SLOTS)}
                        pages = {item.page_id: item for item in kernel.extensions.contributions(EXT_SETTINGS_PAGES)}
                        for pid in PLUGIN_IDS:
                            ctx = kernel.active_instance(pid).context
                            widget = (pages[pid + ":settings"].factory(None, ctx)
                                      if pid + ":settings" in pages
                                      else slots[pid + ":card"].widget_factory(None, ctx))
                            widgets.append(widget)
                            widget.show()
                            process_events(self.app)
                            self.assertEqual(widget.property("i18nScope"), pid)
                            self.assertFalse(re.search(r"[\u3400-\u9fff]", widget.windowTitle()))
                            for child in widget.findChildren((QAbstractButton, QLabel)):
                                self.assertIsNone(re.search(r"[\u3400-\u9fff]", child.text()),
                                                  (pid, child.objectName(), child.text()))
                            if pid == "edc_waterfall":
                                action = slots["edc_waterfall:create_action"].action_factory(ctx)
                                widgets.append(action)
                                self.assertEqual(action.text(), i18n.tr("plugin.name", scope=pid))
                                self.assertEqual(widget.panel.combo_mode.currentData(), "auto")
                                self.assertIn("Auto", widget.panel.combo_mode.currentText())
                    finally:
                        for widget in widgets:
                            widget.deleteLater()
                        process_events(self.app)
                        kernel.shutdown()
                        process_events(self.app)
                    self.assertFalse(any(scope in PLUGIN_IDS for scope, _ in i18n.catalogs()))

    def test_live_switch_preserves_unsubmitted_controls_and_language_independent_values(self):
        from PyQt5 import sip
        from bandscope.kernel import packaging
        from bandscope.ui import i18n as language_ui

        previous = i18n.language_preference()
        self.addCleanup(language_ui.refresh_windows)
        self.addCleanup(i18n.set_language, previous)
        i18n.set_language("zh")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            external = root / "plugins"
            for plugin_id in PLUGIN_IDS:
                package = build_plugin_package(plugin_id, root / "dist")
                packaging.extract_archive(package.path, external / plugin_id)
            kernel, receipt = boot_runtime(root, external_roots=[external])
            widgets = []
            try:
                self.assertTrue(receipt.healthy, receipt.to_dict())
                shell = kernel.services.lookup(CORE_SHELL)
                contexts = {pid: kernel.active_instance(pid).context for pid in PLUGIN_IDS}
                slots = {item.item_id: item for item in kernel.extensions.contributions(EXT_UI_SLOTS)}
                pages = {item.page_id: item for item in kernel.extensions.contributions(EXT_SETTINGS_PAGES)}
                edc = pages["edc_waterfall:settings"].factory(None, contexts["edc_waterfall"])
                action = slots["edc_waterfall:create_action"].action_factory(contexts["edc_waterfall"])
                swarm = pages["voxel_swarm_intro:settings"].factory(None, contexts["voxel_swarm_intro"])
                flat = slots["flat_band_opacity:card"].widget_factory(None, contexts["flat_band_opacity"])
                integral = slots["integral_demo:card"].widget_factory(None, contexts["integral_demo"])
                widgets.extend([edc, action, swarm, flat, integral])
                edc.panel.combo_mode.setCurrentIndex(edc.panel.combo_mode.findData("manual"))
                edc.panel.box_step.setValue(0.375)
                draft = edc.panel.export_state()
                integral.set_axis("y")
                integral.set_running(True)
                integral.set_status("已提交：沿 {axis} 轴积分，快照 {rows}×{columns}。",
                                    axis="y", rows=5, columns=7)
                flat.panel.add_band()
                row = next(iter(flat.panel._rows.values()))
                row.field_center.setText("-")
                swarm.panel.switch_enabled.setChecked(False)
                for code, expected in (("en", "EDC Waterfall"), ("de", "EDC-Wasserfalldiagramm"),
                                       ("zh", "EDC瀑布图")):
                    with self.subTest(language=code):
                        shell.set_language(code)
                        process_events(self.app)
                        self.assertEqual(action.text(), expected)
                        self.assertEqual(edc.panel.export_state(), draft)
                        self.assertEqual(edc.panel.box_step.text(), "0.3750")
                        self.assertEqual(edc.panel.combo_mode.currentText(),
                                         {"zh": "手动", "en": "Manual", "de": "Manuell"}[code])
                        self.assertIn({"zh": "已修改", "en": "Unsaved", "de": "Ungespeicherte"}[code],
                                      edc.status_label.text())
                        self.assertIn({"zh": "已关闭", "en": "Off", "de": "Aus"}[code],
                                      swarm.panel.lbl_message.text())
                        self.assertEqual(integral.selected_axis(), "y")
                        self.assertFalse(integral.btn_run.isEnabled())
                        self.assertIn("5×7", integral.status.text())
                        self.assertIn({"zh": "已提交", "en": "Submitted", "de": "Gestartet"}[code],
                                      integral.status.text())
                        self.assertEqual(row.field_center.text(), "-")
                        self.assertEqual(flat.panel.btn_add.text(),
                                         {"zh": "添加平带", "en": "Add band", "de": "Band hinzufügen"}[code])
                        self.assertIn({"zh": "中心", "en": "Center", "de": "Zentrum"}[code],
                                      row.lbl_center.text())
                action.deleteLater()
                process_events(self.app)
                self.assertTrue(sip.isdeleted(action))
                shell.set_language("de")
                self.assertIn("Gestartet", integral.status.text())
            finally:
                for widget in widgets:
                    if not sip.isdeleted(widget):
                        widget.deleteLater()
                process_events(self.app)
                kernel.shutdown()
                process_events(self.app)
            self.assertEqual(kernel.events.subscriber_count(), 0)
