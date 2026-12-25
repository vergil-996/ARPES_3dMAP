"""真实 Qt 编辑器与截图面板的批量编辑、草稿、页面记忆及提交边界。"""
import copy
import unittest
from unittest.mock import patch

from PyQt5.QtCore import Qt, QItemSelectionModel
from PyQt5.QtGui import QPixmap
from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.exporting.curve_presentation import load_presentation, save_presets
from bandscope.builtin.export.publication_dialog import (
    CARD_DPI, LARGE_DPI, PublicationExportDialog, _PreviewTask,
)
from bandscope.exporting.publication_models import OutputOptions, load_output_options, save_output_options
from tests.support.publication import _make_1d_comparison_snapshot, _make_2d_snapshot, MemoryPublicationSettings


class CurveStyleUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = QWidget()
        self.window.settings = MemoryPublicationSettings()
        self.dialog = PublicationExportDialog(self.window, settings=self.window.settings)
        self.dialog._regenerate_previews = lambda: None
        self.snapshot = _make_1d_comparison_snapshot()
        for index, curve in enumerate(self.snapshot.payload["curves"]):
            curve.update(curve_id=f"curve-{index}", label="同名")
        self.dialog._adopt_snapshot(self.snapshot)
        self.editor = self.dialog.curve_editor

    def tearDown(self):
        self.dialog.close()
        self.dialog._pool.waitForDone(5000)
        self.dialog.deleteLater()
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def select(self, *rows):
        model = self.editor.table.selectionModel()
        model.clearSelection()
        for row in rows:
            model.select(self.editor.table.model().index(row, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)

    def open_view(self):
        self.snapshot.payload["curve_view"] = {
            "xlim": [-0.125, 0.61], "ylim": [0.3, 0.92], "width_over_height": 1.8,
            "x_reverse": True, "y_reverse": False,
        }
        self.dialog._adopt_snapshot(self.snapshot)
        return self.dialog.combo_curve_range

    def test_view_full_custom_and_back_do_not_modify_the_frozen_view(self):
        mode = self.open_view()
        frozen = copy.deepcopy(self.snapshot.payload["curve_view"])
        x = self.editor.fields["figure", "xlim"][0]
        self.assertEqual(mode.currentData(), "current")
        self.assertTrue(x.isReadOnly())
        self.assertTrue(self.editor.output_presentation().figure["x_reverse"])
        current_key = self.dialog._preview_key("1d_open", LARGE_DPI)
        mode.setCurrentIndex(mode.findData("full"))
        self.assertNotIn("xlim", self.editor.output_presentation().figure)
        self.assertNotIn("ylim", self.editor.output_presentation().figure)
        self.assertNotEqual(self.dialog._preview_key("1d_open", LARGE_DPI), current_key)
        mode.setCurrentIndex(mode.findData("custom"))
        self.assertFalse(x.isReadOnly())
        x.setText("0.05,0.4")
        x.editingFinished.emit()
        self.assertEqual(self.editor.output_presentation().figure["xlim"], [0.05, 0.4])
        self.assertEqual(self.editor.output_presentation().figure["ylim"], frozen["ylim"])
        mode.setCurrentIndex(mode.findData("current"))
        self.assertEqual(self.dialog._preview_key("1d_open", LARGE_DPI), current_key)
        self.assertEqual(self.snapshot.payload["curve_view"], frozen)
        self.editor.undo()
        self.assertEqual(mode.currentData(), "custom")
        self.assertEqual(self.editor.output_presentation().figure["xlim"], [0.05, 0.4])
        x.setText("2,1")
        x.editingFinished.emit()
        self.assertFalse(self.dialog._editor_valid)
        mode.setCurrentIndex(mode.findData("current"))
        self.assertTrue(self.dialog._editor_valid)
        self.assertEqual(self.editor.output_presentation().figure["xlim"], frozen["xlim"])

    def test_update_replaces_old_limits_without_discarding_styles(self):
        mode = self.open_view()
        mode.setCurrentIndex(mode.findData("custom"))
        self.editor._field_changed("figure", "xlim", [0.01, 0.1])
        self.editor._field_changed("figure", "title_size", 13)
        new = copy.deepcopy(self.snapshot)
        new.snapshot_id = "after-pan"
        new.payload["curve_view"]["xlim"] = [0.2, 0.9]
        with patch.object(self.dialog, "_capture_snapshot", return_value=new):
            self.dialog._on_update_preview()
        self.assertEqual(mode.currentData(), "current")
        self.assertEqual(self.editor.output_presentation().figure["xlim"], [0.2, 0.9])
        self.assertEqual(self.editor.output_presentation().figure["title_size"], 13)
        self.assertFalse(self.editor.btn_undo.isEnabled())
        mode.setCurrentIndex(mode.findData("custom"))
        self.assertEqual(self.editor.output_presentation().figure["xlim"], [0.2, 0.9])
        self.dialog._adopt_snapshot(_make_2d_snapshot())
        self.assertTrue(self.editor.range_panel.isHidden())
        self.assertFalse(self.dialog.settings_tabs.isTabVisible(1))
        self.assertFalse(self.dialog.spin_height.isHidden())

    def test_thumbnail_error_is_local_and_stale_errors_are_ignored(self):
        self.open_view()
        dialog = self.dialog
        revision = dialog._preview_revision
        main = dialog._preview_key("1d_open", LARGE_DPI)
        dialog._set_big_preview(QPixmap(100, 80))
        dialog._big_ready = True
        dialog._sync_export_button()
        dialog.status_label.setText("预览就绪")
        for style in dialog.cards:
            key = dialog._preview_key(style, CARD_DPI)
            dialog._on_preview_failed(key, revision, "图例越界")
            self.assertIn("图例越界", dialog.cards[style].toolTip())
        dialog._on_preview_failed(main, revision - 1, "过期任务")
        self.assertEqual(dialog.status_label.text(), "预览就绪")
        self.assertTrue(dialog.btn_export.isEnabled())
        self.assertIsNotNone(dialog._big_pixmap)
        dialog._on_preview_failed(main, revision, "画布太小")
        self.assertIn("画布太小", dialog.status_label.text())
        self.assertFalse(dialog.btn_export.isEnabled())
        dialog._refresh_big_preview()
        self.assertIsNone(dialog._big_pixmap)
        self.assertIn("无法预览", dialog.preview_label.text())
        task = _PreviewTask(main, revision, self.snapshot, dialog._current_style(),
                            dialog._draft_overrides, dialog._collect_output_options(), LARGE_DPI,
                            self.editor.output_presentation())
        task.signals.done.connect(dialog._on_preview_done)
        task.run()
        self.assertTrue(dialog.btn_export.isEnabled())
        self.assertIn("预览就绪", dialog.status_label.text())

    def test_rendered_height_and_frozen_ranges_reach_export_without_changing_global_height(self):
        dialog = self.dialog
        save_output_options(dialog.settings, OutputOptions(width_mm=183, height_mm=96))
        self.open_view()
        self.assertTrue(dialog.spin_height.isHidden())
        dialog.combo_width.setCurrentIndex(0)
        self.assertEqual(load_output_options(dialog.settings).height_mm, 96)
        dialog._debounce.stop()
        style = dialog._current_style()
        key = dialog._preview_key(style.style_id, LARGE_DPI)
        task = _PreviewTask(key, dialog._preview_revision, self.snapshot, style,
                            dialog._draft_overrides, dialog._collect_output_options(), LARGE_DPI,
                            self.editor.output_presentation())
        task.signals.done.connect(dialog._on_preview_done)
        task.signals.failed.connect(dialog._on_preview_failed)
        task.run()
        self.assertTrue(dialog.btn_export.isEnabled(), dialog.status_label.text())
        self.assertIn("自动", dialog.auto_height_label.text())
        self.assertNotEqual(dialog._curve_height_mm, 96)
        self.assertEqual(key, dialog._preview_key(style.style_id, LARGE_DPI))
        dialog.chk_view_recipe.setChecked(True)
        with patch("bandscope.builtin.export.publication_dialog.QFileDialog.getSaveFileName",
                   return_value=("output.png", "PNG (*.png)")), \
             patch("bandscope.builtin.export.publication_dialog.export_pair") as pair:
            dialog._on_export()
        self.assertEqual(pair.call_args.args[3].height_mm, dialog._curve_height_mm)
        self.assertEqual(pair.call_args.kwargs["presentation"].figure["xlim"], [-0.125, 0.61])
        self.assertEqual(load_output_options(dialog.settings).height_mm, 96)
        self.assertEqual(load_output_options(dialog.settings).width_mm, 89)

    def test_batch_edit_is_one_undo_and_only_changes_requested_field(self):
        self.select(0, 1)
        spin = self.editor.fields["curve", "linewidth"][0]
        spin.setValue(2.3)
        self.assertEqual(self.dialog.presentation.curves, {"curve-0": {"linewidth": 2.3}, "curve-1": {"linewidth": 2.3}})
        self.editor.undo()
        self.assertEqual(self.dialog.presentation.curves, {})
        self.editor.redo()
        self.assertEqual(self.dialog.presentation.curves["curve-1"]["linewidth"], 2.3)

    def test_reorder_visibility_and_labels_remain_independent(self):
        self.select(0)
        edit = self.editor.fields["curve", "label"][0]
        edit.setText("基准新名")
        edit.editingFinished.emit()
        self.editor._move(1)
        self.assertEqual(self.dialog.presentation.order, ["curve-1", "curve-0"])
        self.assertEqual(self.editor.table.item(1, 0).data(Qt.UserRole), "curve-0")
        self.editor.table.item(1, 0).setCheckState(Qt.Unchecked)
        self.assertFalse(self.dialog.presentation.curves["curve-0"]["visible"])
        self.assertEqual(self.dialog.presentation.curves["curve-0"]["label"], "基准新名")

    def test_mixed_fields_and_unchanged_blur_do_not_create_overrides(self):
        self.dialog.presentation.curves = {"curve-0": {"linewidth": 2, "color": "#123456"},
                                          "curve-1": {"linewidth": 3, "color": "#654321"}}
        self.editor.set_snapshot(self.snapshot, self.dialog.presentation, self.dialog._current_style())
        self.select(0, 1)
        spin = self.editor.fields["curve", "linewidth"][0]
        self.assertEqual(spin.text(), "混合")
        color = self.editor.fields["curve", "color"][0]
        before = copy.deepcopy(self.dialog.presentation.curves)
        color.editingFinished.emit()
        self.assertEqual(self.dialog.presentation.curves, before)
        self.assertTrue(self.dialog._editor_valid)

    def test_template_switch_and_same_page_refresh_preserve_drafts(self):
        self.dialog.edit_title.setText("自定义标题")
        self.editor.fields["curve", "linewidth"][0].setValue(2)
        self.dialog._on_card_clicked("1d_boxed")
        self.dialog._on_card_clicked("1d_open")
        self.assertEqual(self.dialog.edit_title.text(), "自定义标题")
        self.assertEqual(self.dialog.presentation.curves["curve-0"]["linewidth"], 2)
        refreshed = copy.deepcopy(self.snapshot)
        refreshed.snapshot_id = "fresh"
        refreshed.payload["curves"].reverse()
        self.dialog._adopt_snapshot(refreshed)
        self.assertEqual(self.dialog.presentation.curves["curve-0"]["linewidth"], 2)
        self.assertEqual(self.dialog.edit_title.text(), "自定义标题")

    def test_close_reopen_and_another_page_do_not_share_curve_overrides(self):
        self.editor.fields["curve", "linewidth"][0].setValue(2)
        self.dialog.reject()
        self.dialog._adopt_snapshot(self.snapshot)
        self.assertEqual(self.dialog.presentation.curves["curve-0"]["linewidth"], 2)
        other = copy.deepcopy(self.snapshot)
        other.source_page_id = "another-page"
        self.dialog._adopt_snapshot(other)
        self.assertEqual(self.dialog.presentation.curves, {})
        self.dialog._adopt_snapshot(self.snapshot)
        self.assertEqual(self.dialog.presentation.curves["curve-0"]["linewidth"], 2)

    def test_undo_and_redo_include_title_and_template(self):
        self.dialog.edit_title.setText("new title")
        self.editor.undo()
        self.assertNotIn("title_text", self.dialog._draft_overrides)
        self.editor.redo()
        self.assertEqual(self.dialog.edit_title.text(), "new title")
        self.dialog._on_card_clicked("1d_boxed")
        self.editor.undo()
        self.assertEqual(self.dialog._draft_style_id, "1d_open")
        self.assertEqual(self.dialog.edit_title.text(), "new title")

    def test_invalid_ranges_block_export_and_survive_unrelated_edits(self):
        self.dialog._big_ready = True
        edit = self.editor.fields["figure", "xlim"][0]
        edit.setText("2, 1")
        edit.editingFinished.emit()
        self.assertFalse(self.dialog._editor_valid)
        self.assertFalse(self.dialog.btn_export.isEnabled())
        self.editor.fields["curve", "linewidth"][0].setValue(2)
        self.assertEqual(edit.text(), "2, 1")
        edit.setText("-1, 1")
        edit.editingFinished.emit()
        self.assertTrue(self.dialog._editor_valid)
        self.assertEqual(self.dialog.presentation.figure["xlim"], [-1, 1])
        edit.clear()
        edit.editingFinished.emit()
        self.assertNotIn("xlim", self.dialog.presentation.figure)

    def test_preview_signature_and_revision_change_before_debounce(self):
        old_key = self.dialog._preview_key("1d_open", 150)
        revision = self.dialog._preview_revision
        self.dialog._big_ready = True
        self.editor.fields["curve", "linewidth"][0].setValue(2)
        self.assertNotEqual(old_key, self.dialog._preview_key("1d_open", 150))
        self.assertGreater(self.dialog._preview_revision, revision)
        self.assertFalse(self.dialog._big_ready)
        self.assertFalse(self.dialog.btn_export.isEnabled())

    def test_common_controls_return_to_2d_and_back_without_losing_connections(self):
        self.assertGreaterEqual(self.editor.common_form.indexOf(self.dialog.edit_title), 0)
        self.dialog._adopt_snapshot(_make_2d_snapshot())
        self.assertGreaterEqual(self.dialog.title_row.indexOf(self.dialog.edit_title), 0)
        self.dialog.edit_title.setText("2d title")
        self.assertEqual(self.dialog._draft_overrides["title_text"], "2d title")
        self.dialog._adopt_snapshot(self.snapshot)
        self.dialog.edit_title.setText("1d title")
        self.assertEqual(self.dialog._draft_overrides["title_text"], "1d title")

    def test_reset_all_keeps_output_options_and_can_be_undone(self):
        self.dialog.combo_width.setCurrentIndex(1)
        self.dialog.edit_title.setText("changed")
        self.editor.fields["curve", "linewidth"][0].setValue(2)
        self.editor.reset_all()
        self.assertEqual(self.dialog.presentation.curves, {})
        self.assertEqual(self.dialog._draft_overrides, {})
        self.assertEqual(self.dialog._collect_output_options().width_mm, 183)
        self.editor.undo()
        self.assertEqual(self.dialog.presentation.curves["curve-0"]["linewidth"], 2)
        self.assertEqual(self.dialog.edit_title.text(), "changed")

    def test_cancelled_or_failed_export_does_not_commit_general_style(self):
        # This isolated style fixture has no NPZ origin; exercise picture-only
        # rendering here. Recipe pairs have their own real-source tests.
        self.dialog.chk_view_recipe.setChecked(False)
        self.editor.fields["figure", "title_size"][0].setValue(12)
        self.dialog._big_ready = True
        with patch("bandscope.builtin.export.publication_dialog.QFileDialog.getSaveFileName", return_value=("", "")):
            self.dialog._on_export()
        self.assertEqual(load_presentation(self.window.settings, "1d_open").figure, {})
        with patch("bandscope.builtin.export.publication_dialog.QFileDialog.getSaveFileName", return_value=("figure.png", "PNG (*.png)")), \
             patch("bandscope.builtin.export.publication_dialog.render_and_save", side_effect=OSError("save failed")):
            self.dialog._on_export()
        self.assertEqual(load_presentation(self.window.settings, "1d_open").figure, {})

    def test_successful_export_commits_only_general_style(self):
        self.dialog.chk_view_recipe.setChecked(False)
        self.editor.fields["figure", "title_size"][0].setValue(12)
        self.editor.fields["curve", "label"][0].setText("scientific label")
        self.editor.fields["curve", "label"][0].editingFinished.emit()
        self.dialog._big_ready = True
        with patch("bandscope.builtin.export.publication_dialog.QFileDialog.getSaveFileName", return_value=("figure.png", "PNG (*.png)")), \
             patch("bandscope.builtin.export.publication_dialog.render_and_save") as renderer:
            self.dialog._on_export()
        committed = load_presentation(self.window.settings, "1d_open")
        self.assertEqual(committed.figure["title_size"], 12)
        self.assertEqual(committed.curves, {})
        self.assertEqual(renderer.call_args.kwargs["presentation"].curves["curve-0"]["label"], "scientific label")

    def test_preset_applies_as_one_undo_keeps_scientific_content(self):
        self.dialog.edit_title.setText("scientific title")
        self.editor._field_changed("figure", "xlim", [-1, 1])
        self.editor._field_changed("curve", "label", "scientific curve")
        presets = {"paper": {"style_id": "1d_boxed", "overrides": {"font_english": "Arial"},
                             "presentation": {"defaults": {"linewidth": 2}, "figure": {"title_size": 12}}}}
        save_presets(self.window.settings, presets)
        self.editor._reload_presets()
        self.editor._apply_preset()
        self.assertEqual(self.dialog._draft_style_id, "1d_boxed")
        self.assertEqual(self.dialog.edit_title.text(), "scientific title")
        self.assertEqual(self.dialog.presentation.figure["xlim"], [-1, 1])
        self.assertEqual(self.dialog.presentation.curves["curve-0"]["label"], "scientific curve")
        self.editor.undo()
        self.assertEqual(self.dialog._draft_style_id, "1d_open")
        self.assertEqual(self.dialog.presentation.defaults, {})

    def test_annotations_invalid_values_block_export_and_removal_recovers(self):
        self.editor._add_annotation()
        self.editor.annotation_fields["x"][0].setText("nan")
        self.editor._annotation_changed()
        self.assertFalse(self.dialog._editor_valid)
        self.editor._remove_annotation()
        self.assertTrue(self.dialog._editor_valid)

    def test_page_close_or_new_data_removes_memory_and_prevents_readding(self):
        self.editor.fields["curve", "linewidth"][0].setValue(2)
        self.assertIn(self.snapshot.source_page_id, self.dialog.session.pages)
        self.dialog.forget_page(self.snapshot.source_page_id)
        self.assertEqual(self.dialog.session.pages, {})
        self.dialog._adopt_snapshot(self.snapshot)
        self.assertEqual(self.dialog.presentation.curves, {})
        self.dialog.clear_session()
        self.dialog.close()
        self.assertEqual(self.dialog.session.pages, {})
