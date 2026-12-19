# -*- coding: utf-8 -*-
import json
import tempfile
import unittest
from pathlib import Path

from bandscope.app_metadata import APP_VERSION
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.plugin import PluginOrigin
from bandscope.kernel import compat, discovery, manifest
from tests.kernel._fixtures import core_decl, write_legacy_plugin, write_plugin


class CompatLegacyRejectionTests(unittest.TestCase):
    def test_all_legacy_api_versions_1_to_7_rejected(self):
        for api_version in range(1, 8):
            payload = {
                "id": f"legacy_{api_version}",
                "name": "旧插件",
                "version": "1.0.0",
                "api_version": api_version,
                "requires_app": ">=1.10.0,<1.11.0",
                "entry_module": "plugin",
                "entry_object": "Plugin",
            }
            result = manifest.validate_manifest_payload(payload, origin=PluginOrigin.LOCAL_UNSIGNED)
            self.assertFalse(result.ok)
            self.assertEqual(result.code, ErrorCode.LEGACY_API_UNSUPPORTED.value)
            self.assertIn(f"API {api_version}", result.message)
            self.assertIsNone(result.manifest)

    def test_missing_manifest_version_is_legacy(self):
        payload = {"id": "old", "name": "old", "version": "1.0.0", "api_version": 5, "requires_app": "1.28.0"}
        result = manifest.validate_manifest_payload(payload)
        self.assertEqual(result.code, ErrorCode.LEGACY_API_UNSUPPORTED.value)
        self.assertIn("API 5", result.message)

    def test_requires_app_not_satisfying_2_0_is_legacy(self):
        for requires_app in ("1.28.0", ">=1.10.0,<1.11.0", ">=2.1.0,<3.0.0"):
            payload = {
                "manifest_version": 2,
                "id": "old.range",
                "name": "old",
                "version": "1.0.0",
                "api_version": "2.0",
                "requires_app": requires_app,
                "entry_point": "entry:Plugin",
            }
            result = manifest.validate_manifest_payload(payload, origin=PluginOrigin.LOCAL_UNSIGNED)
            self.assertFalse(result.ok)
            self.assertEqual(result.code, ErrorCode.LEGACY_API_UNSUPPORTED.value, msg=requires_app)

    def test_check_legacy_returns_structured_exception(self):
        rejected = compat.check_legacy({
            "id": "old", "api_version": 3, "requires_app": ">=1.0.0,<2.0.0"
        })
        self.assertIsNotNone(rejected)
        self.assertEqual(rejected.code, ErrorCode.LEGACY_API_UNSUPPORTED)
        self.assertIn("API 3", rejected.message)


