# -*- coding: utf-8 -*-
import json
import sys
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
        future_major = int(APP_VERSION.split(".")[0]) + 1
        future_range = f">={future_major}.0.0,<{future_major + 1}.0.0"
        for requires_app in ("1.28.0", ">=1.10.0,<1.11.0", future_range):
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
            self.assertIn("需要主程序", result.message, msg=requires_app)
            self.assertIn(compat.KERNEL_APP_VERSION, result.message, msg=requires_app)
            self.assertNotIn("1.x 旧接口（API 2.0）", result.message, msg=requires_app)

    def test_invalid_requires_app_syntax_is_manifest_invalid_not_legacy(self):
        payload = {
            "manifest_version": 2,
            "id": "bad.req",
            "name": "bad",
            "version": "1.0.0",
            "api_version": "2.0",
            "requires_app": ">>>not-a-version",
            "entry_point": "entry:Plugin",
        }
        result = manifest.validate_manifest_payload(payload, origin=PluginOrigin.LOCAL_UNSIGNED)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, ErrorCode.MANIFEST_INVALID.value)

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

    def test_action_access_requires_supported_host_and_declared_ids(self):
        valid = self._valid_payload(
            requires_app=">=2.3.0,<3.0.0",
            contributes={"agent_tools": ["my.plugin:read", "my.plugin:write"]},
            action_access={"version": 1, "actions": {"my.plugin:read": "internal"}},
        )
        parsed = manifest.validate_manifest_payload(valid)
        self.assertTrue(parsed.ok, parsed.problems)
        self.assertEqual(parsed.manifest.action_access_version, 1)
        self.assertEqual(parsed.manifest.action_access, {"my.plugin:read": "internal"})
        self.assertFalse(manifest.validate_manifest_payload(valid, app_version="2.2.2").ok)
        for requires in (">=2.0.0,<3", ">=2.2.0,!=2.2.2", "!=2.2.2"):
            with self.subTest(requires=requires):
                self.assertFalse(manifest.validate_manifest_payload(dict(valid, requires_app=requires)).ok)
        for invalid in (None, [], {"version": True}, {"version": 2}, {"version": 1, "actions": []},
                        {"version": 1, "actions": {"my.plugin:other": "external"}},
                        {"version": 1, "actions": {"my.plugin:read": "always"}}):
            with self.subTest(declaration=invalid):
                self.assertFalse(manifest.validate_manifest_payload(dict(valid, action_access=invalid)).ok)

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


