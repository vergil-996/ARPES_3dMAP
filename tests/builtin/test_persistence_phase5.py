# -*- coding: utf-8 -*-
"""Phase 5 持久化/复现回归：单图范围、无路径身份、视图状态、事务、旧版迁移与入口。"""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.data import ui_bridge
from bandscope.builtin.data.ui_controller import OPEN_FILE_FILTER
from bandscope.builtin.data.widgets import OpenDataButton
from bandscope.builtin.persistence import entry as persistence_entry
from bandscope.builtin.persistence.codec import schema8_state_digest
from bandscope.contracts.errors import ErrorCode, BandScopeError
from bandscope.contracts.persistence import RECIPE_SCHEMA_VERSION
from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_PERSISTENCE, CORE_SHELL, CORE_WORKSPACE
from bandscope.core.display_style import new_display_style
from bandscope.core.view_recipe import RecipeError, plain, state_digest
from bandscope.exporting.publication_models import OutputOptions, resolve_style
from bandscope.exporting.recipe_export import publication_record
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.processing.denoise_config import (
    DEFAULT_GAUSSIAN_PARAMS,
    GAUSSIAN_METHOD_NAME,
)
from tests.builtin.test_persistence_support import prepare_runtime_data_root, write_synthetic_4d


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def make_publication() -> dict:
    style = resolve_style("3d", "3d_minimal")
    options = OutputOptions(width_mm=183, height_mm=97, dpi=300, fmt="png", transparent=False)
    return publication_record(style, {"title_text": "测试标题"}, options)


def make_denoise_nodes() -> list:
    return [{
        "id": "gauss-1",
        "label": GAUSSIAN_METHOD_NAME,
        "params": copy.deepcopy(DEFAULT_GAUSSIAN_PARAMS),
        "enabled": True,
    }]


