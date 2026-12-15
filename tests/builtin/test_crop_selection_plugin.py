# -*- coding: utf-8 -*-
"""R6B-CropSelection：插件清单、扩展点贡献、工具栏与架构约束测试。"""
from __future__ import annotations

import json
import os
import re
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from bandscope.contracts.canvas import DEFAULT_EXCLUSIVITY_GROUP
from bandscope.contracts.plugin import PluginOrigin
from bandscope.contracts.services import EXT_AGENT_TOOLS, EXT_CANVAS_TOOLS, EXT_UI_SLOTS
from bandscope.contracts.ui import SlotContribution
from bandscope.kernel.manifest import validate_manifest_payload

from bandscope.builtin.crop_selection.entry import (
    COMMAND_ADD_SELECTION,
    COMMAND_APPLY_CROP,
    COMMAND_APPLY_ERASE,
    COMMAND_LIST_SELECTIONS,
    CROP_BUTTON_OBJECT_NAME,
    SELECTION_BUTTON_OBJECT_NAME,
)
from bandscope.builtin.crop_selection.model import (
    CROP_ANCHOR_ID,
    CROP_TOOL_ID,
    SELECTION_ANCHOR_ID,
    SELECTION_MENU_ANCHOR_ID,
    SELECTION_TOOL_ID,
)
from tests.builtin.test_crop_selection_support import CropFixture

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = REPO_ROOT / "bandscope" / "builtin" / "crop_selection"


class CropSelectionManifestTests(unittest.TestCase):
    def test_plugin_json_is_valid_v2_manifest(self):
        payload = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        result = validate_manifest_payload(
            payload,
            origin=PluginOrigin.BUNDLED,
            app_version="2.0.0",
            source_dir=PLUGIN_DIR,
        )
        self.assertTrue(result.ok, result.problems)
        manifest = result.manifest
        self.assertEqual(manifest.id, "builtin.crop_selection")
        self.assertEqual(manifest.manifest_version, 2)
        self.assertEqual(manifest.api_version, "2.0")
        self.assertEqual(manifest.requires_app, ">=2.0.0,<3.0.0")
        self.assertEqual(manifest.entry_point, "entry:CropSelectionPlugin")
        self.assertEqual(manifest.provides_services, ())
        self.assertEqual(set(manifest.contributes.canvas_tools), {CROP_TOOL_ID, SELECTION_TOOL_ID})
        self.assertIn("anchor:ctx.selection", (PLUGIN_DIR / "model.py").read_text(encoding="utf-8"))

    def test_entry_symbol_is_bandscope_plugin(self):
        from bandscope.contracts.plugin import BandScopePlugin
        from bandscope.builtin.crop_selection.entry import CropSelectionPlugin

        self.assertTrue(issubclass(CropSelectionPlugin, BandScopePlugin))


class CropSelectionContributionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fx = CropFixture(with_shell=True)

    @classmethod
    def tearDownClass(cls):
        cls.fx.close()

    def test_canvas_tool_providers_and_protocol_surface(self):
        providers = {
            item.tool_id: item
            for item in self.fx.kernel.contributions(EXT_CANVAS_TOOLS)
            if getattr(item, "tool_id", "").startswith("builtin.crop_selection:")
        }
        self.assertEqual(set(providers), {CROP_TOOL_ID, SELECTION_TOOL_ID})
        crop = providers[CROP_TOOL_ID]
        selection = providers[SELECTION_TOOL_ID]
        self.assertEqual(crop.anchor_id, CROP_ANCHOR_ID)
        self.assertEqual(selection.anchor_id, SELECTION_ANCHOR_ID)
        self.assertEqual(crop.owner_plugin_id, "builtin.crop_selection")
        for provider in (crop, selection):
            tool = provider.tool
            self.assertEqual(tool.tool_id, provider.tool_id)
            self.assertEqual(tool.exclusivity_group, DEFAULT_EXCLUSIVITY_GROUP)
            self.assertEqual(tool.owner_plugin_id, "builtin.crop_selection")
            for name in ("on_activate", "on_deactivate", "on_pointer_event"):
                self.assertTrue(callable(getattr(tool, name)))

    def test_slot_contributions_use_module_level_factories(self):
        slots = [
            item
            for item in self.fx.kernel.contributions(EXT_UI_SLOTS)
            if isinstance(item, SlotContribution)
            and item.item_id.startswith(("anchor:tool.", "builtin.crop_selection:"))
            and item.slot_id in ("canvas.floating_toolbar", "canvas.context_menu")
        ]
        toolbar = {item.item_id: item for item in slots if item.slot_id == "canvas.floating_toolbar"}
        self.assertEqual(set(toolbar), {CROP_ANCHOR_ID, SELECTION_ANCHOR_ID})
        for item in toolbar.values():
            self.assertIsNone(item.anchor)
            self.assertIsNotNone(item.widget_factory)
            self.assertIsNone(getattr(item.widget_factory, "__self__", None))

        menu = [item for item in slots if item.slot_id == "canvas.context_menu"]
        self.assertEqual(len(menu), 4)
        for item in menu:
            self.assertIsNotNone(item.anchor)
            self.assertEqual(item.anchor.relative_to, SELECTION_MENU_ANCHOR_ID)
            self.assertEqual(item.anchor.position, "after")
            self.assertIsNotNone(item.action_factory)
            self.assertIsNone(getattr(item.action_factory, "__self__", None))

    def test_agent_tools_and_commands_are_executable(self):
        tools = list(self.fx.kernel.contributions(EXT_AGENT_TOOLS))
        crop_tools = [item for item in tools if item.tool_id.startswith("builtin.crop_selection:")]
        self.assertEqual(len(crop_tools), 4)
        for item in crop_tools:
            self.assertIsNone(item.handler)
            self.assertTrue(item.command_id)
            self.assertNotIn("handler", item.to_dict())
            self.assertIn(item.command_id, self.fx.shell.commands)
        self.assertIn(COMMAND_APPLY_CROP, self.fx.shell.commands)
        self.assertIn(COMMAND_APPLY_ERASE, self.fx.shell.commands)
        self.assertIn(COMMAND_LIST_SELECTIONS, self.fx.shell.commands)
        self.assertIn(COMMAND_ADD_SELECTION, self.fx.shell.commands)
        listed = self.fx.shell.execute_command(COMMAND_LIST_SELECTIONS)
        self.assertTrue(listed.ok, listed.message)

    def test_toolbar_buttons_toggle_mutually_exclusive_tools(self):
        fx = CropFixture()
        self.addCleanup(fx.close)
        fx.add_map_view("v-bar", "p-bar")
        crop_button = fx.make_toolbar_widget(CROP_ANCHOR_ID)
        selection_button = fx.make_toolbar_widget(SELECTION_ANCHOR_ID)
        self.addCleanup(crop_button.deleteLater)
        self.addCleanup(selection_button.deleteLater)
        self.assertEqual(crop_button.objectName(), CROP_BUTTON_OBJECT_NAME)
        self.assertEqual(selection_button.objectName(), SELECTION_BUTTON_OBJECT_NAME)
        self.assertTrue(crop_button.isCheckable())
        self.assertTrue(selection_button.isCheckable())

        crop_button.click()
        self.assertEqual(fx.active_tool("v-bar").tool_id, CROP_TOOL_ID)
        self.assertTrue(crop_button.isChecked())
        self.assertFalse(selection_button.isChecked())
        self.assertIsNotNone(fx.manager.crop_controller.selection_for_page("p-bar"))

        selection_button.click()
        self.assertEqual(fx.active_tool("v-bar").tool_id, SELECTION_TOOL_ID)
        self.assertFalse(crop_button.isChecked())
        self.assertTrue(selection_button.isChecked())
        self.assertEqual(fx.manager.selection_controller.active_selection_id, 1)

        # 再点一次关闭框选，两个工具都退出。
        selection_button.click()
        self.assertIsNone(fx.active_tool("v-bar"))
        self.assertFalse(selection_button.isChecked())
        self.assertFalse(crop_button.isChecked())

    def test_context_menu_actions_drive_manager(self):
        fx = CropFixture()
        self.addCleanup(fx.close)
        fx.add_map_view("v-menu", "p-menu")
        contributions = [
            item
            for item in fx.kernel.contributions(EXT_UI_SLOTS)
            if isinstance(item, SlotContribution)
            and item.slot_id == "canvas.context_menu"
            and item.item_id.startswith("builtin.crop_selection:")
        ]
        by_text = {}
        for item in contributions:
            with fx.as_plugin():
                action = item.action_factory(fx.plugin_ctx)
            by_text[action.text()] = action
            self.addCleanup(action.deleteLater)
        self.assertEqual(set(by_text), {"裁剪", "置空", "新建选区", "移除当前选区"})
        by_text["新建选区"].trigger()
        self.assertEqual(fx.active_tool("v-menu").tool_id, SELECTION_TOOL_ID)
        self.assertEqual(fx.manager.selection_controller.active_selection_id, 1)
        by_text["新建选区"].trigger()
        self.assertEqual(fx.manager.selection_controller.active_selection_id, 2)
        by_text["移除当前选区"].trigger()
        self.assertEqual(
            [entry.selection_id for entry in fx.manager.selection_controller.entries_for_page("p-menu")],
            [1],
        )


