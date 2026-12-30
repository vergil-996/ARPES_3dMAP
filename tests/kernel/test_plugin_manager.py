# -*- coding: utf-8 -*-
"""内核插件管理端到端单测：全部使用 tempfile + build_package 合成 2.0 包。"""
from __future__ import annotations

import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bandscope.contracts.errors import ErrorCode, NotAuthorizedError
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.kernel import packaging
from bandscope.kernel import plugin_manager as manager_module
from bandscope.kernel import trust
from bandscope.kernel.caller import caller_scope
from bandscope.kernel.lifecycle import KernelRuntime
from tests.kernel._fixtures import make_bundled_environment, write_plugin


def _empty_env(base: Path) -> dict:
    return make_bundled_environment(base / "env", specs=[], core_services=[])


def _runtime(base: Path) -> KernelRuntime:
    env = _empty_env(base)
    runtime = KernelRuntime(
        data_root=base / "data",
        product_manifest_path=env["product_manifest_path"],
        builtin_root=env["builtin_root"],
    )
    receipt = runtime.boot()
    assert receipt.ok, receipt.message
    return runtime


def _package(
    base: Path,
    plugin_id: str = "ext.demo",
    *,
    name: str = "demo",
    version: str = "1.0.0",
    provides=(),
    consumes=(),
    contributes=None,
    extra_files=None,
    manifest_extra=None,
    entry_source=None,
) -> packaging.BuildResult:
    source = base / "src" / name
    project = write_plugin(
        source,
        plugin_id,
        directory=plugin_id.replace(".", "_"),
        version=version,
        provides=provides,
        consumes=consumes,
        contributes=contributes,
        extra_files=extra_files,
        manifest_extra=manifest_extra,
        entry_source=entry_source,
    )
    return packaging.build_package(project, base / "out" / name)


def _installed_version_dirs(manager: manager_module.PluginManager, plugin_id: str):
    plugin_dir = manager.store.installed_dir / plugin_id
    if not plugin_dir.is_dir():
        return []
    return sorted(child.name for child in plugin_dir.iterdir() if child.is_dir())


