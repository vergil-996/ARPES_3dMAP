# -*- coding: utf-8 -*-
"""R8-PersistenceExport 持久化测试：Schema 8 迁移、来源恢复、缺插件无损占位与恢复。"""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from typing import Mapping

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.errors import ErrorCode, ManifestError
from bandscope.contracts.persistence import RECIPE_SCHEMA_VERSION
from bandscope.contracts.plugin import BandScopePlugin, PluginOrigin
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_EXPORT,
    CORE_PERSISTENCE,
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_AGENT_TOOLS,
    EXT_EXPORTERS,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
)
from bandscope.core.view_recipe import (
    RecipeError,
    migrate_document_to_schema8,
    state_digest,
    validate_recipe_schema8,
)
from bandscope.kernel.lifecycle import KernelRuntime
from tests.builtin.test_persistence_support import prepare_runtime_data_root, write_synthetic_4d


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def process_events(app: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def _minimal_legacy_document() -> dict:
    """构造一份最小合法 Schema 1 旧版配方（纯合成，不依赖旧主窗口）。"""
    from bandscope.core.view_recipe import FORMAT, digest, plain

    sha = "a" * 64
    source_id = "legacy-source"
    params = {"control_state": {"image": {"slider_time": {"value": 0}}}}
    node = plain({
        "operation": "home",
        "operation_version": 1,
        "source_id": source_id,
        "inputs": [],
        "params": params,
    })
    key = digest(node)
    document = plain({
        "format": FORMAT,
        "schema_version": 1,
        "app_version": "1.0.0",
        "primary_source_id": source_id,
        "sources": {
            source_id: {
                "source_id": source_id,
                "sha256": sha,
                "size": 128,
                "layout": {},
            }
        },
        "recipes": {key: node},
        "pages": [{
            "page_id": "home",
            "title": "原始视图",
            "page_kind": "home",
            "source_page_id": None,
            "params": copy.deepcopy(params),
            "recipe_id": key,
        }],
        "home_page_id": "home",
        "target_page_id": "home",
        "scopes": {
            "full": {
                "scope_id": "full",
                "is_full": True,
                "full_shape": [4, 3, 5, 4],
                "ranges": None,
                "generation": 0,
            }
        },
        "environment": {"denoise_methods": [], "denoise_controls": {}},
        "view_state": {},
        "publication": {},
        "results": {},
    })
    document["state_digest"] = state_digest(document)
    return document


class _ProbeViewController:
    def __init__(self, view_id, page, parent_widget):
        from PyQt5.QtWidgets import QLabel, QVBoxLayout, QWidget

        parent = parent_widget if isinstance(parent_widget, QWidget) else None
        self.view_id = view_id
        self.page = page
        self.disposed = 0
        self._widget = QWidget(parent)
        self._widget.setObjectName("probe_missing_owner_widget")
        layout = QVBoxLayout(self._widget)
        self.label = QLabel("真实插件页面", self._widget)
        self.label.setObjectName("probe_missing_owner_label")
        layout.addWidget(self.label)

    def widget(self):
        return self._widget

    def export_view_state(self):
        return {"schema_version": 1}

    def restore_view_state(self, state):
        return None

    def dispose(self):
        if self.disposed:
            return
        self.disposed += 1
        widget = self._widget
        self._widget = None
        if widget is not None:
            try:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
            except RuntimeError:
                pass


class ProbePageProvider:
    def __init__(self, page_kind: str, *, export_formats: Tuple[str, ...] = ()):
        self.page_kind = page_kind
        self.display_name = "探针自定义页"
        self.requires_source = False
        self.can_duplicate = True
        self.surface_kind = "custom_widget"
        self.export_formats = tuple(export_formats)
        self.owner_plugin_id = "probe.missing_owner"
        self.controllers = []

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: Any) -> Dict[str, Any]:
        return copy.deepcopy(dict(init_args.get("params") or {}))

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> Any:
        return None

    def create_view_controller(self, view_id: str, page: Any, parent_widget: Any, ctx: Any) -> Any:
        controller = _ProbeViewController(view_id, page, parent_widget)
        self.controllers.append(controller)
        return controller

    def serialize_page(self, page: Any) -> Dict[str, Any]:
        provenance = getattr(page, "provenance", {}) or {}
        params = provenance.get("params") if isinstance(provenance, Mapping) else {}
        result = copy.deepcopy(dict(params)) if isinstance(params, Mapping) else {}
        result.pop("__bandscope_page_envelope__", None)
        result.pop("__bandscope_missing_plugin_envelope__", None)
        return result

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        return copy.deepcopy(dict(payload or {}))

    def export_payload(self, page: Any, format_id: str, data: Any) -> Any:
        raise NotImplementedError("probe no payload")


class ProbePagePlugin(BandScopePlugin):
    def __init__(self, page_kind: str, *, owner_id: str = "probe.missing_owner", export_formats: Tuple[str, ...] = ()):
        self.page_kind = page_kind
        self.owner_id = owner_id
        self.export_formats = tuple(export_formats)
        self.provider: Optional[ProbePageProvider] = None
        self.ctx = None
        self.deactivated = 0

    def activate(self, ctx: Any) -> None:
        self.ctx = ctx
        self.provider = ProbePageProvider(self.page_kind, export_formats=self.export_formats)
        self.provider.owner_plugin_id = self.owner_id
        ctx.contribute(EXT_PAGE_TYPES, self.provider)

    def deactivate(self) -> None:
        self.deactivated += 1
        self.ctx = None