class CropSelectionRealKernelTests(unittest.TestCase):
    def test_real_kernel_boot_loads_plugin_under_contract_proxies(self):
        import shutil
        import tempfile
        from PyQt5.QtCore import QCoreApplication, QEvent
        from bandscope.kernel.lifecycle import KernelRuntime
        from tests.builtin.test_canvas_helpers import ensure_app

        app = ensure_app()
        tmp = Path(tempfile.mkdtemp(prefix="bandscope-r6b-kernel-"))
        runtime = None
        try:
            builtin = tmp / "builtin"
            builtin.mkdir()
            for name in ("shell", "workspace", "data", "canvas", "updates", "crop_selection"):
                shutil.copytree(
                    REPO_ROOT / "bandscope" / "builtin" / name,
                    builtin / name,
                    ignore=shutil.ignore_patterns("__pycache__"),
                )
            real_manifest = json.loads(
                (REPO_ROOT / "bandscope" / "builtin" / "product_manifest.json").read_text(
                    encoding="utf-8"
                )
            )
            keep = {
                "builtin.shell", "builtin.workspace", "builtin.data",
                "builtin.canvas", "builtin.updates", "builtin.crop_selection",
            }
            manifest = dict(real_manifest)
            manifest["bundled_plugins"] = []
            for entry in real_manifest["bundled_plugins"]:
                if entry["id"] in keep:
                    manifest["bundled_plugins"].append(dict(entry))
                else:
                    # 未复制的条目一律按 planned 登记：只用于满足核心服务默认提供者校验，
                    # 也不会被静态发现当成可加载插件（其目录不在临时 builtin 根下）。
                    # 不能沿用真实状态——真实清单里的 in_progress 条目若被丢掉，
                    # core.persistence / core.export 的默认提供者校验会以 manifest_invalid 失败。
                    item = dict(entry)
                    item["status"] = "planned"
                    manifest["bundled_plugins"].append(item)
            manifest_path = tmp / "product_manifest.json"
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            data_root = tmp / "data"
            settings = data_root / "settings"
            settings.mkdir(parents=True)
            (settings / "builtin.data.json").write_text(
                json.dumps({"derived_root": str(tmp / "derived")}), encoding="utf-8"
            )
            runtime = KernelRuntime(
                data_root=data_root,
                product_manifest_path=manifest_path,
                builtin_root=builtin,
            )
            receipt = runtime.boot()
            self.assertTrue(receipt.ok, receipt.to_dict())
            instance = runtime.active_instance("builtin.crop_selection")
            self.assertIsNotNone(instance)
            self.assertTrue(instance.active)
            tools = [
                getattr(item, "tool_id", None)
                for item in instance.context.contributions(EXT_CANVAS_TOOLS)
            ]
            self.assertEqual(set(tools), {CROP_TOOL_ID, SELECTION_TOOL_ID})
            canvas_proxy = instance.context.get_service("core.canvas")
            self.assertTrue(canvas_proxy.health_check())
            self.assertIsInstance(tuple(canvas_proxy.attached_views()), tuple)
        finally:
            if runtime is not None:
                try:
                    runtime.shutdown()
                except Exception:
                    pass
            for _ in range(3):
                QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
                app.processEvents()
            shutil.rmtree(tmp, ignore_errors=True)


class CropSelectionArchitectureBoundaryTests(unittest.TestCase):
    def test_no_private_canvas_or_forbidden_service_calls(self):
        forbidden = (
            "owner_scope",
            "release_owner",
            "reload_owner_views",
            "notify_page_updated",
            "refresh_volume_display",
            ".shutdown(",
            ".attach_view(",
            ".detach_view(",
            "canvas._views",
            "canvas._overlays",
            "bandscope.app",
            "bandscope.builtin.canvas",
        )
        for path in sorted(PLUGIN_DIR.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            for token in forbidden:
                self.assertNotIn(token, source, f"{path.name} 出现禁用依赖/私有调用：{token}")
            self.assertIsNone(
                re.search(r"acquire_overlay_layer\([^\n]*owner_plugin_id", source),
                f"{path.name} 的 acquire_overlay_layer 不得显式传 owner_plugin_id",
            )
            self.assertIsNone(
                re.search(r"ctx\.publish\(\s*[\"'](workspace|data|shell|canvas|kernel)\.", source),
                f"{path.name} 不得发布核心命名空间事件",
            )

    def test_all_events_use_plugin_namespace(self):
        source = (PLUGIN_DIR / "model.py").read_text(encoding="utf-8")
        topics = re.findall(r'EVENT_[A-Z_]+\s*=\s*"([^"]+)"', source)
        self.assertTrue(topics)
        for topic in topics:
            self.assertTrue(topic.startswith("builtin.crop_selection."), topic)

    def test_no_hardcoded_page_kind_literals(self):
        for path in sorted(PLUGIN_DIR.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            # 业务页型字面量不应出现在本插件里；只允许通用 probe/扩展点标识。
            self.assertNotRegex(source, r'page_kind\s*==\s*["\']')
            self.assertNotRegex(source, r'page_kind\s+in\s+\{"')


if __name__ == "__main__":
    unittest.main()