class ManifestValidationTests(unittest.TestCase):
    def _valid_payload(self, **overrides):
        payload = {
            "manifest_version": 2,
            "id": "my.plugin",
            "name": "测试插件",
            "version": "1.0.0",
            "api_version": "2.0",
            "requires_app": ">=2.0.0,<3.0.0",
            "entry_point": "entry:Plugin",
            "provides_services": [],
            "consumes_services": [],
            "contributes": {},
            "permissions": ["read_data"],
            "selftest": {},
        }
        payload.update(overrides)
        return payload

    def test_valid_v2_manifest_parses(self):
        result = manifest.validate_manifest_payload(self._valid_payload(), origin=PluginOrigin.LOCAL_UNSIGNED)
        self.assertTrue(result.ok, result.problems)
        self.assertEqual(result.manifest.id, "my.plugin")
        self.assertEqual(result.manifest.manifest_version, 2)
        self.assertEqual(result.manifest.api_version, "2.0")
        self.assertEqual(result.manifest.origin, PluginOrigin.LOCAL_UNSIGNED)

    def test_external_builtin_prefix_rejected_as_reserved(self):
        for origin in (PluginOrigin.LOCAL_UNSIGNED, PluginOrigin.OFFICIAL_SIGNED, None):
            payload = self._valid_payload(id="builtin.hijack")
            result = manifest.validate_manifest_payload(payload, origin=origin)
            self.assertFalse(result.ok)
            self.assertEqual(result.code, ErrorCode.RESERVED_PLUGIN_ID.value, msg=str(origin))
        bundled = manifest.validate_manifest_payload(self._valid_payload(id="builtin.shell"), origin=PluginOrigin.BUNDLED)
        self.assertTrue(bundled.ok, bundled.problems)

    def test_invalid_manifest_fields(self):
        cases = [
            {"id": "BadUpper"},
            {"api_version": "3.0"},
            {"api_version": 8},
            {"version": "not-a-version"},
            {"entry_point": "entry"},
            {"entry_point": "bad-module:Plugin"},
            {"contributes": {"unknown_field": []}},
            {"provides_services": [{"service_id": "core.shell", "version": "2.0", "role": "extension"}]},
            {"consumes_services": "bad"},
            {"permissions": "read_data"},
            {"requires_app": ""},
        ]
        for overrides in cases:
            payload = self._valid_payload(**overrides)
            result = manifest.validate_manifest_payload(payload, origin=PluginOrigin.LOCAL_UNSIGNED)
            self.assertFalse(result.ok, msg=overrides)
            self.assertEqual(result.code, ErrorCode.MANIFEST_INVALID.value, msg=overrides)

    def test_core_provider_declaration_and_version(self):
        good = manifest.validate_manifest_payload(
            self._valid_payload(provides_services=[core_decl("core.canvas", ">=2.0,<3.0")]),
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertTrue(good.ok, good.problems)
        bad_version = manifest.validate_manifest_payload(
            self._valid_payload(provides_services=[core_decl("core.canvas", "1.0")]),
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertEqual(bad_version.code, ErrorCode.MANIFEST_INVALID.value)

    def test_selftest_whitelist_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = write_plugin(
                tmp,
                "p.selftest",
                selftest={"numeric": "tests/selftest.json", "interaction": "tests/ui_selftest.py"},
                extra_files={"tests/selftest.json": "{}", "tests/ui_selftest.py": "def run(driver): pass\n"},
            )
            result = manifest.load_manifest_dir(plugin_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
            self.assertTrue(result.ok, result.problems)
            self.assertEqual(result.manifest.selftest.numeric, "tests/selftest.json")
            # 不在白名单的测试文件声明被拒绝
            bad_dir = write_plugin(
                tmp,
                "p.selftest.bad",
                selftest={"numeric": "tests/other.json"},
                extra_files={"tests/other.json": "{}"},
            )
            bad = manifest.load_manifest_dir(bad_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
            self.assertFalse(bad.ok)
            self.assertEqual(bad.code, ErrorCode.MANIFEST_INVALID.value)

    def test_load_manifest_file_invalid_json_and_missing_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad" / "plugin.json"
            bad.parent.mkdir(parents=True)
            bad.write_text("{not json", encoding="utf-8")
            result = manifest.load_manifest_file(bad)
            self.assertFalse(result.ok)
            self.assertEqual(result.code, ErrorCode.MANIFEST_INVALID.value)

            plugin_dir = write_plugin(tmp, "p.noentry")
            (plugin_dir / "entry.py").unlink()
            missing_entry = manifest.load_manifest_dir(plugin_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
            self.assertFalse(missing_entry.ok)
            self.assertEqual(missing_entry.code, ErrorCode.MANIFEST_INVALID.value)


class DiscoveryTests(unittest.TestCase):
    def test_discovery_is_static_never_imports_plugin_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "imported.marker"
            malicious_source = (
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text('imported', encoding='utf-8')\n"
                "raise RuntimeError('discovery must not import plugin source')\n"
            )
            builtin_root = Path(tmp) / "builtin"
            write_plugin(builtin_root, "builtin.active", directory="active", entry_source=malicious_source)
            write_plugin(builtin_root, "builtin.finished", directory="finished", entry_source=malicious_source)
            product = {
                "manifest_version": 2,
                "product": "BandScope",
                "contracts_version": "2.0-rc1",
                "target_app_version": "2.0.0",
                "core_services": [],
                "bundled_plugins": [
                    {"id": "builtin.active", "directory": "active", "status": "in_progress", "provides_services": []},
                    {"id": "builtin.finished", "directory": "finished", "status": "implemented", "provides_services": []},
                    {"id": "builtin.planned", "directory": "planned", "status": "planned", "provides_services": []},
                ],
            }
            (builtin_root / "product_manifest.json").write_text(json.dumps(product), encoding="utf-8")
            result = discovery.discover_bundled()
            # 显式指定根目录重新发现，避免读到仓库真实随附目录
            result = discovery.discover_bundled(builtin_root=builtin_root)
            ids = sorted(item.plugin_id for item in result.plugins)
            self.assertEqual(ids, ["builtin.active", "builtin.finished"])
            self.assertEqual(result.skipped, ("builtin.planned",))
            self.assertFalse(marker.exists(), "发现阶段不得导入插件源码")
            self.assertFalse(any("_bandscope_pkg" in name for name in sys.modules))
            self.assertTrue(all(item.origin is PluginOrigin.BUNDLED for item in result.plugins))

    def test_bundled_loadable_missing_directory_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            builtin_root = Path(tmp) / "builtin"
            builtin_root.mkdir()
            product = {
                "manifest_version": 2,
                "core_services": [],
                "bundled_plugins": [
                    {"id": "builtin.missing", "directory": "missing", "status": "in_progress", "provides_services": []},
                ],
            }
            (builtin_root / "product_manifest.json").write_text(json.dumps(product), encoding="utf-8")
            result = discovery.discover_bundled(builtin_root=builtin_root)
            self.assertEqual(result.plugins, ())
            self.assertEqual(len(result.issues), 1)
            self.assertEqual(result.issues[0].plugin_id, "builtin.missing")

    def test_product_manifest_corrupt_reports_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            builtin_root = Path(tmp) / "builtin"
            builtin_root.mkdir()
            (builtin_root / "product_manifest.json").write_text("{bad", encoding="utf-8")
            result = discovery.discover_bundled(builtin_root=builtin_root)
            self.assertIsNone(result.product_manifest)
            self.assertEqual(len(result.issues), 1)
            self.assertEqual(result.issues[0].code, ErrorCode.MANIFEST_INVALID.value)

    def test_external_discovery_rejects_legacy_and_reserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "external"
            write_legacy_plugin(root, "legacy.three", api_version=3)
            write_plugin(root, "builtin.evil")
            result = discovery.discover_external_root(root)
            self.assertEqual(result.plugins, ())
            codes = sorted(item.code for item in result.issues)
            self.assertIn(ErrorCode.LEGACY_API_UNSUPPORTED.value, codes)
            self.assertIn(ErrorCode.RESERVED_PLUGIN_ID.value, codes)

    def test_repository_product_manifest_loads(self):
        product = discovery.load_product_manifest()
        self.assertEqual(product.manifest_version, 2)
        self.assertEqual(product.target_app_version, APP_VERSION)
        self.assertTrue(product.defaults)
        self.assertEqual(len(product.bundled_plugins), 15)


import sys

if __name__ == "__main__":
    unittest.main()
