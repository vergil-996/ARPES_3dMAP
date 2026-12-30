import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PyQt5.QtCore import QSettings
from PyQt5.QtWidgets import QApplication, QMessageBox, QWidget

from bandscope.builtin.export.publication_dialog import PublicationExportDialog
from bandscope.core.i18n import publication_language, set_publication_language
from bandscope.exporting.publication_models import OutputOptions, resolve_style
from bandscope.exporting.recipe_export import publication_record
from tests.support.publication import _make_2d_snapshot


class RecipeExportUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.window = QWidget()
        self.window.settings = QSettings(str(Path(self.temp.name) / "settings.ini"), QSettings.IniFormat)
        self.dialog = PublicationExportDialog(self.window, settings=self.window.settings)
        self.addCleanup(self.window.close)
        self.addCleanup(self.dialog.close)

    def test_enabled_by_default_and_choice_remembered_only_in_this_window(self):
        self.assertTrue(self.dialog.chk_view_recipe.isChecked())
        self.dialog.chk_view_recipe.setChecked(False)
        second = PublicationExportDialog(self.window, settings=self.window.settings)
        self.addCleanup(second.close)
        self.assertFalse(second.chk_view_recipe.isChecked())
        other = QWidget()
        other.settings = self.window.settings
        third = PublicationExportDialog(other, settings=other.settings)
        self.addCleanup(other.close)
        self.addCleanup(third.close)
        self.assertTrue(third.chk_view_recipe.isChecked())

    def test_restored_layout_is_page_local_and_does_not_write_global_preferences(self):
        snapshot = _make_2d_snapshot()
        style = resolve_style("2d", "2d_boxed")
        options = OutputOptions(width_mm=183, height_mm=97, dpi=300, fmt="pdf", transparent=True, language="de")
        pub = publication_record(style, {"title_text": "Restored title"}, options)
        pub["style_params"]["tick_label_size"] = 12
        self.dialog.set_restored_publication({snapshot.source_page_id: pub})
        before = self.window.settings.allKeys()
        with patch.object(self.dialog, "_regenerate_previews"):
            self.dialog._adopt_snapshot(snapshot)
        self.assertEqual(self.dialog._collect_output_options(), options)
        self.assertEqual(self.dialog._draft_overrides["title_text"], "Restored title")
        self.assertEqual(self.dialog._current_style().params["tick_label_size"], 12)
        self.assertEqual(self.window.settings.allKeys(), before)

    def test_language_is_per_figure_preserves_manual_text_and_keys_the_preview(self):
        self.addCleanup(set_publication_language, publication_language())
        set_publication_language("de")
        dialog = self.dialog
        a, b = _make_2d_snapshot(), _make_2d_snapshot()
        a.source_page_id, b.source_page_id = "a", "b"
        a.payload.update(automatic_labels=("title", "ylabel"), ylabel="Energy (eV)")
        a.restored_publication = publication_record(
            resolve_style("2d", "2d_boxed"), {"xlabel_text": "", "panel_label": "原文"},
            OutputOptions(language="zh"),
        )
        before = self.window.settings.allKeys()
        with patch.object(dialog, "_regenerate_previews"):
            dialog._adopt_snapshot(a)
            self.assertEqual(dialog.combo_language.currentData(), "zh")
            self.assertEqual(dialog.edit_axis_y.text(), "能量 (eV)")
            self.assertEqual(dialog.edit_title.text(), "X-积分 (40~60)")
            keys = [dialog._preview_key("2d_boxed", dpi) for dpi in (80, 150)]
            dialog._big_ready = True
            dialog.combo_language.setCurrentIndex(dialog.combo_language.findData("de"))
            self.assertFalse(dialog._big_ready)
            self.assertEqual(dialog.edit_axis_y.text(), "Energie (eV)")
            self.assertEqual(dialog.edit_axis_x.text(), "")
            self.assertEqual(dialog._draft_overrides, {"xlabel_text": "", "panel_label": "原文"})
            for key, dpi in zip(keys, (80, 150)):
                self.assertNotEqual(key, dialog._preview_key("2d_boxed", dpi))
            dialog.combo_language.setCurrentIndex(dialog.combo_language.findData("en"))
            self.assertEqual(dialog._collect_output_options().language, "en")
            dialog.edit_title.setText("人工标注 A")
            self.assertEqual(publication_language(), "de")
            dialog._adopt_snapshot(b)
            self.assertEqual(dialog.combo_language.currentData(), "de")
            self.assertNotEqual(dialog.edit_title.text(), "人工标注 A")
            dialog._adopt_snapshot(a)
            self.assertEqual(dialog.combo_language.currentData(), "en")
            self.assertEqual(dialog.edit_title.text(), "人工标注 A")
            self.assertEqual(dialog.edit_axis_x.text(), "")
            self.assertEqual(a.restored_publication["language"], "zh")
            self.assertEqual(self.window.settings.allKeys(), before)

    def test_legacy_recipe_uses_english_for_missing_annotations_only(self):
        self.addCleanup(set_publication_language, publication_language())
        set_publication_language("de")
        snapshot = _make_2d_snapshot()
        snapshot.restored_publication = publication_record(
            resolve_style("2d", "2d_boxed"), {"title_text": "已保存标题", "ylabel_text": ""},
            OutputOptions(),
        )
        snapshot.restored_publication.pop("language")
        with patch.object(self.dialog, "_regenerate_previews"):
            self.dialog._adopt_snapshot(snapshot)
        self.assertEqual(self.dialog.combo_language.currentData(), "en")
        self.assertEqual(self.dialog.edit_title.text(), "已保存标题")
        self.assertEqual(self.dialog.edit_axis_y.text(), "")
        self.assertEqual(publication_language(), "de")

    def test_unchecking_exports_picture_without_a_recipe(self):
        dialog = self.dialog
        dialog.snapshot = _make_2d_snapshot()
        dialog._draft_style_id = "2d_boxed"
        dialog._draft_overrides = {}
        dialog._big_ready = dialog._editor_valid = True
        dialog.cards = {"2d_boxed": Mock()}
        dialog._load_output_options_ui()
        dialog.chk_view_recipe.setChecked(False)
        dialog.sanitize_save_path = lambda path, _: path
        dialog.update_screenshot_tooltip = Mock()
        dialog.show_message = Mock()
        dialog.toast_success = Mock()
        output = str(Path(self.temp.name) / "picture.png")
        with patch("bandscope.builtin.export.publication_dialog.QFileDialog.getSaveFileName", return_value=(output, "PNG (*.png)")), \
             patch("bandscope.builtin.export.publication_dialog.render_and_save") as render, \
             patch("bandscope.builtin.export.publication_dialog.export_pair") as pair:
            dialog._on_export()
        render.assert_called_once()
        pair.assert_not_called()
        dialog.show_message.assert_not_called()

    @staticmethod
    def _schema8_recipe():
        from bandscope.core.view_recipe import FORMAT

        return {
            "format": FORMAT,
            "schema_version": 8,
            "app_version": "2.0.0",
            "pages": [{
                "page_id": "p1", "parent_page_id": None,
                "page_kind": "builtin:generic_map2d",
                "owner_plugin_id": "builtin.spectral_analysis",
                "plugin_version": "2.0.0", "plugin_schema_version": 1,
                "title": "X轴积分", "display_state": {},
                "payload": {"map": {}}, "provenance": {"source_id": "src"},
            }],
            "sources": [{"source_id": "src", "sha256": "0" * 64, "size": 1, "layout": {}}],
            "views": [],
            "extra": {"target_page_id": "p1"},
        }

    def _prepare_checked_dialog(self, recipe=True):
        from tests.support.publication import _make_2d_snapshot

        dialog = self.dialog
        snapshot = _make_2d_snapshot()
        snapshot.view_recipe = self._schema8_recipe() if recipe else None
        dialog.snapshot = snapshot
        dialog._draft_style_id = "2d_boxed"
        dialog._draft_overrides = {}
        dialog._committed_overrides = {"2d_boxed": {}}
        dialog._big_ready = dialog._editor_valid = True
        dialog.cards = {"2d_boxed": Mock()}
        dialog._load_output_options_ui()
        dialog.chk_view_recipe.setChecked(True)
        dialog.sanitize_save_path = lambda path, _: path
        dialog.update_screenshot_tooltip = Mock()
        dialog.show_message = Mock()
        dialog.toast_success = Mock()
        return dialog

    @staticmethod
    def _fake_render(_snapshot, _style, _overrides, _options, path, **kwargs):
        Path(path).write_bytes(b"NEW-PNG")

    def test_default_checked_exports_picture_and_recipe_as_a_pair(self):
        dialog = self._prepare_checked_dialog()
        output = Path(self.temp.name) / "pair.png"
        with patch(
            "bandscope.builtin.export.publication_dialog.QFileDialog.getSaveFileName",
            return_value=(str(output), "PNG (*.png)"),
        ), patch(
            "bandscope.builtin.export.publication_dialog.render_and_save",
            side_effect=self._fake_render,
        ):
            dialog._on_export()
        from bandscope.core.view_recipe import sidecar_path

        self.assertEqual(output.read_bytes(), b"NEW-PNG")
        sidecar = Path(sidecar_path(str(output)))
        self.assertTrue(sidecar.is_file())
        from bandscope.core.view_recipe import ViewRecipeDocument

        reopened = ViewRecipeDocument.load(str(sidecar))
        document = reopened.data
        self.assertEqual(document["schema_version"], 8)
        self.assertEqual(document["image_filename"], "pair.png")
        self.assertEqual(document["publication"]["style_id"], "2d_boxed")
        self.assertEqual(document["pages"][0]["page_id"], "p1")
        self.assertEqual(document["extra"]["target_page_id"], "p1")
        dialog.show_message.assert_not_called()
        dialog.toast_success.assert_called_once()

    def test_default_checked_render_failure_keeps_old_files_and_writes_nothing(self):
        dialog = self._prepare_checked_dialog()
        from bandscope.core.view_recipe import sidecar_path

        output = Path(self.temp.name) / "fail.png"
        sidecar = Path(sidecar_path(str(output)))
        with patch(
            "bandscope.builtin.export.publication_dialog.QFileDialog.getSaveFileName",
            return_value=(str(output), "PNG (*.png)"),
        ), patch(
            "bandscope.builtin.export.publication_dialog.render_and_save",
            side_effect=ValueError("render boom"),
        ):
            dialog._on_export()
        self.assertFalse(output.exists())
        self.assertFalse(sidecar.exists())
        self.assertEqual(dialog._committed_overrides["2d_boxed"], {})
        dialog.show_message.assert_called_once()
        dialog.toast_success.assert_not_called()

        # 已存在旧图与旧复现文件：失败时都保持原样
        output.write_bytes(b"OLD-PNG")
        sidecar.write_bytes(b"OLD-JSON")
        with patch(
            "bandscope.builtin.export.publication_dialog.QFileDialog.getSaveFileName",
            return_value=(str(output), "PNG (*.png)"),
        ), patch(
            "bandscope.builtin.export.publication_dialog.QMessageBox.question",
            return_value=QMessageBox.Yes,
        ), patch(
            "bandscope.builtin.export.publication_dialog.render_and_save",
            side_effect=ValueError("render boom"),
        ):
            dialog._on_export()
        self.assertEqual(output.read_bytes(), b"OLD-PNG")
        self.assertEqual(sidecar.read_bytes(), b"OLD-JSON")

    def test_default_checked_second_replace_failure_rolls_back_both_old_files(self):
        from bandscope.core.view_recipe import sidecar_path

        dialog = self._prepare_checked_dialog()
        output = Path(self.temp.name) / "rollback.png"
        sidecar = Path(sidecar_path(str(output)))
        output.write_bytes(b"OLD-PNG")
        sidecar.write_bytes(b"OLD-JSON")
        replace = os.replace

        def fail_sidecar_replace(src, dst):
            if (
                Path(dst).resolve() == sidecar.resolve()
                and Path(src).name.startswith(".bandscope-")
                and not Path(src).name.startswith(".bandscope-backup-")
            ):
                raise PermissionError("locked sidecar")
            return replace(src, dst)

        with patch(
            "bandscope.builtin.export.publication_dialog.QFileDialog.getSaveFileName",
            return_value=(str(output), "PNG (*.png)"),
        ), patch(
            "bandscope.builtin.export.publication_dialog.QMessageBox.question",
            return_value=QMessageBox.Yes,
        ), patch(
            "bandscope.builtin.export.publication_dialog.render_and_save",
            side_effect=self._fake_render,
        ), patch(
            "bandscope.exporting.recipe_export.os.replace",
            side_effect=fail_sidecar_replace,
        ):
            dialog._on_export()
        self.assertEqual(output.read_bytes(), b"OLD-PNG")
        self.assertEqual(sidecar.read_bytes(), b"OLD-JSON")
        self.assertEqual(dialog._committed_overrides["2d_boxed"], {})
        dialog.show_message.assert_called_once()
        dialog.toast_success.assert_not_called()

