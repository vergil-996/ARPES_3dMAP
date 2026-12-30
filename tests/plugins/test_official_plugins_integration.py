# -*- coding: utf-8 -*-
"""四个官方外部插件 2.0 集成验收：打包验签、干净安装、占位与真实内核行为。"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_COMPUTE,
    CORE_EXPORT,
    CORE_PERSISTENCE,
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_AGENT_TOOLS,
    EXT_PAGE_TYPES,
    EXT_SETTINGS_PAGES,
    EXT_UI_SLOTS,
    EXT_VOLUME_DISPLAY_HOOKS,
)
from tests.plugins._official_support import (
    PLUGIN_IDS,
    REPO_ROOT,
    activate_plugin_dir,
    boot_runtime,
    build_plugin_package,
    ensure_app,
    find_widget_by_object_name,
    load_source_via_shell,
    plugin_version,
    process_events,
    write_synthetic_4d,
)


class PackagingAndLegacyTests(unittest.TestCase):
    def test_all_four_plugins_build_deterministically_and_verify_ed25519(self):
        from bandscope.kernel import packaging, trust
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        with tempfile.TemporaryDirectory(prefix="bandscope-official-pkg-") as tmp:
            base = Path(tmp)
            private = Ed25519PrivateKey.generate()
            trusted = {"ephemeral-test": trust.encode_public_key(private.public_key())}
            for plugin_id in PLUGIN_IDS:
                with self.subTest(plugin_id=plugin_id):
                    first = build_plugin_package(plugin_id, base / "out1")
                    second = build_plugin_package(plugin_id, base / "out2")
                    self.assertEqual(first.package_sha256, second.package_sha256)
                    self.assertEqual(first.path.read_bytes(), second.path.read_bytes())
                    self.assertEqual(first.plugin_id, plugin_id)
                    self.assertEqual(first.version, plugin_version(plugin_id))
                    files = set(first.files)
                    self.assertTrue(
                        {"plugin.json", "entry.py", "numeric_selftest.py", "tests/selftest.json", "tests/ui_selftest.py",
                         "i18n/zh.json", "i18n/en.json", "i18n/de.json"}
                        <= files,
                        msg=sorted(files),
                    )
                    self.assertFalse(any(name.startswith("tests/") and name not in ("tests/selftest.json", "tests/ui_selftest.py") for name in files), sorted(files))
                    for older_host in ("2.0.0", "2.2.2"):
                        with self.assertRaises(packaging.PackagingError):
                            packaging.verify_archive(first.path, app_version=older_host)
                    verified = packaging.verify_archive(first.path)
                    self.assertEqual(verified.manifest.id, plugin_id)
                    self.assertEqual(verified.manifest.selftest.numeric, "tests/selftest.json")
                    self.assertEqual(verified.manifest.selftest.interaction, "tests/ui_selftest.py")
                    self.assertEqual(verified.package_sha256, first.package_sha256)

                    data = first.path.read_bytes()
                    envelope = trust.build_signature(
                        private, data, purpose=trust.PURPOSE_PLUGIN, key_id="ephemeral-test"
                    )
                    trust.write_signature_sidecar(first.path, envelope)
                    self.assertEqual(
                        trust.verify_file(first.path, purpose=trust.PURPOSE_PLUGIN, trusted_keys=trusted),
                        "ephemeral-test",
                    )
                    source = trust.inspect_package_source(
                        first.path, purpose=trust.PURPOSE_PLUGIN, trusted_keys=trusted
                    )
                    self.assertTrue(source.verified)
                    self.assertFalse(source.rejected)
                    # 篡改包必须被验签拒绝
                    tampered = base / f"tampered-{plugin_id}.bsplugin"
                    tampered.write_bytes(data + b"\x00")
                    trust.write_signature_sidecar(tampered, envelope)
                    with self.assertRaises(trust.TrustError):
                        trust.verify_file(tampered, purpose=trust.PURPOSE_PLUGIN, trusted_keys=trusted)
                    bad_source = trust.inspect_package_source(
                        tampered, purpose=trust.PURPOSE_PLUGIN, trusted_keys=trusted
                    )
                    self.assertTrue(bad_source.rejected)

    def test_legacy_under_2_plugin_archives_are_rejected_with_clear_message(self):
        from bandscope.kernel import discovery, manifest, packaging

        with tempfile.TemporaryDirectory(prefix="bandscope-legacy-") as tmp:
            base = Path(tmp)
            legacy_dir = base / "legacy_plugins" / "flat_band_opacity"
            legacy_dir.mkdir(parents=True)
            legacy_manifest = {
                "id": "flat_band_opacity",
                "name": "平带增强",
                "version": "1.2.3",
                "api_version": 1,
                "requires_app": ">=1.9.0,<2.0.0",
                "entry_point": "entry:FlatBandOpacityPlugin",
                "capabilities": ["opacity_multiplier"],
                "description": "legacy",
                "author": "BandScope",
            }
            (legacy_dir / "plugin.json").write_text(json.dumps(legacy_manifest, ensure_ascii=False), encoding="utf-8")
            (legacy_dir / "entry.py").write_text(
                "from bandscope.extensions.api import Plugin\nclass FlatBandOpacityPlugin(Plugin):\n    pass\n",
                encoding="utf-8",
            )
            loaded = manifest.load_manifest_dir(legacy_dir)
            self.assertFalse(loaded.ok)
            self.assertEqual(loaded.code, ErrorCode.LEGACY_API_UNSUPPORTED.value)
            self.assertIn("BandScope 1.x", loaded.message)
            self.assertIn("2.0", loaded.message)

            with self.assertRaises(packaging.PackagingError) as ctx:
                packaging.build_package(legacy_dir, base / "out")
            self.assertEqual(ctx.exception.code, ErrorCode.LEGACY_API_UNSUPPORTED)

            archive_path = base / "BandScope-flat_band_opacity-1.2.3.bsplugin"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("plugin.json", json.dumps(legacy_manifest, ensure_ascii=False))
                archive.writestr("entry.py", "class FlatBandOpacityPlugin:\n    pass\n")
            for call in (
                lambda: packaging.inspect_package(archive_path, app_version="2.0.0"),
                lambda: packaging.verify_archive(archive_path, app_version="2.0.0"),
            ):
                with self.assertRaises(packaging.PackagingError) as exc_ctx:
                    call()
                self.assertEqual(exc_ctx.exception.code, ErrorCode.LEGACY_API_UNSUPPORTED)
                self.assertIn("BandScope 1.x", exc_ctx.exception.message)

            found = discovery.discover_external_root(base / "legacy_plugins", app_version="2.0.0")
            self.assertEqual(found.plugins, ())
            self.assertEqual(len(found.issues), 1)
            self.assertEqual(found.issues[0].code, ErrorCode.LEGACY_API_UNSUPPORTED.value)
            self.assertIn("BandScope 1.x", found.issues[0].message)


class CleanEnvironmentInstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def test_extracted_packages_install_cleanly_and_stop_with_zero_residue(self):
        from bandscope.kernel import packaging

        with tempfile.TemporaryDirectory(prefix="bandscope-clean-install-") as tmp:
            base = Path(tmp)
            plugins_root = base / "plugins"
            for plugin_id in PLUGIN_IDS:
                built = build_plugin_package(plugin_id, base / "dist")
                packaging.extract_archive(built.path, plugins_root / plugin_id)
            runtime, receipt = boot_runtime(base, external_roots=[plugins_root])
            try:
                self.assertTrue(receipt.ok, receipt.to_dict())
                self.assertTrue(receipt.healthy, receipt.to_dict())
                self.assertFalse(receipt.safe_mode, receipt.to_dict())
                self.assertEqual(receipt.quarantined, ())
                for plugin_id in PLUGIN_IDS:
                    self.assertIn(plugin_id, receipt.activated)
                    instance = runtime.active_instance(plugin_id)
                    self.assertIsNotNone(instance, plugin_id)
                    self.assertTrue(instance.active, plugin_id)
                    self.assertEqual(instance.version, plugin_version(plugin_id))

                pages = runtime.extensions.contributions(EXT_PAGE_TYPES)
                self.assertTrue(
                    any(getattr(item, "page_kind", None) == "edc_waterfall:waterfall" and not getattr(item, "is_missing_plugin_placeholder", False) for item in pages)
                )
                hooks = runtime.extensions.contributions(EXT_VOLUME_DISPLAY_HOOKS)
                self.assertTrue(any(getattr(item, "hook_id", None) == "flat_band_opacity.energy_opacity" for item in hooks))
                settings_ids = {getattr(item, "page_id", None) for item in runtime.extensions.contributions(EXT_SETTINGS_PAGES)}
                self.assertIn("edc_waterfall:settings", settings_ids)
                self.assertIn("voxel_swarm_intro:settings", settings_ids)
                slot_items = {getattr(item, "item_id", None) for item in runtime.extensions.contributions(EXT_UI_SLOTS)}
                self.assertIn("flat_band_opacity:card", slot_items)
                self.assertIn("integral_demo:card", slot_items)
                self.assertIn("edc_waterfall:create_action", slot_items)
                tool_ids = {getattr(item, "tool_id", None) for item in runtime.extensions.contributions(EXT_AGENT_TOOLS)}
                for expected in (
                    "flat_band_opacity:set_state",
                    "integral_demo:analyze",
                    "edc_waterfall:create",
                    "voxel_swarm_intro:set_params",
                ):
                    self.assertIn(expected, tool_ids)

                shell = runtime.services.lookup(CORE_SHELL)
                for command_id in (
                    "flat_band_opacity:clear",
                    "integral_demo:cancel",
                    "voxel_swarm_intro:clear_overlays",
                ):
                    command_receipt = shell.execute_command(command_id)
                    self.assertTrue(command_receipt.ok, (command_id, command_receipt))
            finally:
                runtime.shutdown()
                process_events(self.app, rounds=4)
            self.assertEqual(runtime.extensions.all_records(), ())
            self.assertEqual(runtime.events.subscriber_count(), 0)
            for plugin_id in PLUGIN_IDS:
                self.assertIsNone(runtime.active_instance(plugin_id))


class EdcWaterfallPlaceholderFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def test_recipe_survives_placeholder_losslessly_and_recovers_when_plugin_returns(self):
        from bandscope.contracts.errors import BandScopeError
        from bandscope.kernel import packaging

        with tempfile.TemporaryDirectory(prefix="bandscope-edc-placeholder-") as tmp:
            base = Path(tmp)
            built = build_plugin_package("edc_waterfall", base / "dist")
            extracted = base / "plugins" / "edc_waterfall"
            packaging.extract_archive(built.path, extracted)
            synth = write_synthetic_4d(base / "synthetic_4d.npz")

            # ---- 第一次运行：插件在场，创建瀑布图页并保存配方 ----
            runtime1, receipt1 = boot_runtime(base, external_roots=[base / "plugins"], name="run1")
            try:
                self.assertTrue(receipt1.ok, receipt1.to_dict())
                self.assertIsNotNone(runtime1.active_instance("edc_waterfall"))
                source_id = load_source_via_shell(runtime1, synth)
                workspace = runtime1.services.lookup(CORE_WORKSPACE)
                canvas = runtime1.services.lookup(CORE_CANVAS)
                home = workspace.create_page("builtin:home", source_id=source_id, open_view=True, activate=True)
                self.assertTrue(home.ok, home)
                slice_receipt = workspace.create_page(
                    "builtin:axis_integral",
                    source_id=source_id,
                    parent_page_id=str(home.page_id),
                    params={"source_page_id": str(home.page_id), "axis_index": 0},
                    open_view=True,
                    activate=True,
                )
                self.assertTrue(slice_receipt.ok, slice_receipt)
                self.assertIn(str(slice_receipt.view_id), canvas.attached_views())
                plugin = runtime1.active_instance("edc_waterfall").plugin
                action_result = plugin.runtime.create_waterfall()
                self.assertTrue(action_result.get("ok"), action_result)
                waterfall_page_id = str(action_result["page_id"])
                self.assertTrue(waterfall_page_id)
                page = workspace.get_page(waterfall_page_id)
                self.assertEqual(page.page_kind, "edc_waterfall:waterfall")
                self.assertEqual(page.owner_plugin_id, "edc_waterfall")
                # 用同一份参数另建一个无父页的瀑布页，删掉 2D 轴积分来源页（其 1.x 风格
                # source_page_id 不参与本测试的占位往返，避免无关页在重载时计算报错）。
                waterfall_params = dict(page.provenance.get("params") or {})
                waterfall_title = page.title
                workshop = [item for item in workspace.list_pages() if item.page_kind == "builtin:axis_integral"]
                self.assertEqual(len(workshop), 1)
                self.assertTrue(workspace.delete_page(str(workshop[0].page_id)).ok)
                standalone = workspace.create_page(
                    "edc_waterfall:waterfall",
                    source_id=source_id,
                    params=waterfall_params,
                    title=waterfall_title,
                    open_view=True,
                    activate=True,
                )
                self.assertTrue(standalone.ok, standalone)
                waterfall_page_id = str(standalone.page_id)
                page = workspace.get_page(waterfall_page_id)
                self.assertEqual(page.page_kind, "edc_waterfall:waterfall")
                self.assertEqual(page.owner_plugin_id, "edc_waterfall")

                recipe1_path = base / "recipe1.bsview.json"
                persistence = runtime1.services.lookup(CORE_PERSISTENCE)
                saved1 = persistence.save_recipe(str(recipe1_path))
                self.assertTrue(saved1.ok, saved1)
                self.assertTrue(recipe1_path.is_file())
                document1 = json.loads(recipe1_path.read_text(encoding="utf-8"))
                entries1 = [item for item in document1["pages"] if item.get("page_kind") == "edc_waterfall:waterfall"]
                self.assertEqual(len(entries1), 1, document1["pages"])
                original_entry = entries1[0]
                self.assertEqual(original_entry["owner_plugin_id"], "edc_waterfall")
                self.assertEqual(original_entry["plugin_version"], plugin_version("edc_waterfall"))
                self.assertIn("curves", original_entry["payload"])
            finally:
                runtime1.shutdown()
                process_events(self.app, rounds=4)

            # ---- 第二次运行：插件缺失，载入配方应形成只读占位且导出被拒绝 ----
            runtime2, receipt2 = boot_runtime(base, external_roots=(), name="run2")
            try:
                self.assertTrue(receipt2.ok, receipt2.to_dict())
                self.assertIsNone(runtime2.active_instance("edc_waterfall"))
                persistence = runtime2.services.lookup(CORE_PERSISTENCE)
                loaded = persistence.load_recipe(str(recipe1_path))
                self.assertTrue(loaded.ok, loaded)
                self.assertTrue(loaded.placeholder_page_ids, loaded)
                workspace = runtime2.services.lookup(CORE_WORKSPACE)
                placeholder_pages = [
                    item for item in workspace.list_pages() if item.page_kind == "edc_waterfall:waterfall"
                ]
                self.assertEqual(len(placeholder_pages), 1)
                placeholder_page = placeholder_pages[0]
                placeholder_page_id = str(placeholder_page.page_id)

                export_service = runtime2.services.lookup(CORE_EXPORT)
                blocked = export_service.export_page(
                    placeholder_page_id, "npz", str(base / "placeholder.npz")
                )
                self.assertFalse(blocked.ok, blocked)
                self.assertEqual(blocked.code, ErrorCode.PLUGIN_PROVIDER_MISSING.value, blocked)
                process_events(self.app, rounds=3)
                self.assertIsNotNone(find_widget_by_object_name("missing_plugin_placeholder_widget"))

                recipe2_path = base / "recipe2.bsview.json"
                saved2 = persistence.save_recipe(str(recipe2_path))
                self.assertTrue(saved2.ok, saved2)
                self.assertIn(original_entry["page_id"], saved2.placeholder_page_ids)
                document2 = json.loads(recipe2_path.read_text(encoding="utf-8"))
                entries2 = [item for item in document2["pages"] if item.get("page_kind") == "edc_waterfall:waterfall"]
                self.assertEqual(len(entries2), 1)
                resaved_entry = entries2[0]
                for field in (
                    "page_id",
                    "parent_page_id",
                    "page_kind",
                    "owner_plugin_id",
                    "plugin_version",
                    "plugin_schema_version",
                    "title",
                    "payload",
                    "display_state",
                    "provenance",
                ):
                    self.assertEqual(resaved_entry.get(field), original_entry.get(field), field)

                # ---- 装回插件：真实页型自动接管，页面恢复交互与导出 ----
                reactivated = activate_plugin_dir(runtime2, extracted)
                self.assertTrue(reactivated.active)
                process_events(self.app, rounds=4)
                real_kinds = [
                    getattr(item, "page_kind", None)
                    for item in runtime2.extensions.contributions(EXT_PAGE_TYPES)
                    if getattr(item, "page_kind", None) == "edc_waterfall:waterfall"
                    and not getattr(item, "is_missing_plugin_placeholder", False)
                ]
                self.assertEqual(real_kinds, ["edc_waterfall:waterfall"])
                placeholder_kinds = [
                    getattr(item, "page_kind", None)
                    for item in runtime2.extensions.contributions(EXT_PAGE_TYPES)
                    if getattr(item, "page_kind", None) == "edc_waterfall:waterfall"
                    and getattr(item, "is_missing_plugin_placeholder", False)
                ]
                self.assertEqual(placeholder_kinds, [])
                restored_page = workspace.get_page(placeholder_page_id)
                self.assertIsNotNone(restored_page)
                self.assertEqual(restored_page.page_kind, "edc_waterfall:waterfall")
                exported = export_service.export_page(
                    placeholder_page_id, "npz", str(base / "recovered.npz")
                )
                self.assertTrue(exported.ok, exported)
                self.assertTrue((base / "recovered.npz").is_file())
                process_events(self.app, rounds=4)
                self.assertIsNotNone(find_widget_by_object_name("edc_waterfall_page_widget"))
                bound = [
                    view for view in workspace.list_views()
                    if str(view.page_id or "") == placeholder_page_id
                ]
                self.assertTrue(bound, workspace.list_views())
            finally:
                runtime2.shutdown()
                process_events(self.app, rounds=4)


class IntegralDemoRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def test_real_runtime_async_integral_creates_curve_page_without_focus_steal(self):
        with tempfile.TemporaryDirectory(prefix="bandscope-integral-runtime-") as tmp:
            base = Path(tmp)
            synth = write_synthetic_4d(base / "synthetic_4d.npz")
            runtime, receipt = boot_runtime(base, external_roots=[REPO_ROOT / "plugins"])
            try:
                self.assertTrue(receipt.ok, receipt.to_dict())
                source_id = load_source_via_shell(runtime, synth)
                workspace = runtime.services.lookup(CORE_WORKSPACE)
                canvas = runtime.services.lookup(CORE_CANVAS)
                home = workspace.create_page("builtin:home", source_id=source_id, open_view=True, activate=True)
                self.assertTrue(home.ok, home)
                slice_receipt = workspace.create_page(
                    "builtin:axis_integral",
                    source_id=source_id,
                    parent_page_id=str(home.page_id),
                    params={"source_page_id": str(home.page_id), "axis_index": 0},
                    open_view=True,
                    activate=True,
                )
                self.assertTrue(slice_receipt.ok, slice_receipt)
                self.assertIn(str(slice_receipt.view_id), canvas.attached_views())
                slice_page_id = str(slice_receipt.page_id)
                view_count_before = len(workspace.list_views())
                pages_before = len(workspace.list_pages())
                plugin = runtime.active_instance("integral_demo").plugin
                submitted = plugin.runtime.run_analysis("x")
                self.assertTrue(submitted.get("ok"), submitted)
                deadline = time.monotonic() + 15.0
                pages = list(workspace.list_pages())
                while time.monotonic() < deadline:
                    process_events(self.app, rounds=1)
                    pages = list(workspace.list_pages())
                    if any(page.page_kind == "builtin:generic_curve" for page in pages):
                        break
                    time.sleep(0.02)
                self.assertEqual(len(pages), pages_before + 1)
                curves = [page for page in pages if page.page_kind == "builtin:generic_curve"]
                self.assertEqual(len(curves), 1)
                result_page = curves[0]
                params = result_page.provenance.get("params") or {}
                base_curve = params.get("base_curve") or {}
                self.assertEqual(len(base_curve.get("x_data") or []), len(base_curve.get("y_data") or []))
                self.assertTrue(base_curve.get("x_data"))
                self.assertEqual(workspace.active_page().page_id, slice_page_id)
                self.assertEqual(len(workspace.list_views()), view_count_before)
                self.assertEqual(plugin.runtime.last_axis, "x")
                self.assertEqual(result_page.source_id, source_id)
            finally:
                runtime.shutdown()
                process_events(self.app, rounds=4)


if __name__ == "__main__":
    unittest.main()