class PluginManagerTests(unittest.TestCase):
    def test_install_list_disable_enable_uninstall_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = _runtime(base)
            try:
                manager = manager_module.PluginManager(runtime)
                built = _package(
                    base,
                    "ext.demo",
                    provides=["probe.demo.service"],
                    contributes={"settings_pages": ["ext.demo:settings"]},
                    extra_files={"README.md": "# demo\n"},
                )
                receipt = manager.install_package(built.path, ui_confirmed=True)
                self.assertTrue(receipt["ok"], msg=receipt)
                self.assertEqual(receipt["code"], "ok")
                self.assertEqual(receipt["result"]["plugin_id"], "ext.demo")
                self.assertTrue(receipt["result"]["active"])
                self.assertIsNotNone(runtime.active_instance("ext.demo"))
                self.assertTrue(runtime.services.has("probe.demo.service"))
                state = manager.store.read_state()
                self.assertIn("ext.demo", state.entries)
                self.assertTrue(state.entries["ext.demo"].enabled)
                self.assertEqual(state.entries["ext.demo"].digest, built.content_digest)

                listed = manager.list_installed()
                self.assertEqual(len(listed), 1)
                info = listed[0]
                self.assertEqual(info["plugin_id"], "ext.demo")
                self.assertEqual(info["name"], "ext.demo")
                self.assertEqual(info["version"], "1.0.0")
                self.assertTrue(info["enabled"])
                self.assertTrue(info["active"])
                self.assertEqual(info["status_text"], "运行中")
                self.assertEqual(info["origin"], "local_unsigned")
                self.assertIn("本地未验证", info["source_label"])
                self.assertEqual(info["settings_page_id"], "ext.demo:settings")
                self.assertEqual(info["error"], "")
                self.assertTrue(Path(info["location"]).is_dir())

                # 停用：运行期实例立即释放且注册表零残留。
                disabled = manager.set_enabled("ext.demo", False, ui_confirmed=True)
                self.assertTrue(disabled["ok"], msg=disabled)
                self.assertIsNone(runtime.active_instance("ext.demo"))
                self.assertFalse(runtime.services.has("probe.demo.service"))
                self.assertFalse(
                    any(entry.owner_plugin_id == "ext.demo" for entry in runtime.services.entries())
                )
                self.assertFalse(
                    any(key.startswith("_bandscope_pkg_ext_demo") for key in sys.modules)
                )
                self.assertFalse(manager.store.read_state().entries["ext.demo"].enabled)
                info = manager.list_installed()[0]
                self.assertFalse(info["enabled"])
                self.assertFalse(info["active"])
                self.assertEqual(info["status_text"], "已停用")

                # 启用：重新激活并恢复服务注册。
                enabled = manager.set_enabled("ext.demo", True, ui_confirmed=True)
                self.assertTrue(enabled["ok"], msg=enabled)
                self.assertIsNotNone(runtime.active_instance("ext.demo"))
                self.assertTrue(runtime.services.has("probe.demo.service"))
                info = manager.list_installed()[0]
                self.assertTrue(info["enabled"])
                self.assertTrue(info["active"])
                self.assertEqual(info["status_text"], "运行中")

                # 预置运行数据，验证卸载后零残留。
                data_root = Path(runtime.data_root)
                (data_root / "plugin-data" / "ext.demo").mkdir(parents=True, exist_ok=True)
                (data_root / "plugin-data" / "ext.demo" / "state.txt").write_text("x", encoding="utf-8")
                (data_root / "settings").mkdir(parents=True, exist_ok=True)
                (data_root / "settings" / "ext.demo.json").write_text("{}", encoding="utf-8")

                removed = manager.uninstall("ext.demo", ui_confirmed=True)
                self.assertTrue(removed["ok"], msg=removed)
                self.assertIsNone(runtime.active_instance("ext.demo"))
                self.assertFalse(runtime.services.has("probe.demo.service"))
                self.assertEqual(dict(manager.store.read_state().entries), {})
                self.assertFalse((manager.store.root / "installed" / "ext.demo").exists())
                self.assertFalse((data_root / "plugin-data" / "ext.demo").exists())
                self.assertFalse((data_root / "settings" / "ext.demo.json").exists())
                self.assertEqual(manager.list_installed(), [])
            finally:
                runtime.shutdown()

    def test_signature_forgery_and_valid_signed_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = _runtime(base)
            try:
                manager = manager_module.PluginManager(runtime)
                built = _package(base, "ext.forged", name="forged")
                private = Ed25519PrivateKey.generate()
                envelope = trust.build_signature(
                    private,
                    built.path.read_bytes(),
                    purpose=trust.PURPOSE_PLUGIN,
                    key_id="forged-key",
                )
                trust.write_signature_sidecar(built.path, envelope)
                forged = manager.install_package(built.path, ui_confirmed=True)
                self.assertFalse(forged["ok"])
                self.assertEqual(forged["code"], "signature_invalid")
                self.assertEqual(dict(manager.store.read_state().entries), {})
                self.assertIsNone(runtime.active_instance("ext.forged"))

                # 篡改已签名的包：即便公钥受信，也必须因签名不匹配被拒。
                trusted = {"test-key": trust.encode_public_key(private.public_key())}
                valid = _package(base, "ext.signed", name="signed")
                trusted_manager = manager_module.PluginManager(runtime, trusted_keys=trusted)
                sidecar = trust.build_signature(
                    private,
                    valid.path.read_bytes(),
                    purpose=trust.PURPOSE_PLUGIN,
                    key_id="test-key",
                )
                trust.write_signature_sidecar(valid.path, sidecar)
                tampered = bytearray(valid.path.read_bytes())
                tampered.extend(b"tampered")
                valid.path.write_bytes(bytes(tampered))
                rejected = trusted_manager.install_package(valid.path, ui_confirmed=True)
                self.assertFalse(rejected["ok"])
                self.assertEqual(rejected["code"], "signature_invalid")

                # 有效签名的官方包：记录 official_signed 与 key_id。
                good = _package(base, "ext.official", name="official")
                good_sig = trust.build_signature(
                    private,
                    good.path.read_bytes(),
                    purpose=trust.PURPOSE_PLUGIN,
                    key_id="test-key",
                )
                trust.write_signature_sidecar(good.path, good_sig)
                accepted = trusted_manager.install_package(good.path, ui_confirmed=True)
                self.assertTrue(accepted["ok"], msg=accepted)
                entry = manager.store.read_state().entries["ext.official"]
                self.assertEqual(entry.origin, "official_signed")
                self.assertEqual(entry.key_id, "test-key")
                info = trusted_manager.list_installed()[0]
                self.assertIn("官方已验证", info["source_label"])
            finally:
                runtime.shutdown()

    def test_legacy_missing_dependency_and_duplicate_id_rejections(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = _runtime(base)
            try:
                manager = manager_module.PluginManager(runtime)

                # 旧 <2.0.0 包（根清单与单层子目录清单两种布局）都返回 legacy_api_unsupported。
                legacy_payload = (
                    '{"id":"legacy.plugin","name":"legacy","version":"1.0.0","api_version":3,'
                    '"requires_app":">=1.10.0,<1.11.0","entry_module":"plugin","entry_object":"Plugin"}'
                )
                root_legacy = base / "legacy_root.bsplugin"
                with zipfile.ZipFile(root_legacy, "w") as archive:
                    archive.writestr("plugin.json", legacy_payload)
                    archive.writestr("plugin.py", "# legacy\n")
                legacy = manager.install_package(root_legacy, ui_confirmed=True)
                self.assertFalse(legacy["ok"])
                self.assertEqual(legacy["code"], "legacy_api_unsupported")

                nested_legacy = base / "legacy_nested.bsplugin"
                with zipfile.ZipFile(nested_legacy, "w") as archive:
                    archive.writestr("legacy/plugin.json", legacy_payload)
                    archive.writestr("legacy/plugin.py", "# legacy\n")
                legacy_nested = manager.install_package(nested_legacy, ui_confirmed=True)
                self.assertFalse(legacy_nested["ok"])
                self.assertEqual(legacy_nested["code"], "legacy_api_unsupported")

                # 缺依赖：拒绝且零落盘。
                missing_pkg = _package(
                    base,
                    "ext.missing",
                    name="missing",
                    consumes=["probe.unknown.provider"],
                )
                missing = manager.install_package(missing_pkg.path, ui_confirmed=True)
                self.assertFalse(missing["ok"])
                self.assertEqual(missing["code"], "missing_dependency")
                self.assertIn("probe.unknown.provider", missing["details"]["missing"])
                self.assertEqual(dict(manager.store.read_state().entries), {})
                staging = manager.store.staging_dir
                self.assertFalse(staging.exists() and any(staging.iterdir()))
                self.assertFalse((manager.store.installed_dir / "ext.missing").exists())

                # 重复 ID：首次安装成功后再次安装同 ID 被拒，原安装不受影响。
                first = _package(base, "ext.dup", name="dup1", version="1.0.0", provides=["probe.dup"])
                ok_first = manager.install_package(first.path, ui_confirmed=True)
                self.assertTrue(ok_first["ok"], msg=ok_first)
                second = _package(base, "ext.dup", name="dup2", version="2.0.0", provides=["probe.dup"])
                duplicate = manager.install_package(second.path, ui_confirmed=True)
                self.assertFalse(duplicate["ok"])
                self.assertEqual(duplicate["code"], "file_exists")
                listed = manager.list_installed()
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0]["version"], "1.0.0")
                self.assertIsNotNone(runtime.active_instance("ext.dup"))

                # 不存在的包路径。
                absent = manager.install_package(base / "nope.bsplugin", ui_confirmed=True)
                self.assertFalse(absent["ok"])
                self.assertEqual(absent["code"], "input_unavailable")
            finally:
                runtime.shutdown()

    def test_policy_requires_ui_confirmation_at_ask_level(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = _runtime(base)
            try:
                manager = manager_module.PluginManager(runtime)
                built = _package(base, "ext.policy", name="policy")
                denied = manager.install_package(built.path)
                self.assertFalse(denied["ok"])
                self.assertEqual(denied["code"], "confirmation_required")
                self.assertEqual(dict(manager.store.read_state().entries), {})
                allowed = manager.install_package(built.path, ui_confirmed=True)
                self.assertTrue(allowed["ok"], msg=allowed)
                denied_toggle = manager.set_enabled("ext.policy", False)
                self.assertFalse(denied_toggle["ok"])
                self.assertEqual(denied_toggle["code"], "confirmation_required")
                self.assertIsNotNone(runtime.active_instance("ext.policy"))
                denied_remove = manager.uninstall("ext.policy")
                self.assertFalse(denied_remove["ok"])
                self.assertEqual(denied_remove["code"], "confirmation_required")
                self.assertIn("ext.policy", manager.store.read_state().entries)
                self.assertTrue(manager.set_enabled("ext.policy", False, ui_confirmed=True)["ok"])
                self.assertTrue(manager.uninstall("ext.policy", ui_confirmed=True)["ok"])
                missing = manager.set_enabled("ext.unknown", False, ui_confirmed=True)
                self.assertFalse(missing["ok"])
                self.assertEqual(missing["code"], "plugin_not_loaded")
            finally:
                runtime.shutdown()

    def test_catalog_entry_projects_and_locations(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = _runtime(base)
            try:
                manager = manager_module.PluginManager(runtime)
                # 目录条目无本地路径 -> 明确要求外壳先经 core.updates 下载。
                no_path = manager.install_catalog_entry(
                    SimpleNamespace(plugin_id="ext.catalog", version="1.0.0"),
                    ui_confirmed=True,
                )
                self.assertFalse(no_path["ok"])
                self.assertEqual(no_path["code"], "input_unavailable")
                self.assertTrue(no_path["details"]["download_required"])
                self.assertIn("core.updates", no_path["message"])

                built = _package(base, "ext.catalog", name="catalog", version="1.0.0")
                bad_version = manager.install_catalog_entry(
                    {"plugin_id": "ext.catalog", "version": "9.9.9", "path": str(built.path)},
                    ui_confirmed=True,
                )
                self.assertFalse(bad_version["ok"])
                self.assertEqual(bad_version["code"], "manifest_invalid")
                good_entry = manager.install_catalog_entry(
                    {"plugin_id": "ext.catalog", "version": "1.0.0", "package_path": str(built.path)},
                    ui_confirmed=True,
                )
                self.assertTrue(good_entry["ok"], msg=good_entry)
                self.assertIsNotNone(runtime.active_instance("ext.catalog"))

                location = manager.open_install_location("ext.catalog")
                self.assertTrue(location["ok"], msg=location)
                self.assertTrue(Path(location["result"]).is_dir())
                self.assertEqual(
                    Path(location["result"]),
                    manager.store.entry_path(manager.store.read_state().entries["ext.catalog"]),
                )
                missing_location = manager.open_install_location("ext.none")
                self.assertFalse(missing_location["ok"])
                self.assertEqual(missing_location["code"], "plugin_not_loaded")

                # 制作工程目录走 kernel/projects.py。
                self.assertEqual(manager.projects_directory(), str(Path(runtime.data_root) / "projects"))
                source = write_plugin(
                    base / "authoring",
                    "ext.authoring",
                    directory="ext_authoring",
                    provides=["probe.authoring"],
                )
                imported = manager.import_project_folder(str(source))
                self.assertTrue(imported["ok"], msg=imported)
                self.assertEqual(imported["result"]["plugin_id"], "ext.authoring")
                self.assertTrue(Path(imported["result"]["path"]).is_dir())
                self.assertTrue(imported["result"]["digest"])
                projects = manager.list_projects()
                self.assertEqual([item["plugin_id"] for item in projects], ["ext.authoring"])
                self.assertEqual(projects[0]["status"], "完整")
                self.assertTrue(Path(projects[0]["path"]).is_dir())
                opened = manager.open_projects_directory()
                self.assertTrue(opened["ok"], msg=opened)
                self.assertEqual(opened["result"], manager.projects_directory())
                bad_import = manager.import_project_folder(str(base / "does-not-exist"))
                self.assertFalse(bad_import["ok"])
                self.assertEqual(bad_import["code"], "not_found")
            finally:
                runtime.shutdown()


    def test_replace_true_upgrade_success_and_restore_previous(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = _runtime(base)
            try:
                manager = manager_module.PluginManager(runtime)
                v1 = _package(base, "ext.upgrade", name="up1", version="1.0.0", provides=["probe.upgrade"])
                first = manager.install_package(v1.path, ui_confirmed=True)
                self.assertTrue(first["ok"], msg=first)
                self.assertEqual(runtime.active_instance("ext.upgrade").version, "1.0.0")
                self.assertEqual(_installed_version_dirs(manager, "ext.upgrade"), ["1.0.0"])
                self.assertEqual(manager.list_installed()[0]["previous_version"], "")

                v2 = _package(base, "ext.upgrade", name="up2", version="2.0.0", provides=["probe.upgrade"])
                duplicate = manager.install_package(v2.path, ui_confirmed=True, replace=False)
                self.assertFalse(duplicate["ok"])
                self.assertEqual(duplicate["code"], "file_exists")
                self.assertEqual(runtime.active_instance("ext.upgrade").version, "1.0.0")
                self.assertEqual(manager.store.read_state().entries["ext.upgrade"].version, "1.0.0")

                upgraded = manager.install_package(v2.path, ui_confirmed=True, replace=True)
                self.assertTrue(upgraded["ok"], msg=upgraded)
                self.assertEqual(upgraded["code"], "ok")
                self.assertEqual(upgraded["result"]["version"], "2.0.0")
                self.assertEqual(upgraded["result"]["previous_version"], "1.0.0")
                self.assertTrue(upgraded["result"]["active"])
                self.assertFalse(upgraded["details"]["rolled_back"])
                self.assertEqual(upgraded["details"]["upgraded_from"], "1.0.0")
                entry = manager.store.read_state().entries["ext.upgrade"]
                self.assertEqual(entry.version, "2.0.0")
                self.assertEqual(entry.previous_version, "1.0.0")
                self.assertEqual(entry.previous_good["digest"], v1.content_digest)
                self.assertTrue(entry.enabled)
                active = runtime.active_instance("ext.upgrade")
                self.assertIsNotNone(active)
                self.assertEqual(active.version, "2.0.0")
                self.assertTrue(runtime.services.has("probe.upgrade"))
                self.assertEqual(_installed_version_dirs(manager, "ext.upgrade"), ["1.0.0", "2.0.0"])
                info = manager.list_installed()[0]
                self.assertEqual(info["version"], "2.0.0")
                self.assertEqual(info["previous_version"], "1.0.0")
                self.assertTrue(info["active"])
                self.assertEqual(info["status_text"], "运行中")

                # 回滚属于 INSTALL 强制界面确认类别。
                denied = manager.restore_previous("ext.upgrade")
                self.assertFalse(denied["ok"])
                self.assertEqual(denied["code"], "confirmation_required")
                self.assertEqual(runtime.active_instance("ext.upgrade").version, "2.0.0")
                self.assertEqual(manager.store.read_state().entries["ext.upgrade"].version, "2.0.0")

                restored = manager.restore_previous("ext.upgrade", ui_confirmed=True)
                self.assertTrue(restored["ok"], msg=restored)
                self.assertTrue(restored["details"]["rolled_back"])
                self.assertEqual(restored["details"]["restored_version"], "1.0.0")
                self.assertEqual(restored["details"]["removed_version"], "2.0.0")
                self.assertEqual(restored["result"]["version"], "1.0.0")
                self.assertEqual(restored["result"]["previous_version"], "")
                active = runtime.active_instance("ext.upgrade")
                self.assertIsNotNone(active)
                self.assertEqual(active.version, "1.0.0")
                self.assertTrue(runtime.services.has("probe.upgrade"))
                entry = manager.store.read_state().entries["ext.upgrade"]
                self.assertEqual(entry.version, "1.0.0")
                self.assertIsNone(entry.previous_good)
                self.assertEqual(entry.previous_version, "")
                self.assertTrue(entry.enabled)
                self.assertEqual(_installed_version_dirs(manager, "ext.upgrade"), ["1.0.0"])
                info = manager.list_installed()[0]
                self.assertEqual(info["version"], "1.0.0")
                self.assertEqual(info["previous_version"], "")
                self.assertTrue(info["active"])

                again = manager.restore_previous("ext.upgrade", ui_confirmed=True)
                self.assertFalse(again["ok"])
                self.assertEqual(again["code"], "input_unavailable")
                self.assertIn("没有可回滚的上一可用版本", again["message"])
                self.assertEqual(runtime.active_instance("ext.upgrade").version, "1.0.0")
            finally:
                runtime.shutdown()

    def test_upgrade_activation_failure_rolls_back_automatically(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = _runtime(base)
            try:
                manager = manager_module.PluginManager(runtime)
                v1 = _package(base, "ext.upgradefail", name="uf1", version="1.0.0", provides=["probe.uf"])
                first = manager.install_package(v1.path, ui_confirmed=True)
                self.assertTrue(first["ok"], msg=first)
                self.assertEqual(runtime.active_instance("ext.upgradefail").version, "1.0.0")

                broken_entry = (
                    "# -*- coding: utf-8 -*-\n"
                    "from bandscope.contracts.plugin import BandScopePlugin\n\n\n"
                    "class Plugin(BandScopePlugin):\n"
                    "    def activate(self, ctx):\n"
                    "        raise RuntimeError('v2 activation boom')\n"
                )
                v2 = _package(
                    base,
                    "ext.upgradefail",
                    name="uf2",
                    version="2.0.0",
                    provides=["probe.uf"],
                    entry_source=broken_entry,
                )
                failed = manager.install_package(v2.path, ui_confirmed=True, replace=True)
                self.assertFalse(failed["ok"])
                self.assertEqual(failed["code"], "reload_rolled_back")
                self.assertTrue(failed["details"]["rolled_back"])
                self.assertEqual(failed["details"]["restored_version"], "1.0.0")
                self.assertEqual(failed["details"]["upgrade_failed_version"], "2.0.0")
                self.assertIn("已自动回滚到上一可用版本 1.0.0", failed["message"])
                self.assertEqual(failed["result"]["version"], "1.0.0")
                self.assertTrue(failed["result"]["active"])

                entry = manager.store.read_state().entries["ext.upgradefail"]
                self.assertEqual(entry.version, "1.0.0")
                self.assertIsNone(entry.previous_good)
                self.assertTrue(entry.enabled)
                active = runtime.active_instance("ext.upgradefail")
                self.assertIsNotNone(active)
                self.assertEqual(active.version, "1.0.0")
                self.assertTrue(runtime.services.has("probe.uf"))
                self.assertEqual(_installed_version_dirs(manager, "ext.upgradefail"), ["1.0.0"])
                info = manager.list_installed()[0]
                self.assertEqual(info["version"], "1.0.0")
                self.assertEqual(info["previous_version"], "")
                self.assertTrue(info["active"])
                self.assertEqual(info["status_text"], "运行中")
            finally:
                runtime.shutdown()

    def test_upgrade_verify_failure_keeps_previous_good(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = _runtime(base)
            try:
                manager = manager_module.PluginManager(runtime)
                v1 = _package(base, "ext.upgradev", name="uv1", version="1.0.0", provides=["probe.uv"])
                self.assertTrue(manager.install_package(v1.path, ui_confirmed=True)["ok"])
                v2 = _package(base, "ext.upgradev", name="uv2", version="2.0.0", provides=["probe.uv"])
                private = Ed25519PrivateKey.generate()
                trust.write_signature_sidecar(
                    v2.path,
                    trust.build_signature(
                        private,
                        v2.path.read_bytes(),
                        purpose=trust.PURPOSE_PLUGIN,
                        key_id="forged-key",
                    ),
                )
                failed = manager.install_package(v2.path, ui_confirmed=True, replace=True)
                self.assertFalse(failed["ok"])
                self.assertEqual(failed["code"], "signature_invalid")
                self.assertTrue(failed["details"]["rolled_back"])
                self.assertTrue(failed["details"]["unchanged"])
                self.assertEqual(failed["details"]["restored_version"], "1.0.0")
                self.assertIn("回滚", failed["message"])
                self.assertEqual(failed["result"]["version"], "1.0.0")
                self.assertTrue(failed["result"]["active"])
                entry = manager.store.read_state().entries["ext.upgradev"]
                self.assertEqual(entry.version, "1.0.0")
                self.assertIsNone(entry.previous_good)
                self.assertEqual(runtime.active_instance("ext.upgradev").version, "1.0.0")
                self.assertTrue(runtime.services.has("probe.uv"))
                self.assertEqual(_installed_version_dirs(manager, "ext.upgradev"), ["1.0.0"])
                self.assertEqual(manager.list_installed()[0]["previous_version"], "")
            finally:
                runtime.shutdown()

    def test_uninstall_removes_upgrade_backup_with_zero_residue(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = _runtime(base)
            try:
                manager = manager_module.PluginManager(runtime)
                v1 = _package(base, "ext.backup", name="b1", version="1.0.0", provides=["probe.backup"])
                self.assertTrue(manager.install_package(v1.path, ui_confirmed=True)["ok"])
                v2 = _package(base, "ext.backup", name="b2", version="2.0.0", provides=["probe.backup"])
                upgraded = manager.install_package(v2.path, ui_confirmed=True, replace=True)
                self.assertTrue(upgraded["ok"], msg=upgraded)
                self.assertEqual(_installed_version_dirs(manager, "ext.backup"), ["1.0.0", "2.0.0"])
                self.assertTrue(manager.store.read_state().entries["ext.backup"].previous_good)

                data_root = Path(runtime.data_root)
                (data_root / "plugin-data" / "ext.backup").mkdir(parents=True, exist_ok=True)
                (data_root / "plugin-data" / "ext.backup" / "state.txt").write_text("x", encoding="utf-8")
                (data_root / "settings").mkdir(parents=True, exist_ok=True)
                (data_root / "settings" / "ext.backup.json").write_text("{}", encoding="utf-8")

                removed = manager.uninstall("ext.backup", ui_confirmed=True)
                self.assertTrue(removed["ok"], msg=removed)
                self.assertIsNone(runtime.active_instance("ext.backup"))
                self.assertFalse(runtime.services.has("probe.backup"))
                self.assertEqual(dict(manager.store.read_state().entries), {})
                self.assertFalse((manager.store.installed_dir / "ext.backup").exists())
                self.assertFalse((data_root / "plugin-data" / "ext.backup").exists())
                self.assertFalse((data_root / "settings" / "ext.backup.json").exists())
                self.assertNotIn("ext.backup", manager.store.registry_path.read_text(encoding="utf-8"))
                self.assertEqual(manager.list_installed(), [])
            finally:
                runtime.shutdown()

    def test_replace_false_still_refuses_duplicate_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = _runtime(base)
            try:
                manager = manager_module.PluginManager(runtime)
                v1 = _package(base, "ext.nodup", name="nd1", version="1.0.0", provides=["probe.nd"])
                self.assertTrue(manager.install_package(v1.path, ui_confirmed=True)["ok"])
                v2 = _package(base, "ext.nodup", name="nd2", version="2.0.0", provides=["probe.nd"])
                refused = manager.install_package(v2.path, ui_confirmed=True, replace=False)
                self.assertFalse(refused["ok"])
                self.assertEqual(refused["code"], "file_exists")
                self.assertIn("已安装", refused["message"])
                self.assertEqual(manager.store.read_state().entries["ext.nodup"].version, "1.0.0")
                self.assertEqual(_installed_version_dirs(manager, "ext.nodup"), ["1.0.0"])
                self.assertEqual(runtime.active_instance("ext.nodup").version, "1.0.0")
            finally:
                runtime.shutdown()

    def test_catalog_entry_replace_upgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = _runtime(base)
            try:
                manager = manager_module.PluginManager(runtime)
                v1 = _package(base, "ext.catup", name="cu1", version="1.0.0", provides=["probe.cu"])
                first = manager.install_catalog_entry(
                    {"plugin_id": "ext.catup", "version": "1.0.0", "package_path": str(v1.path)},
                    ui_confirmed=True,
                )
                self.assertTrue(first["ok"], msg=first)
                v2 = _package(base, "ext.catup", name="cu2", version="2.0.0", provides=["probe.cu"])
                upgraded = manager.install_catalog_entry(
                    {"plugin_id": "ext.catup", "version": "2.0.0", "package_path": str(v2.path)},
                    ui_confirmed=True,
                    replace=True,
                )
                self.assertTrue(upgraded["ok"], msg=upgraded)
                self.assertEqual(upgraded["result"]["version"], "2.0.0")
                self.assertEqual(upgraded["result"]["previous_version"], "1.0.0")
                self.assertEqual(runtime.active_instance("ext.catup").version, "2.0.0")
            finally:
                runtime.shutdown()


class _AdminCallerPlugin(BandScopePlugin):
    def __init__(self) -> None:
        self.proxy = None

    def activate(self, ctx) -> None:
        self.proxy = ctx.get_service("kernel.plugin_admin")


class PluginAdminWiringTests(unittest.TestCase):
    def test_manager_handoff_requires_original_digest_and_preserves_agent_edits(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runtime = _runtime(base)
        self.addCleanup(runtime.shutdown)
        shell = _AdminCallerPlugin()
        runtime.activate_plugin_object(shell, plugin_id="builtin.shell")
        other = _AdminCallerPlugin()
        runtime.activate_plugin_object(other, plugin_id="third.party")
        source = runtime.plugin_manager().projects_store.create("my.project")
        pid, digest = source.plugin_id, source.digest
        self.assertFalse(other.proxy.handoff_project(pid, digest)["ok"])
        self.assertFalse(shell.proxy.handoff_project(pid, digest)["ok"])

        class Agent(BandScopePlugin):
            def activate(self, ctx):
                ctx.register_service("core.agent", self, version="2.0")

        agent = runtime.activate_plugin_object(Agent(), plugin_id="builtin.agent")
        target = agent.data_dir / "projects" / pid
        self.assertFalse(shell.proxy.handoff_project(pid, "stale")["ok"])
        self.assertFalse(target.exists())
        for _ in range(2):
            result = shell.proxy.handoff_project(pid, digest)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["result"]["digest"], digest)
        self.assertEqual((target / "entry.py").read_bytes(), (source.path / "entry.py").read_bytes())
        (target / "entry.py").write_text("# keep this change", encoding="utf-8")
        self.assertFalse(shell.proxy.handoff_project(pid, digest)["ok"])
        self.assertEqual((target / "entry.py").read_text(encoding="utf-8"), "# keep this change")
        self.assertEqual(runtime.plugin_manager().projects_store.digest(pid), digest)

    def test_upgrade_and_restore_previous_through_shell_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = _runtime(base)
            try:
                shell = _AdminCallerPlugin()
                runtime.activate_plugin_object(shell, plugin_id="builtin.shell")
                intruder = _AdminCallerPlugin()
                runtime.activate_plugin_object(intruder, plugin_id="ext.intruder")
                v1 = _package(base, "ext.viashell", name="vs1", version="1.0.0", provides=["probe.vs"])
                first = shell.proxy.install_package(str(v1.path))
                self.assertTrue(first["ok"], msg=first)
                denied = intruder.proxy.restore_previous("ext.viashell")
                self.assertFalse(denied["ok"])
                self.assertEqual(denied["code"], "not_authorized")
                denied_upgrade = intruder.proxy.install_package(str(v1.path), replace=True)
                self.assertFalse(denied_upgrade["ok"])
                self.assertEqual(denied_upgrade["code"], "not_authorized")

                v2 = _package(base, "ext.viashell", name="vs2", version="2.0.0", provides=["probe.vs"])
                upgraded = shell.proxy.install_package(str(v2.path), replace=True)
                self.assertTrue(upgraded["ok"], msg=upgraded)
                self.assertEqual(upgraded["result"]["version"], "2.0.0")
                self.assertEqual(upgraded["result"]["previous_version"], "1.0.0")
                self.assertEqual(runtime.active_instance("ext.viashell").version, "2.0.0")
                listed = shell.proxy.list_installed()
                self.assertEqual(listed[0]["previous_version"], "1.0.0")

                restored = shell.proxy.restore_previous("ext.viashell")
                self.assertTrue(restored["ok"], msg=restored)
                self.assertEqual(restored["result"]["version"], "1.0.0")
                self.assertEqual(restored["result"]["previous_version"], "")
                self.assertEqual(runtime.active_instance("ext.viashell").version, "1.0.0")
                self.assertTrue(runtime.services.has("probe.vs"))
            finally:
                runtime.shutdown()

    def test_empty_user_dir_first_boot_is_lazy_and_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = _runtime(base)
            try:
                receipt = runtime.boot_receipt
                self.assertIsNotNone(receipt)
                self.assertTrue(receipt.ok)
                self.assertEqual(receipt.activated, ())
                self.assertEqual(dict(runtime.plugin_store.read_state().entries), {})
                self.assertFalse((Path(runtime.data_root) / "plugins").exists(), "纯首启不应创建插件安装根")
            finally:
                runtime.shutdown()

    def test_plugin_admin_service_registered_and_authorized_by_caller_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = _runtime(base)
            try:
                self.assertTrue(runtime.services.has("kernel.plugin_admin"))
                service = runtime.services.lookup("kernel.plugin_admin")
                # 内核内部路径（无调用方上下文）可用。
                self.assertEqual(service.list_installed(), [])
                with caller_scope("ext.intruder"):
                    with self.assertRaises(NotAuthorizedError):
                        service.list_installed()

                shell = _AdminCallerPlugin()
                runtime.activate_plugin_object(shell, plugin_id="builtin.shell")
                intruder = _AdminCallerPlugin()
                runtime.activate_plugin_object(intruder, plugin_id="ext.intruder")
                self.assertEqual(shell.proxy.list_installed(), [])
                denied = intruder.proxy.list_installed()
                self.assertFalse(denied["ok"])
                self.assertEqual(denied["code"], "not_authorized")
                denied_install = intruder.proxy.install_package(str(base / "nope.bsplugin"))
                self.assertFalse(denied_install["ok"])
                self.assertEqual(denied_install["code"], "not_authorized")

                # 外壳经服务代理安装 / 启停 / 卸载在运行期真正生效。
                built = _package(base, "ext.via_shell", name="viashell", provides=["probe.viashell"])
                installed = shell.proxy.install_package(str(built.path))
                self.assertTrue(installed["ok"], msg=installed)
                self.assertIsNotNone(runtime.active_instance("ext.via_shell"))
                self.assertTrue(runtime.services.has("probe.viashell"))
                listed = shell.proxy.list_installed()
                self.assertEqual([item["plugin_id"] for item in listed], ["ext.via_shell"])
                self.assertEqual(listed[0]["status_text"], "运行中")
                disabled = shell.proxy.set_enabled("ext.via_shell", False)
                self.assertTrue(disabled["ok"], msg=disabled)
                self.assertIsNone(runtime.active_instance("ext.via_shell"))
                enabled = shell.proxy.set_enabled("ext.via_shell", True)
                self.assertTrue(enabled["ok"], msg=enabled)
                self.assertIsNotNone(runtime.active_instance("ext.via_shell"))
                removed = shell.proxy.uninstall("ext.via_shell")
                self.assertTrue(removed["ok"], msg=removed)
                self.assertIsNone(runtime.active_instance("ext.via_shell"))
                self.assertEqual(shell.proxy.list_installed(), [])
            finally:
                runtime.shutdown()

    def test_boot_discovers_and_activates_only_enabled_store_plugins(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = _empty_env(base)
            runtime1 = KernelRuntime(
                data_root=base / "data",
                product_manifest_path=env["product_manifest_path"],
                builtin_root=env["builtin_root"],
            )
            try:
                self.assertTrue(runtime1.boot().ok)
                manager = runtime1.plugin_manager()
                on_pkg = _package(base, "ext.on", name="on", provides=["probe.on"])
                off_pkg = _package(base, "ext.off", name="off", provides=["probe.off"])
                self.assertTrue(manager.install_package(on_pkg.path, ui_confirmed=True)["ok"])
                self.assertTrue(manager.install_package(off_pkg.path, ui_confirmed=True)["ok"])
                self.assertTrue(manager.set_enabled("ext.off", False, ui_confirmed=True)["ok"])
            finally:
                runtime1.shutdown()

            runtime2 = KernelRuntime(
                data_root=base / "data",
                product_manifest_path=env["product_manifest_path"],
                builtin_root=env["builtin_root"],
            )
            try:
                receipt = runtime2.boot()
                self.assertTrue(receipt.ok, msg=receipt.message)
                self.assertIn("ext.on", receipt.activated)
                self.assertNotIn("ext.off", receipt.activated)
                self.assertIsNotNone(runtime2.active_instance("ext.on"))
                self.assertIsNone(runtime2.active_instance("ext.off"))
                self.assertTrue(runtime2.services.has("probe.on"))
                self.assertFalse(runtime2.services.has("probe.off"))
                listed = {item["plugin_id"]: item for item in runtime2.plugin_manager().list_installed()}
                self.assertEqual(set(listed), {"ext.on", "ext.off"})
                self.assertEqual(listed["ext.on"]["status_text"], "运行中")
                self.assertTrue(listed["ext.on"]["active"])
                self.assertFalse(listed["ext.off"]["enabled"])
                self.assertFalse(listed["ext.off"]["active"])
                self.assertEqual(listed["ext.off"]["status_text"], "已停用")
            finally:
                runtime2.shutdown()


if __name__ == "__main__":
    unittest.main()