class ViewRecipeSchema8MigrationTests(unittest.TestCase):
    def test_schema_1_to_8_is_deterministic_and_lossless(self):
        legacy = _minimal_legacy_document()
        first = migrate_document_to_schema8(copy.deepcopy(legacy))
        second = migrate_document_to_schema8(copy.deepcopy(legacy))
        self.assertEqual(first, second)
        self.assertEqual(first["schema_version"], RECIPE_SCHEMA_VERSION)
        self.assertEqual(first["pages"][0]["page_kind"], "builtin:home")
        self.assertEqual(first["pages"][0]["owner_plugin_id"], "builtin.display_controls")
        from bandscope.core.view_recipe import ViewRecipeDocument
        migrated7 = ViewRecipeDocument(copy.deepcopy(legacy)).validate().data
        self.assertEqual(first["pages"][0]["payload"], migrated7["pages"][0]["params"])
        self.assertEqual(first["pages"][0]["payload"]["control_state"]["image"]["slider_time"]["value"], 0)
        self.assertEqual(first["extra"]["migrated_from_schema"], 1)
        self.assertEqual(first["sources"][0]["source_id"], "legacy-source")
        # Schema 8 幂等校验
        self.assertEqual(validate_recipe_schema8(first), first)
        self.assertEqual(migrate_document_to_schema8(first), first)
        # 迁移产物必须封上 Schema 8 科学状态摘要，旧格式文件才能通过完整性校验
        from bandscope.builtin.persistence.codec import (
            schema8_state_digest,
            validate_schema8_integrity,
        )
        self.assertEqual(first["state_digest"], schema8_state_digest(first))
        validate_schema8_integrity(first)

    def test_schema8_validation_rejects_duplicate_or_dangling_pages(self):
        doc = {
            "format": "bandscope.view",
            "schema_version": 8,
            "pages": [{
                "page_id": "p1", "parent_page_id": None, "page_kind": "probe:custom",
                "owner_plugin_id": "probe.owner", "plugin_version": "1.0.0",
                "plugin_schema_version": 1, "title": "T",
                "display_state": {}, "payload": {}, "provenance": {},
            }],
            "sources": [], "views": [], "extra": {},
        }
        self.assertEqual(validate_recipe_schema8(doc)["pages"][0]["page_id"], "p1")
        duplicate = copy.deepcopy(doc)
        duplicate["pages"].append(copy.deepcopy(duplicate["pages"][0]))
        with self.assertRaises(RecipeError):
            validate_recipe_schema8(duplicate)
        dangling = copy.deepcopy(doc)
        dangling["pages"][0]["parent_page_id"] = "missing"
        with self.assertRaises(RecipeError):
            validate_recipe_schema8(dangling)
        with self.assertRaises(RecipeError):
            validate_recipe_schema8({"schema_version": 99, "pages": []})

    def test_schema8_integrity_requires_digest_except_legacy_documents(self):
        from bandscope.builtin.persistence.codec import (
            RecipeLoadError,
            is_legacy_schema8_document,
            read_recipe_file,
            schema8_state_digest,
            validate_schema8_integrity,
        )

        page = {
            "page_id": "p1", "parent_page_id": None, "page_kind": "builtin:home",
            "owner_plugin_id": "builtin.display_controls", "plugin_version": "2.0.0",
            "plugin_schema_version": 1, "title": "T",
            "display_state": {}, "payload": {"frame_index": 1},
            "provenance": {"source_id": "s1"},
        }
        modern = {
            "format": "bandscope.view",
            "schema_version": 8,
            "app_version": "2.0.0",
            "pages": [page],
            "sources": [{"source_id": "s1", "sha256": "a" * 64, "size": 1, "layout": {}}],
            "views": [{
                "view_id": "v1", "slot_index": 0, "view_state": "bound",
                "page_id": "p1", "source_id": "s1", "is_focused": True, "is_zoomed": False,
            }],
            "recipes": {},
            "results": {},
            "environment": {"denoise_methods": []},
            "view_state": {"pages": {}},
            "extra": {"target_page_id": "p1"},
        }
        modern["state_digest"] = schema8_state_digest(modern)
        validate_schema8_integrity(modern)
        self.assertFalse(is_legacy_schema8_document(modern))

        missing = copy.deepcopy(modern)
        missing.pop("state_digest")
        self.assertFalse(is_legacy_schema8_document(missing))
        with self.assertRaises(RecipeLoadError):
            validate_schema8_integrity(missing)

        stale = copy.deepcopy(modern)
        stale["pages"][0]["payload"]["frame_index"] = 2
        with self.assertRaises(RecipeLoadError):
            validate_schema8_integrity(stale)

        legacy = {
            "format": "bandscope.view",
            "schema_version": 8,
            "app_version": "2.0.0",
            "pages": [{
                "page_id": "legacy-p1", "parent_page_id": None,
                "page_kind": "probe:handwritten", "owner_plugin_id": "probe.owner",
                "plugin_version": "1.0.0", "plugin_schema_version": 1,
                "title": "手写旧文档", "display_state": {}, "payload": {"a": 1},
                "provenance": {},
            }],
            "sources": [],
            "views": [],
            "extra": {"target_page_id": "legacy-p1"},
        }
        self.assertTrue(is_legacy_schema8_document(legacy))
        validate_schema8_integrity(legacy)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            missing_path = root / "modern-missing-digest.bsview.json"
            missing_path.write_text(json.dumps(missing, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(RecipeLoadError):
                read_recipe_file(str(missing_path))
            stale_path = root / "modern-stale-digest.bsview.json"
            stale_path.write_text(json.dumps(stale, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(RecipeLoadError):
                read_recipe_file(str(stale_path))
            legacy_path = root / "legacy-missing-digest.bsview.json"
            legacy_path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
            loaded, original = read_recipe_file(str(legacy_path))
            self.assertIsNone(original)
            self.assertEqual(loaded["pages"][0]["page_id"], "legacy-p1")


class PersistencePluginRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-r8-persist-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=4)
        self._tmp.cleanup()

    def _boot(self, *, data_name: str = "data"):
        data_root = prepare_runtime_data_root(self.tmp_root, data_name)
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.message)
        self.assertIn("builtin.persistence", receipt.activated, receipt.to_dict())
        self.assertIn("builtin.export", receipt.activated, receipt.to_dict())
        return runtime

    def _load_synthetic(self, runtime, name: str = "synthetic.npz"):
        shell = runtime.services.lookup(CORE_SHELL)
        fixture = write_synthetic_4d(self.tmp_root / name)
        # 本文件测的是持久化往返：页面与视图由用例自己建立，因此显式关闭
        # 「加载后自动建主页」（第 3 阶段起 shell 命令默认 auto_open=True）。
        command = shell.execute_command(
            "builtin.data.load_source",
            path=str(fixture["path"]),
            display_name="合成 4D",
            auto_open=False,
        )
        self.assertTrue(command.ok, command)
        self.assertTrue(command.result.ok, command.result)
        self.assertEqual(command.result.code, ErrorCode.OK.value)
        return fixture, command.result.source_id

    def test_boot_and_contributions(self):
        runtime = self._boot()
        statuses = {item["service_id"]: item for item in runtime.core_service_status()}
        for service_id in (CORE_PERSISTENCE, CORE_EXPORT):
            self.assertTrue(statuses[service_id]["active"], statuses[service_id])
            self.assertTrue(statuses[service_id]["healthy"], statuses[service_id])
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        self.assertEqual(persistence.schema_version(), 8)
        self.assertTrue(persistence.health_check())
        export = runtime.services.lookup(CORE_EXPORT)
        self.assertTrue(export.health_check())

        slots = tuple(runtime.extensions.contributions(EXT_UI_SLOTS))
        recipe_items = [item for item in slots if getattr(item, "anchor", None) and item.anchor.relative_to == "anchor:ctx.recipe"]
        self.assertGreaterEqual(len(recipe_items), 1)
        top_items = [item for item in slots if getattr(item, "slot_id", "") == "top_toolbar.right"]
        anchors = {getattr(getattr(item, "anchor", None), "relative_to", "") for item in top_items}
        self.assertIn("anchor:tb.export", anchors)
        self.assertIn("anchor:tb.blender", anchors)
        tool_items = [item for item in slots if getattr(item, "anchor", None) and item.anchor.relative_to == "anchor:tool.export"]
        self.assertGreaterEqual(len(tool_items), 1)
        exporters = {getattr(item, "exporter_id", "") for item in runtime.extensions.contributions(EXT_EXPORTERS)}
        self.assertTrue({
            "builtin.export.tabular",
            "builtin.export.publication",
            "builtin.export.calibrated",
            "builtin.export.blender_project",
        }.issubset(exporters))
        agent_tools = {getattr(item, "tool_id", "") for item in runtime.extensions.contributions(EXT_AGENT_TOOLS)}
        self.assertTrue({"builtin.persistence:save_recipe", "builtin.persistence:load_recipe"}.issubset(agent_tools))
        self.assertTrue({
            "builtin.export:export_page",
            "builtin.export:list_formats",
            "builtin.export:export_blender_recipe",
        }.issubset(agent_tools))

        # 工厂可离屏创建控件且不读真实注册表/数据
        shell_service = runtime.services.lookup(CORE_SHELL)
        ctx = runtime.active_instance("builtin.export").context
        from bandscope.builtin.export.ui import export_toolbar_widget, blender_toolbar_widget, tool_export_widget
        button = export_toolbar_widget(None, ctx)
        self.assertEqual(button.objectName(), "export_toolbar_button")
        self.assertIsNotNone(blender_toolbar_widget(None, ctx))
        self.assertIsNotNone(tool_export_widget(None, ctx))
        button.deleteLater()
        self.assertIsNotNone(shell_service)

    def test_save_load_roundtrip_restores_source_and_skips_empty_views(self):
        runtime = self._boot()
        fixture, source_id = self._load_synthetic(runtime)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        created = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": 1},
            title="主页",
            open_view=True,
            activate=True,
        )
        self.assertTrue(created.ok, created.message)
        empty = workspace.open_empty_view(activate=False)
        self.assertTrue(empty.ok, empty.message)
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        recipe_path = self.tmp_root / "recipe schema 8.bsview.json"
        receipt = persistence.save_recipe(str(recipe_path))
        self.assertTrue(receipt.ok, receipt.message)
        saved = json.loads(recipe_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["schema_version"], 8)
        self.assertEqual(len(saved["views"]), 1)
        self.assertTrue(all(view.get("view_state") != "empty" for view in saved["views"]))
        envelope = saved["pages"][0]
        for key in ("page_id", "parent_page_id", "page_kind", "owner_plugin_id", "title", "display_state", "payload", "provenance"):
            self.assertIn(key, envelope)
        self.assertEqual(envelope["payload"]["frame_index"], 1)
        self.assertEqual(envelope["provenance"]["source_id"], source_id)

        runtime.shutdown()
        self.runtime = None
        runtime2 = self._boot(data_name="data2")
        persistence2 = runtime2.services.lookup(CORE_PERSISTENCE)
        workspace2 = runtime2.services.lookup(CORE_WORKSPACE)
        loaded = persistence2.load_recipe(str(recipe_path))
        self.assertTrue(loaded.ok, loaded.message)
        self.assertEqual(loaded.schema_version, 8)
        self.assertEqual(loaded.placeholder_page_ids, ())
        self.assertEqual(len(workspace2.list_sources()), 1)
        restored_source = workspace2.list_sources()[0]
        self.assertEqual(restored_source.file_path, str(fixture["path"]))
        pages = workspace2.list_pages()
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0].page_kind, "builtin:home")
        self.assertEqual(pages[0].provenance["params"]["frame_index"], 1)
        self.assertGreaterEqual(len(workspace2.list_views()), 1)

        second_path = self.tmp_root / "recipe2.bsview.json"
        receipt2 = persistence2.save_recipe(str(second_path))
        self.assertTrue(receipt2.ok)
        second = json.loads(second_path.read_text(encoding="utf-8"))
        self.assertEqual(second["pages"], saved["pages"])
        # 视图引用与页面 ID 必须处于同一文档 ID 空间且自洽（不再指向运行时新 ID）。
        self.assertEqual(second["views"][0]["page_id"], second["pages"][0]["page_id"])
        self.assertEqual(second["extra"]["target_page_id"], second["pages"][0]["page_id"])
        self.assertEqual(validate_recipe_schema8(second)["pages"], second["pages"])

    def _missing_recipe(self, path: Path) -> dict:
        envelope = {
            "page_id": "missing-page-1",
            "parent_page_id": None,
            "page_kind": "probe:missing_custom",
            "owner_plugin_id": "probe.missing_owner",
            "plugin_version": "1.2.3",
            "plugin_schema_version": 2,
            "title": "缺失插件页",
            "display_state": {"zoom": 2.5, "toggles": ["a", "b"]},
            "payload": {"alpha": 1, "nested": {"b": [1, 2, 3], "note": "保留"}},
            "provenance": {"origin": "synthetic", "extra": {"k": [True, None]}},
        }
        document = {
            "format": "bandscope.view",
            "schema_version": 8,
            "app_version": "2.0.0",
            "pages": [envelope],
            "sources": [],
            "views": [{
                "view_id": "saved-view-1", "slot_index": 0, "view_state": "bound",
                "page_id": "missing-page-1", "source_id": None, "is_focused": True, "is_zoomed": False,
            }],
            "extra": {"target_page_id": "missing-page-1"},
        }
        path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
        return document

    def test_missing_plugin_placeholder_lossless_roundtrip_and_export_reject(self):
        runtime = self._boot()
        recipe_path = self.tmp_root / "missing.bsview.json"
        original = self._missing_recipe(recipe_path)
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        export = runtime.services.lookup(CORE_EXPORT)

        loaded = persistence.load_recipe(str(recipe_path))
        self.assertTrue(loaded.ok, loaded.message)
        self.assertEqual(loaded.placeholder_page_ids, ("missing-page-1",))
        pages = workspace.list_pages()
        self.assertEqual(len(pages), 1)
        page = pages[0]
        self.assertEqual(page.page_kind, "probe:missing_custom")
        self.assertEqual(page.provenance["params"]["alpha"], 1)
        self.assertEqual(page.provenance["params"]["nested"]["note"], "保留")

        # 占位视图（画布挂载控制器的 companion）可读展示缺失插件信息
        views = list(workspace.list_views())
        self.assertTrue(views)
        view_id = views[0].view_id
        self.assertIn(view_id, canvas.attached_views())
        attached = canvas._views[view_id]
        self.assertTrue(getattr(attached.provider, "is_missing_plugin_placeholder", False))
        companion = attached.controller.controller
        placeholder = companion.placeholder
        self.assertEqual(placeholder.page_id, "missing-page-1")
        self.assertEqual(placeholder.page_kind, "probe:missing_custom")
        self.assertEqual(placeholder.owner_plugin_id, "probe.missing_owner")
        self.assertEqual(placeholder.required_version, "1.2.3")
        self.assertTrue(placeholder.payload_digest)
        self.assertIn("probe.missing_owner", placeholder.message)
        widget = companion.widget()
        self.assertEqual(widget.objectName(), "missing_plugin_placeholder_widget")
        self.assertFalse(widget.property("readonly_placeholder") is False)

        # 缺插件页导出必须拒绝，零静默降级
        self.assertEqual(tuple(export.list_formats(page.page_id)), ())
        target = self.tmp_root / "should-not-exist.png"
        rejected = export.export_page(page.page_id, "png", str(target))
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.code, ErrorCode.PLUGIN_PROVIDER_MISSING.value)
        self.assertFalse(target.exists())
        rejected_payload = export.export_page(page.page_id, "npz", str(target))
        self.assertEqual(rejected_payload.code, ErrorCode.PLUGIN_PROVIDER_MISSING.value)

        # 重新保存必须逐字段无损写回原始载荷
        second_path = self.tmp_root / "resaved.bsview.json"
        resaved = persistence.save_recipe(str(second_path))
        self.assertTrue(resaved.ok)
        self.assertEqual(resaved.placeholder_page_ids, ("missing-page-1",))
        rewritten = json.loads(second_path.read_text(encoding="utf-8"))
        rewritten_page = rewritten["pages"][0]
        original_page = original["pages"][0]
        for key in (
            "page_id", "parent_page_id", "page_kind", "owner_plugin_id",
            "plugin_version", "plugin_schema_version", "title",
            "display_state", "payload", "provenance",
        ):
            self.assertEqual(rewritten_page[key], original_page[key], key)

        # 记录重挂前的 slot / 缩放 / 焦点，验证 _remount_pages_for_kinds 不丢布局。
        self.assertTrue(workspace.set_view_zoomed(view_id, True).ok)
        self.assertTrue(views[0].is_focused)

        # 装回真实插件后占位撤掉，真实页型接管且页面记录身份不变
        plugin = ProbePagePlugin("probe:missing_custom", owner_id="probe.missing_owner")
        instance = runtime.activate_plugin_object(
            plugin,
            plugin_id="probe.missing_owner",
            version="1.2.3",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertTrue(instance.active)
        process_events(self.app, rounds=2)
        page_providers = [
            item for item in runtime.extensions.contributions(EXT_PAGE_TYPES)
            if getattr(item, "page_kind", None) == "probe:missing_custom"
        ]
        self.assertEqual(len(page_providers), 1)
        self.assertFalse(getattr(page_providers[0], "is_missing_plugin_placeholder", False))
        self.assertIs(page_providers[0], plugin.provider)
        # 页面记录不变且参数里仍保留原始载荷键
        still_page = workspace.get_page(page.page_id)
        self.assertIsNotNone(still_page)
        self.assertEqual(still_page.page_kind, "probe:missing_custom")
        self.assertEqual(still_page.provenance["params"]["nested"]["b"], [1, 2, 3])
        # 视图重新挂载到真实页型
        refreshed_views = [v for v in workspace.list_views() if v.page_id == page.page_id]
        self.assertTrue(refreshed_views)
        self.assertEqual(refreshed_views[0].slot_index, views[0].slot_index)
        self.assertTrue(refreshed_views[0].is_zoomed)
        self.assertTrue(refreshed_views[0].is_focused)
        new_view_id = refreshed_views[0].view_id
        self.assertIn(new_view_id, canvas.attached_views())
        new_attached = canvas._views[new_view_id]
        self.assertIs(new_attached.provider, plugin.provider)
        self.assertFalse(getattr(new_attached.provider, "is_missing_plugin_placeholder", False))
        self.assertEqual(new_attached.controller.controller.label.text(), "真实插件页面")

    def test_runtime_deactivation_adds_placeholder_for_owned_pages(self):
        runtime = self._boot()
        plugin = ProbePagePlugin("probe:runtime_deact", owner_id="probe.runtime_owner")
        instance = runtime.activate_plugin_object(
            plugin,
            plugin_id="probe.runtime_owner",
            version="2.0.0",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertTrue(instance.active)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        created = workspace.create_page(
            "probe:runtime_deact",
            params={"value": 42},
            title="探针页",
            open_view=True,
            activate=True,
        )
        self.assertTrue(created.ok, created.message)
        page_id = created.page_id
        self.assertTrue(runtime.deactivate_plugin("probe.runtime_owner"))
        process_events(self.app, rounds=2)
        providers = [
            item for item in runtime.extensions.contributions(EXT_PAGE_TYPES)
            if getattr(item, "page_kind", None) == "probe:runtime_deact"
        ]
        self.assertEqual(len(providers), 1)
        self.assertTrue(getattr(providers[0], "is_missing_plugin_placeholder", False))
        # 页面记录保留；重新打开该页应挂载占位视图
        self.assertIsNotNone(workspace.get_page(page_id))
        activated = workspace.activate_page(page_id)
        self.assertTrue(activated.ok, activated.message)
        views = [v for v in workspace.list_views() if v.page_id == page_id]
        self.assertTrue(views)
        view_id = views[0].view_id
        self.assertIn(view_id, canvas.attached_views())
        attached = canvas._views[view_id]
        self.assertTrue(getattr(attached.provider, "is_missing_plugin_placeholder", False))
        self.assertEqual(attached.controller.controller.placeholder.page_kind, "probe:runtime_deact")

        # 重新激活插件：占位撤掉，真实页型自动接管
        plugin2 = ProbePagePlugin("probe:runtime_deact", owner_id="probe.runtime_owner")
        instance2 = runtime.activate_plugin_object(
            plugin2,
            plugin_id="probe.runtime_owner",
            version="2.0.0",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertTrue(instance2.active)
        process_events(self.app, rounds=2)
        providers2 = [
            item for item in runtime.extensions.contributions(EXT_PAGE_TYPES)
            if getattr(item, "page_kind", None) == "probe:runtime_deact"
        ]
        self.assertEqual(len(providers2), 1)
        self.assertFalse(getattr(providers2[0], "is_missing_plugin_placeholder", False))
        self.assertIs(providers2[0], plugin2.provider)
        views2 = [v for v in workspace.list_views() if v.page_id == page_id]
        self.assertTrue(views2)
        self.assertIs(canvas._views[views2[0].view_id].provider, plugin2.provider)

    def test_schema7_document_migrates_to_schema8_and_loads(self):
        from bandscope.core.view_recipe import ViewRecipeDocument

        legacy = _minimal_legacy_document()
        migrated7 = ViewRecipeDocument(copy.deepcopy(legacy)).validate().data
        migrated7["schema_version"] = 7
        migrated7["state_digest"] = state_digest(migrated7)
        first = migrate_document_to_schema8(copy.deepcopy(migrated7))
        second = migrate_document_to_schema8(copy.deepcopy(migrated7))
        self.assertEqual(first, second)
        self.assertEqual(first["schema_version"], 8)
        self.assertEqual(first["extra"]["migrated_from_schema"], 7)
        self.assertEqual(first["pages"][0]["page_kind"], "builtin:home")
        self.assertEqual(first["pages"][0]["payload"], migrated7["pages"][0]["params"])
        from bandscope.builtin.persistence.codec import schema8_state_digest
        self.assertEqual(first["state_digest"], schema8_state_digest(first))

    def test_existing_provider_recipe_roundtrip_preserves_envelope_fields(self):
        runtime = self._boot()
        plugin = ProbePagePlugin("probe:existing_provider", owner_id="probe.existing_owner")
        instance = runtime.activate_plugin_object(
            plugin,
            plugin_id="probe.existing_owner",
            version="2.1.0",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertTrue(instance.active)
        envelope = {
            "page_id": "existing-page-1",
            "parent_page_id": None,
            "page_kind": "probe:existing_provider",
            "owner_plugin_id": "probe.existing_owner",
            "plugin_version": "2.1.0",
            "plugin_schema_version": 3,
            "title": "已有插件页",
            "display_state": {"zoom": 3.5, "camera": {"pos": [1, 2, 3]}},
            "payload": {"x": 1, "nested": [3, 2]},
            "provenance": {"src": "abc", "tags": ["a", "b"]},
        }
        recipe_path = self.tmp_root / "existing.bsview.json"
        document = {
            "format": "bandscope.view",
            "schema_version": 8,
            "app_version": "2.0.0",
            "pages": [envelope],
            "sources": [],
            "views": [{
                "view_id": "v1", "slot_index": 0, "view_state": "bound",
                "page_id": "existing-page-1", "source_id": None, "is_focused": True, "is_zoomed": False,
            }],
            "extra": {"target_page_id": "existing-page-1"},
        }
        recipe_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        loaded = persistence.load_recipe(str(recipe_path))
        self.assertTrue(loaded.ok, loaded.message)
        self.assertEqual(loaded.placeholder_page_ids, ())
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        page = workspace.list_pages()[0]
        self.assertEqual(page.page_kind, "probe:existing_provider")
        self.assertEqual(page.provenance["params"]["x"], 1)
        self.assertEqual(page.provenance["params"]["nested"], [3, 2])
        second_path = self.tmp_root / "existing-resaved.bsview.json"
        resaved = persistence.save_recipe(str(second_path))
        self.assertTrue(resaved.ok, resaved.message)
        rewritten = json.loads(second_path.read_text(encoding="utf-8"))
        rewritten_page = rewritten["pages"][0]
        for key in ("page_id", "parent_page_id", "page_kind", "owner_plugin_id",
                    "plugin_version", "plugin_schema_version", "title",
                    "display_state", "payload", "provenance"):
            self.assertEqual(rewritten_page[key], envelope[key], key)

    def test_save_recipe_with_empty_view_slot_succeeds(self):
        runtime = self._boot()
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        empty = workspace.open_empty_view(activate=True)
        self.assertTrue(empty.ok, empty.message)
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        recipe_path = self.tmp_root / "empty-slots.bsview.json"
        receipt = persistence.save_recipe(str(recipe_path))
        self.assertTrue(receipt.ok, receipt.message)
        saved = json.loads(recipe_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["pages"], [])
        self.assertEqual(saved["views"], [])

    def _layout_recipe(self, *, count=9, holes=(1, 6), focus=7, zoom=8):
        pages, views = [], []
        for slot in range(count):
            if slot in holes:
                continue
            pid = f"layout-{slot}"
            pages.append({
                "page_id": pid, "parent_page_id": pages[-1]["page_id"] if pages else None,
                "page_kind": "probe:layout", "owner_plugin_id": "probe.layout",
                "plugin_version": "1.0.0", "plugin_schema_version": 1, "title": f"图 {slot}",
                "display_state": {}, "payload": {"slot": slot}, "provenance": {},
            })
            views.append({
                "view_id": f"view-{slot}", "slot_index": slot, "view_state": "bound",
                "page_id": pid, "source_id": None, "is_focused": slot == focus, "is_zoomed": slot == zoom,
            })
        return {"format": "bandscope.view", "schema_version": 8, "app_version": "2.2.2",
                "pages": pages, "sources": [], "views": list(reversed(views)),
                "extra": {"target_page_id": pages[-1]["page_id"]}}

    def _layout_runtime(self, name):
        runtime = self._boot(data_name=name)
        runtime.activate_plugin_object(ProbePagePlugin("probe:layout", owner_id="probe.layout"),
                                       plugin_id="probe.layout", version="1.0.0")
        return runtime.services.lookup(CORE_WORKSPACE), runtime.services.lookup(CORE_PERSISTENCE)

    def test_more_than_six_bound_views_append_and_roundtrip_with_distinct_focus_and_zoom(self):
        workspace, persistence = self._layout_runtime("many")
        previous = workspace.create_page("probe:layout", title="已有页", params={"slot": -1}, open_view=True)
        self.assertTrue(previous.ok, previous)
        old_empty = workspace.open_empty_view(activate=False)
        self.assertTrue(old_empty.ok)
        first = self.tmp_root / "layout-old.bsview.json"
        first.write_text(json.dumps(self._layout_recipe()), encoding="utf-8")
        loaded = persistence.load_recipe(str(first))
        self.assertTrue(loaded.ok, loaded)
        existing = list(workspace.list_views())
        self.assertEqual(len(existing), 11)
        self.assertEqual([v.view_id for v in existing[:2]], [previous.view_id, old_empty.view_id])
        self.assertEqual(existing[0].page_id, previous.page_id)
        self.assertIsNone(existing[1].page_id)
        for slot, view in enumerate(existing[2:]):
            self.assertEqual(view.slot_index, 2 + slot)
            if slot in (1, 6):
                self.assertIsNone(view.page_id)
            else:
                self.assertEqual(workspace.get_page(view.page_id).provenance["params"]["slot"], slot)
        self.assertTrue(existing[9].is_focused)
        self.assertTrue(existing[10].is_zoomed)
        # 追加最后一个空槽，验证末尾空槽和空槽焦点不依赖另一个已绑定视图。
        trailing = workspace.open_empty_view(activate=True)
        self.assertTrue(trailing.ok)
        second = self.tmp_root / "layout-new.bsview.json"
        saved = persistence.save_recipe(str(second), page_id=existing[-1].page_id)
        self.assertTrue(saved.ok, saved)
        doc = json.loads(second.read_text(encoding="utf-8"))
        self.assertEqual(len(doc["views"]), 7)
        self.assertTrue(all(v["view_state"] == "bound" for v in doc["views"]))
        self.runtime.shutdown()
        self.runtime = None
        ws2, p2 = self._layout_runtime("many-clean")
        loaded = p2.load_recipe(str(second))
        self.assertTrue(loaded.ok, loaded)
        views = list(ws2.list_views())
        self.assertEqual(sum(v.page_id is not None for v in views), 7)
        self.assertIsNone(views[-1].page_id)
        self.assertTrue(views[-1].is_focused)
        self.assertTrue(views[-2].is_zoomed)
        self.assertEqual([ws2.get_page(v.page_id).provenance["params"]["slot"]
                          if v.page_id else None for v in views[-10:]],
                         [0, None, 2, 3, 4, 5, None, 7, 8, None])

    def test_capacity_failure_does_not_retry_overwrite_or_leave_partial_layout(self):
        workspace, persistence = self._layout_runtime("pressure")
        original = workspace.create_page("probe:layout", title="原页", open_view=True, activate=True)
        self.assertTrue(original.ok)
        self.assertTrue(workspace.open_empty_view(activate=False).ok)
        self.assertTrue(workspace.set_view_zoomed(original.view_id, True).ok)
        before = list(workspace.list_views())
        document = self._layout_recipe(count=4, holes=(1,), focus=2, zoom=3)
        path = self.tmp_root / "pressure.bsview.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        for admit, expected in (
            (0, ["open_page"]),
            (1, ["open_page", "open_empty"]),
            (2, ["open_page", "open_empty", "open_page"]),
        ):
            with self.subTest(admit=admit), patch.object(
                workspace, "_view_admission", side_effect=lambda request: request["view_count"] < len(before) + admit
            ) as admission:
                result = persistence.load_recipe(str(path))
                self.assertFalse(result.ok, result)
                self.assertEqual(result.code, ErrorCode.VIEW_LIMIT.value)
                self.assertEqual([c.args[0]["operation"] for c in admission.call_args_list], expected)
                self.assertEqual(list(workspace.list_views()), before)
                self.assertEqual([p.page_id for p in workspace.list_pages()], [original.page_id])
        self.assertTrue(persistence.load_recipe(str(path)).ok)
        self.assertEqual(len(workspace.list_views()), len(before) + 4)

    def test_spectral_result_after_six_slots_reopens_with_trailing_empty_focus(self):
        runtime = self._boot(data_name="spectrum-1")
        _, source_id = self._load_synthetic(runtime)
        ws = runtime.services.lookup(CORE_WORKSPACE)
        shell = runtime.services.lookup(CORE_SHELL)
        home = ws.create_page("builtin:home", source_id=source_id, params={"frame_index": 0},
                              open_view=True, activate=True)
        self.assertTrue(home.ok, home)
        for _ in range(5):
            self.assertTrue(ws.open_empty_view(activate=False).ok)
        command = "builtin.spectral_analysis:create_energy_dos"
        reply = shell.execute_command(command, page_id=home.page_id)
        self.assertTrue(reply.ok, reply)
        self.assertTrue(reply.result.ok and reply.result.view_opened, reply.result)
        pid = reply.result.page_id
        self.assertEqual(ws.list_views()[6].page_id, pid)
        before = {p.page_id for p in ws.list_pages()}
        with patch.object(ws, "_view_admission", return_value=False) as admission:
            denied = shell.execute_command(command, page_id=home.page_id).result
            admission.assert_called_once()
            self.assertFalse(denied.ok)
            self.assertTrue(denied.page_registered)
            self.assertFalse(denied.view_opened)
            self.assertEqual({p.page_id for p in ws.list_pages()} - before, {denied.page_id})
        self.assertTrue(ws.open_empty_view(activate=True).ok)
        path = self.tmp_root / "spectral.bsview.json"
        saved = runtime.services.lookup(CORE_PERSISTENCE).save_recipe(str(path), page_id=pid)
        self.assertTrue(saved.ok, saved)
        runtime.shutdown()
        self.runtime = None
        restored = self._boot(data_name="spectrum-2")
        other = self.tmp_root / "other.npz"
        np.savez(other, data=np.ones((3, 4, 5)))
        loaded = restored.services.lookup(CORE_SHELL).execute_command(
            "builtin.data.load_source", path=str(other), activate=True, auto_open=False
        ).result
        self.assertTrue(loaded.ok, loaded)
        ws2 = restored.services.lookup(CORE_WORKSPACE)
        old = ws2.create_page("builtin:home", source_id=loaded.source_id, open_view=True, activate=True)
        self.assertTrue(old.ok, old)
        receipt = restored.services.lookup(CORE_PERSISTENCE).load_recipe(str(path))
        self.assertTrue(receipt.ok, receipt)
        views = list(ws2.list_views())
        self.assertEqual(len(views), 9)
        self.assertEqual(views[0].page_id, old.page_id)
        self.assertEqual(ws2.get_page(views[7].page_id).page_kind, "builtin:energy_dos")
        self.assertEqual(views[7].source_id, ws2.active_source_id())
        self.assertIsNone(views[8].page_id)
        self.assertTrue(views[8].is_focused)

    def test_layout_without_view_records_opens_only_target_once_and_never_replaces_focus(self):
        workspace, persistence = self._layout_runtime("old-no-views")
        existing = workspace.create_page("probe:layout", title="原页", open_view=True, activate=True)
        document = self._layout_recipe(count=2, holes=())
        document.pop("views")
        path = self.tmp_root / "no-views.bsview.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        with patch.object(workspace, "_view_admission", return_value=False) as admission:
            blocked = persistence.load_recipe(str(path))
            self.assertFalse(blocked.ok)
            self.assertEqual(blocked.code, ErrorCode.VIEW_LIMIT.value)
            admission.assert_called_once()
            self.assertEqual(workspace.active_page().page_id, existing.page_id)
            self.assertEqual(len(workspace.list_views()), 1)
        with patch.object(workspace, "_view_admission", return_value=True) as admission:
            restored = persistence.load_recipe(str(path))
            self.assertTrue(restored.ok, restored)
            admission.assert_called_once()
            self.assertEqual(workspace.active_page().provenance["params"]["slot"], 1)
            self.assertEqual(workspace.list_views()[0].page_id, existing.page_id)
            self.assertEqual(len(workspace.list_views()), 2)

    def test_sparse_and_conflicting_slots_rejected_before_workspace_changes(self):
        workspace, persistence = self._layout_runtime("sparse")
        path = self.tmp_root / "sparse.bsview.json"
        for invalid in (10**15, -1, True, 0.5, 0):
            with self.subTest(index=invalid):
                doc = self._layout_recipe(count=2, holes=())
                doc["views"][0]["slot_index"] = invalid
                path.write_text(json.dumps(doc), encoding="utf-8")
                receipt = persistence.load_recipe(str(path))
                self.assertFalse(receipt.ok)
                self.assertEqual(receipt.code, ErrorCode.RECIPE_INVALID.value)
                self.assertFalse(workspace.list_views())
                self.assertFalse(workspace.list_pages())

    def test_load_recipe_checks_source_receipt_failure(self):
        runtime = self._boot()
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        recipe_path = self.tmp_root / "bad-source.bsview.json"
        document = {
            "format": "bandscope.view",
            "schema_version": 8,
            "pages": [{
                "page_id": "p-home", "parent_page_id": None, "page_kind": "builtin:home",
                "owner_plugin_id": "builtin.display_controls", "plugin_version": "2.0.0",
                "plugin_schema_version": 1, "title": "主页",
                "display_state": {},
                "payload": {"frame_index": 0},
                "provenance": {"source_id": "missing-source"},
            }],
            "sources": [{
                "source_id": "missing-source", "display_name": "不存在",
                "file_path": str(self.tmp_root / "not-there.npz"),
                "path": str(self.tmp_root / "not-there.npz"),
                "shape": [1, 1, 1, 1], "dims": ["X", "Y", "E", "T"],
                "is_active": True, "data_generation": 0,
            }],
            "views": [],
            "extra": {},
        }
        recipe_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        receipt = persistence.load_recipe(str(recipe_path))
        self.assertFalse(receipt.ok)
        self.assertNotEqual(receipt.code, ErrorCode.OK.value)
        self.assertTrue(receipt.message)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.assertEqual(len(workspace.list_pages()), 0)

    @staticmethod
    def _normalized_views(document):
        return sorted([
            {
                "slot_index": view.get("slot_index"),
                "page_id": view.get("page_id"),
                "view_state": view.get("view_state"),
                "is_focused": bool(view.get("is_focused")),
                "is_zoomed": bool(view.get("is_zoomed")),
            }
            for view in (document.get("views") or ())
        ], key=lambda item: int(item.get("slot_index") or 0))

    def test_schema8_validation_rejects_dangling_view_and_target_references(self):
        page = {
            "page_id": "p1", "parent_page_id": None, "page_kind": "probe:custom",
            "owner_plugin_id": "probe.owner", "plugin_version": "1.0.0",
            "plugin_schema_version": 1, "title": "T",
            "display_state": {}, "payload": {}, "provenance": {},
        }
        view = {
            "view_id": "v1", "slot_index": 0, "view_state": "bound",
            "page_id": "p1", "source_id": None, "is_focused": True, "is_zoomed": False,
        }
        doc = {
            "format": "bandscope.view",
            "schema_version": 8,
            "pages": [copy.deepcopy(page)],
            "sources": [],
            "views": [copy.deepcopy(view)],
            "extra": {"target_page_id": "p1"},
        }
        self.assertEqual(validate_recipe_schema8(doc)["views"][0]["page_id"], "p1")
        dangling_view = copy.deepcopy(doc)
        dangling_view["views"][0]["page_id"] = "missing-page"
        with self.assertRaises(RecipeError):
            validate_recipe_schema8(dangling_view)
        dangling_target = copy.deepcopy(doc)
        dangling_target["extra"]["target_page_id"] = "missing-page"
        with self.assertRaises(RecipeError):
            validate_recipe_schema8(dangling_target)
        empty_view = copy.deepcopy(doc)
        empty_view["views"] = [{
            "view_id": "v-empty", "slot_index": 0, "view_state": "empty",
            "page_id": None, "source_id": None, "is_focused": False, "is_zoomed": False,
        }]
        self.assertEqual(validate_recipe_schema8(empty_view)["views"], [])

    def test_dual_page_dual_view_zoom_slot_focus_roundtrip_twice(self):
        runtime = self._boot(data_name="data1")
        fixture, source_id = self._load_synthetic(runtime)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        page_a = workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 0},
            title="页面 A", open_view=True, activate=True,
        )
        self.assertTrue(page_a.ok, page_a.message)
        empty = workspace.open_empty_view(activate=False)
        self.assertTrue(empty.ok, empty.message)
        page_b = workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 1},
            title="页面 B", open_view=True, activate=False,
        )
        self.assertTrue(page_b.ok, page_b.message)
        views = list(workspace.list_views())
        self.assertEqual([view.slot_index for view in views], [0, 1, 2])
        self.assertEqual(str(getattr(views[1].view_state, "value", views[1].view_state)), "empty")
        view_a, view_b = views[0], views[2]
        self.assertTrue(workspace.set_view_zoomed(view_a.view_id, True).ok)
        self.assertTrue(workspace.activate_view(view_b.view_id).ok)
        self.assertEqual(workspace.active_page().page_id, page_b.page_id)

        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        path1 = self.tmp_root / "dual-1.bsview.json"
        saved_receipt = persistence.save_recipe(str(path1))
        self.assertTrue(saved_receipt.ok, saved_receipt.message)
        saved = json.loads(path1.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["pages"]), 2)
        self.assertEqual(len(saved["views"]), 2)  # 空视图槽按契约不写入 views
        self.assertEqual([view["slot_index"] for view in saved["views"]], [0, 2])
        doc_ids = {page["page_id"] for page in saved["pages"]}
        for view in saved["views"]:
            self.assertIn(view["page_id"], doc_ids)
        self.assertIn(saved["extra"]["target_page_id"], doc_ids)
        zoomed_doc_id = next(view["page_id"] for view in saved["views"] if view["is_zoomed"])
        focused_doc_id = next(view["page_id"] for view in saved["views"] if view["is_focused"])
        self.assertEqual(focused_doc_id, saved["extra"]["target_page_id"])
        self.assertNotEqual(zoomed_doc_id, focused_doc_id)
        first_doc_page = next(page for page in saved["pages"] if page["page_id"] == zoomed_doc_id)
        self.assertEqual(first_doc_page["payload"]["frame_index"], 0)
        validate_recipe_schema8(saved)

        runtime.shutdown()
        self.runtime = None
        runtime2 = self._boot(data_name="data2")
        persistence2 = runtime2.services.lookup(CORE_PERSISTENCE)
        workspace2 = runtime2.services.lookup(CORE_WORKSPACE)
        loaded = persistence2.load_recipe(str(path1))
        self.assertTrue(loaded.ok, loaded.message)
        self.assertEqual(loaded.placeholder_page_ids, ())
        pages2 = list(workspace2.list_pages())
        self.assertEqual(len(pages2), 2)
        views2 = list(workspace2.list_views())
        self.assertEqual([view.slot_index for view in views2], [0, 1, 2])
        self.assertEqual(str(getattr(views2[1].view_state, "value", views2[1].view_state)), "empty")
        bound2 = [view for view in views2 if str(getattr(view.view_state, "value", view.view_state)) == "bound"]
        self.assertEqual({view.page_id for view in bound2}, {page.page_id for page in pages2})
        zoomed_view2 = next(view for view in views2 if view.is_zoomed)
        zoomed_page2 = next(page for page in pages2 if page.page_id == zoomed_view2.page_id)
        self.assertEqual(zoomed_page2.title, "页面 A")
        focused_view2 = next(view for view in views2 if view.is_focused)
        focused_page2 = next(page for page in pages2 if page.page_id == focused_view2.page_id)
        self.assertEqual(focused_page2.title, "页面 B")
        self.assertEqual(workspace2.active_page().page_id, focused_page2.page_id)

        path2 = self.tmp_root / "dual-2.bsview.json"
        resaved = persistence2.save_recipe(str(path2))
        self.assertTrue(resaved.ok, resaved.message)
        second = json.loads(path2.read_text(encoding="utf-8"))
        self.assertEqual(second["pages"], saved["pages"])
        self.assertEqual(self._normalized_views(second), self._normalized_views(saved))
        self.assertEqual(second["extra"].get("target_page_id"), saved["extra"].get("target_page_id"))
        validate_recipe_schema8(second)

        runtime2.shutdown()
        self.runtime = None
        runtime3 = self._boot(data_name="data3")
        persistence3 = runtime3.services.lookup(CORE_PERSISTENCE)
        workspace3 = runtime3.services.lookup(CORE_WORKSPACE)
        third_loaded = persistence3.load_recipe(str(path2))
        self.assertTrue(third_loaded.ok, third_loaded.message)
        pages3 = list(workspace3.list_pages())
        self.assertEqual(len(pages3), 2)
        views3 = list(workspace3.list_views())
        self.assertEqual([view.slot_index for view in views3], [0, 1, 2])
        self.assertEqual(str(getattr(views3[1].view_state, "value", views3[1].view_state)), "empty")
        zoomed_page3 = workspace3.get_page(next(view.page_id for view in views3 if view.is_zoomed))
        self.assertEqual(zoomed_page3.title, "页面 A")
        self.assertEqual(workspace3.active_page().title, "页面 B")
        self.assertEqual(sum(1 for view in views3 if view.is_focused), 1)

    def test_missing_plugin_recipe_two_roundtrips_preserve_views_and_fields(self):
        original_pages = [
            {
                "page_id": "missing-a",
                "parent_page_id": None,
                "page_kind": "probe:missing_custom",
                "owner_plugin_id": "probe.missing_owner",
                "plugin_version": "1.2.3",
                "plugin_schema_version": 2,
                "title": "缺失插件页 A",
                "display_state": {"zoom": 2.5, "toggles": ["a", "b"]},
                "payload": {"alpha": 1, "nested": {"b": [1, 2, 3], "note": "保留"}},
                "provenance": {"origin": "synthetic", "extra": {"k": [True, None]}},
            },
            {
                "page_id": "missing-b",
                "parent_page_id": "missing-a",
                "page_kind": "probe:missing_other",
                "owner_plugin_id": "probe.other_owner",
                "plugin_version": "3.0.0",
                "plugin_schema_version": 1,
                "title": "缺失插件页 B",
                "display_state": {"zoom": 1.5, "mode": "detail"},
                "payload": {"beta": 2, "flags": {"ok": True}},
                "provenance": {"origin": "synthetic-2", "extra": {"z": [None]}},
            },
        ]
        document = {
            "format": "bandscope.view",
            "schema_version": 8,
            "app_version": "2.0.0",
            "pages": copy.deepcopy(original_pages),
            "sources": [],
            "views": [
                {
                    "view_id": "saved-view-a", "slot_index": 0, "view_state": "bound",
                    "page_id": "missing-a", "source_id": None,
                    "is_focused": False, "is_zoomed": True,
                },
                {
                    "view_id": "saved-view-b", "slot_index": 1, "view_state": "bound",
                    "page_id": "missing-b", "source_id": None,
                    "is_focused": True, "is_zoomed": False,
                },
            ],
            "extra": {"target_page_id": "missing-b"},
        }
        # 页面 page_id / parent_page_id 保持原文档 ID 空间：再次保存时以原信封 page_id
        # 作为文档 canonical ID，视图/目标页同步映射到同一 ID 空间。
        original_path = self.tmp_root / "missing-two.bsview.json"
        original_path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
        keys = (
            "page_id", "parent_page_id", "page_kind", "owner_plugin_id",
            "plugin_version", "plugin_schema_version", "title",
            "display_state", "payload", "provenance",
        )

        runtime = self._boot(data_name="data1")
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        first_load = persistence.load_recipe(str(original_path))
        self.assertTrue(first_load.ok, first_load.message)
        self.assertEqual(first_load.placeholder_page_ids, ("missing-a", "missing-b"))
        first_pages = {page.title: page for page in workspace.list_pages()}
        self.assertEqual(set(first_pages), {"缺失插件页 A", "缺失插件页 B"})
        self.assertEqual(
            first_pages["缺失插件页 B"].parent_page_id,
            first_pages["缺失插件页 A"].page_id,
        )
        first_views = list(workspace.list_views())
        zoomed_page = workspace.get_page(next(v.page_id for v in first_views if v.is_zoomed))
        self.assertEqual(zoomed_page.title, "缺失插件页 A")
        self.assertEqual(workspace.active_page().title, "缺失插件页 B")
        path1 = self.tmp_root / "missing-round1.bsview.json"
        resave1 = persistence.save_recipe(str(path1))
        self.assertTrue(resave1.ok, resave1.message)
        first_doc = json.loads(path1.read_text(encoding="utf-8"))
        for expected in original_pages:
            actual = next(p for p in first_doc["pages"] if p["page_id"] == expected["page_id"])
            for key in keys:
                self.assertEqual(actual[key], expected[key], key)
        self.assertEqual(self._normalized_views(first_doc), self._normalized_views(document))
        self.assertEqual(first_doc["extra"]["target_page_id"], "missing-b")
        validate_recipe_schema8(first_doc)

        runtime.shutdown()
        self.runtime = None
        runtime2 = self._boot(data_name="data2")
        persistence2 = runtime2.services.lookup(CORE_PERSISTENCE)
        workspace2 = runtime2.services.lookup(CORE_WORKSPACE)
        second_load = persistence2.load_recipe(str(path1))
        self.assertTrue(second_load.ok, second_load.message)
        self.assertEqual(second_load.placeholder_page_ids, ("missing-a", "missing-b"))
        second_pages = {page.title: page for page in workspace2.list_pages()}
        self.assertEqual(
            second_pages["缺失插件页 B"].parent_page_id,
            second_pages["缺失插件页 A"].page_id,
        )
        second_views = list(workspace2.list_views())
        self.assertEqual(
            workspace2.get_page(next(v.page_id for v in second_views if v.is_zoomed)).title,
            "缺失插件页 A",
        )
        self.assertEqual(workspace2.active_page().title, "缺失插件页 B")
        path2 = self.tmp_root / "missing-round2.bsview.json"
        resave2 = persistence2.save_recipe(str(path2))
        self.assertTrue(resave2.ok, resave2.message)
        second_doc = json.loads(path2.read_text(encoding="utf-8"))
        for expected in original_pages:
            actual = next(p for p in second_doc["pages"] if p["page_id"] == expected["page_id"])
            for key in keys:
                self.assertEqual(actual[key], expected[key], key)
        self.assertEqual(self._normalized_views(second_doc), self._normalized_views(document))
        self.assertEqual(second_doc["extra"]["target_page_id"], "missing-b")
        validate_recipe_schema8(second_doc)

        runtime2.shutdown()
        self.runtime = None
        runtime3 = self._boot(data_name="data3")
        persistence3 = runtime3.services.lookup(CORE_PERSISTENCE)
        workspace3 = runtime3.services.lookup(CORE_WORKSPACE)
        third_load = persistence3.load_recipe(str(path2))
        self.assertTrue(third_load.ok, third_load.message)
        third_pages = {page.title: page for page in workspace3.list_pages()}
        self.assertEqual(len(third_pages), 2)
        self.assertEqual(
            third_pages["缺失插件页 B"].parent_page_id,
            third_pages["缺失插件页 A"].page_id,
        )
        third_views = list(workspace3.list_views())
        self.assertEqual(
            workspace3.get_page(next(v.page_id for v in third_views if v.is_zoomed)).title,
            "缺失插件页 A",
        )
        self.assertEqual(workspace3.active_page().title, "缺失插件页 B")

    def test_persistence_reload_rebuilds_placeholder_and_remounts_views(self):
        from bandscope.builtin.persistence.entry import PersistencePlugin

        runtime = self._boot()
        recipe_path = self.tmp_root / "missing-reload.bsview.json"
        self._missing_recipe(recipe_path)
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        export = runtime.services.lookup(CORE_EXPORT)
        loaded = persistence.load_recipe(str(recipe_path))
        self.assertTrue(loaded.ok, loaded.message)
        page = workspace.list_pages()[0]
        initial_views = [view for view in workspace.list_views() if view.page_id == page.page_id]
        self.assertTrue(initial_views)
        self.assertTrue(workspace.set_view_zoomed(initial_views[0].view_id, True).ok)
        self.assertIn(initial_views[0].view_id, canvas.attached_views())

        reloaded = runtime.reload_plugin("builtin.persistence", plugin=PersistencePlugin())
        self.assertTrue(reloaded.ok, reloaded.message)
        process_events(self.app, rounds=3)

        providers = [
            item for item in runtime.extensions.contributions(EXT_PAGE_TYPES)
            if getattr(item, "page_kind", None) == "probe:missing_custom"
        ]
        self.assertEqual(len(providers), 1)
        self.assertTrue(getattr(providers[0], "is_missing_plugin_placeholder", False))
        new_views = [view for view in workspace.list_views() if view.page_id == page.page_id]
        self.assertTrue(new_views)
        self.assertEqual(new_views[0].slot_index, initial_views[0].slot_index)
        self.assertTrue(new_views[0].is_zoomed)
        self.assertTrue(new_views[0].is_focused)
        self.assertIn(new_views[0].view_id, canvas.attached_views())
        attached = canvas._views[new_views[0].view_id]
        self.assertTrue(getattr(attached.provider, "is_missing_plugin_placeholder", False))
        self.assertEqual(attached.controller.controller.placeholder.page_kind, "probe:missing_custom")

        activated = workspace.activate_page(page.page_id)
        self.assertTrue(activated.ok, activated.message)
        self.assertIn(new_views[0].view_id, canvas.attached_views())

        target = self.tmp_root / "reloaded-placeholder.png"
        rejected = export.export_page(page.page_id, "png", str(target))
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.code, ErrorCode.PLUGIN_PROVIDER_MISSING.value)
        self.assertFalse(target.exists())

    def test_capture_and_restore_page_state_roundtrip(self):
        runtime = self._boot()
        fixture, source_id = self._load_synthetic(runtime)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        created = workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 1},
            title="状态往返页",
        )
        self.assertTrue(created.ok, created.message)
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        envelope = persistence.capture_page_state(created.page_id)
        self.assertEqual(envelope.page_id, created.page_id)
        self.assertEqual(envelope.page_kind, "builtin:home")
        self.assertEqual(envelope.payload["frame_index"], 1)
        self.assertEqual(envelope.provenance["source_id"], source_id)
        restored = persistence.restore_page_state(envelope)
        self.assertTrue(restored.ok, restored.message)
        self.assertTrue(restored.page_registered)
        self.assertNotEqual(restored.page_id, created.page_id)
        page = workspace.get_page(restored.page_id)
        self.assertIsNotNone(page)
        self.assertEqual(page.page_kind, "builtin:home")
        # 同名页面由工作区自动去重，标题保留可读前缀。
        self.assertTrue(page.title.startswith("状态往返页"))
        self.assertEqual(page.source_id, source_id)
        self.assertEqual(page.provenance["params"]["frame_index"], 1)
        recaptured = persistence.capture_page_state(restored.page_id)
        self.assertEqual(recaptured.page_id, restored.page_id)
        self.assertEqual(recaptured.payload, envelope.payload)
        self.assertEqual(recaptured.provenance["source_id"], envelope.provenance["source_id"])

    def test_load_recipe_restores_active_source_flag(self):
        runtime = self._boot(data_name="active1")
        fixture_a, source_a = self._load_synthetic(runtime, "a.npz")
        fixture_b, source_b = self._load_synthetic(runtime, "b.npz")
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.assertTrue(workspace.switch_source(source_a).ok)
        self.assertEqual(workspace.active_source_id(), source_a)
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        recipe_path = self.tmp_root / "sources-active.bsview.json"
        saved = persistence.save_recipe(str(recipe_path))
        self.assertTrue(saved.ok, saved.message)
        document = json.loads(recipe_path.read_text(encoding="utf-8"))
        active_flags = {item["source_id"]: bool(item["is_active"]) for item in document["sources"]}
        self.assertTrue(active_flags[source_a])
        self.assertFalse(active_flags[source_b])

        runtime.shutdown()
        self.runtime = None
        runtime2 = self._boot(data_name="active2")
        workspace2 = runtime2.services.lookup(CORE_WORKSPACE)
        persistence2 = runtime2.services.lookup(CORE_PERSISTENCE)
        loaded = persistence2.load_recipe(str(recipe_path))
        self.assertTrue(loaded.ok, loaded.message)
        sources = list(workspace2.list_sources())
        self.assertEqual(len(sources), 2)
        active = workspace2.active_source_id()
        self.assertIsNotNone(active)
        self.assertNotEqual(active, source_b)
        active_record = next(source for source in sources if source.source_id == active)
        self.assertEqual(active_record.file_path, str(fixture_a["path"]))
        self.assertTrue(active_record.is_active)
        other = next(source for source in sources if source.source_id != active)
        self.assertFalse(other.is_active)

    def test_load_recipe_failure_rolls_back_pages_and_new_placeholders(self):
        runtime = self._boot()
        fixture = write_synthetic_4d(self.tmp_root / "rollback.npz")
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        recipe_path = self.tmp_root / "rollback.bsview.json"
        document = {
            "format": "bandscope.view",
            "schema_version": 8,
            "app_version": "2.0.0",
            "pages": [
                {
                    "page_id": "rollback-missing", "parent_page_id": None,
                    "page_kind": "probe:rollback_missing", "owner_plugin_id": "probe.rollback_owner",
                    "plugin_version": "1.0.0", "plugin_schema_version": 1,
                    "title": "先建占位页", "display_state": {}, "payload": {"x": 1}, "provenance": {},
                },
                {
                    "page_id": "rollback-bad-home", "parent_page_id": None,
                    "page_kind": "builtin:home", "owner_plugin_id": "builtin.display_controls",
                    "plugin_version": "2.0.0", "plugin_schema_version": 1,
                    "title": "非法主页参数", "display_state": {},
                    "payload": {"frame_index": 1, "time_range": [0, 1]},
                    "provenance": {"source_id": "saved-source"},
                },
            ],
            "sources": [{
                "source_id": "saved-source", "display_name": "合成 4D",
                "file_path": str(fixture["path"]), "path": str(fixture["path"]),
                "shape": [4, 3, 5, 4], "dims": ["X", "Y", "E", "T"],
                "is_active": True, "data_generation": 0,
            }],
            "views": [],
            "extra": {},
        }
        recipe_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        receipt = persistence.load_recipe(str(recipe_path))
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, ErrorCode.INVALID_PARAMS.value)
        # 已创建页面与本次新登记的占位页型必须回滚；数据源因契约无卸载入口而保留（见交接说明）。
        self.assertEqual(len(workspace.list_pages()), 0)
        providers = [
            item for item in runtime.extensions.contributions(EXT_PAGE_TYPES)
            if getattr(item, "page_kind", None) == "probe:rollback_missing"
        ]
        self.assertEqual(providers, [])
        self.assertEqual(len(workspace.list_sources()), 1)

    def test_save_recipe_sidecar_writes_adjacent_view_recipe(self):
        runtime = self._boot()
        fixture, source_id = self._load_synthetic(runtime)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        created = workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 1},
            title="旁车页",
        )
        self.assertTrue(created.ok, created.message)
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        image_path = self.tmp_root / "publication.png"
        image_path.write_bytes(b"\x89PNG\r\n\x1a\n")
        receipt = persistence.save_recipe_sidecar(str(image_path))
        self.assertTrue(receipt.ok, receipt.message)
        sidecar = Path(str(image_path) + ".bsview.json")
        self.assertEqual(Path(receipt.path).resolve(), sidecar.resolve())
        self.assertTrue(sidecar.is_file())
        saved = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertEqual(saved["schema_version"], 8)
        self.assertEqual(len(saved["pages"]), 1)
        validate_recipe_schema8(saved)

    def test_legacy_schema1_migration_loads_end_to_end_with_active_source(self):
        runtime = self._boot()
        fixture, source_id = self._load_synthetic(runtime)
        legacy = _minimal_legacy_document()
        legacy_path = self.tmp_root / "legacy-schema1.bsview.json"
        legacy_path.write_text(json.dumps(legacy, ensure_ascii=False, indent=2), encoding="utf-8")
        persisted = migrate_document_to_schema8(copy.deepcopy(legacy))
        self.assertEqual(persisted["views"][0]["page_id"], "home")
        self.assertEqual(persisted["extra"]["target_page_id"], "home")
        self.assertEqual(persisted["extra"]["home_page_id"], "home")
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        loaded = persistence.load_recipe(str(legacy_path))
        self.assertTrue(loaded.ok, loaded.message)
        self.assertEqual(loaded.migrated_from, 1)
        pages = list(workspace.list_pages())
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0].page_kind, "builtin:home")
        self.assertEqual(pages[0].source_id, source_id)
        views = list(workspace.list_views())
        self.assertTrue(views)
        self.assertEqual(views[0].page_id, pages[0].page_id)
        self.assertTrue(views[0].is_focused)
        self.assertEqual(workspace.active_page().page_id, pages[0].page_id)
        self.assertIn(views[0].view_id, canvas.attached_views())


if __name__ == "__main__":
    unittest.main()
