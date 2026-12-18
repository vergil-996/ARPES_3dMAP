# -*- coding: utf-8 -*-
"""Phase 6 flow 5: publication export, data readback, recipes, migration and placeholder restore."""
from __future__ import annotations

import copy
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtGui import QImage
from PyQt5.QtWidgets import QApplication, QMessageBox

from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_EXPORT,
    CORE_PERSISTENCE,
    CORE_SHELL,
    CORE_WORKSPACE,
)
from bandscope.core.display_style import new_display_style
from bandscope.core.view_recipe import ViewRecipeDocument, plain, sidecar_path, state_digest
from tests.support.environment import requires_opengl
from tests.integration._parity_flow_support import (
    REPO_ROOT,
    boot_flow_runtime,
    ensure_app,
    find_widget,
    load_source_via_command,
    make_home,
    max_abs_diff,
    page_view,
    process_events,
    show_window,
    synthetic_4d,
    wait_until,
    wait_view_snapshot,
)
from tests.plugins._official_support import activate_plugin_dir
from tests.support.view_recipe import recipe_document, synthetic_npz


class Flow5PublicationRecipeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-flow5-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None
        self._runtimes = []

    def tearDown(self):
        for runtime in self._runtimes:
            try:
                runtime.shutdown()
            except Exception:
                pass
        self._runtimes = []
        self.runtime = None
        process_events(self.app, rounds=5)
        self._tmp.cleanup()

    def boot(self, *, show: bool = False, name: str = "runtime", external_roots=()):
        runtime, receipt = boot_flow_runtime(
            self.tmp_root, name=name, external_roots=external_roots
        )
        self.assertTrue(receipt.ok, receipt.to_dict())
        self._runtimes.append(runtime)
        self.runtime = runtime
        window = show_window(runtime) if show else None
        shell = runtime.services.lookup(CORE_SHELL)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)
        export = runtime.services.lookup(CORE_EXPORT)
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        return runtime, window, shell, workspace, data, canvas, export, persistence

    # ------------------------------------------------------------------ 5a
    @requires_opengl
    def test_export_entries_publication_freeze_switch_update_and_pair_rollback(self):
        # 出版对话框会做真实 3D 预览与导出渲染（publication_renderers 用
        # pv.Plotter(off_screen=True) + render()/screenshot()）；没有可用 OpenGL 的
        # 机器上 VTK 会以访问违例带走整个测试进程，按既有做法整条跳过。
        runtime, window, shell, workspace, data, canvas, export, _persistence = self.boot(show=True)
        fixture = synthetic_4d(self.tmp_root / "publication_4d.npz")
        source_id = load_source_via_command(runtime, fixture["path"], display_name="出版源")
        home = workspace.active_page()
        wait_view_snapshot(canvas, home.page_id, timeout=15.0, app=self.app)
        slicing = runtime.active_instance("builtin.slicing").plugin.runtime
        slice_receipt = slicing.create_axis_slice((2,), source_page=home)[0]
        self.assertTrue(slice_receipt.ok, slice_receipt.message)
        page_a = workspace.get_page(slice_receipt.page_id)
        wait_view_snapshot(canvas, page_a.page_id, timeout=15.0, app=self.app)
        page_b_receipt = workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 1},
            title="第二页", open_view=True, activate=False,
        )
        self.assertTrue(page_b_receipt.ok, page_b_receipt.message)
        page_b = workspace.get_page(page_b_receipt.page_id)
        self.assertTrue(workspace.activate_page(page_a.page_id).ok)
        self.assertTrue(workspace.rename_page(page_a.page_id, "冻结页甲").ok)
        state = runtime.services.lookup("builtin.display_controls.state")
        state.set_levels(page_a.page_id, 10.0, 40.0, 90.0, quality="exact", display_only=True)
        state.set_colormap(page_a.page_id, "viridis", quality="exact", display_only=True)
        process_events(self.app, rounds=4)

        # top-bar export button opens the publication dialog for the active page
        top_button = find_widget("export_toolbar_button")
        self.assertIsNotNone(top_button)
        self.assertEqual(top_button.text(), "导出")
        self.assertIsNone(top_button.menu())
        self.assertIn("冻结当前视图", top_button.toolTip())
        top_button.click()
        dialog = getattr(top_button, "_publication_dialog", None)
        self.assertIsNotNone(dialog)
        self.addCleanup(self._close_dialog, dialog)
        self.assertEqual(dialog.snapshot.source_page_id, page_a.page_id)
        self.assertEqual(dialog.snapshot.view_family, "2d")
        self.assertEqual(dialog.snapshot.source_page_title, "冻结页甲")
        self.assertTrue(
            wait_until(lambda: bool(dialog._big_ready), timeout=40.0, app=self.app),
            "publication preview did not finish",
        )
        self.assertTrue(
            wait_until(
                lambda: getattr(dialog, "_big_pixmap", None) is not None
                and not dialog._big_pixmap.isNull(),
                timeout=10.0,
                app=self.app,
            )
        )
        preview_snapshot = dialog.snapshot

        # floating toolbar export remains per-page data export
        host = window.slot_host("canvas.floating_toolbar")
        export_widgets = host.widgets_for_item("builtin.export:floating_export")
        self.assertTrue(export_widgets)
        floating = export_widgets[0]
        self.assertEqual(floating.objectName(), "tool_export_button")
        menu = floating.menu()
        self.assertIsNotNone(menu)
        menu.aboutToShow.emit()
        labels = [action.text() for action in menu.actions()]
        for fmt in export.list_formats(page_a.page_id):
            self.assertIn(f"导出为 {fmt.upper()}…", labels)
        self.assertIn("导出为 NPZ…", labels)

        # freeze A, switch active page to B, then export: preview/file/recipe all use A
        self.assertTrue(workspace.activate_page(page_b.page_id).ok)
        process_events(self.app, rounds=4)
        self.assertEqual(workspace.active_page().page_id, page_b.page_id)
        first_output = self.tmp_root / "frozen_a.png"
        with mock.patch(
            "bandscope.builtin.export.publication_dialog.QFileDialog.getSaveFileName",
            return_value=(str(first_output), "PNG (*.png)"),
        ), mock.patch.object(dialog, "show_message") as show_message, mock.patch.object(
            dialog, "toast_success"
        ) as toast:
            dialog._on_export()
        self.assertFalse(show_message.called, show_message.call_args_list)
        self.assertTrue(toast.called)
        self.assertTrue(first_output.is_file())
        image = QImage(str(first_output))
        self.assertFalse(image.isNull())
        self.assertGreater(image.width(), 100)
        first_recipe_path = Path(sidecar_path(str(first_output)))
        self.assertTrue(first_recipe_path.is_file())
        reopened = ViewRecipeDocument.load(str(first_recipe_path))
        recipe_a = reopened.data
        self.assertEqual(recipe_a["schema_version"], 8)
        self.assertEqual(recipe_a["image_filename"], first_output.name)
        self.assertEqual(recipe_a["extra"]["target_page_id"], page_a.page_id)
        self.assertEqual(recipe_a["publication"]["style_id"], dialog._current_style().style_id)
        page_ids = {page["page_id"] for page in recipe_a["pages"]}
        self.assertIn(page_a.page_id, page_ids)
        self.assertNotIn(page_b.page_id, page_ids)
        self.assertEqual(preview_snapshot.source_page_id, page_a.page_id)
        # only the necessary source dependency is embedded
        self.assertEqual(len(recipe_a["sources"]), 1)
        for source in recipe_a["sources"]:
            self.assertNotIn("path", source)
            self.assertNotIn("file_path", source)
        # recipe satisfies its own state digest
        from bandscope.builtin.persistence.codec import schema8_state_digest

        self.assertEqual(schema8_state_digest(recipe_a), recipe_a["state_digest"])

        # update preview while B is active, then export again: snapshot/file/recipe all switch to B
        dialog._on_update_preview()
        self.assertEqual(dialog.snapshot.source_page_id, page_b.page_id)
        self.assertTrue(
            wait_until(lambda: bool(dialog._big_ready), timeout=40.0, app=self.app)
        )
        second_output = self.tmp_root / "updated_b.png"
        with mock.patch(
            "bandscope.builtin.export.publication_dialog.QFileDialog.getSaveFileName",
            return_value=(str(second_output), "PNG (*.png)"),
        ), mock.patch.object(dialog, "show_message"), mock.patch.object(dialog, "toast_success"):
            dialog._on_export()
        self.assertTrue(second_output.is_file())
        second_recipe_path = Path(sidecar_path(str(second_output)))
        recipe_b = ViewRecipeDocument.load(str(second_recipe_path)).data
        self.assertEqual(recipe_b["extra"]["target_page_id"], page_b.page_id)
        self.assertEqual(recipe_b["image_filename"], second_output.name)
        self.assertNotIn(page_a.page_id, {page["page_id"] for page in recipe_b["pages"]})
        self.assertTrue(first_output.is_file())
        self.assertTrue(first_recipe_path.is_file())

        # force the second file of a pair to fail: old files stay intact, no half-written artefacts
        rollback_output = self.tmp_root / "rollback.png"
        rollback_sidecar = Path(sidecar_path(str(rollback_output)))
        rollback_output.write_bytes(b"OLD-PNG")
        rollback_sidecar.write_bytes(b"OLD-JSON")
        replace = os.replace

        def fail_sidecar_replace(src, dst):
            if (
                Path(dst).resolve() == rollback_sidecar.resolve()
                and Path(src).name.startswith(".bandscope-")
                and not Path(src).name.startswith(".bandscope-backup-")
            ):
                raise PermissionError("locked sidecar")
            return replace(src, dst)

        with mock.patch(
            "bandscope.builtin.export.publication_dialog.QFileDialog.getSaveFileName",
            return_value=(str(rollback_output), "PNG (*.png)"),
        ), mock.patch(
            "bandscope.builtin.export.publication_dialog.QMessageBox.question",
            return_value=QMessageBox.Yes,
        ), mock.patch(
            "bandscope.exporting.recipe_export.os.replace", side_effect=fail_sidecar_replace
        ), mock.patch.object(dialog, "show_message") as failure_message, mock.patch.object(
            dialog, "toast_success"
        ) as failure_toast:
            dialog._on_export()
        self.assertEqual(rollback_output.read_bytes(), b"OLD-PNG")
        self.assertEqual(rollback_sidecar.read_bytes(), b"OLD-JSON")
        self.assertTrue(failure_message.called)
        self.assertFalse(failure_toast.called)
        leftovers = [
            name for name in os.listdir(self.tmp_root) if name.startswith(".bandscope-")
        ]
        self.assertEqual(leftovers, [])

    @staticmethod
    def _close_dialog(dialog):
        try:
            dialog.close()
            dialog.deleteLater()
        except Exception:
            pass
        try:
            QApplication.processEvents()
        except Exception:
            pass

    # ------------------------------------------------------------------ 5b
    def test_data_export_readback_and_recipe_relocation(self):
        runtime, _window, shell, workspace, data, canvas, export, persistence = self.boot()
        fixture = synthetic_4d(
            self.tmp_root / "export_source.npz",
            shape=(4, 3, 5, 4),
            energy=[1.6, 0.8, 0.0, -0.8, -1.6],
            time_values=[0.0, 10.0, 25.0, 60.0],
        )
        source_a = load_source_via_command(runtime, fixture["path"], display_name="导出源")
        home = workspace.active_page()
        home_view = page_view(workspace, home.page_id).view_id
        wait_view_snapshot(canvas, home.page_id, timeout=15.0, app=self.app)

        # home cube: NPZ + MAT readback (axis names, values and reversed direction preserved)
        npz_home = self.tmp_root / "home.npz"
        mat_home = self.tmp_root / "home.mat"
        self.assertTrue(export.export_page(home.page_id, "npz", str(npz_home)).ok)
        self.assertTrue(export.export_page(home.page_id, "mat", str(mat_home)).ok)
        with np.load(str(npz_home), allow_pickle=False) as archive:
            self.assertEqual(set(archive.files) >= {"sample", "kx", "ky", "E", "time"}, True)
            np.testing.assert_allclose(archive["sample"], fixture["data"], atol=1e-6)
            np.testing.assert_allclose(archive["kx"], fixture["kx"])
            np.testing.assert_allclose(archive["ky"], fixture["ky"])
            np.testing.assert_allclose(archive["E"], fixture["E"])
            np.testing.assert_allclose(archive["time"], fixture["scan"])
            self.assertGreater(float(archive["E"][0]), float(archive["E"][-1]))
        from scipy.io import loadmat

        loaded_home = loadmat(str(mat_home))
        np.testing.assert_allclose(loaded_home["sample"], fixture["data"], atol=1e-6)
        np.testing.assert_allclose(loaded_home["E"].reshape(-1), fixture["E"])
        np.testing.assert_allclose(loaded_home["time"].reshape(-1), fixture["scan"])

        # axis slice (integrate X -> Y,E axes): read NPZ / MAT / TXT / CSV axis names/values/direction
        slicing = runtime.active_instance("builtin.slicing").plugin.runtime
        slice_receipt = slicing.create_axis_slice((0,), source_page=home)[0]
        self.assertTrue(slice_receipt.ok, slice_receipt.message)
        slice_page = workspace.get_page(slice_receipt.page_id)
        slice_snapshot = wait_view_snapshot(
            canvas, slice_page.page_id, timeout=15.0, app=self.app
        )[0]
        self.assertIsNotNone(slice_snapshot)
        formats = set(export.list_formats(slice_page.page_id))
        self.assertTrue({"npz", "mat", "txt", "csv"} <= formats, formats)
        axis_paths = {}
        for fmt in ("npz", "mat", "txt", "csv"):
            target = self.tmp_root / f"axis_slice.{fmt}"
            receipt = export.export_page(slice_page.page_id, fmt, str(target))
            self.assertTrue(receipt.ok, (fmt, receipt.message))
            axis_paths[fmt] = target
        with np.load(str(axis_paths["npz"]), allow_pickle=False) as archive:
            data_key = next(k for k in ("sample", "intensity") if k in archive.files)
            np.testing.assert_allclose(
                archive[data_key], slice_snapshot.array.T, atol=1e-5
            )
            self.assertEqual(archive["integrated_axis"].tolist(), ["X"])
            np.testing.assert_allclose(archive["ky"], slice_snapshot.axes[0].values)
            np.testing.assert_allclose(archive["E"], slice_snapshot.axes[1].values)
            self.assertGreater(float(archive["E"][0]), float(archive["E"][-1]))
        loaded_axis = loadmat(str(axis_paths["mat"]))
        data_key = next(k for k in ("sample", "intensity") if k in loaded_axis)
        np.testing.assert_allclose(
            loaded_axis[data_key], slice_snapshot.array.T, atol=1e-5
        )
        self.assertEqual(loaded_axis["integrated_axis"].tolist()[0], "X")
        csv_lines = axis_paths["csv"].read_text(encoding="utf-8").splitlines()
        self.assertTrue(csv_lines[0].startswith("ky / E,"), csv_lines[0])
        header = csv_lines[0].split(",")
        np.testing.assert_allclose(
            [float(v) for v in header[1:]], slice_snapshot.axes[1].values, rtol=1e-6
        )
        first_row = csv_lines[1].split(",")
        self.assertAlmostEqual(float(first_row[0]), float(slice_snapshot.axes[0].values[0]), places=5)
        np.testing.assert_allclose(
            [float(v) for v in first_row[1:]],
            slice_snapshot.array.T[0, :],
            rtol=1e-5, atol=1e-5,
        )
        txt_lines = axis_paths["txt"].read_text(encoding="utf-8").splitlines()
        self.assertTrue(txt_lines[0].startswith("# rows = ky (3), columns = E (5)"))
        self.assertTrue(any(line.startswith("# integrated_axis") for line in txt_lines))
        self.assertTrue(any("#" not in line and "\t" in line for line in txt_lines))

        # positive 1D EDC result: NPZ / MAT / TXT / CSV readback of curve + labels/units + direction
        pkx = np.array([-1.0, 1.0])
        pky = np.array([-2.0, 2.0])
        pe = np.array([1.5, 0.5, -0.5, -1.5])
        positive = np.empty((2, 2, 4), dtype=np.float32)
        for x in range(2):
            for y in range(2):
                for e in range(4):
                    positive[x, y, e] = float(8 * (e + 1))
        pfixture = synthetic_4d(
            self.tmp_root / "edc_export_source.npz",
            shape=(2, 2, 4, 2),
            kx=pkx, ky=pky, energy=pe, time_values=[0.0, 5.0],
        )
        np.savez(
            str(pfixture["path"]), sample=np.stack([positive, positive * 2], axis=3),
            kx=pkx, ky=pky, E=pe, time=np.array([0.0, 5.0]),
            axis_order=np.asarray(["X", "Y", "E", "T"]),
            scan_type=np.asarray(["time"]), scan_name=np.asarray(["Delay"]),
            kx_unit=np.asarray(["Å⁻¹"]), ky_unit=np.asarray(["Å⁻¹"]),
            E_unit=np.asarray(["eV"]), time_unit=np.asarray(["fs"]),
        )
        psource = load_source_via_command(runtime, pfixture["path"], display_name="EDC 源")
        phome = workspace.active_page()
        pview = page_view(workspace, phome.page_id).view_id
        from bandscope.core.crop_model import CropSelection

        bounds = []
        for value, (i, j) in zip((pkx, pky, pe), ((0, 1), (0, 1), (0, 3))):
            bounds.extend(sorted((float(value[i]), float(value[j]))))
        sel_cmd = shell.execute_command(
            "builtin.crop_selection:add_selection", view_id=pview
        )
        self.assertTrue(sel_cmd.ok, sel_cmd.message)
        controller = self.runtime.active_instance(
            "builtin.crop_selection"
        ).plugin._manager.selection_controller
        controller.update_selection(
            int(sel_cmd.result["selection_id"]),
            CropSelection("3d", ("X", "Y", "E"), tuple(bounds)),
        )
        spectral = runtime.active_instance("builtin.spectral_analysis").plugin.runtime
        edc_receipt = spectral.create_edc(phome.page_id, open_view=False, activate=False)
        self.assertTrue(edc_receipt.ok, edc_receipt.message)
        edc_page = workspace.get_page(edc_receipt.page_id)
        expected_y = np.array([32.0 * (e + 1) for e in range(4)])
        edc_paths = {}
        for fmt in ("npz", "mat", "txt", "csv"):
            target = self.tmp_root / f"edc.{fmt}"
            receipt = export.export_page(edc_page.page_id, fmt, str(target))
            self.assertTrue(receipt.ok, (fmt, receipt.message))
            edc_paths[fmt] = target
        with np.load(str(edc_paths["npz"]), allow_pickle=False) as archive:
            self.assertIn("intensity", archive.files)
            self.assertIn("E", archive.files)
            np.testing.assert_allclose(archive["E"], pe)
            np.testing.assert_allclose(archive["intensity"], expected_y, atol=1e-5)
            self.assertGreater(float(archive["E"][0]), float(archive["E"][-1]))
            snapshot_1d = export.capture_publication_snapshot(edc_page.page_id)
            self.assertIn("eV", snapshot_1d.payload["xlabel"])
        loaded_edc = loadmat(str(edc_paths["mat"]))
        np.testing.assert_allclose(
            loaded_edc["intensity"].reshape(-1), expected_y, rtol=1e-5, atol=1e-5
        )
        edc_csv = edc_paths["csv"].read_text(encoding="utf-8").splitlines()
        self.assertEqual(edc_csv[0], "E,intensity")
        self.assertEqual(len(edc_csv), 1 + 4)
        np.testing.assert_allclose(
            [float(row.split(",")[1]) for row in edc_csv[1:]], expected_y, atol=1e-5
        )
        edc_txt = edc_paths["txt"].read_text(encoding="utf-8").splitlines()
        self.assertTrue(any(line.startswith("#") for line in edc_txt))
        self.assertTrue(any("\t" in line for line in edc_txt))

        # generic map with explicit axis names/units: NPZ / MAT / TXT / CSV readback
        map_receipt = workspace.create_page(
            "builtin:generic_map2d",
            params={
                "map": {
                    "x": [-1.0, 0.0, 1.0],
                    "y": [1.5, 0.5, -0.5, -1.5],
                    "data": [[1.0, 2.0, 3.0, 4.0], [5.0, 6.0, 7.0, 8.0], [9.0, 10.0, 11.0, 12.0]],
                    "xlabel": "kx", "ylabel": "E",
                    "x_unit": "Å⁻¹", "y_unit": "eV",
                    "value_label": "Intensity", "value_unit": "a.u.",
                }
            },
            title="带单位二维结果", open_view=False, activate=False,
        )
        self.assertTrue(map_receipt.ok, map_receipt.message)
        map_id = str(map_receipt.page_id)
        map_paths = {}
        for fmt in ("npz", "mat", "txt", "csv"):
            target = self.tmp_root / f"named_map.{fmt}"
            receipt = export.export_page(map_id, fmt, str(target))
            self.assertTrue(receipt.ok, (fmt, receipt.message))
            map_paths[fmt] = target
        map_matrix = np.array(
            [[1.0, 2.0, 3.0, 4.0], [5.0, 6.0, 7.0, 8.0], [9.0, 10.0, 11.0, 12.0]]
        )
        with np.load(str(map_paths["npz"]), allow_pickle=False) as archive:
            self.assertEqual(str(archive["xlabel"][0]), "kx")
            self.assertEqual(str(archive["x_unit"][0]), "Å⁻¹")
            self.assertEqual(str(archive["ylabel"][0]), "E")
            self.assertEqual(str(archive["y_unit"][0]), "eV")
            self.assertEqual(str(archive["value_unit"][0]), "a.u.")
            np.testing.assert_allclose(archive["kx"], [-1.0, 0.0, 1.0])
            np.testing.assert_allclose(archive["E"], [1.5, 0.5, -0.5, -1.5])
            np.testing.assert_allclose(archive["intensity"], map_matrix)
            self.assertGreater(float(archive["E"][0]), float(archive["E"][-1]))
        from scipy.io import loadmat

        loaded_map = loadmat(str(map_paths["mat"]))
        self.assertEqual(str(loaded_map["xlabel"].reshape(-1)[0]), "kx")
        self.assertEqual(str(loaded_map["x_unit"].reshape(-1)[0]), "Å⁻¹")
        self.assertEqual(str(loaded_map["y_unit"].reshape(-1)[0]), "eV")
        np.testing.assert_allclose(loaded_map["intensity"], map_matrix)
        map_csv = map_paths["csv"].read_text(encoding="utf-8").splitlines()
        self.assertTrue(map_csv[0].startswith("kx / E,"), map_csv[0])
        self.assertEqual(len(map_csv), 1 + 3)
        map_txt = map_paths["txt"].read_text(encoding="utf-8")
        self.assertIn("xlabel", map_txt)
        self.assertIn("Å⁻¹", map_txt)
        self.assertIn("eV", map_txt)

        # recipe contains only necessary dependencies and reopens after relocating the source
        unrelated_source = load_source_via_command(
            runtime, synthetic_4d(self.tmp_root / "unrelated.npz")["path"],
            display_name="无关源", auto_open=False,
        )
        unrelated_page = workspace.create_page(
            "builtin:home", source_id=unrelated_source, params={"frame_index": 0},
            title="无关页", open_view=False, activate=False,
        )
        self.assertTrue(unrelated_page.ok, unrelated_page.message)
        self.assertTrue(workspace.activate_page(edc_page.page_id).ok)
        recipe_path = self.tmp_root / "workspace.bsview.json"
        saved = persistence.save_recipe(str(recipe_path))
        self.assertTrue(saved.ok, saved.message)
        text = recipe_path.read_text(encoding="utf-8")
        document = json.loads(text)
        titles = {page["title"] for page in document["pages"]}
        self.assertIn(edc_page.title, titles)
        self.assertNotIn("无关页", titles)
        self.assertEqual(len(document["sources"]), 1)
        self.assertEqual(document["sources"][0]["source_id"], psource)
        self.assertNotIn(str(fixture["path"]), text)
        self.assertNotIn(str(pfixture["path"]), text)
        self.assertNotIn("path", document["sources"][0])

        moved_dir = self.tmp_root / "relocated"
        moved_dir.mkdir()
        moved_file = moved_dir / "edc_export_source.npz"
        os.replace(pfixture["path"], moved_file)
        runtime2, _w2, _s2, workspace2, _d2, _c2, export2, persistence2 = self.boot(
            name="relocated"
        )
        loaded = persistence2.load_recipe(str(recipe_path), relocate=lambda _info: str(moved_file))
        self.assertTrue(loaded.ok, loaded.message)
        self.assertEqual(workspace2.list_sources()[0].file_path, str(moved_file))
        restored_titles = {page.title for page in workspace2.list_pages()}
        self.assertEqual(restored_titles, titles)
        target = workspace2.active_page()
        self.assertIsNotNone(target)
        self.assertIn(target.title, titles)

    # ------------------------------------------------------------------ 5c
    def test_workspace_legacy_migration_and_missing_plugin_placeholder_restore(self):
        # legacy schema 7 recipe migration
        legacy_runtime, _w, _s, workspace, _d, _c, _e, persistence = self.boot(name="legacy")
        fixture = self.tmp_root / "legacy_data.npz"
        synthetic_npz(str(fixture))
        _core, legacy = recipe_document(str(fixture))
        migrated = ViewRecipeDocument(copy.deepcopy(legacy)).validate().data
        migrated["schema_version"] = 7
        view_state = dict(migrated.get("view_state") or {})
        style = new_display_style(
            levels=(5.0, 45.0, 90.0), opacity_mode="linear",
            colormap_range=(0.05, 0.95),
            opacity_points=[(0.0, 0.0), (0.5, 0.75), (1.0, 1.0)],
            opacity_interpolation="linear",
        )
        view_state.update({
            "levels": [5.0, 45.0, 90.0],
            "cmap": "viridis",
            "display": {"background_style": plain(style), "resolved_range": None, "state": None},
            "camera_pose": {"azimuth": 33.0, "elevation": 22.0, "roll": -4.0, "distance": 250.0},
            "axis_titles": [{
                "page_id": "home", "view": "3d", "axes": ["X", "Y", "E"],
                "texts": {"x": "Kx legacy", "y": "Ky legacy"},
                "positions": {"x": [0.2, -0.2]},
            }],
            "limits": {"xlim": [0.0, 5.0], "ylim": [0.0, 2.5]},
            "drawing_ratio": {"x": 1.5, "y": 0.75, "e": 2.0},
            "drawing_spacing": [1.0, 1.0, 1.0],
        })
        migrated["view_state"] = view_state
        migrated["environment"] = {
            "denoise_methods": [], "denoise_controls": {"nodes": []}, "rotation_angle": 0,
        }
        migrated["results"] = {
            "home": {
                "params": {"foo": 1}, "context": {"answer": [1, 2, 3]},
                "environment": {}, "plugins": [],
            }
        }
        migrated["state_digest"] = state_digest(migrated)
        legacy_path = self.tmp_root / "legacy-schema7.bsview.json"
        legacy_path.write_text(ViewRecipeDocument(migrated).dumps(), encoding="utf-8")
        runtime2, _w2, _s2, workspace2, _d2, _c2, export2, persistence2 = self.boot(
            name="legacy-load", external_roots=()
        )
        loaded = persistence2.load_recipe(str(legacy_path), relocate=lambda _info: str(fixture))
        self.assertTrue(loaded.ok, loaded.message)
        self.assertEqual(loaded.migrated_from, 7)
        pages = list(workspace2.list_pages())
        self.assertEqual(len(pages), 1)
        page = pages[0]
        params = page.provenance["params"]
        self.assertEqual([round(float(v), 3) for v in params["display_style"]["levels"]],
                         [5.0, 45.0, 90.0])
        self.assertEqual(params["colormap"], "viridis")
        self.assertEqual(params["camera_pose"]["azimuth"], 33.0)
        restored_view = page_view(workspace2, page.page_id)
        state2 = runtime2.services.lookup("builtin.display_controls.state")
        self.assertAlmostEqual(state2.camera_pose(restored_view.view_id)["azimuth"], 33.0, places=6)
        canvas_state = runtime2.services.lookup("builtin.canvas.state")
        titles = canvas_state.export_axis_title_state([page.page_id])
        self.assertEqual(titles[0]["texts"]["x"], "Kx legacy")
        self.assertEqual(
            persistence2.restored_results(page.page_id)["context"], {"answer": [1, 2, 3]}
        )

        # missing plugin placeholder -> refused export -> plugin restored -> export works
        base = self.tmp_root / "placeholder"
        plugins_root = base / "plugins"
        plugins_root.mkdir(parents=True)
        shutil.copytree(REPO_ROOT / "plugins" / "edc_waterfall", plugins_root / "edc_waterfall")
        run1, _w1, _s1, workspace1, _d1, canvas1, export1, persistence1 = self.boot(
            name="place1", external_roots=[plugins_root]
        )
        synth = synthetic_4d(base / "syn.npz")
        source_id = load_source_via_command(run1, synth["path"], display_name="占位源")
        home1 = workspace1.active_page()
        wait_view_snapshot(canvas1, home1.page_id, timeout=15.0, app=self.app)
        slice1 = workspace1.create_page(
            "builtin:axis_integral", source_id=source_id, parent_page_id=home1.page_id,
            params={"source_page_id": home1.page_id, "axis_index": 0},
            open_view=True, activate=True,
        )
        self.assertTrue(slice1.ok, slice1.message)
        wait_view_snapshot(canvas1, slice1.page_id, timeout=15.0, app=self.app)
        plugin = run1.active_instance("edc_waterfall").plugin
        created = plugin.runtime.create_waterfall()
        self.assertTrue(created.get("ok"), created)
        waterfall_page = workspace1.get_page(created["page_id"])
        self.assertEqual(waterfall_page.page_kind, "edc_waterfall:waterfall")
        waterfall_params = dict(waterfall_page.provenance["params"])
        self.assertTrue(workspace1.delete_page(slice1.page_id).ok)
        standalone = workspace1.create_page(
            "edc_waterfall:waterfall", source_id=source_id, params=waterfall_params,
            title=waterfall_page.title, open_view=True, activate=True,
        )
        self.assertTrue(standalone.ok, standalone.message)
        waterfall_page_id = str(standalone.page_id)
        recipe1_path = base / "waterfall.bsview.json"
        saved1 = persistence1.save_recipe(str(recipe1_path))
        self.assertTrue(saved1.ok, saved1.message)
        original_entry = next(
            item for item in json.loads(recipe1_path.read_text(encoding="utf-8"))["pages"]
            if item.get("page_kind") == "edc_waterfall:waterfall"
        )
        run1.shutdown()
        process_events(self.app, rounds=4)

        run2, _w3, _s3, workspace3, _d3, _c3, export3, persistence3 = self.boot(
            name="place2", external_roots=()
        )
        self.assertIsNone(run2.active_instance("edc_waterfall"))
        loaded2 = persistence3.load_recipe(str(recipe1_path))
        self.assertTrue(loaded2.ok, loaded2.message)
        self.assertTrue(loaded2.placeholder_page_ids)
        placeholder_pages = [
            item for item in workspace3.list_pages()
            if item.page_kind == "edc_waterfall:waterfall"
        ]
        self.assertEqual(len(placeholder_pages), 1)
        restored_placeholder = placeholder_pages[0]
        placeholder_page_id = str(restored_placeholder.page_id)
        self.assertTrue(loaded2.placeholder_page_ids)
        self.assertIn(original_entry["page_id"], loaded2.placeholder_page_ids)
        refused = export3.export_page(
            placeholder_page_id, "npz", str(base / "placeholder.npz")
        )
        self.assertFalse(refused.ok, refused)
        self.assertEqual(refused.code, ErrorCode.PLUGIN_PROVIDER_MISSING.value)
        self.assertFalse((base / "placeholder.npz").exists())
        recipe2_path = base / "placeholder-resaved.bsview.json"
        saved2 = persistence3.save_recipe(str(recipe2_path))
        self.assertTrue(saved2.ok, saved2.message)
        resaved_entry = next(
            item for item in json.loads(recipe2_path.read_text(encoding="utf-8"))["pages"]
            if item.get("page_kind") == "edc_waterfall:waterfall"
        )
        for field in (
            "page_id", "parent_page_id", "page_kind", "owner_plugin_id",
            "plugin_version", "plugin_schema_version", "title", "payload",
            "display_state", "provenance",
        ):
            self.assertEqual(resaved_entry.get(field), original_entry.get(field), field)

        reactivated = activate_plugin_dir(run2, plugins_root / "edc_waterfall")
        self.assertTrue(reactivated.active)
        process_events(self.app, rounds=4)
        recovered = export3.export_page(
            placeholder_page_id, "npz", str(base / "recovered.npz")
        )
        self.assertTrue(recovered.ok, recovered.message)
        self.assertTrue((base / "recovered.npz").is_file())
        self.assertEqual(run2.active_instance("edc_waterfall").plugin_id, "edc_waterfall")


if __name__ == "__main__":
    unittest.main()