class ExtensionManifestAndStaticCompatTests(unittest.TestCase):
    """阶段一验收：自定义扩展点定义、贡献、依赖声明、冲突校验与静态跨包兼容检查。"""

    def _base(self, plugin_id: str, **overrides):
        payload = {
            "manifest_version": 2,
            "id": plugin_id,
            "name": plugin_id,
            "version": "1.0.0",
            "api_version": "2.0",
            "requires_app": ">=2.0.6,<3.0.0",
            "entry_point": "entry:Plugin",
            "provides_services": [],
            "consumes_services": [],
            "contributes": {},
            "permissions": [],
        }
        payload.update(overrides)
        return payload

    def test_two_third_party_manifests_static_compat_without_importing_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "imported.marker"
            poison = (
                "from pathlib import Path\n"
                f"Path({str(marker)!r}).write_text('imported', encoding='utf-8')\n"
                "raise RuntimeError('static check must never import plugin code')\n"
            )
            fit_dir = write_plugin(
                tmp,
                "lab_fit",
                entry_source=poison,
                manifest_extra={
                    "requires_app": ">=2.0.6,<3.0.0",
                    "extensions": {
                        "defines": [
                            {"id": "lab_fit:models", "version": "1.0", "description": "拟合模型"}
                        ]
                    },
                },
            )
            lines_dir = write_plugin(
                tmp,
                "lab_lines",
                entry_source=poison,
                manifest_extra={
                    "requires_app": ">=2.0.6,<3.0.0",
                    "extensions": {
                        "contributes": [
                            {
                                "point": "lab_fit:models",
                                "accepts": ">=1,<2",
                                "id": "lab_lines:asymmetric",
                                "version": "1.0",
                                "entry": "asymmetric",
                            }
                        ]
                    },
                },
            )
            report = manifest.inspect_manifest_extensions([fit_dir, lines_dir])
            self.assertTrue(report.ok, report.issues)
            self.assertFalse(marker.exists(), "静态读取清单绝不能执行入口代码")
            point_map = {item.id: item for item in report.points}
            self.assertIn("lab_fit:models", point_map)
            self.assertEqual(point_map["lab_fit:models"].owner_plugin_id, "lab_fit")
            self.assertEqual(len(report.contributions), 1)
            contrib = report.contributions[0]
            self.assertEqual(contrib.contribution_id, "lab_lines:asymmetric")
            self.assertEqual(contrib.owner_plugin_id, "lab_fit")
            self.assertTrue(contrib.compatible)

    def test_static_compat_detects_version_mismatch(self):
        fit = manifest.require_manifest_payload(
            self._base(
                "lab_fit",
                extensions={"defines": [{"id": "lab_fit:models", "version": "2.0"}]},
            ),
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        lines = manifest.require_manifest_payload(
            self._base(
                "lab_lines",
                extensions={
                    "contributes": [
                        {
                            "point": "lab_fit:models",
                            "accepts": ">=1,<2",
                            "id": "lab_lines:asymmetric",
                            "version": "1.0",
                            "entry": "asymmetric",
                        }
                    ]
                },
            ),
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        report = manifest.inspect_manifest_extensions([fit, lines])
        self.assertEqual(len(report.contributions), 1)
        self.assertFalse(report.contributions[0].compatible)
        self.assertIn("2.0", report.contributions[0].reason)
        codes = {issue.code for issue in report.issues}
        self.assertIn(ErrorCode.VERSION_INCOMPATIBLE.value, codes)

    def test_namespace_duplicate_and_invalid_version_rejected(self):
        cases = [
            # 错误命名空间：定义他人点或官方点
            self._base("lab_bad", extensions={"defines": [{"id": "other_plugin:models", "version": "1.0"}]}),
            self._base("lab_bad", extensions={"defines": [{"id": "ext.denoise_methods", "version": "1.0"}]}),
            self._base("lab_bad", extensions={"defines": [{"id": "no_colon_point", "version": "1.0"}]}),
            # 重复定义
            self._base(
                "lab_bad",
                extensions={
                    "defines": [
                        {"id": "lab_bad:p", "version": "1.0"},
                        {"id": "lab_bad:p", "version": "1.1"},
                    ]
                },
            ),
            # 错误贡献命名空间
            self._base(
                "lab_bad",
                extensions={
                    "contributes": [
                        {"point": "lab_fit:models", "accepts": ">=1,<2", "id": "other:c1", "version": "1.0", "entry": "fn"}
                    ]
                },
            ),
            # 重复贡献 ID
            self._base(
                "lab_bad",
                extensions={
                    "contributes": [
                        {"point": "lab_fit:models", "accepts": ">=1,<2", "id": "lab_bad:c1", "version": "1.0", "entry": "fn"},
                        {"point": "lab_fit:models", "accepts": ">=1,<2", "id": "lab_bad:c1", "version": "1.1", "entry": "fn2"},
                    ]
                },
            ),
            # 非法版本范围
            self._base(
                "lab_bad",
                extensions={
                    "contributes": [
                        {"point": "lab_fit:models", "accepts": ">>>bad", "id": "lab_bad:c1", "version": "1.0", "entry": "fn"}
                    ]
                },
            ),
            # entry 不得包含模块分隔符
            self._base(
                "lab_bad",
                extensions={
                    "contributes": [
                        {"point": "lab_fit:models", "accepts": ">=1,<2", "id": "lab_bad:c1", "version": "1.0", "entry": "mod:fn"}
                    ]
                },
            ),
            # 非法依赖版本范围
            self._base(
                "lab_bad",
                extensions={"dependencies": [{"kind": "plugin", "target": "lab_fit", "version": ">>>bad"}]},
            ),
        ]
        for payload in cases:
            result = manifest.validate_manifest_payload(payload, origin=PluginOrigin.LOCAL_UNSIGNED)
            self.assertFalse(result.ok, msg=payload)
            self.assertEqual(result.code, ErrorCode.MANIFEST_INVALID.value, msg=payload)

    def test_dependencies_default_optional_and_legacy_consumes_conflict_detected(self):
        # extensions.dependencies 省略 required 时默认为可选 (False)
        parsed = manifest.require_manifest_payload(
            self._base(
                "lab_consumer",
                consumes_services=[{"service_id": "core.data", "version": ">=2.0,<3.0"}],
                extensions={
                    "dependencies": [
                        {"kind": "extension_point", "target": "lab_fit:models", "version": ">=1,<2"},
                        {"kind": "service", "target": "core.data", "version": ">=2.0,<3.0", "required": True},
                    ]
                },
            ),
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        # 旧 consumes_services 省略 optional 时按必需处理 (optional=False)
        self.assertFalse(parsed.consumes_services[0].optional)
        ep_dep = next(d for d in parsed.extensions.dependencies if d.target == "lab_fit:models")
        self.assertFalse(ep_dep.required)

        # 两套声明对同一服务 required/optional 冲突时报错并指出字段
        conflict = manifest.validate_manifest_payload(
            self._base(
                "lab_conflict",
                consumes_services=[{"service_id": "core.data", "version": ">=2.0,<3.0", "optional": False}],
                extensions={
                    "dependencies": [
                        {"kind": "service", "target": "core.data", "version": ">=2.0,<3.0", "required": False},
                    ]
                },
            ),
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertFalse(conflict.ok)
        self.assertEqual(conflict.code, ErrorCode.MANIFEST_INVALID.value)
        joined = " ".join(conflict.problems)
        self.assertIn("consumes_services", joined)
        self.assertIn("extensions.dependencies", joined)

    def test_new_fields_require_excluding_2_0_5_and_2_0_5_rejects_them(self):
        # 外部插件使用 extensions 但 requires_app 仍接受 2.0.5 -> manifest_invalid
        bad_range = manifest.validate_manifest_payload(
            self._base(
                "lab_fit",
                requires_app=">=2.0.0,<3.0.0",
                extensions={"defines": [{"id": "lab_fit:models", "version": "1.0"}]},
            ),
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertFalse(bad_range.ok)
        self.assertEqual(bad_range.code, ErrorCode.MANIFEST_INVALID.value)

        # 使用 >=2.0.6,<3.0.0：2.0.6 接受，2.0.5 拒绝
        good_payload = self._base(
            "lab_fit",
            requires_app=">=2.0.6,<3.0.0",
            contributes={"source_transforms": ["lab_fit:tx"]},
            extensions={"defines": [{"id": "lab_fit:models", "version": "1.0"}]},
        )
        ok_new = manifest.validate_manifest_payload(
            good_payload, origin=PluginOrigin.LOCAL_UNSIGNED, app_version="2.0.6"
        )
        self.assertTrue(ok_new.ok, ok_new.problems)
        self.assertEqual(ok_new.manifest.contributes.source_transforms, ("lab_fit:tx",))

        rejected_205 = manifest.validate_manifest_payload(
            good_payload, origin=PluginOrigin.LOCAL_UNSIGNED, app_version="2.0.5"
        )
        self.assertFalse(rejected_205.ok)
        self.assertEqual(rejected_205.code, ErrorCode.LEGACY_API_UNSUPPORTED.value)
        self.assertIn("需要主程序", rejected_205.message)
        self.assertIn("2.0.5", rejected_205.message)
        self.assertNotIn("1.x 旧接口（API 2.0）", rejected_205.message)

        # 仅排除 2.0.5 单点（仍接受 2.0.0–2.0.4）的绕过写法必须被拒绝
        bypass_range = manifest.validate_manifest_payload(
            self._base(
                "lab_bypass",
                requires_app=">=2.0.0,!=2.0.5,<3.0.0",
                extensions={"defines": [{"id": "lab_bypass:models", "version": "1.0"}]},
            ),
            origin=PluginOrigin.LOCAL_UNSIGNED,
            app_version="2.0.6",
        )
        self.assertFalse(bypass_range.ok)
        self.assertEqual(bypass_range.code, ErrorCode.MANIFEST_INVALID.value)
        self.assertTrue(compat.requires_app_at_least(">=2.0.6,<3.0.0", "2.0.6"))
        self.assertTrue(compat.requires_app_at_least(">2.0.5,<3.0.0", "2.0.6"))
        self.assertFalse(compat.requires_app_at_least(">=2.0.0,!=2.0.5,<3.0.0", "2.0.6"))

    def test_all_15_bundled_and_4_official_manifests_parse_cleanly(self):
        repo_root = Path(__file__).resolve().parents[2]
        bundled = discovery.discover_bundled()
        self.assertEqual(len(bundled.plugins), 15)
        self.assertEqual(bundled.issues, ())
        official_dirs = sorted(
            p for p in (repo_root / "plugins").iterdir() if p.is_dir() and (p / "plugin.json").is_file()
        )
        self.assertEqual(len(official_dirs), 4)
        for plugin_dir in official_dirs:
            res = manifest.load_manifest_dir(plugin_dir, origin=PluginOrigin.OFFICIAL_SIGNED)
            self.assertTrue(res.ok, f"{plugin_dir.name}: {res.problems}")


if __name__ == "__main__":
    unittest.main()
