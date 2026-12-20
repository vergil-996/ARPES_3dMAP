# -*- coding: utf-8 -*-
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QDialog, QMessageBox, QTreeWidgetItem, QWidget

import bandscope.ui.theme as theme
from bandscope.builtin.export.blender_index import (
    BlenderProjectIndexStore,
    blender_project_exists,
    read_blender_project_marker,
)
from bandscope.builtin.export.blender_index_dialog import BlenderProjectIndexDialog
from bandscope.builtin.export.blender_panel import BlenderExportPanel
from bandscope.builtin.export.blender_project_dialog import BlenderProjectDialog
from bandscope.exporting.blender_project import (
    BLENDER_PROJECT_FORMAT,
    BlenderProjectRequest,
    make_project_metadata,
    merged_project_metadata,
    load_blender_project,
)
from bandscope.exporting.blender_scene import prepare_blender_scene
from tests.support.blender import make_blender_snapshot, write_fake_blender_project


class _FakeStore:
    def __init__(self):
        self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value


class _FakeCtx(QWidget):
    def __init__(self, data_dir: Path):
        super().__init__()
        self._store = _FakeStore()
        self.data_dir = Path(data_dir)

    def settings_store(self):
        return self._store

    def get_service(self, service_id, *, required=False):
        return None

    def contributions(self, extension_point):
        return ()


def _write_marked_project(root: Path, name: str, *, project_id: str | None = None, entry_titles=None):
    snap = make_blender_snapshot(cmap_name="viridis")
    sub = root / name
    sub.mkdir(parents=True, exist_ok=True)
    blend, _meta = write_fake_blender_project(str(sub), [snap], name=name)
    blend = Path(blend)
    assets = blend.parent / f"{blend.stem}.assets"
    scene_file = assets / "scene.json"
    meta = json.loads(scene_file.read_text(encoding="utf-8"))
    if project_id is not None:
        meta["project"]["marker"] = BLENDER_PROJECT_FORMAT
        meta["project"]["project_id"] = project_id
        meta["project"]["exported_at"] = "2026-12-20T06:00:00+08:00"
    else:
        meta["project"].pop("project_id", None)
        meta["project"].pop("marker", None)
    if entry_titles:
        for idx, entry in enumerate(meta["entries"]):
            if idx < len(entry_titles):
                entry.setdefault("source", {})["page_title"] = entry_titles[idx]
    scene_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return blend, assets, meta


class BlenderProjectMarkerTests(unittest.TestCase):
    def test_make_project_metadata_generates_unique_ids(self):
        snap = make_blender_snapshot(cmap_name="magma")
        req = BlenderProjectRequest([snap])
        scene_meta = prepare_blender_scene(snap).metadata()
        scene_meta["entry_id"] = "entry-001"
        first = make_project_metadata([(req.entries[0], scene_meta)], req, "a.assets")
        second = make_project_metadata([(req.entries[0], scene_meta)], req, "a.assets")
        self.assertEqual(first["project"]["marker"], BLENDER_PROJECT_FORMAT)
        self.assertTrue(first["project"]["project_id"])
        self.assertTrue(first["project"]["exported_at"])
        self.assertNotEqual(first["project"]["project_id"], second["project"]["project_id"])

    def test_inplace_update_preserves_project_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            blend, _assets, _meta = _write_marked_project(Path(tmp), "proj_keep", project_id="bsbp_keep_1")
            loaded = load_blender_project(blend)
            self.assertEqual(loaded.project_id, "bsbp_keep_1")
            generated = {"entry-001": dict(loaded.entries[0].metadata)}
            merged = merged_project_metadata(loaded, generated)
            self.assertEqual(merged["project"]["project_id"], "bsbp_keep_1")
            self.assertEqual(merged["project"]["exported_at"], "2026-12-20T06:00:00+08:00")


class BlenderProjectIndexStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = BlenderProjectIndexStore(self.root / "index.json")

    def tearDown(self):
        self.temp.cleanup()

    def test_nested_groups_cycle_guard_and_delete_releases_to_root(self):
        parent = self.store.create_group("实验A")
        child = self.store.create_group("温度扫描", parent_id=parent["id"])
        other = self.store.create_group("归档")
        self.assertEqual(self.store.group_path(child["id"]), "实验A / 温度扫描")
        self.assertFalse(self.store.move_group(parent["id"], child["id"]))
        self.assertFalse(self.store.move_group(parent["id"], parent["id"]))

        b1, _a1, _ = _write_marked_project(self.root, "one", project_id="id_1")
        b2, _a2, _ = _write_marked_project(self.root, "two", project_id="id_2")
        self.store.register_project(b1, group_ids=[parent["id"]])
        self.store.register_project(b2, group_ids=[parent["id"], other["id"]])

        result = self.store.delete_group(parent["id"])
        self.assertTrue(result.deleted)
        self.assertEqual(result.released_subgroups, 1)
        self.assertEqual(result.detached_projects, 2)
        self.assertEqual(result.orphaned_projects, 1)
        self.assertEqual(self.store.get_group(child["id"])["parent_id"], "")
        self.assertEqual(self.store.get_project("id_1")["group_ids"], [])
        self.assertEqual(self.store.get_project("id_2")["group_ids"], [other["id"]])

    def test_overwrite_same_path_replaces_stale_id(self):
        b1, assets1, _ = _write_marked_project(self.root, "same", project_id="old_id")
        g1 = self.store.create_group("组1")
        g2 = self.store.create_group("组2")
        self.store.register_project(b1, group_ids=[g1["id"]])

        scene_file = assets1 / "scene.json"
        meta = json.loads(scene_file.read_text(encoding="utf-8"))
        meta["project"]["project_id"] = "new_id"
        scene_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

        self.store.register_project(b1, group_ids=[g2["id"]])
        self.assertIsNone(self.store.get_project("old_id"))
        rec = self.store.get_project("new_id")
        self.assertIsNotNone(rec)
        self.assertEqual(rec["group_ids"], [g2["id"]])
        self.assertEqual(len(self.store.projects()), 1)

    def test_multi_group_batch_ops_and_remove_keeps_disk_files(self):
        g1 = self.store.create_group("G1")
        g2 = self.store.create_group("G2")
        g3 = self.store.create_group("G3")
        b1, a1, _ = _write_marked_project(self.root, "p1", project_id="pid_1")
        b2, a2, _ = _write_marked_project(self.root, "p2", project_id="pid_2")
        self.store.register_project(b1, group_ids=[g1["id"]])
        self.store.register_project(b2, group_ids=[g1["id"]])

        # 批量添加多归属
        self.assertEqual(self.store.add_projects_to_group(["pid_1", "pid_2"], g2["id"]), 2)
        self.assertEqual(set(self.store.get_project("pid_1")["group_ids"]), {g1["id"], g2["id"]})

        # 批量从 G1 移动到 G3，保留 G2 归属
        self.assertEqual(
            self.store.move_projects_to_group([("pid_1", g1["id"]), ("pid_2", g1["id"])], g3["id"]),
            2,
        )
        self.assertEqual(set(self.store.get_project("pid_1")["group_ids"]), {g2["id"], g3["id"]})

        # 批量移除索引不删磁盘文件
        self.assertEqual(self.store.remove_projects(["pid_1", "pid_2"]), 2)
        self.assertEqual(self.store.projects(), [])
        self.assertTrue(b1.is_file() and (a1 / "scene.json").is_file())
        self.assertTrue(b2.is_file() and (a2 / "scene.json").is_file())

    def test_scan_directory_skips_unmarked_legacy_and_tracks_relocate(self):
        b_ok, _a_ok, _ = _write_marked_project(self.root / "scan", "marked", project_id="scan_ok")
        _write_marked_project(self.root / "scan", "legacy", project_id=None)
        result = self.store.scan_directory(self.root / "scan")
        self.assertEqual(result.added, 1)
        self.assertEqual(result.skipped, 1)
        self.assertIsNotNone(self.store.get_project("scan_ok"))
        self.assertTrue(blender_project_exists(self.store.get_project("scan_ok")))

        # 移动文件后原记录保留但失效
        moved_dir = self.root / "moved"
        moved_dir.mkdir()
        new_blend = moved_dir / b_ok.name
        new_assets = moved_dir / f"{b_ok.stem}.assets"
        b_ok.rename(new_blend)
        (b_ok.parent / f"{b_ok.stem}.assets").rename(new_assets)
        self.assertFalse(blender_project_exists(self.store.get_project("scan_ok")))

        # 重新定位保留原分组
        grp = self.store.create_group("KeepMe")
        self.store.add_projects_to_group(["scan_ok"], grp["id"])
        updated = self.store.relocate_project("scan_ok", new_blend)
        self.assertIsNotNone(updated)
        self.assertTrue(blender_project_exists(updated))
        self.assertEqual(updated["group_ids"], [grp["id"]])
        self.assertIsNone(read_blender_project_marker(self.root / "scan" / "legacy" / "legacy.blend"))


class BlenderIndexDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.ctx = _FakeCtx(self.root / "plugin-data")
        self.store = BlenderProjectIndexStore(self.ctx.data_dir / "blender_project_index.json")
        self.g_parent = self.store.create_group("研究组")
        self.g_child = self.store.create_group("WSe2", parent_id=self.g_parent["id"])
        self.g_other = self.store.create_group("论文图")
        self.b1, _, _ = _write_marked_project(
            self.root, "sample_alpha", project_id="p_alpha", entry_titles=["价带顶3D"],
        )
        self.b2, _, _ = _write_marked_project(
            self.root, "sample_beta", project_id="p_beta", entry_titles=["能带切面"],
        )
        self.store.register_project(self.b1, group_ids=[self.g_child["id"], self.g_other["id"]])
        self.store.register_project(self.b2, group_ids=[])
        # 制造一个失效条目
        self.missing_blend = self.root / "gone.blend"
        self.missing_blend.write_bytes(b"BLENDER")
        gone_assets = self.root / "gone.assets"
        gone_assets.mkdir()
        (gone_assets / "scene.json").write_text(json.dumps({
            "schema_version": 13,
            "project": {"format": BLENDER_PROJECT_FORMAT, "project_id": "p_gone"},
            "entries": [],
        }), encoding="utf-8")
        self.store.register_project(self.missing_blend, group_ids=[self.g_parent["id"]])
        self.missing_blend.unlink()

        self.dialog = BlenderProjectIndexDialog(store=self.store, ctx=self.ctx)

    def tearDown(self):
        self.dialog.close()
        self.dialog.deleteLater()
        self.ctx.close()
        self.temp.cleanup()

    def _collect_items(self, kind=None):
        found = []
        stack = [self.dialog.tree.topLevelItem(i) for i in range(self.dialog.tree.topLevelItemCount())]
        while stack:
            item = stack.pop(0)
            if item is None:
                continue
            if kind is None or item.data(0, 257) == kind:  # Qt.UserRole + 1
                found.append(item)
            for i in range(item.childCount()):
                stack.append(item.child(i))
        return found

    def test_multi_group_nested_display_and_missing_entry_grayed(self):
        projects = self._collect_items("project")
        # p_alpha 出现在 WSe2 和 论文图；p_gone 在 研究组；p_beta 在 未分组
        self.assertEqual(len(projects), 4)
        alpha_items = [i for i in projects if i.data(0, 258) == "p_alpha"]
        self.assertEqual(len(alpha_items), 2)
        gone_items = [i for i in projects if i.data(0, 258) == "p_gone"]
        self.assertEqual(len(gone_items), 1)
        self.assertIn("[已失效]", gone_items[0].text(0))

    def test_search_filters_projects(self):
        self.dialog.search_edit.setText("价带顶")
        projects = self._collect_items("project")
        self.assertTrue(projects)
        self.assertTrue(all(i.data(0, 258) == "p_alpha" for i in projects))

    def test_batch_drop_move_and_copy_modes(self):
        self.dialog._on_projects_dropped(
            [("p_alpha", self.g_child["id"]), ("p_beta", "")],
            self.g_parent["id"],
            False,
        )
        self.assertIn(self.g_parent["id"], self.store.get_project("p_alpha")["group_ids"])
        self.assertNotIn(self.g_child["id"], self.store.get_project("p_alpha")["group_ids"])
        self.assertIn(self.g_other["id"], self.store.get_project("p_alpha")["group_ids"])
        self.assertEqual(self.store.get_project("p_beta")["group_ids"], [self.g_parent["id"]])

        # Ctrl 复制模式添加多归属
        self.dialog._on_projects_dropped([("p_beta", self.g_parent["id"])], self.g_other["id"], True)
        self.assertEqual(
            set(self.store.get_project("p_beta")["group_ids"]),
            {self.g_parent["id"], self.g_other["id"]},
        )

    def test_remove_selected_shows_bubble_and_preserves_disk_file(self):
        alpha_item = next(i for i in self._collect_items("project") if i.data(0, 258) == "p_alpha")
        self.dialog.tree.clearSelection()
        alpha_item.setSelected(True)
        self.dialog._remove_selected_from_index()
        self.assertIsNone(self.store.get_project("p_alpha"))
        self.assertTrue(self.b1.is_file())
        self.assertIn("未被删除", self.dialog._bubbles.latest_text())

    def test_delete_group_shows_bubble_and_releases(self):
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.dialog._delete_group(self.g_parent["id"])
        self.assertIsNone(self.store.get_group(self.g_parent["id"]))
        self.assertEqual(self.store.get_group(self.g_child["id"])["parent_id"], "")
        self.assertIn("未删除", self.dialog._bubbles.latest_text())

    def test_theme_switch_updates_styles_and_bubbles(self):
        previous = theme.current_theme()
        try:
            theme.set_theme("dark")
            self.dialog.apply_theme()
            dark_sheet = self.dialog.tree.styleSheet()
            theme.set_theme("light")
            self.dialog.apply_theme()
            light_sheet = self.dialog.tree.styleSheet()
            self.assertNotEqual(dark_sheet, light_sheet)
            bubble = self.dialog._bubbles.show_bubble("主题切换检查", "info")
            bubble.apply_theme()
            self.assertIn(theme.PALETTES["light"]["BG_3"], bubble.styleSheet())
        finally:
            theme.set_theme(previous)

    def test_export_panel_registers_selected_groups_on_success(self):
        dlg = BlenderProjectDialog(self.ctx)
        try:
            panel = dlg.export_panel
            panel.refresh_index_groups(preserve_selection=False)
            self.assertGreater(panel.index_group_tree.topLevelItemCount(), 0)
            # 勾选 论文图
            for i in range(panel.index_group_tree.topLevelItemCount()):
                item = panel.index_group_tree.topLevelItem(i)
                if item.data(0, 256) == self.g_other["id"]:  # Qt.UserRole
                    item.setCheckState(0, 2)  # Qt.Checked
            self.assertEqual(panel.selected_index_group_ids(), [self.g_other["id"]])
            b_new, a_new, _ = _write_marked_project(self.root, "fresh_export", project_id="p_fresh")
            fake_result = SimpleNamespace(blend_path=b_new, assets_path=a_new, recipe_path=None)
            panel._on_succeeded(fake_result)
            rec = panel.index_store.get_project("p_fresh")
            self.assertIsNotNone(rec)
            self.assertEqual(rec["group_ids"], [self.g_other["id"]])

            # open_existing() 无参数时走次级窗口而不是 QFileDialog
            with patch.object(BlenderProjectIndexDialog, "exec_", return_value=QDialog.Rejected) as mock_exec:
                self.assertFalse(dlg.open_existing())
                mock_exec.assert_called_once()
        finally:
            dlg.editor.close_preview()
            dlg.reject()
            dlg.deleteLater()


if __name__ == "__main__":
    unittest.main()
