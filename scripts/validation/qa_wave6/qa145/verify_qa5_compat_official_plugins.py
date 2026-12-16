# -*- coding: utf-8 -*-
"""QA-5 独立验收（兼容性 + 4 个官方插件全链路）。

只使用临时目录与合成数据/临时 Ed25519 密钥；不读取 .local/data、真实注册表或已安装插件。
运行：  .venv/Scripts/python.exe scripts/validation/qa_wave6/qa145/verify_qa5_compat_official_plugins.py
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import traceback
import zipfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.services import (
    EXT_AGENT_TOOLS,
    EXT_PAGE_TYPES,
    EXT_SETTINGS_PAGES,
    EXT_UI_SLOTS,
    EXT_VOLUME_DISPLAY_HOOKS,
)
from bandscope.kernel import discovery, manifest, packaging, trust
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.plugin_manager import PluginManager
from bandscope.kernel.selftest_runner import content_bound_passed, run_selftest

OUTPUT_ROOT = REPO_ROOT / ".local" / "outputs" / "wave6-a"
OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
TMP_PARENT = OUTPUT_ROOT / "tmp"
TMP_PARENT.mkdir(parents=True, exist_ok=True)

PLUGIN_IDS = ("flat_band_opacity", "integral_demo", "edc_waterfall", "voxel_swarm_intro")
KEY_ID = "qa5-ephemeral"


def legacy_manifest(api_version: int = 3) -> dict:
    return {
        "id": "legacy.qa5",
        "name": "QA5 legacy plugin",
        "version": "1.2.3",
        "api_version": api_version,
        "requires_app": ">=1.10.0,<2.0.0",
        "entry_point": "plugin:Plugin",
        "entry_module": "plugin",
        "entry_object": "Plugin",
        "capabilities": ["opacity_multiplier"],
        "description": "legacy QA5 fixture",
        "author": "R11A",
    }


def write_legacy_dir(root: Path, name: str = "legacy_qa5") -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.json").write_text(
        json.dumps(legacy_manifest(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (directory / "plugin.py").write_text(
        "from bandscope.extensions.api import Plugin\nclass Plugin(Plugin):\n    pass\n",
        encoding="utf-8",
    )
    return directory


def write_legacy_zip(path: Path, *, nested: bool = False) -> Path:
    payload = json.dumps(legacy_manifest(), ensure_ascii=False)
    prefix = "legacy_root/" if nested else ""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(prefix + "plugin.json", payload)
        archive.writestr(prefix + "plugin.py", "class Plugin:\n    pass\n")
    return path


def prepare_data_root(root: Path, name: str) -> Path:
    data_root = root / name / "data"
    settings = data_root / "settings"
    settings.mkdir(parents=True, exist_ok=True)
    derived = root / name / "derived"
    (settings / "builtin.data.json").write_text(
        json.dumps({"derived_root": str(derived)}, ensure_ascii=False), encoding="utf-8"
    )
    return data_root


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_legacy_rejections(tmp_root: Path, report: dict) -> None:
    from tests.kernel._fixtures import make_bundled_environment

    env_root = tmp_root / "legacy_env"
    env = make_bundled_environment(env_root, specs=[], core_services=[])
    data_root = env_root / "data"
    runtime = KernelRuntime(
        data_root=data_root,
        builtin_root=env["builtin_root"],
        product_manifest_path=env["product_manifest_path"],
    )
    manager = PluginManager(runtime)
    results = {}
    try:
        legacy_dir = write_legacy_dir(tmp_root / "legacy_projects")
        loaded = manifest.load_manifest_dir(legacy_dir)
        assert not loaded.ok, loaded
        assert loaded.code == ErrorCode.LEGACY_API_UNSUPPORTED.value, loaded
        assert "1.x" in loaded.message and "2.0" in loaded.message, loaded.message
        results["manifest_dir"] = {"ok": loaded.ok, "code": loaded.code, "message": loaded.message}

        try:
            packaging.build_package(legacy_dir, tmp_root / "legacy_build_out")
            raise AssertionError("legacy build_package unexpectedly succeeded")
        except packaging.PackagingError as exc:
            assert exc.code == ErrorCode.LEGACY_API_UNSUPPORTED, exc
            assert "2.0" in exc.message, exc.message
            results["build_package"] = {"code": exc.code.value, "message": exc.message}

        root_zip = write_legacy_zip(tmp_root / "legacy_root.bsplugin", nested=False)
        nested_zip = write_legacy_zip(tmp_root / "legacy_nested.bsplugin", nested=True)
        archive_results = {}
        for label, archive_path in (("root", root_zip), ("nested", nested_zip)):
            for call_name, call in (
                ("inspect_package", lambda p=archive_path: packaging.inspect_package(p, app_version="2.0.0")),
                ("verify_archive", lambda p=archive_path: packaging.verify_archive(p, app_version="2.0.0")),
                ("extract_archive", lambda p=archive_path: packaging.extract_archive(p, tmp_root / ("legacy_extract_" + label), app_version="2.0.0")),
            ):
                try:
                    call()
                    raise AssertionError("legacy %s %s unexpectedly succeeded" % (label, call_name))
                except packaging.PackagingError as exc:
                    if label == "root":
                        assert exc.code == ErrorCode.LEGACY_API_UNSUPPORTED, (label, call_name, exc.code, exc.message)
                    else:
                        assert exc.code in (ErrorCode.LEGACY_API_UNSUPPORTED, ErrorCode.MANIFEST_INVALID), (label, call_name, exc.code, exc.message)
                    archive_results[label + ":" + call_name] = {"code": exc.code.value, "message": exc.message}
            receipt = manager.install_package(archive_path, ui_confirmed=True)
            assert receipt["ok"] is False, receipt
            assert receipt["code"] == ErrorCode.LEGACY_API_UNSUPPORTED.value, receipt
            archive_results[label + ":manager_unsigned"] = {"code": receipt["code"], "message": receipt["message"]}
        results["archive_calls"] = archive_results

        # 签名有效但为旧包的归档：仍稳定返回 legacy_api_unsupported
        private = Ed25519PrivateKey.generate()
        trusted = {KEY_ID: trust.encode_public_key(private.public_key())}
        signed_manager = PluginManager(runtime, trusted_keys=trusted)
        signed_legacy = write_legacy_zip(tmp_root / "legacy_signed.bsplugin", nested=False)
        envelope = trust.build_signature(private, signed_legacy.read_bytes(), purpose=trust.PURPOSE_PLUGIN, key_id=KEY_ID)
        trust.write_signature_sidecar(signed_legacy, envelope)
        assert trust.verify_file(signed_legacy, purpose=trust.PURPOSE_PLUGIN, trusted_keys=trusted) == KEY_ID
        signed_receipt = signed_manager.install_package(signed_legacy, ui_confirmed=True)
        assert signed_receipt["ok"] is False, signed_receipt
        assert signed_receipt["code"] == ErrorCode.LEGACY_API_UNSUPPORTED.value, signed_receipt
        results["signed_archive_manager"] = {"code": signed_receipt["code"], "message": signed_receipt["message"]}
        signed_nested = write_legacy_zip(tmp_root / "legacy_signed_nested.bsplugin", nested=True)
        envelope_nested = trust.build_signature(private, signed_nested.read_bytes(), purpose=trust.PURPOSE_PLUGIN, key_id=KEY_ID)
        trust.write_signature_sidecar(signed_nested, envelope_nested)
        signed_nested_receipt = signed_manager.install_package(signed_nested, ui_confirmed=True)
        assert signed_nested_receipt["ok"] is False, signed_nested_receipt
        assert signed_nested_receipt["code"] == ErrorCode.LEGACY_API_UNSUPPORTED.value, signed_nested_receipt
        results["signed_nested_archive_manager"] = {"code": signed_nested_receipt["code"], "message": signed_nested_receipt["message"]}

        # 目录发现同样明确拒绝
        legacy_roots = tmp_root / "legacy_roots"
        write_legacy_dir(legacy_roots, "legacy_qa5")
        discovered = discovery.discover_external_root(legacy_roots, app_version="2.0.0")
        assert discovered.plugins == (), discovered.plugins
        assert len(discovered.issues) == 1, discovered.issues
        issue = discovered.issues[0]
        assert issue.code == ErrorCode.LEGACY_API_UNSUPPORTED.value, issue
        assert "1.x" in issue.message and "2.0" in issue.message, issue.message
        results["discovery"] = {"plugins": 0, "code": issue.code, "message": issue.message}
        assert dict(manager.store.read_state().entries) == {}
        assert dict(signed_manager.store.read_state().entries) == {}
    finally:
        runtime.shutdown()
    report["legacy_rejection"] = results


def test_official_plugins(tmp_root: Path, report: dict) -> dict:
    from scripts.release import build_plugin as build_plugin_module

    private = Ed25519PrivateKey.generate()
    trusted = {KEY_ID: trust.encode_public_key(private.public_key())}
    data_root = prepare_data_root(tmp_root, "official_plugins")
    runtime = KernelRuntime(data_root=data_root)
    receipt = runtime.boot()
    plugin_report = {"boot": {"ok": receipt.ok, "healthy": receipt.healthy, "safe_mode": receipt.safe_mode}}
    assert receipt.ok, receipt.to_dict()
    assert not receipt.safe_mode, receipt.to_dict()
    assert receipt.healthy, receipt.to_dict()
    manager = PluginManager(runtime, trusted_keys=trusted)
    installed_infos = {}
    try:
        for plugin_id in PLUGIN_IDS:
            project_dir = REPO_ROOT / "plugins" / plugin_id
            out_a = tmp_root / "dist_a"
            out_b = tmp_root / "dist_b"
            built_path = build_plugin_module.build(plugin_id, out_a)
            second = packaging.build_package(project_dir, out_b, app_version="2.0.0", write_checksum=True)
            assert built_path.read_bytes() == second.path.read_bytes(), plugin_id + " not deterministic"
            assert sha256_file(built_path) == sha256_file(second.path)
            assert sha256_file(built_path) == second.package_sha256
            checksum_path = built_path.with_suffix(built_path.suffix + ".sha256")
            assert checksum_path.is_file(), "missing .sha256 sidecar"
            checksum_text = checksum_path.read_text(encoding="utf-8").strip()
            assert checksum_text.split()[0] == sha256_file(built_path), checksum_text
            assert built_path.name in checksum_text, checksum_text
            verified = packaging.verify_archive(built_path, app_version="2.0.0")
            assert verified.manifest.id == plugin_id
            assert verified.manifest.version == "2.0.0"
            assert verified.manifest.selftest.numeric == "tests/selftest.json"
            assert verified.manifest.selftest.interaction == "tests/ui_selftest.py"
            assert verified.package_sha256 == sha256_file(built_path)
            files = set(verified.files if hasattr(verified, "files") else [])
            assert {"plugin.json", "entry.py", "numeric_selftest.py", "tests/selftest.json", "tests/ui_selftest.py"} <= files, sorted(files)

            envelope = trust.build_signature(private, built_path.read_bytes(), purpose=trust.PURPOSE_PLUGIN, key_id=KEY_ID)
            trust.write_signature_sidecar(built_path, envelope)
            assert trust.verify_file(built_path, purpose=trust.PURPOSE_PLUGIN, trusted_keys=trusted) == KEY_ID
            source = trust.inspect_package_source(built_path, purpose=trust.PURPOSE_PLUGIN, trusted_keys=trusted)
            assert source.verified is True and source.rejected is False and source.key_id == KEY_ID, source
            # 篡改包必须被验签拒绝（每个插件都验证一次）
            tampered = tmp_root / ("tampered_" + plugin_id + ".bsplugin")
            tampered.write_bytes(built_path.read_bytes() + b"x")
            trust.write_signature_sidecar(tampered, envelope)
            try:
                trust.verify_file(tampered, purpose=trust.PURPOSE_PLUGIN, trusted_keys=trusted)
                raise AssertionError("tampered package verified: " + plugin_id)
            except trust.TrustError:
                pass
            tampered_source = trust.inspect_package_source(tampered, purpose=trust.PURPOSE_PLUGIN, trusted_keys=trusted)
            assert tampered_source.rejected is True, tampered_source

            install = manager.install_package(
                built_path, ui_confirmed=True, expected_plugin_id=plugin_id, expected_version="2.0.0"
            )
            assert install["ok"] is True, install
            assert install["code"] == ErrorCode.OK.value, install
            result = install["result"] or {}
            assert result.get("plugin_id") == plugin_id, result
            assert result.get("active") is True, result
            instance = runtime.active_instance(plugin_id)
            assert instance is not None and instance.active, plugin_id
            assert instance.version == "2.0.0"
            assert instance.origin.value == "official_signed", instance.origin
            infos = [item for item in manager.list_installed() if item["plugin_id"] == plugin_id]
            assert len(infos) == 1, infos
            info = infos[0]
            assert info["enabled"] is True and info["active"] is True, info
            assert info["origin"] == "official_signed", info
            entry_record = manager.store.read_state().entries[plugin_id]
            assert entry_record.key_id == KEY_ID, entry_record
            assert info["source_label"].find("官方") >= 0, info
            location = Path(info["location"])
            assert location.is_dir(), location
            # 打包内容中安装后的数值与离屏交互自测
            selftest = run_selftest(location, timeout=90, memory_mb=2048)
            details = selftest.details or {}
            assert selftest.passed, details
            assert selftest.static_check_passed, details
            assert selftest.numeric_passed, details
            assert selftest.interaction_passed, details
            assert details.get("numeric_state") == "passed", details
            assert details.get("interaction_state") == "passed", details
            assert details.get("static_problems") == [], details
            assert selftest.project_id == plugin_id, selftest.project_id
            assert content_bound_passed(selftest, location), "selftest content digest mismatch"
            installed_infos[plugin_id] = info
            plugin_report[plugin_id] = {
                "package_sha256": sha256_file(built_path),
                "package_bytes": built_path.stat().st_size,
                "signature_key_id": KEY_ID,
                "install_ok": True,
                "origin": info["origin"],
                "location": str(location),
                "selftest": {
                    "passed": selftest.passed,
                    "static": selftest.static_check_passed,
                    "numeric": selftest.numeric_passed,
                    "interaction": selftest.interaction_passed,
                    "numeric_state": details.get("numeric_state"),
                    "interaction_state": details.get("interaction_state"),
                },
            }

        active_ids = {plugin_id: runtime.active_instance(plugin_id) is not None for plugin_id in PLUGIN_IDS}
        assert all(active_ids.values()), active_ids
        page_kinds = {
            getattr(item, "page_kind", None)
            for item in runtime.extensions.contributions(EXT_PAGE_TYPES)
            if not getattr(item, "is_missing_plugin_placeholder", False)
        }
        assert "edc_waterfall:waterfall" in page_kinds, sorted(x for x in page_kinds if x)
        hook_ids = {getattr(item, "hook_id", None) for item in runtime.extensions.contributions(EXT_VOLUME_DISPLAY_HOOKS)}
        assert "flat_band_opacity.energy_opacity" in hook_ids, hook_ids
        settings_ids = {getattr(item, "page_id", None) for item in runtime.extensions.contributions(EXT_SETTINGS_PAGES)}
        assert {"edc_waterfall:settings", "voxel_swarm_intro:settings"} <= settings_ids, settings_ids
        slot_ids = {getattr(item, "item_id", None) for item in runtime.extensions.contributions(EXT_UI_SLOTS)}
        assert {"flat_band_opacity:card", "integral_demo:card", "edc_waterfall:create_action"} <= slot_ids, slot_ids
        tool_ids = {getattr(item, "tool_id", None) for item in runtime.extensions.contributions(EXT_AGENT_TOOLS)}
        for expected in (
            "flat_band_opacity:set_state",
            "integral_demo:analyze",
            "edc_waterfall:create",
            "voxel_swarm_intro:set_params",
        ):
            assert expected in tool_ids, (expected, sorted(x for x in tool_ids if x))
        plugin_report["runtime_contributions"] = {
            "active": active_ids,
            "edc_page_kind": "edc_waterfall:waterfall" in page_kinds,
            "flat_band_hook": "flat_band_opacity.energy_opacity" in hook_ids,
            "settings_pages": sorted(x for x in settings_ids if x and (x.startswith("edc_waterfall") or x.startswith("voxel_swarm_intro"))),
            "tools": sorted(x for x in tool_ids if x and ":" in str(x) and str(x).split(":")[0] in PLUGIN_IDS),
        }

        # 逐个卸载，核对零残留
        uninstall_report = {}
        for plugin_id in PLUGIN_IDS:
            info = installed_infos[plugin_id]
            plugin_data_dir = data_root / "plugin-data" / plugin_id
            settings_file = data_root / "settings" / (plugin_id + ".json")
            plugin_data_dir.mkdir(parents=True, exist_ok=True)
            (plugin_data_dir / "state.txt").write_text("qa5", encoding="utf-8")
            settings_file.write_text("{}", encoding="utf-8")
            removed = manager.uninstall(plugin_id, ui_confirmed=True)
            assert removed["ok"] is True, removed
            assert removed["code"] == ErrorCode.OK.value, removed
            assert runtime.active_instance(plugin_id) is None, plugin_id
            assert plugin_id not in manager.store.read_state().entries, plugin_id
            assert not (manager.store.installed_dir / plugin_id).exists(), plugin_id
            assert not plugin_data_dir.exists(), plugin_data_dir
            assert not settings_file.exists(), settings_file
            assert not any(
                getattr(record, "owner_plugin_id", "") == plugin_id
                for record in runtime.extensions.all_records()
            ), plugin_id
            assert not any(entry.owner_plugin_id == plugin_id for entry in runtime.services.entries()), plugin_id
            assert runtime.events.subscription_count_for_owner(plugin_id) == 0, plugin_id
            assert all(item["plugin_id"] != plugin_id for item in manager.list_installed())
            uninstall_report[plugin_id] = {
                "ok": True,
                "code": removed["code"],
                "installed_dir_removed": True,
                "plugin_data_removed": True,
                "settings_removed": True,
                "extensions_zero": True,
                "services_zero": True,
                "subscriptions_zero": True,
            }
        assert manager.list_installed() == [], manager.list_installed()
        plugin_report["uninstall"] = uninstall_report
    finally:
        runtime.shutdown()

    # 卸载后重新启动，确认 4 个官方插件均不再被激活或留下记录
    runtime2 = KernelRuntime(data_root=data_root)
    try:
        receipt2 = runtime2.boot()
        assert receipt2.ok, receipt2.to_dict()
        for plugin_id in PLUGIN_IDS:
            assert plugin_id not in receipt2.activated, receipt2.activated
            assert runtime2.active_instance(plugin_id) is None, plugin_id
            assert not any(
                getattr(record, "owner_plugin_id", "") == plugin_id
                for record in runtime2.extensions.all_records()
            ), plugin_id
            assert not any(entry.owner_plugin_id == plugin_id for entry in runtime2.services.entries()), plugin_id
        plugin_report["reboot_after_uninstall"] = {
            "ok": True,
            "official_activated": [pid for pid in PLUGIN_IDS if pid in receipt2.activated],
        }
    finally:
        runtime2.shutdown()

    report["official_plugins"] = plugin_report
    return plugin_report


def main() -> int:
    tmp_root = Path(tempfile.mkdtemp(prefix="qa5-", dir=str(TMP_PARENT)))
    report = {"ok": True}
    try:
        test_legacy_rejections(tmp_root, report)
        test_official_plugins(tmp_root, report)
    except Exception as exc:
        report["ok"] = False
        report["error"] = type(exc).__name__ + ": " + str(exc)
        report["traceback"] = traceback.format_exc()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