def write_modified_npz(path: Path) -> Path:
    """与 write_synthetic_4d 同形状但数据不同（用于 SHA-256 不符测试）。"""
    fixture = write_synthetic_4d(path)
    changed = np.asarray(fixture["data"], dtype=np.float32) * 2.0 + 3.0
    target = Path(path)
    np.savez(
        str(target),
        sample=changed,
        kx=fixture["kx"],
        ky=fixture["ky"],
        E=fixture["E"],
        time=fixture["scan"],
        axis_order=np.asarray(["X", "Y", "E", "T"]),
        scan_type=np.asarray(["time"]),
        scan_name=np.asarray(["Delay"]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
        time_unit=np.asarray(["fs"]),
    )
    return target


class PersistencePhase5Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-p5-persist-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None
        self.runtimes = []

    def tearDown(self):
        for runtime in self.runtimes:
            try:
                runtime.shutdown()
            except Exception:
                pass
        self.runtimes = []
        self.runtime = None
        self._tmp.cleanup()

    # ------------------------------------------------------------------ helpers
    def boot(self, name="data", *, activate=True):
        data_root = prepare_runtime_data_root(self.tmp_root, name)
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtimes.append(runtime)
        if activate:
            self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.message)
        self.assertIn("builtin.persistence", receipt.activated)
        return runtime

    def _load_source(self, runtime, path, display_name="合成 4D"):
        shell = runtime.services.lookup(CORE_SHELL)
        command = shell.execute_command(
            "builtin.data.load_source",
            path=str(path),
            display_name=display_name,
            auto_open=False,
        )
        self.assertTrue(command.ok, command)
        self.assertTrue(command.result.ok, command.result)
        return command.result.source_id

    def _setup_home(self, runtime, name="fixture.npz", *, frame_index=None, open_view=True, activate=True):
        fixture = write_synthetic_4d(self.tmp_root / name)
        source_id = self._load_source(runtime, fixture["path"], name)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        params = {} if frame_index is None else {"frame_index": int(frame_index)}
        created = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params=params,
            title="主页",
            open_view=open_view,
            activate=activate,
        )
        self.assertTrue(created.ok, created.message)
        return fixture, source_id, created

    # ------------------------------------------------------------------ G2-026
    def test_g2_026_only_target_ancestor_chain_is_saved_and_restored(self):
        runtime = self.boot("g026-a")
        fixture_a = write_synthetic_4d(self.tmp_root / "a.npz")
        fixture_b = write_synthetic_4d(self.tmp_root / "b.npz")
        source_a = self._load_source(runtime, fixture_a["path"], "源A")
        source_b = self._load_source(runtime, fixture_b["path"], "源B")
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        home = workspace.create_page(
            "builtin:home", source_id=source_a, params={},
            title="主页A", open_view=True, activate=True,
        )
        self.assertTrue(home.ok, home.message)
        target = workspace.create_page(
            "builtin:home", source_id=source_a, parent_page_id=home.page_id,
            params={"frame_index": 1}, title="目标页", open_view=True, activate=False,
        )
        self.assertTrue(target.ok, target.message)
        unrelated = workspace.create_page(
            "builtin:home", source_id=source_b, params={"frame_index": 0},
            title="无关页", open_view=True, activate=False,
        )
        self.assertTrue(unrelated.ok, unrelated.message)
        self.assertTrue(workspace.open_empty_view(activate=False).ok)
        self.assertTrue(workspace.activate_page(target.page_id).ok)

        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        recipe_path = self.tmp_root / "scope.bsview.json"
        receipt = persistence.save_recipe(str(recipe_path))
        self.assertTrue(receipt.ok, receipt.message)
        text = recipe_path.read_text(encoding="utf-8")
        saved = json.loads(text)
        titles = {page["title"] for page in saved["pages"]}
        self.assertEqual(titles, {"主页A", "目标页"})
        self.assertNotIn("无关页", titles)
        self.assertEqual(len(saved["pages"]), 2)
        self.assertEqual(len(saved["sources"]), 1)
        source_record = saved["sources"][0]
        self.assertEqual(source_record["source_id"], source_a)
        self.assertEqual(len(source_record["sha256"]), 64)
        self.assertIn("content_id", source_record)
        self.assertIn("layout", source_record)
        self.assertNotIn("path", source_record)
        self.assertNotIn("file_path", source_record)
        self.assertNotIn(str(fixture_a["path"]), text)
        self.assertNotIn(str(fixture_b["path"]), text)
        # 空槽与无关页视图不进入配方
        self.assertEqual(len(saved["views"]), 2)
        doc_ids = {page["page_id"] for page in saved["pages"]}
        self.assertEqual({view["page_id"] for view in saved["views"]}, doc_ids)
        self.assertEqual(saved["extra"]["target_page_id"], target.page_id)
        self.assertEqual(set(saved["recipes"]), doc_ids)
        self.assertEqual(set(saved["results"]), doc_ids)
        self.assertTrue(saved.get("state_digest"))

        # 保存后改动原页；重开应恢复保存时刻的目标链状态
        self.assertTrue(workspace.update_page_params(target.page_id, {"frame_index": 2}, recompute=False).ok)
        self.assertTrue(workspace.rename_page(target.page_id, "已改目标").ok)
        runtime2 = self.boot("g026-b", activate=False)
        persistence2 = runtime2.services.lookup(CORE_PERSISTENCE)
        workspace2 = runtime2.services.lookup(CORE_WORKSPACE)
        loaded = persistence2.load_recipe(str(recipe_path))
        self.assertTrue(loaded.ok, loaded.message)
        self.assertEqual(len(workspace2.list_sources()), 1)
        self.assertEqual(workspace2.list_sources()[0].file_path, str(fixture_a["path"]))
        pages2 = list(workspace2.list_pages())
        self.assertEqual({page.title for page in pages2}, {"主页A", "目标页"})
        target2 = next(page for page in pages2 if page.title == "目标页")
        self.assertEqual(target2.provenance["params"]["frame_index"], 1)
        self.assertEqual(workspace2.active_page().page_id, target2.page_id)
        bound_views = [
            view for view in workspace2.list_views()
            if getattr(view.view_state, "value", view.view_state) == "bound"
        ]
        self.assertEqual({view.page_id for view in bound_views}, {page.page_id for page in pages2})

    # ------------------------------------------------------------------ G2-027 / G2-030 cancellation
    def test_g2_027_relocation_missing_and_sha_mismatch_keep_workspace_intact(self):
        runtime = self.boot("g027-a")
        fixture = write_synthetic_4d(self.tmp_root / "original.npz")
        source_id = self._load_source(runtime, fixture["path"])
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        page = workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 1},
            title="主页", open_view=True, activate=True,
        )
        self.assertTrue(page.ok, page.message)
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        recipe_path = self.tmp_root / "relocate.bsview.json"
        saved = persistence.save_recipe(str(recipe_path))
        self.assertTrue(saved.ok, saved.message)
        text = recipe_path.read_text(encoding="utf-8")
        self.assertNotIn(str(fixture["path"]), text)
        saved_doc = json.loads(text)
        self.assertNotIn("path", saved_doc["sources"][0])
        self.assertEqual(saved_doc["sources"][0]["file_name"], "original.npz")

        moved_dir = self.tmp_root / "moved"
        moved_dir.mkdir()
        moved = moved_dir / "original.npz"
        os.replace(fixture["path"], moved)
        wrong = write_modified_npz(self.tmp_root / "wrong.npz")

        runtime2 = self.boot("g027-b", activate=False)
        persistence2 = runtime2.services.lookup(CORE_PERSISTENCE)
        workspace2 = runtime2.services.lookup(CORE_WORKSPACE)

        missing = persistence2.load_recipe(str(recipe_path))
        self.assertFalse(missing.ok)
        self.assertTrue(missing.message)
        self.assertEqual(len(workspace2.list_sources()), 0)
        self.assertEqual(len(workspace2.list_pages()), 0)
        self.assertEqual(len(workspace2.list_views()), 0)

        cancelled = persistence2.load_recipe(str(recipe_path), relocate=lambda _info: None)
        self.assertFalse(cancelled.ok)
        self.assertEqual(len(workspace2.list_sources()), 0)
        self.assertEqual(len(workspace2.list_pages()), 0)

        mismatched = persistence2.load_recipe(str(recipe_path), relocate=lambda _info: str(wrong))
        self.assertFalse(mismatched.ok)
        self.assertIn("SHA-256", mismatched.message)
        self.assertIn("不一致", mismatched.message)
        self.assertEqual(len(workspace2.list_sources()), 0)
        self.assertEqual(len(workspace2.list_pages()), 0)
        self.assertEqual(len(workspace2.list_views()), 0)

        relocated = persistence2.load_recipe(str(recipe_path), relocate=lambda _info: str(moved))
        self.assertTrue(relocated.ok, relocated.message)
        self.assertEqual(len(workspace2.list_sources()), 1)
        self.assertEqual(workspace2.list_sources()[0].file_path, str(moved))
        self.assertEqual(len(workspace2.list_pages()), 1)

    # ------------------------------------------------------------------ G2-029
    def test_moved_derived_source_requires_matching_hash_and_reader_then_restores_without_rewriting(self):
        old = self.boot("previous")
        fixture, _, _ = self._setup_home(old, "calibrated.npz", frame_index=1)
        recipe = self.tmp_root / "external.bsview.json"
        saved = old.services.lookup(CORE_PERSISTENCE).save_recipe(str(recipe))
        self.assertTrue(saved.ok, saved.message)
        original = recipe.read_bytes()
        new = self.boot("next", activate=False)
        service = new.services.lookup(CORE_PERSISTENCE)
        workspace = new.services.lookup(CORE_WORKSPACE)
        folder = Path(new.storage_paths.path("derived"))
        folder.mkdir(parents=True, exist_ok=True)
        moved = folder / "calibrated.npz"
        os.replace(fixture["path"], moved)
        content = moved.read_bytes()
        moved.write_bytes(b"other")
        self.assertFalse(service.load_recipe(str(recipe)).ok)
        self.assertFalse(workspace.list_sources())
        moved.write_bytes(content)
        wrong = json.loads(original)
        wrong["sources"][0]["source_provenance"]["reader_version"] = "999"
        wrong["state_digest"] = schema8_state_digest(wrong)
        invalid = self.tmp_root / "incompatible.bsview.json"
        invalid.write_text(json.dumps(wrong), encoding="utf-8")
        self.assertFalse(service.load_recipe(str(invalid)).ok)
        self.assertFalse(workspace.list_sources())
        restored = service.load_recipe(str(recipe))
        self.assertTrue(restored.ok, restored.message)
        self.assertEqual(Path(workspace.list_sources()[0].file_path), moved)
        self.assertEqual(recipe.read_bytes(), original)

    def test_g2_029_state_digest_publication_and_source_integrity(self):
        runtime = self.boot("g029-a")
        fixture = write_synthetic_4d(self.tmp_root / "fixture.npz")
        source_id = self._load_source(runtime, fixture["path"])
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        page = workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 1},
            title="主页", open_view=True, activate=True,
        )
        self.assertTrue(page.ok, page.message)
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        publication = make_publication()
        publication["language"] = "de"
        publication["overrides"]["xlabel_text"] = ""
        document = persistence.build_view_recipe(page.page_id)
        digest_plain = document["state_digest"]
        with_publication = persistence.build_view_recipe(page.page_id, publication=publication)
        self.assertEqual(with_publication["publication"], publication)
        # publication 不进入 state_digest（成对导出追加草稿不应破坏摘要）
        self.assertEqual(with_publication["state_digest"], digest_plain)
        self.assertEqual(with_publication["state_digest"], schema8_state_digest(with_publication))

        valid_path = self.tmp_root / "with-publication.bsview.json"
        valid_path.write_text(json.dumps(document_with(with_publication), ensure_ascii=False), encoding="utf-8")
        runtime2 = self.boot("g029-b", activate=False)
        persistence2 = runtime2.services.lookup(CORE_PERSISTENCE)
        workspace2 = runtime2.services.lookup(CORE_WORKSPACE)
        loaded = persistence2.load_recipe(str(valid_path))
        self.assertTrue(loaded.ok, loaded.message)
        restored = workspace2.list_pages()[0]
        self.assertEqual(persistence2.restored_publication(restored.page_id), publication)
        # Exercise the actual plugin proxy after page IDs have been remapped.
        export = runtime2.services.lookup("core.export")
        self.assertEqual(export.capture_publication_snapshot(restored.page_id).restored_publication, publication)

        bad_publication = copy.deepcopy(with_publication)
        bad_publication["publication"]["style_id"] = "3d_not-a-style"
        bad_pub_path = self.tmp_root / "bad-pub.bsview.json"
        bad_pub_path.write_text(json.dumps(bad_publication, ensure_ascii=False), encoding="utf-8")
        before_sources = len(workspace2.list_sources())
        before_pages = len(workspace2.list_pages())
        rejected = persistence2.load_recipe(str(bad_pub_path))
        self.assertFalse(rejected.ok)
        self.assertIn("出版", rejected.message)
        self.assertEqual(len(workspace2.list_sources()), before_sources)
        self.assertEqual(len(workspace2.list_pages()), before_pages)

        tampered = copy.deepcopy(document)
        tampered["pages"][0]["payload"]["frame_index"] = 3
        tampered_path = self.tmp_root / "tampered.bsview.json"
        tampered_path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
        digest_failed = persistence2.load_recipe(str(tampered_path))
        self.assertFalse(digest_failed.ok)
        self.assertIn("编辑", digest_failed.message)
        self.assertEqual(len(workspace2.list_pages()), before_pages)

        recipe_tampered = copy.deepcopy(document)
        first_key = next(iter(recipe_tampered["recipes"]))
        recipe_tampered["recipes"][first_key]["params_digest"] = "0" * 64
        recipe_tampered["state_digest"] = schema8_state_digest(recipe_tampered)
        recipe_path = self.tmp_root / "recipe-tampered.bsview.json"
        recipe_path.write_text(json.dumps(recipe_tampered, ensure_ascii=False), encoding="utf-8")
        recipe_failed = persistence2.load_recipe(str(recipe_path))
        self.assertFalse(recipe_failed.ok)
        self.assertIn("配方", recipe_failed.message)
        self.assertEqual(len(workspace2.list_pages()), before_pages)

        sha_tampered = copy.deepcopy(document)
        sha_tampered["sources"][0]["sha256"] = "x" * 64
        sha_tampered["state_digest"] = schema8_state_digest(sha_tampered)
        sha_path = self.tmp_root / "sha-tampered.bsview.json"
        sha_path.write_text(json.dumps(sha_tampered, ensure_ascii=False), encoding="utf-8")
        sha_failed = persistence2.load_recipe(str(sha_path))
        self.assertFalse(sha_failed.ok)
        self.assertIn("摘要", sha_failed.message)
        self.assertEqual(len(workspace2.list_pages()), before_pages)

        # 删除 state_digest 的新式文档必须被拒绝，不能借缺摘要绕过完整性校验
        missing_digest = copy.deepcopy(document)
        missing_digest.pop("state_digest", None)
        missing_path = self.tmp_root / "missing-digest.bsview.json"
        missing_path.write_text(json.dumps(missing_digest, ensure_ascii=False), encoding="utf-8")
        missing_failed = persistence2.load_recipe(str(missing_path))
        self.assertFalse(missing_failed.ok)
        self.assertEqual(missing_failed.code, ErrorCode.RECIPE_INVALID.value)
        self.assertIn("摘要", missing_failed.message)
        self.assertEqual(len(workspace2.list_pages()), before_pages)

        # 手写旧式 Schema 8 文档（无 2.0 状态/身份字段、无摘要）仍兼容载入
        legacy_doc = {
            "format": "bandscope.view",
            "schema_version": 8,
            "app_version": "2.0.0",
            "pages": [{
                "page_id": "legacy-p1", "parent_page_id": None,
                "page_kind": "probe:legacy_missing", "owner_plugin_id": "probe.legacy_owner",
                "plugin_version": "1.0.0", "plugin_schema_version": 1,
                "title": "旧式手写页", "display_state": {}, "payload": {"a": 1},
                "provenance": {},
            }],
            "sources": [],
            "views": [{
                "view_id": "legacy-v1", "slot_index": 0, "view_state": "bound",
                "page_id": "legacy-p1", "source_id": None,
                "is_focused": True, "is_zoomed": False,
            }],
            "extra": {"target_page_id": "legacy-p1"},
        }
        legacy_path = self.tmp_root / "legacy-schema8.bsview.json"
        legacy_path.write_text(json.dumps(legacy_doc, ensure_ascii=False), encoding="utf-8")
        legacy_loaded = persistence2.load_recipe(str(legacy_path))
        self.assertTrue(legacy_loaded.ok, legacy_loaded.message)
        self.assertEqual(legacy_loaded.placeholder_page_ids, ("legacy-p1",))

    # ------------------------------------------------------------------ G2-028 / G2-031
    def test_g2_028_031_view_state_camera_display_intervals_titles_ratio_denoise_roundtrip(self):
        runtime = self.boot("g028-a")
        fixture = write_synthetic_4d(self.tmp_root / "view.npz")
        source_id = self._load_source(runtime, fixture["path"])
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        created = workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 1},
            title="视图页", open_view=True, activate=True,
        )
        self.assertTrue(created.ok, created.message)
        page_id = created.page_id
        view_id = next(
            view.view_id for view in workspace.list_views()
            if view.page_id == page_id
        )
        state = runtime.services.lookup("builtin.display_controls.state")
        canvas_state = runtime.services.lookup("builtin.canvas.state")
        data_service = runtime.services.lookup(CORE_DATA)
        pipeline = runtime.services.lookup("builtin.denoise.pipeline")
        self.assertIsNotNone(state)
        self.assertIsNotNone(canvas_state)
        self.assertIsNotNone(pipeline)

        style = new_display_style(
            levels=(12.0, 48.0, 88.0),
            opacity_mode="linear",
            colormap_range=(0.1, 0.9),
            opacity_points=[(0.0, 0.0), (0.4, 0.7), (1.0, 1.0)],
            opacity_interpolation="linear",
        )
        state.set_display_style(page_id, style)
        state.set_colormap(page_id, "viridis")
        state.restore_rotation(view_id, 15.0)
        mouse_pose = {"azimuth": 12.0, "elevation": 34.0, "roll": 5.0, "distance": 222.0}
        self.assertIsNotNone(canvas_state.set_view_camera_pose(view_id, mouse_pose))
        page_after_camera = workspace.get_page(page_id)
        # 鼠标相机只进入显示状态，不依赖页面参数写入
        self.assertNotIn("camera_pose", page_after_camera.provenance["params"])
        self.assertEqual(state.camera_pose(view_id), mouse_pose)
        time_interval = {
            "axis_key": "delay", "minimum": 0.0, "maximum": 60.0,
            "low": 10.0, "up": 30.0, "locked": False,
        }
        axis_interval = {
            "axis_key": "E", "minimum": -1.6, "maximum": 1.6,
            "low": -1.0, "up": 1.0, "locked": False,
        }
        self.assertTrue(workspace.update_page_params(
            page_id,
            {
                "frame_index": None,
                "time_range": None,
                "time_interval": time_interval,
                "axis_interval": axis_interval,
                "axis_key": "E",
            },
            recompute=False,
        ).ok)
        titles = [{
            "page_id": page_id,
            "view": "3d",
            "axes": ["X", "Y", "E"],
            "texts": {"x": "Kx 自定义", "y": "Ky 自定义"},
            "positions": {"x": [0.25, -0.15]},
        }]
        self.assertTrue(canvas_state.restore_axis_title_state(titles, replace=False))
        ratio = {"x": 1.5, "y": 0.8, "e": 1.2}
        ratio_receipt = data_service.set_drawing_ratio(source_id, ratio)
        self.assertTrue(ratio_receipt.ok, ratio_receipt.message)
        nodes = make_denoise_nodes()
        pipeline.restore_state({"schema_version": 1, "nodes": nodes})
        self.assertEqual(pipeline.state_snapshot()["nodes"][0]["label"], GAUSSIAN_METHOD_NAME)

        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        recipe_path = self.tmp_root / "view-state.bsview.json"
        saved = persistence.save_recipe(str(recipe_path))
        self.assertTrue(saved.ok, saved.message)
        document = json.loads(recipe_path.read_text(encoding="utf-8"))
        entry = document["view_state"]["pages"][page_id]
        self.assertAlmostEqual(entry["camera_pose"]["azimuth"], 12.0, places=6)
        self.assertAlmostEqual(entry["camera_pose"]["distance"], 222.0, places=6)
        self.assertEqual([round(float(v), 3) for v in entry["display_style"]["levels"]], [12.0, 48.0, 88.0])
        self.assertEqual(entry["display_style"]["opacity_mode"], "linear")
        self.assertEqual(
            [list(point) for point in entry["display_style"]["opacity"]["points"]],
            [[0.0, 0.0], [0.4, 0.7], [1.0, 1.0]],
        )
        self.assertEqual(entry["colormap"], "viridis")
        self.assertAlmostEqual(entry["rotation_deg"], 15.0, places=6)
        self.assertEqual(entry["time_interval"], time_interval)
        self.assertEqual(entry["axis_interval"], axis_interval)
        self.assertEqual(entry["drawing_ratio"], {"x": 1.5, "y": 0.8, "e": 1.2})
        self.assertEqual(len(entry["drawing_spacing"]), 3)
        self.assertTrue(all(value > 0 for value in entry["drawing_spacing"]))
        self.assertEqual(entry["axis_titles"][0]["texts"]["x"], "Kx 自定义")
        self.assertEqual(entry["axis_titles"][0]["positions"]["x"], [0.25, -0.15])
        self.assertEqual(
            document["environment"]["denoise"]["nodes"][0]["label"], GAUSSIAN_METHOD_NAME
        )

        # 保存后改动现场，重开应回到保存状态
        state.set_colormap(page_id, "magma")
        state.update_display_style(page_id, levels=(1.0, 2.0, 3.0))
        state.set_camera_pose(view_id, {"azimuth": 99.0, "elevation": 1.0, "roll": 0.0, "distance": 100.0})
        data_service.set_drawing_ratio(source_id, {"x": 1.0, "y": 1.0, "e": 1.0})
        pipeline.restore_state({"schema_version": 1, "nodes": []})
        self.assertTrue(canvas_state.restore_axis_title_state([{
            "page_id": page_id, "view": "3d", "axes": ["X", "Y", "E"],
            "texts": {"x": "改坏"}, "positions": {},
        }], replace=False))
        self.assertTrue(workspace.rename_page(page_id, "已改标题").ok)

        runtime2 = self.boot("g028-b", activate=False)
        persistence2 = runtime2.services.lookup(CORE_PERSISTENCE)
        workspace2 = runtime2.services.lookup(CORE_WORKSPACE)
        loaded = persistence2.load_recipe(str(recipe_path))
        self.assertTrue(loaded.ok, loaded.message)
        page2 = workspace2.list_pages()[0]
        self.assertEqual(page2.title, "视图页")
        view2 = next(view.view_id for view in workspace2.list_views() if view.page_id == page2.page_id)
        state2 = runtime2.services.lookup("builtin.display_controls.state")
        canvas2 = runtime2.services.lookup(CORE_CANVAS)
        canvas_state2 = runtime2.services.lookup("builtin.canvas.state")
        data2 = runtime2.services.lookup(CORE_DATA)
        pipeline2 = runtime2.services.lookup("builtin.denoise.pipeline")
        self.assertEqual(state2.colormap(page2.page_id), "viridis")
        self.assertEqual(
            [round(float(v), 3) for v in state2.display_style(page2.page_id)["levels"]],
            [12.0, 48.0, 88.0],
        )
        self.assertEqual(
            [list(point) for point in state2.display_style(page2.page_id)["opacity"]["points"]],
            [[0.0, 0.0], [0.4, 0.7], [1.0, 1.0]],
        )
        self.assertEqual(state2.camera_pose(view2), mouse_pose)
        restored_pose = canvas2.view_camera_pose(view2) or state2.camera_pose(view2)
        self.assertAlmostEqual(restored_pose["azimuth"], 12.0, places=6)
        self.assertAlmostEqual(restored_pose["distance"], 222.0, places=6)
        self.assertAlmostEqual(state2.rotation(view2).angle, 15.0, places=6)
        self.assertEqual(data2.drawing_ratio(page2.source_id).as_mapping(), ratio)
        restored_params = page2.provenance["params"]
        self.assertEqual(restored_params["time_interval"], time_interval)
        self.assertEqual(restored_params["axis_interval"], axis_interval)
        self.assertEqual(
            pipeline2.state_snapshot()["nodes"][0]["label"], GAUSSIAN_METHOD_NAME
        )
        exported_titles = canvas_state2.export_axis_title_state([page2.page_id])
        self.assertEqual(exported_titles[0]["texts"]["x"], "Kx 自定义")
        self.assertEqual(list(exported_titles[0]["positions"]["x"]), [0.25, -0.15])

    # ------------------------------------------------------------------ G2-030
    def test_two_loaded_recipes_keep_separate_language_and_literal_titles(self):
        source = self.boot("pub-source")
        _, _, home = self._setup_home(source, "paired-source.npz", frame_index=1)
        target = self.boot("pub-target", activate=False)
        workspace = target.services.lookup(CORE_WORKSPACE)
        persistence = target.services.lookup(CORE_PERSISTENCE)
        export = target.services.lookup("core.export")
        records = {}
        for code in ("de", "zh"):
            record = make_publication()
            record.update(language=code, overrides={"title_text": "手写标题 " + code, "xlabel_text": ""})
            document = source.services.lookup(CORE_PERSISTENCE).build_view_recipe(home.page_id, publication=record)
            path = self.tmp_root / f"plot-{code}.bsview.json"
            path.write_text(json.dumps(plain(document), ensure_ascii=False), encoding="utf-8")
            loaded = persistence.load_recipe(str(path))
            self.assertTrue(loaded.ok, loaded.message)
            added = [page.page_id for page in workspace.list_pages() if page.page_id not in records]
            self.assertEqual(len(added), 1)
            records[added[0]] = record
            self.assertEqual(persistence.restored_publication(), record)
        for page_id, record in records.items():
            self.assertEqual(export.capture_publication_snapshot(page_id).restored_publication, record)
        first = next(iter(records))
        self.assertTrue(workspace.delete_page(first).ok)
        self.assertEqual(persistence.restored_publication(first), {})

    def test_g2_030_load_recipe_is_new_source_transaction_with_rollback(self):
        runtime = self.boot("g030-a")
        fixture = write_synthetic_4d(self.tmp_root / "shared.npz")
        source_id = self._load_source(runtime, fixture["path"])
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        home = workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 1},
            title="目标页", open_view=True, activate=True,
        )
        self.assertTrue(home.ok, home.message)
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        recipe_path = self.tmp_root / "transaction.bsview.json"
        saved = persistence.save_recipe(str(recipe_path))
        self.assertTrue(saved.ok, saved.message)

        # 已有另一源与页面/视图的工作区：载入配方是新增来源，不破坏既有现场
        runtime2 = self.boot("g030-b", activate=False)
        other_fixture = write_synthetic_4d(self.tmp_root / "other.npz", shape=(5, 4, 3, 2))
        other_source = self._load_source(runtime2, other_fixture["path"], "已有源")
        workspace2 = runtime2.services.lookup(CORE_WORKSPACE)
        existing_page = workspace2.create_page(
            "builtin:home", source_id=other_source, params={"frame_index": 0},
            title="已有页", open_view=True, activate=True,
        )
        self.assertTrue(existing_page.ok, existing_page.message)
        existing_view_ids = {view.view_id for view in workspace2.list_views()}
        existing_page_before = copy.deepcopy(workspace2.get_page(existing_page.page_id))
        persistence2 = runtime2.services.lookup(CORE_PERSISTENCE)
        loaded = persistence2.load_recipe(str(recipe_path))
        self.assertTrue(loaded.ok, loaded.message)
        pages_after = list(workspace2.list_pages())
        self.assertEqual(len(pages_after), 2)
        new_pages = [page for page in pages_after if page.page_id != existing_page.page_id]
        self.assertEqual(len(new_pages), 1)
        self.assertNotEqual(new_pages[0].page_id, existing_page.page_id)
        self.assertEqual(
            workspace2.get_page(existing_page.page_id).provenance,
            existing_page_before.provenance,
        )
        self.assertIn(existing_page.page_id, {page.page_id for page in workspace2.list_pages()})
        self.assertTrue(existing_view_ids.issubset({view.view_id for view in workspace2.list_views()}))
        self.assertEqual(len(workspace2.list_sources()), 2)

        # 取消/失败不新增来源、不改现场：预检失败（页面参数非法）在隔离阶段被拒绝
        bad_doc = json.loads(recipe_path.read_text(encoding="utf-8"))
        bad_doc["pages"][0]["payload"] = {"frame_index": 1, "time_range": [0, 1]}
        page_doc_id = bad_doc["pages"][0]["page_id"]
        payload = bad_doc["pages"][0]["payload"]
        params_digest = __import__(
            "bandscope.builtin.persistence.codec", fromlist=["stable_digest"]
        ).stable_digest(payload)
        node = bad_doc["recipes"][page_doc_id]
        node["params"] = copy.deepcopy(payload)
        node["params_digest"] = params_digest
        node.pop("recipe_id", None)
        from bandscope.builtin.persistence.codec import stable_digest
        node["recipe_id"] = stable_digest(node)
        bad_doc["results"][page_doc_id]["recipe_id"] = node["recipe_id"]
        bad_doc["results"][page_doc_id]["params_digest"] = params_digest
        bad_doc["state_digest"] = schema8_state_digest(bad_doc)
        bad_path = self.tmp_root / "bad-page.bsview.json"
        bad_path.write_text(json.dumps(bad_doc, ensure_ascii=False), encoding="utf-8")
        counts_before = (
            len(workspace2.list_sources()),
            len(workspace2.list_pages()),
            len(workspace2.list_views()),
            workspace2.active_source_id(),
        )
        rejected = persistence2.load_recipe(str(bad_path))
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.code, ErrorCode.INVALID_PARAMS.value)
        self.assertEqual(
            (
                len(workspace2.list_sources()),
                len(workspace2.list_pages()),
                len(workspace2.list_views()),
                workspace2.active_source_id(),
            ),
            counts_before,
        )

        # 多页面/多来源配方：页面登记阶段中途失败，必须回滚已建页面与本次新加载来源
        runtime3 = self.boot("g030-c", activate=False)
        fixture_a = write_synthetic_4d(self.tmp_root / "fresh-a.npz")
        fixture_b = write_synthetic_4d(self.tmp_root / "fresh-b.npz", shape=(5, 4, 3, 2))
        source_a3 = self._load_source(runtime3, fixture_a["path"], "新源A")
        source_b3 = self._load_source(runtime3, fixture_b["path"], "新源B")
        workspace3 = runtime3.services.lookup(CORE_WORKSPACE)
        page_a3 = workspace3.create_page(
            "builtin:home", source_id=source_a3, params={"frame_index": 1},
            title="新主页A", open_view=True, activate=True,
        )
        self.assertTrue(page_a3.ok, page_a3.message)
        page_b3 = workspace3.create_page(
            "builtin:home", source_id=source_b3, params={"frame_index": 0},
            title="新主页B", open_view=True, activate=False,
        )
        self.assertTrue(page_b3.ok, page_b3.message)
        persistence3 = runtime3.services.lookup(CORE_PERSISTENCE)
        path_a3 = self.tmp_root / "multi-a.bsview.json"
        path_b3 = self.tmp_root / "multi-b.bsview.json"
        saved_a3 = persistence3.save_recipe(str(path_a3), page_id=page_a3.page_id)
        self.assertTrue(saved_a3.ok, saved_a3.message)
        saved_b3 = persistence3.save_recipe(str(path_b3), page_id=page_b3.page_id)
        self.assertTrue(saved_b3.ok, saved_b3.message)
        doc_a3 = json.loads(path_a3.read_text(encoding="utf-8"))
        doc_b3 = json.loads(path_b3.read_text(encoding="utf-8"))
        multi_pages = copy.deepcopy(doc_a3["pages"]) + copy.deepcopy(doc_b3["pages"])
        multi_sources = copy.deepcopy(doc_a3["sources"]) + copy.deepcopy(doc_b3["sources"])
        self.assertEqual((len(multi_pages), len(multi_sources)), (2, 2))
        multi_views = copy.deepcopy(doc_a3["views"]) + copy.deepcopy(doc_b3["views"])
        for slot, view in enumerate(multi_views):
            view["slot_index"] = slot
            view["is_focused"] = slot == len(multi_views) - 1
        multi_doc = {
            "format": doc_b3["format"],
            "schema_version": 8,
            "app_version": doc_b3["app_version"],
            "pages": multi_pages,
            "sources": multi_sources,
            "views": multi_views,
            "recipes": {**copy.deepcopy(doc_a3["recipes"]), **copy.deepcopy(doc_b3["recipes"])},
            "scopes": copy.deepcopy(doc_b3.get("scopes") or {}),
            "results": {**copy.deepcopy(doc_a3["results"]), **copy.deepcopy(doc_b3["results"])},
            "environment": copy.deepcopy(doc_b3.get("environment") or {}),
            "view_state": copy.deepcopy(doc_b3.get("view_state") or {}),
            "extra": copy.deepcopy(doc_b3["extra"]),
        }
        multi_doc["state_digest"] = schema8_state_digest(multi_doc)
        multi_path = self.tmp_root / "multi-source-recipe.bsview.json"
        multi_path.write_text(json.dumps(multi_doc, ensure_ascii=False), encoding="utf-8")

        original_create = workspace2.create_page
        calls = {"count": 0, "created": []}

        def failing_create(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 2:
                from bandscope.contracts.services import WorkspaceReceipt
                return WorkspaceReceipt(
                    ok=False, code="injected_failure", message="注入的建页失败"
                )
            receipt = original_create(*args, **kwargs)
            if getattr(receipt, "ok", False):
                calls["created"].append(receipt.page_id)
            return receipt

        before_failure_pages = {
            page.page_id: copy.deepcopy(page) for page in workspace2.list_pages()
        }
        before_failure_views = {view.view_id for view in workspace2.list_views()}
        before_failure_sources = {
            source.source_id: copy.deepcopy(source) for source in workspace2.list_sources()
        }
        before_failure_active = workspace2.active_source_id()
        with patch.object(workspace2, "create_page", side_effect=failing_create):
            failed = persistence2.load_recipe(str(multi_path))
        self.assertFalse(failed.ok)
        self.assertEqual(failed.code, "injected_failure")
        # 确实先成功建出第一页，再在第二页失败（分步回滚，而非首步即败）
        self.assertEqual(calls["count"], 2)
        self.assertEqual(len(calls["created"]), 1)
        self.assertIsNone(workspace2.get_page(calls["created"][0]))
        # 第一部分已写入的页面/视图/来源全部回滚，工作区与失败前逐项一致
        after_pages = {page.page_id: page for page in workspace2.list_pages()}
        self.assertEqual(set(after_pages), set(before_failure_pages))
        for page_id, before in before_failure_pages.items():
            self.assertEqual(after_pages[page_id].provenance, before.provenance)
            self.assertEqual(after_pages[page_id].title, before.title)
        self.assertEqual({view.view_id for view in workspace2.list_views()}, before_failure_views)
        after_sources = {source.source_id: source for source in workspace2.list_sources()}
        self.assertEqual(set(after_sources), set(before_failure_sources))
        for source_id, before in before_failure_sources.items():
            self.assertEqual(after_sources[source_id].file_path, before.file_path)
        self.assertEqual(workspace2.active_source_id(), before_failure_active)
        self.assertEqual(len(workspace2.list_sources()), 2)

    # ------------------------------------------------------------------ G2-034
    def test_g2_034_build_view_recipe_for_publication_snapshot(self):
        runtime = self.boot("g034-a")
        fixture, source_id, created = self._setup_home(runtime, "pub.npz", frame_index=1)
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        publication = make_publication()
        document = persistence.build_view_recipe(created.page_id, publication=publication)
        self.assertEqual(document["schema_version"], RECIPE_SCHEMA_VERSION)
        self.assertEqual(document["publication"], publication)
        self.assertEqual(len(document["pages"]), 1)
        self.assertEqual(document["view_state"]["pages"][created.page_id]["colormap"], "magma")
        self.assertTrue(document["state_digest"])
        # 与导出成对写出相同的追加方式：修改 publication/image_filename，摘要保持有效
        paired = copy.deepcopy(document)
        paired["publication"] = make_publication()
        paired["image_filename"] = "figure.png"
        self.assertEqual(schema8_state_digest(paired), document["state_digest"])
        from bandscope.core.view_recipe import ViewRecipeDocument
        # 与导出插件 recipe_export 相同的写出路径必须接受该文档
        ViewRecipeDocument(copy.deepcopy(paired)).dumps()
        sidecar = self.tmp_root / "paired.bsview.json"
        sidecar.write_text(json.dumps(plain(paired), ensure_ascii=False), encoding="utf-8")
        runtime2 = self.boot("g034-b", activate=False)
        persistence2 = runtime2.services.lookup(CORE_PERSISTENCE)
        loaded = persistence2.load_recipe(str(sidecar))
        self.assertTrue(loaded.ok, loaded.message)
        new_page = runtime2.services.lookup(CORE_WORKSPACE).list_pages()[0]
        self.assertEqual(
            persistence2.restored_publication(new_page.page_id)["style_id"],
            publication["style_id"],
        )
        with self.assertRaises(BandScopeError):
            persistence.build_view_recipe("missing-page-id")
        sidecar_image = self.tmp_root / "figure.png"
        sidecar_image.write_bytes(b"png")
        saved_sidecar = persistence.save_recipe_sidecar(str(sidecar_image), page_id=created.page_id)
        self.assertTrue(saved_sidecar.ok, saved_sidecar.message)
        self.assertTrue(Path(str(sidecar_image) + ".bsview.json").is_file())

    # ------------------------------------------------------------------ G2-035
    def test_g2_035_entry_feedback_shared_dialog_and_placeholder(self):
        runtime = self.boot("g035")
        fixture, source_id, created = self._setup_home(runtime, "entry.npz", frame_index=1)
        instance = runtime.active_instance("builtin.persistence")
        ctx = instance.context
        workspace = runtime.services.lookup(CORE_WORKSPACE)

        # 共享文件对话框与自动后缀
        from bandscope.ui.file_dialogs import RememberingFileDialog
        target = self.tmp_root / "feedback-recipe"
        with patch.object(
            RememberingFileDialog,
            "getSaveFileName",
            return_value=(str(target), ""),
        ) as get_save:
            chosen = persistence_entry._choose_save_path()
        self.assertTrue(get_save.called)
        self.assertEqual(chosen, str(target) + ".bsview.json")
        with patch.object(
            RememberingFileDialog,
            "getOpenFileName",
            return_value=("", ""),
        ) as get_open:
            self.assertEqual(persistence_entry._choose_load_path(), "")
        self.assertTrue(get_open.called)

        calls = []
        result = persistence_entry._run_save_recipe(
            ctx,
            dialog=lambda: str(target),
            feedback=lambda ok, message, ids=(): calls.append((ok, message, tuple(ids))),
        )
        self.assertTrue(result[0], result)
        self.assertTrue(calls and calls[-1][0] is True)
        saved_path = self.tmp_root / "feedback-recipe.bsview.json"
        self.assertTrue(saved_path.is_file())

        # 取消不提示
        calls.clear()
        cancelled = persistence_entry._run_save_recipe(
            ctx,
            dialog=lambda: "",
            feedback=lambda ok, message, ids=(): calls.append((ok, message, ids)),
        )
        self.assertIsNone(cancelled)
        self.assertEqual(calls, [])

        # 写失败：回执失败且文件不产生
        blocker = self.tmp_root / "blocker"
        blocker.write_text("x", encoding="utf-8")
        bad_target = blocker / "nested.bsview.json"
        calls.clear()
        failed = persistence_entry._run_save_recipe(
            ctx,
            dialog=lambda: str(bad_target),
            feedback=lambda ok, message, ids=(): calls.append((ok, message, ids)),
        )
        self.assertFalse(failed[0])
        self.assertTrue(calls and calls[-1][0] is False)
        self.assertIn("失败", calls[-1][1])

        # 载入非法 JSON：失败提示且现场不变
        invalid_path = self.tmp_root / "invalid.bsview.json"
        invalid_path.write_text("{not json", encoding="utf-8")
        before = (len(workspace.list_sources()), len(workspace.list_pages()))
        calls.clear()
        loaded_bad = persistence_entry._run_load_recipe(
            ctx,
            dialog=lambda: str(invalid_path),
            feedback=lambda ok, message, ids=(): calls.append((ok, message, ids)),
        )
        self.assertFalse(loaded_bad[0])
        self.assertTrue(calls and calls[-1][0] is False)
        self.assertEqual((len(workspace.list_sources()), len(workspace.list_pages())), before)

        # 载入缺失插件配方：回执成功且占位提示对用户可见
        missing_doc = {
            "format": "bandscope.view",
            "schema_version": 8,
            "pages": [{
                "page_id": "missing-entry", "parent_page_id": None,
                "page_kind": "probe:entry_missing", "owner_plugin_id": "probe.owner",
                "plugin_version": "1.0.0", "plugin_schema_version": 1,
                "title": "缺插件页", "display_state": {}, "payload": {"a": 1},
                "provenance": {},
            }],
            "sources": [],
            "views": [{
                "view_id": "v1", "slot_index": 0, "view_state": "bound",
                "page_id": "missing-entry", "source_id": None,
                "is_focused": True, "is_zoomed": False,
            }],
            "extra": {"target_page_id": "missing-entry"},
        }
        missing_path = self.tmp_root / "missing-entry.bsview.json"
        missing_path.write_text(json.dumps(missing_doc, ensure_ascii=False), encoding="utf-8")
        calls.clear()
        loaded_missing = persistence_entry._run_load_recipe(
            ctx,
            dialog=lambda: str(missing_path),
            feedback=lambda ok, message, ids=(): calls.append((ok, message, tuple(ids))),
        )
        self.assertTrue(loaded_missing[0], loaded_missing)
        self.assertTrue(calls and calls[-1][0] is True)
        self.assertIn("占位", calls[-1][1])
        placeholder_pages = [
            page for page in workspace.list_pages() if page.page_kind == "probe:entry_missing"
        ]
        self.assertEqual(len(placeholder_pages), 1)

        # 反馈辅助：占位提示以 warning 级别可见
        shown = []

        class _FakeShell:
            def show_toast(self, level, message, **_kwargs):
                shown.append((level, message))

        class _FakeCtx:
            def get_service(self, service_id, required=False):
                return _FakeShell() if service_id == CORE_SHELL else None

        persistence_entry._show_feedback(
            _FakeCtx(), True, "配方已载入（1 个页面，1 个缺失插件占位）。", ("p1",)
        )
        self.assertTrue(shown)
        self.assertEqual(shown[-1][0], "warning")
        self.assertIn("缺失插件占位", shown[-1][1])

    # ------------------------------------------------------------------ G2-036
    def test_g2_036_legacy_schema7_restores_view_camera_environment_results_publication(self):
        from tests.support.view_recipe import recipe_document, synthetic_npz
        from bandscope.core.view_recipe import ViewRecipeDocument

        fixture = self.tmp_root / "legacy_data.npz"
        synthetic_npz(str(fixture))
        _core, legacy = recipe_document(str(fixture))
        migrated = ViewRecipeDocument(copy.deepcopy(legacy)).validate().data
        migrated["schema_version"] = 7
        view_state = dict(migrated.get("view_state") or {})
        style = new_display_style(
            levels=(5.0, 45.0, 90.0),
            opacity_mode="linear",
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
                "page_id": "home",
                "view": "3d",
                "axes": ["X", "Y", "E"],
                "texts": {"x": "Kx legacy", "y": "Ky legacy"},
                "positions": {"x": [0.2, -0.2]},
            }],
            "limits": {"xlim": [0.0, 5.0], "ylim": [0.0, 2.5]},
            "drawing_ratio": {"x": 1.5, "y": 0.75, "e": 2.0},
            "drawing_spacing": [1.0, 1.0, 1.0],
        })
        migrated["view_state"] = view_state
        nodes = make_denoise_nodes()
        migrated["environment"] = {
            "denoise_methods": copy.deepcopy(nodes),
            "denoise_controls": {"nodes": copy.deepcopy(nodes)},
            "rotation_angle": 0,
        }
        migrated["results"] = {
            "home": {
                "params": {"foo": 1},
                "context": {"answer": [1, 2, 3]},
                "environment": {},
                "plugins": [],
            }
        }
        migrated["publication"] = make_publication()
        migrated["state_digest"] = state_digest(migrated)
        legacy_path = self.tmp_root / "legacy-schema7.bsview.json"
        legacy_path.write_text(ViewRecipeDocument(migrated).dumps(), encoding="utf-8")
        written = json.loads(legacy_path.read_text(encoding="utf-8"))
        source_old_id = migrated["primary_source_id"]
        self.assertNotIn("path", written["sources"][source_old_id])

        runtime = self.boot("g036-a", activate=False)
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        loaded = persistence.load_recipe(str(legacy_path), relocate=lambda _info: str(fixture))
        self.assertTrue(loaded.ok, loaded.message)
        self.assertEqual(loaded.migrated_from, 7)
        pages = list(workspace.list_pages())
        self.assertEqual(len(pages), 1)
        page = pages[0]
        source = workspace.list_sources()[0]
        params = page.provenance["params"]
        self.assertEqual([round(float(v), 3) for v in params["display_style"]["levels"]], [5.0, 45.0, 90.0])
        self.assertEqual(params["colormap"], "viridis")
        self.assertEqual(params["camera_pose"]["azimuth"], 33.0)
        self.assertEqual(params["time_range"], [0, 2])
        view = next(v for v in workspace.list_views() if v.page_id == page.page_id)
        state = runtime.services.lookup("builtin.display_controls.state")
        self.assertAlmostEqual(state.camera_pose(view.view_id)["azimuth"], 33.0, places=6)
        data_service = runtime.services.lookup(CORE_DATA)
        self.assertEqual(
            data_service.drawing_ratio(source.source_id).as_mapping(),
            {"x": 1.5, "y": 0.75, "e": 2.0},
        )
        canvas_state = runtime.services.lookup("builtin.canvas.state")
        restored_titles = canvas_state.export_axis_title_state([page.page_id])
        self.assertEqual(restored_titles[0]["texts"]["x"], "Kx legacy")
        pipeline = runtime.services.lookup("builtin.denoise.pipeline")
        self.assertEqual(
            pipeline.state_snapshot()["nodes"][0]["label"], GAUSSIAN_METHOD_NAME
        )
        self.assertEqual(
            persistence.restored_results(page.page_id)["context"], {"answer": [1, 2, 3]}
        )
        self.assertEqual(
            persistence.restored_publication(page.page_id)["style_id"],
            "3d_minimal",
        )

        # 旧 Schema 摘要校验仍生效：篡改后不加载、不改现场
        raw = json.loads(legacy_path.read_text(encoding="utf-8"))
        raw["view_state"]["levels"] = [0.0, 10.0, 20.0]
        tampered_path = self.tmp_root / "legacy-tampered.bsview.json"
        tampered_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        runtime2 = self.boot("g036-b", activate=False)
        persistence2 = runtime2.services.lookup(CORE_PERSISTENCE)
        workspace2 = runtime2.services.lookup(CORE_WORKSPACE)
        tampered = persistence2.load_recipe(str(tampered_path), relocate=lambda _info: str(fixture))
        self.assertFalse(tampered.ok)
        self.assertEqual(tampered.code, ErrorCode.RECIPE_INVALID.value)
        self.assertEqual(len(workspace2.list_pages()), 0)
        self.assertEqual(len(workspace2.list_sources()), 0)

    # ------------------------------------------------------------------ G2-005
    def test_g2_005_open_data_entry_accepts_bsview_recipe(self):
        self.assertIn(".bsview.json", OPEN_FILE_FILTER)
        runtime = self.boot("g005-a")
        fixture = write_synthetic_4d(self.tmp_root / "open.npz")
        source_id = self._load_source(runtime, fixture["path"])
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        created = workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 1},
            title="打开入口页", open_view=True, activate=True,
        )
        self.assertTrue(created.ok, created.message)
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        recipe_path = self.tmp_root / "open-entry.bsview.json"
        self.assertTrue(persistence.save_recipe(str(recipe_path)).ok)

        runtime2 = self.boot("g005-b", activate=False)
        workspace2 = runtime2.services.lookup(CORE_WORKSPACE)
        data_instance = runtime2.active_instance("builtin.data")
        controller = ui_bridge.controller_for(data_instance.context)
        self.assertIsNotNone(controller)
        button = OpenDataButton(None, controller)
        self.addCleanup(button.deleteLater)
        button.file_picker = lambda _parent: str(recipe_path)
        button.click()
        # 复现文件载入是同步分支；仍处理事件以完成控件通知
        self.app.processEvents()
        self.assertFalse(button.is_loading)
        outcome = button.last_outcome
        self.assertIsNotNone(outcome)
        self.assertFalse(outcome.cancelled)
        self.assertTrue(outcome.receipt is not None and outcome.receipt.ok, outcome.receipt)
        self.assertEqual(len(workspace2.list_sources()), 1)
        self.assertEqual([page.title for page in workspace2.list_pages()], ["打开入口页"])
        self.assertNotIn("不支持", outcome.message)
        self.assertTrue(all("不支持" not in text for _level, text in controller.notices))

        # 非法复现文件经同一入口返回失败而不是「不支持的数据文件类型」
        bad_path = self.tmp_root / "broken.bsview.json"
        bad_path.write_text("{broken", encoding="utf-8")
        count_before = len(workspace2.list_pages())
        bad_outcome = controller.open_source_file(None, str(bad_path))
        self.assertFalse(bad_outcome.receipt.ok)
        self.assertIn("无法载入视图复现文件", bad_outcome.message)
        self.assertEqual(len(workspace2.list_pages()), count_before)


def document_with(document: dict) -> dict:
    return plain(copy.deepcopy(document))


if __name__ == "__main__":
    unittest.main()
